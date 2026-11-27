"""Tests for the advanced orbital-solar future-energy forecast."""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd
import pandas.testing as pdt
from jsonschema import validate

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from advanced_energy_forecast import (
    forecast_future_energy,
    render_advanced_html,
    write_advanced_outputs,
)
from orbital_solar_power import (
    OrbitalSolarPowerModel,
    OrbitalSolarPowerProvider,
)
from unit_power_model import UnitPowerModelError, predict_battery_state


def orbit_config(
    *,
    mean_anomaly_deg=0.0,
    sun_type="fixed_eci",
    attitude_mode="sun_tracking",
):
    return {
        "schema_version": "1.0",
        "satellite_id": "TEST-SAT",
        "timezone": "Asia/Shanghai",
        "frame": "ECI_J2000_APPROX",
        "orbit": {
            "type": "keplerian",
            "epoch": "2026-01-01T23:50:00+08:00",
            "semi_major_axis_m": 7078137.0,
            "eccentricity": 0.0,
            "inclination_deg": 0.0,
            "raan_deg": 0.0,
            "argument_of_perigee_deg": 0.0,
            "mean_anomaly_at_epoch_deg": mean_anomaly_deg,
        },
        "sun": (
            {"type": "fixed_eci", "direction_eci": [1.0, 0.0, 0.0],
             "distance_AU": 1.0}
            if sun_type == "fixed_eci"
            else {"type": "analytic_low_precision"}
        ),
        "attitude": {"mode": attitude_mode},
        "solar_arrays": [{
            "id": "main",
            "area_m2": 6.0,
            "cell_efficiency": 0.3,
            "packing_factor": 0.9,
            "optical_transmission": 0.95,
            "mismatch_factor": 0.98,
            "temperature_factor": 0.95,
            "degradation_factor": 0.98,
            "mppt_efficiency": 0.96,
            "wiring_efficiency": 0.98,
            "bus_transfer_efficiency": 0.97,
            "normal_eci": [1.0, 0.0, 0.0],
            "normal_body": [1.0, 0.0, 0.0],
        }],
        "shadow": {
            "model": "angular_disc_overlap_conical",
            "transition_scan_seconds": 1.0,
            "phase_epsilon": 0.000001,
        },
        "power": {
            "solar_constant_W_m2": 1361.1,
            "load_following_charge_margin_W": None,
        },
        "calibration": {"mode": "none", "factor": 1.0},
    }


def model_document():
    return {
        "schema_version": "1.0",
        "satellite_id": "TEST-SAT",
        "timezone": "Asia/Shanghai",
        "models": {
            "computer": {
                "name": "计算机",
                "model_type": "constant",
                "usable_for_prediction": True,
                "active_power_W": 40.0,
                "low_power_W": 2.0,
                "power_bands": [
                    {"id": "low", "label": "低", "power_p05_W": 1.8,
                     "power_p50_W": 2.0, "power_p95_W": 2.2},
                    {"id": "active", "label": "工作", "power_p05_W": 38.0,
                     "power_p50_W": 40.0, "power_p95_W": 42.0},
                ],
                "modes": {},
                "polynomial": {"selected": False},
                "stats": {"p05_W": 2.0, "p99_W": 42.0},
            },
            "payload": {
                "name": "载荷",
                "model_type": "mode_constant",
                "usable_for_prediction": True,
                "active_power_W": 20.0,
                "low_power_W": 2.0,
                "power_bands": [
                    {"id": "low", "label": "低", "power_p05_W": 1.8,
                     "power_p50_W": 2.0, "power_p95_W": 2.2},
                    {"id": "active", "label": "工作", "power_p05_W": 18.0,
                     "power_p50_W": 20.0, "power_p95_W": 22.0},
                ],
                "modes": {
                    "transmit": {
                        "n": 20,
                        "power_p05_W": 24.0,
                        "power_p50_W": 26.0,
                        "power_p95_W": 28.0,
                        "support": "normal",
                    }
                },
                "polynomial": {"selected": False},
                "stats": {"p05_W": 2.0, "p99_W": 28.0},
            },
        },
    }


