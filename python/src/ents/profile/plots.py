"""Visualization helpers for serial task execution and SMU power traces."""

from __future__ import annotations

import logging
from collections import OrderedDict
from pathlib import Path

import matplotlib
import matplotlib.pyplot as plt
from matplotlib.axes import Axes
from matplotlib.figure import Figure
from matplotlib.patches import Patch

from .stats import ProfileSummary
from .sync import SyncedSMUTrace

logger = logging.getLogger(__name__)

_NON_INTERACTIVE_BACKENDS = frozenset(
    {"agg", "cairo", "pdf", "pgf", "ps", "svg", "template"}
)
_PALETTE = (
    "#1f77b4",
    "#ff7f0e",
    "#2ca02c",
    "#d62728",
    "#9467bd",
    "#8c564b",
    "#e377c2",
    "#17becf",
)


def is_interactive_backend() -> bool:
    """Return ``True`` if the active Matplotlib backend supports GUI windows."""
    return matplotlib.get_backend().lower() not in _NON_INTERACTIVE_BACKENDS


def _prefix_colors(prefixes: tuple[str, ...]) -> dict[str, str]:
    """Assign a consistent color hex string to each profile prefix."""
    return {
        prefix: _PALETTE[idx % len(_PALETTE)] for idx, prefix in enumerate(prefixes)
    }


def _ordered_tracks(
    summary: ProfileSummary,
) -> list[tuple[str, str]]:
    """Order ``(prefix, name)`` tracks grouped by prefix appearance."""
    grouped: OrderedDict[str, list[str]] = OrderedDict()
    for ts in summary.task_stats:
        grouped.setdefault(ts.prefix, [])
        if ts.name not in grouped[ts.prefix]:
            grouped[ts.prefix].append(ts.name)

    tracks: list[tuple[str, str]] = []
    for prefix, names in grouped.items():
        for name in names:
            tracks.append((prefix, name))
    return tracks


def _choose_plot_window(
    summary: ProfileSummary,
    synced_smu: SyncedSMUTrace | None,
    full_trace: bool = False,
) -> tuple[float, float]:
    """Compute ``(x_min_s, x_max_s)`` in seconds for synchronized axes."""
    span_xs = [sp.start_s for sp in summary.trace.spans] + [
        sp.end_s for sp in summary.trace.spans
    ]
    if not full_trace and span_xs:
        s_min = min(span_xs)
        s_max = max(span_xs)
        s_span = max(s_max - s_min, 1e-6)
        if synced_smu is not None and len(synced_smu.time_s) > 0:
            smu_min = float(synced_smu.time_s[0])
            smu_max = float(synced_smu.time_s[-1])
            if (smu_max - smu_min) <= s_span * 3.0:
                lo = min(s_min, smu_min)
                hi = max(s_max, smu_max)
                span = max(hi - lo, 1e-6)
                return lo - span * 0.03, hi + span * 0.24
        return s_min - s_span * 0.03, s_max + s_span * 0.24

    all_xs = list(span_xs)
    if synced_smu is not None and len(synced_smu.time_s) > 0:
        all_xs.extend((float(synced_smu.time_s[0]), float(synced_smu.time_s[-1])))
    if not all_xs:
        return 0.0, 1.0
    lo = min(all_xs)
    hi = max(all_xs)
    span = max(hi - lo, 1e-6)
    return lo - span * 0.03, hi + span * 0.24


def _choose_time_scale(
    summary: ProfileSummary,
    x_window_s: tuple[float, float],
) -> tuple[float, str]:
    """Select ``(multiplier, unit_label)`` for the plot time axis."""
    if not summary.trace.has_timestamps:
        return 1.0, "Line Index"

    span = x_window_s[1] - x_window_s[0]
    if span < 2.0:
        return 1000.0, "Time (ms)"
    return 1.0, "Time (s)"


