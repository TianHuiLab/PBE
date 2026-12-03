#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Compare published v1/v2 benchmark aggregates vs the fixed re-run (v3-fixed)."""
import json
from pathlib import Path

PROF = Path("/data/wuyangjun/PBE/ResearchSpace/satellites/SCS-01-01")
V1 = PROF / "replay_benchmark/v1/benchmark_metrics_aggregate.json"
V2 = PROF / "replay_benchmark/v2-socfloor40/benchmark_metrics_aggregate.json"
V3 = PROF / "replay_benchmark/v3-fixed/benchmark_metrics_aggregate.json"

HEAD = ["soc_curve_mae_pp", "soc_curve_rmse_pp", "soc_curve_nrmse_pct",
        "terminal_soc_abs_error_pp", "minimum_soc_abs_error_pp",
        "solar_power_nrmse_pct", "load_power_nrmse_pct",
        "solar_energy_abs_relative_error_pct", "load_energy_abs_relative_error_pct"]


def g(d, *ks):
    for k in ks:
        d = d.get(k, {}) if isinstance(d, dict) else {}
    return d


def main():
    v1 = json.loads(V1.read_text())
    v3 = json.loads(V3.read_text())
    v2 = json.loads(V2.read_text()) if V2.exists() else None
    rows = []
    for mode in ("forcing_replay", "planning_replay"):
        old = g(v1, "core_nonoverlap", mode, "metrics")
        new = g(v3, mode, "core", "metrics")
        for m in HEAD:
            o, n = old.get(m), new.get(m)
            delta = (n - o) if isinstance(o, (int, float)) and isinstance(n, (int, float)) else None
            rows.append((mode, m, o, n, delta))
    print("| mode | metric | published v1 | fixed v3 | Δ |")
    print("|---|---|---:|---:|---:|")
    for mode, m, o, n, d in rows:
        fo = f"{o:.4f}" if isinstance(o, (int, float)) else "—"
        fn = f"{n:.4f}" if isinstance(n, (int, float)) else "—"
        fd = f"{d:+.4f}" if isinstance(d, (int, float)) else "—"
        print(f"| {mode.split('_')[0]} | {m} | {fo} | {fn} | {fd} |")
    # operational solar array metrics from v2 vs v3 (if present)
    print("\n# operational (v2-socfloor40 vs v3) solar_array_available_power_nrmse_pct")
    for mode in ("forcing_replay", "planning_replay"):
        o = g(v2, "core_nonoverlap", mode, "metrics").get("solar_array_available_power_nrmse_pct") if v2 else None
        n = g(v3, mode, "core", "metrics").get("solar_array_available_power_nrmse_pct")
        print(mode, "v2=", o, "v3=", n)
    out = {"comparison": [
        {"mode": mo, "metric": m, "published_v1": o, "fixed_v3": n, "delta": d}
        for mo, m, o, n, d in rows]}
    (PROF / "replay_benchmark/v3-fixed/comparison_vs_published.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print("\nwrote comparison_vs_published.json")


if __name__ == "__main__":
    main()