"""Unit tests for ``ents.profile`` and ``ents.calibrate`` deprecations."""

from __future__ import annotations

import argparse
import io
import json
import tempfile
import unittest
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import matplotlib
import numpy as np

matplotlib.use("Agg")

from ents.calibrate import ping_smu, ping_sps, recorder
from ents.cli import calibrate as cli_calibrate
from ents.profile import (
    CalibModel,
    SMUClient,
    SMUTrace,
    compute_profile_summary,
    export_summary,
    fit_calib_model,
    format_summary_report,
    load_smu_trace,
    parse_profile_files,
    parse_profile_lines,
    plot_profile,
    profile_event_byte_length,
    save_smu_csv,
    sync_smu_trace,
)
from ents.profile.runner import handle_profile_cli

SAMPLE_PROFILE_LINES = [
    "[2026-12-10T15:18:37.649513-08:00] \ufffdInitialization complete. Entering main loop...",
    "[2026-12-10T15:18:37.664449-08:00] INFO  main.c:39: Profile Example",
    "[2026-12-10T15:18:37.674574-08:00] PROFILE main.c:9 PWR one START",
    "[2026-12-10T15:18:37.684574-08:00] PROFILE main.c:13 PWR one END",
    "[2026-12-10T15:18:37.694574-08:00] PROFILE main.c:18 PWR two START",
    "[2026-12-10T15:18:37.704574-08:00] PROFILE main.c:19 TIME twothree START",
    "[2026-12-10T15:18:37.714574-08:00] PROFILE main.c:23 PWR two END",
    "[2026-12-10T15:18:37.724574-08:00] PROFILE main.c:27 PWR three START",
    "[2026-12-10T15:18:37.736188-08:00] INFO  main.c:29: Three happend",
    "[2026-12-10T15:18:37.744574-08:00] tock$ PROFILE main.c:31 PWR three END",
    "[2026-12-10T15:18:37.754574-08:00] PROFILE main.c:32 TIME twothree END",
]


