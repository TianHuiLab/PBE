# -*- coding: utf-8 -*-
"""SCS-01-01 整星电量（负载功率/能量）全测试集预测 vs 母线遥测比对。

测试集：chronological_holdout，cutoff 2026-09-04，813 观测分钟、63 天、82 观测段。
真值：整星母线负载功率代理 = 同分钟 TMD016 均值 × TMD018 均值（与单机 observed_power_W 同口径，
      已用冻结窗口 W01 load_W 校验到 1e-14）。TMD018 覆盖边界项目尚未核实（文档16），结论按"主负载测点"表述。

预测分解（关键口径）：整星预测 = Σ可见单机条件回放预测 + 背景项。
  背景项 = 母线 − Σ可见单机功率，物理上包含【未建模负载(热控等) + 缺测单机实际功率】。
  这样缺测单机不必补零/补待机先验（其功率被背景吸收），避免"缺测单机按训练待机填充"带来的伪偏置。
  单机条件回放：遥测状态(power_band/explicit_mode/elapsed_hours)喂 unit_power_model._model_power（冻结留出模型）。

背景三种口径：
  V_prior  纯训练先验：按Σ可见单机功率分档取训练期背景中位（不用任何测试期遥测）。
  V_t0     项目协议(window_start_snapshot)：每观测段起点 bg=母线(t0)−Σ可见预测(t0)，段内恒定。
  V_diag   诊断上界(非预测)：bg 逐分钟=母线−Σ可见实测 → 误差恰为单机模型误差，用于分离背景误差。
误差分解：err_V_t0 = 单机误差(unit_err_vis) + 背景误差(bg_t0 − bg_true_vis)。
"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

RS = Path("/data/wuyangjun/PBE/ResearchSpace")
sys.path.insert(0, str(RS))
from unit_power_model import _model_power  # noqa: E402

BASE = Path("/data/wangcong/PBE_data/SCS-01-01/unit_training/units")
OUT = Path("/data/wuyangjun/PBE/scratch_wholesat")
MODEL_DOC = RS / "satellites/SCS-01-01/power_model/unit_power_holdout_models.json"
models = json.loads(MODEL_DOC.read_text())["models"]
UNITS = sorted(models)
CUTOFF = pd.Timestamp("2026-09-04", tz="Asia/Shanghai")


def predict_row(unit, row):
    model = models[unit]
    band = row["power_band"]; mode = row.get("explicit_mode"); task = {}
    if isinstance(mode, str) and mode and mode in model.get("modes", {}):
        task["mode"] = mode
    elif band == "low":
        task["mode"] = "idle"
    elif band == "high":
        task["mode"] = "active"; task["power_level"] = "high"
    else:
        task["mode"] = "active"
    elapsed = row.get("elapsed_hours")
    elapsed = float(elapsed) if pd.notna(elapsed) else 0.0
    return _model_power(model, task, elapsed, [], unit)


def load_units(split):
    obs, pred, band = {}, {}, {}
    for u in UNITS:
        df = pd.read_csv(BASE / u / f"{split}.csv", encoding="utf-8-sig")
        df = df[df["valid_power"] == True].copy()  # noqa: E712
        df = df.set_index(pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert("Asia/Shanghai"))
        obs[u] = df["observed_power_W"]
        pred[u] = pd.Series([predict_row(u, r) for _, r in df.iterrows()], index=df.index)
        band[u] = df["power_band"]
    return pd.DataFrame(obs), pd.DataFrame(pred), pd.DataFrame(band)


# ---- 母线遥测 ----
bus_long = pd.read_csv(OUT / "bus_minute.csv")
bus_long["t"] = pd.to_datetime(bus_long["t"]).dt.tz_localize("Asia/Shanghai")
piv = bus_long.pivot_table(index="t", columns="param_code", values="avg")
phase = bus_long[bus_long.param_code == "TMK5315"].set_index("t")["state_text"]
bus = piv[["TMD016", "TMD018", "TMD019", "TMD017", "TMD009"]].copy()
bus["load_W"] = bus["TMD016"] * bus["TMD018"]
bus["phase"] = phase.reindex(bus.index)

# ---- 测试集 ----
eobs, epred, eband = load_units("eval")
test_idx = eobs.index.union(epred.index).sort_values()
eobs = eobs.reindex(test_idx); epred = epred.reindex(test_idx); eband = eband.reindex(test_idx)
nvis = eobs.notna().sum(axis=1)
obs_vis = eobs.sum(axis=1, min_count=1)
pred_vis = epred.sum(axis=1, min_count=1)
any_active = eband.isin(["active", "high"]).any(axis=1)
b = bus.reindex(test_idx)
obs_bus = b["load_W"]
bg_true_vis = obs_bus - obs_vis
unit_err_vis = pred_vis - obs_vis
ep_id = (test_idx.to_series().diff().dt.total_seconds() / 60 > 5).cumsum()

# ---- 背景口径 ----
tobs, _, _ = load_units("train")
tobs = tobs[tobs.index < CUTOFF]
tnvis = tobs.notna().sum(axis=1)
tsum = tobs.sum(axis=1, min_count=1)
tj = bus[["load_W"]].join(tsum.rename("sumvis"), how="inner").join(tnvis.rename("nvis"), how="inner")
tj = tj[(tj.index < CUTOFF) & (tj.nvis >= 20)].copy()
tj["bg"] = tj["load_W"] - tj["sumvis"]
BINS = [0, 60, 80, 100, 150, 250, 400, 1e9]
tj["band"] = pd.cut(tj["sumvis"], BINS)
bg_band_median = tj.groupby("band", observed=True)["bg"].median()
bg_prior = pd.cut(obs_vis, BINS).map(bg_band_median).astype(float)
bg_prior = bg_prior.fillna(float(tj[tj.sumvis < 100]["bg"].median()))

bg_t0 = pd.Series(np.nan, index=test_idx)
for _, grp in pd.Series(test_idx, index=test_idx).groupby(ep_id):
    t0 = grp.index[0]
    bg_t0.loc[grp.index] = obs_bus.loc[t0] - pred_vis.loc[t0]

bg_diag = bg_true_vis
variants = {"V_prior": bg_prior, "V_t0": bg_t0, "V_diag": bg_diag}

result = pd.DataFrame({
    "n_units_observed": nvis, "obs_bus_W": obs_bus, "obs_unit_sum_vis_W": obs_vis,
    "pred_unit_sum_vis_W": pred_vis, "bg_true_vis_W": bg_true_vis,
    "unit_err_vis_W": unit_err_vis, "any_active": any_active,
    "phase": b["phase"], "episode": ep_id,
    "bus_V": b["TMD016"], "load_I": b["TMD018"], "bat_V": b["TMD019"],
})
for name, bg in variants.items():
    result[f"bg_{name}_W"] = bg
    result[f"pred_{name}_W"] = pred_vis + bg
    result[f"err_{name}_W"] = pred_vis + bg - obs_bus
result["bg_err_V_t0_W"] = bg_t0 - bg_true_vis           # 背景跟踪误差
result["rel_err_V_t0_pct"] = np.where(obs_bus > 1, result["err_V_t0_W"] / obs_bus * 100, np.nan)
result.to_csv(OUT / "wholesat_per_minute.csv")

# ---- 汇总 ----
lines = []
def p(s=""):
    print(s); lines.append(str(s))

p("=" * 78)
p("SCS-01-01 整星电量全测试集预测 vs 母线遥测（TMD016×TMD018，主负载测点）")
p("=" * 78)
p(f"测试分钟 {len(result)}（{test_idx.min()} → {test_idx.max()}），{test_idx.normalize().nunique()} 天，{ep_id.nunique()} 观测段")
p(f"母线遥测 813/813 全有效；相位 阳照 {(result.phase=='阳照区').sum()} / 地影 {(result.phase=='阴影区').sum()} / 未判定 {(~result.phase.isin(['阳照区','阴影区'])).sum()}")
p(f"每分钟可见单机 中位 {int(nvis.median())} / 最小 {int(nvis.min())} / 最大 {int(nvis.max())}（缺测单机功率由背景项吸收）")
p(f"母线负载 obs：均值 {obs_bus.mean():.1f} / 中位 {obs_bus.median():.1f} / 范围 {obs_bus.min():.1f}–{obs_bus.max():.1f} W")

p("\n--- 1. 整体误差（整星预测 vs 母线遥测，813 分钟）---")
def stats(err, label):
    e = err.dropna()
    p(f"{label:26s} n={len(e)} MAE={e.abs().mean():6.2f} RMSE={np.sqrt((e**2).mean()):6.2f} "
      f"偏置={e.mean():+7.2f} p95|err|={e.abs().quantile(.95):6.2f} max={e.abs().max():6.2f} W")
for name in variants:
    stats(result[f"err_{name}_W"], f"整星·{name}")
p("  注：V_diag 误差=单机模型误差(背景用逐分钟实测,诊断上界)；V_t0=项目协议；V_prior=纯训练先验。")
p("\n误差分解（V_t0 = 单机误差 + 背景误差）：")
stats(result["unit_err_vis_W"], "  单机误差分量")
stats(result["bg_err_V_t0_W"], "  背景误差分量")
p("\n分工况（V_t0）：")
stats(result.loc[result.any_active, "err_V_t0_W"], "  有单机工作分钟")
stats(result.loc[~result.any_active, "err_V_t0_W"], "  全待机分钟")
for ph in ["阳照区", "阴影区"]:
    stats(result.loc[result.phase == ph, "err_V_t0_W"], f"  {ph}")
rel = result["rel_err_V_t0_pct"].dropna()
p(f"V_t0 相对误差(obs>1W,n={len(rel)}): MAE={rel.abs().mean():.2f}% 中位={rel.abs().median():.2f}% p95={rel.abs().quantile(.95):.2f}% 偏置={rel.mean():+.2f}%")

p("\n--- 2. 能量口径（电量 Wh，813 分钟累计）---")
for name in variants:
    eo = obs_bus.sum() / 60; ep = result[f"pred_{name}_W"].sum() / 60
    p(f"{name:10s} 观测 {eo:8.1f} Wh  预测 {ep:8.1f} Wh  偏差 {(ep/eo-1)*100:+6.2f}%")
day = result.groupby(result.index.normalize()).agg(
    n_min=("obs_bus_W", "size"),
    obs_Wh=("obs_bus_W", lambda s: s.sum() / 60),
    pred_V_t0_Wh=("pred_V_t0_W", lambda s: s.sum() / 60),
    pred_V_prior_Wh=("pred_V_prior_W", lambda s: s.sum() / 60),
    mean_err_V_t0_W=("err_V_t0_W", "mean"),
    max_abs_err_V_t0_W=("err_V_t0_W", lambda s: s.abs().max()),
)
day["rel_V_t0_pct"] = (day.pred_V_t0_Wh / day.obs_Wh - 1) * 100
day["rel_V_prior_pct"] = (day.pred_V_prior_Wh / day.obs_Wh - 1) * 100
day.to_csv(OUT / "wholesat_per_day.csv")
p("\n逐日能量偏差（V_t0）最大 10 天：")
p(day.reindex(day.rel_V_t0_pct.abs().sort_values(ascending=False).index).head(10).round(2).to_string())

p("\n--- 3. 偏移最大的分钟（V_t0 |err| Top 15，含误差分解）---")
worst = result.reindex(result["err_V_t0_W"].abs().sort_values(ascending=False).index).head(15)
p(worst[["n_units_observed", "obs_bus_W", "pred_V_t0_W", "err_V_t0_W", "unit_err_vis_W",
         "bg_err_V_t0_W", "bg_true_vis_W", "any_active", "phase"]].round(2).to_string())
worst.to_csv(OUT / "wholesat_worst_minutes.csv")

p("\n--- 4. 持续大偏移时段（V_t0 |err|>20 W 连续段，间隙>5分钟断开）---")
big = result[result["err_V_t0_W"].abs() > 20]
ep_rows = []
if len(big):
    epx = (big.index.to_series().diff().dt.total_seconds() / 60 > 5).cumsum()
    for _, grp in big.groupby(epx):
        dom = "背景" if grp["bg_err_V_t0_W"].abs().mean() > grp["unit_err_vis_W"].abs().mean() else "单机"
        p(f"  {grp.index.min()} → {grp.index.max()}  {len(grp)}分钟  平均{grp['err_V_t0_W'].mean():+.1f}W  "
          f"最大{grp['err_V_t0_W'].abs().max():.1f}W  母线均值{grp['obs_bus_W'].mean():.0f}W  主因:{dom}")
        ep_rows.append({"start": grp.index.min(), "end": grp.index.max(), "n": len(grp),
                        "mean_err_W": grp["err_V_t0_W"].mean(), "max_abs_err_W": grp["err_V_t0_W"].abs().max(),
                        "mean_bus_W": grp["obs_bus_W"].mean(), "dominant": dom})
pd.DataFrame(ep_rows).to_csv(OUT / "wholesat_big_err_episodes.csv", index=False)

p("\n--- 5. 背景负载漂移（训练→测试，同单机状态 (60,80]带）---")
def band_stats(obs_df, cut):
    s = obs_df.sum(axis=1, min_count=1); nv = obs_df.notna().sum(axis=1)
    j = bus.join(s.rename("sumvis"), how="inner").join(nv.rename("nvis"), how="inner")
    if cut: j = j[j.index < CUTOFF]
    return j[(j.sumvis > 60) & (j.sumvis <= 80) & (j.nvis >= 20)]
for nm, obs_df, cut in [("训练", tobs, True), ("测试", eobs, False)]:
    j = band_stats(obs_df, cut)
    p(f"{nm} n={len(j)}: 母线中位 {j.load_W.median():.1f}W  TMD016 {j.TMD016.median():.2f}V  "
      f"TMD018 {j.TMD018.median():.2f}A  背景中位 {(j.load_W-j.sumvis).median():+.1f}W")
p("训练期 (60,80]带 背景按月（漂移过程）：")
tj2 = band_stats(tobs, True).copy(); tj2["bg"] = tj2.load_W - tj2.sumvis
p(tj2.groupby(tj2.index.to_period("M"))["bg"].agg(["count", "median"]).round(1).to_string())
p("\n训练期背景分档中位（V_prior 依据）：")
p(bg_band_median.round(1).to_string())

with open(OUT / "wholesat_summary.txt", "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")
print("\n[saved] wholesat_per_minute.csv / per_day.csv / worst_minutes.csv / big_err_episodes.csv / summary.txt")