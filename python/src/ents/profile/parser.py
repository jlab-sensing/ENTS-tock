"""Parse serial profiler output into events and paired task execution spans."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

CALIB_PREFIX = "CALIB"

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_BRACKET_PREFIX_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(.*)$")
_PROFILE_RE = re.compile(r"\bPROFILE\s+(.+?):(\d+)\s+(\S+)\s+(.+?)\s+(START|END)\b")
_REBOOT_MARKERS = (
    "Initialization complete. Entering main loop...",
    "ESP-ROM:",
)
_TIMESTAMP_FORMATS = (
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M:%S.%f",
    "%Y/%m/%d %H:%M:%S",
)


@dataclass(frozen=True, slots=True)
class ProfileEvent:
    """Single ``PROFILE`` start or end event parsed from serial output.

    Attributes:
        prefix: Category prefix (for example ``PWR`` or ``TIME``).
        name: Task identifier name.
        kind: Event boundary (``START`` or ``END``).
        file: Source filename emitted by ``__FILE__``.
        line: Source line number emitted by ``__LINE__``.
        timestamp: Timezone-aware capture timestamp, or ``None`` if untimed.
        line_index: Zero-based input line index for stable tie-breaking.
        source: Stream origin label (for example ``stm32`` or ``esp32``).
    """

    prefix: str
    name: str
    kind: str
    file: str
    line: int
    timestamp: datetime | None
    line_index: int
    source: str = "default"


@dataclass(frozen=True, slots=True)
class TaskSpan:
    """Paired ``START`` and ``END`` execution span for a profiled task.

    Attributes:
        prefix: Category prefix (for example ``PWR`` or ``TIME``).
        name: Task identifier name.
        start_s: Start time relative to ``ProfileTrace.origin_timestamp``.
        end_s: End time relative to ``ProfileTrace.origin_timestamp``.
        duration_s: Raw measured duration in seconds (or index units).
        net_duration_s: Overhead-corrected duration after subtracting serial
            print overhead estimated from ``CALIB`` spans.
        overhead_prints: Number of ``PROFILE`` serial prints occurring during
            ``(start, end]`` on the same source (``1`` for ``END`` plus any
            nested inner ``PROFILE`` events).
        overhead_bytes: Total formatted wire bytes across ``overhead_prints``.
        overhead_s: Estimated serial print overhead subtracted from
            ``duration_s`` (before clamping at zero).
        start_timestamp: Absolute start timestamp when available.
        end_timestamp: Absolute end timestamp when available.
        start_file: Source file of the ``START`` call.
        start_line: Source line of the ``START`` call.
        end_file: Source file of the ``END`` call.
        end_line: Source line of the ``END`` call.
        source: Stream origin label of the ``START`` event.
    """

    prefix: str
    name: str
    start_s: float
    end_s: float
    duration_s: float
    start_timestamp: datetime | None
    end_timestamp: datetime | None
    start_file: str
    start_line: int
    end_file: str
    end_line: int
    source: str = "default"
    net_duration_s: float = 0.0
    overhead_prints: int = 1
    overhead_bytes: int = 0
    overhead_s: float = 0.0


@dataclass(frozen=True, slots=True)
class CalibModel:
    """Linear model ``overhead_s = intercept_s + slope_s_per_byte * n_bytes``.

    Attributes:
        intercept_s: Fixed per-print overhead in seconds.
        slope_s_per_byte: Incremental serial print cost in seconds per byte.
        sample_count: Number of ``CALIB`` spans used to fit the model.
        byte_lengths: Sorted unique calibration ``END`` message sizes in bytes.
    """

    intercept_s: float
    slope_s_per_byte: float
    sample_count: int = 0
    byte_lengths: tuple[int, ...] = ()

    def estimate_s(self, n_bytes: int) -> float:
        """Estimate serial print overhead in seconds for ``n_bytes``."""
        return max(0.0, self.intercept_s + self.slope_s_per_byte * n_bytes)


def profile_event_byte_length(event: ProfileEvent) -> int:
    """Return formatted UTF-8 wire byte count for a ``ProfileEvent`` line.

    Args:
        event: Parsed ``ProfileEvent``.

    Returns:
        Byte length of ``PROFILE <file>:<line> <prefix> <name> <kind>`` plus
        its trailing newline.
    """
    msg = (
        f"PROFILE {event.file}:{event.line} {event.prefix} {event.name} {event.kind}\n"
    )
    return len(msg.encode("utf-8"))


def fit_calib_model(
    samples: Sequence[tuple[int, float]],
) -> CalibModel | None:
    """Fit a per-byte linear print-overhead model from ``CALIB`` samples.

    When two or more distinct message sizes are present (for example small,
    medium, and large ``CALIB`` spans from ``profile_init()``), fits
    ``overhead_s = intercept_s + slope_s_per_byte * n_bytes``. When only one
    message size is available, returns a constant per-print model.

    Args:
        samples: Sequence of ``(end_message_bytes, duration_s)`` pairs.

    Returns:
        Fitted ``CalibModel``, or ``None`` if ``samples`` is empty.
    """
    if not samples:
        return None

    xs = np.asarray([n for n, _ in samples], dtype=np.float64)
    ys = np.asarray([dur for _, dur in samples], dtype=np.float64)
    unique_lengths = tuple(sorted({int(n) for n, _ in samples}))

    if len(unique_lengths) < 2:
        return CalibModel(
            intercept_s=max(0.0, float(np.mean(ys))),
            slope_s_per_byte=0.0,
            sample_count=len(samples),
            byte_lengths=unique_lengths,
        )

    x_mean = float(np.mean(xs))
    y_mean = float(np.mean(ys))
    dx = xs - x_mean
    denom = float(np.dot(dx, dx))
    slope = float(np.dot(dx, ys - y_mean)) / denom if denom > 0.0 else 0.0

    if slope < 0.0:
        slope = 0.0
        intercept = max(0.0, y_mean)
    else:
        intercept = y_mean - slope * x_mean
        if intercept < 0.0:
            intercept = 0.0
            x2 = float(np.dot(xs, xs))
            slope = float(np.dot(xs, ys)) / x2 if x2 > 0.0 else 0.0

    return CalibModel(
        intercept_s=intercept,
        slope_s_per_byte=slope,
        sample_count=len(samples),
        byte_lengths=unique_lengths,
    )


@dataclass(frozen=True, slots=True)
class ProfileTrace:
    """Complete parsed profile trace containing events and paired spans.

    Attributes:
        events: Chronologically ordered ``ProfileEvent`` records.
        spans: Paired ``TaskSpan`` intervals ordered by start time.
        unmatched_starts: ``START`` events without a matching ``END``.
        unmatched_ends: ``END`` events without a matching ``START``.
        sequential_starts: Pairs ``(previous_start, new_start)`` where a
            ``START`` occurred for the same ``(prefix, name)`` and source
            before an intervening ``END``.
        origin_timestamp: Reference timestamp corresponding to ``t = 0.0``.
        log_start_timestamp: Earliest timestamp seen anywhere in the input.
        log_end_timestamp: Latest timestamp seen anywhere in the input.
        has_timestamps: ``True`` when durations are measured in real seconds.
        calib_overhead_s: Mean per-message calibration duration (or override) in
            seconds, or ``None`` when no calibration applies.
        calib_count: Number of ``CALIB`` spans detected in the input trace.
        calib_model: Fitted linear ``CalibModel`` (fixed + per-byte slope), or
            ``None`` when no calibration applies.
    """

    events: tuple[ProfileEvent, ...]
    spans: tuple[TaskSpan, ...]
    unmatched_starts: tuple[ProfileEvent, ...]
    unmatched_ends: tuple[ProfileEvent, ...]
    origin_timestamp: datetime | None
    log_start_timestamp: datetime | None
    log_end_timestamp: datetime | None
    has_timestamps: bool
    calib_overhead_s: float | None = None
    calib_count: int = 0
    calib_model: CalibModel | None = None
    sequential_starts: tuple[tuple[ProfileEvent, ProfileEvent], ...] = ()

    @property
    def prefixes(self) -> tuple[str, ...]:
        """Unique profile prefixes ordered by first appearance."""
        seen: dict[str, None] = {}
        for event in self.events:
            seen.setdefault(event.prefix, None)
        return tuple(seen.keys())


def _local_tzinfo() -> tzinfo | None:
    """Return the system's current local ``tzinfo``."""
    return datetime.now().astimezone().tzinfo


