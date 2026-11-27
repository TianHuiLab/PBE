# -*- coding: utf-8 -*-
"""加热器显式建模 → 整星能源预测优化实验。

模型：背景 = P_heater(t) + 残差。
  P_heater(t) = Σ_z zone_active_z(t) × p_z，zone=主/备合并的加热回路，p_z 由训练期 NNLS 拟合（无泄漏）。
  开关状态本身已编码季节/轨道热环境→nowcast 自动继承年度漂移。
口径：
  V_heater     纯模型背景 = P_heater + 训练残差中位（条件回放，喂真实开关状态）。
  V_heater_t0  实用nowcast = P_heater(t) + [t0快照残差]，残差=bg_t0−P_heater(t0)，段内恒定。
对照：V_prior(纯训练先验) / V_t0(项目协议) / V_diag(单机误差上界)。
"""
import json
import sys
from pathlib import Path
import numpy as np
import pandas as pd
from scipy.optimize import nnls, lsq_linear

RS = Path("/data/wuyangjun/PBE/ResearchSpace")
OUT = Path("/data/wuyangjun/PBE/scratch_wholesat")
BASE = Path("/data/wangcong/PBE_data/SCS-01-01/unit_training/units")
CUTOFF = pd.Timestamp("2026-09-04", tz="Asia/Shanghai")
c = json.load(open(RS / "satellites/SCS-01-01/config/components.json"))
heaters = [x for x in c["components"] if x["id"].startswith("heater")]
code_by_id = {x["id"]: x["mode"]["code"] for x in heaters}

def zone_key(name):
    for suf in ("主开关状态", "备开关状态", "开关状态"):
        name = name.replace(suf, "")
    return name
groups = {}
for x in heaters:
    groups.setdefault(zone_key(x["name"]), []).append(code_by_id[x["id"]])

H = pd.read_csv(OUT / "heater_minute_full.csv", index_col=0, parse_dates=True)
H.index = H.index.tz_convert("Asia/Shanghai") if H.index.tz else H.index.tz_localize("Asia/Shanghai")
# zone active = 主 or 备
Z = pd.DataFrame({k: H[v].max(axis=1) for k, v in groups.items()}).sort_index()
print(f"加热回路 zone 数: {Z.shape[1]}（48路开关合并）")

# 母线 + 单机实测
bl = pd.read_csv(OUT / "bus_minute.csv"); bl["t"] = pd.to_datetime(bl["t"]).dt.tz_localize("Asia/Shanghai")
bp = bl.pivot_table(index="t", columns="param_code", values="avg")
bus = (bp["TMD016"] * bp["TMD018"]).rename("load_W")
def unit_sum(split):
    d = {}
    for f in BASE.glob(f"*/{split}.csv"):
        u = f.parent.name
        x = pd.read_csv(f, encoding="utf-8-sig"); x = x[x.valid_power == True]
        d[u] = x.set_index(pd.to_datetime(x["timestamp"], utc=True).dt.tz_convert("Asia/Shanghai"))["observed_power_W"]
    df = pd.DataFrame(d)
    return df.sum(axis=1, min_count=1), df.notna().sum(axis=1)
tr_sum, tr_nvis = unit_sum("train")

# ---- 训练期拟合 ----
jtr = bus.to_frame().join(tr_sum.rename("sumvis")).join(tr_nvis.rename("nvis")).join(Z, how="inner")
jtr = jtr[(jtr.index < CUTOFF) & (jtr.nvis >= 20)].dropna()
bg_tr = (jtr["load_W"] - jtr["sumvis"]).values
Xtr = jtr[list(Z.columns)].values
# 有界拟合：每zone功率限制在物理范围[0,60]W，避免与测点边界共线导致伪大功率
fit = lsq_linear(Xtr, bg_tr, bounds=(0, 60))
p_z = fit.x
P_tr = Xtr @ p_z
resid_const = float(np.median(bg_tr - P_tr))   # 非加热残差中位(含测点边界)
resid_tr = bg_tr - P_tr
# 稳健聚合模型：bg ≈ a + b×开关on总数（单预测变量，避免共线）
n_on_tr = H.reindex(jtr.index).sum(axis=1).values
A = np.column_stack([np.ones(len(n_on_tr)), n_on_tr])
ab, _, _, _ = np.linalg.lstsq(A, bg_tr, rcond=None)
agg_a, agg_b = float(ab[0]), float(ab[1])
print(f"\n训练拟合 n={len(jtr)}: 有界zone残差中位={resid_const:+.1f}W  MAE={np.abs(resid_tr-resid_const).mean():.1f}W  std={resid_tr.std():.1f}W")
print(f"聚合模型: bg ≈ {agg_a:.1f} + {agg_b:.1f}×开关on总数 (每路约{agg_b:.0f}W)")
print("每zone功率(W) Top12:")
for k, p in sorted(zip(Z.columns, p_z), key=lambda t: -t[1])[:12]:
    print(f"  {k:24s} {p:6.1f}")
print(f"加热回路总功率(全on,有界)={p_z.sum():.0f}W  训练平均P_heater={P_tr.mean():.0f}W")
pd.Series(p_z, index=Z.columns, name="power_W").to_csv(OUT / "heater_zone_power.csv")