def _plot_timeline(
    ax: Axes,
    summary: ProfileSummary,
    tracks: list[tuple[str, str]],
    colors: dict[str, str],
    t_scale: float,
    t_label: str,
    x_window_s: tuple[float, float],
) -> None:
    """Draw Gantt-style task execution intervals on ``ax``."""
    if not tracks:
        ax.text(
            0.5,
            0.5,
            "No completed task spans",
            ha="center",
            va="center",
            transform=ax.transAxes,
            color="#64748b",
        )
        ax.set_yticks([])
        ax.set_xlabel(t_label)
        ax.set_title("Execution Timeline")
        return

    track_y = {track: idx for idx, track in enumerate(tracks)}
    labels = [f"{prefix}: {name}" for prefix, name in tracks]

    xs_all = [sp.start_s * t_scale for sp in summary.trace.spans] + [
        sp.end_s * t_scale for sp in summary.trace.spans
    ]
    x_span = (max(xs_all) - min(xs_all)) if xs_all else 1.0
    min_width = max(x_span * 0.006, 1e-6)

    spans = summary.trace.spans
    annotate_bars = len(spans) <= 24
    has_calib = summary.trace.calib_overhead_s is not None
    if t_scale == 1000.0:
        dur_unit = "ms"
    elif summary.trace.has_timestamps:
        dur_unit = "s"
    else:
        dur_unit = "idx"

    for sp in spans:
        y = track_y[(sp.prefix, sp.name)]
        start_x = sp.start_s * t_scale
        raw_w = sp.duration_s * t_scale
        draw_raw_w = max(raw_w, min_width)
        color = colors.get(sp.prefix, _PALETTE[0])

        if has_calib and sp.overhead_s > 0.0:
            # Show full measured interval hatched for print overhead, and solid
            # foreground bar for net execution duration.
            ax.barh(
                y,
                draw_raw_w,
                left=start_x,
                height=0.58,
                color=color,
                edgecolor="#475569",
                linewidth=0.8,
                hatch="///",
                alpha=0.28,
                zorder=2,
            )
            net_w = sp.net_duration_s * t_scale
            if net_w > 0.0:
                ax.barh(
                    y,
                    max(net_w, min_width),
                    left=start_x,
                    height=0.58,
                    color=color,
                    edgecolor="#1e293b",
                    linewidth=0.9,
                    alpha=0.92,
                    zorder=3,
                )
        else:
            ax.barh(
                y,
                draw_raw_w,
                left=start_x,
                height=0.58,
                color=color,
                edgecolor="#1e293b",
                linewidth=0.8,
                alpha=0.88,
                zorder=3,
            )

        if annotate_bars:
            if has_calib and sp.overhead_s > 0.0 and summary.trace.has_timestamps:
                dur_str = (
                    f"{sp.net_duration_s * t_scale:.2f} {dur_unit} net "
                    f"({sp.duration_s * t_scale:.2f} raw)"
                )
            elif summary.trace.has_timestamps:
                dur_str = f"{sp.duration_s * t_scale:.2f} {dur_unit}"
            else:
                dur_str = f"{sp.duration_s:.0f}"
            ax.text(
                start_x + draw_raw_w + x_span * 0.012,
                y,
                dur_str,
                va="center",
                ha="left",
                fontsize=8,
                color="#1f2937",
            )

    # Subtle dividers between prefix groups
    for idx in range(1, len(tracks)):
        if tracks[idx][0] != tracks[idx - 1][0]:
            ax.axhline(
                idx - 0.5,
                color="#cbd5e1",
                linestyle="--",
                linewidth=0.9,
            )

    ax.set_yticks(range(len(tracks)))
    ax.set_yticklabels(labels)
    ax.invert_yaxis()
    ax.set_xlabel(t_label)
    ax.set_title("Execution Timeline")
    ax.grid(axis="x", linestyle=":", alpha=0.6, zorder=0)

    ax.set_xlim(x_window_s[0] * t_scale, x_window_s[1] * t_scale)

    legend_handles = [
        Patch(facecolor=colors[p], edgecolor="#1e293b", label=p) for p in colors
    ]
    if has_calib:
        legend_handles.append(
            Patch(
                facecolor="#e2e8f0",
                edgecolor="#475569",
                hatch="///",
                label="Print overhead (CALIB)",
            )
        )
    if legend_handles:
        ax.legend(
            handles=legend_handles,
            title="Legend",
            loc="upper right",
            framealpha=0.92,
            fontsize=8,
            title_fontsize=8,
        )


