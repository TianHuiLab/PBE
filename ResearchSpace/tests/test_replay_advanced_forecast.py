"""Tests for real-data forecasting replay and convergence accounting."""

import copy
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd
import pandas.testing as pdt

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from replay_advanced_forecast import (
    ReplayError,
    _ForcingSolarProvider,
    _aggregate_mode,
    _combine_phase_segments,
    _dedupe_exact,
    _forcing_records,
    _load_case,
    _profile_inputs,
    _run_case_prediction,
    build_replay_series,
    calculate_replay_metrics,
    run_replay,
    update_convergence_history,
    validate_holdout_boundary,
)


PROFILE = Path(__file__).resolve().parents[1] / "satellites" / "SCS-01-01"


def _minimal_profile_and_case():
    observed = pd.DataFrame({
        "t": pd.to_datetime([
            "2026-09-05 10:00:00",
            "2026-09-05 10:02:00",
        ]),
        "soc_pct": [50.0, 52.0],
    })
    result_window = pd.DataFrame({
        "t": pd.to_datetime([
            "2026-09-05 10:00:00",
            "2026-09-05 10:01:00",
            "2026-09-05 10:02:00",
        ]),
        "phase": ["日照", "阴影区", "日照"],
        "P_load": [100.0, 120.0, 110.0],
        "P_charge_est": [20.0, 0.0, 30.0],
    })
    components_window = pd.DataFrame({
        "t": result_window["t"],
        "P_computer_W": [10.0, 20.0, 15.0],
    })
    timeline = pd.DataFrame({
        "t_start": [
            "2026-09-05T10:00:00+08:00",
            "2026-09-05T10:01:00+08:00",
        ],
        "t_start_naive": pd.to_datetime([
            "2026-09-05 10:00:00", "2026-09-05 10:01:00"]),
        "t_end_naive": pd.to_datetime([
            "2026-09-05 10:01:00", "2026-09-05 10:02:00"]),
        "solar_power_W": [120.0, 0.0],
        "total_load_W": [105.0, 130.0],
        "battery_charge_bus_W": [15.0, 0.0],
        "battery_discharge_stored_W": [0.0, 10.0],
        "soc_end": [0.505, 0.505],
        "phase": ["sun", "eclipse"],
        "P_computer_W": [10.0, 20.0],
    })
    summary = {
        "window": {
            "start": "2026-09-05T10:00:00+08:00",
            "end": "2026-09-05T10:02:00+08:00",
        },
        "initial_state": {"soc": 0.50},
        "assumptions": {"eta_discharge": 1.0},
        "energy": {"solar_to_bus_kWh": 0.002, "load_kWh": 0.004},
    }
    profile = {
        "design": {
            "battery_capacity_Ah": 65.0,
            "bus_nominal_V": 28.0,
            "soc_floor": 0.05,
        },
        "result_audit": {
            "exact_duplicate_rows_removed": 0,
            "duplicate_rows_seen": 0,
            "conflicting_duplicate_rows": 0,
        },
        "components_audit": {
            "exact_duplicate_rows_removed": 0,
            "duplicate_rows_seen": 0,
            "conflicting_duplicate_rows": 0,
        },
        "result_window": result_window.iloc[:2],
        "components_window": components_window.iloc[:2],
    }
    case = {
        "case_id": "W_TEST",
        "start": pd.Timestamp("2026-09-05 10:00:00"),
        "end": pd.Timestamp("2026-09-05 10:02:00"),
        "observed_soc": observed,
        "observed_audit": {
            "exact_duplicate_rows_removed": 0,
            "duplicate_rows_seen": 0,
            "conflicting_duplicate_rows": 0,
        },
        "unit_ids": ["computer"],
    }
    run = {
        "timeline": timeline,
        "summary": summary,
        "result_window": result_window.iloc[:2],
        "components_window": components_window.iloc[:2],
        "label_result_window": result_window,
        "phase_source": "test",
        "phase_independently_predicted": False,
    }
    return profile, case, run


