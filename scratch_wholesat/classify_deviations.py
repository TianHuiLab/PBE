# -*- coding: utf-8 -*-
"""甄别77个大偏移段：真实负载变化(应建模) vs 遥测野值(应过滤) vs 测点问题。
利用 bus_minute.csv 的分钟内原始采样统计(count/avg/mn/mx/sd)做野值指纹。"""
import numpy as np
import pandas as pd
from pathlib import Path

OUT = Path("/data/wuyangjun/PBE/scratch_wholesat")
r = pd.read_csv(OUT / "wholesat_per_minute.csv", index_col=0, parse_dates=True)
bl = pd.read_csv(OUT / "bus_minute.csv")
bl["t"] = pd.to_datetime(bl["t"]).dt.tz_localize("Asia/Shanghai")
# TMD018 / TMD016 分钟内统计
def stats(code):
    d = bl[bl.param_code == code].set_index("t")
    return d[["count", "avg", "mn", "mx", "sd"]].add_prefix(code + "_")
s18 = stats("TMD018"); s16 = stats("TMD016")
r = r.join(s18, how="left").join(s16, how="left")
r["I_cv"] = r["TMD018_sd"] / r["TMD018_avg"].replace(0, np.nan)      # 分钟内电流变异系数
r["I_mx_ratio"] = r["TMD018_mx"] / r["TMD018_avg"].replace(0, np.nan) # 峰值/均值
r["V_range"] = r["TMD016_mx"] - r["TMD016_mn"]
# 缺测断档后首分钟标记
gap = r.index.to_series().diff().dt.total_seconds() / 60
r["first_after_gap"] = gap > 5

# 野值指纹：分钟内电流高度离散(cv>0.5) 或 峰值远超均值(>2x) 或 采样数极少
r["spike_suspect"] = (r["I_cv"] > 0.5) | (r["I_mx_ratio"] > 2.0) | (r["TMD018_count"] <= 2)

ep = pd.read_csv(OUT / "wholesat_big_err_episodes.csv", parse_dates=["start", "end"])
rows = []
for _, e in ep.iterrows():
    sub = r.loc[e["start"]:e["end"]]
    n = len(sub)
    # 形态：段内母线是否持续在新水平(step) vs 孤立尖峰(spike)
    bus = sub["obs_bus_W"]
    bg = sub["bg_true_vis_W"]
    rows.append({
        "start": e["start"], "end": e["end"], "n": n,
        "mean_err": e["mean_err_W"], "dominant": e["dominant"],
        "bus_mean": bus.mean(), "bus_std": bus.std(),
        "bg_mean": bg.mean(), "bg_std": bg.std(),
        "I_cv_max": sub["I_cv"].max(), "I_mx_ratio_max": sub["I_mx_ratio"].max(),
        "n_spike_suspect": int(sub["spike_suspect"].sum()),
        "n_first_after_gap": int(sub["first_after_gap"].sum()),
        "V_range_max": sub["V_range"].max(),
        "I_count_min": sub["TMD018_count"].min(),
    })
d = pd.DataFrame(rows)
d.to_csv(OUT / "deviation_episodes_classified.csv", index=False)

print("=== 77段总体 ===")
print("背景主导:", (d.dominant == "背景").sum(), " 单机主导:", (d.dominant == "单机").sum())
print("\n=== 含野值指纹分钟(spike_suspect)的段 ===")
print("含≥1个野值嫌疑分钟的段:", (d.n_spike_suspect > 0).sum(), "/", len(d))
print("段内全部为野值嫌疑:", (d.n_spike_suspect == d.n).sum())
print("\n=== 按形态粗分 ===")
# 孤立尖峰段：n<=2 且 含野值指纹
iso = d[(d.n <= 2) & (d.n_spike_suspect > 0)]
# 持续台阶段：n>=3 且 无野值指纹（母线稳定在新水平）
step = d[(d.n >= 3) & (d.n_spike_suspect == 0)]
mixed = d[~d.index.isin(iso.index) & ~d.index.isin(step.index)]
print(f"孤立尖峰(≤2分钟+野值指纹): {len(iso)} 段")
print(f"持续台阶(≥3分钟+无野值指纹): {len(step)} 段")
print(f"其它/混合: {len(mixed)} 段")
print("\n=== 持续台阶段(疑似真实负载变化)明细 ===")
print(step[["start", "n", "mean_err", "bus_mean", "bg_mean", "bg_std", "I_cv_max"]].round(2).to_string(index=False))
print("\n=== 孤立尖峰段(疑似遥测野值)明细 ===")
print(iso[["start", "n", "mean_err", "bus_mean", "I_cv_max", "I_mx_ratio_max", "n_first_after_gap"]].round(2).to_string(index=False))
print("\n=== 混合段明细 ===")
print(mixed[["start", "n", "mean_err", "bus_mean", "n_spike_suspect", "I_cv_max", "bg_std"]].round(2).to_string(index=False))

# 全813分钟野值指纹分布
print("\n=== 全813分钟野值指纹 ===")
print("spike_suspect分钟:", int(r.spike_suspect.sum()))
print("其中|err_V_t0|>20的:", int((r.spike_suspect & (r.err_V_t0_W.abs() > 20)).sum()))
print("I_cv分布:", r.I_cv.describe(percentiles=[.5, .9, .95, .99]).round(3).to_dict())