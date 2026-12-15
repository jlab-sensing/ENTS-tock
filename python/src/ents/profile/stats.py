"""Compute execution timing, power, and energy statistics per task/prefix."""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .parser import ProfileTrace, TaskSpan
from .sync import SyncedSMUTrace


def _trapezoid(y: np.ndarray, x: np.ndarray) -> float:
    """Integrate ``y(x)`` using the trapezoidal rule across NumPy 1.x/2.x."""
    fn = getattr(np, "trapezoid", None)
    if fn is not None:
        return float(fn(y, x))
    return float(np.trapz(y, x))  # type: ignore[attr-defined]


@dataclass(frozen=True, slots=True)
class SpanMetrics:
    """Measured timing and optional power/energy metrics for one ``TaskSpan``.

    Attributes:
        span: Underlying task execution span.
        covered_s: Overlap duration with synced SMU trace in seconds.
        energy_j: Integrated energy over ``covered_s`` in joules.
        mean_power_w: Time-averaged power over ``covered_s`` in watts.
        peak_power_w: Maximum power over ``covered_s`` in watts.
        min_power_w: Minimum power over ``covered_s`` in watts.
        mean_voltage_v: Time-averaged voltage in volts, when available.
        mean_current_a: Time-averaged current in amperes, when available.
        sample_count: Number of raw SMU samples strictly inside the span.
        interpolated: ``True`` when energy was linearly interpolated due to
            zero interior SMU samples.
    """

    span: TaskSpan
    covered_s: float = 0.0
    energy_j: float | None = None
    mean_power_w: float | None = None
    peak_power_w: float | None = None
    min_power_w: float | None = None
    mean_voltage_v: float | None = None
    mean_current_a: float | None = None
    sample_count: int = 0
    interpolated: bool = False


@dataclass(frozen=True, slots=True)
class TaskStats:
    """Aggregated timing and power statistics for a single ``(prefix, name)``.

    Attributes:
        prefix: Profile category prefix.
        name: Task identifier name.
        count: Number of completed invocations.
        total_duration_s: Sum of raw execution durations in seconds.
        mean_duration_s: Mean raw duration in seconds.
        min_duration_s: Minimum raw duration in seconds.
        max_duration_s: Maximum raw duration in seconds.
        std_duration_s: Standard deviation of raw durations.
        pct_window: Percentage of the total profiled wall-clock window.
        total_net_duration_s: Sum of overhead-corrected durations in seconds.
        mean_net_duration_s: Mean overhead-corrected duration in seconds.
        min_net_duration_s: Minimum overhead-corrected duration in seconds.
        max_net_duration_s: Maximum overhead-corrected duration in seconds.
        overhead_prints: Total ``PROFILE`` serial prints during invocations.
        total_overhead_s: Total estimated print overhead across invocations.
        total_energy_j: Total energy consumed across covered spans in joules.
        mean_energy_j: Mean energy per invocation in joules.
        mean_power_w: Time-weighted mean power in watts.
        peak_power_w: Peak power observed across invocations in watts.
        min_power_w: Minimum power observed across invocations in watts.
        mean_voltage_v: Time-weighted mean voltage in volts.
        mean_current_a: Time-weighted mean current in amperes.
        smu_samples: Total interior SMU samples across invocations.
    """

    prefix: str
    name: str
    count: int
    total_duration_s: float
    mean_duration_s: float
    min_duration_s: float
    max_duration_s: float
    std_duration_s: float
    pct_window: float
    total_net_duration_s: float = 0.0
    mean_net_duration_s: float = 0.0
    min_net_duration_s: float = 0.0
    max_net_duration_s: float = 0.0
    overhead_prints: int = 0
    total_overhead_s: float = 0.0
    total_energy_j: float | None = None
    mean_energy_j: float | None = None
    mean_power_w: float | None = None
    peak_power_w: float | None = None
    min_power_w: float | None = None
    mean_voltage_v: float | None = None
    mean_current_a: float | None = None
    smu_samples: int = 0