class InputAuditTests(unittest.TestCase):
    def test_exact_duplicates_are_removed_and_conflicts_rejected(self):
        frame = pd.DataFrame({
            "t": pd.to_datetime([
                "2026-01-01 00:00", "2026-01-01 00:00",
                "2026-01-01 00:01"]),
            "value": [1.0, 1.0, 2.0],
        })
        clean, audit = _dedupe_exact(frame, "test")
        self.assertEqual(len(clean), 2)
        self.assertEqual(audit["exact_duplicate_rows_removed"], 1)

        conflict = frame.copy()
        conflict.loc[1, "value"] = 9.0
        with self.assertRaisesRegex(ReplayError, "冲突重复"):
            _dedupe_exact(conflict, "test")

    def test_missing_observed_soc_is_dropped_without_interpolation(self):
        profile, case, run = _minimal_profile_and_case()
        series, audit = build_replay_series(
            profile, case, "forcing_replay", run)
        state = series.loc[series["sample_kind"] != "interval"]
        self.assertEqual(len(state), 3)
        self.assertEqual(
            state["observed_soc"].isna().sum(), 1)
        self.assertEqual(audit["dropped_state_samples"], 1)
        self.assertFalse(audit["interpolation_used"])
        self.assertFalse(audit["backfill_used"])
        missing_row = state.loc[state["observed_soc"].isna()].iloc[0]
        self.assertFalse(bool(missing_row["state_alignment_valid"]))

    def test_cross_phase_forcing_has_zero_eclipse_solar(self):
        _, _, run = _minimal_profile_and_case()
        records = _forcing_records(run["label_result_window"])
        self.assertEqual([item["power_W"] for item in records],
                         [120.0, 0.0, 140.0])
        self.assertEqual([item["phase"] for item in records],
                         ["sun", "eclipse", "sun"])
        segments = _combine_phase_segments(
            run["label_result_window"].iloc[:2])
        self.assertEqual([item["phase"] for item in segments],
                         ["sun", "eclipse"])
        provider = _ForcingSolarProvider(records, Path("result.csv"))
        profile = provider.profile(
            start=pd.Timestamp("2026-09-05T10:00:00+08:00"),
            end=pd.Timestamp("2026-09-05T10:03:00+08:00"),
            step_seconds=60,
            snapshot=None,
        )
        self.assertEqual(profile[1]["power_W"], 0.0)


class MetricFormulaTests(unittest.TestCase):
    def test_soc_load_solar_and_available_energy_metrics(self):
        _, _, run = _minimal_profile_and_case()
        series = pd.DataFrame([
            {
                "sample_kind": "initial",
                "t_start": "2026-09-05T10:00:00+08:00",
                "predicted_soc": 0.5,
                "observed_soc": 0.5,
                "signed_error_soc": 0.0,
                "predicted_available_to_floor_nominal_kWh": 0.819,
                "observed_available_to_floor_nominal_kWh": 0.819,
                "state_alignment_valid": True,
            },
            {
                "sample_kind": "state_end",
                "t_start": "2026-09-05T10:01:00+08:00",
                "predicted_soc": 0.52,
                "observed_soc": 0.50,
                "signed_error_soc": 0.02,
                "predicted_available_to_floor_nominal_kWh": 0.8568,
                "observed_available_to_floor_nominal_kWh": 0.819,
                "state_alignment_valid": True,
            },
            {
                "sample_kind": "state_end",
                "t_start": "2026-09-05T10:02:00+08:00",
                "predicted_soc": 0.55,
                "observed_soc": 0.54,
                "signed_error_soc": 0.01,
                "predicted_available_to_floor_nominal_kWh": 0.91,
                "observed_available_to_floor_nominal_kWh": 0.8924,
                "state_alignment_valid": True,
            },
            {
                "sample_kind": "interval",
                "t_start": "2026-09-05T10:00:00+08:00",
                "power_alignment_valid": True,
                "solar_comparison_applicable": True,
                "predicted_solar_power_W": 100.0,
                "observed_solar_power_W": 90.0,
                "predicted_total_load_W": 200.0,
                "observed_total_load_W": 190.0,
                "predicted_battery_charge_bus_W": 10.0,
                "observed_battery_charge_bus_W": 0.0,
                "predicted_battery_discharge_to_bus_W": 0.0,
                "observed_battery_discharge_to_bus_W": 0.0,
                "predicted_unit_power_computer_W": 20.0,
                "observed_unit_power_computer_W": 18.0,
                "phase_match": True,
            },
            {
                "sample_kind": "interval",
                "t_start": "2026-09-05T10:01:00+08:00",
                "power_alignment_valid": True,
                "solar_comparison_applicable": True,
                "predicted_solar_power_W": 100.0,
                "observed_solar_power_W": 110.0,
                "predicted_total_load_W": 220.0,
                "observed_total_load_W": 210.0,
                "predicted_battery_charge_bus_W": 0.0,
                "observed_battery_charge_bus_W": 0.0,
                "predicted_battery_discharge_to_bus_W": 10.0,
                "observed_battery_discharge_to_bus_W": 10.0,
                "predicted_unit_power_computer_W": 30.0,
                "observed_unit_power_computer_W": 28.0,
                "phase_match": True,
            },
        ])
        metrics = calculate_replay_metrics(
            series,
            run,
            {
                "dropped_state_samples": 0,
                "dropped_power_samples": 0,
            },
            {
                "capacity_Ah": 65.0,
                "nominal_voltage_V": 28.0,
                "nominal_energy_kWh": 1.82,
                "soc_floor": 0.05,
            },
            case_id="W_TEST",
            mode="forcing_replay",
            date="2026-09-05",
            phase_flags=["sun", "sun"],
        )
        self.assertAlmostEqual(metrics["soc_curve_mae_pp"], 1.0)
        self.assertAlmostEqual(
            metrics["soc_curve_rmse_pp"],
            math.sqrt(5.0 / 3.0),
        )
        self.assertAlmostEqual(metrics["terminal_soc_abs_error_pp"], 1.0)
        self.assertAlmostEqual(metrics["minimum_soc_abs_error_pp"], 0.0)
        self.assertAlmostEqual(metrics["solar_power_rmse_W"], 10.0)
        self.assertAlmostEqual(metrics["solar_power_nrmse_pct"], 10.0)
        self.assertAlmostEqual(metrics["load_power_rmse_W"], 10.0)
        self.assertAlmostEqual(metrics["load_power_nrmse_pct"], 5.0)


