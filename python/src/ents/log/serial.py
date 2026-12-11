"""Serial logger for viewing and saving STM32 and ESP32 serial output."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import FrameType, TracebackType
from typing import Protocol, Self, TextIO

import serial
import serial.tools.list_ports

DEFAULT_BAUDRATE = 115200
READ_TIMEOUT = 0.2
RECONNECT_DELAY = 2.0
MAX_LINE_BYTES = 65536

VALID_ROLES = frozenset({"stm32", "esp32"})
INVALID_NAME_CHARS = frozenset({"\0", "/", "\\", ":"})

_ANSI_RESET = "\x1b[0m"
_ANSI_DIM = "\x1b[2m"
_ROLE_COLORS: dict[str, str] = {
    "stm32": "\x1b[36m",
    "esp32": "\x1b[32m",
}

logger = logging.getLogger(__name__)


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
LineCallback = Callable[[str, datetime, str], None]


@dataclass(frozen=True, slots=True)
class SerialTarget:
    """Configuration for a single monitored microcontroller serial stream.

    Attributes:
        role: Target microcontroller role (``stm32`` or ``esp32``).
        port: Serial device path or persistent udev symlink.
        node: Optional node name included in saved log filenames.
    """

    role: str
    port: str
    node: str | None = None

    def __post_init__(self) -> None:
        """Validate target role, port, and optional node name."""
        if self.role not in VALID_ROLES:
            msg = f"Unknown role {self.role!r}; expected one of {sorted(VALID_ROLES)}"
            raise ValueError(msg)

        if not self.port.strip():
            msg = f"Serial port for '{self.role}' must be non-empty"
            raise ValueError(msg)

        if self.node is not None:
            stripped = self.node.strip()
            if not stripped or stripped in {".", ".."}:
                msg = f"Invalid node name {self.node!r}"
                raise ValueError(msg)
            if any(char in INVALID_NAME_CHARS for char in stripped):
                msg = f"Node name {stripped!r} contains invalid characters"
                raise ValueError(msg)

    @property
    def stream_name(self) -> str:
        """Identifier used in log filenames and diagnostic messages."""
        if self.node:
            return f"{self.node.strip()}_{self.role}"
        return self.role


@dataclass(frozen=True, slots=True)
class SerialLogConfig:
    """Configuration for a concurrent serial logging session.

    Attributes:
        targets: Configured serial streams to monitor concurrently.
        baudrate: Serial baud rate for all targets.
        log_dir: Optional directory where timestamped ``.txt`` logs are saved.
        timestamp_lines: Whether each logged line includes an ISO timestamp.
        reconnect: Whether to retry when a port is missing or disconnects.
        stdout: Whether to stream logged lines to standard output.
        color: Optional override for ANSI color output on stdout.
        duration_s: Optional capture duration in seconds before stopping.
        reconnect_delay: Seconds to wait between port reconnect attempts.
    """

    targets: tuple[SerialTarget, ...]
    baudrate: int = DEFAULT_BAUDRATE
    log_dir: Path | None = None
    timestamp_lines: bool = True
    reconnect: bool = True
    stdout: bool = True
    color: bool | None = None
    duration_s: float | None = None
    reconnect_delay: float = RECONNECT_DELAY

    def __post_init__(self) -> None:
        """Validate session targets, baud rate, and duration."""
        if not self.targets:
            msg = "At least one serial target (--stm32 or --esp32) is required"
            raise ValueError(msg)

        seen_ports: set[str] = set()
        for target in self.targets:
            port = target.port.strip()
            if port in seen_ports:
                msg = f"Duplicate serial port configured: {port!r}"
                raise ValueError(msg)
            seen_ports.add(port)

        if self.baudrate <= 0:
            msg = f"Baud rate must be positive, got {self.baudrate}"
            raise ValueError(msg)

        if self.duration_s is not None and self.duration_s <= 0:
            msg = f"Duration must be positive, got {self.duration_s}"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class PortMetadata:
    """Metadata describing a detected serial port.

    Attributes:
        device: OS device path (for example ``/dev/ttyUSB0``).
        description: Human-readable USB/device description.
        hwid: Hardware identifier string.
        serial_number: Optional USB serial number.
        location: Optional physical USB bus location.
    """

    device: str
    description: str
    hwid: str
    serial_number: str | None = None
    location: str | None = None


def build_log_path(
    log_dir: Path,
    target: SerialTarget,
    session_time: datetime,
) -> Path:
    """Build a unique timestamp-prefixed ``.txt`` path for a target log.

    Args:
        log_dir: Directory where log files are stored.
        target: Target serial stream metadata.
        session_time: Timestamp prefix indexing the logging session.

    Returns:
        Non-colliding log file path inside ``log_dir``.
    """
    stamp = session_time.strftime("%Y-%m-%d_%H-%M-%S")
    candidate = log_dir / f"{stamp}_{target.stream_name}.txt"
    counter = 1
    while candidate.exists():
        candidate = log_dir / f"{stamp}_{target.stream_name}_{counter}.txt"
        counter += 1
    return candidate


def format_file_line(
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
        stamp = timestamp.isoformat(timespec="microseconds")
        return f"[{stamp}] {line}\n"
    return f"{line}\n"


def format_console_line(
    line: str,
    role: str,
    timestamp: datetime,
    include_timestamp: bool,
    use_color: bool = False,
) -> str:
    """Format a decoded serial line for terminal viewing.

    Args:
        line: Decoded single line without trailing line endings.
        role: Source microcontroller role (``stm32`` or ``esp32``).
        timestamp: Capture timestamp for the line.
        include_timestamp: Whether to prepend an ISO-8601 timestamp.
        use_color: Whether to apply ANSI colors to metadata tags.

    Returns:
        Formatted text line ending with a newline.
    """
    role_tag = f"[{role}]"
    if use_color:
        color = _ROLE_COLORS.get(role, "")
        if color:
            role_tag = f"{color}{role_tag}{_ANSI_RESET}"

    if include_timestamp:
        stamp = timestamp.isoformat(timespec="microseconds")
        ts_tag = f"{_ANSI_DIM}[{stamp}]{_ANSI_RESET}" if use_color else f"[{stamp}]"
        return f"{ts_tag} {role_tag} {line}\n"

    return f"{role_tag} {line}\n"


def drain_lines(
    buffer: bytearray,
    flush_incomplete: bool = False,
) -> list[str]:
    """Extract decoded text lines from a byte buffer.

    Args:
        buffer: Mutable buffer holding incoming serial bytes.
        flush_incomplete: Whether to drain a trailing partial line without a
            newline delimiter.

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
    """Open a ``pyserial`` connection.

    Args:
        port: Serial port path.
        baudrate: Serial baud rate.
        timeout: Read timeout in seconds.

    Returns:
        Opened ``serial.Serial`` instance.
    """
    return serial.Serial(port=port, baudrate=baudrate, timeout=timeout)