def advanced_request():
    return {
        "schema_version": "1.0",
        "satellite_id": "TEST-SAT",
        "timezone": "Asia/Shanghai",
        "time": "2026-01-01T23:50:00+08:00",
        "current_state": {
            "time": "2026-01-01T23:50:00+08:00",
            "battery_soc": 0.7,
            "battery_voltage_V": 28.0,
            "bus_voltage_V": 28.0,
            "total_load_W": 100.0,
            "task_unit_power_W": {
                "computer": 5.0,
                "payload": 2.0,
            },
            "telemetry_phase": "阴影区",
        },
        "prediction": {
            "end": "2026-01-02T00:20:00+08:00",
            "step_seconds": 60,
            "tasks": [
                {
                    "name": "计算",
                    "start": "2026-01-01T23:55:00+08:00",
                    "end": "2026-01-02T00:05:00+08:00",
                    "unit": "computer",
                    "run_mode": "active",
                    "after_mode": "off",
                },
                {
                    "name": "数传",
                    "start": "2026-01-02T00:00:00+08:00",
                    "end": "2026-01-02T00:10:00+08:00",
                    "unit": "payload",
                    "run_mode": "transmit",
                    "after_mode": "restore",
                },
            ],
        },
        "assumptions": {
            "battery_capacity_Ah": 100.0,
            "nominal_voltage_V": 28.0,
            "eta_charge": 1.0,
            "eta_discharge": 1.0,
            "soc_floor": 0.05,
        },
    }


class OrbitalSolarPowerTests(unittest.TestCase):
    def test_automatic_sun_umbra_sun_transitions_and_incidence(self):
        config = orbit_config(mean_anomaly_deg=0.0, attitude_mode="fixed_eci")
        config["solar_arrays"][0]["normal_eci"] = [0.966, 0.259, 0.0]
        model = OrbitalSolarPowerModel(config)
        start = pd.Timestamp(config["orbit"]["epoch"])
        frame, transitions, segments = model.profile(
            start, start + pd.Timedelta(minutes=90), 60)

        self.assertEqual(
            [(item["from"], item["to"]) for item in transitions],
            [
                ("sun", "penumbra"),
                ("penumbra", "umbra"),
                ("umbra", "penumbra"),
                ("penumbra", "sun"),
            ],
        )
        self.assertEqual(frame["phase"].iloc[0], "sun")
        self.assertIn("eclipse", set(frame["phase"]))
        self.assertEqual(frame["phase"].iloc[-1], "sun")
        self.assertGreater(frame["solar_array_dc_mpp_power_W"].iloc[0], 0.0)
        self.assertEqual(
            frame.loc[frame["phase"] == "eclipse",
                      "solar_array_dc_mpp_power_W"].max(),
            0.0,
        )
        self.assertEqual(segments[0]["phase"], "sun")
        self.assertEqual(segments[-1]["phase"], "sun")

        aligned_config = orbit_config(
            mean_anomaly_deg=0.0, attitude_mode="fixed_eci")
        aligned = OrbitalSolarPowerModel(aligned_config).state_at(start)
        tilted = model.state_at(start)
        self.assertAlmostEqual(
            aligned["arrays"][0]["sun_cosine"], 1.0)
        self.assertAlmostEqual(
            tilted["arrays"][0]["sun_cosine"], 0.966, places=3)
        self.assertLess(
            tilted["arrays"][0]["dc_mpp_power_W"],
            aligned["arrays"][0]["dc_mpp_power_W"],
        )

    def test_missing_array_parameter_is_rejected(self):
        config = orbit_config()
        config["solar_arrays"][0].pop("area_m2")
        with self.assertRaisesRegex(UnitPowerModelError, "area_m2"):
            OrbitalSolarPowerModel(config)


