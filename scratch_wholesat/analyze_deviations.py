#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Per-minute prediction-vs-telemetry deviation analysis on the full SCS test set.

Re-runs the 82 core windows (independent samples, ~covering all 813 test minutes)
in forcing/planning modes with the FIXED runtime + retrained solar, dumps the
per-minute predicted/observed SOC/solar/load series, and ranks the largest
deviations + stratifies by phase/load/date.
"""
import sys, json
from pathlib import Path
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rerun_scs_benchmark as H
import curve_benchmark as CB
import replay_advanced_forecast as RP

OUT = H.PROF / "replay_benchmark/v3-fixed"
MODES = ("forcing_replay", "planning_replay")


def build_profile(result, comp, models):
    solar = H._read_json(H.PROF / "power_model/solar_power_model_retrained_fix.json")
    return {
        "result": result, "components": comp,
        "unit_models": {"models": models}, "solar_model": solar,
        "curve": H._read_json(H.PROF / "config/v_soc_curve.json"),
        "design": H._read_json(H.PROF / "config/design_params.json"),
        "unit_path": H.PROF / "power_model/unit_power_holdout_models.json",
        "solar_path": H.PROF / "power_model/solar_power_model_retrained_fix.json",
        "result_path": H.PROF / "out/energy_v2_result.csv",
        "components_path": H.PROF / "out/energy_v2_components.csv",
        "curve_path": H.PROF / "config/v_soc_curve.json",
        "design_path": H.PROF / "config/design_params.json",
        "result_audit": {"duplicate_rows_seen": 0, "exact_duplicate_rows_removed": 0, "conflicting_duplicate_rows": 0},
        "components_audit": {"duplicate_rows_seen": 0, "exact_duplicate_rows_removed": 0, "conflicting_duplicate_rows": 0},
    }


def main():
    result = H.load_result()
    prelim = []
    for d in sorted((H.BENCH / "cases/core").iterdir()):
        if d.is_dir():
            meta = H._read_json(d / "metadata.json"); cs = H._read_json(d / "current_state.json")
            prelim.append((H.bj_naive(meta["window_start"]), cs))
    comp, models = H.build_components(result, prelim)
    cases, _ = H.load_cases(result, comp)
    cases = [c for c in cases if c["split"] == "core_nonoverlap"]
    profile = build_profile(result, comp, models)
    state_rows, interval_rows = [], []
    for c in cases:
        lp = CB._local_case_profile(profile, c)
        for mode in MODES:
            run = RP._run_case_prediction(lp, c, mode)
            series, audit = RP.build_replay_series(lp, c, mode, run)
            series = CB.augment_operational_curves(series, soc_floor=float(lp["design"]["soc_floor"]))
            meta = c["metadata"]
            for r in series.itertuples():
                base = {"case_id": c["case_id"], "mode": mode, "date": meta["date"],
                        "phase_stratum": meta["phase"], "load_stratum": meta["load_stratum"],
                        "task_stratum": meta["task_stratum"], "horizon": meta["horizon_minutes"],
                        "t": str(r.t_start), "sample_kind": r.sample_kind,
                        "phase_observed": r.phase_observed}
                if r.sample_kind in ("initial", "state_end"):
                    state_rows.append({**base,
                        "predicted_soc_pct": r.predicted_soc * 100 if r.predicted_soc is not None else None,
                        "observed_soc_pct": r.observed_soc * 100 if r.observed_soc is not None else None,
                        "soc_error_pp": r.signed_error_soc * 100 if r.signed_error_soc is not None else None})
                elif r.sample_kind == "interval":
                    interval_rows.append({**base,
                        "predicted_solar_W": r.predicted_solar_power_W,
                        "observed_solar_W": r.observed_solar_power_W,
                        "predicted_load_W": r.predicted_total_load_W,
                        "observed_load_W": r.observed_total_load_W,
                        "solar_applicable": r.solar_comparison_applicable})
    st = pd.DataFrame(state_rows); iv = pd.DataFrame(interval_rows)
    st.to_csv(OUT / "deviation_soc_per_minute.csv", index=False, encoding="utf-8-sig")
    iv.to_csv(OUT / "deviation_power_per_minute.csv", index=False, encoding="utf-8-sig")
    st["abs_soc"] = st["soc_error_pp"].abs()
    iv["solar_err"] = iv["predicted_solar_W"] - iv["observed_solar_W"]
    iv["load_err"] = iv["predicted_load_W"] - iv["observed_load_W"]
    iv["abs_solar"] = iv["solar_err"].abs(); iv["abs_load"] = iv["load_err"].abs()

    print("=== state points:", len(st), " interval steps:", len(iv))
    for mode in MODES:
        s = st[st["mode"] == mode]
        print(f"\n##### {mode} SOC |error| top 12 (pp) #####")
        top = s.sort_values("abs_soc", ascending=False).head(12)
        print(top[["t", "case_id", "phase_observed", "predicted_soc_pct", "observed_soc_pct", "soc_error_pp", "load_stratum"]].to_string(index=False))
        print(f"  SOC |err| mean={s['abs_soc'].mean():.3f} p95={s['abs_soc'].quantile(.95):.3f} max={s['abs_soc'].max():.3f}")
    # planning solar deviations (sun applicable)
    p = iv[(iv["mode"] == "planning_replay") & (iv["solar_applicable"] == True)]
    print(f"\n##### planning SOLAR |error| top 12 (W), sun-applicable n={len(p)} #####")
    print(p.sort_values("abs_solar", ascending=False).head(12)[["t", "case_id", "predicted_solar_W", "observed_solar_W", "solar_err", "phase_stratum"]].to_string(index=False))
    print(f"  solar |err| mean={p['abs_solar'].mean():.2f} p95={p['abs_solar'].quantile(.95):.2f} max={p['abs_solar'].max():.2f}")
    # load deviations (both modes same load prediction)
    f = iv[iv["mode"] == "forcing_replay"]
    print(f"\n##### LOAD |error| top 12 (W) #####")
    print(f.sort_values("abs_load", ascending=False).head(12)[["t", "case_id", "predicted_load_W", "observed_load_W", "load_err", "load_stratum", "task_stratum"]].to_string(index=False))
    print(f"  load |err| mean={f['abs_load'].mean():.2f} p95={f['abs_load'].quantile(.95):.2f} max={f['abs_load'].max():.2f}")
    # stratification of SOC error (planning)
    print("\n##### planning SOC |err| mean by phase / load / date(top8) #####")
    sp = st[st["mode"] == "planning_replay"]
    print("by phase:\n", sp.groupby("phase_stratum")["abs_soc"].agg(["mean", "max", "count"]).round(3).to_string())
    print("by load:\n", sp.groupby("load_stratum")["abs_soc"].agg(["mean", "max", "count"]).round(3).to_string())
    bd = sp.groupby("date")["abs_soc"].mean().sort_values(ascending=False).head(8)
    print("worst dates:\n", bd.round(3).to_string())
    print("\nwrote deviation_soc_per_minute.csv / deviation_power_per_minute.csv")


if __name__ == "__main__":
    main()