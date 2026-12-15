"""Parse, synchronize, summarize, and plot ENTS profiler and SMU traces."""

from .parser import (
    CALIB_PREFIX,
    CalibModel,
    ProfileEvent,
    ProfileTrace,
    TaskSpan,
    fit_calib_model,
    parse_profile_files,
    parse_profile_lines,
    profile_event_byte_length,
)
from .plots import plot_profile
from .smu import SMUClient, SMUTrace, load_smu_trace, save_smu_csv
from .stats import (
    PrefixStats,
    ProfileSummary,
    SpanMetrics,
    TaskStats,
    compute_profile_summary,
    export_summary,
    format_summary_report,
)
from .sync import SYNC_MODES, SyncedSMUTrace, sync_smu_trace

__all__ = [
    "CALIB_PREFIX",
    "SYNC_MODES",
    "CalibModel",
    "PrefixStats",
    "ProfileEvent",
    "ProfileSummary",
    "ProfileTrace",
    "SMUClient",
    "SMUTrace",
    "SpanMetrics",
    "SyncedSMUTrace",
    "TaskSpan",
    "TaskStats",
    "compute_profile_summary",
    "export_summary",
    "fit_calib_model",
    "format_summary_report",
    "load_smu_trace",
    "parse_profile_files",
    "parse_profile_lines",
    "plot_profile",
    "profile_event_byte_length",
    "save_smu_csv",
    "sync_smu_trace",
]