def parse_timestamp(raw: str) -> datetime | None:
    """Parse an ISO-8601 or common log timestamp into a ``datetime``.

    Args:
        raw: Raw timestamp string without surrounding brackets.

    Returns:
        Timezone-aware ``datetime`` if parsing succeeded, otherwise ``None``.
    """
    text = raw.strip()
    if not text:
        return None

    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for fmt in _TIMESTAMP_FORMATS:
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue

    if parsed is None:
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=_local_tzinfo())
    return parsed


def infer_source_from_path(path: Path) -> str:
    """Infer microcontroller role from a log filename when possible.

    Args:
        path: Input log file path.

    Returns:
        ``"stm32"``, ``"esp32"``, or ``"default"``.
    """
    stem = path.stem.lower()
    if "stm32" in stem:
        return "stm32"
    if "esp32" in stem:
        return "esp32"
    return "default"


def _extract_line_metadata(
    raw_line: str,
    default_source: str,
) -> tuple[datetime | None, str, str]:
    """Strip ANSI codes and extract optional timestamp and source tag.

    Args:
        raw_line: Raw line of serial output.
        default_source: Fallback source label when no ``[role]`` tag exists.

    Returns:
        Tuple ``(timestamp, source, body)``.
    """
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_line).rstrip("\r\n")
    timestamp: datetime | None = None
    source = default_source
    body = cleaned

    match = _BRACKET_PREFIX_RE.match(body)
    if match is not None:
        candidate = match.group(1)
        parsed_ts = parse_timestamp(candidate)
        if parsed_ts is not None:
            timestamp = parsed_ts
            body = match.group(2)
            tag_match = _BRACKET_PREFIX_RE.match(body)
            if tag_match is not None:
                tag = tag_match.group(1).strip()
                if tag and " " not in tag and parse_timestamp(tag) is None:
                    source = tag
                    body = tag_match.group(2)
        elif candidate.strip() and " " not in candidate.strip():
            source = candidate.strip()
            body = match.group(2)

    return timestamp, source, body