class AdvancedForecastTests(unittest.TestCase):
    def test_advanced_example_and_schemas_are_valid(self):
        root = Path(__file__).resolve().parents[1]
        request = json.loads((
            root / "satellites" / "SCS-01-01" / "advanced_forecast"
            / "example_advanced_input.json"
        ).read_text(encoding="utf-8"))
        orbit = json.loads((
            root / "satellites" / "SCS-01-01" / "advanced_forecast"
            / "synthetic_orbit_solar.json"
        ).read_text(encoding="utf-8"))
        input_schema = json.loads((
            root / "schemas" / "advanced_forecast_input.schema.json"
        ).read_text(encoding="utf-8"))
        orbit_schema = json.loads((
            root / "schemas" / "orbit_solar_config.schema.json"
        ).read_text(encoding="utf-8"))
        output_schema = json.loads((
            root / "schemas" / "advanced_forecast_output.schema.json"
        ).read_text(encoding="utf-8"))
        validate(request, input_schema)
        validate(orbit, orbit_schema)
        _, summary, _ = forecast_future_energy(
            request,
            root / "satellites/SCS-01-01/power_model/unit_power_models.json",
            orbit,
            v_soc_curve=root / "satellites/SCS-01-01/config/v_soc_curve.json",
            design_params=root / "satellites/SCS-01-01/config/design_params.json",
        )
        validate(summary, output_schema)

    def test_cross_day_tasks_per_unit_curves_and_automatic_phase(self):
        curve = {
            "points": [[24.0, 0.2], [28.0, 0.7], [30.0, 1.0]],
        }
        design = {
            "battery_capacity_Ah": 100.0,
            "bus_nominal_V": 28.0,
            "eta_charge": 1.0,
            "eta_discharge": 1.0,
            "soc_floor": 0.05,
        }
        timeline, summary, provider = forecast_future_energy(
            advanced_request(),
            model_document(),
            orbit_config(mean_anomaly_deg=90.0),
            v_soc_curve=curve,
            design_params=design,
        )

        self.assertEqual(len(timeline), 30)
        self.assertTrue(timeline["t_start"].iloc[0].startswith("2026-01-01"))
        self.assertTrue(timeline["t_end"].iloc[-1].startswith("2026-01-02"))
        self.assertIn("unit_power_computer_W", timeline.columns)
        self.assertIn("unit_power_payload_W", timeline.columns)
        start_task = timeline.loc[
            timeline["t_start"] == "2026-01-01T23:55:00+08:00"].iloc[0]
        end_task = timeline.loc[
            timeline["t_start"] == "2026-01-02T00:05:00+08:00"].iloc[0]
        self.assertAlmostEqual(start_task["unit_power_computer_W"], 40.0)
        self.assertAlmostEqual(start_task["total_load_W"], 135.0)
        self.assertAlmostEqual(end_task["unit_power_computer_W"], 0.0)
        self.assertGreaterEqual(
            timeline["sun_illumination_fraction"].min(), 0.0)
        self.assertEqual(summary["schema_version"], "2.0-advanced")
        self.assertTrue(summary["input_contract"]["phase_segments_user_supplied"]
                        is False)
        self.assertGreaterEqual(
            summary["phase_summary"]["transition_count"], 2)
        self.assertGreaterEqual(
            summary["energy"]["solar_array_dc_mpp_kWh"], 0.0)
        self.assertIn("battery_charge_to_storage_kWh", summary["energy"])
        self.assertIn("battery_discharge_to_bus_kWh", summary["energy"])
        self.assertGreater(len(provider.last_phase_segments), 1)

    def test_missing_payload_current_power_fails_explicitly(self):
        request = advanced_request()
        request["current_state"]["task_unit_power_W"].pop("payload")
        with self.assertRaisesRegex(UnitPowerModelError, "payload|缺少"):
            forecast_future_energy(
                request,
                model_document(),
                orbit_config(mean_anomaly_deg=90.0),
                v_soc_curve={
                    "points": [[24.0, 0.2], [28.0, 0.7], [30.0, 1.0]]},
                design_params={
                    "battery_capacity_Ah": 100.0,
                    "bus_nominal_V": 28.0,
                    "eta_charge": 1.0,
                    "eta_discharge": 1.0,
                    "soc_floor": 0.05,
                },
            )

    def test_deterministic_forecast_and_offline_html(self):
        kwargs = {
            "v_soc_curve": {
                "points": [[24.0, 0.2], [28.0, 0.7], [30.0, 1.0]]},
            "design_params": {
                "battery_capacity_Ah": 100.0,
                "bus_nominal_V": 28.0,
                "eta_charge": 1.0,
                "eta_discharge": 1.0,
                "soc_floor": 0.05,
            },
        }
        first, first_summary, _ = forecast_future_energy(
            advanced_request(), model_document(),
            orbit_config(mean_anomaly_deg=90.0), **kwargs)
        second, second_summary, _ = forecast_future_energy(
            advanced_request(), model_document(),
            orbit_config(mean_anomaly_deg=90.0), **kwargs)
        pdt.assert_frame_equal(first, second)
        self.assertEqual(first_summary, second_summary)
        html_text = render_advanced_html(
            first, first_summary, satellite_id="TEST-SAT")
        self.assertGreaterEqual(html_text.count("<svg"), 4)
        self.assertNotIn("<script", html_text.lower())
        self.assertIn("光照相位转换", html_text)

        with tempfile.TemporaryDirectory() as directory:
            outputs = write_advanced_outputs(first, first_summary, directory)
            self.assertTrue(all(path.is_file() for path in outputs.values()))
            persisted = json.loads(
                outputs["summary_json"].read_text(encoding="utf-8"))
            self.assertEqual(persisted["schema_version"], "2.0-advanced")
            self.assertIn(
                str(outputs["timeline_csv"]),
                persisted["outputs"]["timeline_csv"])


