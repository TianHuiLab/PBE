#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Re-predict the frozen SCS-01-01 curve-benchmark cases with the FIXED runtime.

Raw per-unit telemetry (energy_v2_components.csv) is unavailable on this host, so
we cannot rebuild cases from scratch. Instead we reuse the FROZEN case artifacts
(input/current_state/task_plan/metadata/label) + the reconstructed bus-level
energy_v2_result.csv, and call the real (fixed) evaluate_cases pipeline.

A synthetic components frame carries the frozen per-unit snapshot powers at each
case start minute (so _SCSSnapshotProvider works); other minutes are NaN, so
per-unit NRMSE is reported unavailable while headline SOC/solar/load metrics are
computed exactly as the benchmark does.

Planning-mode solar anchor fix: the first sun phase segment's start is extended
back to the TRUE continuous sunlight episode start (matching the training
elapsed reset), instead of the prediction window start.
"""
import sys, json, copy
from pathlib import Path
import numpy as np
import pandas as pd

RS = Path("/data/wuyangjun/PBE/ResearchSpace")
sys.path.insert(0, str(RS))
import curve_benchmark as CB
import replay_advanced_forecast as RP
from unit_power_model import _read_json

PROF = RS / "satellites/SCS-01-01"
BENCH = PROF / "replay_benchmark/v1"
OUT = PROF / "replay_benchmark/v3-fixed"
MODES = ("forcing_replay", "planning_replay")


def bj_naive(x):
    t = pd.Timestamp(x)
    if t.tzinfo is None:
        t = t.tz_localize("Asia/Shanghai")
    return t.tz_convert("Asia/Shanghai").tz_localize(None)


def load_result():
    r = pd.read_csv(PROF / "out/energy_v2_result.csv", parse_dates=["t"])
    r["t"] = r["t"].map(bj_naive)
    return r.sort_values("t").reset_index(drop=True)


def sun_episode_start(result, start):
    ph = result["phase"].isin(["日照", "sun"]).to_numpy()
    idx = result.index
    pos = idx.get_loc(start)
    if not ph[pos]:
        return start
    j = pos
    times = idx.to_series()
    while j > 0 and ph[j] and (times.iloc[j] - times.iloc[j-1]).total_seconds() <= 300:
        j -= 1
    return times.iloc[j]


def anchor_fix(request, result, start):
    req = copy.deepcopy(request)
    segs = req["prediction"].get("phase_segments") or []
    if segs and str(segs[0].get("phase")).lower() in ("sun", "日照", "阳照", "阳照区"):
        ep = sun_episode_start(result, start)
        if ep < start:
            segs[0]["start"] = ep.isoformat()
            req["prediction"]["_anchor_extended_minutes"] = int((start - ep).total_seconds() / 60)
    return req


def build_components(result, cases_cs):
    models = _read_json(PROF / "power_model/unit_power_holdout_models.json")["models"]
    cols = sorted({m["source"]["power_column"] for m in models.values()
                   if m.get("source", {}).get("power_column")})
    comp = pd.DataFrame(np.nan, index=result["t"].to_numpy(), columns=cols)
    comp.index.name = "t"
    col_of = {u: m["source"]["power_column"] for u, m in models.items()
              if m.get("source", {}).get("power_column")}
    for start, cs in cases_cs:
        if start not in comp.index:
            continue
        for u, p in (cs.get("task_unit_power_W") or {}).items():
            if u in col_of:
                comp.loc[start, col_of[u]] = float(p)
    return comp.reset_index(), models


def load_cases(result, comp):
    profile_design = _read_json(PROF / "config/design_params.json")
    cases = []
    cs_pairs = []
    for split, sub in (("core_nonoverlap", "core"), ("sliding_stress", "sliding")):
        cdir = BENCH / "cases" / sub
        for d in sorted(cdir.iterdir()):
            if not d.is_dir():
                continue
            meta = _read_json(d / "metadata.json")
            inp = _read_json(d / "input.json")
            cs = _read_json(d / "current_state.json")
            tp = _read_json(d / "task_plan.json")
            lab = _read_json(d / "label.json")
            start = bj_naive(meta["window_start"]); end = bj_naive(meta["window_end"])
            cs_pairs.append((start, cs))
            rw = result.loc[(result["t"] >= start) & (result["t"] <= end)].copy().reset_index(drop=True)
            cw = comp.loc[(comp["t"] >= start) & (comp["t"] <= end)].copy().reset_index(drop=True)
            obs = pd.DataFrame({
                "t": rw["t"].map(lambda v: pd.Timestamp(v).tz_localize("Asia/Shanghai").isoformat()),
                "soc_pct": rw["SOC"].astype(float),
                "solar_proxy_W": [RP._actual_solar_power(r) for r in rw.itertuples()],
                "load_W": rw["P_load"].astype(float),
            })
            req = anchor_fix(inp, result.set_index("t"), start)
            req["time"] = pd.Timestamp(start).tz_localize("Asia/Shanghai").isoformat()
            req["prediction"]["end"] = pd.Timestamp(end).tz_localize("Asia/Shanghai").isoformat()
            # Recompute label energies from the reconstructed result so forcing
            # solar-energy error is exactly 0 (isolates code fixes from the
            # ~0.5% bus_minute aggregation difference vs the original fetch).
            lab = copy.deepcopy(lab)
            sv = obs["solar_proxy_W"].to_numpy(dtype=float)
            lv = obs["load_W"].to_numpy(dtype=float)
            phase = meta["phase"]
            lab["observed"]["solar_energy_kWh"] = (
                float(((sv[:-1] + sv[1:]) / 2).sum() / 60.0 / 1000.0)
                if phase == "sun" else None)
            lab["observed"]["load_energy_kWh"] = float(
                ((lv[:-1] + lv[1:]) / 2).sum() / 60.0 / 1000.0)
            end_soc = float(obs["soc_pct"].iloc[-1]) / 100.0
            min_soc = float(obs["soc_pct"].min()) / 100.0
            cap = float(profile_design["battery_capacity_Ah"])
            nom = float(profile_design["bus_nominal_V"])
            lab["observed"]["terminal_soc_pct"] = end_soc * 100.0
            lab["observed"]["minimum_soc_pct"] = min_soc * 100.0
            lab["observed"]["remaining_Ah"] = end_soc * cap
            lab["observed"]["remaining_energy_nominal_kWh"] = end_soc * cap * nom / 1000.0
            lab["observed"]["available_to_floor_Ah"] = max(
                0.0, end_soc - float(profile_design["soc_floor"])) * cap
            cases.append({
                "split": split, "case_id": meta["case_id"], "segment_id": meta["segment_id"],
                "start": start, "end": end, "horizon_minutes": meta["horizon_minutes"],
                "request": req, "current_state": cs,
                "task_plan": {"task_origin": tp.get("task_origin", "retrospective_reconstructed_plan"),
                              "unit_plan": tp.get("unit_plan", {}), "tasks": tp.get("tasks", [])},
                "label": lab, "metadata": meta, "observed_soc": obs,
                "observed_audit": {"duplicate_rows_seen": 0, "exact_duplicate_rows_removed": 0,
                                   "conflicting_duplicate_rows": 0},
                "unit_ids": sorted(tp.get("unit_plan", {})),
                "result_context": rw, "components_context": cw,
            })
    return cases, cs_pairs


def main():
    result = load_result()
    # first pass: collect current states to build components
    prelim = []
    for sub in ("core", "sliding"):
        for d in sorted((BENCH / "cases" / sub).iterdir()):
            if d.is_dir():
                meta = _read_json(d / "metadata.json")
                cs = _read_json(d / "current_state.json")
                prelim.append((bj_naive(meta["window_start"]), cs))
    comp, models = build_components(result, prelim)
    cases, _ = load_cases(result, comp)
    import os
    if os.environ.get("SMOKE"):
        n = int(os.environ["SMOKE"])
        cases = [c for c in cases if c["split"] == "core_nonoverlap"][:n]
    print("cases:", len(cases), "core:", sum(c["split"] == "core_nonoverlap" for c in cases),
          "sliding:", sum(c["split"] == "sliding_stress" for c in cases))
    solar = _read_json(PROF / "power_model/solar_power_model_retrained_fix.json")
    profile = {
        "result": result, "components": comp,
        "unit_models": {"models": models}, "solar_model": solar,
        "curve": _read_json(PROF / "config/v_soc_curve.json"),
        "design": _read_json(PROF / "config/design_params.json"),
        "unit_path": PROF / "power_model/unit_power_holdout_models.json",
        "solar_path": PROF / "power_model/solar_power_model_retrained_fix.json",
        "result_path": PROF / "out/energy_v2_result.csv",
        "components_path": PROF / "out/energy_v2_components.csv",
        "curve_path": PROF / "config/v_soc_curve.json",
        "design_path": PROF / "config/design_params.json",
        "result_audit": {"duplicate_rows_seen": 0, "exact_duplicate_rows_removed": 0, "conflicting_duplicate_rows": 0},
        "components_audit": {"duplicate_rows_seen": 0, "exact_duplicate_rows_removed": 0, "conflicting_duplicate_rows": 0},
    }
    metrics, series_cache, failures = CB.evaluate_cases(profile, cases, MODES, progress=True)
    print("metric rows:", len(metrics), "failures:", len(failures))
    if failures:
        print("FIRST FAILURES:", json.dumps(failures[:5], ensure_ascii=False))
    OUT.mkdir(parents=True, exist_ok=True)
    metrics.to_csv(OUT / "benchmark_metrics_windows.csv", index=False, encoding="utf-8-sig")
    agg = {}
    for mode in MODES:
        agg[mode] = {
            "core": CB._core_mode_aggregate(metrics, mode, seed=20261203, samples=2000),
            "sliding": CB._distribution_summary(metrics, mode),
        }
    (OUT / "benchmark_metrics_aggregate.json").write_text(
        json.dumps(agg, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    (OUT / "benchmark_failures.json").write_text(
        json.dumps(failures, ensure_ascii=False, indent=2), encoding="utf-8")
    # headline print
    for mode in MODES:
        m = agg[mode]["core"]["metrics"]
        print(f"=== {mode} CORE date-equal ===")
        for k in ("soc_curve_mae_pp", "soc_curve_rmse_pp", "soc_curve_nrmse_pct",
                  "terminal_soc_abs_error_pp", "minimum_soc_abs_error_pp",
                  "solar_power_nrmse_pct", "load_power_nrmse_pct",
                  "solar_energy_abs_relative_error_pct", "load_energy_abs_relative_error_pct"):
            if k in m:
                print(f"  {k}: {m[k]}")
    print("wrote", OUT)


if __name__ == "__main__":
    main()