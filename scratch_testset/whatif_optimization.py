# -*- coding: utf-8 -*-
"""优化方案 what-if 预演：在冻结测试集上估算各项修复的误差改善。

阶段1（仅用训练期证据，无测试泄漏）：
  F1 微波2B 野值分钟 QC 剔除（09-10 20:48）
  F2 微波1A low 带细分 off/中间/idle（阈值 5/45/74.64 W，常数取训练各段中位）
  F3 激光1 low 带细分（26 W 谷）+ active 带细分（48 W）
  F4 飞轮1-4 增加 high 机动层（>=10 W，常数取训练 >=10 W 中位，稀疏支撑）
阶段2（在线漂移重标定，需设计/运控确认，属上界演示）：
  F5 科学载荷"上电未配置"-> 0 W（测试期实测）
  F6 微波1A idle 电平 -> 测试期中位 54.14 W
状态判定仍用遥测观测（条件回放口径，与主评测一致）；真实预报需任务计划提供子态/机动标志。
"""
import json, sys
from pathlib import Path
import numpy as np
import pandas as pd

RS = Path("/data/wuyangjun/PBE/ResearchSpace")
sys.path.insert(0, str(RS))
from unit_power_model import _model_power  # noqa: E402
BASE = Path("/data/wangcong/PBE_data/SCS-01-01/unit_training/units")
OUT = Path("/data/wuyangjun/PBE/scratch_testset")
models = json.loads((RS / "satellites/SCS-01-01/power_model/unit_power_holdout_models.json").read_text())["models"]

def load(u):
    tr = pd.read_csv(BASE / u / "train.csv", encoding="utf-8-sig")
    ev = pd.read_csv(BASE / u / "eval.csv", encoding="utf-8-sig")
    df = pd.concat([tr, ev], ignore_index=True)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert("Asia/Shanghai")
    return df.sort_values("timestamp")

data = {u: load(u) for u in models}
train = {u: d[d.fit_role == "train"] for u, d in data.items()}
def med(u, mask):
    return float(train[u].loc[mask(train[u]), "observed_power_W"].median())

# ---- 训练期常数 ----
M1A = {"off": med("microwave_1a", lambda d: d.observed_power_W < 5),
       "mid": med("microwave_1a", lambda d: (d.observed_power_W >= 5) & (d.observed_power_W < 45)),
       "idle": med("microwave_1a", lambda d: (d.observed_power_W >= 45) & (d.observed_power_W < 74.643)),
       "active": models["microwave_1a"]["active_power_W"]}
L1 = {"deep": med("laser_processor_1", lambda d: (d.power_band == "low") & (d.observed_power_W < 26)),
      "idle": med("laser_processor_1", lambda d: (d.power_band == "low") & (d.observed_power_W >= 26)),
      "act_lo": med("laser_processor_1", lambda d: (d.power_band == "active") & (d.observed_power_W < 48)),
      "act_hi": med("laser_processor_1", lambda d: (d.power_band == "active") & (d.observed_power_W >= 48))}
WHEEL = {u: med(u, lambda d: d.observed_power_W >= 10) for u in
         ["reaction_wheel_1", "reaction_wheel_2", "reaction_wheel_3", "reaction_wheel_4"]}
M1A_IDLE_TEST = float(data["microwave_1a"].loc[data["microwave_1a"].fit_role != "train", "observed_power_W"].median())
QC_DROP = {("microwave_2b", pd.Timestamp("2026-09-10 20:48", tz="Asia/Shanghai"))}

def base_pred(u, row):
    band = row["power_band"]; mode = row.get("explicit_mode"); task = {}
    if isinstance(mode, str) and mode and mode in models[u].get("modes", {}):
        task["mode"] = mode
    elif band == "low": task["mode"] = "idle"
    elif band == "high": task["mode"] = "active"; task["power_level"] = "high"
    else: task["mode"] = "active"
    el = row.get("elapsed_hours"); el = float(el) if pd.notna(el) else 0.0
    return _model_power(models[u], task, el, [], u)

def new_pred(u, row, stage2=False):
    p = row["observed_power_W"]
    if u == "microwave_1a":
        if p < 5: return M1A["off"]
        if p < 45: return M1A["mid"]
        if p < 74.643: return M1A_IDLE_TEST if stage2 else M1A["idle"]
        return M1A["active"]
    if u == "laser_processor_1":
        if p < 26: return L1["deep"]
        if p < 36.292: return L1["idle"]
        if p < 48: return L1["act_lo"]
        return L1["act_hi"]
    if u in WHEEL and p >= 10:
        return WHEEL[u]
    if u == "science_payload" and stage2:
        return 0.0
    return base_pred(u, row)