@dataclass(frozen=True, slots=True)
class PrefixStats:
    """Aggregated statistics rolled up by profile ``prefix``.

    Attributes:
        prefix: Profile category prefix (for example ``PWR`` or ``TIME``).
        task_count: Number of distinct task names under this prefix.
        invocation_count: Total completed invocations under this prefix.
        total_duration_s: Sum of raw task durations under this prefix.
        wall_duration_s: Union wall-clock time covered by raw tasks.
        mean_duration_s: Mean raw task duration in seconds.
        min_duration_s: Minimum raw task duration in seconds.
        max_duration_s: Maximum raw task duration in seconds.
        total_net_duration_s: Sum of overhead-corrected task durations.
        wall_net_duration_s: Union wall-clock time of net execution intervals.
        mean_net_duration_s: Mean overhead-corrected task duration.
        min_net_duration_s: Minimum overhead-corrected task duration.
        max_net_duration_s: Maximum overhead-corrected task duration.
        overhead_prints: Total ``PROFILE`` serial prints under this prefix.
        total_overhead_s: Total estimated serial print overhead in seconds.
        total_energy_j: Energy integrated over the merged prefix intervals.
        mean_power_w: Time-weighted mean power over merged prefix intervals.
        peak_power_w: Peak power observed within prefix intervals.
    """

    prefix: str
    task_count: int
    invocation_count: int
    total_duration_s: float
    wall_duration_s: float
    mean_duration_s: float
    min_duration_s: float
    max_duration_s: float
    total_net_duration_s: float = 0.0
    wall_net_duration_s: float = 0.0
    mean_net_duration_s: float = 0.0
    min_net_duration_s: float = 0.0
    max_net_duration_s: float = 0.0
    overhead_prints: int = 0
    total_overhead_s: float = 0.0
    total_energy_j: float | None = None
    mean_power_w: float | None = None
    peak_power_w: float | None = None


@dataclass(frozen=True, slots=True)
class ProfileSummary:
    """Complete analytical summary for a profiled capture.

    Attributes:
        trace: Parsed serial profile trace.
        span_metrics: Per-span measurements in chronological order.
        task_stats: Aggregated metrics per ``(prefix, name)``.
        prefix_stats: Aggregated metrics per ``prefix``.
        window_duration_s: Overall profiled timeline duration in seconds.
        has_power: ``True`` when synchronized SMU power metrics exist.
        sync_note: Description of SMU time synchronization, if applied.
    """

    trace: ProfileTrace
    span_metrics: tuple[SpanMetrics, ...]
    task_stats: tuple[TaskStats, ...]
    prefix_stats: tuple[PrefixStats, ...]
    window_duration_s: float
    has_power: bool
    sync_note: str = ""


def _integrate_window(
    start_s: float,
    end_s: float,
    time_s: np.ndarray,
    values: np.ndarray,
) -> tuple[float, float, float, float, float, int]:
    """Integrate ``values(time_s)`` over overlap with ``[start_s, end_s]``.

    Returns:
        Tuple ``(covered_s, integral, mean, min_v, max_v, interior_count)``.
    """
    t_min = float(time_s[0])
    t_max = float(time_s[-1])
    if end_s < t_min or start_s > t_max:
        return 0.0, 0.0, float("nan"), float("nan"), float("nan"), 0

    a = max(start_s, t_min)
    b = min(end_s, t_max)
    mask = (time_s > a) & (time_s < b)
    interior_t = time_s[mask]
    interior_v = values[mask]

    if b <= a:
        val = float(np.interp(a, time_s, values))
        return 0.0, 0.0, val, val, val, int(interior_t.size)

    v_a = float(np.interp(a, time_s, values))
    v_b = float(np.interp(b, time_s, values))
    xs = np.concatenate(([a], interior_t, [b]))
    ys = np.concatenate(([v_a], interior_v, [v_b]))
    integral = _trapezoid(ys, xs)
    covered = b - a
    return (
        covered,
        integral,
        integral / covered,
        float(np.min(ys)),
        float(np.max(ys)),
        int(interior_t.size),
    )