def parse_profile_lines(
    lines: Iterable[str],
    default_source: str = "default",
    prefixes: Sequence[str] | None = None,
    use_calib: bool = True,
    calib_overhead_s: float | None = None,
    include_calib: bool = False,
) -> ProfileTrace:
    """Parse raw or timestamped serial lines into a ``ProfileTrace``.

    Args:
        lines: Iterable of text lines captured from serial output.
        default_source: Default stream label when lines omit ``[role]`` tags.
        prefixes: Optional list of profile prefixes to keep (e.g. ``PWR``).
        use_calib: When ``True``, measure ``CALIB`` span durations emitted by
            ``profile_init()`` to subtract serial print overhead.
        calib_overhead_s: Optional explicit per-print overhead in seconds
            overriding ``CALIB`` spans.
        include_calib: When ``True``, include ``CALIB`` events/spans in the
            returned trace rather than treating them solely as calibration.

    Returns:
        Parsed ``ProfileTrace`` containing matched events and paired spans.
    """
    raw_items = [(idx, raw_line, default_source) for idx, raw_line in enumerate(lines)]
    return _parse_tagged_lines(
        raw_items,
        prefixes=prefixes,
        use_calib=use_calib,
        calib_overhead_s=calib_overhead_s,
        include_calib=include_calib,
    )


