# -*- coding: utf-8 -*-
"""整星电量比对图表（SCS-01-01 全测试集）。"""
import glob
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib import font_manager

font_manager.fontManager.addfont("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc")
plt.rcParams["font.family"] = "WenQuanYi Zen Hei"
plt.rcParams["axes.unicode_minus"] = False
plt.rcParams["figure.dpi"] = 130

OUT = Path("/data/wuyangjun/PBE/scratch_wholesat")
r = pd.read_csv(OUT / "wholesat_per_minute.csv", index_col=0, parse_dates=True)
day = pd.read_csv(OUT / "wholesat_per_day.csv", index_col=0, parse_dates=True)
# 索引已是北京时间(+08:00)；去掉时区按北京墙钟绘图，避免坐标轴按 UTC 显示偏 8 小时
r.index = r.index.tz_localize(None)
day.index = day.index.tz_localize(None)
C_SUN, C_ECL = "#d62728", "#1f77b4"
phase_color = r["phase"].map({"阳照区": C_SUN, "阴影区": C_ECL}).fillna("#7f7f7f")

# ---------- fig1 整体 ----------
fig, ax = plt.subplots(1, 2, figsize=(13, 5))
a = ax[0]
a.scatter(r["obs_bus_W"], r["pred_V_t0_W"], c=phase_color, s=14, alpha=.6, edgecolors="none")
lim = [0, max(r["obs_bus_W"].max(), r["pred_V_t0_W"].max()) * 1.05]
a.plot(lim, lim, "k--", lw=.8, label="1:1")
a.set_xlim(lim); a.set_ylim(lim)
a.set_xlabel("母线遥测负载 TMD016×TMD018 (W)")
a.set_ylabel("整星预测 V_t0 (W)")
e = r["err_V_t0_W"]
a.set_title(f"整星预测 vs 遥测（813分钟）\nMAE={e.abs().mean():.1f} W  偏置={e.mean():+.1f} W  "
            f"p95|err|={e.abs().quantile(.95):.0f} W  max={e.abs().max():.0f} W")
from matplotlib.lines import Line2D
a.legend(handles=[Line2D([], [], marker="o", color="w", markerfacecolor=C_SUN, label="阳照"),
                  Line2D([], [], marker="o", color="w", markerfacecolor=C_ECL, label="地影"),
                  Line2D([], [], color="k", ls="--", label="1:1")], loc="upper left", fontsize=9)
a = ax[1]
a.axhspan(-20, 20, color="#2ca02c", alpha=.08)
a.axhline(0, color="k", lw=.6)
a.scatter(r.index, r["err_V_t0_W"], c=phase_color, s=12, alpha=.65, edgecolors="none")
a.set_ylabel("预测-遥测 (W)")
a.set_title("逐分钟误差（绿带 ±20 W）；大偏移多为背景突变")
a.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))
a.xaxis.set_major_locator(mdates.WeekdayLocator(interval=1))
fig.autofmt_xdate()
fig.tight_layout()
fig.savefig(OUT / "fig1_overall.png"); plt.close(fig)

