# -*- coding: utf-8 -*-
"""SCS-01-01 智算机-智加 NX1 供电 vs 耗电（设计功耗）历史数据核对。

数据源：/data/wangcong/PBE_data/SCS-01-01/unit_training/units/compute_nx1_{f,g}/{train,eval}.csv
口径：分钟功率代理 = 同分钟母线电压 TMD016 均值 × 支路电流均值（F=TMD025, G=TMD028）。
设计对照：表 5-32 智算机-智加 NX1 两种模式 93.5 W（高性能）/ 49 W（常规），同台不叠加。
"""
import json
import numpy as np
import pandas as pd

BASE = "/data/wangcong/PBE_data/SCS-01-01/unit_training/units"
OUT = "/data/wuyangjun/PBE/scratch_nx1"
DESIGN_NORMAL_W = 49.0
DESIGN_HIGH_W = 93.5

def load(unit):
    parts = []
    for name in ("train.csv", "eval.csv"):
        df = pd.read_csv(f"{BASE}/{unit}/{name}", encoding="utf-8-sig")
        parts.append(df)
    df = pd.concat(parts, ignore_index=True)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert("Asia/Shanghai")
    df = df[df["valid_power"] == True].copy()  # noqa: E712
    df = df.drop_duplicates("timestamp").sort_values("timestamp")
    return df[["timestamp", "observed_power_W", "power_band"]].rename(
        columns={"observed_power_W": unit.split("_")[-1] + "_W", "power_band": unit.split("_")[-1] + "_band"})

f = load("compute_nx1_f")
g = load("compute_nx1_g")
m = f.merge(g, on="timestamp", how="inner").set_index("timestamp")
m["total_W"] = m["f_W"] + m["g_W"]

meta_f = json.load(open(f"{BASE}/compute_nx1_f/metadata.json"))
meta_g = json.load(open(f"{BASE}/compute_nx1_g/metadata.json"))
thr_f = meta_f["model"]["active_threshold_W"]
thr_g = meta_g["model"]["active_threshold_W"]
m["f_active"] = m["f_W"] >= thr_f
m["g_active"] = m["g_W"] >= thr_g
m["both_active"] = m["f_active"] & m["g_active"]

lines = []
def p(s=""):
    print(s)
    lines.append(str(s))

p("=" * 72)
p("SCS-01-01 智算机-智加 NX1 供电/耗电核对（历史数据）")
p("=" * 72)
p(f"F 支路 TMD025：{len(f)} 有效分钟；G 支路 TMD028：{len(g)} 有效分钟；共同观测 {len(m)} 分钟")
p(f"时间范围：{m.index.min()} → {m.index.max()}（Asia/Shanghai）")
span_min = int((m.index.max() - m.index.min()).total_seconds() / 60) + 1
p(f"跨度 {span_min} 分钟，观测覆盖率 {len(m)/span_min:.1%}（缺测不补零）")
gaps = m.index.to_series().diff().dt.total_seconds() / 60
big = gaps[gaps > 60]
p(f">60 分钟的缺测断档 {len(big)} 处，最大 {gaps.max():.0f} 分钟")

p("\n--- 1. 供电状态（两路支路）---")
p(f"工作判据：F ≥ {thr_f:.2f} W，G ≥ {thr_g:.2f} W（各自模型 active 阈值）")
states = {
    "双路待机（F、G 均低功率）": int((~m["f_active"] & ~m["g_active"]).sum()),
    "双路工作（F、G 均 active）": int(m["both_active"].sum()),
    "仅 F 工作": int((m["f_active"] & ~m["g_active"]).sum()),
    "仅 G 工作": int((~m["f_active"] & m["g_active"]).sum()),
}
for k, v in states.items():
    p(f"  {k}: {v} 分钟（{v/len(m):.2%}）")

standby = m[~m["f_active"] & ~m["g_active"]]
p(f"待机时 F 中位 {standby['f_W'].median():.3f} W，G 中位 {standby['g_W'].median():.3f} W，"
  f"合计中位 {standby['total_W'].median():.3f} W")

only = m[(m["f_active"] & ~m["g_active"]) | (~m["f_active"] & m["g_active"])]
if len(only):
    p("单路工作分钟明细（前 20 条）：")
    for t, r in only.head(20).iterrows():
        p(f"  {t}  F={r['f_W']:.2f} W  G={r['g_W']:.2f} W")
    only.reset_index().to_csv(f"{OUT}/nx1_single_branch_minutes.csv", index=False)

p("\n--- 2. 工作态供电功率（F+G 合路）vs 设计耗电 ---")
act = m[m["both_active"]]
t = act["total_W"]
p(f"双路工作 {len(act)} 分钟：合计 p05={t.quantile(.05):.2f} / 中位={t.median():.2f} / "
  f"p95={t.quantile(.95):.2f} / 最大={t.max():.2f} W，均值={t.mean():.2f} W")