def parse_profile_files(
    paths: Sequence[Path],
    prefixes: Sequence[str] | None = None,
    use_calib: bool = True,
    calib_overhead_s: float | None = None,
    include_calib: bool = False,
) -> ProfileTrace:
    """Parse one or more serial capture files into a unified ``ProfileTrace``.

    Args:
        paths: Sequence of serial capture file paths.
        prefixes: Optional list of profile prefixes to keep.
        use_calib: When ``True``, use ``CALIB`` spans to subtract serial print
            overhead.
        calib_overhead_s: Optional explicit per-print overhead in seconds.
        include_calib: When ``True``, retain ``CALIB`` spans in the trace.

    Returns:
        Combined ``ProfileTrace`` ordered chronologically across files.

    Raises:
        FileNotFoundError: If any requested input path does not exist.
    """
    tagged_lines: list[tuple[int, str, str]] = []
    line_idx = 0
    for path in paths:
        source = infer_source_from_path(path)
        text = path.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            tagged_lines.append((line_idx, line, source))
            line_idx += 1

    return _parse_tagged_lines(
        tagged_lines,
        prefixes=prefixes,
        use_calib=use_calib,
        calib_overhead_s=calib_overhead_s,
        include_calib=include_calib,
    )


@dataclass(frozen=True, slots=True)
class _RawSpan:
    """Internal paired span retaining chronological event positions."""

    start_ev: ProfileEvent
    end_ev: ProfileEvent
    start_pos: int
    end_pos: int
    raw_duration_s: float


