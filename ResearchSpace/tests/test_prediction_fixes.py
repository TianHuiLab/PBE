#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for the lead's core prediction-logic fixes (audit doc 25).

Covers: P0 shadow geometry (earth angular radius + penumbra illumination),
P1 solar phase-segment anchor contract, battery bookkeeping caliber (bus-side
unserved, accepted/curtailed solar), minimum_state same-source invariant,
_normalize_soc ambiguity guard, and V-SOC out-of-range warning.
"""
import json
import math
import unittest
from pathlib import Path

import numpy as np

from orbital_solar_power import OrbitalSolarPowerModel
from unit_power_model import (UnitPowerModelError, _normalize_soc,
                              predict_battery_state)
import advanced_energy_forecast as AEF

RS = Path(__file__).resolve().parent.parent
SYN_ORBIT = RS / "satellites/SCS-01-01/advanced_forecast/synthetic_orbit_solar.json"
ADV_REQ = RS / "satellites/SCS-01-01/advanced_forecast/example_advanced_input.json"
ADV_MODELS = RS / "satellites/SCS-01-01/power_model/unit_power_models.json"
PROFILE = RS / "satellites/SCS-01-01/config"


class ShadowGeometryTests(unittest.TestCase):
    def setUp(self):
        self.model = OrbitalSolarPowerModel(json.loads(SYN_ORBIT.read_text()))

    def test_earth_angular_radius_is_asin_not_small_angle(self):
        Re = self.model.shadow["earth_radius_m"]
        r = Re + 700e3
        pos = np.array([r, 0.0, 0.0])
        sun = np.array([1.0, 0.0, 0.0])  # full sun, separation irrelevant
        out = self.model.illumination(pos, sun, 1.496e11)
        expected = math.asin(Re / r)
        self.assertAlmostEqual(out["earth_angular_radius_rad"], expected, places=9)
        # the buggy asin(sin(Re/r)) == Re/r would give 0.901, not 1.122
        self.assertGreater(out["earth_angular_radius_rad"], Re / r + 0.1)

    def test_penumbra_illumination_decreases_into_shadow(self):
        Re = self.model.shadow["earth_radius_m"]
        r = Re + 700e3
        ea = math.asin(Re / r)
        sa = math.asin(self.model.shadow["sun_radius_m"] / 1.496e11)
        pos = np.array([r, 0.0, 0.0])
        fractions = []
        # scan separation from sun-side edge to umbra-side edge of penumbra
        for sep in np.linspace(ea + sa - 1e-4, ea - sa + 1e-4, 9):
            sun = np.array([-math.cos(sep), math.sin(sep), 0.0])
            out = self.model.illumination(pos, sun, 1.496e11)
            fractions.append(out["sun_illumination_fraction"])
        # deeper into shadow (smaller separation) must monotonically decrease
        self.assertTrue(all(a >= b - 1e-9 for a, b in zip(fractions, fractions[1:])),
                        f"penumbra fraction not monotonic decreasing: {fractions}")
        self.assertGreater(fractions[0], 0.9)   # near sun-side edge ~ full sun
        self.assertLess(fractions[-1], 0.1)     # near umbra-side edge ~ dark


class NormalizeSocTests(unittest.TestCase):
    def test_ambiguous_range_raises(self):
        for v in (1.02, 1.2, 1.5):
            with self.assertRaises(UnitPowerModelError):
                _normalize_soc(v)

    def test_fraction_and_percent(self):
        self.assertAlmostEqual(_normalize_soc(1.0), 1.0)
        self.assertAlmostEqual(_normalize_soc(0.5), 0.5)
        self.assertAlmostEqual(_normalize_soc(50), 0.5)
        self.assertAlmostEqual(_normalize_soc(100), 1.0)


def _battery_request(**assumptions):
    base = {
        "battery_capacity_Ah": 100.0, "nominal_voltage_V": 28.0,
        "eta_charge": 1.0, "eta_discharge": 1.0, "soc_floor": 0.05,
    }
    base.update(assumptions)
    models = {"schema_version": "1.0", "satellite_id": "TEST-SAT",
              "timezone": "Asia/Shanghai", "models": {}}
    request = {
        "schema_version": "1.0", "satellite_id": "TEST-SAT",
        "current_state": {"time": "2026-01-01T10:00:00", "battery_soc": 0.5,
                          "background_load_W": 200.0},
        "prediction": {"start": "2026-01-01T10:00:00",
                       "end": "2026-01-01T20:00:00", "step_seconds": 3600,
                       "solar_segments": [{"start": "2026-01-01T10:00:00",
                                           "end": "2026-01-01T20:00:00",
                                           "power_W": 0.0}]},
        "tasks": [], "assumptions": base,
    }
    return models, request


class BookkeepingCaliberTests(unittest.TestCase):
    def test_unserved_is_bus_side_with_efficiency(self):
        # 200 W load, 10 h, no solar -> deficit 2000 Wh bus-side. Storage available
        # above floor = (0.5-0.05)*2800 = 1260 Wh. eta_discharge=0.97.
        models, request = _battery_request(eta_discharge=0.97)
        _, summary = predict_battery_state(models, request)
        energy = summary["energy"]
        # bus-side unserved = deficit - accepted*eta_dis
        # accepted = 1260 Wh storage; bus served from battery = 1260*0.97 = 1222.2
        # unserved bus = 2000 - 1222.2 = 777.8 Wh = 0.7778 kWh
        self.assertAlmostEqual(energy["unserved_energy_at_floor_kWh"], 0.7778, places=3)
        # identity: load - bus_supply_capability == unserved (bus-side)
        self.assertGreater(energy["unserved_energy_at_floor_kWh"], 0.0)

    def test_curtailed_solar_when_ceiling_limited(self):
        # high solar, battery nearly full -> curtailment recorded, accepted<generated
        models, request = _battery_request(eta_charge=0.97)
        request["current_state"]["battery_soc"] = 0.999
        request["prediction"]["solar_segments"][0]["power_W"] = 1000.0
        request["current_state"]["background_load_W"] = 100.0
        _, summary = predict_battery_state(models, request)
        energy = summary["energy"]
        self.assertGreater(energy["solar_curtailed_kWh"], 0.0)
        self.assertAlmostEqual(
            energy["solar_to_bus_accepted_kWh"] + energy["solar_curtailed_kWh"],
            energy["solar_to_bus_kWh"], places=6)
        self.assertLess(energy["solar_to_bus_accepted_kWh"],
                        energy["solar_to_bus_kWh"])


class VSocRangeTests(unittest.TestCase):
    def test_out_of_range_voltage_warns(self):
        models, request = _battery_request()
        request["current_state"].pop("battery_soc")
        request["current_state"]["battery_voltage_V"] = 20.0  # below curve min
        curve = {"points": [[22.82, 0.10], [29.31, 1.00]]}
        _, summary = predict_battery_state(models, request, v_soc_curve=curve)
        self.assertTrue(any("超出 V-SOC 曲线定义域" in w for w in summary["warnings"]))


class PhaseAnchorContractTests(unittest.TestCase):
    def test_first_sun_segment_may_start_before_window(self):
        import pandas as pd
        from unit_power_model import _normalize_phase_segments
        start = pd.Timestamp("2026-01-01T10:00:00", tz="Asia/Shanghai")
        end = pd.Timestamp("2026-01-01T10:10:00", tz="Asia/Shanghai")
        segs = [{"start": "2026-01-01T09:30:00", "end": "2026-01-01T10:10:00",
                 "phase": "sun"}]
        out = _normalize_phase_segments({"phase_segments": segs}, start, end, "Asia/Shanghai")
        self.assertLess(out[0]["start"], start)
        self.assertEqual(out[0]["start"], start - pd.Timedelta(minutes=30))


class MinimumStateInvariantTests(unittest.TestCase):
    def test_advanced_minimum_available_matches_minimum_soc(self):
        timeline, summary, _ = AEF.forecast_future_energy(
            ADV_REQ, ADV_MODELS, SYN_ORBIT,
            v_soc_curve=PROFILE / "v_soc_curve.json",
            design_params=PROFILE / "design_params.json")
        ms = summary["minimum_state"]
        a = summary["assumptions"]
        expected_Ah = max(0.0, ms["soc"] - a["soc_floor"]) * a["battery_capacity_Ah"]
        self.assertAlmostEqual(ms["available_to_soc_floor_Ah"], expected_Ah, places=4)
        expected_kWh = max(0.0, ms["soc"] - a["soc_floor"]) * a["nominal_energy_kWh"]
        self.assertAlmostEqual(ms["available_to_soc_floor_nominal_kWh"], expected_kWh, places=5)


if __name__ == "__main__":
    unittest.main()