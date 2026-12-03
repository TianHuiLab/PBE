"""Tests for PBE_Pro Curve Benchmark v1."""

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from curve_benchmark import (
    CORE_CASE_SET,
    SLIDING_HORIZONS,
    _bootstrap_date_mean,
    _case_documents,
    _date_metric_values,
    _operational_metrics,
    _phase_label,
    _soc_floor_chart,
    _task_stratum,
    augment_operational_curves,
    build_curve_cases,
    discover_holdout_segments,
    resolve_operating_policy,
    run_curve_benchmark,
    write_highlight_case_report,
)
from replay_advanced_forecast import _profile_inputs
from unit_power_model import predict_battery_state


PROFILE = Path(__file__).resolve().parents[1] / "satellites" / "SCS-01-01"
POLICY = (
    PROFILE / "replay_benchmark" / "policies" / "soc_floor_40.json")


class BenchmarkCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        required = [
            PROFILE / "out" / "energy_v2_result.csv",
            PROFILE / "out" / "energy_v2_components.csv",
            PROFILE / "power_model" / "validation_split.json",
        ]
        if not all(path.is_file() for path in required):
            raise unittest.SkipTest("SCS-01-01 benchmark inputs unavailable")
        cls.discovered = discover_holdout_segments(PROFILE)
        cls.core, cls.sliding, cls.built = build_curve_cases(PROFILE)

    def test_all_82_segments_and_813_minutes_are_covered(self):
        counts = self.discovered["counts"]
        self.assertEqual(counts["valid_minutes"], 813)
        self.assertEqual(counts["dates"], 63)
        self.assertEqual(counts["segments"], 82)
        self.assertEqual(counts["min_segment_samples"], 6)
        self.assertEqual(counts["max_segment_samples"], 12)
        self.assertEqual(len(self.core), 82)
        self.assertEqual(len({
            case["segment_id"] for case in self.core
        }), 82)

    def test_core_has_one_nonoverlapping_window_per_segment(self):
        self.assertEqual(len(self.core), 82)
        for case in self.core:
            metadata = case["metadata"]
            self.assertEqual(metadata["split"], "core_nonoverlap")
            self.assertFalse(metadata["overlapping"])
            self.assertTrue(metadata["is_independent_sample"])
            self.assertEqual(metadata["window_count_in_segment"], 1)
            self.assertEqual(metadata["window_index_in_segment"], 0)
            self.assertLessEqual(case["horizon_minutes"], 10)
            self.assertGreaterEqual(case["horizon_minutes"], 5)

    def test_sliding_has_1166_overlapping_horizon_windows(self):
        expected = 0
        for segment in self.discovered["segments"]:
            n = segment["observed_samples"]
            expected += sum(max(0, n - horizon)
                            for horizon in SLIDING_HORIZONS
                            if n >= horizon + 1)
        self.assertEqual(expected, 1166)
        self.assertEqual(len(self.sliding), 1166)
        self.assertEqual(
            set(case["horizon_minutes"] for case in self.sliding),
            set(SLIDING_HORIZONS))
        self.assertTrue(all(
            case["metadata"]["overlapping"] for case in self.sliding))
        self.assertTrue(all(
            not case["metadata"]["is_independent_sample"]
            for case in self.sliding))
        self.assertEqual(
            len({case["case_id"] for case in self.sliding}), 1166)

    def test_holdout_dates_and_task_strata(self):
        allowed = set(self.discovered["split"]["dates"])
        cutoff = pd.Timestamp(self.discovered["split"]["cutoff"])
        for case in self.core + self.sliding:
            self.assertIn(case["metadata"]["date"], allowed)
            self.assertGreaterEqual(case["start"], cutoff)
            self.assertEqual(
                case["task_plan"]["task_origin"],
                "retrospective_reconstructed_plan")
            self.assertIn(case["metadata"]["phase"],
                          {"sun", "eclipse", "mixed"})
            self.assertIn(case["metadata"]["load_stratum"],
                          {"low", "medium", "high"})
            self.assertIn(case["metadata"]["task_stratum"],
                          {"quiet", "single_transition", "multi_transition"})
        core_task_counts = {
            case["metadata"]["task_stratum"] for case in self.core
        }
        self.assertEqual(
            core_task_counts,
            {"quiet", "single_transition", "multi_transition"})

    def test_missing_minute_is_rejected_not_interpolated(self):
        segment = self.discovered["segments"][0]
        missing_end = segment["end"] + pd.Timedelta(minutes=1)
        with self.assertRaisesRegex(Exception, "不是完整分钟窗口"):
            _case_documents(
                "core_nonoverlap",
                segment,
                segment["start"],
                missing_end,
                core_data=self.built["core_data"],
                window_index=0,
                window_count=1,
                legacy_case_id=None,
            )

    def test_stratum_helpers_are_deterministic(self):
        self.assertEqual(_phase_label(["sun", "sun"]), "sun")
        self.assertEqual(_phase_label(["eclipse", "eclipse"]), "eclipse")
        self.assertEqual(_phase_label(["eclipse", "sun"]), "mixed")
        self.assertEqual(_task_stratum(0), "quiet")
        self.assertEqual(_task_stratum(1), "single_transition")
        self.assertEqual(_task_stratum(2), "multi_transition")

    def test_date_equal_and_bootstrap_are_deterministic(self):
        frame = pd.DataFrame({
            "date": ["d1", "d1", "d2"],
            "value": [1.0, 3.0, 8.0],
        })
        date_values = _date_metric_values(frame, "value")
        self.assertAlmostEqual(float(date_values.loc["d1"]), 2.0)
        self.assertAlmostEqual(float(date_values.loc["d2"]), 8.0)
        first = _bootstrap_date_mean(date_values, seed=7, samples=1000)
        second = _bootstrap_date_mean(date_values, seed=7, samples=1000)
        self.assertEqual(first, second)
        self.assertAlmostEqual(first["mean"], 5.0)
        self.assertLessEqual(first["lower"], first["mean"])
        self.assertGreaterEqual(first["upper"], first["mean"])