def _should_use_color(color_override: bool | None, stream: TextIO) -> bool:
    """Determine whether ANSI colors should be written to ``stream``.

    Args:
        color_override: Explicit color flag or ``None`` for auto-detection.
        stream: Destination text stream.

    Returns:
        ``True`` if ANSI color codes should be emitted.
    """
    if color_override is not None:
        return color_override
    isatty = getattr(stream, "isatty", None)
    return bool(isatty()) if callable(isatty) else False


def _emit_lines(
    lines: Sequence[str],
    target: SerialTarget,
    config: SerialLogConfig,
    log_file: TextIO | None,
    output_stream: TextIO,
    output_lock: threading.Lock,
    use_color: bool,
    now_fn: Callable[[], datetime],
    line_callback: LineCallback | None,
) -> None:
    """Dispatch decoded serial lines to stdout, file, and callback.

    Args:
        lines: Decoded serial lines to emit.
        target: Target metadata for the stream.
        config: Shared session configuration.
        log_file: Optional open text file handle for persistence.
        output_stream: Stream used for live terminal output.
        output_lock: Mutex guarding writes to ``output_stream``.
        use_color: Whether to apply ANSI color formatting on stdout.
        now_fn: Clock callable returning timezone-aware datetimes.
        line_callback: Optional callback invoked per line.
    """
    if not lines:
        return

    for line in lines:
        ts = now_fn()
        if log_file is not None:
            log_file.write(
                format_file_line(
                    line,
                    timestamp=ts,
                    include_timestamp=config.timestamp_lines,
                )
            )
        if config.stdout:
            formatted = format_console_line(
                line,
                role=target.role,
                timestamp=ts,
                include_timestamp=config.timestamp_lines,
                use_color=use_color,
            )
            with output_lock:
                output_stream.write(formatted)
                output_stream.flush()
        if line_callback is not None:
            line_callback(target.role, ts, line)

    if log_file is not None:
        log_file.flush()


