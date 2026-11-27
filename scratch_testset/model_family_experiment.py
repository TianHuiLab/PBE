# -*- coding: utf-8 -*-
"""建模函数族对比实验（仅训练期，episode 分组 5 折 CV）。

候选：常数 / 一次 / 二次（现项目候选）/ 指数趋近 a+b*exp(-t/tau)（新增，b 可负=上升/衰减）。
另做"关机尾分钟"实验：low 常值 vs 从末个 active 功率向 low 指数衰减（事件响应模板雏形）。
"""
import numpy as np
import pandas as pd
from pathlib import Path

BASE = Path("/data/wangcong/PBE_data/SCS-01-01/unit_training/units")
OUT = Path("/data/wuyangjun/PBE/scratch_testset")
UNITS = ["laser_processor_1", "laser_processor_2", "microwave_1b", "microwave_2b",
         "reaction_wheel_1", "reaction_wheel_4", "compute_nx1_f", "compute_nx1_g"]
TAUS = np.linspace(0.02, 1.5, 40)

def load_train(u):
    df = pd.read_csv(BASE / u / "train.csv", encoding="utf-8-sig")
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert("Asia/Shanghai")
    return df.sort_values("timestamp")

def fit_exp(t, y):
    best = None
    for tau in TAUS:
        X = np.column_stack([np.ones_like(t), np.exp(-t / tau)])
        ab, *_ = np.linalg.lstsq(X, y, rcond=None)
        sse = float(((X @ ab - y) ** 2).sum())
        if best is None or sse < best[0]:
            best = (sse, tau, ab)
    return best[1], best[2]

def pred_exp(t, tau, ab):
    return ab[0] + ab[1] * np.exp(-t / tau)

lines = []
def p(s=""):
    print(s); lines.append(str(s))

p("== 活动片段内形状：episode 分组 5 折 CV RMSE (W) ==")
p(f"{'unit':22s} {'n_act':>6s} {'常数':>8s} {'一次':>8s} {'二次':>8s} {'指数':>8s}  最优")
results = {}
for u in UNITS:
    df = load_train(u)
    act = df[(df.power_band == "active") & df.elapsed_hours.notna() & df.episode_id.notna()].copy()
    if len(act) < 50:
        continue
    eps = sorted(act.episode_id.unique())
    fold = {e: i % 5 for i, e in enumerate(eps)}
    act["fold"] = act.episode_id.map(fold)
    t = act.elapsed_hours.to_numpy(float); y = act.observed_power_W.to_numpy(float)
    folds = act.fold.to_numpy()
    errs = {k: [] for k in ["const", "lin", "quad", "exp"]}
    for f in range(5):
        trm, tem = folds != f, folds == f
        tt, yy, te = t[trm], y[trm], t[tem]
        errs["const"].append(np.full(tem.sum(), np.median(yy)))
        for deg, key in [(1, "lin"), (2, "quad")]:
            c = np.polynomial.polynomial.polyfit(tt, yy, deg)
            errs[key].append(np.polynomial.polynomial.polyval(te, c))
        tau, ab = fit_exp(tt, yy)
        errs["exp"].append(pred_exp(te, tau, ab))
    rmse = {k: float(np.sqrt(np.mean((np.concatenate(v) - y) ** 2))) for k, v in errs.items()}
    best = min(rmse, key=rmse.get)
    results[u] = rmse
    p(f"{u:22s} {len(act):6d} {rmse['const']:8.3f} {rmse['lin']:8.3f} {rmse['quad']:8.3f} {rmse['exp']:8.3f}  {best}")

p("\n== 关机尾分钟（active 结束后 ≤4 分钟内的 low 观测）：low 常值 vs 指数衰减模板 ==")
for u in ["laser_processor_1", "laser_processor_2", "microwave_1b"]:
    df = load_train(u)
    low_const = float(df[df.power_band == "low"].observed_power_W.median())
    act = df[df.power_band == "active"]
    ep = (act.timestamp.diff().dt.total_seconds() / 60 > 5).cumsum()
    tails_t, tails_y, tails_plast = [], [], []
    for _, g in act.groupby(ep):
        te = g.timestamp.iloc[-1]; plast = float(g.observed_power_W.iloc[-1])
        after = df[(df.timestamp > te) & (df.timestamp <= te + pd.Timedelta(minutes=4))
                   & (df.power_band == "low")]
        after = after[after.timestamp.diff().dt.total_seconds().fillna(60) <= 90]
        for _, r in after.iterrows():
            dt = (r.timestamp - te).total_seconds() / 3600
            tails_t.append(dt); tails_y.append(float(r.observed_power_W)); tails_plast.append(plast)
    if len(tails_y) < 20:
        p(f"{u}: 尾样本不足 n={len(tails_y)}"); continue
    tt = np.array(tails_t); yy = np.array(tails_y); pl = np.array(tails_plast)
    m0 = np.full_like(yy, low_const)
    best = None
    for tau in TAUS:
        pred = low_const + (pl - low_const) * np.exp(-tt / tau)
        sse = float(((pred - yy) ** 2).sum())
        if best is None or sse < best[0]:
            best = (sse, tau, pred)
    mae0, mae1 = np.abs(m0 - yy).mean(), np.abs(best[2] - yy).mean()
    p(f"{u:22s} n={len(yy):4d}  low常值 MAE={mae0:.3f} W  指数衰减(tau={best[1]:.2f}h) MAE={mae1:.3f} W  改善 {(1-mae1/mae0)*100:.0f}%")

(OUT / "model_family_cv.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
print("[saved] model_family_cv.txt")