class OperationalPolicyTests(unittest.TestCase):
    def test_floor_40_energy_and_old_config_traceability(self):
        profile = _profile_inputs(PROFILE)
        self.assertAlmostEqual(profile["design"]["soc_floor"], 0.05)
        policy = resolve_operating_policy(profile, POLICY)
        self.assertAlmostEqual(policy["soc_floor"], 0.40)
        self.assertAlmostEqual(policy["floor_energy_kWh"], 0.728)
        self.assertEqual(
            policy["core_case_set"],
            "PBE_Pro-Curve-Benchmark-v2-socfloor40-core_nonoverlap")
        self.assertEqual(
            policy["comparison_policy"], "policy_change_not_improvement")

    def test_operational_curve_split_and_solar_step_energy(self):
        series = pd.DataFrame([
            {
                "sample_kind": "initial",
                "t_start": "2026-09-05T10:00:00+08:00",
                "t_end": "2026-09-05T10:00:00+08:00",
                "phase_observed": "eclipse",
                "predicted_solar_power_W": 0.0,
                "observed_solar_power_W": np.nan,
                "predicted_available_to_floor_Ah": 32.5,
                "observed_available_to_floor_Ah": 32.5,
                "predicted_available_to_floor_nominal_kWh": 0.91,
                "observed_available_to_floor_nominal_kWh": 0.91,
            },
            {
                "sample_kind": "interval",
                "t_start": "2026-09-05T10:00:00+08:00",
                "t_end": "2026-09-05T10:01:00+08:00",
                "phase_observed": "sun",
                "predicted_solar_power_W": 120.0,
                "observed_solar_power_W": 100.0,
                "predicted_available_to_floor_Ah": 32.5,
                "observed_available_to_floor_Ah": 32.5,
                "predicted_available_to_floor_nominal_kWh": 0.91,
                "observed_available_to_floor_nominal_kWh": 0.91,
            },
        ])
        result = augment_operational_curves(series, soc_floor=0.4)
        interval = result.loc[result["sample_kind"] == "interval"].iloc[0]
        self.assertAlmostEqual(
            interval["solar_array_available_energy_step_Wh"], 2.0)
        self.assertAlmostEqual(
            interval["battery_available_energy_kWh"], 0.91)
        self.assertAlmostEqual(
            interval["battery_available_Ah"], 32.5)
        self.assertAlmostEqual(interval["soc_floor"], 0.4)

        shadow = pd.DataFrame([{
            "sample_kind": "interval",
            "t_start": "2026-09-05T10:00:00+08:00",
            "t_end": "2026-09-05T10:01:00+08:00",
            "phase_observed": "eclipse",
            "predicted_solar_power_W": 0.0,
            "observed_solar_power_W": 999.0,
            "predicted_available_to_floor_Ah": 32.5,
            "observed_available_to_floor_Ah": 32.5,
            "predicted_available_to_floor_nominal_kWh": 0.91,
            "observed_available_to_floor_nominal_kWh": 0.91,
        }])
        shadow_result = augment_operational_curves(shadow, soc_floor=0.4)
        self.assertEqual(
            shadow_result.loc[
                0, "observed_solar_array_available_power_W"], 0.0)

    def test_discharge_stops_at_40_percent_floor(self):
        model = {
            "schema_version": "1.0",
            "satellite_id": "TEST-SAT",
            "timezone": "Asia/Shanghai",
            "models": {},
        }
        request = {
            "schema_version": "1.0",
            "satellite_id": "TEST-SAT",
            "current_state": {
                "time": "2026-01-01T10:00:00",
                "battery_soc": 0.45,
                "background_load_W": 1000.0,
            },
            "prediction": {
                "start": "2026-01-01T10:00:00",
                "end": "2026-01-01T10:10:00",
                "step_seconds": 60,
                "solar_segments": [{
                    "start": "2026-01-01T10:00:00",
                    "end": "2026-01-01T10:10:00",
                    "power_W": 0.0,
                }],
            },
            "tasks": [],
            "assumptions": {
                "battery_capacity_Ah": 65.0,
                "nominal_voltage_V": 28.0,
                "eta_charge": 1.0,
                "eta_discharge": 1.0,
                "soc_floor": 0.40,
            },
        }
        _, summary = predict_battery_state(model, request)
        self.assertAlmostEqual(summary["target_end_state"]["soc"], 0.40)
        self.assertGreater(summary["limits"]["floor_limited_seconds"], 0.0)
        self.assertGreater(
            summary["energy"]["unserved_energy_at_floor_kWh"], 0.0)

    def test_soc_chart_contains_red_dashed_40_percent_floor(self):
        frame = pd.DataFrame({
            "t_start": pd.to_datetime([
                "2026-09-05T10:00:00+08:00",
                "2026-09-05T10:01:00+08:00",
            ]),
            "observed_soc": [0.75, 0.70],
            "predicted_soc": [0.75, 0.72],
        })
        svg = _soc_floor_chart(frame, "SOC floor test", soc_floor=0.4)
        self.assertIn('stroke-dasharray="8 6"', svg)
        self.assertIn('stroke="#d32f2f"', svg)
        self.assertIn("SOC = 40% · 运营下限", svg)
        self.assertIn('data-soc-floor="0.40"', svg)

    def test_core_s020_highlight_report_is_offline_and_floor_aware(self):
        raw = pd.DataFrame([
            {
                "sample_kind": "initial",
                "t_start": "2026-09-16T20:28:00+08:00",
                "t_end": "2026-09-16T20:28:00+08:00",
                "phase_observed": "sun",
                "observed_soc": 0.75,
                "predicted_soc": 0.75,
                "predicted_solar_power_W": 0.0,
                "observed_solar_power_W": 0.0,
                "predicted_available_to_floor_Ah": 22.75,
                "observed_available_to_floor_Ah": 22.75,
                "predicted_available_to_floor_nominal_kWh": 0.637,
                "observed_available_to_floor_nominal_kWh": 0.637,
            },
            {
                "sample_kind": "interval",
                "t_start": "2026-09-16T20:28:00+08:00",
                "t_end": "2026-09-16T20:29:00+08:00",
                "phase_observed": "sun",
                "observed_soc": 0.74,
                "predicted_soc": 0.74,
                "predicted_solar_power_W": 100.0,
                "observed_solar_power_W": 90.0,
                "predicted_available_to_floor_Ah": 22.1,
                "observed_available_to_floor_Ah": 22.1,
                "predicted_available_to_floor_nominal_kWh": 0.6188,
                "observed_available_to_floor_nominal_kWh": 0.6188,
            },
        ])
        series_cache = {
            ("CORE-S020", mode): augment_operational_curves(
                raw, soc_floor=0.4)
            for mode in ("forcing_replay", "planning_replay")
        }
        metrics = pd.DataFrame([
            {
                "split": "core_nonoverlap",
                "case_id": "CORE-S020",
                "mode": mode,
                "terminal_soc_abs_error_pp": 0.1,
                "battery_available_energy_terminal_predicted_kWh": 0.619,
                "battery_available_energy_terminal_observed_kWh": 0.620,
                "battery_available_energy_terminal_abs_error_kWh": 0.001,
                "solar_array_available_power_terminal_predicted_W": 100.0,
                "solar_array_available_power_terminal_observed_W": 90.0,
                "solar_array_available_power_terminal_abs_error_W": 10.0,
            }
            for mode in ("forcing_replay", "planning_replay")
        ])
        with tempfile.TemporaryDirectory() as directory:
            result = write_highlight_case_report(
                Path(directory),
                "CORE-S020",
                series_cache,
                metrics,
                policy={"soc_floor": 0.4},
            )
            self.assertIsNotNone(result)
            report = Path(result["report_html"]).read_text(encoding="utf-8")
            self.assertIn("SOC = 40% · 运营下限", report)
            self.assertIn("solar-array bus power", report)
            self.assertIn("battery available energy", report)
            self.assertTrue(
                Path(result["prediction_curves_csv"]).is_file())