def _measure_span(
    span: TaskSpan,
    synced_smu: SyncedSMUTrace | None,
) -> SpanMetrics:
    """Compute SMU metrics over a single ``TaskSpan``."""
    if synced_smu is None or len(synced_smu.time_s) == 0:
        return SpanMetrics(span=span)

    covered, energy, mean_p, min_p, max_p, count = _integrate_window(
        span.start_s,
        span.end_s,
        synced_smu.time_s,
        synced_smu.power_w,
    )
    if np.isnan(mean_p):
        return SpanMetrics(span=span)

    mean_v: float | None = None
    if synced_smu.voltage_v is not None:
        _, _, mv, _, _, _ = _integrate_window(
            span.start_s,
            span.end_s,
            synced_smu.time_s,
            synced_smu.voltage_v,
        )
        if not np.isnan(mv):
            mean_v = mv

    mean_i: float | None = None
    if synced_smu.current_a is not None:
        _, _, mi, _, _, _ = _integrate_window(
            span.start_s,
            span.end_s,
            synced_smu.time_s,
            synced_smu.current_a,
        )
        if not np.isnan(mi):
            mean_i = mi

    return SpanMetrics(
        span=span,
        covered_s=covered,
        energy_j=energy,
        mean_power_w=mean_p,
        peak_power_w=max_p,
        min_power_w=min_p,
        mean_voltage_v=mean_v,
        mean_current_a=mean_i,
        sample_count=count,
        interpolated=(count == 0 and covered > 0.0),
    )


