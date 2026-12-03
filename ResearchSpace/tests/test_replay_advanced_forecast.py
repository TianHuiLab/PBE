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
    AGGREGATED_METRICS,
    CONVERGENCE_VECTOR,
    ReplayError,
    _ForcingSolarProvider,
    _aggregate_mode,
    _combine_phase_segments,
    _convergence_decision,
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
from unit_power_model import UnitPowerModelError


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


class EvalFixRegressionTests(unittest.TestCase):
    """Regression tests for the replay/curve evaluation-chain audit fixes."""

    # ---- 3.7 convergence gate: a None current metric must not PASS ----
    def _conv_pair(self, current_soc, current_terminal=1.0, current_min=0.5):
        previous = {"run_id": "prev", "metrics": {
            "soc_curve_nrmse_pct": 8.0,
            "terminal_soc_abs_error_pp": 2.0,
            "minimum_soc_abs_error_pp": 1.0,
            "solar_power_nrmse_pct": 10.0,
            "load_power_nrmse_pct": 10.0,
        }}
        current = {"metrics": {
            "soc_curve_nrmse_pct": current_soc,
            "terminal_soc_abs_error_pp": current_terminal,
            "minimum_soc_abs_error_pp": current_min,
            "solar_power_nrmse_pct": 9.0,
            "load_power_nrmse_pct": 9.0,
        }}
        return previous, current

    def test_convergence_none_soc_is_reject_not_pass(self):
        previous, current = self._conv_pair(None)
        decision = _convergence_decision(
            previous, current, "forcing_replay", "W01-W05")
        self.assertEqual(decision["status"], "REJECT")
        self.assertIn("incomplete", decision["reason"])

    def test_convergence_none_any_vector_metric_is_reject(self):
        for metric in CONVERGENCE_VECTOR:
            previous, current = self._conv_pair(4.0)
            current["metrics"][metric] = None
            decision = _convergence_decision(
                previous, current, "forcing_replay", "W01-W05")
            self.assertEqual(decision["status"], "REJECT", metric)

    def test_convergence_none_baseline_is_reject(self):
        _, current = self._conv_pair(None)
        decision = _convergence_decision(
            None, current, "forcing_replay", "W01-W05")
        self.assertEqual(decision["status"], "REJECT")
        self.assertFalse(decision["baseline"])

    def test_convergence_complete_improvement_still_pass(self):
        previous, current = self._conv_pair(4.0, 1.0, 0.5)
        decision = _convergence_decision(
            previous, current, "forcing_replay", "W01-W05")
        self.assertEqual(decision["status"], "PASS")

    # ---- 4.2 REJECT runs must not become the ratchet baseline ----
    def _conv_summary(self, run_id, soc):
        vector = {
            "soc_curve_nrmse_pct": soc,
            "terminal_soc_abs_error_pp": 1.0,
            "minimum_soc_abs_error_pp": 0.3,
        }
        metrics = {
            **vector,
            "solar_power_nrmse_pct": 10.0,
            "load_power_nrmse_pct": 10.0,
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
            "mode_contract": {"forcing_replay": {
                "phase_source": "actual_telemetry_phase",
                "phase_independently_predicted": False,
            }},
            "provenance": {
                "code_sha256": {"x.py": "a"},
                "inputs_sha256": {"model.json": "b"},
                "repo_commit": "abc",
            },
            "task_origin": "retrospective_reconstructed_plan",
        }

    def test_reject_run_does_not_become_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stamp = "2026-11-18T10:00:00+08:00"
            update_convergence_history(
                root, self._conv_summary("r1", 8.0), recorded_at=stamp)
            update_convergence_history(
                root, self._conv_summary("r2", 10.0), recorded_at=stamp)
            update_convergence_history(
                root, self._conv_summary("r3", 9.4), recorded_at=stamp)
            document = json.loads(
                (root / "convergence_history.json").read_text(
                    encoding="utf-8"))
            entries = document["entries"]
            self.assertEqual(entries[0]["status"], "PASS")
            self.assertEqual(entries[1]["status"], "REJECT")
            # r3 (9.4) must be judged against the PASS baseline 8.0, not the
            # REJECT run 10.0: 9.4 > 8.0 -> worsened -> REJECT.
            self.assertEqual(entries[2]["status"], "REJECT")
            self.assertAlmostEqual(
                entries[2]["relative_change_vs_previous_pct"]
                ["soc_curve_nrmse_pct"],
                (8.0 - 9.4) / 8.0 * 100.0)

    # ---- 4.3 dropped window-end state must null terminal + flag audit ----
    def _state_series(self, terminal_aligned, terminal_predicted=0.55):
        last_observed = 0.54 if terminal_aligned else None
        rows = [
            {
                "sample_kind": "initial",
                "t_start": "2026-09-05T10:00:00+08:00",
                "predicted_soc": 0.50, "observed_soc": 0.50,
                "signed_error_soc": 0.0,
                "predicted_available_to_floor_nominal_kWh": 0.819,
                "observed_available_to_floor_nominal_kWh": 0.819,
                "state_alignment_valid": True,
            },
            {
                "sample_kind": "state_end",
                "t_start": "2026-09-05T10:01:00+08:00",
                "predicted_soc": 0.52, "observed_soc": 0.50,
                "signed_error_soc": 0.02,
                "predicted_available_to_floor_nominal_kWh": 0.8568,
                "observed_available_to_floor_nominal_kWh": 0.819,
                "state_alignment_valid": True,
            },
            {
                "sample_kind": "state_end",
                "t_start": "2026-09-05T10:02:00+08:00",
                "predicted_soc": terminal_predicted,
                "observed_soc": last_observed,
                "signed_error_soc": (
                    terminal_predicted - last_observed
                    if terminal_aligned else None),
                "predicted_available_to_floor_nominal_kWh": 0.91,
                "observed_available_to_floor_nominal_kWh": (
                    0.8924 if terminal_aligned else None),
                "state_alignment_valid": terminal_aligned,
            },
        ]
        for stamp, pred, obs in (
            ("2026-09-05T10:00:00+08:00", 100.0, 90.0),
            ("2026-09-05T10:01:00+08:00", 100.0, 110.0),
        ):
            rows.append({
                "sample_kind": "interval", "t_start": stamp,
                "power_alignment_valid": True,
                "solar_comparison_applicable": True,
                "predicted_solar_power_W": pred,
                "observed_solar_power_W": obs,
                "predicted_total_load_W": 200.0,
                "observed_total_load_W": 190.0,
                "predicted_battery_charge_bus_W": 10.0,
                "observed_battery_charge_bus_W": 0.0,
                "predicted_battery_discharge_to_bus_W": 0.0,
                "observed_battery_discharge_to_bus_W": 0.0,
                "predicted_unit_power_computer_W": 20.0,
                "observed_unit_power_computer_W": 18.0,
                "phase_match": True,
            })
        return pd.DataFrame(rows)

    def _metrics_capacity(self):
        return {
            "capacity_Ah": 65.0, "nominal_voltage_V": 28.0,
            "nominal_energy_kWh": 1.82, "soc_floor": 0.05,
        }

    def test_dropped_terminal_nulls_metric_and_flags_audit(self):
        _, _, run = _minimal_profile_and_case()
        series = self._state_series(
            terminal_aligned=False, terminal_predicted=0.40)
        audit = {"dropped_state_samples": 1, "dropped_power_samples": 0}
        metrics = calculate_replay_metrics(
            series, run, audit, self._metrics_capacity(),
            case_id="W_TEST", mode="forcing_replay", date="2026-09-05",
            phase_flags=["sun", "sun"])
        self.assertIsNone(metrics["terminal_soc_abs_error_pp"])
        self.assertIsNone(metrics["terminal_soc_signed_error_pp"])
        self.assertFalse(audit["terminal_aligned"])
        alignment = audit["predicted_min_soc_alignment"]
        self.assertTrue(alignment["min_on_dropped_minute"])
        self.assertAlmostEqual(alignment["all_samples_min"], 0.40)
        self.assertAlmostEqual(alignment["aligned_subset_min"], 0.50)

    def test_aligned_terminal_keeps_metric_and_flag(self):
        _, _, run = _minimal_profile_and_case()
        series = self._state_series(terminal_aligned=True)
        audit = {"dropped_state_samples": 0, "dropped_power_samples": 0}
        metrics = calculate_replay_metrics(
            series, run, audit, self._metrics_capacity(),
            case_id="W_TEST", mode="forcing_replay", date="2026-09-05",
            phase_flags=["sun", "sun"])
        self.assertAlmostEqual(metrics["terminal_soc_abs_error_pp"], 1.0)
        self.assertTrue(audit["terminal_aligned"])
        self.assertFalse(
            audit["predicted_min_soc_alignment"]["min_on_dropped_minute"])

    # ---- 4.4 whole-window holdout boundary (cross-midnight) ----
    def _boundary_fixture(self, root, dates, cutoff="2026-09-04T00:00:00"):
        power_model = root / "power_model"
        power_model.mkdir(parents=True, exist_ok=True)
        (power_model / "validation_split.json").write_text(
            json.dumps({"cutoff": cutoff, "dates": dates}),
            encoding="utf-8")
        unit_model = {
            "created_from": {"time_end": "2026-09-03T00:00:00"},
            "training_split": {"excluded_dates": dates},
        }
        solar_model = {
            "training": {"time_end": "2026-09-03T00:00:00"},
            "training_split": {"excluded_dates": dates},
        }
        return unit_model, solar_model

    def test_same_day_window_boundary_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit, solar = self._boundary_fixture(root, ["2026-09-05"])
            case = {
                "case_id": "C1",
                "start": pd.Timestamp("2026-09-05 10:00:00"),
                "end": pd.Timestamp("2026-09-05 10:05:00"),
            }
            audit = validate_holdout_boundary(
                root, [case], unit_model=unit, solar_model=solar)
            self.assertEqual(audit["status"], "pass")
            self.assertEqual(audit["case_dates"], ["2026-09-05"])
            self.assertEqual(
                audit["validation_scope"], "full_window_inclusive")

    def test_cross_midnight_window_requires_next_day_excluded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit, solar = self._boundary_fixture(root, ["2026-09-05"])
            case = {
                "case_id": "C_MID",
                "start": pd.Timestamp("2026-09-05 23:58:00"),
                "end": pd.Timestamp("2026-09-06 00:03:00"),
            }
            with self.assertRaisesRegex(
                    UnitPowerModelError, "窗口日期不在留出日期中"):
                validate_holdout_boundary(
                    root, [case], unit_model=unit, solar_model=solar)

    def test_cross_midnight_window_passes_when_both_days_excluded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit, solar = self._boundary_fixture(
                root, ["2026-09-05", "2026-09-06"])
            case = {
                "case_id": "C_MID",
                "start": pd.Timestamp("2026-09-05 23:58:00"),
                "end": pd.Timestamp("2026-09-06 00:03:00"),
            }
            audit = validate_holdout_boundary(
                root, [case], unit_model=unit, solar_model=solar)
            self.assertEqual(audit["status"], "pass")
            self.assertEqual(
                audit["case_dates"], ["2026-09-05", "2026-09-06"])

    # ---- 4.19 date-equal-weight aggregation ----
    def _agg_frame(self, rows):
        records = []
        for case_id, date, value in rows:
            record = {
                "mode": "forcing_replay", "case_id": case_id, "date": date,
                "aligned_state_samples": 10, "aligned_power_samples": 9,
                "dropped_state_samples": 0, "dropped_power_samples": 0,
            }
            for metric in AGGREGATED_METRICS:
                record[metric] = value
            records.append(record)
        return pd.DataFrame(records)

    def test_aggregate_mode_shared_date_is_date_equal_weight(self):
        frame = self._agg_frame([
            ("A", "d1", 2.0), ("B", "d1", 6.0), ("C", "d2", 8.0)])
        aggregate = _aggregate_mode(frame, "forcing_replay")
        # date-equal: d1=(2+6)/2=4, d2=8 -> (4+8)/2=6 (case-equal would be 5.33)
        self.assertAlmostEqual(
            aggregate["metrics"]["soc_curve_nrmse_pct"], 6.0)
        self.assertEqual(aggregate["metric_weighting"], "date_equal_weight")
        self.assertEqual(aggregate["n_cases"], 3)
        self.assertEqual(aggregate["effective_dates"], 2)

    def test_aggregate_mode_five_unique_dates_unchanged(self):
        frame = self._agg_frame([
            ("W01", "d1", 1.0), ("W02", "d2", 2.0), ("W03", "d3", 3.0),
            ("W04", "d4", 4.0), ("W05", "d5", 5.0)])
        aggregate = _aggregate_mode(frame, "forcing_replay")
        self.assertAlmostEqual(
            aggregate["metrics"]["soc_curve_nrmse_pct"], 3.0)
        self.assertEqual(aggregate["effective_dates"], 5)


if __name__ == "__main__":
    unittest.main()