def _log_target_worker(
    target: SerialTarget,
    log_path: Path | None,
    config: SerialLogConfig,
    stop_event: threading.Event,
    serial_factory: SerialFactory,
    output_stream: TextIO,
    output_lock: threading.Lock,
    use_color: bool,
    now_fn: Callable[[], datetime],
    line_callback: LineCallback | None,
) -> None:
    """Continuously read serial output from one target until stopped.

    Args:
        target: Serial stream metadata.
        log_path: Optional destination file path when ``log_dir`` is set.
        config: Shared session configuration.
        stop_event: Event signaling workers to shut down.
        serial_factory: Factory callable opening a serial port.
        output_stream: Stream used for live console output.
        output_lock: Mutex guarding writes to ``output_stream``.
        use_color: Whether to emit ANSI color tags.
        now_fn: Clock callable returning timezone-aware datetimes.
        line_callback: Optional callback receiving ``(role, timestamp, line)``.
    """
    buffer = bytearray()
    log_file: TextIO | None = None
    error_reported = False

    def _flush_buffer() -> None:
        """Emit any remaining partial bytes before closing."""
        remaining = drain_lines(buffer, flush_incomplete=True)
        _emit_lines(
            lines=remaining,
            target=target,
            config=config,
            log_file=log_file,
            output_stream=output_stream,
            output_lock=output_lock,
            use_color=use_color,
            now_fn=now_fn,
            line_callback=line_callback,
        )

    try:
        while not stop_event.is_set():
            try:
                with serial_factory(
                    target.port.strip(),
                    config.baudrate,
                    READ_TIMEOUT,
                ) as ser:
                    error_reported = False
                    if log_path is not None and log_file is None:
                        log_file = log_path.open(
                            "a",
                            encoding="utf-8",
                            buffering=1,
                        )
                    dest = f" -> {log_path}" if log_path is not None else ""
                    logger.info(
                        "Logging '%s' (%s @ %d baud)%s",
                        target.stream_name,
                        target.port,
                        config.baudrate,
                        dest,
                    )
                    while not stop_event.is_set():
                        waiting = ser.in_waiting
                        chunk = ser.read(waiting if waiting > 0 else 1)
                        if not chunk:
                            continue
                        buffer.extend(chunk)
                        lines = drain_lines(buffer, flush_incomplete=False)
                        _emit_lines(
                            lines=lines,
                            target=target,
                            config=config,
                            log_file=log_file,
                            output_stream=output_stream,
                            output_lock=output_lock,
                            use_color=use_color,
                            now_fn=now_fn,
                            line_callback=line_callback,
                        )
            except (serial.SerialException, OSError) as exc:
                _flush_buffer()
                if not error_reported:
                    logger.warning(
                        "Port unavailable for '%s' (%s): %s",
                        target.stream_name,
                        target.port,
                        exc,
                    )
                    error_reported = True
                else:
                    logger.debug(
                        "Waiting for '%s' (%s): %s",
                        target.stream_name,
                        target.port,
                        exc,
                    )
                if not config.reconnect:
                    break
                stop_event.wait(config.reconnect_delay)
    finally:
        _flush_buffer()
        if log_file is not None:
            log_file.close()
        logger.info("Stopped logging '%s'", target.stream_name)


