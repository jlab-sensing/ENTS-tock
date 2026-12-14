"""Load and record SMU power traces from Keithley CSV exports or SCPI."""

from __future__ import annotations

import csv
import logging
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from types import TracebackType
from typing import Self

import numpy as np
import serial

logger = logging.getLogger(__name__)

DEFAULT_SMU_TCP_PORT = 23
DEFAULT_SMU_BAUDRATE = 115200
DEFAULT_SOCKET_TIMEOUT = 5.0
DEFAULT_CURRENT_LIMIT_A = 0.1

_UNIT_SCALES: dict[str, tuple[str, float]] = {
    "watt dc": ("power", 1.0),
    "watt": ("power", 1.0),
    "watts": ("power", 1.0),
    "w": ("power", 1.0),
    "mw": ("power", 1e-3),
    "uw": ("power", 1e-6),
    "amp dc": ("current", 1.0),
    "amp": ("current", 1.0),
    "amps": ("current", 1.0),
    "a": ("current", 1.0),
    "ma": ("current", 1e-3),
    "ua": ("current", 1e-6),
    "volt dc": ("voltage", 1.0),
    "volt": ("voltage", 1.0),
    "volts": ("voltage", 1.0),
    "v": ("voltage", 1.0),
    "mv": ("voltage", 1e-3),
}

_TIME_COL_CANDIDATES = (
    "relative time",
    "relative_time",
    "relative_s",
    "elapsed_s",
    "elapsed",
    "time_s",
    "time",
    "timestamp",
    "ts",
    "datetime",
    "t",
)
_POWER_COL_SCALES: tuple[tuple[str, float], ...] = (
    ("power_w", 1.0),
    ("power (w)", 1.0),
    ("watts", 1.0),
    ("power_mw", 1e-3),
    ("power (mw)", 1e-3),
    ("power_uw", 1e-6),
    ("power", 1.0),
    ("reading", 1.0),
)
_VOLT_COL_SCALES: tuple[tuple[str, float], ...] = (
    ("voltage_v", 1.0),
    ("voltage (v)", 1.0),
    ("volts", 1.0),
    ("voltage_mv", 1e-3),
    ("voltage", 1.0),
    ("v", 1.0),
)
_CURR_COL_SCALES: tuple[tuple[str, float], ...] = (
    ("current_a", 1.0),
    ("current (a)", 1.0),
    ("amps", 1.0),
    ("current_ma", 1e-3),
    ("current (ma)", 1e-3),
    ("current_ua", 1e-6),
    ("current", 1.0),
    ("i", 1.0),
)


@dataclass(slots=True)
class SMUTrace:
    """Power, voltage, and current trace collected from an SMU.

    Attributes:
        relative_s: Sample offsets in seconds from ``base_time``.
        power_w: Power samples in watts.
        voltage_v: Optional voltage samples in volts.
        current_a: Optional current samples in amperes.
        base_time: Selected timezone-aware start timestamp for ``t = 0``.
        base_time_local: Local-timezone interpretation of Keithley clock.
        base_time_utc: UTC interpretation of Keithley epoch seconds.
        source_path: Path to the loaded CSV file, if loaded from disk.
        metadata: Header key-value pairs parsed from Keithley metadata rows.
    """

    relative_s: np.ndarray
    power_w: np.ndarray
    voltage_v: np.ndarray | None = None
    current_a: np.ndarray | None = None
    base_time: datetime | None = None
    base_time_local: datetime | None = None
    base_time_utc: datetime | None = None
    source_path: Path | None = None
    metadata: tuple[tuple[str, str], ...] = ()


def _local_tzinfo() -> tzinfo | None:
    """Return the system's current local ``tzinfo``."""
    return datetime.now().astimezone().tzinfo