# ---------- fig2 误差分解 + 逐日能量 ----------
fig, ax = plt.subplots(1, 2, figsize=(13, 5))
a = ax[0]
bins = np.linspace(-160, 160, 65)
a.hist(r["unit_err_vis_W"], bins=bins, alpha=.65, label=f"单机误差 (MAE {r.unit_err_vis_W.abs().mean():.1f} W)", color="#2ca02c")
a.hist(r["bg_err_V_t0_W"], bins=bins, alpha=.55, label=f"背景误差 (MAE {r.bg_err_V_t0_W.abs().mean():.1f} W)", color="#d62728")
a.set_xlabel("误差分量 (W)"); a.set_ylabel("分钟数")
a.set_title("V_t0 误差分解：背景误差远宽于单机误差")
a.legend(fontsize=9); a.set_yscale("log")
a = ax[1]
x = np.arange(len(day))
a.bar(x - .2, day["rel_V_t0_pct"], width=.4, label="V_t0 项目协议", color="#1f77b4")
a.bar(x + .2, day["rel_V_prior_pct"], width=.4, label="V_prior 纯训练先验", color="#ff7f0e", alpha=.8)
a.axhline(0, color="k", lw=.6)
a.set_ylabel("日电量偏差 (%)")
a.set_title("逐日能量偏差：V_t0 多在 ±20% 内，V_prior 系统性偏低（背景漂移）")
step = max(1, len(day) // 12)
a.set_xticks(x[::step]); a.set_xticklabels([d.strftime("%m-%d") for d in day.index[::step]], rotation=45, fontsize=8)
a.legend(fontsize=9)
fig.tight_layout()
fig.savefig(OUT / "fig2_decomposition_energy.png"); plt.close(fig)

# ---------- fig3 大偏移时段放大 ----------
zooms = [("2026-09-08 10:50", "2026-09-08 11:10", "09-08 背景骤降 ~130 W（母线 200→62 W）"),
         ("2026-09-10 20:40", "2026-09-10 21:00", "09-10 背景骤升 ~180 W（含微波2B 129 W 野值分钟）"),
         ("2026-09-19 10:30", "2026-09-19 10:45", "09-19 背景骤降 ~135 W")]
fig, axes = plt.subplots(3, 2, figsize=(13, 10))
for i, (s, t, title) in enumerate(zooms):
    sub = r.loc[s:t]
    a = axes[i][0]
    a.plot(sub.index, sub["obs_bus_W"], "o-", color="#1f77b4", ms=4, label="母线遥测")
    a.plot(sub.index, sub["pred_V_t0_W"], "s--", color="#d62728", ms=4, label="整星预测 V_t0")
    a.plot(sub.index, sub["pred_unit_sum_vis_W"], "^:", color="#2ca02c", ms=3, label="Σ可见单机预测")
    a.set_ylabel("功率 (W)"); a.set_title(title, fontsize=10); a.legend(fontsize=8)
    a.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    a = axes[i][1]
    a.plot(sub.index, sub["bg_true_vis_W"], "o-", color="#9467bd", ms=4, label="真实背景 (母线-Σ可见实测)")
    a.plot(sub.index, sub["bg_V_t0_W"], "s--", color="#8c564b", ms=4, label="t0 快照背景 (段内恒定)")
    a.axhline(0, color="k", lw=.5)
    a.set_ylabel("背景功率 (W)"); a.set_title("背景项：真实 vs 快照（差额=大偏移主因）", fontsize=10)
    a.legend(fontsize=8); a.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
fig.tight_layout()
fig.savefig(OUT / "fig3_worst_zoom.png"); plt.close(fig)

# ---------- fig4 背景漂移 ----------
# 全期同状态带 (60,80] 背景按月
obs = {}
for split in ("train", "eval"):
    for f in glob.glob(f"/data/wangcong/PBE_data/SCS-01-01/unit_training/units/*/{split}.csv"):
        u = f.split("/")[-2]
        d = pd.read_csv(f, encoding="utf-8-sig"); d = d[d.valid_power == True]
        idx = pd.to_datetime(d["timestamp"], utc=True).dt.tz_convert("Asia/Shanghai")
        obs.setdefault(u, {})[split] = d.set_index(idx)["observed_power_W"]
full = pd.DataFrame({u: pd.concat([v.get("train"), v.get("eval")]) for u, v in obs.items()}).sort_index()
full = full[~full.index.duplicated(keep="first")]
bl = pd.read_csv(OUT / "bus_minute.csv"); bl["t"] = pd.to_datetime(bl["t"]).dt.tz_localize("Asia/Shanghai")
bp = bl.pivot_table(index="t", columns="param_code", values="avg")
busload = (bp["TMD016"] * bp["TMD018"]).rename("load_W")
sv = full.sum(axis=1, min_count=1); nv = full.notna().sum(axis=1)
j = busload.to_frame().join(sv.rename("sumvis")).join(nv.rename("nvis"))
j = j[(j.sumvis > 60) & (j.sumvis <= 80) & (j.nvis >= 20)].copy()
j["bg"] = j.load_W - j.sumvis
mon = j.groupby(j.index.to_period("M"))["bg"].agg(["median", "count"])

fig, ax = plt.subplots(1, 2, figsize=(13, 5))
a = ax[0]
xx = np.arange(len(mon))
a.plot(xx, mon["median"], "o-", color="#d62728")
for k, (idx, row) in enumerate(mon.iterrows()):
    a.annotate(f"{row['median']:.0f}\n(n={int(row['count'])})", (k, row["median"]),
               textcoords="offset points", xytext=(0, 8), ha="center", fontsize=7)
a.axvspan(-.5, 7.5, color="#1f77b4", alpha=.06)
a.set_xticks(xx); a.set_xticklabels([str(p) for p in mon.index], rotation=45, fontsize=8)
a.set_ylabel("背景中位 (W)")
a.set_title("同单机状态(Σ可见60–80 W)下背景按月：训练期~21 W → 8月后~120 W\n蓝底=训练期(<09-04)，抬升全部来自TMD018电流(3.4→7.1 A)，母线电压28.4 V不变")
a = ax[1]
a.scatter(r.index, r["bg_true_vis_W"], c=phase_color, s=12, alpha=.6, edgecolors="none", label="真实背景(逐分钟)")
a.plot(r.index, r["bg_V_t0_W"], ".", color="#8c564b", ms=3, alpha=.5, label="t0快照背景")
a.axhline(25.3, color="#2ca02c", ls="--", lw=.8, label="训练期背景中位 +25 W")
a.set_ylabel("背景功率 (W)"); a.set_title("测试期真实背景：中枢~+130 W，叠加 ±30 W 波动与 ±130–180 W 突变")
a.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))
a.legend(fontsize=8, loc="upper left")
fig.autofmt_xdate()
fig.tight_layout()
fig.savefig(OUT / "fig4_background_drift.png"); plt.close(fig)

print("[saved] fig1_overall.png fig2_decomposition_energy.png fig3_worst_zoom.png fig4_background_drift.png")