def _merge_intervals(
    intervals: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Merge overlapping ``(start, end)`` intervals."""
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def compute_profile_summary(
    trace: ProfileTrace,
    synced_smu: SyncedSMUTrace | None = None,
) -> ProfileSummary:
    """Compute per-span, per-task, and per-prefix profiling statistics.

    Args:
        trace: Parsed ``ProfileTrace`` from serial logs.
        synced_smu: Optional synchronized SMU power trace.

    Returns:
        ``ProfileSummary`` containing detailed timing and power breakdowns.
    """
    span_metrics = tuple(_measure_span(span, synced_smu) for span in trace.spans)

    if trace.spans:
        win_start = min(sp.start_s for sp in trace.spans)
        win_end = max(sp.end_s for sp in trace.spans)
        window_duration_s = max(0.0, win_end - win_start)
    else:
        window_duration_s = 0.0

    grouped_tasks: dict[tuple[str, str], list[SpanMetrics]] = defaultdict(list)
    grouped_prefix: dict[str, list[SpanMetrics]] = defaultdict(list)
    for item in span_metrics:
        grouped_tasks[(item.span.prefix, item.span.name)].append(item)
        grouped_prefix[item.span.prefix].append(item)

    task_stats: list[TaskStats] = []
    for (prefix, name), items in grouped_tasks.items():
        durs = np.asarray([m.span.duration_s for m in items], dtype=np.float64)
        net_durs = np.asarray([m.span.net_duration_s for m in items], dtype=np.float64)
        total_dur = float(np.sum(durs))
        pct = 100.0 * total_dur / window_duration_s if window_duration_s > 0.0 else 0.0

        power_items = [m for m in items if m.mean_power_w is not None]
        if power_items:
            covered_total = sum(m.covered_s for m in power_items)
            energy_total = sum(
                m.energy_j for m in power_items if m.energy_j is not None
            )
            mean_power = (
                energy_total / covered_total
                if covered_total > 0.0
                else float(
                    np.mean(
                        [
                            m.mean_power_w
                            for m in power_items
                            if m.mean_power_w is not None
                        ]
                    )
                )
            )
            peak_power = max(
                m.peak_power_w for m in power_items if m.peak_power_w is not None
            )
            min_power = min(
                m.min_power_w for m in power_items if m.min_power_w is not None
            )
            mean_energy = energy_total / len(power_items)

            v_items = [
                m
                for m in power_items
                if m.mean_voltage_v is not None and m.covered_s > 0.0
            ]
            mean_v = (
                sum((m.mean_voltage_v or 0.0) * m.covered_s for m in v_items)
                / sum(m.covered_s for m in v_items)
                if v_items
                else None
            )

            i_items = [
                m
                for m in power_items
                if m.mean_current_a is not None and m.covered_s > 0.0
            ]
            mean_i = (
                sum((m.mean_current_a or 0.0) * m.covered_s for m in i_items)
                / sum(m.covered_s for m in i_items)
                if i_items
                else None
            )
            samples = sum(m.sample_count for m in power_items)
        else:
            energy_total = None
            mean_energy = None
            mean_power = None
            peak_power = None
            min_power = None
            mean_v = None
            mean_i = None
            samples = 0

        task_stats.append(
            TaskStats(
                prefix=prefix,
                name=name,
                count=len(items),
                total_duration_s=total_dur,
                mean_duration_s=float(np.mean(durs)),
                min_duration_s=float(np.min(durs)),
                max_duration_s=float(np.max(durs)),
                std_duration_s=float(np.std(durs)),
                pct_window=pct,
                total_net_duration_s=float(np.sum(net_durs)),
                mean_net_duration_s=float(np.mean(net_durs)),
                min_net_duration_s=float(np.min(net_durs)),
                max_net_duration_s=float(np.max(net_durs)),
                overhead_prints=sum(m.span.overhead_prints for m in items),
                total_overhead_s=sum(m.span.overhead_s for m in items),
                total_energy_j=energy_total,
                mean_energy_j=mean_energy,
                mean_power_w=mean_power,
                peak_power_w=peak_power,
                min_power_w=min_power,
                mean_voltage_v=mean_v,
                mean_current_a=mean_i,
                smu_samples=samples,
            )
        )

    prefix_stats: list[PrefixStats] = []
    for prefix, items in grouped_prefix.items():
        durs = np.asarray([m.span.duration_s for m in items], dtype=np.float64)
        net_durs = np.asarray([m.span.net_duration_s for m in items], dtype=np.float64)
        merged = _merge_intervals([(m.span.start_s, m.span.end_s) for m in items])
        wall_dur = sum(end - start for start, end in merged)
        merged_net = _merge_intervals(
            [(m.span.start_s, m.span.start_s + m.span.net_duration_s) for m in items]
        )
        wall_net_dur = sum(end - start for start, end in merged_net)
        unique_names = {m.span.name for m in items}

        p_energy: float | None = None
        p_mean_power: float | None = None
        p_peak_power: float | None = None
        if synced_smu is not None and len(synced_smu.time_s) > 0:
            cov_sum = 0.0
            e_sum = 0.0
            peaks: list[float] = []
            means: list[float] = []
            for start, end in merged:
                cov, integ, mp, _, max_p, _ = _integrate_window(
                    start,
                    end,
                    synced_smu.time_s,
                    synced_smu.power_w,
                )
                if not np.isnan(mp):
                    cov_sum += cov
                    e_sum += integ
                    peaks.append(max_p)
                    means.append(mp)
            if means:
                p_energy = e_sum
                p_mean_power = (
                    e_sum / cov_sum if cov_sum > 0.0 else float(np.mean(means))
                )
                p_peak_power = max(peaks)

        prefix_stats.append(
            PrefixStats(
                prefix=prefix,
                task_count=len(unique_names),
                invocation_count=len(items),
                total_duration_s=float(np.sum(durs)),
                wall_duration_s=wall_dur,
                mean_duration_s=float(np.mean(durs)),
                min_duration_s=float(np.min(durs)),
                max_duration_s=float(np.max(durs)),
                total_net_duration_s=float(np.sum(net_durs)),
                wall_net_duration_s=wall_net_dur,
                mean_net_duration_s=float(np.mean(net_durs)),
                min_net_duration_s=float(np.min(net_durs)),
                max_net_duration_s=float(np.max(net_durs)),
                overhead_prints=sum(m.span.overhead_prints for m in items),
                total_overhead_s=sum(m.span.overhead_s for m in items),
                total_energy_j=p_energy,
                mean_power_w=p_mean_power,
                peak_power_w=p_peak_power,
            )
        )

    has_power = any(ts.mean_power_w is not None for ts in task_stats)
    return ProfileSummary(
        trace=trace,
        span_metrics=span_metrics,
        task_stats=tuple(task_stats),
        prefix_stats=tuple(prefix_stats),
        window_duration_s=window_duration_s,
        has_power=has_power,
        sync_note=synced_smu.note if synced_smu is not None else "",
    )


def _format_duration_col(seconds: float, use_ms: bool, has_ts: bool) -> str:
    """Format duration in ms, s, or raw index units."""
    if not has_ts:
        return f"{seconds:.1f}"
    if use_ms:
        return f"{seconds * 1000.0:.3f}"
    return f"{seconds:.4f}"


def _format_table(headers: list[str], rows: list[list[str]]) -> str:
    """Render an aligned plain-text ASCII table."""
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(cell))

    sep = "  ".join("-" * w for w in widths)
    head_line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    body = [
        "  ".join(
            cell.ljust(widths[i]) if i < 2 else cell.rjust(widths[i])
            for i, cell in enumerate(row)
        )
        for row in rows
    ]
    return "\n".join([head_line, sep, *body])


def format_summary_report(summary: ProfileSummary) -> str:
    """Format prefix and task execution statistics for terminal display.

    Args:
        summary: Computed ``ProfileSummary``.

    Returns:
        Multi-line human-readable report string.
    """
    trace = summary.trace
    has_ts = trace.has_timestamps
    use_ms = has_ts and summary.window_duration_s < 2.0
    t_unit = "ms" if use_ms else ("s" if has_ts else "idx")
    has_calib = trace.calib_overhead_s is not None

    max_power = max(
        (ts.peak_power_w for ts in summary.task_stats if ts.peak_power_w is not None),
        default=0.0,
    )
    use_mw = summary.has_power and max_power < 1.0
    p_unit = "mW" if use_mw else "W"
    e_unit = "mJ" if use_mw else "J"
    p_scale = 1000.0 if use_mw else 1.0

    lines: list[str] = []
    lines.append("Profile Summary")
    lines.append("===============")
    lines.append(
        f"Events: {len(trace.events)}  Spans: {len(trace.spans)}  "
        f"Prefixes: {', '.join(trace.prefixes) or 'none'}"
    )
    if has_ts:
        win_str = _format_duration_col(summary.window_duration_s, use_ms, True)
        lines.append(f"Profile window: {win_str} {t_unit}")
    else:
        lines.append("Timing: No timestamps in input; durations shown in line indices.")
    if has_calib and trace.calib_overhead_s is not None:
        model = trace.calib_model
        if model is not None and model.slope_s_per_byte > 0.0:
            t_mul = 1000.0 if use_ms else 1.0
            lengths = ", ".join(str(b) for b in model.byte_lengths)
            lines.append(
                f"Print overhead (CALIB): "
                f"{model.intercept_s * t_mul:.3f} {t_unit} + "
                f"{model.slope_s_per_byte * t_mul:.4f} {t_unit}/byte "
                f"(from {trace.calib_count} CALIB span(s): {lengths} B)"
            )
        else:
            calib_str = _format_duration_col(trace.calib_overhead_s, use_ms, has_ts)
            src_note = (
                f"from {trace.calib_count} CALIB span(s)"
                if trace.calib_count > 0
                else "manual override"
            )
            lines.append(
                f"Print overhead (CALIB): {calib_str} {t_unit}/print ({src_note})"
            )
    if summary.sync_note:
        lines.append(f"SMU Sync: {summary.sync_note}")
    if trace.unmatched_starts or trace.unmatched_ends:
        lines.append(
            f"Warnings: {len(trace.unmatched_starts)} unmatched START, "
            f"{len(trace.unmatched_ends)} unmatched END"
        )
    if trace.sequential_starts:
        details = ", ".join(
            f"{curr.prefix}:{curr.name} ({curr.file}:{curr.line} after "
            f"{prev.file}:{prev.line})"
            for prev, curr in trace.sequential_starts
        )
        lines.append(
            f"Warning: {len(trace.sequential_starts)} sequential START "
            f"without END — something may be wrong with the code: {details}"
        )

    if not summary.task_stats:
        lines.append("\nNo completed task spans found.")
        return "\n".join(lines)

    # Prefix summary table
    if has_calib:
        p_headers = [
            "Prefix",
            "Tasks",
            "Runs",
            f"Raw ({t_unit})",
            "Prints",
            f"Overhead ({t_unit})",
            f"Net ({t_unit})",
            f"Wall Net ({t_unit})",
        ]
    else:
        p_headers = [
            "Prefix",
            "Tasks",
            "Runs",
            f"Total ({t_unit})",
            f"Wall ({t_unit})",
            f"Mean ({t_unit})",
            f"Min ({t_unit})",
            f"Max ({t_unit})",
        ]
    if summary.has_power:
        p_headers.extend([f"Mean ({p_unit})", f"Peak ({p_unit})", f"Energy ({e_unit})"])

    p_rows: list[list[str]] = []
    for ps in summary.prefix_stats:
        if has_calib:
            row = [
                ps.prefix,
                str(ps.task_count),
                str(ps.invocation_count),
                _format_duration_col(ps.total_duration_s, use_ms, has_ts),
                str(ps.overhead_prints),
                _format_duration_col(ps.total_overhead_s, use_ms, has_ts),
                _format_duration_col(ps.total_net_duration_s, use_ms, has_ts),
                _format_duration_col(ps.wall_net_duration_s, use_ms, has_ts),
            ]
        else:
            row = [
                ps.prefix,
                str(ps.task_count),
                str(ps.invocation_count),
                _format_duration_col(ps.total_duration_s, use_ms, has_ts),
                _format_duration_col(ps.wall_duration_s, use_ms, has_ts),
                _format_duration_col(ps.mean_duration_s, use_ms, has_ts),
                _format_duration_col(ps.min_duration_s, use_ms, has_ts),
                _format_duration_col(ps.max_duration_s, use_ms, has_ts),
            ]
        if summary.has_power:
            row.extend(
                [
                    f"{ps.mean_power_w * p_scale:.3f}"
                    if ps.mean_power_w is not None
                    else "N/A",
                    f"{ps.peak_power_w * p_scale:.3f}"
                    if ps.peak_power_w is not None
                    else "N/A",
                    f"{ps.total_energy_j * p_scale:.4f}"
                    if ps.total_energy_j is not None
                    else "N/A",
                ]
            )
        p_rows.append(row)

    lines.append("\nBy Prefix:")
    lines.append(_format_table(p_headers, p_rows))

    # Task summary table
    if has_calib:
        t_headers = [
            "Prefix",
            "Task",
            "Runs",
            f"Raw ({t_unit})",
            "Prints",
            f"Overhead ({t_unit})",
            f"Net ({t_unit})",
            f"Mean Net ({t_unit})",
            "Window (%)",
        ]
    else:
        t_headers = [
            "Prefix",
            "Task",
            "Runs",
            f"Total ({t_unit})",
            f"Mean ({t_unit})",
            f"Min ({t_unit})",
            f"Max ({t_unit})",
            "Window (%)",
        ]
    if summary.has_power:
        t_headers.extend(
            [
                f"Mean ({p_unit})",
                f"Peak ({p_unit})",
                f"Energy ({e_unit})",
                "SMU N",
            ]
        )

    t_rows: list[list[str]] = []
    for ts in summary.task_stats:
        if has_calib:
            row = [
                ts.prefix,
                ts.name,
                str(ts.count),
                _format_duration_col(ts.total_duration_s, use_ms, has_ts),
                str(ts.overhead_prints),
                _format_duration_col(ts.total_overhead_s, use_ms, has_ts),
                _format_duration_col(ts.total_net_duration_s, use_ms, has_ts),
                _format_duration_col(ts.mean_net_duration_s, use_ms, has_ts),
                f"{ts.pct_window:.1f}%",
            ]
        else:
            row = [
                ts.prefix,
                ts.name,
                str(ts.count),
                _format_duration_col(ts.total_duration_s, use_ms, has_ts),
                _format_duration_col(ts.mean_duration_s, use_ms, has_ts),
                _format_duration_col(ts.min_duration_s, use_ms, has_ts),
                _format_duration_col(ts.max_duration_s, use_ms, has_ts),
                f"{ts.pct_window:.1f}%",
            ]
        if summary.has_power:
            row.extend(
                [
                    f"{ts.mean_power_w * p_scale:.3f}"
                    if ts.mean_power_w is not None
                    else "N/A",
                    f"{ts.peak_power_w * p_scale:.3f}"
                    if ts.peak_power_w is not None
                    else "N/A",
                    f"{ts.total_energy_j * p_scale:.4f}"
                    if ts.total_energy_j is not None
                    else "N/A",
                    str(ts.smu_samples),
                ]
            )
        t_rows.append(row)

    lines.append("\nBy Task:")
    lines.append(_format_table(t_headers, t_rows))
    return "\n".join(lines)


def export_summary(summary: ProfileSummary, path: Path) -> Path:
    """Export per-task and per-prefix statistics to JSON or CSV.

    Args:
        summary: Computed ``ProfileSummary``.
        path: Output path (``.json`` writes structured prefix+task JSON; any
            other extension writes a flat task CSV).

    Returns:
        Path written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".json":
        payload = {
            "window_duration_s": summary.window_duration_s,
            "has_timestamps": summary.trace.has_timestamps,
            "calib_overhead_s": summary.trace.calib_overhead_s,
            "calib_count": summary.trace.calib_count,
            "calib_model": (
                {
                    "intercept_s": summary.trace.calib_model.intercept_s,
                    "slope_s_per_byte": summary.trace.calib_model.slope_s_per_byte,
                    "sample_count": summary.trace.calib_model.sample_count,
                    "byte_lengths": list(summary.trace.calib_model.byte_lengths),
                }
                if summary.trace.calib_model is not None
                else None
            ),
            "has_power": summary.has_power,
            "sync_note": summary.sync_note,
            "sequential_starts": [
                {
                    "prefix": curr.prefix,
                    "name": curr.name,
                    "previous_file": prev.file,
                    "previous_line": prev.line,
                    "current_file": curr.file,
                    "current_line": curr.line,
                }
                for prev, curr in summary.trace.sequential_starts
            ],
            "prefixes": [
                {
                    "prefix": ps.prefix,
                    "task_count": ps.task_count,
                    "invocation_count": ps.invocation_count,
                    "total_duration_s": ps.total_duration_s,
                    "wall_duration_s": ps.wall_duration_s,
                    "mean_duration_s": ps.mean_duration_s,
                    "min_duration_s": ps.min_duration_s,
                    "max_duration_s": ps.max_duration_s,
                    "total_net_duration_s": ps.total_net_duration_s,
                    "wall_net_duration_s": ps.wall_net_duration_s,
                    "mean_net_duration_s": ps.mean_net_duration_s,
                    "min_net_duration_s": ps.min_net_duration_s,
                    "max_net_duration_s": ps.max_net_duration_s,
                    "overhead_prints": ps.overhead_prints,
                    "total_overhead_s": ps.total_overhead_s,
                    "total_energy_j": ps.total_energy_j,
                    "mean_power_w": ps.mean_power_w,
                    "peak_power_w": ps.peak_power_w,
                }
                for ps in summary.prefix_stats
            ],
            "tasks": [
                {
                    "prefix": ts.prefix,
                    "name": ts.name,
                    "count": ts.count,
                    "total_duration_s": ts.total_duration_s,
                    "mean_duration_s": ts.mean_duration_s,
                    "min_duration_s": ts.min_duration_s,
                    "max_duration_s": ts.max_duration_s,
                    "std_duration_s": ts.std_duration_s,
                    "pct_window": ts.pct_window,
                    "total_net_duration_s": ts.total_net_duration_s,
                    "mean_net_duration_s": ts.mean_net_duration_s,
                    "min_net_duration_s": ts.min_net_duration_s,
                    "max_net_duration_s": ts.max_net_duration_s,
                    "overhead_prints": ts.overhead_prints,
                    "total_overhead_s": ts.total_overhead_s,
                    "total_energy_j": ts.total_energy_j,
                    "mean_energy_j": ts.mean_energy_j,
                    "mean_power_w": ts.mean_power_w,
                    "peak_power_w": ts.peak_power_w,
                    "min_power_w": ts.min_power_w,
                    "mean_voltage_v": ts.mean_voltage_v,
                    "mean_current_a": ts.mean_current_a,
                    "smu_samples": ts.smu_samples,
                }
                for ts in summary.task_stats
            ],
        }
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return path

    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "prefix",
                "name",
                "count",
                "total_duration_s",
                "mean_duration_s",
                "min_duration_s",
                "max_duration_s",
                "std_duration_s",
                "pct_window",
                "total_net_duration_s",
                "mean_net_duration_s",
                "min_net_duration_s",
                "max_net_duration_s",
                "overhead_prints",
                "total_overhead_s",
                "total_energy_j",
                "mean_energy_j",
                "mean_power_w",
                "peak_power_w",
                "min_power_w",
                "mean_voltage_v",
                "mean_current_a",
                "smu_samples",
            ]
        )
        for ts in summary.task_stats:
            writer.writerow(
                [
                    ts.prefix,
                    ts.name,
                    ts.count,
                    ts.total_duration_s,
                    ts.mean_duration_s,
                    ts.min_duration_s,
                    ts.max_duration_s,
                    ts.std_duration_s,
                    ts.pct_window,
                    ts.total_net_duration_s,
                    ts.mean_net_duration_s,
                    ts.min_net_duration_s,
                    ts.max_net_duration_s,
                    ts.overhead_prints,
                    ts.total_overhead_s,
                    ts.total_energy_j,
                    ts.mean_energy_j,
                    ts.mean_power_w,
                    ts.peak_power_w,
                    ts.min_power_w,
                    ts.mean_voltage_v,
                    ts.mean_current_a,
                    ts.smu_samples,
                ]
            )
    return path