def _parse_keithley_base_times(
    meta: dict[str, str],
) -> tuple[datetime | None, datetime | None]:
    """Extract local and UTC candidate start timestamps from Keithley metadata.

    Keithley 2450 buffer exports record ``Base Time Seconds`` using the
    instrument's internal clock (typically local wall time treated as Unix
    epoch) alongside a human-readable ``Base Time`` string without timezone.
    Returning both interpretations enables automatic matching against host
    serial capture timestamps.

    Args:
        meta: Key-value metadata parsed above the CSV column header.

    Returns:
        Tuple ``(base_time_local, base_time_utc)``.
    """
    local_tz = _local_tzinfo()
    base_local: datetime | None = None
    base_utc: datetime | None = None

    sec_raw = meta.get("Base Time Seconds")
    frac_raw = meta.get("Base Time Fractional", "0")
    if sec_raw is not None:
        try:
            sec_val = int(sec_raw)
            frac_val = float(frac_raw)
            naive_wall = datetime.fromtimestamp(
                sec_val,
                tz=UTC,
            ).replace(tzinfo=None) + timedelta(seconds=frac_val)
            base_local = naive_wall.replace(tzinfo=local_tz)
            base_utc = (
                datetime.fromtimestamp(sec_val, tz=UTC) + timedelta(seconds=frac_val)
            ).astimezone(local_tz)
        except (ValueError, OverflowError):
            pass

    if base_local is None and "Base Time" in meta:
        raw_bt = meta["Base Time"].strip()
        # Keithley formats fractional seconds to 9 digits; truncate to 6.
        if "." in raw_bt:
            head, tail = raw_bt.split(".", 1)
            raw_bt = f"{head}.{tail[:6]}"
        for fmt in ("%m/%d/%Y %H:%M:%S.%f", "%m/%d/%Y %H:%M:%S"):
            try:
                naive = datetime.strptime(raw_bt, fmt)
                base_local = naive.replace(tzinfo=local_tz)
                break
            except ValueError:
                continue

    return base_local, base_utc


def _scale_for_unit(unit: str) -> tuple[str, float] | None:
    """Map an SMU unit string to ``(quantity, scale_to_si)``."""
    return _UNIT_SCALES.get(unit.strip().lower())


def _find_keithley_header(
    rows: list[list[str]],
) -> tuple[int, dict[str, str]] | None:
    """Locate a Keithley ``Reading,...,Relative Time`` header and metadata."""
    meta: dict[str, str] = {}
    for idx, row in enumerate(rows[:25]):
        if not row:
            continue
        stripped = [cell.strip() for cell in row]
        if "Reading" in stripped and "Relative Time" in stripped:
            return idx, meta
        if len(stripped) >= 2 and stripped[0]:
            meta[stripped[0]] = stripped[1]
    return None


