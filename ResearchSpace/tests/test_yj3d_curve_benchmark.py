"""Tests for the PBE_Pro YJ-3D 40% SOC-floor benchmark."""

import json
import tempfile
import unittest
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from curve_benchmark import _soc_floor_chart
from unit_power_model import predict_battery_state, sha256_file
from yj3d_curve_benchmark import (
    CORE_HORIZONS,
    STRESS_HORIZONS,
    _available_values,
    _bcr_beijing_times,
    _observed_solar_power,
    _select_core_windows,
    _select_stress_windows,
    discover_holdout_segments,
    load_yj3d_profile,
    resolve_operating_policy,
    run_yj3d_benchmark,
)


RESEARCH_SPACE = Path(__file__).resolve().parents[1]
PROFILE = RESEARCH_SPACE / "satellites" / "YJ-3D"
SCS_PROFILE = RESEARCH_SPACE / "satellites" / "SCS-01-01"
POLICY = PROFILE / "replay_benchmark" / "policies" / "soc_floor_40.json"


class YJInputAndCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        required = [
            PROFILE / "data_power_minute.csv",
            PROFILE / "bcr_output_minute.csv",
            PROFILE / "power_model" / "validation_split.json",
        ]
        if not all(path.is_file() for path in required):
            raise unittest.SkipTest("YJ-3D benchmark inputs unavailable")
        cls.profile = load_yj3d_profile(PROFILE)
        cls.policy = resolve_operating_policy(cls.profile, POLICY)
        cls.discovered = discover_holdout_segments(cls.profile)
        cls.core = _select_core_windows(cls.profile, cls.discovered)

    def test_policy_uses_yj_capacity_and_40_percent_floor(self):
        self.assertEqual(self.policy["satellite_id"], "YJ-3D")
        self.assertAlmostEqual(
            self.policy["rated_capacity_Ah"], 37.69)
        self.assertAlmostEqual(
            self.policy["nominal_voltage_V"], 25.27)
        self.assertAlmostEqual(
            self.policy["rated_energy_kWh"], 0.9524263)
        self.assertAlmostEqual(
            self.policy["floor_energy_kWh"], 0.38097052)
        self.assertEqual(
            self.policy["policy_id"], "pbe-pro-yj3d-soc-floor-40")

    def test_heldout_model_boundaries_and_late_model_exclusion(self):
        split = self.profile["split"]
        cutoff = pd.Timestamp(split["cutoff"])
        unit_end = pd.Timestamp(
            self.profile["physical_models"]["created_from"]["time_end"])
        solar_end = pd.Timestamp(
            self.profile["solar_model"]["training"]["time_end"])
        self.assertLess(unit_end, cutoff)
        self.assertLess(solar_end, cutoff)
        self.assertFalse(
            self.profile["late_solar_status"]["used_for_primary_planning"])
        self.assertGreaterEqual(
            pd.Timestamp(
                self.profile["late_solar_status"]["training_end"]),
            cutoff,
        )

    def test_three_segments_and_power_gap_are_explicit(self):
        counts = self.discovered["counts"]
        self.assertEqual(
            counts["valid_model_support_minutes"], 26138)
        self.assertEqual(counts["valid_power_minutes"], 25019)
        self.assertEqual(counts["missing_power_minutes"], 1119)
        self.assertEqual(counts["segments"], 3)
        self.assertEqual(counts["dates"], 19)
        self.assertEqual(
            [item["model_support_samples"]
             for item in self.discovered["segments"]],
            [1446, 2715, 21977],
        )
        missing = self.profile["test_power_coverage"][
            "missing_power_by_date"]
        self.assertEqual(missing["2026-10-22"], 1)
        self.assertEqual(missing["2026-10-27"], 1118)

    def test_core_covers_all_19_dates_and_is_nonoverlapping(self):
        self.assertEqual(len(self.core), 19)
        self.assertEqual(
            len({item["date"] for item in self.core}), 19)
        self.assertEqual(
            {item["horizon_minutes"] for item in self.core},
            set(CORE_HORIZONS),
        )
        ordered = sorted(self.core, key=lambda item: item["start"])
        for left, right in zip(ordered, ordered[1:]):
            self.assertLess(left["end"], right["start"])
        self.assertEqual(
            {item["phase"] for item in self.core}, {"sun"})
        phase = self.profile["test_phase_counts"]
        self.assertNotIn("eclipse", phase)
        self.assertEqual(phase["mixed"], 14)

    def test_stress_is_date_horizon_deterministic_and_marked_overlap(self):
        stress = _select_stress_windows(self.profile)
        self.assertEqual(len(stress), 19 * len(STRESS_HORIZONS))
        self.assertEqual(
            {item["horizon_minutes"] for item in stress},
            set(STRESS_HORIZONS),
        )
        self.assertEqual(
            {item["date"] for item in stress},
            set(self.profile["allowed_dates"]),
        )
        second = _select_stress_windows(self.profile)
        self.assertEqual(
            [(item["date"], item["horizon_minutes"], item["start"])
             for item in stress],
            [(item["date"], item["horizon_minutes"], item["start"])
             for item in second],
        )

    def test_scs_profile_is_rejected(self):
        with self.assertRaises(Exception):
            load_yj3d_profile(SCS_PROFILE)