def _plot_smu_trace(
    ax: Axes,
    summary: ProfileSummary,
    synced_smu: SyncedSMUTrace,
    colors: dict[str, str],
    t_scale: float,
    x_window_s: tuple[float, float],
) -> None:
    """Draw aligned SMU power trace and task interval shading on ``ax``."""
    in_win = (synced_smu.time_s >= x_window_s[0]) & (synced_smu.time_s <= x_window_s[1])
    vis_p = synced_smu.power_w[in_win] if in_win.any() else synced_smu.power_w
    max_p = float(vis_p.max()) if len(vis_p) > 0 else 0.0
    min_p = float(vis_p.min()) if len(vis_p) > 0 else 0.0
    use_mw = max_p < 1.0
    p_scale = 1000.0 if use_mw else 1.0
    p_unit = "mW" if use_mw else "W"

    t_vals = synced_smu.time_s * t_scale
    p_vals = synced_smu.power_w * p_scale

    ax.plot(
        t_vals,
        p_vals,
        color="#0f172a",
        linewidth=1.3,
        label=f"SMU Power ({p_unit})",
        zorder=3,
    )

    seen_prefixes: set[str] = set()
    for sp in summary.trace.spans:
        color = colors.get(sp.prefix, _PALETTE[0])
        label = sp.prefix if sp.prefix not in seen_prefixes else None
        seen_prefixes.add(sp.prefix)
        ax.axvspan(
            sp.start_s * t_scale,
            sp.end_s * t_scale,
            color=color,
            alpha=0.18,
            label=label,
            zorder=1,
        )

    if synced_smu.threshold_w is not None:
        thresh_val = synced_smu.threshold_w * p_scale
        ax.axhline(
            thresh_val,
            color="#dc2626",
            linestyle="--",
            linewidth=0.9,
            label=f"Edge threshold ({thresh_val:.2f} {p_unit})",
        )

    if len(vis_p) > 0:
        y_lo = min_p * p_scale
        y_hi = max_p * p_scale
        if synced_smu.threshold_w is not None:
            t_v = synced_smu.threshold_w * p_scale
            y_lo = min(y_lo, t_v)
            y_hi = max(y_hi, t_v)
        y_span = max(y_hi - y_lo, max(abs(y_hi) * 0.05, 1e-6))
        ax.set_ylim(y_lo - y_span * 0.15, y_hi + y_span * 0.20)
    ax.set_xlim(x_window_s[0] * t_scale, x_window_s[1] * t_scale)

    ax.set_ylabel(f"Power ({p_unit})")
    title = "SMU Power Trace"
    if synced_smu.mode:
        title += f" (sync: {synced_smu.mode}, offset: {synced_smu.offset_s:+.4f}s)"
    ax.set_title(title)
    ax.grid(True, linestyle=":", alpha=0.6, zorder=0)
    ax.legend(loc="upper right", fontsize=8, framealpha=0.9)


