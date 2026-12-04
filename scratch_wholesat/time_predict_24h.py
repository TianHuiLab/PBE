#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Time a 24-hour prediction across the three runtime paths (60s step)."""
import sys, time, json, statistics
from pathlib import Path
import pandas as pd
RS = Path("/data/wuyangjun/PBE/ResearchSpace")
sys.path.insert(0, str(RS))
import advanced_energy_forecast as AEF
from unit_power_model import forecast_from_plan, predict_battery_state, CurrentPowerSnapshot, _parse_time
from solar_power_provider import PolynomialSolarPowerProvider

PROF = RS / "satellites/SCS-01-01"
CURVE = PROF / "config/v_soc_curve.json"; DESIGN = PROF / "config/design_params.json"
MODELS = PROF / "power_model/unit_power_holdout_models.json"
SOLAR = PROF / "power_model/solar_power_model_retrained_fix.json"
ORBIT = PROF / "advanced_forecast/synthetic_orbit_solar.json"
MINUTES = 1440


def timeit(fn, n):
    ts = []
    for _ in range(n):
        t0 = time.perf_counter(); fn(); ts.append((time.perf_counter() - t0) * 1000)
    return f"mean={statistics.mean(ts)/1000:.3f}s median={statistics.median(ts)/1000:.3f}s min={min(ts)/1000:.3f}s max={max(ts)/1000:.3f}s (n={n})"


adv_req = json.loads((PROF / "advanced_forecast/example_advanced_input.json").read_text())
start = _parse_time(adv_req["time"], "Asia/Shanghai")
end_iso = (start + pd.Timedelta(minutes=MINUTES)).isoformat()
adv_req["prediction"]["end"] = end_iso
adv_req["prediction"]["step_seconds"] = 60
adv_req["prediction"]["tasks"] = []
def run_adv():
    AEF.forecast_future_energy(adv_req, MODELS, ORBIT, v_soc_curve=CURVE, design_params=DESIGN)
print("advanced(轨道几何,24h,60s步):", timeit(run_adv, 3), flush=True)

req = {"time": adv_req["time"], "timezone": "Asia/Shanghai",
       "prediction": {"end": end_iso, "step_seconds": 60,
                      "phase_segments": [{"start": adv_req["time"], "end": end_iso, "phase": "sun"}],
                      "tasks": []}, "assumptions": {}}
cs = json.loads((PROF / "replay_benchmark/v1/cases/core/CORE-S001/current_state.json").read_text())
snap = CurrentPowerSnapshot(time=start, battery_voltage_V=cs["battery_voltage_V"],
    bus_voltage_V=cs["bus_voltage_V"], total_load_W=cs["total_load_W"], phase="sun",
    unit_power_W={}, missing_unit_power_W={}, provenance={}, battery_soc=cs.get("battery_soc"))
class SP:
    def snapshot(self, t, u): return snap
solar_model = json.loads(SOLAR.read_text())
def run_simplified():
    forecast_from_plan(req, MODELS, SP(), v_soc_curve=CURVE, design_params=DESIGN,
                       solar_provider=PolynomialSolarPowerProvider(solar_model))
print("simplified(多项式太阳,24h):", timeit(run_simplified, 5), flush=True)

breq = {"schema_version": "1.0", "satellite_id": "SCS-01-01",
        "current_state": {"time": adv_req["time"], "battery_soc": 0.8, "background_load_W": 200.0},
        "prediction": {"start": adv_req["time"], "end": end_iso, "step_seconds": 60,
                       "solar_segments": [{"start": adv_req["time"], "end": end_iso, "power_W": 400.0}]},
        "tasks": [], "assumptions": {}}
models_doc = json.loads(MODELS.read_text())
def run_bk():
    predict_battery_state(models_doc, breq, v_soc_curve=CURVE, design_params=DESIGN)
print("pure bookkeeping(纯簿记,24h):", timeit(run_bk, 5), flush=True)