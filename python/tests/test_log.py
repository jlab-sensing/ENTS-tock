"""Unit tests for the ``ents.log`` package and deprecated serial logger."""

from __future__ import annotations

import argparse
import importlib.util
import io
import sys
import tempfile
import threading
import unittest
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Self
from unittest.mock import patch

from ents.log.serial import (
    SerialLogConfig,
    SerialTarget,
    build_log_path,
    drain_lines,
    format_console_line,
    format_file_line,
    handle_log_cli,
    print_available_ports,
    run_serial_logger,
)


class _FakeSerial:
    """In-memory ``SerialPort`` test double yielding queued byte chunks."""

    def __init__(
        self,
        chunks: list[bytes],
        error_after_open: Exception | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._error = error_after_open
        self.closed = False

    @property
    def in_waiting(self) -> int:
        if self._chunks:
            return len(self._chunks[0])
        return 0

    def read(self, size: int = 1) -> bytes:
        del size
        if self._chunks:
            return self._chunks.pop(0)
        if self._error is not None:
            raise self._error
        return b""

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()


class _FakePortInfo:
    """Minimal stand-in for ``serial.tools.list_ports_common.ListPortInfo``."""

    def __init__(
        self,
        device: str,
        description: str,
        hwid: str,
        serial_number: str | None = None,
        location: str | None = None,
    ) -> None:
        self.device = device
        self.description = description
        self.hwid = hwid
        self.serial_number = serial_number
        self.location = location


class TestSerialLogConfig(unittest.TestCase):
    """Tests validation and path/line helpers for ``ents.log``."""

    def test_target_validation(self) -> None:
        """Accept valid roles and reject unknown roles or unsafe node names."""
        target = SerialTarget(role="stm32", port="/dev/ttyUSB0", node="node1")
        self.assertEqual(target.stream_name, "node1_stm32")

        no_node = SerialTarget(role="esp32", port="/dev/ttyUSB1")
        self.assertEqual(no_node.stream_name, "esp32")

        with self.assertRaises(ValueError):
            SerialTarget(role="fpga", port="/dev/ttyUSB0")
        with self.assertRaises(ValueError):
            SerialTarget(role="stm32", port="   ")
        with self.assertRaises(ValueError):
            SerialTarget(role="stm32", port="/dev/ttyUSB0", node="../bad")

    def test_config_validation(self) -> None:
        """Reject empty targets, duplicate ports, and invalid baud/duration."""
        with self.assertRaises(ValueError):
            SerialLogConfig(targets=())

        with self.assertRaises(ValueError):
            SerialLogConfig(
                targets=(
                    SerialTarget(role="stm32", port="/dev/ttyUSB0"),
                    SerialTarget(role="esp32", port="/dev/ttyUSB0"),
                )
            )

        with self.assertRaises(ValueError):
            SerialLogConfig(
                targets=(SerialTarget(role="stm32", port="/dev/ttyUSB0"),),
                baudrate=0,
            )

        with self.assertRaises(ValueError):
            SerialLogConfig(
                targets=(SerialTarget(role="stm32", port="/dev/ttyUSB0"),),
                duration_s=-1.0,
            )

    def test_build_log_path_collisions(self) -> None:
        """Append numeric suffixes when a session log filename already exists."""
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            target = SerialTarget(role="stm32", port="/dev/ttyUSB0")
            ts = datetime(2026, 12, 10, 15, 30, 0, tzinfo=UTC)

            first = build_log_path(log_dir, target, ts)
            self.assertEqual(first.name, "2026-12-10_15-30-00_stm32.txt")
            first.write_text("existing\n", encoding="utf-8")

            second = build_log_path(log_dir, target, ts)
            self.assertEqual(second.name, "2026-12-10_15-30-00_stm32_1.txt")

    def test_drain_and_format_lines(self) -> None:
        """Verify newline draining, partial flushing, and line formatting."""
        buf = bytearray(b"line1\r\nline2\npartial")
        self.assertEqual(drain_lines(buf, flush_incomplete=False), ["line1", "line2"])
        self.assertEqual(bytes(buf), b"partial")
        self.assertEqual(drain_lines(buf, flush_incomplete=True), ["partial"])
        self.assertEqual(len(buf), 0)

        ts = datetime(2026, 12, 10, 15, 0, 0, 123456, tzinfo=UTC)
        self.assertEqual(
            format_file_line("hello", ts, include_timestamp=True),
            "[2026-12-10T15:00:00.123456+00:00] hello\n",
        )
        self.assertEqual(
            format_file_line("hello", ts, include_timestamp=False),
            "hello\n",
        )
        self.assertEqual(
            format_console_line(
                "hello",
                "stm32",
                ts,
                include_timestamp=True,
                use_color=False,
            ),
            "[2026-12-10T15:00:00.123456+00:00] [stm32] hello\n",
        )


class TestSerialLoggerRunner(unittest.TestCase):
    """Tests concurrent logging across STM32 and ESP32 streams."""

    def test_concurrent_stdout_and_file_capture(self) -> None:
        """Stream both STM32 and ESP32 to stdout and separate log files."""
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            config = SerialLogConfig(
                targets=(
                    SerialTarget(role="stm32", port="/dev/fake_stm32"),
                    SerialTarget(role="esp32", port="/dev/fake_esp32"),
                ),
                log_dir=log_dir,
                reconnect=False,
                stdout=True,
                color=False,
                duration_s=0.35,
            )

            ports: dict[str, _FakeSerial] = {
                "/dev/fake_stm32": _FakeSerial(
                    [b"PROFILE main.c:9 PWR one START\r\n"],
                    error_after_open=OSError("EOF"),
                ),
                "/dev/fake_esp32": _FakeSerial(
                    [b"I: esp32 ready\r\n"],
                    error_after_open=OSError("EOF"),
                ),
            }

            clock_lock = threading.Lock()
            base_dt = datetime(2026, 12, 10, 15, 0, 0, tzinfo=UTC)
            ticks = [0]

            def _now() -> datetime:
                with clock_lock:
                    ticks[0] += 1
                    return base_dt + timedelta(milliseconds=ticks[0])

            out_buf = io.StringIO()
            paths = run_serial_logger(
                config,
                serial_factory=lambda port, _b, _t: ports[port],
                now_fn=_now,
                output_stream=out_buf,
            )

            self.assertIn("stm32", paths)
            self.assertIn("esp32", paths)

            stdout_text = out_buf.getvalue()
            self.assertIn("[stm32] PROFILE main.c:9 PWR one START", stdout_text)
            self.assertIn("[esp32] I: esp32 ready", stdout_text)

            stm32_file = paths["stm32"].read_text(encoding="utf-8")
            esp32_file = paths["esp32"].read_text(encoding="utf-8")
            self.assertIn("PROFILE main.c:9 PWR one START", stm32_file)
            self.assertIn("I: esp32 ready", esp32_file)

    def test_list_ports_and_cli_errors(self) -> None:
        """Verify port listing output and error return on missing ports."""
        fake_ports = [
            _FakePortInfo(
                device="/dev/ttyUSB1",
                description="CP2102",
                hwid="USB VID:PID=10C4:EA60",
                serial_number="0001",
                location="1-2.1",
            ),
            _FakePortInfo(
                device="/dev/ttyUSB0",
                description="CP2102N",
                hwid="USB VID:PID=10C4:EA60",
                serial_number="ABC",
                location="1-2.2",
            ),
        ]
        buf = io.StringIO()
        with patch("serial.tools.list_ports.comports", return_value=fake_ports):
            rc = print_available_ports(stream=buf)

        self.assertEqual(rc, 0)
        text = buf.getvalue()
        self.assertLess(text.index("/dev/ttyUSB0"), text.index("/dev/ttyUSB1"))
        self.assertIn("Serial:      ABC", text)

        args = argparse.Namespace(
            stm32=None,
            esp32=None,
            baud=115200,
            node=None,
            log_dir=None,
            no_timestamps=False,
            no_reconnect=False,
            no_color=True,
            quiet=False,
            duration=None,
            list_ports=False,
            verbose=False,
        )
        self.assertEqual(handle_log_cli(args), 1)

    def test_legacy_serial_logger_deprecation_warning(self) -> None:
        """Ensure tools/serial_logger/serial_logger.py emits DeprecationWarning."""
        repo_root = Path(__file__).resolve().parents[2]
        legacy_path = repo_root / "tools" / "serial_logger" / "serial_logger.py"
        spec = importlib.util.spec_from_file_location(
            "legacy_serial_logger", legacy_path
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules["legacy_serial_logger"] = module
        spec.loader.exec_module(module)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with patch(
                "serial.tools.list_ports.comports",
                return_value=[],
            ):
                rc = module.main(["--list-ports"])

        self.assertEqual(rc, 0)
        dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
        self.assertTrue(dep_warnings)
        self.assertIn("ents log", str(dep_warnings[0].message))


if __name__ == "__main__":
    unittest.main()