def run_serial_logger(
    config: SerialLogConfig,
    stop_event: threading.Event | None = None,
    serial_factory: SerialFactory | None = None,
    now_fn: Callable[[], datetime] | None = None,
    output_stream: TextIO | None = None,
    line_callback: LineCallback | None = None,
) -> dict[str, Path]:
    """Run concurrent serial logger threads for configured devices.

    Args:
        config: Validated serial logger session configuration.
        stop_event: Optional external event triggering shutdown.
        serial_factory: Optional callable overriding ``serial.Serial``.
        now_fn: Optional clock callable returning timezone-aware datetimes.
        output_stream: Optional text stream replacing ``sys.stdout``.
        line_callback: Optional callback invoked for every decoded line.

    Returns:
        Mapping from device role to created log file path when ``log_dir`` is
        configured, or an empty dictionary otherwise.
    """
    active_stop = stop_event if stop_event is not None else threading.Event()
    active_factory = (
        serial_factory if serial_factory is not None else _default_serial_factory
    )
    active_now = now_fn if now_fn is not None else lambda: datetime.now().astimezone()
    active_out = output_stream if output_stream is not None else sys.stdout
    use_color = _should_use_color(config.color, active_out)
    output_lock = threading.Lock()

    log_paths: dict[str, Path] = {}
    session_time = active_now()
    if config.log_dir is not None:
        config.log_dir.mkdir(parents=True, exist_ok=True)
        for target in config.targets:
            log_paths[target.role] = build_log_path(
                config.log_dir,
                target,
                session_time,
            )

    threads: list[threading.Thread] = []
    for target in config.targets:
        thread = threading.Thread(
            target=_log_target_worker,
            name=f"ents-log-{target.stream_name}",
            args=(
                target,
                log_paths.get(target.role),
                config,
                active_stop,
                active_factory,
                active_out,
                output_lock,
                use_color,
                active_now,
                line_callback,
            ),
            daemon=True,
        )
        thread.start()
        threads.append(thread)

    deadline = (
        time.monotonic() + config.duration_s if config.duration_s is not None else None
    )

    try:
        while not active_stop.is_set() and any(t.is_alive() for t in threads):
            wait_s = 0.2
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    active_stop.set()
                    break
                wait_s = min(wait_s, remaining)
            active_stop.wait(wait_s)
    except KeyboardInterrupt:
        active_stop.set()
    finally:
        active_stop.set()
        for thread in threads:
            thread.join()

    return log_paths


def get_available_ports(include_unconfigured: bool = False) -> list[PortMetadata]:
    """Return sorted metadata for currently detected serial ports.

    Args:
        include_unconfigured: When ``False``, omit placeholder platform ports
            whose description and hardware ID are both ``n/a``.

    Returns:
        List of ``PortMetadata`` entries sorted by OS device path.
    """
    ports = sorted(
        serial.tools.list_ports.comports(),
        key=lambda item: item.device,
    )
    results: list[PortMetadata] = []
    for port in ports:
        desc = port.description or "n/a"
        hwid = port.hwid or "n/a"
        if not include_unconfigured and desc == "n/a" and hwid == "n/a":
            continue
        results.append(
            PortMetadata(
                device=port.device,
                description=desc,
                hwid=hwid,
                serial_number=port.serial_number or None,
                location=port.location or None,
            )
        )
    return results