def _parse_tagged_lines(
    tagged_lines: Sequence[tuple[int, str, str]],
    prefixes: Sequence[str] | None = None,
    use_calib: bool = True,
    calib_overhead_s: float | None = None,
    include_calib: bool = False,
) -> ProfileTrace:
    """Parse pre-tagged serial lines into events and paired ``TaskSpan``s."""
    events: list[ProfileEvent] = []
    reboot_markers: list[tuple[datetime | None, int, str]] = []
    log_start: datetime | None = None
    log_end: datetime | None = None

    for line_index, raw_line, default_source in tagged_lines:
        ts, source, body = _extract_line_metadata(raw_line, default_source)
        if ts is not None:
            if log_start is None or ts < log_start:
                log_start = ts
            if log_end is None or ts > log_end:
                log_end = ts

        if any(marker in body for marker in _REBOOT_MARKERS):
            reboot_markers.append((ts, line_index, source))

        for match in _PROFILE_RE.finditer(body):
            file_name, line_str, prefix, task_name, kind = match.groups()
            events.append(
                ProfileEvent(
                    prefix=prefix,
                    name=task_name.strip(),
                    kind=kind,
                    file=file_name,
                    line=int(line_str),
                    timestamp=ts,
                    line_index=line_index,
                    source=source,
                )
            )

    if not events:
        return ProfileTrace(
            events=(),
            spans=(),
            unmatched_starts=(),
            unmatched_ends=(),
            origin_timestamp=None,
            log_start_timestamp=log_start,
            log_end_timestamp=log_end,
            has_timestamps=log_start is not None,
        )

    all_timed = all(ev.timestamp is not None for ev in events)
    if all_timed:
        events.sort(
            key=lambda ev: (
                ev.timestamp or datetime.min,
                ev.line_index,
            )
        )
    elif any(ev.timestamp is not None for ev in events):
        logger.warning(
            "Some PROFILE lines are missing timestamps; falling back to "
            "line order without real-time durations."
        )

    # Interleave reboot markers with events so incomplete tasks before a board
    # reset are not mistakenly paired with END lines after the reset.
    timeline: list[tuple[int, int, ProfileEvent | str]] = []
    for ev in events:
        sort_ts = (
            int(ev.timestamp.timestamp() * 1_000_000)
            if all_timed and ev.timestamp is not None
            else ev.line_index
        )
        timeline.append((sort_ts, ev.line_index, ev))
    for r_ts, r_idx, r_src in reboot_markers:
        sort_ts = (
            int(r_ts.timestamp() * 1_000_000)
            if all_timed and r_ts is not None
            else r_idx
        )
        timeline.append((sort_ts, r_idx, f"__REBOOT__:{r_src}"))

    if all_timed:
        timeline.sort(key=lambda item: (item[0], item[1]))
    else:
        timeline.sort(key=lambda item: item[1])

    # Pair ALL events chronologically first so CALIB spans and inner PROFILE
    # print counts are exact even when --prefix filters output tasks.
    ordered_events: list[ProfileEvent] = []
    open_stacks: dict[tuple[str, str], list[tuple[int, ProfileEvent]]] = defaultdict(
        list
    )
    all_unmatched_starts: list[ProfileEvent] = []
    all_unmatched_ends: list[ProfileEvent] = []
    all_sequential_starts: list[tuple[ProfileEvent, ProfileEvent]] = []
    raw_spans: list[_RawSpan] = []

    for _, _, item in timeline:
        if isinstance(item, str):
            reboot_source = item.split(":", 1)[1]
            for key in list(open_stacks.keys()):
                remaining: list[tuple[int, ProfileEvent]] = []
                for pos, open_ev in open_stacks[key]:
                    if open_ev.source == reboot_source:
                        all_unmatched_starts.append(open_ev)
                    else:
                        remaining.append((pos, open_ev))
                open_stacks[key] = remaining
            continue

        pos = len(ordered_events)
        ordered_events.append(item)
        key = (item.prefix, item.name)
        if item.kind == "START":
            same_source_open = [
                ev for _, ev in open_stacks[key] if ev.source == item.source
            ]
            if same_source_open:
                all_sequential_starts.append((same_source_open[-1], item))
            open_stacks[key].append((pos, item))
        elif item.kind == "END":
            stack = open_stacks[key]
            if not stack:
                all_unmatched_ends.append(item)
                continue
            start_pos, start_ev = stack.pop()
            if (
                all_timed
                and start_ev.timestamp is not None
                and item.timestamp is not None
            ):
                raw_dur = max(
                    0.0, (item.timestamp - start_ev.timestamp).total_seconds()
                )
            else:
                raw_dur = float(max(0, item.line_index - start_ev.line_index))
            raw_spans.append(
                _RawSpan(
                    start_ev=start_ev,
                    end_ev=item,
                    start_pos=start_pos,
                    end_pos=pos,
                    raw_duration_s=raw_dur,
                )
            )

    for stack in open_stacks.values():
        all_unmatched_starts.extend(ev for _, ev in stack)

    calib_samples = [
        (profile_event_byte_length(rs.end_ev), rs.raw_duration_s)
        for rs in raw_spans
        if rs.start_ev.prefix == CALIB_PREFIX
    ]
    calib_count = len(calib_samples)

    calib_model: CalibModel | None = None
    resolved_overhead_s: float | None = None
    if use_calib:
        if calib_overhead_s is not None:
            fixed = max(0.0, float(calib_overhead_s))
            calib_model = CalibModel(
                intercept_s=fixed,
                slope_s_per_byte=0.0,
                sample_count=0,
                byte_lengths=(),
            )
            resolved_overhead_s = fixed
        elif calib_samples:
            calib_model = fit_calib_model(calib_samples)
            resolved_overhead_s = sum(d for _, d in calib_samples) / len(calib_samples)

    allowed_prefixes = set(prefixes) if prefixes is not None else None
    keep_calib = include_calib or (
        allowed_prefixes is not None and CALIB_PREFIX in allowed_prefixes
    )

    def _keep_prefix(prefix: str) -> bool:
        if prefix == CALIB_PREFIX and not keep_calib:
            return False
        return allowed_prefixes is None or prefix in allowed_prefixes

    filtered_events = tuple(ev for ev in ordered_events if _keep_prefix(ev.prefix))
    unmatched_starts = tuple(
        ev for ev in all_unmatched_starts if _keep_prefix(ev.prefix)
    )
    unmatched_ends = tuple(ev for ev in all_unmatched_ends if _keep_prefix(ev.prefix))
    sequential_starts = tuple(
        pair for pair in all_sequential_starts if _keep_prefix(pair[1].prefix)
    )
    for prev_ev, curr_ev in sequential_starts:
        logger.warning(
            "Sequential START for %s:%s (%s:%d after %s:%d without an "
            "intervening END); something may be wrong with the code.",
            curr_ev.prefix,
            curr_ev.name,
            curr_ev.file,
            curr_ev.line,
            prev_ev.file,
            prev_ev.line,
        )

    origin_dt: datetime | None = None
    if all_timed and filtered_events:
        origin_dt = filtered_events[0].timestamp

    spans: list[TaskSpan] = []
    base_line_idx = filtered_events[0].line_index if filtered_events else 0

    for rs in raw_spans:
        if not _keep_prefix(rs.start_ev.prefix):
            continue

        if (
            all_timed
            and origin_dt is not None
            and rs.start_ev.timestamp is not None
            and rs.end_ev.timestamp is not None
        ):
            start_s = (rs.start_ev.timestamp - origin_dt).total_seconds()
            end_s = (rs.end_ev.timestamp - origin_dt).total_seconds()
        else:
            start_s = float(rs.start_ev.line_index - base_line_idx)
            end_s = float(rs.end_ev.line_index - base_line_idx)

        printed_events = [
            ordered_events[idx]
            for idx in range(rs.start_pos + 1, rs.end_pos + 1)
            if ordered_events[idx].source == rs.start_ev.source
            and ordered_events[idx].prefix != CALIB_PREFIX
        ]
        if rs.start_ev.prefix == CALIB_PREFIX:
            printed_events = [rs.end_ev]
        overhead_prints = len(printed_events)
        overhead_bytes = sum(profile_event_byte_length(ev) for ev in printed_events)

        if calib_model is not None and rs.start_ev.prefix != CALIB_PREFIX:
            overhead_s = sum(
                calib_model.estimate_s(profile_event_byte_length(ev))
                for ev in printed_events
            )
            net_dur = max(0.0, rs.raw_duration_s - overhead_s)
        else:
            overhead_s = 0.0
            net_dur = rs.raw_duration_s

        spans.append(
            TaskSpan(
                prefix=rs.start_ev.prefix,
                name=rs.start_ev.name,
                start_s=start_s,
                end_s=end_s,
                duration_s=rs.raw_duration_s,
                net_duration_s=net_dur,
                overhead_prints=overhead_prints,
                overhead_bytes=overhead_bytes,
                overhead_s=overhead_s,
                start_timestamp=rs.start_ev.timestamp,
                end_timestamp=rs.end_ev.timestamp,
                start_file=rs.start_ev.file,
                start_line=rs.start_ev.line,
                end_file=rs.end_ev.file,
                end_line=rs.end_ev.line,
                source=rs.start_ev.source,
            )
        )

    spans.sort(key=lambda sp: (sp.start_s, sp.end_s))

    return ProfileTrace(
        events=filtered_events,
        spans=tuple(spans),
        unmatched_starts=unmatched_starts,
        unmatched_ends=unmatched_ends,
        origin_timestamp=origin_dt,
        log_start_timestamp=log_start,
        log_end_timestamp=log_end,
        has_timestamps=all_timed,
        calib_overhead_s=resolved_overhead_s,
        calib_count=calib_count,
        calib_model=calib_model,
        sequential_starts=sequential_starts,
    )