def _plot_task_breakdown(
    ax: Axes,
    summary: ProfileSummary,
    tracks: list[tuple[str, str]],
    colors: dict[str, str],
    t_scale: float,
) -> None:
    """Draw horizontal summary bars for task duration or energy/power."""
    stats_map = {(ts.prefix, ts.name): ts for ts in summary.task_stats}
    ordered = [stats_map[t] for t in tracks if t in stats_map]
    if not ordered:
        ax.text(
            0.5,
            0.5,
            "No completed task spans",
            ha="center",
            va="center",
            transform=ax.transAxes,
            color="#64748b",
        )
        ax.set_yticks([])
        ax.set_title("Task Breakdown")
        return

    labels = [f"{ts.prefix}: {ts.name}" for ts in ordered]
    bar_colors = [colors.get(ts.prefix, _PALETTE[0]) for ts in ordered]

    if summary.has_power:
        energies = [
            ts.total_energy_j if ts.total_energy_j is not None else 0.0
            for ts in ordered
        ]
        max_e = max(energies, default=0.0)
        use_mj = max_e < 1.0
        e_scale = 1000.0 if use_mj else 1.0
        e_unit = "mJ" if use_mj else "J"
        p_scale = 1000.0 if use_mj else 1.0
        p_unit = "mW" if use_mj else "W"

        vals = [e * e_scale for e in energies]
        ax.barh(
            range(len(ordered)),
            vals,
            color=bar_colors,
            edgecolor="#1e293b",
            linewidth=0.8,
            height=0.58,
            alpha=0.88,
            zorder=3,
        )
        max_v = max(vals, default=1.0) or 1.0
        for idx, ts in enumerate(ordered):
            if ts.total_energy_j is not None and ts.mean_power_w is not None:
                text = (
                    f"{ts.total_energy_j * e_scale:.3f} {e_unit} "
                    f"({ts.mean_power_w * p_scale:.2f} {p_unit} avg)"
                )
            else:
                text = "N/A"
            ax.text(
                vals[idx] + max_v * 0.015,
                idx,
                text,
                va="center",
                ha="left",
                fontsize=8,
            )
        ax.set_xlim(0.0, max_v * 1.32)
        ax.set_xlabel(f"Total Energy ({e_unit})")
        ax.set_title("Energy & Average Power by Task")
    else:
        raw_durs = [ts.total_duration_s * t_scale for ts in ordered]
        net_durs = [ts.total_net_duration_s * t_scale for ts in ordered]
        has_calib = summary.trace.calib_overhead_s is not None
        dur_unit = (
            "ms"
            if t_scale == 1000.0
            else ("s" if summary.trace.has_timestamps else "idx")
        )
        if has_calib:
            ax.barh(
                range(len(ordered)),
                raw_durs,
                color=bar_colors,
                edgecolor="#475569",
                linewidth=0.8,
                height=0.58,
                hatch="///",
                alpha=0.28,
                zorder=2,
            )
            ax.barh(
                range(len(ordered)),
                net_durs,
                color=bar_colors,
                edgecolor="#1e293b",
                linewidth=0.9,
                height=0.58,
                alpha=0.92,
                zorder=3,
            )
        else:
            ax.barh(
                range(len(ordered)),
                raw_durs,
                color=bar_colors,
                edgecolor="#1e293b",
                linewidth=0.8,
                height=0.58,
                alpha=0.88,
                zorder=3,
            )

        max_d = max(raw_durs, default=1.0) or 1.0
        for idx, ts in enumerate(ordered):
            suffix = f", n={ts.count}" if ts.count > 1 else ""
            if has_calib and summary.trace.has_timestamps:
                text = (
                    f"{net_durs[idx]:.2f} {dur_unit} net "
                    f"({raw_durs[idx]:.2f} raw, {ts.overhead_prints}p{suffix})"
                )
            elif summary.trace.has_timestamps:
                n_sfx = f" (n={ts.count})" if ts.count > 1 else ""
                text = f"{raw_durs[idx]:.2f} {dur_unit}{n_sfx}"
            else:
                n_sfx = f" (n={ts.count})" if ts.count > 1 else ""
                text = f"{raw_durs[idx]:.0f}{n_sfx}"
            ax.text(
                raw_durs[idx] + max_d * 0.015,
                idx,
                text,
                va="center",
                ha="left",
                fontsize=8,
            )
        ax.set_xlim(0.0, max_d * (1.50 if has_calib else 1.25))
        ax.set_xlabel(f"Duration ({dur_unit})")
        ax.set_title(
            "Execution Duration by Task (Net vs Raw)"
            if has_calib
            else "Execution Duration by Task"
        )
        if has_calib:
            ax.legend(
                handles=[
                    Patch(
                        facecolor="#1f77b4",
                        edgecolor="#1e293b",
                        label="Net (overhead-corrected)",
                    ),
                    Patch(
                        facecolor="#e2e8f0",
                        edgecolor="#475569",
                        hatch="///",
                        label="Print overhead (CALIB)",
                    ),
                ],
                loc="upper right",
                fontsize=8,
                framealpha=0.92,
            )

    ax.set_yticks(range(len(ordered)))
    ax.set_yticklabels(labels)
    ax.invert_yaxis()
    ax.grid(axis="x", linestyle=":", alpha=0.6, zorder=0)


