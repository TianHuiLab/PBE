# -*- coding: utf-8 -*-
"""fig5: 背景负载与加热器投切的耦合（证明大偏移多为真实物理信号）。"""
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
j = pd.read_csv(OUT / "heater_vs_background.csv", index_col=0, parse_dates=True)
j.index = j.index.tz_convert("Asia/Shanghai").tz_localize(None)
ph = pd.read_csv(OUT / "wholesat_per_minute.csv", index_col=0, parse_dates=True)["phase"]
ph.index = ph.index.tz_convert("Asia/Shanghai").tz_localize(None)
j["phase"] = ph.reindex(j.index)

fig = plt.figure(figsize=(13, 9))
gs = fig.add_gridspec(2, 2, height_ratios=[1, 1.1])
# (a) 散点+拟合
a = fig.add_subplot(gs[0, :])
x = j.n_heater_on.values; y = j.bg_true_vis_W.values
m = np.isfinite(x) & np.isfinite(y)
A = np.column_stack([np.ones(m.sum()), x[m]])
coef, _, _, _ = np.linalg.lstsq(A, y[m], rcond=None)
pc = j["phase"].map({"阳照区": "#d62728", "阴影区": "#1f77b4"}).fillna("#7f7f7f")
a.scatter(x[m], y[m], c=pc[m], s=12, alpha=.55, edgecolors="none")
xs = np.linspace(x[m].min(), x[m].max(), 50)
a.plot(xs, coef[0] + coef[1] * xs, "k--", lw=1,
       label=f"拟合: 背景 ≈ {coef[0]:.0f} + {coef[1]:.1f}×加热器on数  (R²={1-(y[m]-A@coef).var()/y[m].var():.2f})")
a.set_xlabel("同时刻加热器开关on总数（48路，含主备）")
a.set_ylabel("真实背景 = 母线 - Σ可见单机实测 (W)")
a.set_title("背景负载随加热器投切单调变化：6–10路on→背景~+133 W，2–4路on→~-27 W（相关0.69）")
a.legend(fontsize=10)
# (b)(c) 两个台阶段双轴
for k, (s, t, nm) in enumerate([("2026-09-08 10:50", "2026-09-08 11:10", "09-08：加热器 9→3 路，背景 135→0 W"),
                                ("2026-09-19 10:28", "2026-09-19 10:40", "09-19：加热器 9→3 路，背景 134→5 W")]):
    sub = j.loc[s:t]
    ax = fig.add_subplot(gs[1, k])
    ax.plot(sub.index, sub.bg_true_vis_W, "o-", color="#9467bd", ms=4, label="真实背景 (W)")
    ax.set_ylabel("背景功率 (W)", color="#9467bd")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax2 = ax.twinx()
    ax2.plot(sub.index, sub.n_heater_on, "s--", color="#2ca02c", ms=4, label="加热器on数")
    ax2.set_ylabel("加热器on数", color="#2ca02c")
    ax.set_title(nm, fontsize=10)
    ax.plot(sub.index, sub.obs_bus_W, "^:", color="#1f77b4", ms=3, alpha=.7, label="母线遥测 (W)")
    h1, l1 = ax.get_legend_handles_labels(); h2, l2 = ax2.get_legend_handles_labels()
    ax.legend(h1 + h2, l1 + l2, fontsize=8, loc="upper right")
fig.tight_layout()
fig.savefig(OUT / "fig5_heater_coupling.png")
print("[saved] fig5_heater_coupling.png")