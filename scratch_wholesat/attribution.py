#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Attribute terminal SOC error to load-energy / solar-energy / residual.

Using per-minute predicted-vs-observed power, integrate the load and solar
energy errors over each core window and convert to SOC pp via rated energy
(65Ah*28V=1.82kWh). Residual = actual terminal SOC error - (load+solar) captures
V-SOC voltage quantization, charge/discharge efficiency and floor/ceiling.
Sign: load over-predict -> extra discharge -> negative SOC; solar over-predict
-> extra charge -> positive SOC.
"""
from pathlib import Path
import numpy as np
import pandas as pd

OUT = Path("/data/wuyangjun/PBE/ResearchSpace/satellites/SCS-01-01/replay_benchmark/v3-fixed")
st = pd.read_csv(OUT / "deviation_soc_per_minute.csv")
iv = pd.read_csv(OUT / "deviation_power_per_minute.csv")
CAP_KWH = 65 * 28 / 1000.0
iv["solar_err"] = (iv["predicted_solar_W"] - iv["observed_solar_W"]).fillna(0.0)
iv["load_err"] = iv["predicted_load_W"] - iv["observed_load_W"]

rows = []
for mode in ("forcing_replay", "planning_replay"):
    ivm = iv[iv["mode"] == mode]
    stm = st[(st["mode"] == mode) & (st["sample_kind"] == "state_end")]
    for cid, g in ivm.groupby("case_id"):
        load_e = float(g["load_err"].sum() * 60 / 3600 / 1000)
        solar_e = float(g["solar_err"].sum() * 60 / 3600 / 1000)
        soc_load = -load_e / CAP_KWH * 100
        soc_solar = solar_e / CAP_KWH * 100
        term = stm[stm["case_id"] == cid].sort_values("t")["soc_error_pp"].iloc[-1]
        meta_phase = g["phase_stratum"].iloc[0]; meta_load = g["load_stratum"].iloc[0]
        rows.append({"mode": mode, "case_id": cid, "phase": meta_phase, "load_stratum": meta_load,
                     "load_energy_err_kWh": load_e, "solar_energy_err_kWh": solar_e,
                     "soc_from_load_pp": soc_load, "soc_from_solar_pp": soc_solar,
                     "terminal_soc_err_pp": term,
                     "residual_pp": term - soc_load - soc_solar})
df = pd.DataFrame(rows)
df.to_csv(OUT / "soc_error_attribution.csv", index=False, encoding="utf-8-sig")

print("=== mean |contribution| to terminal SOC (pp), by mode ===")
for mode in ("forcing_replay", "planning_replay"):
    d = df[df["mode"] == mode]
    print(f"\n{mode}: n={len(d)}")
    for c in ("terminal_soc_err_pp", "soc_from_load_pp", "soc_from_solar_pp", "residual_pp"):
        print(f"  {c:24s} mean|.|={d[c].abs().mean():.3f}  mean(signed)={d[c].mean():+.3f}")
print("\n=== planning: worst 8 windows by |terminal SOC err| with breakdown ===")
p = df[df["mode"] == "planning_replay"].copy()
p["abs_term"] = p["terminal_soc_err_pp"].abs()
cols = ["case_id", "phase", "load_stratum", "terminal_soc_err_pp", "soc_from_load_pp", "soc_from_solar_pp", "residual_pp"]
print(p.sort_values("abs_term", ascending=False).head(8)[cols].round(3).to_string(index=False))
print("\n=== planning: mean |contribution| by phase ===")
print(p.groupby("phase")[["soc_from_load_pp", "soc_from_solar_pp", "residual_pp"]].apply(lambda x: x.abs().mean()).round(3).to_string())
print("\n=== load-energy error magnitude (planning) ===")
print(f"  mean|load_energy_err|={p['load_energy_err_kWh'].abs().mean()*1000:.2f} Wh, max={p['load_energy_err_kWh'].abs().max()*1000:.2f} Wh")
print(f"  mean|solar_energy_err|={p['solar_energy_err_kWh'].abs().mean()*1000:.2f} Wh, max={p['solar_energy_err_kWh'].abs().max()*1000:.2f} Wh")
print("\nwrote soc_error_attribution.csv")