class HistoryTests(unittest.TestCase):
    def _summary(self, run_id, scale=1.0):
        vector = {
            "soc_curve_nrmse_pct": 1.0 * scale,
            "terminal_soc_abs_error_pp": 1.2 * scale,
            "minimum_soc_abs_error_pp": 0.3 * scale,
        }
        metrics = {
            **vector,
            "solar_power_nrmse_pct": 10.0 * scale,
            "load_power_nrmse_pct": 10.0 * scale,
        }
        aggregate = {
            "convergence_vector": vector,
            "metrics": metrics,
            "aligned_state_samples": 57,
            "aligned_power_samples": 52,
            "dropped_state_samples": 0,
            "dropped_power_samples": 0,
            "effective_dates": 5,
        }
        return {
            "run_id": run_id,
            "satellite_id": "SCS-01-01",
            "case_set": "W01-W05",
            "case_ids": ["W01", "W02", "W03", "W04", "W05"],
            "modes": ["forcing_replay"],
            "mode_summary": {"forcing_replay": aggregate},
            "mode_contract": {
                "forcing_replay": {
                    "phase_source": "actual_telemetry_phase",
                    "phase_independently_predicted": False,
                },
            },
            "provenance": {
                "code_sha256": {"x.py": "a"},
                "inputs_sha256": {"model.json": "b"},
                "repo_commit": "abc",
            },
            "task_origin": "retrospective_reconstructed_plan",
        }

    def test_history_append_keeps_old_records_and_applies_rule(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = update_convergence_history(
                root, self._summary("r1"),
                recorded_at="2026-11-18T10:00:00+08:00")
            original_entries = copy.deepcopy(first["appended_entries"])
            second = update_convergence_history(
                root, self._summary("r2", scale=0.9),
                recorded_at="2026-11-18T11:00:00+08:00")
            document = json.loads(
                (root / "convergence_history.json").read_text(
                    encoding="utf-8"))
            self.assertEqual(document["entries"][:1], original_entries)
            self.assertEqual(len(document["entries"]), 2)
            self.assertEqual(document["entries"][0]["status"], "PASS")
            self.assertEqual(document["entries"][1]["status"], "PASS")
            self.assertTrue(
                document["entries"][1]["relative_change_vs_previous_pct"]
                ["soc_curve_nrmse_pct"] >= 5.0)


class RealReplayIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        required = [
            PROFILE / "out" / "energy_v2_result.csv",
            PROFILE / "out" / "energy_v2_components.csv",
            PROFILE / "stage2_testset" / "manifest.json",
        ]
        if not all(path.is_file() for path in required):
            raise unittest.SkipTest("SCS-01-01 real replay inputs unavailable")

    def test_holdout_boundary_excludes_all_case_dates(self):
        profile = _profile_inputs(PROFILE)
        cases = [
            _load_case(PROFILE, f"W{index:02d}")
            for index in range(1, 6)
        ]
        audit = validate_holdout_boundary(
            PROFILE,
            cases,
            unit_model=profile["unit_models"],
            solar_model=profile["solar_model"],
        )
        self.assertEqual(audit["status"], "pass")
        self.assertEqual(len(audit["case_dates"]), 5)
        self.assertLess(
            pd.Timestamp(audit["unit_model_training_end"]),
            pd.Timestamp(audit["cutoff"]))
        self.assertLess(
            pd.Timestamp(audit["solar_model_training_end"]),
            pd.Timestamp(audit["cutoff"]))

    def test_planning_prediction_ignores_modified_future_labels(self):
        profile = _profile_inputs(PROFILE)
        case = _load_case(PROFILE, "W01")
        baseline = _run_case_prediction(profile, case, "planning_replay")
        mutated_profile = copy.deepcopy(profile)
        future = mutated_profile["result"]["t"] > case["start"]
        mutated_profile["result"].loc[
            future, ["P_load", "P_charge_est", "SOC"]] *= 0.5
        future_comp = mutated_profile["components"]["t"] > case["start"]
        mutated_profile["components"].loc[
            future_comp, "P_laser_processor_1_W"] *= 0.2
        changed_profile = mutated_profile
        changed_profile["result_window"] = mutated_profile["result"].loc[
            (mutated_profile["result"]["t"] >= case["start"])
            & (mutated_profile["result"]["t"] < case["end"])
        ]
        changed_profile["components_window"] = (
            mutated_profile["components"].loc[
                (mutated_profile["components"]["t"] >= case["start"])
                & (mutated_profile["components"]["t"] < case["end"])
            ])
        changed = _run_case_prediction(
            mutated_profile, case, "planning_replay")
        pdt.assert_frame_equal(
            baseline["timeline"], changed["timeline"])
        self.assertEqual(baseline["summary"], changed["summary"])

    def test_all_five_cases_produce_both_tracks_deterministically(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = run_replay(
                PROFILE,
                run_id="integration-1",
                recorded_at="2026-11-18T12:00:00+08:00",
                out_dir=root / "run1",
                history_dir=root / "history",
            )
            second_dir = tempfile.TemporaryDirectory()
            self.addCleanup(second_dir.cleanup)
            second = run_replay(
                PROFILE,
                run_id="integration-2",
                recorded_at="2026-11-18T12:00:00+08:00",
                out_dir=Path(second_dir.name) / "run2",
                history_dir=Path(second_dir.name) / "history",
            )
            series, metrics, summary = first
            self.assertEqual(len(metrics), 10)
            self.assertEqual(set(metrics["mode"]), {
                "forcing_replay", "planning_replay"})
            self.assertEqual(set(metrics["case_id"]), {
                "W01", "W02", "W03", "W04", "W05"})
            self.assertTrue((metrics["dropped_state_samples"] == 0).all())
            self.assertTrue((metrics["dropped_power_samples"] == 0).all())
            self.assertEqual(summary["task_origin"],
                             "retrospective_reconstructed_plan")
            self.assertFalse(
                summary["evidence_boundaries"]
                ["physical_orbit_model_validated"])
            for path in summary["outputs"].values():
                self.assertTrue(Path(path).is_file(), path)
            report = Path(
                summary["outputs"]["report_html"]).read_text(encoding="utf-8")
            self.assertGreater(report.count("<svg"), 20)
            self.assertNotIn("<script", report.lower())
            pdt.assert_frame_equal(series, second[0])
            pdt.assert_frame_equal(metrics, second[1])
            self.assertEqual(
                summary["mode_summary"], second[2]["mode_summary"])


if __name__ == "__main__":
    unittest.main()