def print_available_ports(stream: TextIO | None = None) -> int:
    """Write detected serial ports and USB metadata to ``stream``.

    Args:
        stream: Destination text stream (defaults to ``sys.stdout``).

    Returns:
        Exit status code (always ``0``).
    """
    out = stream if stream is not None else sys.stdout
    ports = get_available_ports()
    if not ports:
        out.write("No serial ports detected.\n")
        return 0

    for port in ports:
        out.write(f"{port.device}\n")
        out.write(f"  Description: {port.description}\n")
        out.write(f"  Hardware ID: {port.hwid}\n")
        if port.serial_number:
            out.write(f"  Serial:      {port.serial_number}\n")
        if port.location:
            out.write(f"  Location:    {port.location}\n")
    return 0


def configure_log_parser(parser: argparse.ArgumentParser) -> None:
    """Populate CLI arguments for the ``ents log`` command.

    Args:
        parser: Subparser instance to configure.
    """
    parser.add_argument(
        "--stm32",
        type=str,
        default=None,
        help="Serial port for STM32 (e.g. /dev/ttyUSB0).",
    )
    parser.add_argument(
        "--esp32",
        type=str,
        default=None,
        help="Serial port for ESP32 (e.g. /dev/ttyUSB1).",
    )
    parser.add_argument(
        "-b",
        "--baud",
        type=int,
        default=DEFAULT_BAUDRATE,
        help=f"Serial baud rate (default: {DEFAULT_BAUDRATE}).",
    )
    parser.add_argument(
        "-n",
        "--node",
        type=str,
        default=None,
        help="Optional node label prefix for saved log filenames.",
    )
    parser.add_argument(
        "-o",
        "--log-dir",
        type=Path,
        default=None,
        help="Directory to save timestamped .txt log files.",
    )
    parser.add_argument(
        "--no-timestamps",
        "--no-line-timestamps",
        dest="no_timestamps",
        action="store_true",
        help="Disable per-line ISO-8601 timestamps.",
    )
    parser.add_argument(
        "--no-reconnect",
        action="store_true",
        help="Exit if a port is unavailable or disconnects.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI color highlighting in terminal output.",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Do not print serial lines to stdout (use with --log-dir).",
    )
    parser.add_argument(
        "-d",
        "--duration",
        type=float,
        default=None,
        help="Capture duration in seconds before exiting cleanly.",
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
        help="Enable debug logging on stderr.",
    )


def handle_log_cli(args: argparse.Namespace) -> int:
    """Execute the ``ents log`` command from parsed CLI arguments.

    Args:
        args: Parsed namespace from ``argparse``.

    Returns:
        Process exit status code (``0`` on success, ``1`` on error).
    """
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stderr,
    )

    if args.list_ports:
        return print_available_ports()

    targets: list[SerialTarget] = []
    try:
        if args.stm32 is not None:
            targets.append(SerialTarget(role="stm32", port=args.stm32, node=args.node))
        if args.esp32 is not None:
            targets.append(SerialTarget(role="esp32", port=args.esp32, node=args.node))
        config = SerialLogConfig(
            targets=tuple(targets),
            baudrate=args.baud,
            log_dir=args.log_dir,
            timestamp_lines=not args.no_timestamps,
            reconnect=not args.no_reconnect,
            stdout=not args.quiet,
            color=False if args.no_color else None,
            duration_s=args.duration,
        )
    except ValueError as exc:
        logger.error(
            "%s (use --list-ports to inspect connected devices)",
            exc,
        )
        return 1

    stop_event = threading.Event()
    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _handle_signal(_signum: int, _frame: FrameType | None) -> None:
        """Signal handler requesting clean serial logger shutdown."""
        stop_event.set()

    if is_main_thread:
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        logger.info(
            "Starting serial logger for %d stream(s) at %d baud; press Ctrl+C to stop",
            len(config.targets),
            config.baudrate,
        )
        run_serial_logger(config, stop_event=stop_event)
    finally:
        if is_main_thread:
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)

    return 0