def _load_keithley_csv(
    rows: list[list[str]],
    header_idx: int,
    meta: dict[str, str],
    path: Path,
    tz_mode: str,
    base_time_override: datetime | None,
) -> SMUTrace:
    """Parse a Keithley 2450 buffer CSV table into an ``SMUTrace``."""
    header = [col.strip() for col in rows[header_idx]]
    reading_idx = header.index("Reading")
    rel_idx = header.index("Relative Time")

    unit_indices = [i for i, col in enumerate(header) if col == "Unit"]
    reading_unit_idx = next(
        (i for i in unit_indices if i > reading_idx),
        None,
    )
    value_idx = header.index("Value") if "Value" in header else None
    value_unit_idx = (
        next((i for i in unit_indices if i > value_idx), None)
        if value_idx is not None
        else None
    )

    rel_times: list[float] = []
    powers: list[float] = []
    volts: list[float] = []
    currs: list[float] = []
    has_v = False
    has_i = False

    for row in rows[header_idx + 1 :]:
        if not row or len(row) <= max(reading_idx, rel_idx):
            continue
        try:
            reading = float(row[reading_idx])
            rel_s = float(row[rel_idx])
        except ValueError:
            continue

        r_unit = (
            row[reading_unit_idx]
            if reading_unit_idx is not None and reading_unit_idx < len(row)
            else "Watt DC"
        )
        r_info = _scale_for_unit(r_unit) or ("power", 1.0)
        r_kind, r_scale = r_info
        r_si = reading * r_scale

        v_si: float | None = None
        v_kind: str | None = None
        if value_idx is not None and value_idx < len(row):
            try:
                raw_val = float(row[value_idx])
                v_unit = (
                    row[value_unit_idx]
                    if value_unit_idx is not None and value_unit_idx < len(row)
                    else "Volt DC"
                )
                v_info = _scale_for_unit(v_unit) or ("voltage", 1.0)
                v_kind, v_scale = v_info
                v_si = raw_val * v_scale
            except ValueError:
                v_si = None

        voltage_val = float("nan")
        current_val = float("nan")
        power_val = float("nan")

        if r_kind == "power":
            power_val = r_si
            if v_kind == "voltage" and v_si is not None:
                voltage_val = v_si
                has_v = True
                if v_si != 0.0:
                    current_val = power_val / v_si
                    has_i = True
            elif v_kind == "current" and v_si is not None:
                current_val = v_si
                has_i = True
                if v_si != 0.0:
                    voltage_val = power_val / v_si
                    has_v = True
        elif r_kind == "current":
            current_val = r_si
            has_i = True
            if v_kind == "voltage" and v_si is not None:
                voltage_val = v_si
                has_v = True
                power_val = voltage_val * current_val
        elif r_kind == "voltage":
            voltage_val = r_si
            has_v = True
            if v_kind == "current" and v_si is not None:
                current_val = v_si
                has_i = True
                power_val = voltage_val * current_val

        if np.isnan(power_val):
            msg = (
                f"Cannot derive power in {path}: Reading unit={r_unit!r}, "
                "Value missing or incompatible."
            )
            raise ValueError(msg)

        rel_times.append(rel_s)
        powers.append(power_val)
        volts.append(voltage_val)
        currs.append(current_val)

    if not rel_times:
        msg = f"No numeric SMU samples found in {path}"
        raise ValueError(msg)

    rel_arr = np.asarray(rel_times, dtype=np.float64)
    pow_arr = np.asarray(powers, dtype=np.float64)
    order = np.argsort(rel_arr, kind="stable")

    base_local, base_utc = _parse_keithley_base_times(meta)
    if base_time_override is not None:
        chosen_base = base_time_override
    elif tz_mode == "utc":
        chosen_base = base_utc or base_local
    else:
        chosen_base = base_local or base_utc

    return SMUTrace(
        relative_s=rel_arr[order],
        power_w=pow_arr[order],
        voltage_v=np.asarray(volts, dtype=np.float64)[order] if has_v else None,
        current_a=np.asarray(currs, dtype=np.float64)[order] if has_i else None,
        base_time=chosen_base,
        base_time_local=base_local,
        base_time_utc=base_utc,
        source_path=path,
        metadata=tuple(sorted(meta.items())),
    )


def _find_scaled_col(
    lower_header: dict[str, int],
    candidates: tuple[tuple[str, float], ...],
) -> tuple[int, float] | None:
    """Find first matching column index and unit scale factor."""
    for name, scale in candidates:
        if name in lower_header:
            return lower_header[name], scale
    return None


def _parse_time_column(values: list[str]) -> tuple[np.ndarray, datetime | None]:
    """Parse numeric relative/epoch timestamps or ISO-8601 strings."""
    local_tz = _local_tzinfo()
    try:
        nums = np.asarray([float(v) for v in values], dtype=np.float64)
        # Heuristic: values >= 1e9 represent Unix epoch seconds.
        if nums.size > 0 and np.nanmin(nums) >= 1_000_000_000.0:
            t0 = float(nums[0])
            base_dt = datetime.fromtimestamp(t0, tz=UTC).astimezone(local_tz)
            return nums - t0, base_dt
        return nums - float(nums[0]), None
    except ValueError:
        dts: list[datetime] = []
        for raw in values:
            dt = datetime.fromisoformat(raw.strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=local_tz)
            dts.append(dt)
        base_dt = dts[0]
        rel = np.asarray(
            [(dt - base_dt).total_seconds() for dt in dts],
            dtype=np.float64,
        )
        return rel, base_dt