class YJOperationalFormulaTests(unittest.TestCase):
    def test_bcr_utc_to_beijing_conversion_is_checked(self):
        frame = pd.DataFrame({
            "minute_utc": [
                "2026-10-09 00:00:00+00:00",
                "2026-10-09 01:00:00+00:00",
            ],
            "minute_beijing": [
                "2026-10-09 08:00:00",
                "2026-10-09 09:00:00",
            ],
        })
        converted = _bcr_beijing_times(frame)
        self.assertEqual(
            converted.tolist(),
            [pd.Timestamp("2026-10-09 08:00"),
             pd.Timestamp("2026-10-09 09:00")],
        )
        bad = frame.copy()
        bad.loc[0, "minute_beijing"] = "2026-10-09 07:59:00"
        with self.assertRaisesRegex(Exception, "UTC"):
            _bcr_beijing_times(bad)

    def test_battery_available_energy_and_ah_above_40_percent(self):
        values = _available_values(
            0.75,
            capacity_Ah=37.69,
            nominal_V=25.27,
            soc_floor=0.40,
        )
        self.assertAlmostEqual(
            values["available_Ah"], (0.75 - 0.40) * 37.69)
        self.assertAlmostEqual(
            values["available_energy_kWh"],
            (0.75 - 0.40) * 37.69 * 25.27 / 1000,
        )
        empty = _available_values(
            0.30,
            capacity_Ah=37.69,
            nominal_V=25.27,
            soc_floor=0.40,
        )
        self.assertEqual(empty["available_Ah"], 0.0)

    def test_tmzs003_eclipse_forces_bcr_power_zero(self):
        bounded, raw = _observed_solar_power(
            "\u5730\u5f71", 123.4, 300.0)
        self.assertEqual(bounded, 0.0)
        self.assertEqual(raw, 123.4)
        sun, _ = _observed_solar_power(
            "\u65e5\u7167", 123.4, 300.0)
        self.assertEqual(sun, 123.4)

    def test_solar_step_energy_formula_and_red_floor_chart(self):
        power_W = 120.0
        duration_s = 60.0
        self.assertEqual(power_W * duration_s / 3600.0, 2.0)
        frame = pd.DataFrame({
            "t_start": pd.date_range(
                "2026-10-09T12:00:00+08:00", periods=2, freq="min"),
            "observed_soc": [1.0, 0.99],
            "predicted_soc": [1.0, 0.98],
        })
        svg = _soc_floor_chart(
            frame, "YJ SOC floor", soc_floor=0.4)
        self.assertIn('stroke-dasharray="8 6"', svg)
        self.assertIn('stroke="#d32f2f"', svg)
        self.assertIn("SOC = 40%", svg)
        self.assertIn('data-soc-floor="0.40"', svg)

    def test_discharge_integration_stops_at_40_percent(self):
        model = {
            "schema_version": "1.0",
            "satellite_id": "YJ-TEST",
            "timezone": "Asia/Shanghai",
            "models": {},
        }
        request = {
            "schema_version": "1.0",
            "satellite_id": "YJ-TEST",
            "current_state": {
                "time": "2026-10-09T10:00:00",
                "battery_soc": 0.45,
                "background_load_W": 1000.0,
            },
            "prediction": {
                "start": "2026-10-09T10:00:00",
                "end": "2026-10-09T10:10:00",
                "step_seconds": 60,
                "solar_segments": [{
                    "start": "2026-10-09T10:00:00",
                    "end": "2026-10-09T10:10:00",
                    "power_W": 0.0,
                }],
            },
            "tasks": [],
            "assumptions": {
                "battery_capacity_Ah": 37.69,
                "nominal_voltage_V": 25.27,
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


class YJRunAndHistoryTests(unittest.TestCase):
    def test_small_run_is_deterministic_and_history_is_append_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history = root / "history"
            common = {
                "policy_config": POLICY,
                "modes": ("forcing_replay",),
                "include_stress": False,
                "limit_core": 1,
                "bootstrap_samples": 100,
                "progress": False,
                "recorded_at": "2026-11-19T10:00:00+08:00",
            }
            first = run_yj3d_benchmark(
                PROFILE,
                out_dir=root / "run1",
                history_dir=history,
                run_id="yj3d-small-test-1",
                **common,
            )
            second = run_yj3d_benchmark(
                PROFILE,
                out_dir=root / "run2",
                history_dir=history,
                run_id="yj3d-small-test-2",
                **common,
            )
            pd.testing.assert_frame_equal(
                first[0].reset_index(drop=True),
                second[0].reset_index(drop=True),
            )
            self.assertEqual(
                first[3]["core_nonoverlap"],
                second[3]["core_nonoverlap"],
            )
            history_doc = json.loads(
                (history / "convergence_history.json").read_text(
                    encoding="utf-8"))
            self.assertEqual(len(history_doc["entries"]), 2)
            self.assertEqual(
                {entry["run_id"] for entry in history_doc["entries"]},
                {"yj3d-small-test-1", "yj3d-small-test-2"},
            )
            self.assertTrue(all(
                entry["case_set"]
                == first[3]["core_case_set"]
                for entry in history_doc["entries"]
            ))
            self.assertTrue(all(
                entry["solar_power_nrmse_pct"] == 0.0
                for entry in history_doc["entries"]
            ))
            manifest = json.loads(
                (root / "run1" / "manifest.json").read_text(
                    encoding="utf-8"))
            self.assertEqual(manifest["satellite_id"], "YJ-3D")
            self.assertEqual(
                manifest["policy"]["policy_id"],
                "pbe-pro-yj3d-soc-floor-40",
            )
            self.assertFalse(
                manifest["provenance"][
                    "excluded_temporal_leakage_input"][
                    "used_for_primary_planning"])
            for filename, record in manifest["files"].items():
                path = root / "run1" / filename
                self.assertTrue(path.is_file(), filename)
                self.assertEqual(record["sha256"], sha256_file(path))
            report = (
                root / "run1" / "benchmark_report.html"
            ).read_text(encoding="utf-8")
            self.assertIn("SOC 40%", report)
            self.assertIn("不可直接横向比较", report)
            self.assertIn("没有 eclipse 分钟", report)
            self.assertNotIn("<script", report.lower())
            highlights = manifest["highlight_cases"]
            self.assertTrue(highlights)
            self.assertTrue(
                Path(highlights[0]["report_html"]).is_file())
            case_report = Path(
                highlights[0]["report_html"]).read_text(encoding="utf-8")
            self.assertIn("stroke-dasharray=\"8 6\"", case_report)
            self.assertIn("太阳阵母线可用功率", case_report)
            self.assertIn("蓄电池可用电量", case_report)


if __name__ == "__main__":
    unittest.main()