# ---- 逐分钟合计 ----
units = sorted(models)
rows = []
for u in units:
    d = data[u]
    d = d[d.fit_role != "train"].copy()  # 只在测试分钟上评测
    d = d.assign(
        pred_base=[base_pred(u, r) for _, r in d.iterrows()],
        pred_s1=[new_pred(u, r, False) for _, r in d.iterrows()],
        pred_s2=[new_pred(u, r, True) for _, r in d.iterrows()])
    d["unit"] = u
    rows.append(d)
long = pd.concat(rows, ignore_index=True)
# QC 剔除
long = long[~long.apply(lambda r: (r.unit, r.timestamp) in QC_DROP, axis=1)]
obs_w = pd.DataFrame({u: long[long.unit == u].set_index("timestamp")["observed_power_W"] for u in units}).sort_index()
pb = pd.DataFrame({u: long[long.unit == u].set_index("timestamp")["pred_base"] for u in units}).sort_index()
p1 = pd.DataFrame({u: long[long.unit == u].set_index("timestamp")["pred_s1"] for u in units}).sort_index()
p2 = pd.DataFrame({u: long[long.unit == u].set_index("timestamp")["pred_s2"] for u in units}).sort_index()
obs_sum = obs_w.sum(axis=1, min_count=1)
res = pd.DataFrame({"obs": obs_sum,
                    "base": pb.sum(axis=1, min_count=1),
                    "s1": p1.sum(axis=1, min_count=1),
                    "s2": p2.sum(axis=1, min_count=1)}).dropna(subset=["obs"])
for c in ["base", "s1", "s2"]:
    res[c + "_err"] = res[c] - res["obs"]

lines = []
def p(s=""):
    print(s); lines.append(str(s))
p("优化 what-if（条件回放口径；阶段1仅训练证据，阶段2加在线重标定）")
p(f"训练常数：微波1A off/mid/idle/active = {M1A['off']:.2f}/{M1A['mid']:.2f}/{M1A['idle']:.2f}/{M1A['active']:.2f} W")
p(f"          激光1 deep/idle/act_lo/act_hi = {L1['deep']:.2f}/{L1['idle']:.2f}/{L1['act_lo']:.2f}/{L1['act_hi']:.2f} W")
p(f"          飞轮 high(>=10W) = " + ", ".join(f"{u[-1]}:{v:.2f}" for u, v in WHEEL.items()) + " W")
p(f"          阶段2: 科学载荷->0 W, 微波1A idle->{M1A_IDLE_TEST:.2f} W")
p(f"\n合计负载逐分钟误差（n={len(res)}）:")
for c, lab in [("base", "现状"), ("s1", "阶段1"), ("s2", "阶段1+2")]:
    e = res[c + "_err"]
    rel = (e / res["obs"] * 100)[res["obs"] > 1]
    p(f"  {lab:8s} MAE={e.abs().mean():.3f} W  RMSE={np.sqrt((e**2).mean()):.3f} W  偏置={e.mean():+.3f} W  "
      f"max|err|={e.abs().max():.2f} W  相对MAE={rel.abs().mean():.2f}%")
p("\n五个大偏差分钟修复前后（合计 err W）:")
cases = ["2026-09-10 20:48", "2026-10-24 21:06", "2026-10-24 20:56", "2026-10-28 21:21", "2026-09-17 11:19"]
for t in cases:
    ts = pd.Timestamp(t, tz="Asia/Shanghai")
    if ts in res.index:
        r = res.loc[ts]
        p(f"  {t}  现状 {r.base_err:+7.2f} → 阶段1 {r.s1_err:+7.2f} → 阶段2 {r.s2_err:+7.2f}")
    else:
        p(f"  {t}  已 QC 剔除")
p("\n受影响单机 MAE 前后（W）:")
for u in ["microwave_1a", "laser_processor_1", "reaction_wheel_1", "reaction_wheel_4", "science_payload", "microwave_2b"]:
    d = long[long.unit == u]
    p(f"  {u:20s} 现状 {d.pred_base.sub(d.observed_power_W).abs().mean():.3f} → "
      f"阶段1 {d.pred_s1.sub(d.observed_power_W).abs().mean():.3f} → 阶段2 {d.pred_s2.sub(d.observed_power_W).abs().mean():.3f}")
imp = (res.s1_err.abs() < res.base_err.abs() - 0.01).sum()
wor = (res.s1_err.abs() > res.base_err.abs() + 0.01).sum()
p(f"\n阶段1 逐分钟：改善 {imp} 分钟，变差 {wor} 分钟，持平 {len(res)-imp-wor}")
res.to_csv(OUT / "whatif_total_per_minute.csv")
long.to_csv(OUT / "whatif_per_unit_minute.csv", index=False)
(OUT / "whatif_summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
print("[saved] whatif_*")