class AdvancedBatteryLimitTests(unittest.TestCase):
    def base_request(self):
        return {
            "schema_version": "1.0",
            "satellite_id": "TEST-SAT",
            "current_state": {
                "time": "2026-01-01T10:00:00",
                "battery_soc": 0.95,
                "background_load_W": 100.0,
            },
            "prediction": {
                "start": "2026-01-01T10:00:00",
                "end": "2026-01-01T10:06:00",
                "step_seconds": 60,
                "solar_segments": [{
                    "start": "2026-01-01T10:00:00",
                    "end": "2026-01-01T10:06:00",
                    "power_W": 1000.0,
                }],
            },
            "tasks": [],
            "assumptions": {
                "battery_capacity_Ah": 1.0,
                "nominal_voltage_V": 10.0,
                "eta_charge": 1.0,
                "eta_discharge": 1.0,
                "soc_floor": 0.05,
            },
        }

    def test_ceiling_and_floor_are_enforced(self):
        models = model_document()
        ceiling_request = self.base_request()
        _, ceiling = predict_battery_state(models, ceiling_request)
        self.assertAlmostEqual(ceiling["target_end_state"]["soc"], 1.0)
        self.assertGreater(ceiling["limits"]["ceiling_limited_seconds"], 0.0)

        floor_request = copy.deepcopy(ceiling_request)
        floor_request["current_state"]["battery_soc"] = 0.06
        floor_request["prediction"]["solar_segments"][0]["power_W"] = 0.0
        _, floor = predict_battery_state(models, floor_request)
        self.assertAlmostEqual(floor["target_end_state"]["soc"], 0.05)
        self.assertGreater(floor["energy"]["unserved_energy_at_floor_kWh"], 0.0)
        self.assertEqual(floor["status"], "completed_with_shortfall")
        self.assertGreater(floor["limits"]["floor_limited_seconds"], 0.0)


if __name__ == "__main__":
    unittest.main()