class BenchmarkRunAndHistoryTests(unittest.TestCase):
    def test_policy_v2_run_is_deterministic_and_traceable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out1 = root / "v2"
            history1 = out1 / "history"
            first = run_curve_benchmark(
                PROFILE,
                out_dir=out1,
                history_dir=history1,
                policy_config=POLICY,
                run_id="policy-v2-test-1",
                recorded_at="2026-11-19T10:00:00+08:00",
                include_sliding=False,
                limit_core=1,
                bootstrap_samples=100,
                progress=False,
            )
            second = run_curve_benchmark(
                PROFILE,
                out_dir=root / "v2-second",
                history_dir=root / "history-second",
                policy_config=POLICY,
                run_id="policy-v2-test-2",
                recorded_at="2026-11-19T10:00:00+08:00",
                include_sliding=False,
                limit_core=1,
                bootstrap_samples=100,
                progress=False,
            )
            pd.testing.assert_frame_equal(first[0], second[0])
            self.assertEqual(
                first[3]["core_nonoverlap"],
                second[3]["core_nonoverlap"])
            aggregate = first[3]
            self.assertAlmostEqual(aggregate["policy"]["soc_floor"], 0.4)
            self.assertEqual(
                aggregate["core_case_set"],
                "PBE_Pro-Curve-Benchmark-v2-socfloor40-core_nonoverlap")
            self.assertAlmostEqual(
                aggregate["policy"]["floor_energy_kWh"], 0.728)
            for mode in ("forcing_replay", "planning_replay"):
                metrics = aggregate["core_nonoverlap"][mode]["metrics"]
                self.assertIn(
                    "battery_available_energy_terminal_predicted_kWh",
                    metrics)
                self.assertIn(
                    "solar_array_available_power_terminal_predicted_W",
                    metrics)
            manifest = json.loads(
                (out1 / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["policy"]["policy_id"],
                             "pbe-pro-soc-floor-40")
            self.assertEqual(
                manifest["core_case_set"],
                aggregate["core_case_set"])
            history = json.loads(
                (history1 / "convergence_history.json").read_text(
                    encoding="utf-8"))
            self.assertEqual(len(history["entries"]), 2)
            self.assertTrue(all(
                entry["case_set"] == aggregate["core_case_set"]
                for entry in history["entries"]))

    def test_nested_history_directory_does_not_copy_onto_itself(self):
        with tempfile.TemporaryDirectory() as directory:
            out_dir = Path(directory) / "nested"
            history_dir = out_dir / "history"
            metrics, strata, worst, aggregate = run_curve_benchmark(
                PROFILE,
                out_dir=out_dir,
                history_dir=history_dir,
                run_id="test-benchmark-nested-history",
                recorded_at="2026-11-18T17:30:00+08:00",
                include_sliding=False,
                limit_core=1,
                bootstrap_samples=100,
                progress=False,
            )
            for path in (
                out_dir / "benchmark_metrics_windows.csv",
                out_dir / "benchmark_metrics_aggregate.json",
                out_dir / "manifest.json",
                out_dir / "legacy_reference_metrics.csv",
                history_dir / "convergence_history.json",
                history_dir / "convergence_history.csv",
                history_dir / "benchmark_convergence_entries.json",
            ):
                self.assertTrue(path.is_file(), path)
            self.assertEqual(len(metrics), 2)
            history = json.loads(
                (history_dir / "convergence_history.json").read_text(
                    encoding="utf-8"))
            self.assertEqual(len(history["entries"]), 2)
            self.assertEqual(
                {entry["mode"] for entry in history["entries"]},
                {"forcing_replay", "planning_replay"})
            self.assertEqual(
                Path(aggregate["history"]["global_json"]),
                Path(aggregate["history"]["benchmark_json"]))
            for audit in aggregate["history"]["copy_audit"].values():
                self.assertTrue(audit["same_file"])
                self.assertFalse(audit["copied"])
            manifest = json.loads(
                (out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(
                manifest["history"]["global_json"],
                aggregate["history"]["global_json"])
            self.assertEqual(
                manifest["history"]["benchmark_json"],
                aggregate["history"]["benchmark_json"])

    def test_small_run_is_deterministic_and_history_is_append_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history = root / "history"
            first = run_curve_benchmark(
                PROFILE,
                out_dir=root / "run1",
                history_dir=history,
                run_id="test-benchmark-1",
                recorded_at="2026-11-18T17:00:00+08:00",
                include_sliding=False,
                limit_core=1,
                bootstrap_samples=100,
                progress=False,
            )
            history_before = json.loads(
                (history / "convergence_history.json").read_text(
                    encoding="utf-8"))
            first_entries = history_before["entries"][:]
            second = run_curve_benchmark(
                PROFILE,
                out_dir=root / "run2",
                history_dir=history,
                run_id="test-benchmark-2",
                recorded_at="2026-11-18T17:00:00+08:00",
                include_sliding=False,
                limit_core=1,
                bootstrap_samples=100,
                progress=False,
            )
            history_after = json.loads(
                (history / "convergence_history.json").read_text(
                    encoding="utf-8"))
            self.assertEqual(history_after["entries"][:2], first_entries)
            self.assertEqual(len(history_after["entries"]), 4)
            self.assertEqual(
                history_after["entries"][0]["case_set"], CORE_CASE_SET)
            self.assertEqual(
                history_after["entries"][2]["status"], "REJECT")
            pd.testing.assert_frame_equal(first[0], second[0])
            self.assertEqual(
                first[3]["core_nonoverlap"],
                second[3]["core_nonoverlap"])
            for filename in (
                "index.csv", "inputs.jsonl", "labels.jsonl",
                "benchmark_metrics_windows.csv",
                "benchmark_metrics_aggregate.json",
                "benchmark_metrics_strata.csv",
                "benchmark_worst_cases.csv",
                "benchmark_report.html",
                "manifest.json",
            ):
                self.assertTrue((root / "run1" / filename).is_file(), filename)
            report = (root / "run1" / "benchmark_report.html").read_text(
                encoding="utf-8")
            self.assertNotIn("<script", report.lower())


class MixedSolarEnergyTests(unittest.TestCase):
    """3.6: mixed (penumbra) steps must be masked out of BOTH energy sums."""

    def _row(self, kind, t_start, t_end, phase, pred_solar, obs_solar):
        return {
            "sample_kind": kind,
            "t_start": t_start,
            "t_end": t_end,
            "phase_observed": phase,
            "predicted_solar_power_W": pred_solar,
            "observed_solar_power_W": obs_solar,
            "predicted_available_to_floor_Ah": 32.5,
            "observed_available_to_floor_Ah": 32.5,
            "predicted_available_to_floor_nominal_kWh": 0.91,
            "observed_available_to_floor_nominal_kWh": 0.91,
        }

    def _metrics(self, series):
        augmented = augment_operational_curves(series, soc_floor=0.4)
        return _operational_metrics(
            augmented, soc_floor=0.4, nominal_energy_kWh=1.82)

    def test_mixed_penumbra_forcing_solar_energy_error_is_zero(self):
        series = pd.DataFrame([
            self._row("initial", "2026-09-05T10:00:00+08:00",
                      "2026-09-05T10:00:00+08:00", "sun", 120.0, 120.0),
            self._row("interval", "2026-09-05T10:00:00+08:00",
                      "2026-09-05T10:01:00+08:00", "sun", 120.0, 120.0),
            # penumbra: forcing predicts proxy > 0, observed proxy is NaN
            self._row("interval", "2026-09-05T10:01:00+08:00",
                      "2026-09-05T10:02:00+08:00", "mixed", 80.0, np.nan),
            self._row("interval", "2026-09-05T10:02:00+08:00",
                      "2026-09-05T10:03:00+08:00", "eclipse", 0.0, np.nan),
            self._row("state_end", "2026-09-05T10:03:00+08:00",
                      "2026-09-05T10:03:00+08:00", "eclipse", 0.0, np.nan),
        ])
        metrics = self._metrics(series)
        self.assertAlmostEqual(
            metrics["solar_array_available_energy_predicted_kWh"], 0.002)
        self.assertAlmostEqual(
            metrics["solar_array_available_energy_observed_kWh"], 0.002)
        self.assertAlmostEqual(
            metrics["solar_array_available_energy_abs_relative_error_pct"],
            0.0)
        self.assertEqual(metrics["solar_energy_mixed_excluded_steps"], 1)

    def test_pure_sun_eclipse_window_energy_error_zero_no_exclusion(self):
        series = pd.DataFrame([
            self._row("initial", "2026-09-05T10:00:00+08:00",
                      "2026-09-05T10:00:00+08:00", "sun", 120.0, 120.0),
            self._row("interval", "2026-09-05T10:00:00+08:00",
                      "2026-09-05T10:01:00+08:00", "sun", 120.0, 120.0),
            self._row("interval", "2026-09-05T10:01:00+08:00",
                      "2026-09-05T10:02:00+08:00", "eclipse", 0.0, np.nan),
            self._row("state_end", "2026-09-05T10:02:00+08:00",
                      "2026-09-05T10:02:00+08:00", "eclipse", 0.0, np.nan),
        ])
        metrics = self._metrics(series)
        self.assertAlmostEqual(
            metrics["solar_array_available_energy_abs_relative_error_pct"],
            0.0)
        self.assertEqual(metrics["solar_energy_mixed_excluded_steps"], 0)

    def test_sun_only_mismatch_still_reports_nonzero_error(self):
        series = pd.DataFrame([
            self._row("initial", "2026-09-05T10:00:00+08:00",
                      "2026-09-05T10:00:00+08:00", "sun", 120.0, 100.0),
            self._row("interval", "2026-09-05T10:00:00+08:00",
                      "2026-09-05T10:01:00+08:00", "sun", 120.0, 100.0),
            self._row("state_end", "2026-09-05T10:01:00+08:00",
                      "2026-09-05T10:01:00+08:00", "sun", 120.0, 100.0),
        ])
        metrics = self._metrics(series)
        # predicted 0.002 kWh vs observed 0.0016667 kWh -> 20% error
        self.assertAlmostEqual(
            metrics["solar_array_available_energy_abs_relative_error_pct"],
            20.0)
        self.assertEqual(metrics["solar_energy_mixed_excluded_steps"], 0)

    def test_augment_marks_mixed_steps_inapplicable(self):
        series = pd.DataFrame([
            self._row("interval", "2026-09-05T10:00:00+08:00",
                      "2026-09-05T10:01:00+08:00", "sun", 120.0, 120.0),
            self._row("interval", "2026-09-05T10:01:00+08:00",
                      "2026-09-05T10:02:00+08:00", "mixed", 80.0, np.nan),
            self._row("interval", "2026-09-05T10:02:00+08:00",
                      "2026-09-05T10:03:00+08:00", "eclipse", 0.0, np.nan),
        ])
        result = augment_operational_curves(series, soc_floor=0.4)
        mask = result["solar_energy_step_applicable"].tolist()
        self.assertEqual(mask, [True, False, True])


class HoldoutThresholdSourceTests(unittest.TestCase):
    """4.19: load-stratum thresholds are descriptive holdout quantiles."""

    @classmethod
    def setUpClass(cls):
        required = [
            PROFILE / "out" / "energy_v2_result.csv",
            PROFILE / "out" / "energy_v2_components.csv",
            PROFILE / "power_model" / "validation_split.json",
        ]
        if not all(path.is_file() for path in required):
            raise unittest.SkipTest("SCS-01-01 benchmark inputs unavailable")
        cls.discovered = discover_holdout_segments(PROFILE)

    def test_load_stratum_threshold_source_is_descriptive(self):
        source = self.discovered["load_stratum_threshold_source"]
        self.assertEqual(
            source["origin"], "holdout_test_set_descriptive_quantiles")
        self.assertFalse(source["used_for_model_tuning"])
        self.assertAlmostEqual(
            source["p33_W"], self.discovered["load_p33_W"])
        self.assertAlmostEqual(
            source["p67_W"], self.discovered["load_p67_W"])


if __name__ == "__main__":
    unittest.main()