class TestProfileParser(unittest.TestCase):
    """Tests parsing serial profiler output into events and spans."""

    def test_parse_examples_profile_lines(self) -> None:
        """Parse PWR and TIME spans including interleaved ``tock$`` lines."""
        trace = parse_profile_lines(SAMPLE_PROFILE_LINES)
        self.assertTrue(trace.has_timestamps)
        self.assertEqual(trace.prefixes, ("PWR", "TIME"))
        self.assertEqual(len(trace.events), 8)
        self.assertEqual(len(trace.spans), 4)
        self.assertEqual(trace.unmatched_starts, ())
        self.assertEqual(trace.unmatched_ends, ())

        by_key = {(sp.prefix, sp.name): sp for sp in trace.spans}
        self.assertAlmostEqual(by_key[("PWR", "one")].duration_s, 0.010, places=5)
        self.assertAlmostEqual(by_key[("PWR", "two")].duration_s, 0.020, places=5)
        self.assertAlmostEqual(by_key[("PWR", "three")].duration_s, 0.020, places=5)
        self.assertAlmostEqual(by_key[("TIME", "twothree")].duration_s, 0.050, places=5)

    def test_prefix_filter(self) -> None:
        """Filter parsed events and spans by prefix."""
        pwr_only = parse_profile_lines(SAMPLE_PROFILE_LINES, prefixes=["PWR"])
        self.assertEqual(pwr_only.prefixes, ("PWR",))
        self.assertEqual(len(pwr_only.spans), 3)

        time_only = parse_profile_lines(SAMPLE_PROFILE_LINES, prefixes=["TIME"])
        self.assertEqual(time_only.prefixes, ("TIME",))
        self.assertEqual(len(time_only.spans), 1)
        self.assertAlmostEqual(time_only.spans[0].start_s, 0.0)
        self.assertAlmostEqual(time_only.spans[0].duration_s, 0.050, places=5)

    def test_reboot_resets_open_spans_and_untimed_fallback(self) -> None:
        """Handle incomplete spans across reboots and untimed lines."""
        lines = [
            "[2026-12-10T15:00:00.000-08:00] PROFILE main.c:9 PWR crash START",
            "[2026-12-10T15:00:00.500-08:00] Initialization complete. Entering main loop...",
            "[2026-12-10T15:00:00.600-08:00] PROFILE main.c:9 PWR crash START",
            "[2026-12-10T15:00:00.620-08:00] PROFILE main.c:13 PWR crash END",
        ]
        trace = parse_profile_lines(lines)
        self.assertEqual(len(trace.spans), 1)
        self.assertAlmostEqual(trace.spans[0].duration_s, 0.020, places=5)
        self.assertEqual(len(trace.unmatched_starts), 1)

        untimed = parse_profile_lines(
            [
                "PROFILE main.c:9 PWR one START",
                "INFO middle",
                "PROFILE main.c:13 PWR one END",
            ]
        )
        self.assertFalse(untimed.has_timestamps)
        self.assertEqual(len(untimed.spans), 1)
        self.assertEqual(untimed.spans[0].duration_s, 2.0)

    def test_sequential_start_warning(self) -> None:
        """Warn when two START messages occur for the same task without END."""
        lines = [
            "[2026-12-11T10:30:00.000-08:00] PROFILE main.c:9 PWR one START",
            "[2026-12-11T10:30:00.010-08:00] PROFILE main.c:15 PWR one START",
            "[2026-12-11T10:30:00.025-08:00] PROFILE main.c:18 PWR one END",
        ]
        with self.assertLogs("ents.profile.parser", level="WARNING") as cm:
            trace = parse_profile_lines(lines)

        self.assertEqual(len(trace.sequential_starts), 1)
        self.assertTrue(
            any("something may be wrong with the code" in msg for msg in cm.output)
        )
        summary = compute_profile_summary(trace)
        report = format_summary_report(summary)
        self.assertIn("sequential START", report)
        self.assertIn("PWR:one", report)

        # Nested distinct tasks (e.g. PWR:two + TIME:twothree) should NOT warn.
        valid_trace = parse_profile_lines(SAMPLE_PROFILE_LINES)
        self.assertEqual(valid_trace.sequential_starts, ())

    def test_parse_multiple_files_sorted(self) -> None:
        """Merge STM32 and ESP32 log files chronologically."""
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "2026-12-10_15-00-00_stm32.txt"
            p2 = Path(tmp) / "2026-12-10_15-00-00_esp32.txt"
            p1.write_text("\n".join(SAMPLE_PROFILE_LINES) + "\n", encoding="utf-8")
            p2.write_text(
                "[2026-12-10T15:18:37.760000-08:00] I: esp32 idle\n",
                encoding="utf-8",
            )
            trace = parse_profile_files([p1, p2])
            self.assertEqual(len(trace.spans), 4)
            self.assertEqual(trace.spans[0].source, "stm32")

    def test_calib_overhead_calculation_and_flags(self) -> None:
        """Compute print overhead from ``CALIB`` and subtract per nested print."""
        calib_lines = [
            "[2026-12-10T15:18:37.650000-08:00] PROFILE ../libents/src/libents/util/profile.c:6 CALIB NA START",
            "[2026-12-10T15:18:37.660000-08:00] PROFILE ../libents/src/libents/util/profile.c:7 CALIB NA END",
            *SAMPLE_PROFILE_LINES,
        ]
        trace = parse_profile_lines(calib_lines)
        self.assertEqual(trace.calib_count, 1)
        assert trace.calib_overhead_s is not None
        self.assertAlmostEqual(trace.calib_overhead_s, 0.010, places=5)
        self.assertEqual(trace.prefixes, ("PWR", "TIME"))

        by_key = {(sp.prefix, sp.name): sp for sp in trace.spans}
        # PWR:one has 1 END print -> 10 ms - 10 ms = 0 ms net.
        self.assertEqual(by_key[("PWR", "one")].overhead_prints, 1)
        self.assertAlmostEqual(by_key[("PWR", "one")].net_duration_s, 0.0, places=5)
        # PWR:two encloses TIME:twothree START -> 2 prints -> 20 ms - 20 ms = 0 ms.
        self.assertEqual(by_key[("PWR", "two")].overhead_prints, 2)
        self.assertAlmostEqual(by_key[("PWR", "two")].net_duration_s, 0.0, places=5)
        # PWR:three has 1 print (20 ms - 10 ms = 10 ms net).
        self.assertEqual(by_key[("PWR", "three")].overhead_prints, 1)
        self.assertAlmostEqual(by_key[("PWR", "three")].net_duration_s, 0.010, places=5)
        # TIME:twothree encloses 3 inner PWR events + END -> 4 prints (50 - 40 = 10 ms).
        self.assertEqual(by_key[("TIME", "twothree")].overhead_prints, 4)
        self.assertAlmostEqual(
            by_key[("TIME", "twothree")].net_duration_s, 0.010, places=5
        )

        # Even when filtering to TIME only, inner PWR prints still count.
        time_only = parse_profile_lines(calib_lines, prefixes=["TIME"])
        self.assertEqual(time_only.spans[0].overhead_prints, 4)
        self.assertAlmostEqual(time_only.spans[0].net_duration_s, 0.010, places=5)

        # Disabling calibration or including CALIB spans works cleanly.
        no_calib = parse_profile_lines(calib_lines, use_calib=False)
        self.assertIsNone(no_calib.calib_overhead_s)
        self.assertAlmostEqual(no_calib.spans[0].net_duration_s, 0.010, places=5)

        with_calib = parse_profile_lines(calib_lines, include_calib=True)
        self.assertIn("CALIB", with_calib.prefixes)

        summary = compute_profile_summary(trace)
        report = format_summary_report(summary)
        self.assertIn("Print overhead (CALIB)", report)
        self.assertIn("Net (ms)", report)

        with tempfile.TemporaryDirectory() as tmp:
            plot_path = Path(tmp) / "calib_plot.png"
            fig = plot_profile(summary, output_path=plot_path, show=False)
            self.assertGreater(plot_path.stat().st_size, 0)
            matplotlib.pyplot.close(fig)

    def test_calib_per_byte_linear_model(self) -> None:
        """Fit fixed + per-byte print overhead from small/medium/large CALIB."""
        self.assertIsNone(fit_calib_model([]))
        single = fit_calib_model([(32, 0.008)])
        assert single is not None
        self.assertEqual(single, CalibModel(0.008, 0.0, 1, (32,)))
        self.assertAlmostEqual(single.estimate_s(100), 0.008, places=6)

        small_name = "SMALL_032"
        med_name = "MEDIUM_064_" + "X" * 30
        large_name = "LARGE_128_" + "X" * 95
        calib_lines = [
            f"[2026-12-10T15:18:37.500000-08:00] PROFILE c:0 CALIB {small_name} START",
            f"[2026-12-10T15:18:37.508200-08:00] PROFILE c:0 CALIB {small_name} END",
            f"[2026-12-10T15:18:37.520000-08:00] PROFILE c:0 CALIB {med_name} START",
            f"[2026-12-10T15:18:37.531400-08:00] PROFILE c:0 CALIB {med_name} END",
            f"[2026-12-10T15:18:37.550000-08:00] PROFILE c:0 CALIB {large_name} START",
            f"[2026-12-10T15:18:37.567800-08:00] PROFILE c:0 CALIB {large_name} END",
            *SAMPLE_PROFILE_LINES,
        ]
        trace = parse_profile_lines(calib_lines)
        self.assertEqual(trace.calib_count, 3)
        assert trace.calib_model is not None
        self.assertEqual(trace.calib_model.byte_lengths, (32, 64, 128))
        self.assertEqual(trace.calib_model.sample_count, 3)
        self.assertAlmostEqual(trace.calib_model.intercept_s, 0.005, places=6)
        self.assertAlmostEqual(trace.calib_model.slope_s_per_byte, 0.0001, places=7)

        # Verify wire byte length calculation matches CALIB END sizes when kept.
        with_calib = parse_profile_lines(calib_lines, include_calib=True)
        calib_ends = [
            ev for ev in with_calib.events if ev.prefix == "CALIB" and ev.kind == "END"
        ]
        self.assertEqual(
            [profile_event_byte_length(ev) for ev in calib_ends],
            [32, 64, 128],
        )

        by_key = {(sp.prefix, sp.name): sp for sp in trace.spans}
        # PWR:one encloses only its own 30 B END (5.0 + 3.0 = 8.0 ms overhead).
        self.assertEqual(by_key[("PWR", "one")].overhead_bytes, 30)
        self.assertAlmostEqual(by_key[("PWR", "one")].overhead_s, 0.0080, places=5)
        self.assertAlmostEqual(by_key[("PWR", "one")].net_duration_s, 0.0020, places=5)
        # PWR:two encloses TIME:twothree START (38 B) + PWR:two END (30 B) = 68 B.
        self.assertEqual(by_key[("PWR", "two")].overhead_bytes, 68)
        self.assertAlmostEqual(by_key[("PWR", "two")].overhead_s, 0.0168, places=5)
        self.assertAlmostEqual(by_key[("PWR", "two")].net_duration_s, 0.0032, places=5)
        # TIME:twothree encloses 3 inner PWR events + END = 132 B, 33.2 ms overhead.
        self.assertEqual(by_key[("TIME", "twothree")].overhead_prints, 4)
        self.assertEqual(by_key[("TIME", "twothree")].overhead_bytes, 132)
        self.assertAlmostEqual(
            by_key[("TIME", "twothree")].overhead_s, 0.0332, places=5
        )
        self.assertAlmostEqual(
            by_key[("TIME", "twothree")].net_duration_s, 0.0168, places=5
        )

        summary = compute_profile_summary(trace)
        report = format_summary_report(summary)
        self.assertIn("Print overhead (CALIB)", report)
        self.assertIn("32, 64, 128 B", report)

        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "summary.json"
            export_summary(summary, json_path)
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["calib_model"]["byte_lengths"], [32, 64, 128])
            self.assertAlmostEqual(
                payload["calib_model"]["intercept_s"], 0.005, places=6
            )
            self.assertAlmostEqual(
                payload["calib_model"]["slope_s_per_byte"], 0.0001, places=7
            )

            plot_path = Path(tmp) / "calib_linear_plot.png"
            fig = plot_profile(summary, output_path=plot_path, show=False)
            assert fig._suptitle is not None
            self.assertIn("ms/B", fig._suptitle.get_text())
            self.assertGreater(plot_path.stat().st_size, 0)
            matplotlib.pyplot.close(fig)


