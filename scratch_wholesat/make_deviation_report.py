#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build a deviation report (HTML+SVG + markdown) from the per-minute CSVs."""
import json
from pathlib import Path
import numpy as np
import pandas as pd

OUT = Path("/data/wuyangjun/PBE/ResearchSpace/satellites/SCS-01-01/replay_benchmark/v3-fixed")
st = pd.read_csv(OUT / "deviation_soc_per_minute.csv")
iv = pd.read_csv(OUT / "deviation_power_per_minute.csv")
st["abs_soc"] = st["soc_error_pp"].abs()
iv["solar_err"] = iv["predicted_solar_W"] - iv["observed_solar_W"]
iv["load_err"] = iv["predicted_load_W"] - iv["observed_load_W"]


def svg_series(cid, kind, modes=("forcing_replay", "planning_replay")):
    if kind == "soc":
        d = st[st["case_id"] == cid]
        cols = {"observed": ("observed_soc_pct", "#333"),
                "forcing": None, "planning": None}
        series = [("observed", d[d["mode"] == "forcing_replay"][["t", "observed_soc_pct"]], "#333", "观测SOC")]
        for m, c, lab in [("forcing_replay", "#1f77b4", "forcing预测"), ("planning_replay", "#d62728", "planning预测")]:
            dd = d[d["mode"] == m][["t", "predicted_soc_pct"]]
            series.append((m, dd, c, lab))
        ylab = "SOC %"
    else:
        d = iv[(iv["case_id"] == cid) & (iv["mode"] == "planning_replay")]
        col = "predicted_solar_W" if kind == "solar" else "predicted_load_W"
        obs = "observed_solar_W" if kind == "solar" else "observed_load_W"
        series = [("obs", d[["t", obs]], "#333", "观测"), ("pred", d[["t", col]], "#d62728", "预测")]
        ylab = "W"
    # build svg
    W, Hh, L, R, T, B = 760, 260, 56, 16, 30, 40
    allv = []
    for _, dd, _, _ in series:
        allv += pd.to_numeric(dd.iloc[:, 1], errors="coerce").dropna().tolist()
    lo, hi = min(allv), max(allv)
    pad = (hi - lo) * 0.1 + 1e-6
    lo -= pad; hi += pad
    n = max(len(dd) for _, dd, _, _ in series)
    def X(i): return L + (W - L - R) * (i / max(1, n - 1))
    def Y(v): return T + (Hh - T - B) * (1 - (v - lo) / (hi - lo))
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{Hh}" font-family="sans-serif" font-size="11">']
    parts.append(f'<rect width="{W}" height="{Hh}" fill="#fff"/>')
    for gv in np.linspace(lo, hi, 5):
        parts.append(f'<line x1="{L}" y1="{Y(gv):.1f}" x2="{W-R}" y2="{Y(gv):.1f}" stroke="#eee"/>')
        parts.append(f'<text x="{L-6}" y="{Y(gv)+3:.1f}" text-anchor="end" fill="#666">{gv:.0f}</text>')
    for name, dd, c, lab in series:
        vals = pd.to_numeric(dd.iloc[:, 1], errors="coerce").tolist()
        pts = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in enumerate(vals) if pd.notna(v))
        dash = ' stroke-dasharray="4,3"' if name == "observed" or name == "obs" else ""
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{c}" stroke-width="2"{dash}/>')
    # x labels (first/last time HH:MM)
    ts = series[0][1]["t"].tolist()
    for i in [0, len(ts) - 1]:
        hh = str(ts[i])[11:16]
        parts.append(f'<text x="{X(i):.1f}" y="{Hh-B+16}" text-anchor="middle" fill="#666">{hh}</text>')
    lx = L + 8
    for name, dd, c, lab in series:
        parts.append(f'<rect x="{lx}" y="8" width="14" height="3" fill="{c}"/>')
        parts.append(f'<text x="{lx+18}" y="12" fill="#333">{lab}</text>')
        lx += 18 + len(lab) * 12 + 24
    parts.append(f'<text x="{L}" y="{Hh-6}" fill="#999">{cid} · {ylab}</text>')
    parts.append("</svg>")
    return "".join(parts)


def table_top(df, cols, n=10):
    h = "<table border=1 cellpadding=4 style='border-collapse:collapse;font-size:12px'><tr>" + "".join(f"<th>{c}</th>" for c in cols) + "</tr>"
    for r in df.head(n).itertuples():
        h += "<tr>" + "".join(f"<td>{getattr(r, c)}</td>" for c in cols) + "</tr>"
    return h + "</table>"


cases = [("CORE-S020", "soc", "混合相位+V-SOC量化:终端SOC差6.8pp"),
         ("CORE-S013", "load", "任务重构误判microwave转idle:负载少算222W"),
         ("CORE-S007", "solar", "太阳多项式低估出阴影充电尖峰:少算236W"),
         ("CORE-S005", "load", "背景负载骤降未建模:多算143W")]
html = ["<html><head><meta charset='utf-8'><title>PBE_pro 预测-遥测偏差分析</title></head><body style='font-family:sans-serif;max-width:820px;margin:20px auto'>"]
html.append("<h1>PBE_pro 修复后模型 vs 遥测:最大偏差点(完整测试集 82 core 窗口)</h1>")
html.append("<p>forcing SOC |err| mean 1.015 / p95 2.377 / max 6.676 pp;planning mean 0.917 / p95 2.423 / max 6.766 pp。"
            "planning 太阳 |err|(阳照)mean 45.3 / p95 157.4 / max 236.2 W;负载 |err| mean 22.1 / p95 86.4 / max 222.3 W。</p>")
for cid, kind, note in cases:
    html.append(f"<h2>{cid} — {note}</h2>")
    html.append(svg_series(cid, kind))
html.append("<h2>分层(planning SOC |err| 均值 pp)</h2>")
sp = st[st["mode"] == "planning_replay"]
html.append("<p>相位:mixed 2.013(max 6.766)> eclipse 1.341 > sun 0.719。负载:high 1.281 > low 0.752 ≈ medium 0.746。</p>")
html.append("<p>最差日期:2026-10-27(2.650)、11-01(1.638)、09-16(1.592)、10-23(1.573)、10-12(1.544)、10-25(1.522)。</p>")
html.append("<h2>根因归类</h2><ul>"
            "<li><b>任务重构误差</b>(回看 plan 与遥测不符):S013 microwave_2b 被误判 20:49 转 idle,实际持续高功率 → 负载少算 222W。</li>"
            "<li><b>背景负载变化未建模</b>(快照恒定):S005 背景 176→~50W 骤降 → 负载多算 143W。</li>"
            "<li><b>太阳代理低估充电尖峰</b>:S007/S010/S023 出阴影晨间窗口,多项式 P(0)≈378W 远低于观测代理~614W → 少算 236W。</li>"
            "<li><b>混合相位 + V-SOC 电压量化</b>:S020/S025/S013 终端 SOC 差 5.9–6.8pp。</li>"
            "<li><b>地影高负载 V-SOC 量化</b>:S073/S009/S058 终端 SOC 高估~4pp。</li></ul>")
html.append("<p>这些多为文档明示的结构性局限(回看任务、恒定背景、方案B代理、V-SOC条件标签)在特定点的体现,非本次修复的运行时逻辑 bug。</p>")
html.append("</body></html>")
(OUT / "deviation_report.html").write_text("".join(html), encoding="utf-8")
print("wrote", OUT / "deviation_report.html")