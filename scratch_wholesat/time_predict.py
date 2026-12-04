#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Time a 10-minute prediction across the three runtime paths."""
import sys, time, json, copy, statistics
from pathlib import Path
import pandas as pd
RS = Path("/data/wuyangjun/PBE/ResearchSpace")
sys.path.insert(0, str(RS))
import advanced_energy_forecast as AEF
from unit_power_model import forecast_from_plan, predict_battery_state, CurrentPowerSnapshot, _parse_time
from solar_power_provider import PolynomialSolarPowerProvider

PROF = RS / "satellites/SCS-01-01"
CURVE = PROF / "config/v_soc_curve.json"
DESIGN = PROF / "config/design_params.json"
MODELS = PROF / "power_model/unit_power_holdout_models.json"
SOLAR = PROF / "power_model/solar_power_model_retrained_fix.json"
ORBIT = PROF / "advanced_forecast/synthetic_orbit_solar.json"


def timeit(fn, n=30):
    ts = []
    for _ in range(n):
        t0 = time.perf_counter(); fn(); ts.append((time.perf_counter() - t0) * 1000)
    return f"mean={statistics.mean(ts):.2f}ms median={statistics.median(ts):.2f}ms min={min(ts):.2f} max={max(ts):.2f} (n={n})"


# ---- 1. advanced (orbital geometry) 10-min ----
adv_req = json.loads((PROF / "advanced_forecast/example_advanced_input.json").read_text())
start = _parse_time(adv_req["time"], "Asia/Shanghai")
adv_req["prediction"]["end"] = (start + pd.Timedelta(minutes=10)).isoformat()
adv_req["prediction"]["step_seconds"] = 60
adv_req["prediction"]["tasks"] = []  # isolate orbital-geometry cost (tasks add negligible)
def run_adv():
    AEF.forecast_future_energy(adv_req, MODELS, ORBIT, v_soc_curve=CURVE, design_params=DESIGN)
print("advanced(轨道几何,10min,60s步):", timeit(run_adv, 20))

# ---- 2. simplified forecast_from_plan (polynomial solar) 10-min ----
case = PROF / "replay_benchmark/v1/cases/core/CORE-S001"
inp = json.loads((case / "input.json").read_text())
cs = json.loads((case / "current_state.json").read_text())
inp["prediction"]["end"] = (start + pd.Timedelta(minutes=10)).isoformat() if False else inp["prediction"]["end"]
# build a 10-min sun request
t0 = _parse_time(inp["time"], "Asia/Shanghai")
req = {"time": inp["time"], "timezone": "Asia/Shanghai",
       "prediction": {"end": (t0 + pd.Timedelta(minutes=10)).isoformat(), "step_seconds": 60,
                      "phase_segments": [{"start": inp["time"], "end": (t0 + pd.Timedelta(minutes=10)).isoformat(), "phase": "sun"}],
                      "tasks": inp["prediction"]["tasks"]},
       "assumptions": {}}
snap = CurrentPowerSnapshot(time=t0, battery_voltage_V=cs["battery_voltage_V"],
    bus_voltage_V=cs["bus_voltage_V"], total_load_W=cs["total_load_W"], phase="sun",
    unit_power_W=cs["task_unit_power_W"], missing_unit_power_W={}, provenance={},
    battery_soc=cs.get("battery_soc"))
class SP:
    def snapshot(self, timestamp, unit_ids): return snap
solar_model = json.loads(SOLAR.read_text())
def run_simplified():
    forecast_from_plan(req, MODELS, SP(), v_soc_curve=CURVE, design_params=DESIGN,
                       solar_provider=PolynomialSolarPowerProvider(solar_model))
print("simplified(多项式太阳,10min):", timeit(run_simplified, 50))

# ---- 3. pure battery bookkeeping (predict_battery_state) 10-min ----
breq = {"schema_version": "1.0", "satellite_id": "SCS-01-01",
        "current_state": {"time": inp["time"], "battery_soc": cs.get("battery_soc", 0.8), "background_load_W": cs["background_load_W"]},
        "prediction": {"start": inp["time"], "end": (t0 + pd.Timedelta(minutes=10)).isoformat(), "step_seconds": 60,
                       "solar_segments": [{"start": inp["time"], "end": (t0 + pd.Timedelta(minutes=10)).isoformat(), "power_W": 400.0}]},
        "tasks": [], "assumptions": {}}
models_doc = json.loads(MODELS.read_text())
def run_bookkeeping():
    predict_battery_state(models_doc, breq, v_soc_curve=CURVE, design_params=DESIGN)
print("pure bookkeeping(纯电池簿记,10min):", timeit(run_bookkeeping, 50))

# ---- orbital scan resolution sensitivity ----
orb = json.loads(ORBIT.read_text())
print("shadow.transition_scan_seconds =", orb.get("shadow", {}).get("transition_scan_seconds"))