class TestSMUAndSync(unittest.TestCase):
    """Tests SMU CSV loading, SCPI client, and synchronization modes."""

    def test_load_keithley_csv_and_save_roundtrip(self) -> None:
        """Parse Keithley 2450 buffer CSV metadata and power/voltage rows."""
        keithley_csv = (
            "Style,Standard\n"
            "Append Mode,1\n"
            "Fill Mode,1\n"
            "Capacity,100000\n"
            "Count,3\n"
            "Base Time Seconds,1792508660\n"
            "Base Time Fractional,.200000000\n"
            "Base Time,10/20/2026 15:04:20.200000000\n"
            "Reading,Unit,Range Digits,Disp Digits,Math,Start Group,"
            "Limit1 High,Limit1 Low,Limit2 High,Limit2 Low,Terminal,"
            "Questionable,Origin,Value,Unit,Digits,Output,Sense,"
            "Source Limit,Overtemp,Relative Time\n"
            "0.100,Watt DC,10,5.5,F,F,F,F,F,F,Front,F,Main,"
            "5.0,Volt DC,10,T,2W,F,F,0.000000000\n"
            "0.200,Watt DC,10,5.5,F,F,F,F,F,F,Front,F,Main,"
            "5.0,Volt DC,10,T,2W,F,F,0.050000000\n"
            "0.150,Watt DC,10,5.5,F,F,F,F,F,F,Front,F,Main,"
            "5.0,Volt DC,10,T,2W,F,F,0.100000000\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "defbuffer1_test.csv"
            csv_path.write_text(keithley_csv, encoding="utf-8")

            trace = load_smu_trace(csv_path)
            self.assertEqual(len(trace.relative_s), 3)
            self.assertAlmostEqual(float(trace.power_w[1]), 0.200)
            assert trace.voltage_v is not None and trace.current_a is not None
            self.assertAlmostEqual(float(trace.voltage_v[0]), 5.0)
            self.assertAlmostEqual(float(trace.current_a[1]), 0.04)
            assert trace.base_time_local is not None
            self.assertEqual(trace.base_time_local.hour, 15)

            out_csv = Path(tmp) / "saved.csv"
            save_smu_csv(trace, out_csv)
            reloaded = load_smu_trace(out_csv)
            self.assertEqual(len(reloaded.power_w), 3)
            self.assertAlmostEqual(float(reloaded.power_w[1]), 0.200)

    def test_smu_client_scpi_recording(self) -> None:
        """Verify SCPI command sequence, fragmented recv, and cleanup."""
        sent: list[bytes] = []
        replies = [
            b"KEITHLEY INSTRUMENTS,MODEL 2450\n",
            b"3.300,",
            b"0.020\n",
            b"3.300,0.040\n",
        ]
        closed = [False]

        def _send(data: bytes) -> None:
            sent.append(data)

        def _recv(_n: int) -> bytes:
            return replies.pop(0) if replies else b""

        def _close() -> None:
            closed[0] = True

        t0 = datetime(2026, 12, 10, 15, 0, 0, tzinfo=UTC)
        sample_idx = [0]

        def _now() -> datetime:
            dt = t0 + timedelta(milliseconds=10 * sample_idx[0])
            sample_idx[0] += 1
            return dt

        with SMUClient(_send, _recv, _close, now_fn=_now) as client:
            idn = client.identify()
            self.assertIn("2450", idn)
            client.configure_voltage_source(3.3, current_limit_a=0.1)
            client.output_on()
            s1 = client.read_sample()
            s2 = client.read_sample()

        self.assertTrue(closed[0])
        self.assertIn(b":OUTP ON\n", sent)
        self.assertIn(b":OUTP OFF\n", sent)
        self.assertAlmostEqual(s1[3], 3.3 * 0.020)
        self.assertAlmostEqual(s2[3], 3.3 * 0.040)

    def test_smu_client_telnet_iac_and_2450_read_fallback(self) -> None:
        """SMUClient strips Telnet IAC bytes and falls back to 2450 SOUR,READ queries."""
        sent: list[bytes] = []
        replies = [
            b"\xff\xfb\x03\xff\xfc\x01\xff\xfd\x01KEITHLEY INSTRUMENTS,MODEL 2450\r\n",
            b"0.0385\r\n",
            b"5.000,0.0385\r\n",
            b"5.000,0.0410\r\n",
        ]

        def _send(data: bytes) -> None:
            sent.append(data)

        def _recv(_n: int) -> bytes:
            return replies.pop(0) if replies else b""

        t0 = datetime(2026, 12, 11, 13, 0, 0, tzinfo=UTC)
        idx = [0]

        def _now() -> datetime:
            dt = t0 + timedelta(milliseconds=70 * idx[0])
            idx[0] += 1
            return dt

        with SMUClient(_send, _recv, lambda: None, now_fn=_now) as client:
            self.assertEqual(client.identify(), "KEITHLEY INSTRUMENTS,MODEL 2450")
            s1 = client.read_sample()
            s2 = client.read_sample()

        self.assertAlmostEqual(s1[1], 5.0)
        self.assertAlmostEqual(s1[2], 0.0385)
        self.assertAlmostEqual(s2[1], 5.0)
        self.assertAlmostEqual(s2[2], 0.0410)
        self.assertEqual(
            sent,
            [
                b"*IDN?\n",
                b":READ?\n",
                b':FETC? "defbuffer1", SOUR, READ\n',
                b':READ? "defbuffer1", SOUR, READ\n',
            ],
        )

    def test_sync_modes_anchor_edge_correlate_absolute(self) -> None:
        """Test anchor, edge, correlate, absolute, and manual offset sync."""
        trace = parse_profile_lines(SAMPLE_PROFILE_LINES)
        assert trace.origin_timestamp is not None

        # Anchor sync: align SMU t=1.500s to PWR:two:START (t=0.020s).
        smu_rel = SMUTrace(
            relative_s=np.linspace(0.0, 2.0, 201),
            power_w=np.full(201, 0.1),
        )
        anchored = sync_smu_trace(
            trace,
            smu_rel,
            mode="anchor",
            sync_event="PWR:two:START",
            sync_smu_time="1.50",
            time_offset_s=0.005,
        )
        self.assertAlmostEqual(anchored.offset_s, 0.020 - 1.50 + 0.005, places=6)

        # Edge sync: rising edge at t=0.500s aligns to first START (t=0.000s).
        t_arr = np.linspace(0.0, 1.0, 101)
        p_edge = np.where(t_arr >= 0.50, 0.20, 0.02)
        smu_edge = SMUTrace(relative_s=t_arr, power_w=p_edge)
        edged = sync_smu_trace(
            trace,
            smu_edge,
            mode="edge",
            power_threshold_w=0.11,
        )
        # Linear interpolation crosses 0.11 halfway between 0.49 and 0.50 -> 0.495
        self.assertAlmostEqual(edged.offset_s, -0.495, places=4)

        # Correlation sync: SMU pulse train delayed by +1.000s relative to trace.
        t_corr = np.linspace(0.0, 1.5, 1501)
        p_corr = np.full_like(t_corr, 0.05)
        for sp in trace.spans:
            mask = (t_corr >= sp.start_s + 1.0) & (t_corr <= sp.end_s + 1.0)
            p_corr[mask] = 0.25
        smu_corr = SMUTrace(relative_s=t_corr, power_w=p_corr)
        correlated = sync_smu_trace(trace, smu_corr, mode="correlate")
        self.assertAlmostEqual(correlated.offset_s, -1.0, delta=0.01)
        assert correlated.correlation is not None
        self.assertGreater(correlated.correlation, 0.9)

        # Absolute sync with matching timestamp.
        smu_abs = SMUTrace(
            relative_s=np.linspace(0.0, 0.2, 21),
            power_w=np.full(21, 0.12),
            base_time=trace.origin_timestamp - timedelta(seconds=0.05),
            base_time_local=trace.origin_timestamp - timedelta(seconds=0.05),
        )
        abs_synced = sync_smu_trace(trace, smu_abs, mode="auto")
        self.assertEqual(abs_synced.mode, "absolute")
        self.assertAlmostEqual(abs_synced.offset_s, -0.05, places=6)

    def test_save_smu_csv_preserves_base_time_on_reload(self) -> None:
        """Reloading CSV saved by save_smu_csv keeps its ISO base_time for sync."""
        import tempfile

        t0 = datetime(2026, 12, 11, 13, 17, 49, 352986, tzinfo=UTC)
        orig = SMUTrace(
            relative_s=np.asarray([0.0, 0.1, 0.2], dtype=np.float64),
            power_w=np.asarray([0.2, 0.3, 0.25], dtype=np.float64),
            voltage_v=np.asarray([5.0, 5.0, 5.0], dtype=np.float64),
            current_a=np.asarray([0.04, 0.06, 0.05], dtype=np.float64),
            base_time=t0,
            base_time_local=t0,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "saved.csv"
            from ents.profile import save_smu_csv

            save_smu_csv(orig, csv_path)
            reloaded = load_smu_trace(csv_path)

        self.assertEqual(reloaded.base_time, t0)
        np.testing.assert_allclose(reloaded.relative_s, orig.relative_s)
        np.testing.assert_allclose(reloaded.power_w, orig.power_w)


class TestStatsPlotsAndCLI(unittest.TestCase):
    """Tests stats computation, report formatting, plotting, and CLI."""

    def test_stats_energy_export_and_plot(self) -> None:
        """Compute power/energy stats (including interpolation), export, plot."""
        trace = parse_profile_lines(SAMPLE_PROFILE_LINES)
        # Coarse SMU trace at 25 ms spacing so 10ms PWR:one exercises interp.
        t_smu = np.array([0.0, 0.025, 0.050, 0.075, 0.100], dtype=np.float64)
        p_smu = np.array([0.10, 0.20, 0.20, 0.10, 0.10], dtype=np.float64)
        smu = SMUTrace(
            relative_s=t_smu,
            power_w=p_smu,
            voltage_v=np.full_like(p_smu, 5.0),
            current_a=p_smu / 5.0,
            base_time=trace.origin_timestamp,
            base_time_local=trace.origin_timestamp,
        )
        synced = sync_smu_trace(trace, smu, mode="first-event")
        summary = compute_profile_summary(trace, synced_smu=synced)

        self.assertTrue(summary.has_power)
        self.assertEqual(len(summary.prefix_stats), 2)
        self.assertEqual(len(summary.task_stats), 4)

        prefix_map = {ps.prefix: ps for ps in summary.prefix_stats}
        # PWR spans [0.00, 0.01], [0.02, 0.04], [0.05, 0.07] -> wall = 0.050s.
        self.assertAlmostEqual(prefix_map["PWR"].wall_duration_s, 0.050, places=5)
        self.assertAlmostEqual(prefix_map["TIME"].wall_duration_s, 0.050, places=5)

        report = format_summary_report(summary)
        self.assertIn("PWR", report)
        self.assertIn("TIME", report)
        self.assertIn("twothree", report)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            json_out = export_summary(summary, tmp_dir / "stats.json")
            csv_out = export_summary(summary, tmp_dir / "stats.csv")
            parsed_json = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(len(parsed_json["prefixes"]), 2)
            self.assertIn("twothree", csv_out.read_text(encoding="utf-8"))

            plot_no_smu = tmp_dir / "profile_only.png"
            fig1 = plot_profile(
                compute_profile_summary(trace),
                output_path=plot_no_smu,
                show=False,
            )
            self.assertGreater(plot_no_smu.stat().st_size, 0)
            matplotlib.pyplot.close(fig1)

            plot_with_smu = tmp_dir / "profile_smu.png"
            fig2 = plot_profile(
                summary,
                synced_smu=synced,
                output_path=plot_with_smu,
                show=False,
            )
            self.assertGreater(plot_with_smu.stat().st_size, 0)
            matplotlib.pyplot.close(fig2)

    def test_profile_cli_end_to_end(self) -> None:
        """Run ``handle_profile_cli`` on log file + generic SMU CSV."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            log_path = tmp_dir / "capture_stm32.txt"
            log_path.write_text(
                "\n".join(SAMPLE_PROFILE_LINES) + "\n",
                encoding="utf-8",
            )
            smu_path = tmp_dir / "smu.csv"
            smu_path.write_text(
                "relative_s,power_mw\n0.000,100.0\n0.040,200.0\n0.100,100.0\n",
                encoding="utf-8",
            )
            out_png = tmp_dir / "out.png"
            stats_csv = tmp_dir / "stats.csv"

            args = argparse.Namespace(
                inputs=[str(log_path)],
                stm32=None,
                esp32=None,
                baud=115200,
                duration=None,
                log_dir=None,
                prefix=["PWR", "TIME"],
                smu=smu_path,
                smu_host=None,
                smu_serial=None,
                smu_voltage=None,
                smu_current_limit=0.1,
                smu_interval=0.0,
                smu_save=None,
                sync_mode="first-event",
                time_offset=0.0,
                sync_event=None,
                sync_smu_time=None,
                power_threshold=None,
                smu_tz="auto",
                smu_base_time=None,
                output=out_png,
                stats_out=stats_csv,
                no_plot=False,
                no_show=True,
                title=None,
                verbose=False,
            )

            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                rc = handle_profile_cli(args)

            self.assertEqual(rc, 0)
            self.assertTrue(out_png.exists())
            self.assertTrue(stats_csv.exists())
            output = stdout_buf.getvalue()
            self.assertIn("PWR", output)
            self.assertIn("TIME", output)
            self.assertIn("mW", output)

    def test_calibrate_deprecation_warnings(self) -> None:
        """Ensure deprecated calibrate entrypoints warn when invoked."""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with (
                patch.object(
                    recorder,
                    "SoilPowerSensorController",
                    side_effect=RuntimeError("mock"),
                ),
                self.assertRaises(RuntimeError),
            ):
                recorder.Recorder("/dev/ttyUSB0", "127.0.0.1", 23)
            with (
                patch("socket.socket") as mock_sock,
            ):
                mock_sock.return_value.recv.return_value = b"KEITHLEY\n"
                ping_smu.ping_smu("127.0.0.1", 23)
            with patch("serial.Serial"):
                ping_sps.SerialPing("/dev/ttyUSB0")
            with (
                patch(
                    "ents.calibrate.recorder.Recorder",
                    side_effect=RuntimeError("mock"),
                ),
                self.assertRaises(RuntimeError),
            ):
                cli_calibrate(
                    argparse.Namespace(
                        port="/dev/ttyUSB0",
                        host="127.0.0.1:23",
                        mode="both",
                        samples=1,
                        plot=False,
                        output=None,
                    )
                )

        dep_messages = [
            str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)
        ]
        self.assertGreaterEqual(len(dep_messages), 4)
        self.assertTrue(any("ents profile" in msg for msg in dep_messages))


if __name__ == "__main__":
    unittest.main()