def _load_generic_csv(
    rows: list[list[str]],
    path: Path,
    base_time_override: datetime | None,
) -> SMUTrace:
    """Parse a generic tabular CSV trace into an ``SMUTrace``."""
    header = [col.strip() for col in rows[0]]
    lower_header = {col.lower(): idx for idx, col in enumerate(header)}

    time_idx = next(
        (lower_header[c] for c in _TIME_COL_CANDIDATES if c in lower_header),
        None,
    )
    if time_idx is None:
        msg = (
            f"Missing time column in {path}; expected one of "
            f"{_TIME_COL_CANDIDATES}, got {header}"
        )
        raise ValueError(msg)

    power_col = _find_scaled_col(lower_header, _POWER_COL_SCALES)
    volt_col = _find_scaled_col(lower_header, _VOLT_COL_SCALES)
    curr_col = _find_scaled_col(lower_header, _CURR_COL_SCALES)
    if power_col is None and (volt_col is None or curr_col is None):
        msg = (
            f"CSV {path} must contain a power column or both voltage and "
            f"current columns; got {header}"
        )
        raise ValueError(msg)

    raw_times: list[str] = []
    powers: list[float] = []
    volts: list[float] = []
    currs: list[float] = []

    for row in rows[1:]:
        if not row or len(row) <= time_idx or not row[time_idx].strip():
            continue
        try:
            v_val = (
                float(row[volt_col[0]]) * volt_col[1]
                if volt_col is not None and volt_col[0] < len(row)
                else float("nan")
            )
            i_val = (
                float(row[curr_col[0]]) * curr_col[1]
                if curr_col is not None and curr_col[0] < len(row)
                else float("nan")
            )
            p_val = (
                float(row[power_col[0]]) * power_col[1]
                if power_col is not None and power_col[0] < len(row)
                else v_val * i_val
            )
        except ValueError:
            continue

        if np.isnan(p_val):
            continue
        raw_times.append(row[time_idx])
        powers.append(p_val)
        volts.append(v_val)
        currs.append(i_val)

    if not raw_times:
        msg = f"No valid SMU data rows found in {path}"
        raise ValueError(msg)

    rel_arr, detected_base = _parse_time_column(raw_times)
    if detected_base is None:
        ts_idx = next(
            (
                lower_header[c]
                for c in ("timestamp", "ts", "datetime")
                if c in lower_header and lower_header[c] != time_idx
            ),
            None,
        )
        if ts_idx is not None:
            for row in rows[1:]:
                if len(row) > ts_idx and row[ts_idx].strip():
                    try:
                        _, detected_base = _parse_time_column([row[ts_idx]])
                    except ValueError:
                        detected_base = None
                    break
    order = np.argsort(rel_arr, kind="stable")
    chosen_base = base_time_override or detected_base

    return SMUTrace(
        relative_s=rel_arr[order],
        power_w=np.asarray(powers, dtype=np.float64)[order],
        voltage_v=(
            np.asarray(volts, dtype=np.float64)[order] if volt_col is not None else None
        ),
        current_a=(
            np.asarray(currs, dtype=np.float64)[order] if curr_col is not None else None
        ),
        base_time=chosen_base,
        base_time_local=chosen_base,
        base_time_utc=None,
        source_path=path,
    )


def load_smu_trace(
    path: Path,
    tz_mode: str = "auto",
    base_time_override: datetime | None = None,
) -> SMUTrace:
    """Load an SMU power trace CSV file (Keithley 2450 or generic CSV).

    Args:
        path: Path to the CSV file.
        tz_mode: How to interpret Keithley ``Base Time`` metadata (``auto``,
            ``local``, or ``utc``).
        base_time_override: Explicit start timestamp overriding file metadata.

    Returns:
        Normalized ``SMUTrace`` containing SI units (seconds, watts, volts,
        amperes).

    Raises:
        FileNotFoundError: If ``path`` does not exist.
        ValueError: If the file cannot be parsed or lacks required columns.
    """
    with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        rows = list(csv.reader(f))

    if not rows:
        msg = f"SMU CSV file is empty: {path}"
        raise ValueError(msg)

    keithley = _find_keithley_header(rows)
    if keithley is not None:
        header_idx, meta = keithley
        return _load_keithley_csv(
            rows=rows,
            header_idx=header_idx,
            meta=meta,
            path=path,
            tz_mode=tz_mode,
            base_time_override=base_time_override,
        )

    return _load_generic_csv(
        rows=rows,
        path=path,
        base_time_override=base_time_override,
    )


