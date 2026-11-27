# -*- coding: utf-8 -*-
"""fig6: 加热器建模对整星预测的改善。"""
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
r = pd.read_csv(OUT / "wholesat_heater_model_per_minute.csv", index_col=0, parse_dates=True)
r.index = r.index.tz_convert("Asia/Shanghai").tz_localize(None)

fig = plt.figure(figsize=(13, 5))
gs = fig.add_gridspec(1, 2, width_ratios=[1, 1.3])
# (a) |err| CDF
a = fig.add_subplot(gs[0, 0])
for col, lab, c in [("err_V_t0_W", "V_t0 项目协议 (MAE 22.9W)", "#1f77b4"),
                    ("err_V_nheater_t0_W", "V_nheater_t0 加热器建模 (MAE 13.0W)", "#d62728")]:
    e = np.sort(r[col].abs().dropna().values)
    a.plot(e, np.arange(1, len(e) + 1) / len(e), color=c, lw=1.6, label=lab)
a.axvline(20, color="gray", ls=":", lw=.8)
a.set_xlabel("|整星误差| (W)"); a.set_ylabel("累计比例")
a.set_xlim(0, 160); a.set_title("误差累积分布：加热器建模把大偏移显著压低")
a.legend(fontsize=9, loc="lower right")
# (b) 09-08 zoom
a = fig.add_subplot(gs[0, 1])
sub = r.loc["2026-09-08 10:50":"2026-09-08 11:10"]
a.plot(sub.index, sub.obs_bus_W, "o-", color="#1f77b4", ms=4, label="母线遥测")
a.plot(sub.index, sub.pred_V_t0_W, "s--", color="#ff7f0e", ms=4, label="V_t0 预测(背景恒定)")
a.plot(sub.index, sub.pred_V_nheater_t0_W, "^-", color="#d62728", ms=4, label="加热器建模预测")
a.plot(sub.index, sub.P_heater_W, ":", color="#2ca02c", lw=1.5, label="P_heater(开关驱动)")
a.set_ylabel("功率 (W)"); a.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
a.set_title("09-08 加热器9→3路：建模预测跟随母线下降，误差131→11W")
a.legend(fontsize=8)
fig.tight_layout()
fig.savefig(OUT / "fig6_heater_model_improvement.png")
print("[saved] fig6_heater_model_improvement.png")