"""Parse serial profiler output into events and paired task execution spans."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path

logger = logging.getLogger(__name__)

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
        duration_s: Span duration in seconds (or index units when untimed).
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


@dataclass(frozen=True, slots=True)
class ProfileTrace:
    """Complete parsed profile trace containing events and paired spans.

    Attributes:
        events: Chronologically ordered ``ProfileEvent`` records.
        spans: Paired ``TaskSpan`` intervals ordered by start time.
        unmatched_starts: ``START`` events without a matching ``END``.
        unmatched_ends: ``END`` events without a matching ``START``.
        origin_timestamp: Reference timestamp corresponding to ``t = 0.0``.
        log_start_timestamp: Earliest timestamp seen anywhere in the input.
        log_end_timestamp: Latest timestamp seen anywhere in the input.
        has_timestamps: ``True`` when durations are measured in real seconds.
    """

    events: tuple[ProfileEvent, ...]
    spans: tuple[TaskSpan, ...]
    unmatched_starts: tuple[ProfileEvent, ...]
    unmatched_ends: tuple[ProfileEvent, ...]
    origin_timestamp: datetime | None
    log_start_timestamp: datetime | None
    log_end_timestamp: datetime | None
    has_timestamps: bool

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
) -> ProfileTrace:
    """Parse raw or timestamped serial lines into a ``ProfileTrace``.

    Args:
        lines: Iterable of text lines captured from serial output.
        default_source: Default stream label when lines omit ``[role]`` tags.
        prefixes: Optional list of profile prefixes to keep (e.g. ``PWR``).

    Returns:
        Parsed ``ProfileTrace`` containing matched events and paired spans.
    """
    raw_items = [(idx, raw_line, default_source) for idx, raw_line in enumerate(lines)]
    return _parse_tagged_lines(raw_items, prefixes=prefixes)


def parse_profile_files(
    paths: Sequence[Path],
    prefixes: Sequence[str] | None = None,
) -> ProfileTrace:
    """Parse one or more serial capture files into a unified ``ProfileTrace``.

    Args:
        paths: Sequence of serial capture file paths.
        prefixes: Optional list of profile prefixes to keep.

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

    return _parse_tagged_lines(tagged_lines, prefixes=prefixes)


def _parse_tagged_lines(
    tagged_lines: Sequence[tuple[int, str, str]],
    prefixes: Sequence[str] | None = None,
) -> ProfileTrace:
    """Parse pre-tagged serial lines into events and paired ``TaskSpan``s.

    Args:
        tagged_lines: Tuples of ``(line_index, raw_line, default_source)``.
        prefixes: Optional prefix filter.

    Returns:
        Constructed ``ProfileTrace``.
    """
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
    else:
        if any(ev.timestamp is not None for ev in events):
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

    allowed_prefixes = set(prefixes) if prefixes is not None else None
    if allowed_prefixes is not None:
        filtered_events = tuple(ev for ev in events if ev.prefix in allowed_prefixes)
    else:
        filtered_events = tuple(events)

    origin_dt: datetime | None = None
    if all_timed and filtered_events:
        origin_dt = filtered_events[0].timestamp

    open_stacks: dict[tuple[str, str], list[ProfileEvent]] = defaultdict(list)
    unmatched_starts: list[ProfileEvent] = []
    unmatched_ends: list[ProfileEvent] = []
    spans: list[TaskSpan] = []

    for _, _, item in timeline:
        if isinstance(item, str):
            reboot_source = item.split(":", 1)[1]
            for key in list(open_stacks.keys()):
                remaining: list[ProfileEvent] = []
                for open_ev in open_stacks[key]:
                    if open_ev.source == reboot_source:
                        unmatched_starts.append(open_ev)
                    else:
                        remaining.append(open_ev)
                open_stacks[key] = remaining
            continue

        if allowed_prefixes is not None and item.prefix not in allowed_prefixes:
            continue

        key = (item.prefix, item.name)
        if item.kind == "START":
            open_stacks[key].append(item)
        elif item.kind == "END":
            stack = open_stacks[key]
            if not stack:
                unmatched_ends.append(item)
                continue
            start_ev = stack.pop()
            if (
                all_timed
                and origin_dt is not None
                and start_ev.timestamp is not None
                and item.timestamp is not None
            ):
                start_s = (start_ev.timestamp - origin_dt).total_seconds()
                end_s = (item.timestamp - origin_dt).total_seconds()
            else:
                base_idx = filtered_events[0].line_index
                start_s = float(start_ev.line_index - base_idx)
                end_s = float(item.line_index - base_idx)
            spans.append(
                TaskSpan(
                    prefix=item.prefix,
                    name=item.name,
                    start_s=start_s,
                    end_s=end_s,
                    duration_s=max(0.0, end_s - start_s),
                    start_timestamp=start_ev.timestamp,
                    end_timestamp=item.timestamp,
                    start_file=start_ev.file,
                    start_line=start_ev.line,
                    end_file=item.file,
                    end_line=item.line,
                    source=start_ev.source,
                )
            )

    for stack in open_stacks.values():
        unmatched_starts.extend(stack)

    spans.sort(key=lambda sp: (sp.start_s, sp.end_s))

    return ProfileTrace(
        events=filtered_events,
        spans=tuple(spans),
        unmatched_starts=tuple(unmatched_starts),
        unmatched_ends=tuple(unmatched_ends),
        origin_timestamp=origin_dt,
        log_start_timestamp=log_start,
        log_end_timestamp=log_end,
        has_timestamps=all_timed,
    )
