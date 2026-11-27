# -*- coding: utf-8 -*-
"""SCS-01-01 全测试集逐分钟预测 vs 遥测比对。

测试集：chronological_holdout，cutoff 2026-09-04，测试 2026-09-04 10:29 → 2026-11-05 09:45，
813 个观测分钟、63 个有观测日期（各单机 eval.csv，缺失分钟不补零）。
模型：冻结留出模型 power_model/unit_power_holdout_models.json（训练严格 < cutoff）。
预测路径：直接调用项目 unit_power_model._model_power，输入状态取自遥测导出的
power_band / explicit_mode / elapsed_hours（条件回放：给定真实状态，检验功率模型本身）。
比对真值：eval.csv observed_power_W（分钟 V×I 遥测代理）。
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
OUT = Path("/data/wuyangjun/PBE/scratch_testset")
MODEL_DOC = RS / "satellites/SCS-01-01/power_model/unit_power_holdout_models.json"

models = json.loads(MODEL_DOC.read_text())["models"]

def predict_row(unit: str, row: pd.Series) -> float:
    model = models[unit]
    band = row["power_band"]
    mode = row.get("explicit_mode")
    task = {}
    if isinstance(mode, str) and mode and mode in model.get("modes", {}):
        task["mode"] = mode
    elif band == "low":
        task["mode"] = "idle"
    elif band == "high":
        task["mode"] = "active"
        task["power_level"] = "high"
    else:  # active / unclassified_single_band
        task["mode"] = "active"
    elapsed = row.get("elapsed_hours")
    elapsed = float(elapsed) if pd.notna(elapsed) else 0.0
    warnings = []
    return _model_power(model, task, elapsed, warnings, unit)

# ---- 逐单机预测 ----
per_unit_rows = []
wide_obs, wide_pred, wide_base = {}, {}, {}
for unit in sorted(models):
    df = pd.read_csv(BASE / unit / "eval.csv", encoding="utf-8-sig")
    df = df[df["valid_power"] == True].copy()  # noqa: E712
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert("Asia/Shanghai")
    df["pred_W"] = [predict_row(unit, r) for _, r in df.iterrows()]
    df["err_W"] = df["pred_W"] - df["observed_power_W"]
    df["abs_err_W"] = df["err_W"].abs()
    df["unit"] = unit
    # 无状态基线：训练期全体中位（不区分开关机）
    base_const = float(models[unit]["stats"]["p50_W"])
    df["base_const_W"] = base_const
    df["base_err_W"] = base_const - df["observed_power_W"]
    per_unit_rows.append(df)
    s_obs = df.set_index("timestamp")["observed_power_W"]
    s_pred = df.set_index("timestamp")["pred_W"]
    s_base = df.set_index("timestamp")["base_const_W"]
    wide_obs[unit] = s_obs
    wide_pred[unit] = s_pred
    wide_base[unit] = s_base

long = pd.concat(per_unit_rows, ignore_index=True)
long.to_csv(OUT / "per_unit_minute_predictions.csv", index=False)

obs = pd.DataFrame(wide_obs).sort_index()
pred = pd.DataFrame(wide_pred).sort_index()
base = pd.DataFrame(wide_base).sort_index()
n_units = obs.notna().sum(axis=1)
obs_sum = obs.sum(axis=1, min_count=1)
pred_sum = pred.sum(axis=1, min_count=1)
base_sum = base.sum(axis=1, min_count=1)
any_active = pd.DataFrame({u: (long[long.unit == u].set_index("timestamp")["power_band"]
                               .isin(["active", "high"])) for u in models}).reindex(obs.index).any(axis=1)

tot = pd.DataFrame({
    "n_units_observed": n_units,
    "obs_W": obs_sum, "pred_W": pred_sum, "base_const_W": base_sum,
    "err_W": pred_sum - obs_sum, "base_err_W": base_sum - obs_sum,
    "any_active": any_active,
})
tot["rel_err_pct"] = np.where(tot["obs_W"] > 1.0, tot["err_W"] / tot["obs_W"] * 100, np.nan)
tot.to_csv(OUT / "total_load_per_minute.csv")

lines = []
def p(s=""):
    print(s)
    lines.append(str(s))

p("=" * 76)
p("SCS-01-01 全测试集逐分钟预测 vs 遥测（条件回放，冻结留出模型）")
p("=" * 76)
p(f"测试分钟 {len(tot)}（{tot.index.min()} → {tot.index.max()}），有观测日期 {tot.index.normalize().nunique()} 天")
p(f"单机数 25；每分钟可见单机数 中位 {int(n_units.median())} / 最小 {int(n_units.min())} / 最大 {int(n_units.max())}")
p("（电推进B/微波1A/相控阵/上注 在测试期大部分分钟缺测，合计口径只覆盖当时可见单机）")

p("\n--- 1. 整星可见负载合计：整体误差 ---")
def stats(err, label, mask=None):
    e = err if mask is None else err[mask]
    e = e.dropna()
    p(f"{label}: n={len(e)}  MAE={e.abs().mean():.3f} W  RMSE={np.sqrt((e**2).mean()):.3f} W  "
      f"偏置={e.mean():+.3f} W  |err| p95={e.abs().quantile(.95):.3f} W  max={e.abs().max():.3f} W")
stats(tot["err_W"], "模型（状态条件）")
stats(tot["base_err_W"], "基线·无状态训练常数")
stats(tot["err_W"], "模型·有单机工作分钟", tot["any_active"])
stats(tot["err_W"], "模型·全待机分钟", ~tot["any_active"])
rel = tot["rel_err_pct"].dropna()
p(f"相对误差（obs>1 W，n={len(rel)}）：MAE={rel.abs().mean():.2f}%  中位={rel.abs().median():.2f}%  "
  f"p95={rel.abs().quantile(.95):.2f}%  偏置={rel.mean():+.2f}%")
e_act = tot.loc[tot.any_active, "err_W"]
p(f"工作分钟能量：观测 {tot.loc[tot.any_active,'obs_W'].sum()/60:.1f} Wh，预测 {tot.loc[tot.any_active,'pred_W'].sum()/60:.1f} Wh，"
  f"相对偏差 {(tot.loc[tot.any_active,'pred_W'].sum()/tot.loc[tot.any_active,'obs_W'].sum()-1)*100:+.2f}%")

p("\n--- 2. 逐单机误差（全部测试分钟）---")
g = long.groupby("unit").agg(
    n=("err_W", "size"),
    MAE_W=("abs_err_W", "mean"),
    RMSE_W=("err_W", lambda s: np.sqrt((s**2).mean())),
    bias_W=("err_W", "mean"),
    max_abs_err_W=("abs_err_W", "max"),
    obs_mean_W=("observed_power_W", "mean"),
)
g["MAE_pct_of_mean"] = g["MAE_W"] / g["obs_mean_W"].replace(0, np.nan) * 100
g = g.sort_values("MAE_W", ascending=False)
p(g.round(3).to_string())
g.to_csv(OUT / "per_unit_metrics.csv")

p("\n--- 3. 逐日汇总（能量与平均偏移）---")
day = tot.groupby(tot.index.normalize()).agg(
    n_min=("obs_W", "size"),
    n_active_min=("any_active", "sum"),
    obs_Wh=("obs_W", lambda s: s.sum() / 60),
    pred_Wh=("pred_W", lambda s: s.sum() / 60),
    mean_err_W=("err_W", "mean"),
    MAE_W=("err_W", lambda s: s.abs().mean()),
    max_abs_err_W=("err_W", lambda s: s.abs().max()),
)
day["rel_err_pct"] = (day["pred_Wh"] / day["obs_Wh"] - 1) * 100
day = day.sort_values("rel_err_pct", key=lambda s: s.abs(), ascending=False)
p(day.round(2).to_string())
day.to_csv(OUT / "per_day_metrics.csv")

p("\n--- 4. 偏移最大的分钟（合计 |err| Top 15）---")
worst = tot.reindex(tot["err_W"].abs().sort_values(ascending=False).index).head(15)
p(worst[["n_units_observed", "obs_W", "pred_W", "err_W", "rel_err_pct", "any_active"]].round(2).to_string())
worst.to_csv(OUT / "worst_total_minutes.csv")

p("\n--- 5. 偏移最大的单机×分钟（|err| Top 20）---")
wu = long.reindex(long["abs_err_W"].sort_values(ascending=False).index).head(20)
p(wu[["timestamp", "unit", "power_band", "observed_power_W", "pred_W", "err_W"]].round(3).to_string(index=False))
wu.to_csv(OUT / "worst_unit_minutes.csv", index=False)

p("\n--- 6. 持续大偏移时段（合计 |err|>5 W 连续段，间隙>5分钟断开）---")
big = tot[tot["err_W"].abs() > 5.0]
if len(big):
    idx = big.index.to_series()
    ep = (idx.diff().dt.total_seconds() / 60 > 5).cumsum()
    for _, grp in big.groupby(ep):
        p(f"  {grp.index.min()} → {grp.index.max()}  {len(grp)} 分钟  "
          f"平均偏移 {grp['err_W'].mean():+.2f} W  最大 {grp['err_W'].abs().max():.2f} W  "
          f"观测均值 {grp['obs_W'].mean():.1f} W")
else:
    p("  无")

with open(OUT / "evaluation_summary.txt", "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")
print("\n[saved] per_unit_minute_predictions.csv / total_load_per_minute.csv / per_unit_metrics.csv / per_day_metrics.csv / worst_*.csv")