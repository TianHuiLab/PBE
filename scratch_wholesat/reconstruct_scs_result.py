#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reconstruct SCS-01-01 energy_v2_result.csv from scratch_wholesat/bus_minute.csv.

bus_minute.csv is long-format minute telemetry (t, param_code, avg, mn, mx,
state_text) for TMD009/016/017/018/019 + TMK5315 over the full training window.
We pivot it into the code-named wide frame EnergyBalanceEvaluator expects and
reuse the SAME evaluator s3_run uses, so phase/P_load/P_charge_est/SOC follow the
documented caliber. Battery-direction codes (TMH025/TMD074_b1) are absent; those
diagnostic columns are left NaN and are not needed for solar/replay/benchmark.
"""
import sys
from pathlib import Path
import numpy as np
import pandas as pd

RS = Path("/data/wuyangjun/PBE/ResearchSpace")
sys.path.insert(0, str(RS))
from energy_balancer import (EnergyBalanceEvaluator, _load_design,
                             _load_cols, _load_v_soc_table)

PROFILE = RS / "satellites/SCS-01-01"
BUS = Path("/data/wuyangjun/PBE/scratch_wholesat/bus_minute.csv")
OUT = PROFILE / "out" / "energy_v2_result.csv"

NUMERIC = ["TMD009", "TMD016", "TMD017", "TMD018", "TMD019"]
PHASE = "TMK5315"


def build_wide():
    d = pd.read_csv(BUS)
    d["t"] = pd.to_datetime(d["t"])
    if d["t"].dt.tz is None:
        d["t"] = d["t"].dt.tz_localize("Asia/Shanghai")
    else:
        d["t"] = d["t"].dt.tz_convert("Asia/Shanghai")
    d = d.sort_values("t")
    times = pd.DatetimeIndex(sorted(d["t"].unique()))
    wide = pd.DataFrame(index=times)
    for code in NUMERIC:
        sub = d[d["param_code"] == code].set_index("t")
        sub = sub[~sub.index.duplicated(keep="first")]
        wide[code] = pd.to_numeric(sub["avg"], errors="coerce").reindex(times)
        wide[f"{code}__mn"] = pd.to_numeric(sub["mn"], errors="coerce").reindex(times)
        wide[f"{code}__mx"] = pd.to_numeric(sub["mx"], errors="coerce").reindex(times)
    ph = d[d["param_code"] == PHASE].set_index("t")
    ph = ph[~ph.index.duplicated(keep="first")]
    wide[f"{PHASE}__state"] = ph["state_text"].reindex(times).astype("string")
    wide[f"{PHASE}__mn"] = pd.to_numeric(ph["mn"], errors="coerce").reindex(times)
    wide[f"{PHASE}__mx"] = pd.to_numeric(ph["mx"], errors="coerce").reindex(times)
    wide.index.name = "t"
    # Restrict to minutes where all numeric power codes exist (matches the
    # original data_power_minute.csv source_rows=21157); NaN-only minutes would
    # otherwise split sunlight episodes and distort the solar calibration.
    wide = wide.dropna(subset=NUMERIC)
    return wide


def main():
    wide = build_wide()
    print("wide rows:", len(wide), "range:", wide.index.min(), "->", wide.index.max())
    cols = _load_cols(PROFILE / "config")
    design = _load_design(PROFILE / "config")
    v_soc = _load_v_soc_table(PROFILE / "config")
    ev = EnergyBalanceEvaluator(design=design, cols=cols, v_soc_table=v_soc,
                                phase_code=PHASE,
                                phase_labels=("阳照区", "阴影区"),
                                battery_direction={})
    ev.load(wide)
    df, metrics, health, phase = ev.run_all()
    keep = ["V_bus", "V_bat", "I_solar", "I_bus", "P_solar", "P_shunt_diag",
            "I_load", "P_load", "P_excess", "SOC", "DoD", "SOC_observed",
            "phase", "phase_source", "phase_conflict", "P_charge", "P_disch"]
    keep = [c for c in keep if c in df.columns]
    result = df[keep].copy().rename(columns={"P_charge": "P_charge_est",
                                             "P_disch": "P_disch_est"})
    OUT.parent.mkdir(parents=True, exist_ok=True)
    result.to_csv(OUT, encoding="utf-8-sig")
    print("wrote", OUT, "rows", len(result), "cols", list(result.columns))
    print("phase counts:\n", result["phase"].value_counts())
    print("sun minutes:", int(result["phase"].isin(["日照", "sun"]).sum()))
    # sanity: P_load / P_charge_est non-negative finite on sun
    sun = result["phase"].isin(["日照", "sun"])
    print("P_load sun mean:", round(float(result.loc[sun, "P_load"].mean()), 3))
    print("P_charge_est sun mean:", round(float(result.loc[sun, "P_charge_est"].mean()), 3))


if __name__ == "__main__":
    main()