# ---- 测试期评估 ----
r = pd.read_csv(OUT / "wholesat_per_minute.csv", index_col=0, parse_dates=True)
r.index = r.index.tz_convert("Asia/Shanghai")
Zt = Z.reindex(r.index)
P_test = Zt.values @ p_z
r["P_heater_W"] = P_test
r["bg_V_heater_W"] = P_test + resid_const
r["pred_V_heater_W"] = r["pred_unit_sum_vis_W"] + r["bg_V_heater_W"]
r["err_V_heater_W"] = r["pred_V_heater_W"] - r["obs_bus_W"]
# V_heater_t0：残差用t0快照
bg_t0 = r["bg_V_t0_W"]
resid_t0 = pd.Series(np.nan, index=r.index)
for _, grp in r.groupby("episode"):
    t0 = grp.index[0]
    resid_t0.loc[grp.index] = bg_t0.loc[t0] - P_test[r.index.get_loc(t0)]
r["bg_V_heater_t0_W"] = P_test + resid_t0
r["pred_V_heater_t0_W"] = r["pred_unit_sum_vis_W"] + r["bg_V_heater_t0_W"]
r["err_V_heater_t0_W"] = r["pred_V_heater_t0_W"] - r["obs_bus_W"]
# 稳健聚合模型 V_nheater_t0：bg = b×n_on(t) + t0残差锚定
n_on_test = H.reindex(r.index).sum(axis=1).values
agg_resid_t0 = pd.Series(np.nan, index=r.index)
for _, grp in r.groupby("episode"):
    t0 = grp.index[0]; i0 = r.index.get_loc(t0)
    agg_resid_t0.loc[grp.index] = bg_t0.loc[t0] - agg_b * n_on_test[i0]
r["bg_V_nheater_t0_W"] = agg_b * n_on_test + agg_resid_t0
r["pred_V_nheater_t0_W"] = r["pred_unit_sum_vis_W"] + r["bg_V_nheater_t0_W"]
r["err_V_nheater_t0_W"] = r["pred_V_nheater_t0_W"] - r["obs_bus_W"]
r.to_csv(OUT / "wholesat_heater_model_per_minute.csv")

def stats(e):
    e = e.dropna()
    return dict(n=len(e), MAE=e.abs().mean(), RMSE=np.sqrt((e**2).mean()),
                bias=e.mean(), p95=e.abs().quantile(.95), max=e.abs().max())
print("\n=== 整星误差对比（813分钟）===")
rows = []
for nm, col in [("V_prior 纯训练先验", "err_V_prior_W"), ("V_t0 项目协议", "err_V_t0_W"),
                ("V_heater 纯加热器模型", "err_V_heater_W"), ("V_heater_t0 有界zone+t0", "err_V_heater_t0_W"),
                ("V_nheater_t0 聚合+t0", "err_V_nheater_t0_W"),
                ("V_diag 单机误差上界", "err_V_diag_W")]:
    s = stats(r[col]); s["model"] = nm
    s["energy_pct"] = (r[col.replace("err_", "pred_")].sum() / r["obs_bus_W"].sum() - 1) * 100
    rows.append(s)
cmp = pd.DataFrame(rows).set_index("model")
print(cmp.round(2).to_string())
cmp.to_csv(OUT / "heater_model_comparison.csv")

print("\n=== 大偏移段改善（原V_t0 |err|>20W 段）===")
ep = pd.read_csv(OUT / "wholesat_big_err_episodes.csv", parse_dates=["start", "end"])
ep["start"] = ep["start"].dt.tz_convert("Asia/Shanghai"); ep["end"] = ep["end"].dt.tz_convert("Asia/Shanghai")
imp = []
for _, e in ep.iterrows():
    sub = r.loc[e["start"]:e["end"]]
    imp.append({"start": e["start"], "n": e["n"],
                "V_t0_MAE": sub.err_V_t0_W.abs().mean(),
                "V_heater_t0_MAE": sub.err_V_heater_t0_W.abs().mean(),
                "V_nheater_t0_MAE": sub.err_V_nheater_t0_W.abs().mean()})
imp = pd.DataFrame(imp)
print(f"77段平均 MAE: V_t0={imp.V_t0_MAE.mean():.1f}W → V_heater_t0={imp.V_heater_t0_MAE.mean():.1f}W → V_nheater_t0={imp.V_nheater_t0_MAE.mean():.1f}W")
print("改善最大的8段:")
imp["improve"] = imp.V_t0_MAE - imp.V_heater_t0_MAE
print(imp.sort_values("improve", ascending=False).head(8).round(1).to_string(index=False))
imp.to_csv(OUT / "heater_model_episode_improvement.csv", index=False)

# 典型台阶核对
print("\n=== 09-08 台阶：加热器模型背景 vs 真实背景 ===")
sub = r.loc["2026-09-08 10:50":"2026-09-08 11:10"]
print(sub[["obs_bus_W", "bg_true_vis_W", "P_heater_W", "bg_V_heater_t0_W", "err_V_t0_W", "err_V_heater_t0_W"]].round(1).to_string())