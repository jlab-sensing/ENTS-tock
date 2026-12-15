"""Time synchronization between serial profiler traces and SMU power traces."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from .parser import ProfileEvent, ProfileTrace, parse_timestamp
from .smu import SMUTrace

logger = logging.getLogger(__name__)

SYNC_MODES = (
    "auto",
    "absolute",
    "start",
    "first-event",
    "anchor",
    "edge",
    "correlate",
)


@dataclass(frozen=True, slots=True)
class SyncedSMUTrace:
    """SMU power trace aligned onto a ``ProfileTrace`` relative time axis.

    Attributes:
        time_s: Sample times in seconds relative to
            ``ProfileTrace.origin_timestamp``.
        power_w: Power readings in watts.
        voltage_v: Optional voltage readings in volts.
        current_a: Optional current readings in amperes.
        mode: Synchronization strategy applied.
        offset_s: Shift added to ``SMUTrace.relative_s`` to produce ``time_s``.
        correlation: Peak normalized cross-correlation when ``correlate`` ran.
        threshold_w: Power threshold used when ``edge`` detection ran.
        note: Human-readable summary of how synchronization was performed.
    """

    time_s: np.ndarray
    power_w: np.ndarray
    voltage_v: np.ndarray | None
    current_a: np.ndarray | None
    mode: str
    offset_s: float
    correlation: float | None = None
    threshold_w: float | None = None
    note: str = ""


def _resolve_event_time_s(
    profile: ProfileTrace,
    event_spec: str | None,
) -> tuple[float, ProfileEvent]:
    """Locate a serial ``ProfileEvent`` and return its relative time.

    Args:
        profile: Parsed serial profile trace.
        event_spec: Specification ``PREFIX:NAME[:START|END]`` (optional
            ``#occurrence`` suffix), or ``None`` for the first ``START`` event.

    Returns:
        Tuple ``(event_time_s, event)``.

    Raises:
        ValueError: If no matching event exists in ``profile``.
    """
    if not profile.events:
        msg = "Cannot locate sync event: profile trace contains no events"
        raise ValueError(msg)

    target_ev: ProfileEvent | None = None
    if event_spec is None:
        target_ev = next(
            (ev for ev in profile.events if ev.kind == "START"),
            profile.events[0],
        )
    else:
        occ = 0
        spec = event_spec.strip()
        if "#" in spec:
            spec, occ_str = spec.rsplit("#", 1)
            occ = int(occ_str) - 1
            if occ < 0:
                msg = f"Occurrence index in {event_spec!r} must be >= 1"
                raise ValueError(msg)

        parts = spec.split(":")
        if len(parts) not in (2, 3):
            msg = (
                f"Invalid --sync-event {event_spec!r}; expected PREFIX:NAME[:START|END]"
            )
            raise ValueError(msg)

        prefix, name = parts[0], parts[1]
        kind = parts[2].upper() if len(parts) == 3 else None
        if kind is not None and kind not in ("START", "END"):
            msg = (
                f"Invalid event boundary {kind!r} in {event_spec!r}; "
                "expected START or END"
            )
            raise ValueError(msg)

        matches = [
            ev
            for ev in profile.events
            if ev.prefix == prefix
            and ev.name == name
            and (kind is None or ev.kind == kind)
        ]
        if occ >= len(matches):
            msg = (
                f"Sync event {event_spec!r} not found (found {len(matches)} match(es))"
            )
            raise ValueError(msg)
        target_ev = matches[occ]

    if (
        profile.has_timestamps
        and profile.origin_timestamp is not None
        and target_ev.timestamp is not None
    ):
        ev_s = (target_ev.timestamp - profile.origin_timestamp).total_seconds()
    else:
        base_idx = profile.events[0].line_index
        ev_s = float(target_ev.line_index - base_idx)

    return ev_s, target_ev


def _resolve_smu_time_s(
    smu: SMUTrace,
    sync_smu_time: str | float,
) -> float:
    """Convert a float relative offset or ISO timestamp to SMU relative seconds.

    Args:
        smu: Loaded SMU trace.
        sync_smu_time: Relative time in seconds or ISO-8601 timestamp string.

    Returns:
        Offset in seconds along ``smu.relative_s``.

    Raises:
        ValueError: If an ISO timestamp is passed when ``smu.base_time`` is
            unknown, or if the string cannot be parsed.
    """
    if isinstance(sync_smu_time, (int, float)):
        return float(sync_smu_time)

    text = sync_smu_time.strip()
    try:
        return float(text)
    except ValueError:
        pass

    dt = parse_timestamp(text)
    if dt is None:
        msg = f"Invalid --sync-smu-time value: {sync_smu_time!r}"
        raise ValueError(msg)

    if smu.base_time is None:
        msg = (
            "ISO --sync-smu-time requires an SMU trace with a known base "
            "timestamp; pass numeric relative seconds instead."
        )
        raise ValueError(msg)

    return (dt - smu.base_time).total_seconds()


def _detect_rising_edge(
    relative_s: np.ndarray,
    power_w: np.ndarray,
    threshold_w: float | None,
) -> tuple[float, float]:
    """Find the first rising edge crossing in an SMU power trace.

    Args:
        relative_s: Monotonic relative sample times in seconds.
        power_w: Power values in watts.
        threshold_w: Optional explicit power threshold in watts.

    Returns:
        Tuple ``(edge_relative_s, threshold_used_w)``.

    Raises:
        ValueError: If the trace is flat or contains no rising transition.
    """
    if len(power_w) < 2:
        msg = "At least two SMU samples are required for edge synchronization"
        raise ValueError(msg)

    if threshold_w is None:
        p20 = float(np.percentile(power_w, 20))
        p95 = float(np.percentile(power_w, 95))
        span = p95 - p20
        low_half = power_w[power_w <= float(np.median(power_w))]
        noise = float(np.std(low_half)) if low_half.size > 1 else 0.0
        if span <= max(1e-9, 3.0 * noise):
            msg = (
                "Cannot auto-detect rising edge on flat SMU trace; specify "
                "--power-threshold or a different --sync-mode"
            )
            raise ValueError(msg)
        threshold = p20 + 0.5 * span
    else:
        threshold = float(threshold_w)

    for idx in range(1, len(power_w)):
        p_prev = float(power_w[idx - 1])
        p_curr = float(power_w[idx])
        if p_prev < threshold <= p_curr:
            t_prev = float(relative_s[idx - 1])
            t_curr = float(relative_s[idx])
            denom = p_curr - p_prev
            frac = (threshold - p_prev) / denom if denom > 0.0 else 0.0
            return t_prev + frac * (t_curr - t_prev), threshold

    msg = (
        f"No rising power edge crossed {threshold:.6g} W in SMU trace; "
        "adjust --power-threshold or use another --sync-mode"
    )
    raise ValueError(msg)


def _correlate_offset(
    profile: ProfileTrace,
    smu: SMUTrace,
) -> tuple[float, float]:
    """Estimate lag aligning task activity intervals with SMU power spikes.

    Args:
        profile: Parsed profile trace containing spans.
        smu: SMU power trace.

    Returns:
        Tuple ``(offset_s, normalized_correlation)``.

    Raises:
        ValueError: If spans or SMU trace lack variation for correlation.
    """
    active_spans = [sp for sp in profile.spans if sp.duration_s > 0.0]
    if not active_spans:
        msg = "Correlation sync requires at least one span with duration > 0"
        raise ValueError(msg)

    if len(smu.relative_s) < 2 or float(np.ptp(smu.power_w)) <= 1e-12:
        msg = "Correlation sync requires a varying SMU power trace"
        raise ValueError(msg)

    prof_min = min(sp.start_s for sp in active_spans)
    prof_max = max(sp.end_s for sp in active_spans)
    prof_dur = max(prof_max - prof_min, 1e-6)

    smu_min = float(smu.relative_s[0])
    smu_max = float(smu.relative_s[-1])
    smu_dur = max(smu_max - smu_min, 1e-6)

    # Pad activity bounds slightly when SMU trace is longer so rising/falling
    # edges around the active window contribute to Pearson correlation.
    pad = min(prof_dur * 0.25, max(0.0, (smu_dur - prof_dur) * 0.25))
    win_start = prof_min - pad
    win_end = prof_max + pad
    win_dur = max(win_end - win_start, 1e-6)

    diffs = np.diff(smu.relative_s)
    pos_diffs = diffs[diffs > 0]
    smu_dt = float(np.median(pos_diffs)) if pos_diffs.size > 0 else 0.01
    min_span_dur = min(sp.duration_s for sp in active_spans)

    dt = min(smu_dt / 2.0, max(min_span_dur / 4.0, 0.0005))
    max_total_dur = max(win_dur, smu_dur)
    dt = max(dt, max_total_dur / 25000.0, 0.0002)

    n_prof = max(int(np.ceil(win_dur / dt)) + 1, 2)
    n_smu = max(int(np.ceil(smu_dur / dt)) + 1, 2)

    t_prof = win_start + np.arange(n_prof, dtype=np.float64) * dt
    t_smu = smu_min + np.arange(n_smu, dtype=np.float64) * dt

    activity = np.zeros(n_prof, dtype=np.float64)
    for sp in active_spans:
        mask = (t_prof >= sp.start_s) & (t_prof <= sp.end_s)
        activity[mask] = 1.0

    if float(np.ptp(activity)) <= 0.0:
        msg = "Task activity signal is constant on correlation grid"
        raise ValueError(msg)

    p_grid = np.interp(t_smu, smu.relative_s, smu.power_w)

    if n_smu >= n_prof:
        a0 = activity - float(np.mean(activity))
        norm_a = float(np.sqrt(np.dot(a0, a0)))
        if norm_a <= 1e-15:
            msg = "Task activity signal has zero variance"
            raise ValueError(msg)

        dots = np.correlate(p_grid, a0, mode="valid")
        cs1 = np.concatenate(([0.0], np.cumsum(p_grid)))
        cs2 = np.concatenate(([0.0], np.cumsum(p_grid * p_grid)))
        win_sum = cs1[n_prof:] - cs1[:-n_prof]
        win_sq = cs2[n_prof:] - cs2[:-n_prof]
        var_p = np.maximum(win_sq - (win_sum * win_sum) / n_prof, 0.0)
        denom = norm_a * np.sqrt(var_p)

        scores = np.where(denom > 1e-15, dots / np.maximum(denom, 1e-15), -2.0)
        best_idx = int(np.argmax(scores))
        best_score = float(scores[best_idx])
        best_offset = float(t_prof[0] - t_smu[best_idx])
    else:
        p0 = p_grid - float(np.mean(p_grid))
        norm_p = float(np.sqrt(np.dot(p0, p0)))
        if norm_p <= 1e-15:
            msg = "SMU power signal has zero variance"
            raise ValueError(msg)

        dots = np.correlate(activity, p0, mode="valid")
        cs1 = np.concatenate(([0.0], np.cumsum(activity)))
        cs2 = np.concatenate(([0.0], np.cumsum(activity * activity)))
        win_sum = cs1[n_smu:] - cs1[:-n_smu]
        win_sq = cs2[n_smu:] - cs2[:-n_smu]
        var_a = np.maximum(win_sq - (win_sum * win_sum) / n_smu, 0.0)
        denom = norm_p * np.sqrt(var_a)

        scores = np.where(denom > 1e-15, dots / np.maximum(denom, 1e-15), -2.0)
        best_idx = int(np.argmax(scores))
        best_score = float(scores[best_idx])
        best_offset = float(t_prof[best_idx] - t_smu[0])

    if best_score < -1.5:
        msg = "Failed to find valid overlap for correlation sync"
        raise ValueError(msg)

    return best_offset, best_score


def _choose_absolute_base(
    profile: ProfileTrace,
    smu: SMUTrace,
    tz_mode: str,
) -> tuple[datetime, str]:
    """Select best matching base timestamp for ``absolute`` synchronization."""
    if profile.origin_timestamp is None:
        msg = "Absolute sync requires timestamps on the serial profile"
        raise ValueError(msg)

    candidates: list[tuple[str, datetime]] = []
    if tz_mode == "local" and smu.base_time_local is not None:
        candidates.append(("local", smu.base_time_local))
    elif tz_mode == "utc" and smu.base_time_utc is not None:
        candidates.append(("utc", smu.base_time_utc))
    else:
        if smu.base_time_local is not None:
            candidates.append(("local", smu.base_time_local))
        if smu.base_time_utc is not None and smu.base_time_utc != smu.base_time_local:
            candidates.append(("utc", smu.base_time_utc))
        if not candidates and smu.base_time is not None:
            candidates.append((tz_mode, smu.base_time))

    if not candidates:
        msg = "Absolute sync requires an SMU trace with base timestamp metadata"
        raise ValueError(msg)

    if len(candidates) == 1:
        return candidates[0][1], candidates[0][0]

    prof_start = 0.0
    prof_end = max(sp.end_s for sp in profile.spans) if profile.spans else 0.0
    smu_start_rel = float(smu.relative_s[0])
    smu_end_rel = float(smu.relative_s[-1])

    best_label = candidates[0][0]
    best_dt = candidates[0][1]
    best_score = -float("inf")

    for label, cand_dt in candidates:
        offset = (cand_dt - profile.origin_timestamp).total_seconds()
        s0 = smu_start_rel + offset
        s1 = smu_end_rel + offset
        overlap = min(prof_end, s1) - max(prof_start, s0)
        dist = 0.0 if overlap >= 0 else -abs(overlap)
        score = overlap if overlap > 0 else dist - 1e6
        if score > best_score:
            best_score = score
            best_dt = cand_dt
            best_label = label

    return best_dt, best_label


def sync_smu_trace(
    profile: ProfileTrace,
    smu: SMUTrace,
    mode: str = "auto",
    time_offset_s: float = 0.0,
    sync_event: str | None = None,
    sync_smu_time: str | float | None = None,
    power_threshold_w: float | None = None,
    tz_mode: str = "auto",
) -> SyncedSMUTrace:
    """Synchronize an ``SMUTrace`` onto ``profile``'s relative time axis.

    Args:
        profile: Parsed serial profile trace.
        smu: Collected or recorded SMU power trace.
        mode: Synchronization mode (``auto``, ``absolute``, ``start``,
            ``first-event``, ``anchor``, ``edge``, or ``correlate``).
        time_offset_s: Additional manual shift in seconds applied to SMU time.
        sync_event: Target event ``PREFIX:NAME[:START|END]`` for ``anchor``
            or ``edge`` alignment.
        sync_smu_time: SMU relative seconds or ISO timestamp for ``anchor``
            alignment.
        power_threshold_w: Explicit threshold in watts for ``edge`` detection.
        tz_mode: Keithley base time interpretation (``auto``, ``local``, or
            ``utc``).

    Returns:
        ``SyncedSMUTrace`` aligned to ``profile.origin_timestamp``.

    Raises:
        ValueError: If ``mode`` is invalid or required alignment data is
            missing.
    """
    if mode not in SYNC_MODES:
        msg = f"Unknown sync mode {mode!r}; expected one of {SYNC_MODES}"
        raise ValueError(msg)

    resolved_mode = mode
    correlation: float | None = None
    threshold_used: float | None = None
    note = ""

    if mode == "auto":
        if sync_smu_time is not None:
            resolved_mode = "anchor"
        elif (
            profile.has_timestamps
            and profile.origin_timestamp is not None
            and any(
                b is not None
                for b in (
                    smu.base_time,
                    smu.base_time_local,
                    smu.base_time_utc,
                )
            )
        ):
            base_dt, tz_label = _choose_absolute_base(profile, smu, tz_mode)
            abs_off = (base_dt - profile.origin_timestamp).total_seconds()
            prof_end = max(sp.end_s for sp in profile.spans) if profile.spans else 0.0
            overlap = min(prof_end, float(smu.relative_s[-1]) + abs_off) - max(
                0.0, float(smu.relative_s[0]) + abs_off
            )
            if overlap > 0.0:
                resolved_mode = "absolute"
                note = (
                    f"Aligned using overlapping absolute timestamps (SMU tz={tz_label})"
                )
            else:
                resolved_mode = "correlate"
        else:
            resolved_mode = "correlate"

        if resolved_mode == "correlate":
            try:
                base_off, corr = _correlate_offset(profile, smu)
                if corr >= 0.1:
                    offset_s = base_off + time_offset_s
                    return SyncedSMUTrace(
                        time_s=smu.relative_s + offset_s,
                        power_w=smu.power_w,
                        voltage_v=smu.voltage_v,
                        current_a=smu.current_a,
                        mode="correlate",
                        offset_s=offset_s,
                        correlation=corr,
                        note=(
                            "Auto-aligned via power/task cross-correlation "
                            f"(r={corr:.3f})"
                        ),
                    )
            except ValueError:
                pass
            resolved_mode = "first-event"
            note = (
                "Fell back to first-event alignment (no overlapping absolute "
                "timestamps or strong correlation)"
            )

    if resolved_mode == "absolute":
        base_dt, tz_label = _choose_absolute_base(profile, smu, tz_mode)
        assert profile.origin_timestamp is not None
        offset_s = (base_dt - profile.origin_timestamp).total_seconds() + time_offset_s
        if not note:
            note = (
                f"Aligned using absolute timestamps (SMU tz={tz_label}, "
                f"offset={offset_s:+.4f}s)"
            )
    elif resolved_mode == "start":
        if (
            profile.has_timestamps
            and profile.origin_timestamp is not None
            and profile.log_start_timestamp is not None
        ):
            base_shift = (
                profile.log_start_timestamp - profile.origin_timestamp
            ).total_seconds()
        else:
            base_shift = 0.0
        offset_s = base_shift + time_offset_s
        note = f"Aligned SMU t=0 to start of serial capture (offset={offset_s:+.4f}s)"
    elif resolved_mode == "first-event":
        offset_s = time_offset_s
        if not note:
            note = f"Aligned SMU t=0 to first PROFILE event (offset={offset_s:+.4f}s)"
    elif resolved_mode == "anchor":
        if sync_smu_time is None:
            msg = "--sync-smu-time is required when --sync-mode=anchor"
            raise ValueError(msg)
        ev_s, ev = _resolve_event_time_s(profile, sync_event)
        smu_s = _resolve_smu_time_s(smu, sync_smu_time)
        offset_s = ev_s - smu_s + time_offset_s
        note = (
            f"Anchored SMU t={smu_s:.4f}s to {ev.prefix}:{ev.name}:{ev.kind} "
            f"(t={ev_s:.4f}s, offset={offset_s:+.4f}s)"
        )
    elif resolved_mode == "edge":
        edge_s, threshold_used = _detect_rising_edge(
            smu.relative_s,
            smu.power_w,
            power_threshold_w,
        )
        ev_s, ev = _resolve_event_time_s(profile, sync_event)
        offset_s = ev_s - edge_s + time_offset_s
        note = (
            f"Aligned SMU rising edge (>{threshold_used:.4g} W at "
            f"{edge_s:.4f}s) to {ev.prefix}:{ev.name}:{ev.kind} "
            f"(offset={offset_s:+.4f}s)"
        )
    elif resolved_mode == "correlate":
        base_off, correlation = _correlate_offset(profile, smu)
        offset_s = base_off + time_offset_s
        note = (
            f"Aligned via cross-correlation (r={correlation:.3f}, "
            f"offset={offset_s:+.4f}s)"
        )
    else:
        msg = f"Unsupported sync mode: {resolved_mode!r}"
        raise ValueError(msg)

    return SyncedSMUTrace(
        time_s=smu.relative_s + offset_s,
        power_w=smu.power_w,
        voltage_v=smu.voltage_v,
        current_a=smu.current_a,
        mode=resolved_mode,
        offset_s=offset_s,
        correlation=correlation,
        threshold_w=threshold_used,
        note=note,
    )
