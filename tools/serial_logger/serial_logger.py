#!/usr/bin/env python3
"""Multi-device serial logger driven by a YAML device-to-port configuration."""

import argparse
import logging
import signal
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from types import FrameType, TracebackType
from typing import Protocol, Self, TextIO

import serial
import serial.tools.list_ports
import yaml

BAUDRATE = 115200
READ_TIMEOUT = 0.5
RECONNECT_DELAY = 2.0
DEFAULT_LOG_DIR = Path("logs")
DEFAULT_CONFIG_PATH = Path("config.yaml")
MAX_LINE_BYTES = 65536

VALID_TOP_LEVEL_KEYS = frozenset({"log_dir", "timestamp_lines", "devices"})
VALID_DEVICE_ROLES = frozenset({"stm32", "esp32"})
VALID_SINGLE_DEVICE_KEYS = frozenset({"port", "baudrate"})
INVALID_NAME_CHARS = frozenset({"\0", "/", "\\", ":"})

logger = logging.getLogger(__name__)


class ConfigError(ValueError):
    """Raised when the YAML logger configuration is missing or invalid."""


class SerialPort(Protocol):
    """Protocol describing the serial port interface used by the logger."""

    @property
    def in_waiting(self) -> int:
        """Number of bytes waiting in the serial input buffer."""

    def read(self, size: int = 1) -> bytes:
        """Read up to ``size`` bytes from the serial port."""

    def close(self) -> None:
        """Close the serial port connection."""

    def __enter__(self) -> Self:
        """Enter the serial port context manager."""

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit the serial port context manager."""


SerialFactory = Callable[[str, int, float], SerialPort]


@dataclass(frozen=True, slots=True)
class DeviceConfig:
    """Configuration for a single monitored serial stream.

    Attributes:
        node: Device name from configuration (for example, ``node1`` or
            ``arduino1``).
        role: Target microcontroller role (``stm32`` or ``esp32``) for
            multi-port nodes, or ``None`` for single-port devices such as
            Arduinos.
        port: Serial device path or persistent udev symlink.
        baudrate: Serial baud rate for this stream.
    """

    node: str
    role: str | None
    port: str
    baudrate: int = BAUDRATE

    @property
    def stream_name(self) -> str:
        """Combined identifier used in log filenames and messages."""
        if self.role is None:
            return self.node
        return f"{self.node}_{self.role}"


@dataclass(frozen=True, slots=True)
class LoggerConfig:
    """Top-level configuration for the serial logging session.

    Attributes:
        log_dir: Directory where timestamped text log files are written.
        devices: Configured serial streams to log concurrently.
        timestamp_lines: Whether each logged line is prefixed with a timestamp.
        reconnect: Whether to retry when a port is missing or disconnects.
    """

    log_dir: Path
    devices: tuple[DeviceConfig, ...]
    timestamp_lines: bool = True
    reconnect: bool = True


def _require_bool(value: object, field_name: str) -> bool:
    """Validate that ``value`` is a boolean.

    Args:
        value: Raw value parsed from configuration.
        field_name: Name of the configuration field for error reporting.

    Returns:
        Validated boolean value.

    Raises:
        ConfigError: If ``value`` is not a boolean.
    """
    if not isinstance(value, bool):
        msg = f"'{field_name}' must be a boolean, got {value!r}"
        raise ConfigError(msg)
    return value


def _validate_node_name(raw_name: object) -> str:
    """Validate and normalize a node name for safe use in log filenames.

    Args:
        raw_name: Raw node name key from YAML.

    Returns:
        Validated, stripped node name.

    Raises:
        ConfigError: If the node name is empty or contains unsafe characters.
    """
    if not isinstance(raw_name, str):
        msg = f"Node name must be a string, got {raw_name!r}"
        raise ConfigError(msg)

    name = raw_name.strip()
    if not name or name in {".", ".."}:
        msg = f"Invalid node name {raw_name!r}"
        raise ConfigError(msg)

    if any(char in INVALID_NAME_CHARS for char in name):
        msg = f"Node name {name!r} contains invalid path characters"
        raise ConfigError(msg)

    return name


def _parse_node_devices(
    raw_node: object,
    raw_ports: object,
) -> list[DeviceConfig]:
    """Parse a single node entry mapping ``stm32``/``esp32`` to ports.

    Args:
        raw_node: Node name key from the ``devices`` YAML mapping.
        raw_ports: Mapping of microcontroller role names to serial port paths.

    Returns:
        List of ``DeviceConfig`` objects defined for the node.

    Raises:
        ConfigError: If the node name, roles, or port strings are invalid.
    """
    node_name = _validate_node_name(raw_node)
    if not isinstance(raw_ports, dict) or not raw_ports:
        msg = (
            f"Node '{node_name}' must map 'stm32' and/or 'esp32' to "
            "serial port paths"
        )
        raise ConfigError(msg)

    devices: list[DeviceConfig] = []
    for raw_role, raw_port in raw_ports.items():
        if not isinstance(raw_role, str) or raw_role not in VALID_DEVICE_ROLES:
            msg = (
                f"Unknown device key {raw_role!r} under '{node_name}'; "
                "expected 'stm32' or 'esp32'"
            )
            raise ConfigError(msg)

        if not isinstance(raw_port, str) or not raw_port.strip():
            msg = (
                f"Port for '{node_name}.{raw_role}' must be a non-empty string"
            )
            raise ConfigError(msg)

        devices.append(
            DeviceConfig(
                node=node_name,
                role=raw_role,
                port=raw_port.strip(),
            )
        )

    return devices


def _is_single_device(raw_value: object) -> bool:
    """Return whether a ``devices`` entry describes a single-port device.

    Single-port devices (for example, Arduinos) are written either as a bare
    port string or as a mapping containing a ``port`` key.

    Args:
        raw_value: Raw value of a ``devices`` entry from YAML.

    Returns:
        ``True`` if the entry is a single-port device definition.
    """
    return isinstance(raw_value, str) or (
        isinstance(raw_value, dict) and "port" in raw_value
    )


def _parse_single_device(raw_name: object, raw_value: object) -> DeviceConfig:
    """Parse a single-port device entry such as an Arduino.

    Accepted forms::

        arduino1: /dev/ttyACM0
        arduino2:
          port: /dev/ttyACM1
          baudrate: 9600

    Args:
        raw_name: Device name key from the ``devices`` YAML mapping.
        raw_value: Port string, or mapping with ``port`` and optional
            ``baudrate``.

    Returns:
        ``DeviceConfig`` for the device with no role.

    Raises:
        ConfigError: If the name, port, baud rate, or keys are invalid.
    """
    name = _validate_node_name(raw_name)
    baudrate: object = BAUDRATE
    if isinstance(raw_value, dict):
        unknown = sorted(
            str(key)
            for key in raw_value
            if key not in VALID_SINGLE_DEVICE_KEYS
        )
        if unknown:
            msg = (
                f"Unknown key(s) under '{name}': {', '.join(unknown)}; "
                "expected 'port' and optional 'baudrate'"
            )
            raise ConfigError(msg)
        raw_port = raw_value["port"]
        baudrate = raw_value.get("baudrate", BAUDRATE)
    else:
        raw_port = raw_value

    if not isinstance(raw_port, str) or not raw_port.strip():
        msg = f"Port for '{name}' must be a non-empty string"
        raise ConfigError(msg)

    if (
        isinstance(baudrate, bool)
        or not isinstance(baudrate, int)
        or baudrate <= 0
    ):
        msg = (
            f"'baudrate' for '{name}' must be a positive integer, "
            f"got {baudrate!r}"
        )
        raise ConfigError(msg)

    return DeviceConfig(
        node=name,
        role=None,
        port=raw_port.strip(),
        baudrate=baudrate,
    )


def load_config(config_path: Path) -> LoggerConfig:
    """Load and validate serial logger configuration from a YAML file.

    Args:
        config_path: Path to the YAML configuration file.

    Returns:
        Validated ``LoggerConfig`` object.

    Raises:
        ConfigError: If the file cannot be read, parsed, or validated.
    """
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        msg = (
            f"Configuration file not found: {config_path}. "
            "Copy config.template.yaml or pass --config <path>."
        )
        raise ConfigError(msg) from exc
    except OSError as exc:
        msg = f"Failed to read configuration file {config_path}: {exc}"
        raise ConfigError(msg) from exc

    try:
        raw_data: object = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        msg = f"Invalid YAML in {config_path}: {exc}"
        raise ConfigError(msg) from exc

    if not isinstance(raw_data, dict):
        msg = "Configuration root must be a YAML mapping"
        raise ConfigError(msg)

    top_keys = {str(key) for key in raw_data}
    unknown_top = sorted(top_keys - VALID_TOP_LEVEL_KEYS)
    if unknown_top:
        msg = f"Unknown configuration key(s): {', '.join(unknown_top)}"
        raise ConfigError(msg)

    raw_log_dir = raw_data.get("log_dir", str(DEFAULT_LOG_DIR))
    if not isinstance(raw_log_dir, str) or not raw_log_dir.strip():
        msg = "'log_dir' must be a non-empty path string"
        raise ConfigError(msg)
    log_dir = Path(raw_log_dir.strip())

    timestamp_lines = (
        _require_bool(raw_data["timestamp_lines"], "timestamp_lines")
        if "timestamp_lines" in raw_data
        else True
    )

    raw_devices = raw_data.get("devices")
    if not isinstance(raw_devices, dict) or not raw_devices:
        msg = "Configuration must define a non-empty 'devices' mapping"
        raise ConfigError(msg)

    devices: list[DeviceConfig] = []
    seen_nodes: set[str] = set()
    seen_ports: set[str] = set()
    for raw_node, raw_ports in raw_devices.items():
        if _is_single_device(raw_ports):
            node_devices = [_parse_single_device(raw_node, raw_ports)]
        else:
            node_devices = _parse_node_devices(raw_node, raw_ports)
        node_name = node_devices[0].node
        if node_name in seen_nodes:
            msg = f"Duplicate device name in configuration: {node_name!r}"
            raise ConfigError(msg)
        seen_nodes.add(node_name)

        for device in node_devices:
            if device.port in seen_ports:
                msg = f"Duplicate serial port in configuration: {device.port!r}"
                raise ConfigError(msg)
            seen_ports.add(device.port)
            devices.append(device)

    return LoggerConfig(
        log_dir=log_dir,
        devices=tuple(devices),
        timestamp_lines=timestamp_lines,
    )


def build_log_path(
    log_dir: Path,
    device: DeviceConfig,
    session_time: datetime,
) -> Path:
    """Build a unique timestamp-prefixed ``.txt`` path for a device log.

    Args:
        log_dir: Directory where log files are stored.
        device: Target device configuration.
        session_time: Timestamp prefix indexing the logging session.

    Returns:
        Non-colliding log file path inside ``log_dir``.
    """
    stamp = session_time.strftime("%Y-%m-%d_%H-%M-%S")
    candidate = log_dir / f"{stamp}_{device.stream_name}.txt"
    counter = 1
    while candidate.exists():
        candidate = log_dir / f"{stamp}_{device.stream_name}_{counter}.txt"
        counter += 1
    return candidate


def format_log_line(
    line: str,
    timestamp: datetime,
    include_timestamp: bool,
) -> str:
    """Format a decoded serial line for writing to a text log file.

    Args:
        line: Decoded single line without trailing line endings.
        timestamp: Capture timestamp for the line.
        include_timestamp: Whether to prepend an ISO-8601 timestamp.

    Returns:
        Formatted text line ending with a newline.
    """
    if include_timestamp:
        stamp = timestamp.isoformat(timespec="milliseconds")
        return f"[{stamp}] {line}\n"
    return f"{line}\n"


def _drain_lines(
    buffer: bytearray,
    flush_incomplete: bool = False,
) -> list[str]:
    """Extract decoded text lines from a byte buffer.

    Args:
        buffer: Mutable buffer holding incoming serial bytes.
        flush_incomplete: Whether to also drain a trailing partial line
            without a newline delimiter.

    Returns:
        List of decoded lines with trailing carriage returns removed.
    """
    lines: list[str] = []
    start = 0
    while True:
        newline_idx = buffer.find(b"\n", start)
        if newline_idx == -1:
            if start > 0:
                del buffer[:start]
            break
        raw_line = bytes(buffer[start:newline_idx]).rstrip(b"\r")
        lines.append(raw_line.decode("utf-8", errors="replace"))
        start = newline_idx + 1

    if buffer and (flush_incomplete or len(buffer) >= MAX_LINE_BYTES):
        raw_line = bytes(buffer).rstrip(b"\r")
        buffer.clear()
        lines.append(raw_line.decode("utf-8", errors="replace"))

    return lines


def _default_serial_factory(
    port: str,
    baudrate: int,
    timeout: float,
) -> SerialPort:
    """Open a real ``pyserial`` connection.

    Args:
        port: Serial port path.
        baudrate: Serial baud rate.
        timeout: Read timeout in seconds.

    Returns:
        Opened ``serial.Serial`` object.
    """
    return serial.Serial(port=port, baudrate=baudrate, timeout=timeout)


def _write_lines(
    lines: Sequence[str],
    log_file: TextIO,
    timestamp_lines: bool,
    now_fn: Callable[[], datetime],
) -> None:
    """Write decoded lines to the device log file.

    Args:
        lines: Decoded lines to persist.
        log_file: Open writable text stream for the device log.
        timestamp_lines: Whether to prefix each line with a timestamp.
        now_fn: Callable returning the current timezone-aware datetime.
    """
    if not lines:
        return

    for line in lines:
        formatted = format_log_line(
            line,
            timestamp=now_fn(),
            include_timestamp=timestamp_lines,
        )
        log_file.write(formatted)
    log_file.flush()


def log_device(
    device: DeviceConfig,
    log_path: Path,
    config: LoggerConfig,
    stop_event: threading.Event,
    serial_factory: SerialFactory,
    now_fn: Callable[[], datetime],
    reconnect_delay: float = RECONNECT_DELAY,
) -> None:
    """Continuously read serial output from one device and write it to disk.

    Args:
        device: Configuration for the target serial stream.
        log_path: Timestamp-prefixed destination text file path.
        config: Shared session logger configuration.
        stop_event: Event signaling all workers to shut down.
        serial_factory: Factory callable used to open the serial port.
        now_fn: Callable returning the current timezone-aware datetime.
        reconnect_delay: Seconds to wait between port reconnect attempts.
    """
    buffer = bytearray()
    log_file: TextIO | None = None
    error_reported = False

    def _flush_buffer() -> None:
        """Write any remaining buffered bytes to the open log file."""
        if log_file is None:
            return
        remaining = _drain_lines(buffer, flush_incomplete=True)
        _write_lines(
            lines=remaining,
            log_file=log_file,
            timestamp_lines=config.timestamp_lines,
            now_fn=now_fn,
        )

    try:
        while not stop_event.is_set():
            try:
                with serial_factory(
                    device.port,
                    device.baudrate,
                    READ_TIMEOUT,
                ) as ser:
                    error_reported = False
                    if log_file is None:
                        log_file = log_path.open(
                            "a",
                            encoding="utf-8",
                            buffering=1,
                        )
                    logger.info(
                        "Logging '%s' (%s @ %d baud) -> %s",
                        device.stream_name,
                        device.port,
                        device.baudrate,
                        log_path,
                    )
                    while not stop_event.is_set():
                        waiting = ser.in_waiting
                        chunk = ser.read(waiting if waiting > 0 else 1)
                        if not chunk:
                            continue
                        buffer.extend(chunk)
                        lines = _drain_lines(buffer, flush_incomplete=False)
                        _write_lines(
                            lines=lines,
                            log_file=log_file,
                            timestamp_lines=config.timestamp_lines,
                            now_fn=now_fn,
                        )
            except (serial.SerialException, OSError) as exc:
                _flush_buffer()
                if not error_reported:
                    logger.warning(
                        "Port unavailable for '%s' (%s): %s",
                        device.stream_name,
                        device.port,
                        exc,
                    )
                    error_reported = True
                else:
                    logger.debug(
                        "Still waiting for '%s' (%s): %s",
                        device.stream_name,
                        device.port,
                        exc,
                    )
                if not config.reconnect:
                    break
                stop_event.wait(reconnect_delay)
    finally:
        _flush_buffer()
        if log_file is not None:
            log_file.close()
        logger.info("Stopped logging '%s'", device.stream_name)


def run_logger(
    config: LoggerConfig,
    stop_event: threading.Event | None = None,
    serial_factory: SerialFactory | None = None,
    now_fn: Callable[[], datetime] | None = None,
    reconnect_delay: float = RECONNECT_DELAY,
) -> None:
    """Run concurrent serial logger threads until stopped or finished.

    Args:
        config: Validated serial logger configuration.
        stop_event: Optional external event used to trigger shutdown.
        serial_factory: Optional callable overriding ``serial.Serial``.
        now_fn: Optional clock callable returning timezone-aware datetimes.
        reconnect_delay: Seconds to wait between port reconnect attempts.
    """
    active_stop = stop_event if stop_event is not None else threading.Event()
    active_factory = (
        serial_factory
        if serial_factory is not None
        else _default_serial_factory
    )
    active_now = (
        now_fn if now_fn is not None else lambda: datetime.now().astimezone()
    )

    config.log_dir.mkdir(parents=True, exist_ok=True)
    session_time = active_now()

    threads: list[threading.Thread] = []
    for device in config.devices:
        log_path = build_log_path(config.log_dir, device, session_time)
        thread = threading.Thread(
            target=log_device,
            name=f"serial-{device.stream_name}",
            args=(
                device,
                log_path,
                config,
                active_stop,
                active_factory,
                active_now,
                reconnect_delay,
            ),
            daemon=True,
        )
        thread.start()
        threads.append(thread)

    try:
        while not active_stop.is_set() and any(
            thread.is_alive() for thread in threads
        ):
            active_stop.wait(0.5)
    except KeyboardInterrupt:
        active_stop.set()
    finally:
        active_stop.set()
        for thread in threads:
            thread.join()


def list_available_ports() -> int:
    """Print detected serial ports and USB metadata to standard output.

    Returns:
        Exit status code (always ``0``).
    """
    ports = sorted(
        serial.tools.list_ports.comports(),
        key=lambda item: item.device,
    )
    if not ports:
        sys.stdout.write("No serial ports detected.\n")
        return 0

    for port in ports:
        sys.stdout.write(f"{port.device}\n")
        sys.stdout.write(f"  Description: {port.description}\n")
        sys.stdout.write(f"  Hardware ID: {port.hwid}\n")
        if port.serial_number:
            sys.stdout.write(f"  Serial:      {port.serial_number}\n")
        if port.location:
            sys.stdout.write(f"  Location:    {port.location}\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser.

    Returns:
        Configured ``argparse.ArgumentParser`` instance.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Log serial output from configured devices to "
            "timestamp-prefixed text files."
        ),
    )
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to YAML config file (default: {DEFAULT_CONFIG_PATH}).",
    )
    parser.add_argument(
        "-o",
        "--log-dir",
        type=Path,
        default=None,
        help="Override log output directory from the YAML configuration.",
    )
    parser.add_argument(
        "--no-line-timestamps",
        action="store_true",
        help="Disable per-line timestamps inside log files.",
    )
    parser.add_argument(
        "--no-reconnect",
        action="store_true",
        help="Do not retry when a configured port is missing or disconnects.",
    )
    parser.add_argument(
        "--list-ports",
        action="store_true",
        help="List connected serial ports with USB metadata and exit.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def _apply_cli_overrides(
    config: LoggerConfig,
    args: argparse.Namespace,
) -> LoggerConfig:
    """Apply command-line flag overrides onto a loaded ``LoggerConfig``.

    Args:
        config: Base configuration loaded from YAML.
        args: Parsed CLI arguments.

    Returns:
        Updated ``LoggerConfig`` instance.
    """
    return replace(
        config,
        log_dir=args.log_dir if args.log_dir is not None else config.log_dir,
        timestamp_lines=(
            False if args.no_line_timestamps else config.timestamp_lines
        ),
        reconnect=not args.no_reconnect,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the serial logger CLI.

    Args:
        argv: Optional list of CLI argument strings.

    Returns:
        Process exit code (``0`` on success, ``1`` on configuration error).
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    if args.list_ports:
        return list_available_ports()

    try:
        config = load_config(args.config)
        config = _apply_cli_overrides(config, args)
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1

    stop_event = threading.Event()
    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _handle_signal(_signum: int, _frame: FrameType | None) -> None:
        """Signal handler requesting clean logger shutdown."""
        stop_event.set()

    if is_main_thread:
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        logger.info(
            "Starting serial logger for %d stream(s); press Ctrl+C to stop",
            len(config.devices),
        )
        run_logger(config, stop_event=stop_event)
    finally:
        if is_main_thread:
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