def save_smu_csv(trace: SMUTrace, path: Path) -> Path:
    """Save an ``SMUTrace`` to a clean UTF-8 CSV file.

    Args:
        trace: Power trace to persist.
        path: Destination CSV path.

    Returns:
        Path written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            ["timestamp", "relative_s", "power_w", "voltage_v", "current_a"]
        )
        for idx in range(len(trace.relative_s)):
            rel = float(trace.relative_s[idx])
            ts_str = (
                (trace.base_time + timedelta(seconds=rel)).isoformat(
                    timespec="microseconds"
                )
                if trace.base_time is not None
                else ""
            )
            v_str = (
                f"{float(trace.voltage_v[idx]):.9g}"
                if trace.voltage_v is not None
                else ""
            )
            i_str = (
                f"{float(trace.current_a[idx]):.9g}"
                if trace.current_a is not None
                else ""
            )
            p_str = f"{float(trace.power_w[idx]):.9g}"
            writer.writerow([ts_str, f"{rel:.9f}", p_str, v_str, i_str])
    return path


class SMUClient:
    """SCPI client for recording live power traces from a Keithley SMU.

    Inspired by the legacy ``SMULANController`` and ``SMUSerialController``
    classes in ``ents.calibrate.recorder``, using safe line-buffered I/O and
    explicit context management.
    """

    def __init__(
        self,
        send_fn: Callable[[bytes], None],
        recv_fn: Callable[[int], bytes],
        close_fn: Callable[[], None],
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        """Initialize an SMU SCPI client around byte transport callbacks.

        Args:
            send_fn: Callable sending raw SCPI bytes to the instrument.
            recv_fn: Callable receiving up to ``n`` bytes from the instrument.
            close_fn: Callable closing the underlying transport.
            now_fn: Optional clock callable returning timezone-aware datetimes.
        """
        self._send = send_fn
        self._recv = recv_fn
        self._close = close_fn
        self._now = (
            now_fn if now_fn is not None else lambda: datetime.now().astimezone()
        )
        self._raw_buf = bytearray()
        self._rx_buf = bytearray()
        self._closed = False
        self._output_enabled = False
        self._keithley_2450_read = False

    @classmethod
    def from_tcp(
        cls,
        host: str,
        port: int = DEFAULT_SMU_TCP_PORT,
        timeout: float = DEFAULT_SOCKET_TIMEOUT,
        now_fn: Callable[[], datetime] | None = None,
    ) -> SMUClient:
        """Connect to a Keithley SMU over TCP/LAN.

        Args:
            host: SMU IP address or hostname.
            port: TCP port (default ``23``).
            timeout: Socket timeout in seconds.
            now_fn: Optional clock callable for sample timestamps.

        Returns:
            Connected ``SMUClient`` instance.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((host, port))
        return cls(
            send_fn=sock.sendall,
            recv_fn=sock.recv,
            close_fn=sock.close,
            now_fn=now_fn,
        )

    @classmethod
    def from_serial(
        cls,
        port: str,
        baudrate: int = DEFAULT_SMU_BAUDRATE,
        timeout: float = DEFAULT_SOCKET_TIMEOUT,
        now_fn: Callable[[], datetime] | None = None,
    ) -> SMUClient:
        """Connect to a Keithley SMU over an RS-232/USB serial port.

        Args:
            port: Serial port path.
            baudrate: Serial baud rate.
            timeout: Read timeout in seconds.
            now_fn: Optional clock callable for sample timestamps.

        Returns:
            Connected ``SMUClient`` instance.
        """
        ser = serial.Serial(port=port, baudrate=baudrate, timeout=timeout)
        return cls(
            send_fn=lambda data: _write_all_serial(ser, data),
            recv_fn=ser.read,
            close_fn=ser.close,
            now_fn=now_fn,
        )

    def __enter__(self) -> Self:
        """Enter the SMU client context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Disable output if active and close the underlying connection."""
        self.close()

    def write(self, command: str) -> None:
        """Send a single SCPI command line to the instrument.

        Args:
            command: SCPI command without trailing newline.
        """
        payload = f"{command.rstrip()}\n".encode("ascii")
        self._send(payload)

    def _readline(self) -> str:
        """Read a single newline-terminated SCPI response line."""
        while True:
            _strip_telnet_iac(self._raw_buf, self._rx_buf)
            idx = self._rx_buf.find(b"\n")
            if idx != -1:
                raw = bytes(self._rx_buf[:idx])
                del self._rx_buf[: idx + 1]
                return raw.decode("ascii", errors="replace").strip()
            chunk = self._recv(4096)
            if not chunk:
                _strip_telnet_iac(self._raw_buf, self._rx_buf)
                if self._rx_buf:
                    raw = bytes(self._rx_buf)
                    self._rx_buf.clear()
                    return raw.decode("ascii", errors="replace").strip()
                msg = "SMU connection closed before response newline"
                raise ConnectionError(msg)
            self._raw_buf.extend(chunk)

    def query(self, command: str) -> str:
        """Send an SCPI query and return the stripped response line.

        Args:
            command: SCPI query string (for example ``*IDN?``).

        Returns:
            Decoded response text.
        """
        self.write(command)
        return self._readline()

    def identify(self) -> str:
        """Query the instrument identification string via ``*IDN?``."""
        return self.query("*IDN?")

    def configure_voltage_source(
        self,
        voltage_v: float,
        current_limit_a: float = DEFAULT_CURRENT_LIMIT_A,
    ) -> None:
        """Configure the SMU to source constant voltage and measure V/I.

        Args:
            voltage_v: Constant source voltage in volts.
            current_limit_a: Current compliance limit in amperes.
        """
        self.write("*RST")
        self.write(":SOUR:FUNC VOLT")
        self.write(":SOUR:VOLT:MODE FIXED")
        self.write(f":SOUR:VOLT:LEV {voltage_v}")
        self.write(f":SENS:CURR:PROT {current_limit_a}")
        self.write(":SENS:CURR:RANGE:AUTO ON")
        self.write(":SENS:FUNC:OFF:ALL")
        self.write(':SENS:FUNC:ON "VOLT"')
        self.write(':SENS:FUNC:ON "CURR"')
        self.write(":FORM:ELEM VOLT,CURR")

    def output_on(self) -> None:
        """Enable SMU output."""
        self.write(":OUTP ON")
        self._output_enabled = True

    def output_off(self) -> None:
        """Disable SMU output."""
        self.write(":OUTP OFF")
        self._output_enabled = False

    def read_sample(self) -> tuple[datetime, float, float, float]:
        """Acquire one voltage/current reading and compute instantaneous power.

        Returns:
            Tuple ``(timestamp, voltage_v, current_a, power_w)``.

        Raises:
            ValueError: If the instrument reply does not contain two floats.
        """
        cmd = (
            ':READ? "defbuffer1", SOUR, READ' if self._keithley_2450_read else ":READ?"
        )
        reply = self.query(cmd)
        ts = self._now()
        parts = [part.strip() for part in reply.split(",") if part.strip()]
        if len(parts) == 1 and not self._keithley_2450_read:
            # Keithley 2450 native SCPI returns only the primary reading for
            # bare :READ?; fetch SOUR+READ from defbuffer1 and use 2450 syntax
            # for subsequent samples.
            self._keithley_2450_read = True
            fetch_reply = self.query(':FETC? "defbuffer1", SOUR, READ')
            parts = [part.strip() for part in fetch_reply.split(",") if part.strip()]
        if len(parts) < 2:
            msg = f"Unexpected SMU :READ? response: {reply!r}"
            raise ValueError(msg)
        voltage_v = float(parts[0])
        current_a = float(parts[1])
        return ts, voltage_v, current_a, voltage_v * current_a

    def record_trace(
        self,
        duration_s: float | None = None,
        stop_event: threading.Event | None = None,
        interval_s: float = 0.0,
    ) -> SMUTrace:
        """Continuously sample voltage, current, and power into an ``SMUTrace``.

        Args:
            duration_s: Optional capture duration in seconds.
            stop_event: Optional external event used to stop recording early.
            interval_s: Optional sleep interval between ``:READ?`` queries.

        Returns:
            Recorded ``SMUTrace``.
        """
        active_stop = stop_event or threading.Event()
        timestamps: list[datetime] = []
        volts: list[float] = []
        currs: list[float] = []
        powers: list[float] = []

        deadline = time.monotonic() + duration_s if duration_s is not None else None
        while not active_stop.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                break
            ts, v_val, i_val, p_val = self.read_sample()
            timestamps.append(ts)
            volts.append(v_val)
            currs.append(i_val)
            powers.append(p_val)
            if interval_s > 0.0 and active_stop.wait(interval_s):
                break

        if not timestamps:
            msg = "SMU trace capture produced zero samples"
            raise ValueError(msg)

        base_dt = timestamps[0]
        rel = np.asarray(
            [(ts - base_dt).total_seconds() for ts in timestamps],
            dtype=np.float64,
        )
        return SMUTrace(
            relative_s=rel,
            power_w=np.asarray(powers, dtype=np.float64),
            voltage_v=np.asarray(volts, dtype=np.float64),
            current_a=np.asarray(currs, dtype=np.float64),
            base_time=base_dt,
            base_time_local=base_dt,
            base_time_utc=None,
        )

    def close(self) -> None:
        """Turn off SMU output if enabled and close the transport."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._output_enabled:
                self.output_off()
        except OSError:
            pass
        finally:
            self._close()


def _strip_telnet_iac(raw: bytearray, clean: bytearray) -> None:
    """Move SCPI bytes from ``raw`` into ``clean``, filtering Telnet IAC commands."""
    i = 0
    n = len(raw)
    while i < n:
        byte = raw[i]
        if byte != 0xFF:
            clean.append(byte)
            i += 1
            continue
        if i + 1 >= n:
            break
        cmd = raw[i + 1]
        if cmd == 0xFF:
            clean.append(0xFF)
            i += 2
        elif cmd in (0xFB, 0xFC, 0xFD, 0xFE):
            if i + 2 >= n:
                break
            i += 3
        elif cmd == 0xFA:
            se_end = -1
            j = i + 2
            while j + 1 < n:
                if raw[j] == 0xFF and raw[j + 1] == 0xF0:
                    se_end = j + 2
                    break
                j += 1
            if se_end < 0:
                break
            i = se_end
        else:
            i += 2
    del raw[:i]


def _write_all_serial(ser: serial.Serial, data: bytes) -> None:
    """Write ``data`` to a serial port and flush."""
    ser.write(data)
    ser.flush()


def parse_host_port(
    spec: str,
    default_port: int = DEFAULT_SMU_TCP_PORT,
) -> tuple[str, int]:
    """Parse ``host[:port]`` into ``(host, port)``.

    Args:
        spec: Hostname or ``host:port`` string.
        default_port: Port used when ``:port`` is omitted.

    Returns:
        Tuple ``(host, port)``.

    Raises:
        ValueError: If the host is empty or port is invalid.
    """
    text = spec.strip()
    if not text:
        msg = "SMU host specification cannot be empty"
        raise ValueError(msg)
    if ":" in text:
        host, port_str = text.rsplit(":", 1)
        if not host.strip():
            msg = f"Missing hostname in {spec!r}"
            raise ValueError(msg)
        port = int(port_str)
        if port <= 0 or port > 65535:
            msg = f"Invalid TCP port in {spec!r}"
            raise ValueError(msg)
        return host.strip(), port
    return text, default_port
