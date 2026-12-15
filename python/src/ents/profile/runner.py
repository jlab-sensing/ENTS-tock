"""CLI argument configuration and runner for ``ents profile``."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from datetime import datetime
from pathlib import Path
from types import FrameType

from ..log.serial import (
    DEFAULT_BAUDRATE,
    SerialLogConfig,
    SerialTarget,
    run_serial_logger,
)
from .parser import (
    ProfileTrace,
    parse_profile_files,
    parse_profile_lines,
    parse_timestamp,
)
from .smu import (
    DEFAULT_CURRENT_LIMIT_A,
    SMUClient,
    SMUTrace,
    load_smu_trace,
    parse_host_port,
    save_smu_csv,
)
from .stats import (
    compute_profile_summary,
    export_summary,
    format_summary_report,
)
from .sync import SYNC_MODES, SyncedSMUTrace, sync_smu_trace

logger = logging.getLogger(__name__)


def configure_profile_parser(parser: argparse.ArgumentParser) -> None:
    """Populate CLI arguments for the ``ents profile`` command.

    Args:
        parser: Subparser instance to configure.
    """
    parser.add_argument(
        "inputs",
        nargs="*",
        type=str,
        help="Serial log file path(s), or '-' to read from stdin.",
    )
    parser.add_argument(
        "--port",
        "--stm32",
        dest="stm32",
        type=str,
        default=None,
        help="Live STM32 serial port to capture from when no files are given.",
    )
    parser.add_argument(
        "--esp32",
        type=str,
        default=None,
        help="Optional live ESP32 serial port to capture alongside STM32.",
    )
    parser.add_argument(
        "-b",
        "--baud",
        type=int,
        default=DEFAULT_BAUDRATE,
        help=f"Live capture serial baud rate (default: {DEFAULT_BAUDRATE}).",
    )
    parser.add_argument(
        "-d",
        "--duration",
        type=float,
        default=None,
        help="Live capture duration in seconds (default: wait for Ctrl+C).",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=None,
        help="Optional directory to save captured live serial log(s).",
    )
    parser.add_argument(
        "-p",
        "--prefix",
        nargs="+",
        default=None,
        help="Filter profile events/spans by prefix (e.g. --prefix PWR TIME).",
    )
    parser.add_argument(
        "--smu",
        type=Path,
        default=None,
        help="Path to collected SMU power trace CSV (Keithley or generic).",
    )
    parser.add_argument(
        "--smu-host",
        type=str,
        default=None,
        help="Live SMU TCP address (host or host:port, default port 23).",
    )
    parser.add_argument(
        "--smu-serial",
        type=str,
        default=None,
        help="Live SMU serial port path.",
    )
    parser.add_argument(
        "--smu-voltage",
        type=float,
        default=None,
        help="Source voltage (V) when recording live from an SMU.",
    )
    parser.add_argument(
        "--smu-current-limit",
        type=float,
        default=DEFAULT_CURRENT_LIMIT_A,
        help=(
            "Current compliance limit (A) for live SMU voltage source "
            f"(default: {DEFAULT_CURRENT_LIMIT_A})."
        ),
    )
    parser.add_argument(
        "--smu-interval",
        type=float,
        default=0.0,
        help="Minimum interval (s) between live SMU samples (default: 0).",
    )
    parser.add_argument(
        "--smu-save",
        type=Path,
        default=None,
        help="Optional CSV output path to save a live-recorded SMU trace.",
    )
    parser.add_argument(
        "--sync-mode",
        choices=list(SYNC_MODES),
        default="auto",
        help="Time synchronization mode between SMU and serial logs.",
    )
    parser.add_argument(
        "--time-offset",
        type=float,
        default=0.0,
        help="Manual time shift in seconds added to SMU timestamps.",
    )
    parser.add_argument(
        "--sync-event",
        type=str,
        default=None,
        help=(
            "Target event PREFIX:NAME[:START|END] for anchor or edge sync "
            "(default: first START event)."
        ),
    )
    parser.add_argument(
        "--sync-smu-time",
        type=str,
        default=None,
        help=(
            "SMU relative seconds or ISO timestamp corresponding to "
            "--sync-event (used with --sync-mode anchor)."
        ),
    )
    parser.add_argument(
        "--power-threshold",
        type=float,
        default=None,
        help="Power threshold (W) for rising-edge time sync.",
    )
    parser.add_argument(
        "--smu-tz",
        choices=["auto", "local", "utc"],
        default="auto",
        help="Interpretation of Keithley Base Time metadata (default: auto).",
    )
    parser.add_argument(
        "--smu-base-time",
        type=str,
        default=None,
        help="Explicit ISO-8601 start timestamp overriding SMU file metadata.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Save profile plot image to path (e.g. profile.png).",
    )
    parser.add_argument(
        "--stats-out",
        type=Path,
        default=None,
        help="Export computed statistics to CSV or JSON.",
    )
    parser.add_argument(
        "--no-plot",
        action="store_true",
        help="Print statistics only without creating a plot.",
    )
    parser.add_argument(
        "--no-show",
        action="store_true",
        help="Do not open an interactive Matplotlib plot window.",
    )
    parser.add_argument(
        "--title",
        type=str,
        default=None,
        help="Custom title for the generated profile figure.",
    )
    parser.add_argument(
        "--full-trace",
        action="store_true",
        help="Plot the full SMU trace span instead of zooming to tasks.",
    )
    parser.add_argument(
        "--no-calib",
        action="store_true",
        help="Do not subtract CALIB print overhead from task durations.",
    )
    parser.add_argument(
        "--calib-overhead",
        type=float,
        default=None,
        help="Override per-print serial overhead in milliseconds.",
    )
    parser.add_argument(
        "--include-calib",
        action="store_true",
        help="Include CALIB spans in plotted/summarized prefixes.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging on stderr.",
    )


def _capture_live_session(
    args: argparse.Namespace,
) -> tuple[ProfileTrace, SMUTrace | None]:
    """Capture live serial logs and optional live SMU trace concurrently."""
    targets: list[SerialTarget] = []
    if args.stm32 is not None:
        targets.append(SerialTarget(role="stm32", port=args.stm32))
    if args.esp32 is not None:
        targets.append(SerialTarget(role="esp32", port=args.esp32))

    config = SerialLogConfig(
        targets=tuple(targets),
        baudrate=args.baud,
        log_dir=args.log_dir,
        timestamp_lines=True,
        reconnect=True,
        stdout=False,
        duration_s=args.duration,
    )

    captured_lines: list[str] = []
    lines_lock = threading.Lock()

    def _collect(role: str, ts: datetime, line: str) -> None:
        stamp = ts.isoformat(timespec="microseconds")
        with lines_lock:
            captured_lines.append(f"[{stamp}] [{role}] {line}")

    stop_event = threading.Event()
    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _handle_signal(_signum: int, _frame: FrameType | None) -> None:
        stop_event.set()

    if is_main_thread:
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

    smu_trace_holder: list[SMUTrace] = []
    smu_error_holder: list[BaseException] = []
    smu_thread: threading.Thread | None = None

    def _run_smu() -> None:
        try:
            if args.smu_host is not None:
                host, port = parse_host_port(args.smu_host)
                client = SMUClient.from_tcp(host, port)
            else:
                client = SMUClient.from_serial(args.smu_serial)
            with client:
                if args.smu_voltage is not None:
                    client.configure_voltage_source(
                        args.smu_voltage,
                        current_limit_a=args.smu_current_limit,
                    )
                    client.output_on()
                trace = client.record_trace(
                    duration_s=args.duration,
                    stop_event=stop_event,
                    interval_s=args.smu_interval,
                )
                smu_trace_holder.append(trace)
        except BaseException as exc:  # noqa: BLE001
            smu_error_holder.append(exc)

    try:
        if args.smu_host is not None or args.smu_serial is not None:
            smu_thread = threading.Thread(
                target=_run_smu,
                name="ents-profile-smu",
                daemon=True,
            )
            smu_thread.start()

        logger.info(
            "Capturing live serial profile from %d stream(s); press Ctrl+C to stop",
            len(config.targets),
        )
        run_serial_logger(
            config,
            stop_event=stop_event,
            line_callback=_collect,
        )
    finally:
        stop_event.set()
        if smu_thread is not None:
            smu_thread.join()
        if is_main_thread:
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)

    if smu_error_holder:
        raise smu_error_holder[0]

    smu_trace = smu_trace_holder[0] if smu_trace_holder else None
    if smu_trace is not None and args.smu_save is not None:
        save_smu_csv(smu_trace, args.smu_save)
        logger.info("Saved SMU trace to %s", args.smu_save)

    calib_overhead_s = (
        args.calib_overhead / 1000.0
        if getattr(args, "calib_overhead", None) is not None
        else None
    )
    profile = parse_profile_lines(
        captured_lines,
        prefixes=args.prefix,
        use_calib=not getattr(args, "no_calib", False),
        calib_overhead_s=calib_overhead_s,
        include_calib=getattr(args, "include_calib", False),
    )
    return profile, smu_trace


def handle_profile_cli(args: argparse.Namespace) -> int:
    """Execute the ``ents profile`` command from parsed CLI arguments.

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

    if args.inputs and (args.stm32 is not None or args.esp32 is not None):
        logger.error("Pass either log files or live ports (--stm32/--esp32), not both.")
        return 1

    if args.smu is not None and (
        args.smu_host is not None or args.smu_serial is not None
    ):
        logger.error(
            "Pass either --smu <csv> or live SMU options (--smu-host / "
            "--smu-serial), not both."
        )
        return 1

    if args.smu_host is not None and args.smu_serial is not None:
        logger.error("Pass only one of --smu-host or --smu-serial.")
        return 1

    if not args.inputs and args.stm32 is None and args.esp32 is None:
        logger.error(
            "Provide serial log file(s), '-' for stdin, or --port/--stm32 "
            "for live capture."
        )
        return 1

    calib_overhead_s = (
        args.calib_overhead / 1000.0
        if getattr(args, "calib_overhead", None) is not None
        else None
    )
    use_calib = not getattr(args, "no_calib", False)
    include_calib = getattr(args, "include_calib", False)

    smu_trace: SMUTrace | None = None
    try:
        if args.inputs:
            if args.inputs == ["-"]:
                profile = parse_profile_lines(
                    sys.stdin.read().splitlines(),
                    prefixes=args.prefix,
                    use_calib=use_calib,
                    calib_overhead_s=calib_overhead_s,
                    include_calib=include_calib,
                )
            else:
                if "-" in args.inputs:
                    logger.error("'-' stdin cannot be combined with file paths.")
                    return 1
                paths = [Path(p) for p in args.inputs]
                profile = parse_profile_files(
                    paths,
                    prefixes=args.prefix,
                    use_calib=use_calib,
                    calib_overhead_s=calib_overhead_s,
                    include_calib=include_calib,
                )
        else:
            profile, smu_trace = _capture_live_session(args)

        if args.smu is not None:
            base_override = None
            if args.smu_base_time is not None:
                base_override = parse_timestamp(args.smu_base_time)
                if base_override is None:
                    logger.error(
                        "Invalid --smu-base-time ISO timestamp: %r",
                        args.smu_base_time,
                    )
                    return 1
            smu_trace = load_smu_trace(
                args.smu,
                tz_mode=args.smu_tz,
                base_time_override=base_override,
            )

        has_live_smu = args.smu_host is not None or args.smu_serial is not None
        if has_live_smu and args.inputs:
            if args.duration is None:
                logger.error(
                    "--duration is required when recording live SMU alongside "
                    "offline log files."
                )
                return 1
            if args.smu_host is not None:
                host, port = parse_host_port(args.smu_host)
                client = SMUClient.from_tcp(host, port)
            else:
                client = SMUClient.from_serial(args.smu_serial)
            with client:
                if args.smu_voltage is not None:
                    client.configure_voltage_source(
                        args.smu_voltage,
                        current_limit_a=args.smu_current_limit,
                    )
                    client.output_on()
                smu_trace = client.record_trace(
                    duration_s=args.duration,
                    interval_s=args.smu_interval,
                )
            if args.smu_save is not None:
                save_smu_csv(smu_trace, args.smu_save)

        synced_smu: SyncedSMUTrace | None = None
        if smu_trace is not None:
            synced_smu = sync_smu_trace(
                profile=profile,
                smu=smu_trace,
                mode=args.sync_mode,
                time_offset_s=args.time_offset,
                sync_event=args.sync_event,
                sync_smu_time=args.sync_smu_time,
                power_threshold_w=args.power_threshold,
                tz_mode=args.smu_tz,
            )
    except (FileNotFoundError, ValueError, OSError, ConnectionError) as exc:
        logger.error("%s", exc)
        return 1

    summary = compute_profile_summary(profile, synced_smu=synced_smu)
    sys.stdout.write(format_summary_report(summary) + "\n")
    sys.stdout.flush()

    if args.stats_out is not None:
        export_summary(summary, args.stats_out)
        logger.info("Exported statistics to %s", args.stats_out)

    if not args.no_plot:
        if not summary.trace.spans and synced_smu is None:
            logger.warning("No spans or SMU data available to plot.")
            return 0
        from .plots import plot_profile

        plot_profile(
            summary=summary,
            synced_smu=synced_smu,
            output_path=args.output,
            show=not args.no_show,
            title=args.title,
            full_trace=getattr(args, "full_trace", False),
        )

    return 0