p(f"  对常规模式 {DESIGN_NORMAL_W} W：中位 {t.median()/DESIGN_NORMAL_W:.1%}，p95 {t.quantile(.95)/DESIGN_NORMAL_W:.1%}")
p(f"  对高性能模式 {DESIGN_HIGH_W} W：中位 {t.median()/DESIGN_HIGH_W:.1%}，p95 {t.quantile(.95)/DESIGN_HIGH_W:.1%}")
p(f"F 路工作态：中位 {act['f_W'].median():.2f} W（p05 {act['f_W'].quantile(.05):.2f} / p95 {act['f_W'].quantile(.95):.2f}）")
p(f"G 路工作态：中位 {act['g_W'].median():.2f} W（p05 {act['g_W'].quantile(.05):.2f} / p95 {act['g_W'].quantile(.95):.2f}）")
ratio = act["f_W"] / act["g_W"]
p(f"F/G 功率比：中位 {ratio.median():.3f}（p05 {ratio.quantile(.05):.3f} / p95 {ratio.quantile(.95):.3f}）")
p(f"F、G 逐分钟相关系数：{act['f_W'].corr(act['g_W']):.4f}")

hi = m[m["total_W"] >= 70.0]
p(f"\n合计 ≥70 W（接近高性能 93.5 W 量级）的分钟：{len(hi)}")
if len(hi):
    for ts, r in hi.head(15).iterrows():
        p(f"  {ts}  F={r['f_W']:.2f}  G={r['g_W']:.2f}  合计={r['total_W']:.2f} W")
mid = m[(m["total_W"] >= 60.0) & (m["total_W"] < 70.0)]
p(f"合计 60–70 W 的分钟：{len(mid)}")
over49 = act[act["total_W"] > DESIGN_NORMAL_W]
p(f"工作态中超过常规 49 W 的分钟：{len(over49)}（{len(over49)/len(act):.1%}），"
  f"超出幅度中位 {(over49['total_W']-DESIGN_NORMAL_W).median():.2f} W，最大 {(over49['total_W']-DESIGN_NORMAL_W).max():.2f} W")

p("\n--- 3. 耗电量（能量积分，观测分钟代理）---")
e_total = m["total_W"].sum() / 60.0
e_f = m["f_W"].sum() / 60.0
e_g = m["g_W"].sum() / 60.0
p(f"观测分钟累计：F {e_f:.1f} Wh，G {e_g:.1f} Wh，合计 {e_total:.1f} Wh = {e_total/1000:.3f} kWh")
p(f"全观测分钟平均功率 {m['total_W'].mean():.3f} W；工作占空比 {len(act)/len(m):.2%}")
p(f"工作分钟贡献能量 {act['total_W'].sum()/60.0:.1f} Wh（占 {act['total_W'].sum()/m['total_W'].sum():.1%}）")
days = (m.index.max().normalize() - m.index.min().normalize()).days + 1
p(f"按 {days} 个日历日均摊（含缺测，仅供参考）：{e_total/days:.1f} Wh/天")

p("\n--- 4. 按月统计 ---")
mon = m.groupby(m.index.to_period("M")).agg(
    n_obs=("total_W", "size"),
    n_active=("both_active", "sum"),
    active_median_W=("total_W", lambda s: s[m.loc[s.index, "both_active"]].median()),
    energy_Wh=("total_W", lambda s: s.sum() / 60.0),
)
mon["active_median_W"] = mon["active_median_W"].round(2)
mon["energy_Wh"] = mon["energy_Wh"].round(1)
p(mon.to_string())
mon.to_csv(f"{OUT}/nx1_monthly.csv")

p("\n--- 5. 工作片段（连续双路 active，间隔 >5 分钟断开）---")
idx = act.index.to_series()
episode = (idx.diff().dt.total_seconds() / 60 > 5).cumsum()
ep = act.groupby(episode).agg(start=("total_W", lambda s: s.index.min()),
                              end=("total_W", lambda s: s.index.max()),
                              n=("total_W", "size"),
                              median_W=("total_W", "median"),
                              max_W=("total_W", "max"))
ep["dur_min"] = ep["n"]
p(f"工作片段数 {len(ep)}；时长中位 {ep['n'].median():.0f} 分钟，p95 {ep['n'].quantile(.95):.0f} 分钟，最长 {ep['n'].max()} 分钟")
p("最长 5 个片段：")
for _, r in ep.sort_values("n", ascending=False).head(5).iterrows():
    p(f"  {r['start']} → {r['end']}  {r['n']} 分钟  中位 {r['median_W']:.1f} W  峰值 {r['max_W']:.1f} W")
ep.to_csv(f"{OUT}/nx1_episodes.csv")

p("\n--- 6. 数据质量 ---")
p(f"负功率分钟：F {int((m['f_W']<0).sum())}，G {int((m['g_W']<0).sum())}；"
  f"超 150 W 筛选上限：F {int((m['f_W']>150).sum())}，G {int((m['g_W']>150).sum())}")
p(f"F 全历史最大 {m['f_W'].max():.2f} W，G 全历史最大 {m['g_W'].max():.2f} W")
spike = m[(m["f_W"] > 40) | (m["g_W"] > 45)]
p(f"单路异常高值（F>40 或 G>45 W）分钟：{len(spike)}")
if len(spike):
    for ts, r in spike.head(10).iterrows():
        p(f"  {ts}  F={r['f_W']:.2f}  G={r['g_W']:.2f}")

with open(f"{OUT}/nx1_summary.txt", "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")
m.reset_index().to_csv(f"{OUT}/nx1_minute_joined.csv", index=False)
print("\n[saved] nx1_summary.txt / nx1_minute_joined.csv / nx1_monthly.csv / nx1_episodes.csv")