def plot_profile(
    summary: ProfileSummary,
    synced_smu: SyncedSMUTrace | None = None,
    output_path: Path | None = None,
    show: bool = True,
    title: str | None = None,
    full_trace: bool = False,
) -> Figure:
    """Plot task execution timeline, optional synced SMU trace, and summary.

    Args:
        summary: Computed ``ProfileSummary`` to visualize.
        synced_smu: Optional synchronized SMU power trace.
        output_path: Optional image path (PNG/SVG/PDF) to save the figure.
        show: Whether to display the interactive figure window when supported.
        title: Optional suptitle overriding the default figure title.
        full_trace: When ``True``, show the entire SMU trace span rather than
            zooming to the profiled execution window.

    Returns:
        Constructed Matplotlib ``Figure``.

    Raises:
        ValueError: If ``summary`` contains no completed task spans and no SMU
            trace.
    """
    if not summary.trace.spans and synced_smu is None:
        msg = "Nothing to plot: no task spans or SMU trace data available"
        raise ValueError(msg)

    tracks = _ordered_tracks(summary)
    colors = _prefix_colors(summary.trace.prefixes)
    x_window_s = _choose_plot_window(summary, synced_smu, full_trace=full_trace)
    t_scale, t_label = _choose_time_scale(summary, x_window_s)

    n_tracks = max(len(tracks), 1)
    if synced_smu is not None:
        fig_height = max(7.0, 4.2 + 0.55 * n_tracks)
        ratios = [1.5, max(1.2, 0.35 * n_tracks), 1.2]
        fig, axes = plt.subplots(
            3,
            1,
            figsize=(11.5, fig_height),
            gridspec_kw={"height_ratios": ratios},
            constrained_layout=True,
        )
        ax_smu, ax_timeline, ax_summary = axes
        ax_timeline.sharex(ax_smu)
        _plot_smu_trace(ax_smu, summary, synced_smu, colors, t_scale, x_window_s)
        _plot_timeline(
            ax_timeline,
            summary,
            tracks,
            colors,
            t_scale,
            t_label,
            x_window_s,
        )
        _plot_task_breakdown(ax_summary, summary, tracks, colors, t_scale)
    else:
        fig_height = max(5.2, 2.8 + 0.5 * n_tracks)
        fig, axes = plt.subplots(
            2,
            1,
            figsize=(11.0, fig_height),
            gridspec_kw={"height_ratios": [max(1.4, 0.45 * n_tracks), 1.1]},
            constrained_layout=True,
        )
        ax_timeline, ax_summary = axes
        _plot_timeline(
            ax_timeline,
            summary,
            tracks,
            colors,
            t_scale,
            t_label,
            x_window_s,
        )
        _plot_task_breakdown(ax_summary, summary, tracks, colors, t_scale)

    fig_title = title or "ENTS Execution Profile"
    if summary.trace.prefixes:
        fig_title += f" ({', '.join(summary.trace.prefixes)})"
    if summary.trace.calib_overhead_s is not None and summary.trace.has_timestamps:
        model = summary.trace.calib_model
        if model is not None and model.slope_s_per_byte > 0.0:
            fig_title += (
                f" — Overhead: {model.intercept_s * 1000.0:.2f} ms + "
                f"{model.slope_s_per_byte * 1000.0:.3f} ms/B"
            )
        else:
            calib_ms = summary.trace.calib_overhead_s * 1000.0
            fig_title += f" — Print Overhead: {calib_ms:.2f} ms/msg"
    fig.suptitle(fig_title, fontsize=13, fontweight="bold")

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(output_path, dpi=150, bbox_inches="tight")
        logger.info("Saved profile plot to %s", output_path)

    if show:
        if is_interactive_backend():
            plt.show()
        else:
            logger.info(
                "Skipping interactive plot window on non-GUI backend %r; "
                "pass --output <path.png> to save the figure.",
                matplotlib.get_backend(),
            )

    return fig
