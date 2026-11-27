#!/usr/bin/env python3
"""Generate two standalone PBE_Pro showcase HTML pages from benchmark outputs.

Sources (read-only):
  satellites/SCS-01-01/replay_benchmark/v2-socfloor40/
  satellites/YJ-3D/replay_benchmark/v1-socfloor40/
Outputs:
  <workspace>/展示页面/云尖星_PBE_Pro_结果展示.html
  <workspace>/展示页面/三体01星_PBE_Pro_结果展示.html
No external CSS/JS/data files are required by the generated pages.
"""

from __future__ import annotations

import csv
import html
import json
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
WS = HERE.parent
SCS = HERE / "satellites" / "SCS-01-01" / "replay_benchmark" / "v2-socfloor40"
YJ = HERE / "satellites" / "YJ-3D" / "replay_benchmark" / "v1-socfloor40"
OUT = WS / "展示页面"

MODES = ("forcing_replay", "planning_replay")
MODE_CN = {"forcing_replay": "forcing_replay", "planning_replay": "planning_replay"}
COLORS = {"forcing_replay": "#2563eb", "planning_replay": "#0d9488"}


def esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


def num(value: Any, digits: int = 4) -> str:
    if value is None or value == "":
        return "—"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return esc(value)
    return f"{v:,.{digits}f}"


def metric(core: dict, mode: str, key: str, detail: bool = False) -> float:
    if detail:
        return float(core[mode]["metric_detail"][key]["date_equal_mean"])
    return float(core[mode]["metrics"][key])


def ci(core: dict, mode: str, key: str) -> tuple[float, float] | None:
    boot = core[mode]["metric_detail"].get(key, {}).get("date_cluster_bootstrap")
    if not boot:
        return None
    return float(boot["lower"]), float(boot["upper"])


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


# ---------- SVG helpers -------------------------------------------------

def svg_group_bars(
    rows: list[tuple[str, float, float]], unit: str, *, width: int = 980, row_h: int = 62
) -> str:
    """rows: (label, forcing_value, planning_value)."""
    left, right, top = 300, 940, 62
    height = top + len(rows) * row_h + 30
    scale = max([max(a, b) for _, a, b in rows] + [1e-12])
    out = [
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="forcing 与 planning 指标对比">',
        f'<text x="20" y="30" class="svg-title">指标对比（单位：{esc(unit)}，数值越小越好）</text>',
    ]
    lx = right - 240
    for name, color in (("forcing", COLORS["forcing_replay"]), ("planning", COLORS["planning_replay"])):
        out.append(f'<rect x="{lx}" y="18" width="14" height="12" rx="2" fill="{color}"/>')
        out.append(f'<text x="{lx + 19}" y="29" class="svg-legend">{name}</text>')
        lx += 110
    for i, (label, a, b) in enumerate(rows):
        y = top + i * row_h
        out.append(
            f'<text x="{left - 12}" y="{y + 22}" text-anchor="end" class="svg-label">{esc(label)}</text>'
        )
        for j, (value, color) in enumerate(
            ((a, COLORS["forcing_replay"]), (b, COLORS["planning_replay"]))
        ):
            by = y + j * 24
            bw = max(2, (right - left) * value / scale)
            out.append(
                f'<rect x="{left}" y="{by}" width="{bw:.1f}" height="17" rx="3" fill="{color}" opacity="0.88"/>'
            )
            out.append(
                f'<text x="{left + bw + 8:.1f}" y="{by + 13}" class="svg-value">{num(value, 4)}</text>'
            )
    out.append("</svg>")
    return "".join(out)


def svg_line(
    categories: list[str],
    series: list[tuple[str, list[float], str, bool]],
    y_label: str,
    *,
    floor: float | None = None,
    width: int = 980,
    height: int = 360,
    y_fmt: str = ".3f",
) -> str:
    left, right, top, bottom = 78, 950, 72, 300
    values = [v for _, vals, _, _ in series for v in vals if v is not None]
    if floor is not None:
        values.append(floor)
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        pad = max(abs(hi) * 0.05, 1e-4)
        lo, hi = lo - pad, hi + pad
    else:
        pad = (hi - lo) * 0.08
        lo, hi = lo - pad, hi + pad
    n = len(categories)
    x_at = lambda i: left + (right - left) * (i / max(n - 1, 1))
    y_at = lambda v: bottom - (bottom - top) * (v - lo) / (hi - lo)

    out = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{esc(y_label)}折线图">',
        f'<text x="20" y="30" class="svg-title">{esc(y_label)}</text>',
    ]
    for tick in range(5):
        value = lo + (hi - lo) * tick / 4
        y = y_at(value)
        out.append(f'<line x1="{left}" x2="{right}" y1="{y:.1f}" y2="{y:.1f}" stroke="#e2e8f0"/>')
        out.append(
            f'<text x="{left - 10}" y="{y + 4:.1f}" text-anchor="end" class="svg-axis">{value:{y_fmt}}</text>'
        )
    if floor is not None:
        y = y_at(floor)
        out.append(
            f'<line x1="{left}" x2="{right}" y1="{y:.1f}" y2="{y:.1f}" stroke="#dc2626" '
            f'stroke-width="2" stroke-dasharray="6 4"/>'
        )
        out.append(f'<text x="{right - 4}" y="{y - 7:.1f}" text-anchor="end" class="svg-floor">SOC 运营下限 40%</text>')
    out.append(f'<line x1="{left}" x2="{right}" y1="{bottom}" y2="{bottom}" stroke="#94a3b8"/>')

    step = max(1, n // 10)
    for i, cat in enumerate(categories):
        if i % step == 0 or i == n - 1:
            out.append(
                f'<text x="{x_at(i):.1f}" y="{bottom + 20}" text-anchor="middle" class="svg-axis">{esc(cat)}</text>'
            )
    for name, vals, color, dashed in series:
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        # Break polylines at missing samples instead of bridging unobserved gaps.
        segments: list[list[tuple[int, float]]] = []
        current: list[tuple[int, float]] = []
        for i, v in enumerate(vals):
            if v is None:
                if current:
                    segments.append(current)
                    current = []
            else:
                current.append((i, v))
        if current:
            segments.append(current)
        for segment in segments:
            if len(segment) > 1:
                pts = " ".join(f"{x_at(i):.1f},{y_at(v):.1f}" for i, v in segment)
                out.append(
                    f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2.4"{dash}/>'
                )
            for i, v in segment:
                if n <= 22 or i % max(1, n // 12) == 0:
                    out.append(f'<circle cx="{x_at(i):.1f}" cy="{y_at(v):.1f}" r="2.6" fill="{color}"/>')
    lx, ly = left, height - 18
    for name, _, color, dashed in series:
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        out.append(f'<line x1="{lx}" x2="{lx + 22}" y1="{ly - 4}" y2="{ly - 4}" stroke="{color}" stroke-width="2.4"{dash}/>')
        out.append(f'<text x="{lx + 28}" y="{ly}" class="svg-legend">{esc(name)}</text>')
        lx += 40 + len(name) * 13
    out.append("</svg>")
    return "".join(out)


def svg_line_report(
    categories: list[str],
    series: list[tuple[str, list[float], str, bool]],
    title: str,
    *,
    y_label: str = "",
    time_range: str = "",
    floor: float | None = None,
    y_fmt: str = ".3f",
    width: int = 1040,
    height: int = 300,
) -> str:
    """Render a line chart in the style of the YJ-3D 45-minute case report."""
    left, right, top, bottom = 78, 1018, 52, 246
    values = [v for _, vals, _, _ in series for v in vals if v is not None]
    if floor is not None:
        values.append(floor)
    if not values:
        values = [0.0, 1.0]
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        pad = max(abs(hi) * 0.05, 1e-4)
        lo, hi = lo - pad, hi + pad
    else:
        pad = (hi - lo) * 0.08
        lo, hi = lo - pad, hi + pad
    n = len(categories)
    x_at = lambda i: left + (right - left) * (i / max(n - 1, 1))
    y_at = lambda v: bottom - (bottom - top) * (v - lo) / (hi - lo)

    out = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{esc(title)}">',
        f'<rect width="100%" height="100%" fill="#ffffff"/>',
        f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" stroke="#455a64"/>',
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" stroke="#455a64"/>',
        f'<text x="{left}" y="24" font-size="18" font-weight="600" fill="#263238">{esc(title)}</text>',
    ]
    if y_label:
        mid = (top + bottom) / 2.0
        out.append(
            f'<text x="8" y="{mid:.1f}" text-anchor="middle" '
            f'transform="rotate(-90 8 {mid:.1f})" font-size="12" fill="#455a64">{esc(y_label)}</text>'
        )
    for tick in range(5):
        value = lo + (hi - lo) * tick / 4
        y = y_at(value)
        out.append(
            f'<line x1="{left}" x2="{right}" y1="{y:.1f}" y2="{y:.1f}" stroke="#eceff1"/>'
        )
        out.append(
            f'<text x="{left - 8}" y="{y + 4:.1f}" text-anchor="end" '
            f'font-size="11" fill="#546e7a">{value:{y_fmt}}</text>'
        )
    if floor is not None:
        y = y_at(floor)
        out.append(
            f'<line x1="{left}" x2="{right}" y1="{y:.1f}" y2="{y:.1f}" '
            f'stroke="#d32f2f" stroke-width="2" stroke-dasharray="8 6"/>'
        )
        out.append(
            f'<text x="{left + 8}" y="{y - 8:.1f}" font-size="12" '
            f'fill="#c62828">SOC = {floor * 100:.0f}% · 运营下限</text>'
        )
    if n:
        tick_idx = sorted({0, n // 4, n // 2, (3 * n) // 4, n - 1})
        for i in tick_idx:
            out.append(
                f'<text x="{x_at(i):.1f}" y="{bottom + 22}" text-anchor="middle" '
                f'font-size="11" fill="#546e7a">{esc(categories[i])}</text>'
            )
    # Legend at the top of the plot, wrapping into rows for long chart titles.
    lx, ly = left + 12, top - 14
    per_row = 0
    max_x = right - 12
    for name, _, color, dashed in series:
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        approx = 16 + len(name) * 12
        if lx + approx > max_x and per_row:
            lx = left + 12
            ly += 18
            per_row = 0
        out.append(
            f'<line x1="{lx}" x2="{lx + 14}" y1="{ly - 4}" y2="{ly - 4}" '
            f'stroke="{color}" stroke-width="2"{dash}/>'
        )
        out.append(
            f'<text x="{lx + 19}" y="{ly}" font-size="11" fill="#37474f">{esc(name)}</text>'
        )
        lx += approx + 12
        per_row += 1
    for _, vals, color, dashed in series:
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        segments: list[list[tuple[int, float]]] = []
        current: list[tuple[int, float]] = []
        for i, v in enumerate(vals):
            if v is None:
                if current:
                    segments.append(current)
                    current = []
            else:
                current.append((i, v))
        if current:
            segments.append(current)
        for segment in segments:
            if len(segment) > 1:
                pts = " ".join(f"{x_at(i):.1f},{y_at(v):.1f}" for i, v in segment)
                out.append(
                    f'<polyline points="{pts}" fill="none" stroke="{color}" '
                    f'stroke-width="1.8" stroke-linejoin="round"{dash}/>'
                )
            else:
                i, v = segment[0]
                out.append(
                    f'<circle cx="{x_at(i):.1f}" cy="{y_at(v):.1f}" r="2" fill="{color}"/>'
                )
    if time_range:
        out.append(
            f'<text x="{right}" y="{height - 18}" text-anchor="end" '
            f'font-size="11" fill="#546e7a">{esc(time_range)}</text>'
        )
    out.append("</svg>")
    return "".join(out)


def curve_time_range(rows: list[dict[str, str]]) -> str:
    stamps = [r.get("t_start", "") for r in rows if r.get("t_start")]
    ends = [r.get("t_end", "") for r in rows if r.get("t_end")]
    if not stamps:
        return ""
    first = min(stamps).replace("T", " ")[:16]
    last = max(ends or stamps).replace("T", " ")[:16]
    return f"{first} → {last}"


def curve_y_label(title: str) -> str:
    if "SOC" in title and "误差" not in title:
        return "SOC"
    if "误差曲线" in title:
        return "误差原值"
    if "（" in title and "）" in title:
        return title[title.rfind("（") + 1:-1]
    return ""


def svg_segments(label: str, counts: dict[str, int], palette: dict[str, str]) -> str:
    total = max(sum(counts.values()), 1)
    width, left, right = 980, 190, 930
    out = [
        f'<svg viewBox="0 0 {width} 74" role="img" aria-label="{esc(label)}分布">',
        f'<text x="20" y="34" class="svg-label">{esc(label)}</text>',
    ]
    x = left
    for key, value in counts.items():
        w = (right - left) * value / total
        color = palette.get(key, "#94a3b8")
        out.append(f'<rect x="{x:.1f}" y="18" width="{w:.1f}" height="28" rx="3" fill="{color}" opacity="0.9"/>')
        if w > 46:
            out.append(
                f'<text x="{x + w / 2:.1f}" y="37" text-anchor="middle" class="svg-seg">{esc(key)} {value}</text>'
            )
        x += w
    out.append(
        f'<text x="{right}" y="64" text-anchor="end" class="svg-tiny">合计 {sum(counts.values())}</text>'
    )
    out.append("</svg>")
    return "".join(out)


# ---------- HTML helpers ------------------------------------------------

CSS = """
:root{--bg:#f4f7fb;--surface:#ffffff;--ink:#0f172a;--muted:#64748b;--line:#dbe3ee;
--blue:#2563eb;--teal:#0d9488;--amber:#b45309;--red:#dc2626;--soft:#eef4ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:"Segoe UI","Microsoft YaHei","PingFang SC",sans-serif;line-height:1.6}
.deck{max-width:1240px;margin:0 auto;padding:28px 24px 64px}
.hero{background:linear-gradient(120deg,#eef4ff 0%,#f0fdfa 100%);border:1px solid #d8e5f5;border-radius:20px;padding:34px 38px}
.hero .eyebrow{display:flex;flex-wrap:wrap;gap:10px;margin-bottom:14px}
.chip{display:inline-block;background:#fff;border:1px solid #cbd9ec;color:#334155;border-radius:999px;padding:4px 12px;font-size:12px;font-weight:600}
.hero h1{margin:0 0 10px;font-size:32px;letter-spacing:.3px;line-height:1.28}
.hero p{margin:0;color:#475569;max-width:920px}
.hero-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:24px}
.hero-cell{background:#ffffffcc;border:1px solid #dbe6f3;border-radius:12px;padding:12px 16px}
.hero-cell b{display:block;color:var(--muted);font-size:12px;font-weight:600}
.hero-cell span{font-size:20px;font-weight:700}
nav.toc{display:flex;flex-wrap:wrap;gap:8px;margin:20px 0 8px}
nav.toc a{text-decoration:none;color:#1e40af;background:#fff;border:1px solid #dbe6f3;border-radius:999px;padding:6px 14px;font-size:13px}
nav.toc a:hover{border-color:#93b4fc;background:#eff6ff}
section{background:var(--surface);border:1px solid var(--line);border-radius:16px;padding:24px 26px;margin:18px 0;box-shadow:0 2px 12px rgba(15,23,42,.035)}
h2{margin:0 0 16px;font-size:21px;display:flex;align-items:center;gap:10px}
h2:before{content:"";width:5px;height:20px;border-radius:3px;background:var(--blue)}
h3{margin:22px 0 8px;font-size:16px}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}
.kpi{border:1px solid var(--line);border-radius:14px;padding:16px;background:#fbfdff}
.kpi b{display:block;font-size:12px;color:var(--muted);font-weight:600}
.kpi .v{font-size:26px;font-weight:750;line-height:1.25;margin:6px 0 2px}
.kpi .s{font-size:12px;color:var(--muted)}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:22px}
.fact{background:#f8fafc;border-left:3px solid #93b4fc;border-radius:8px;padding:12px 16px;margin:10px 0}
.fact b{display:block;margin-bottom:4px}
.note{background:#fffbeb;border-left:4px solid var(--amber);border-radius:8px;padding:12px 16px;margin:14px 0}
.warn{background:#fff1f2;border-left:4px solid var(--red);border-radius:8px;padding:12px 16px;margin:14px 0}
.ok{background:#f0fdfa;border-left:4px solid var(--teal);border-radius:8px;padding:12px 16px;margin:14px 0}
table{border-collapse:collapse;width:100%;font-size:13px;margin:12px 0}
th,td{border-bottom:1px solid #e6edf5;padding:9px 10px;text-align:left;vertical-align:top}
th{background:#f1f5f9;color:#334155;font-weight:650}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
tbody tr:hover{background:#f8fbff}
code{background:#eef2f7;border-radius:4px;padding:2px 5px;font-size:12px;color:#334155}
.svg-wrap{background:#fbfdff;border:1px solid #e6edf5;border-radius:12px;padding:10px 14px;margin:14px 0;overflow-x:auto}
svg{display:block;width:100%;height:auto}
.svg-title{font-size:16px;font-weight:700;fill:#0f172a}
.svg-label{font-size:13px;fill:#334155}
.svg-tiny{font-size:10px;fill:#64748b}
.svg-value{font-size:11px;fill:#1e293b}
.svg-axis{font-size:11px;fill:#64748b}
.svg-legend{font-size:12px;fill:#334155}
.svg-floor{font-size:11px;font-weight:700;fill:#dc2626}
.svg-seg{font-size:11px;font-weight:600;fill:#ffffff}
details.curve-group{border:1px solid var(--line);border-radius:12px;background:#fbfdff;margin:12px 0;overflow:hidden}
details.curve-group>summary{cursor:pointer;padding:12px 16px;font-weight:650;background:#f1f5f9;color:#1e293b;list-style:none}
details.curve-group>summary::-webkit-details-marker{display:none}
details.curve-group>summary:before{content:"▸ ";color:#2563eb}
details.curve-group[open]>summary:before{content:"▾ "}
details.curve-group[open]>summary{border-bottom:1px solid var(--line)}
.curve-body{padding:4px 14px 14px}
.curve-count{float:right;color:var(--muted);font-size:12px;font-weight:500}
.curve-intro{font-size:12px;color:var(--muted);margin:8px 0 0}
.reading{display:grid;grid-template-columns:repeat(2,1fr);gap:14px}
.reading article{border:1px solid var(--line);border-radius:12px;padding:14px 16px;background:#fbfdff}
.reading h4{margin:0 0 6px;font-size:14px;color:#1e40af}
.reading p{margin:0;font-size:13px;color:#334155}
footer{color:var(--muted);font-size:12px;margin-top:26px;padding:0 6px}
footer code{word-break:break-all}
@media (max-width:900px){.hero-grid,.kpis{grid-template-columns:repeat(2,1fr)}.cols,.reading{grid-template-columns:1fr}.hero h1{font-size:26px}}
@media print{body{background:#fff}.deck{max-width:none;padding:0}nav.toc{display:none}section{box-shadow:none;break-inside:avoid}.hero{border-radius:0}details.curve-group>summary{background:#eef2f7}details.curve-body{display:block!important}}
"""


def page(title: str, hero: str, toc: list[tuple[str, str]], body: str, footer: str) -> str:
    links = "".join(f'<a href="#{anchor}">{esc(label)}</a>' for anchor, label in toc)
    return (
        "<!doctype html>\n<html lang=\"zh-CN\">\n<head>\n<meta charset=\"utf-8\">\n"
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{esc(title)}</title>\n<style>{CSS}</style>\n</head>\n<body><div class=\"deck\">\n"
        f'<header class="hero">{hero}</header>\n'
        f'<nav class="toc">{links}</nav>\n<main>{body}</main>\n'
        f"<footer>{footer}</footer>\n</div></body>\n</html>\n"
    )


def section(anchor: str, title: str, content: str) -> str:
    return f'<section id="{anchor}"><h2>{esc(title)}</h2>{content}</section>'


def table(headers: list[str], rows: list[list[str]], numeric_from: int = 1) -> str:
    head = "".join(
        f'<th class="{"num" if i >= numeric_from else ""}">{esc(h)}</th>' for i, h in enumerate(headers)
    )
    body = "".join(
        "<tr>"
        + "".join(
            f'<td class="{"num" if i >= numeric_from else ""}">{cell}</td>'
            for i, cell in enumerate(row)
        )
        + "</tr>"
        for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def case_curves(path: Path, *, floor: float = 0.4, battery: bool = False) -> tuple[str, str]:
    """Return (SOC SVG, optional battery SVG) from one case prediction_curves.csv."""
    rows = [
        r
        for r in load_csv(path)
        if r["sample_kind"] in {"initial", "state_end"} and r["mode"] in MODES
    ]
    times: list[str] = []
    for r in rows:
        t = r["t_start"][11:16]
        if t not in times:
            times.append(t)
    series = []
    for mode in MODES:
        mr = {r["t_start"][11:16]: r for r in rows if r["mode"] == mode}
        series.append(
            (
                f"预测 SOC · {mode}",
                [float(mr[t]["predicted_soc"]) if t in mr else None for t in times],
                COLORS[mode],
                False,
            )
        )
    series.append(
        (
            "观测 SOC · TMD019/V-SOC（条件标签）",
            [
                float(next(r for r in rows if r["t_start"][11:16] == t)["observed_soc"])
                for t in times
            ],
            "#334155",
            True,
        )
    )
    soc_svg = svg_line_report(
        times, series, "案例 SOC 曲线（纵轴为 SOC 比例）", floor=floor, y_fmt=".2f",
        y_label="SOC", time_range=curve_time_range(rows),
    )
    bat_svg = ""
    if battery:
        mode = "planning_replay"
        mr = {r["t_start"][11:16]: r for r in rows if r["mode"] == mode}
        bseries = [
            (
                "预测：蓄电池 40% floor 以上可用电量",
                [float(mr[t]["predicted_battery_available_energy_kWh"]) if t in mr else None for t in times],
                COLORS[mode],
                False,
            ),
            (
                "观测：蓄电池 40% floor 以上可用电量",
                [float(mr[t]["observed_battery_available_energy_kWh"]) if t in mr else None for t in times],
                "#334155",
                True,
            ),
        ]
        bat_svg = svg_line_report(
            times,
            bseries,
            "蓄电池可用电量曲线（kWh，太阳阵功率/能量另列，不相加）",
            y_fmt=".3f",
            y_label="kWh",
            time_range=curve_time_range(rows),
        )
    return soc_svg, bat_svg


# ---------- Full parameter curve gallery --------------------------------

FIELD_LABELS = {
    "soc": "SOC 比例",
    "remaining_Ah": "剩余容量（Ah）",
    "remaining_nominal_kWh": "剩余标称能量（kWh）",
    "available_to_floor_Ah": "下限以上可用 Ah",
    "available_to_floor_nominal_kWh": "下限以上可用 kWh（标称）",
    "battery_available_energy_kWh": "下限以上可用电量（kWh）",
    "battery_available_energy_Wh": "下限以上可用电量（Wh）",
    "battery_available_Ah": "下限以上可用 Ah",
    "solar_power_W": "太阳功率（W）",
    "solar_array_available_power_W": "太阳阵可用功率（W）",
    "solar_array_available_energy_step_Wh": "太阳阵逐步可用能量（Wh/step）",
    "total_load_W": "总负载功率（W）",
    "battery_charge_bus_W": "电池充电功率（W）",
    "battery_discharge_to_bus_W": "电池放电功率（W）",
    "task_unit_power_sum_W": "任务单机功率合计（W）",
    "bcr_power_raw_W": "BCR 原始功率（W）",
}


def pretty_field(key: str) -> str:
    base = key.replace("signed_error_", "").replace("predicted_", "").replace("observed_", "")
    if base in FIELD_LABELS:
        return FIELD_LABELS[base]
    if base.startswith("unit_power_"):
        unit = base[len("unit_power_"): -2] if base.endswith("_W") else base[len("unit_power_"):]
        return f"单机功率 · {unit}（W）"
    return base


def add_spec(
    bucket: list[dict],
    headers: set[str],
    title: str,
    fields: list[tuple[str, str, str, bool, str | None]],
    *,
    y_fmt: str = ".3f",
    floor: float | None = None,
    note: str = "",
) -> None:
    if any(key in headers for key, _, _, _, _ in fields):
        bucket.append({"title": title, "fields": fields, "y_fmt": y_fmt, "floor": floor, "note": note})


def curve_specs(headers: set[str]) -> list[tuple[str, list[dict]]]:
    blue, teal, observed = COLORS["forcing_replay"], COLORS["planning_replay"], "#334155"
    amber, purple = "#b45309", "#7c3aed"

    def p(key: str, mode: str, color: str) -> tuple[str, str, str, bool, str | None]:
        return (key, f"预测 · {mode}", color, False, mode)

    def o(key: str, label: str = "观测") -> tuple[str, str, str, bool, str | None]:
        return (key, label, observed, True, None)

    state: list[dict] = []
    add_spec(state, headers, "SOC（40% 运营下限）",
             [p("predicted_soc", "forcing", blue), p("predicted_soc", "planning", teal),
              o("observed_soc", "观测 · TMD019/V-SOC 条件标签")],
             y_fmt=".2f", floor=0.4,
             note="SOC 是条件标签；红色虚线为 40% 运营下限，不是电池设计最小容量。")
    add_spec(state, headers, pretty_field("remaining_Ah"),
             [p("predicted_remaining_Ah", "forcing", blue), p("predicted_remaining_Ah", "planning", teal), o("observed_remaining_Ah")])
    add_spec(state, headers, pretty_field("remaining_nominal_kWh"),
             [p("predicted_remaining_nominal_kWh", "forcing", blue), p("predicted_remaining_nominal_kWh", "planning", teal), o("observed_remaining_nominal_kWh")])
    add_spec(state, headers, pretty_field("available_to_floor_Ah"),
             [p("predicted_available_to_floor_Ah", "forcing", blue), p("predicted_available_to_floor_Ah", "planning", teal), o("observed_available_to_floor_Ah")])
    add_spec(state, headers, pretty_field("available_to_floor_nominal_kWh"),
             [p("predicted_available_to_floor_nominal_kWh", "forcing", blue), p("predicted_available_to_floor_nominal_kWh", "planning", teal), o("observed_available_to_floor_nominal_kWh")])
    add_spec(state, headers, pretty_field("battery_available_energy_kWh"),
             [p("predicted_battery_available_energy_kWh", "forcing", blue), p("predicted_battery_available_energy_kWh", "planning", teal),
              o("observed_battery_available_energy_kWh"), ("battery_available_energy_kWh", "policy 派生列（= 预测）", amber, True, None)])
    add_spec(state, headers, pretty_field("battery_available_energy_Wh"),
             [p("predicted_battery_available_energy_Wh", "forcing", blue), p("predicted_battery_available_energy_Wh", "planning", teal),
              o("observed_battery_available_energy_Wh"), ("battery_available_energy_Wh", "policy 派生列（= 预测）", amber, True, None)])
    add_spec(state, headers, pretty_field("battery_available_Ah"),
             [p("predicted_battery_available_Ah", "forcing", blue), p("predicted_battery_available_Ah", "planning", teal),
              o("observed_battery_available_Ah"), ("battery_available_Ah", "policy 派生列（= 预测）", amber, True, None)])

    power: list[dict] = []
    solar_fields = [p("predicted_solar_power_W", "forcing", blue), p("predicted_solar_power_W", "planning", teal),
                    o("observed_solar_power_W")]
    if "observed_bcr_power_raw_W" in headers:
        solar_fields.append(("observed_bcr_power_raw_W", "观测 · BCR 原始功率", purple, True, None))
    add_spec(power, headers, "太阳功率（W）", solar_fields,
             note="YJ-3D 的太阳参考为 BCR 输出；forcing 档强制实际 BCR 输出。")
    add_spec(power, headers, pretty_field("solar_array_available_power_W"),
             [p("predicted_solar_array_available_power_W", "forcing", blue),
              p("predicted_solar_array_available_power_W", "planning", teal),
              o("observed_solar_array_available_power_W"),
              ("solar_array_available_power_W", "policy 派生列（= 预测）", amber, True, None)],
             note="太阳阵母线侧可用功率，与蓄电池存储能量单位/边界不同，不相加。")
    add_spec(power, headers, pretty_field("total_load_W"),
             [p("predicted_total_load_W", "forcing", blue), p("predicted_total_load_W", "planning", teal), o("observed_total_load_W")])
    add_spec(power, headers, pretty_field("battery_charge_bus_W"),
             [p("predicted_battery_charge_bus_W", "forcing", blue), p("predicted_battery_charge_bus_W", "planning", teal), o("observed_battery_charge_bus_W")])
    add_spec(power, headers, pretty_field("battery_discharge_to_bus_W"),
             [p("predicted_battery_discharge_to_bus_W", "forcing", blue), p("predicted_battery_discharge_to_bus_W", "planning", teal), o("observed_battery_discharge_to_bus_W")])
    add_spec(power, headers, pretty_field("task_unit_power_sum_W"),
             [p("predicted_task_unit_power_sum_W", "forcing", blue), p("predicted_task_unit_power_sum_W", "planning", teal), o("observed_task_unit_power_sum_W")])

    energy: list[dict] = []
    add_spec(energy, headers, pretty_field("solar_array_available_energy_step_Wh"),
             [p("predicted_solar_array_available_energy_step_Wh", "forcing", blue),
              p("predicted_solar_array_available_energy_step_Wh", "planning", teal),
              o("observed_solar_array_available_energy_step_Wh"),
              ("solar_array_available_energy_step_Wh", "policy 派生列（= 预测）", amber, True, None)],
             note="逐步能量 = 功率 × duration_s / 3600；为母线侧供电能力，不与电池电量相加。")

    units: list[dict] = []
    for key in sorted(k for k in headers if k.startswith("predicted_unit_power_") and k.endswith("_W")):
        observed_key = key.replace("predicted_", "observed_", 1)
        add_spec(units, headers, pretty_field(key),
                 [p(key, "forcing", blue), p(key, "planning", teal), o(observed_key)])

    errors: list[dict] = []
    for key in sorted(k for k in headers if k.startswith("signed_error_")):
        add_spec(errors, headers, f"误差曲线 · {pretty_field(key)}",
                 [(key, "forcing", blue, True, "forcing_replay"),
                  (key, "planning", teal, True, "planning_replay")],
                 y_fmt=".4f",
                 note="误差为 prediction_curves.csv 的 signed_error 字段原值；SOC 误差为比例，×100 才是 pp。")

    return [("状态与电量曲线", state), ("功率曲线", power), ("逐步能量曲线", energy),
            ("逐单机功率曲线", units), ("误差曲线", errors)]


def render_curve_spec(rows: list[dict[str, str]], spec: dict) -> str:
    fields = spec["fields"]
    times: list[str] = []
    for r in rows:
        t = r["t_start"][11:16]
        if t not in times and any(r.get(k, "") not in ("", None) for k, _, _, _, _ in fields):
            times.append(t)
    if not times:
        return ""
    by_time: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        by_time.setdefault(r["t_start"][11:16], []).append(r)
    series = []
    for key, legend, color, dashed, mode in fields:
        values: list[float | None] = []
        for t in times:
            candidates = [r for r in by_time[t] if r.get(key, "") not in ("", None)]
            if mode:
                candidates = [r for r in candidates if r["mode"] == mode]
            if not candidates:
                values.append(None)
            else:
                picked = next((r for r in candidates if r["mode"] == "forcing_replay"), candidates[0])
                try:
                    values.append(float(picked[key]))
                except (TypeError, ValueError):
                    values.append(None)
        if any(v is not None for v in values):
            series.append((legend, values, color, dashed))
    if not series:
        return ""
    svg = svg_line_report(
        times, series, spec["title"], floor=spec.get("floor"), y_fmt=spec.get("y_fmt", ".3f"),
        y_label=curve_y_label(spec["title"]), time_range=curve_time_range(rows),
    )
    note = f'<div class="curve-intro">{esc(spec["note"])}</div>' if spec.get("note") else ""
    return f'<div class="svg-wrap">{svg}{note}</div>'


def curve_gallery(path: Path) -> str:
    rows = load_csv(path)
    headers = set(rows[0].keys()) if rows else set()
    groups = [(name, specs) for name, specs in curve_specs(headers) if specs]
    total = sum(len(specs) for _, specs in groups)
    out = [
        f'<div class="fact"><b>全部参数曲线</b>共 {total} 张图，来自 <code>{esc(path.name)}</code>；'
        "按 <code>t_start</code> 对齐，缺失点断开，observed 系列取同一时刻的回看观测值。点击分组展开。"
        "橙色虚线“policy 派生列（= 预测）”为无前缀字段，等同于对应 predicted 列，不是独立观测。</div>"
    ]
    for idx, (name, specs) in enumerate(groups):
        open_attr = " open" if idx == 0 else ""
        charts = "".join(render_curve_spec(rows, spec) for spec in specs)
        out.append(
            f'<details class="curve-group"{open_attr}><summary>{esc(name)}'
            f'<span class="curve-count">{len(specs)} 张</span></summary>'
            f'<div class="curve-body">{charts}</div></details>'
        )
    return "".join(out)


def horizon_series(agg: dict) -> tuple[list[str], list[tuple[str, list[float], str, bool]]]:
    strata = load_csv(
        Path(str(agg.get("output_dir", "")) ) / "benchmark_metrics_strata.csv"
    ) if agg.get("output_dir") else []
    # Fall back to known relative paths when output_dir is machine-specific but valid here.
    if not strata:
        raise RuntimeError("strata CSV not found via aggregate output_dir")
    cats, vals = [], {m: [] for m in MODES}
    for mode in MODES:
        rows = [
            r
            for r in strata
            if r["split"] == "core_nonoverlap"
            and r["mode"] == mode
            and r["stratum_type"] == "horizon"
        ]
        rows.sort(key=lambda r: int(r["stratum"]))
        if not cats:
            cats = [f'{r["stratum"]}min(n={r["n_windows"]})' for r in rows]
        vals[mode] = [float(r["soc_curve_rmse_pp_date_equal_mean"]) for r in rows]
    return cats, [
        (f"SOC RMSE · {mode}", vals[mode], COLORS[mode], False) for mode in MODES
    ]


def coverage_svg(coverage: dict, satellite: str) -> str:
    core = coverage["core_nonoverlap"]
    phase_palette = {"sun": "#0284c7", "eclipse": "#64748b", "mixed": "#f59e0b"}
    horizon_palette = {
        "5": "#cbd5e1", "6": "#cbd5e1", "7": "#93c5fd", "8": "#60a5fa",
        "9": "#3b82f6", "10": "#1d4ed8", "30": "#0d9488", "45": "#0f766e",
    }
    out = [
        svg_segments("Core 相位分布", {k: core["phases"][k] for k in sorted(core["phases"])}, phase_palette),
        svg_segments(
            "Core 窗口时长分布",
            {k: core["horizons"][k] for k in sorted(core["horizons"], key=int)},
            horizon_palette,
        ),
    ]
    if satellite == "YJ-3D":
        out.append(
            '<div class="warn"><b>相位边界：</b>留出期 TMZS003 没有 eclipse 分钟；'
            "14 个“未判定”分钟与 2026-10-22 电池/母线及电流量程异常重合，"
            "不能形成有效 SOC 主标签。Core 有效相位只有 sun。</div>"
        )
    return "".join(out)


def glossary_html(policy: dict, satellite: str) -> str:
    """Named-term crosswalk; all numbers come from the resolved policy."""
    floor = float(policy["soc_floor"])
    cap = float(policy["rated_capacity_Ah"])
    volt = float(policy["nominal_voltage_V"])
    rated = cap * volt / 1000.0
    floor_energy = float(policy["floor_energy_kWh"])
    lines = [
        ["运营 SOC 下限（floor）",
         f"本基准 policy 取 <code>soc_floor={floor:.2f}</code>，下限能量 "
         f"<code>{cap:g} Ah × {volt:g} V × {floor:.2f} = {floor_energy:g} kWh</code>。",
         "是运营规划下限，不是电池设计最小容量、SOH 或故障阈值；"
         "旧口径（SCS 5% / YJ 设计 0%）未修改，policy 切换不是模型改善。"],
        ["floor 以上可用（available_to_floor_*）",
         "<code>max(0, SOC − soc_floor) × 额定容量 Ah</code>（Ah 列）；"
         "<code>max(0, SOC − soc_floor) × 额定能量 kWh</code>（标称 kWh 列）。",
         "由 SOC 条件标签按公式折算的账面可用量，不是独立容量测量；"
         "SOC 饱和或条件标签偏差会直接传入该字段。"],
        ["battery_available_* 字段",
         "与 <code>available_to_floor_*</code> 同口径："
         "<code>predicted_battery_available_energy_kWh</code> = "
         "<code>predicted_available_to_floor_nominal_kWh</code>；"
         "<code>predicted_battery_available_Ah</code> = "
         "<code>predicted_available_to_floor_Ah</code>；Wh 为 kWh × 1000。",
         "<code>observed_*</code> 用观测 SOC 标签按同一公式折算，"
         "不是独立电量计读数；不构成绝对 SOC、SOH 或容量结论。"],
        ["policy 派生列（无前缀字段）",
         "无前缀列是预测列的别名：<code>solar_array_available_power_W</code> = "
         "<code>predicted_solar_power_W</code>；"
         "<code>solar_array_available_energy_step_Wh</code> = "
         "<code>predicted_solar_array_available_energy_step_Wh</code>；"
         + ("SCS 另有 <code>battery_available_energy_kWh/Wh/Ah</code> = "
            "对应 <code>predicted_battery_available_*</code>。"
            if satellite == "SCS-01-01" else
            "YJ 案例表只有 <code>predicted_battery_available_*</code> / "
            "<code>observed_battery_available_*</code>，无电池无前缀列。"),
         "图例中标为“policy 派生列（= 预测）”。"
         "它不提供第三套观测，不参与误差计算；误差只来自 predicted 与 observed 两列。"],
        ["剩余（remaining_*）与下限以上可用",
         "<code>remaining_Ah = SOC × 额定容量</code>；"
         "<code>remaining_nominal_kWh = SOC × 额定能量</code>。",
         "剩余量包含 floor 以下不可规划部分；下限以上可用要再减去 "
         f"<code>{floor:.0%} × {rated:g} kWh = {floor_energy:g} kWh</code>，两者不能混用。"],
        ["太阳阵可用功率 / 逐步能量",
         "SCS：方案 B 代理折算的母线侧功率；YJ：八路 BCR 输出侧功率。"
         "<code>能量 Wh/step = 功率 W × duration_s / 3600</code>。",
         "不是独立太阳阵测量；覆盖全部时间步，阴影期 observed 功率按回看相位强制 0"
         "（YJ 留出期没有 eclipse 分钟）。与蓄电池可用电量单位/边界不同，不相加。"],
        ["SOC 误差单位",
         "<code>signed_error_soc</code> 与 SOC 本身均为比例；"
         "换算成百分点需 × 100（pp）。",
         "误差曲线纵轴为比例原值；正文 SOC MAE/RMSE/NRMSE 的 pp/% 来自汇总指标列。"],
    ]
    if satellite == "YJ-3D":
        lines.append([
            "YJ 条件标签边界",
            "观测 SOC 路径＝窗口起点 V-SOC 锚点 + TMEA006 电流积分；"
            "效率 1.0 为暂定设计假设。",
            "19/19 个 Core 窗口起点与端点触 V-SOC 上界；"
            "下限以上可用在饱和段被上界截断，不代表正常区间精度。",
        ])
    else:
        lines.append([
            "SCS 条件标签边界",
            "观测 SOC 来自 TMD019/V-SOC 分钟映射；电池充放电为母线差额推断。",
            "终端/最低 SOC 受电压量化影响；"
            "本窗口集未触及 40% floor，SOC 指标与旧 5% policy 相同不是改善证据。",
        ])
    return (
        '<div class="fact"><b>先分清三类量：</b>'
        "① SOC 是条件标签；② 下限以上可用是 SOC 减去运营下限后的账面折算量；"
        "③ 太阳阵可用功率是母线/BCR 侧供电能力，不是电池储能。"
        "三者单位、边界与测量来源不同，禁止直接相加或互相替代。</div>"
        + table(["名词 / 字段", "本页定义", "需要注意"], lines, numeric_from=99)
    )


# ---------- SCS-01-01 page ---------------------------------------------

def build_scs() -> str:
    agg = load_json(SCS / "benchmark_metrics_aggregate.json")
    core = agg["core_nonoverlap"]
    sliding = agg["sliding_stress"]
    policy = agg["policy"]
    worst = load_csv(SCS / "benchmark_worst_cases.csv")
    cats, hseries = horizon_series(agg)

    hero = (
        '<div class="eyebrow"><span class="chip">卫星 SCS-01-01 · 三体01星</span>'
        '<span class="chip">PBE_Pro Curve Benchmark v2 · SOC floor 40%</span>'
        f'<span class="chip">run_id {esc(agg["run_id"])}</span></div>'
        "<h1>三体01星 · PBE_Pro 曲线预测基准结果</h1>"
        "<p>冻结模型的时序留出回放：82 个互不重叠 Core 窗口用于主效果判断；"
        "1,166 个重叠滑动窗口仅用于压力覆盖。40% 为运营规划下限，"
        "太阳阵可用功率与蓄电池可用电量分开记账。</p>"
        '<div class="hero-grid">'
        '<div class="hero-cell"><b>Core 窗口 / 日期</b><span>82 / 63</span></div>'
        '<div class="hero-cell"><b>滑动压力窗口</b><span>1,166</span></div>'
        '<div class="hero-cell"><b>预测失败</b><span>0</span></div>'
        '<div class="hero-cell"><b>运营 SOC 下限</b><span>40%</span></div>'
        "</div>"
    )
    toc = [
        ("summary", "核心摘要"), ("setup", "基准设置"), ("terms", "名词口径"),
        ("metrics", "主集指标"),
        ("strata", "分层与窗口时长"), ("case", "案例曲线"), ("worst", "最差窗口"),
        ("reading", "结果解读"), ("boundary", "边界与总结"),
    ]

    kpi_rows = [
        ("SOC NRMSE · forcing", num(metric(core, "forcing_replay", "soc_curve_nrmse_pct"), 4) + " %", f'95% CI [{num(ci(core,"forcing_replay","soc_curve_nrmse_pct")[0],4)}, {num(ci(core,"forcing_replay","soc_curve_nrmse_pct")[1],4)}]'),
        ("SOC NRMSE · planning", num(metric(core, "planning_replay", "soc_curve_nrmse_pct"), 4) + " %", f'95% CI [{num(ci(core,"planning_replay","soc_curve_nrmse_pct")[0],4)}, {num(ci(core,"planning_replay","soc_curve_nrmse_pct")[1],4)}]'),
        ("终端 SOC 误差 · planning", num(metric(core, "planning_replay", "terminal_soc_abs_error_pp"), 4) + " pp", "日期等权均值"),
        ("太阳阵功率 NRMSE · planning", num(metric(core, "planning_replay", "solar_array_available_power_nrmse_pct"), 4) + " %", "forcing 同口径为 0（实际太阳强制）"),
    ]
    kpis = '<div class="kpis">' + "".join(
        f'<div class="kpi"><b>{esc(k)}</b><div class="v">{v}</div><div class="s">{esc(s)}</div></div>'
        for k, v, s in kpi_rows
    ) + "</div>"
    setup = (
        '<div class="cols"><div>'
        f'<div class="fact"><b>时间切分</b>训练严格早于 <code>2026-09-04T00:00:00+08:00</code>；'
        "测试日整日排除，不重训、不调参。留出仅覆盖 SON 季节。</div>"
        f'<div class="fact"><b>policy 与能量口径</b>policy_id <code>{esc(policy["policy_id"])}</code>；'
        f'{num(policy["rated_capacity_Ah"],0)} Ah × {num(policy["nominal_voltage_V"],0)} V = '
        f'{num(1.82,2)} kWh；40% floor = <b>{num(policy["floor_energy_kWh"],3)} kWh</b>。</div>'
        f'<div class="fact"><b>两种回放模式</b>forcing_replay 使用回看相位与实际太阳；'
        "planning_replay 使用留出太阳模型，相位仍为回看相位。</div></div><div>"
        f'<div class="fact"><b>数据范围</b>{agg["coverage"]["source_dates"]} 个日期、'
        f'{agg["coverage"]["expected_contract"]["valid_minutes"]} 个有效分钟、'
        f'{agg["coverage"]["source_segments"]} 个 6–12 分钟连续段。</div>'
        f'<div class="fact"><b>状态/功率对齐</b>forcing 与 planning 均为 '
        f'{core["forcing_replay"]["aligned_state_samples"]} 个状态点、'
        f'{core["forcing_replay"]["aligned_power_samples"]} 个功率步；弃配均为 0。</div>'
        f'<div class="fact"><b>收敛台账</b>case_set <code>{esc(agg["core_case_set"])}</code>；'
        "首次基线两模式均为 PASS（仅表示建立基线，不表示相对改善）。</div>"
        "</div></div>"
    )

    metric_labels = [
        ("SOC MAE（pp）", "soc_curve_mae_pp"),
        ("SOC RMSE / NRMSE（pp / %）", "soc_curve_rmse_pp"),
        ("终端 SOC 误差（pp）", "terminal_soc_abs_error_pp"),
        ("最低 SOC 误差（pp）", "minimum_soc_abs_error_pp"),
        ("负载功率 NRMSE（%）", "load_power_nrmse_pct"),
        ("太阳阵可用功率 NRMSE（%）", "solar_array_available_power_nrmse_pct"),
        ("负载能量绝对相对误差（%）", "load_energy_abs_relative_error_pct"),
        ("太阳阵能量绝对相对误差（%）", "solar_array_available_energy_abs_relative_error_pct"),
    ]
    rows = [
        [
            label,
            num(metric(core, "forcing_replay", key), 4),
            f'[{num(ci(core,"forcing_replay",key)[0],4)}, {num(ci(core,"forcing_replay",key)[1],4)}]',
            num(metric(core, "planning_replay", key), 4),
            f'[{num(ci(core,"planning_replay",key)[0],4)}, {num(ci(core,"planning_replay",key)[1],4)}]',
        ]
        for label, key in metric_labels
    ]
    metrics_html = (
        table(["指标（↓ 越小越好）", "forcing 日期均值", "95% CI", "planning 日期均值", "95% CI"], rows)
        + '<div class="svg-wrap">'
        + svg_group_bars(
            [(label, metric(core, "forcing_replay", key), metric(core, "planning_replay", key)) for label, key in metric_labels[:4]],
            "pp / %（见行标签）",
        )
        + "</div><div class=\"svg-wrap\">"
        + svg_group_bars(
            [(label, metric(core, "forcing_replay", key), metric(core, "planning_replay", key)) for label, key in metric_labels[4:]],
            "%",
        )
        + "</div>"
        '<div class="note">两组图的纵轴按各自指标量级自适应；同一图内可比较条长，跨图不能按条长比较。'
        "CI 为 95% 日期聚类 Bootstrap。太阳阵可用功率 NRMSE 覆盖全部时间步（阴影期记 0 W），"
        "与仅在阳照有效样本上评价的 <code>solar_power_nrmse_pct</code> 不是同一分母。</div>"
    )

    phase_rows = []
    strata = load_csv(SCS / "benchmark_metrics_strata.csv")
    for phase in ("sun", "eclipse", "mixed"):
        r = next(
            x for x in strata if x["split"] == "core_nonoverlap" and x["mode"] == "forcing_replay"
            and x["stratum_type"] == "phase" and x["stratum"] == phase
        )
        phase_rows.append([
            phase, r["n_windows"], r["n_dates"],
            num(r["soc_curve_rmse_pp_date_equal_mean"], 4),
            num(r["terminal_soc_abs_error_pp_date_equal_mean"], 4),
        ])
    horizon_rows = []
    for h in ("7", "8", "9", "10"):
        r = next(
            x for x in strata if x["split"] == "core_nonoverlap" and x["mode"] == "forcing_replay"
            and x["stratum_type"] == "horizon" and x["stratum"] == h
        )
        horizon_rows.append([h + " min", r["n_windows"], num(r["soc_curve_rmse_pp_date_equal_mean"], 4)])
    stress_rows = []
    for mode in MODES:
        s = sliding[mode]["metrics"]
        stress_rows.append([
            mode, str(sliding[mode]["n_windows"]),
            num(s["soc_curve_rmse_pp"]["median"], 4), num(s["soc_curve_rmse_pp"]["p95"], 4),
            num(s["soc_curve_rmse_pp"]["max"], 4), num(s["terminal_soc_abs_error_pp"]["p95"], 4),
        ])
    strata_html = (
        coverage_svg(agg["coverage"], "SCS-01-01")
        + '<div class="svg-wrap">' + svg_line(cats, hseries, "Core 窗口时长 vs SOC RMSE（日期等权，pp）", y_fmt=".2f") + "</div>"
        + "<h3>相位分层（forcing_replay）</h3>"
        + table(["相位", "窗口数", "日期数", "SOC RMSE pp", "终端 SOC 误差 pp"], phase_rows)
        + "<h3>窗口时长分层（forcing_replay）</h3>"
        + table(["时长", "窗口数", "SOC RMSE pp"], horizon_rows)
        + '<div class="note">5/6 分钟各仅 1 个窗口，不用于趋势结论。误差随窗口延长总体增大，'
        "10 分钟窗口的 SOC、终端和负载误差均较高。</div>"
        + "<h3>滑动压力集（非独立样本）</h3>"
        + table(["模式", "窗口数", "SOC RMSE 中位数 pp", "P95 pp", "最大 pp", "终端 SOC P95 pp"], stress_rows)
        + '<div class="warn">滑动窗口互相重叠，最大值只表示压力覆盖，不能作为独立样本的置信上限。</div>'
    )

    case_path = SCS / "cases" / "core" / "CORE-S020" / "prediction_curves.csv"
    case_metrics = [
        ["forcing_replay", "6.6756", "0.7192", "0.8407", "0.1215", "480.3119", "480.3119", "0"],
        ["planning_replay", "6.7664", "0.7175", "0.8407", "0.1231", "378.0484", "480.3119", "102.2635"],
    ]
    case_html = (
        '<div class="fact"><b>CORE-S020</b>2026-09-16 20:28–20:37；mixed 相位，9 分钟，高负载，quiet。'
        "该窗口从阴影过渡到阳照，太阳功率在小窗口后段快速上升。</div>"
        + table(
            ["模式", "终端 SOC 误差 pp ↓", "电池可用 kWh 预测", "实际", "误差 kWh ↓", "终端太阳功率 W 预测", "实际", "误差 W ↓"],
            case_metrics,
        )
        + '<div class="note">表中 CORE-S020 数值取自 23 号文档的专题结果；终端误差不是整段恒定偏差。</div>'
        + curve_gallery(case_path)
    )

    worst_rows = [
        [
            r["worst_rank"], r["case_id"], r["mode"].replace("_replay", ""),
            r["date"], r["horizon_minutes"] + " min", r["phase_stratum"], r["load_stratum"],
            num(r["soc_curve_nrmse_pct"], 4), num(r["terminal_soc_abs_error_pp"], 4),
        ]
        for r in worst[:6]
    ]
    worst_html = (
        table(["#", "case_id", "模式", "日期", "时长", "相位", "负载", "SOC NRMSE %", "终端 SOC pp"], worst_rows)
        + '<div class="note">共同特征为 eclipse/mixed、高负载、较长窗口；这是当前样本的描述特征，不是已证明的根因。</div>'
    )

    reading = (
        '<div class="reading">'
        '<article><h4>主集精度</h4><p>SOC MAE：forcing 0.9368 pp、planning 0.8416 pp；'
        "SOC NRMSE：1.1072% / 1.0072%。两者的 95% 日期聚类 CI 重叠，"
        "本次只建立当前留出基线，不宣称相对改善。</p></article>"
        '<article><h4>forcing 与 planning 的差异</h4><p>forcing 将实际太阳与相位强制回放，'
        "太阳 NRMSE 为 0；planning 使用留出太阳模型，太阳功率 NRMSE 10.8408%、"
        "太阳阵可用功率 NRMSE 11.9338%。负载 NRMSE 两档同为 11.8001%。</p></article>"
        '<article><h4>误差集中处</h4><p>mixed 仅 3 个窗口 / 3 个日期，但 SOC NRMSE 达 2.7295%（forcing）、'
        "终端 SOC 误差 6.1347 pp；eclipse 为 1.5788% / 2.1318 pp。高负载层 forcing SOC NRMSE 1.5889%。</p></article>"
        '<article><h4>能力拆分与 40% floor</h4><p>floor 能量 0.728 kWh。planning 终端电池可用电量预测 '
        "0.8829 kWh、实际 0.8639 kWh，误差 0.0264 kWh；太阳阵逐步可用能量预测 0.04451 kWh、"
        "实际 0.04655 kWh。两者单位与物理边界不同，不相加。</p></article>"
        "</div>"
    )
    boundary = (
        '<div class="warn"><b>结论边界：</b>63 个日期仅 813 个有效分钟、82 段 6–12 分钟短窗口；'
        "terminal/minimum SOC 易受 TMD019/V-SOC 电压量化影响。太阳为方案 B 代理，"
        "电池充放电为母线差额推断，任务为 <code>retrospective_reconstructed_plan</code>，"
        "planning 相位为回看相位。当前无温度、滞回、SOH、完整负载拓扑与可信在轨 TLE/姿态，"
        "不能给出全季节、全寿命或飞行级结论。</div>"
        '<div class="ok"><b>总结：</b>本页呈现三体01星在当前 63 个留出日期上的 PBE_Pro v2（40% floor）'
        "完整回放基线。Core 主集可用于当前留出集效果判断；sliding 与 legacy 不进入主集汇总。"
        "40% policy 与历史 5% benchmark 属不同口径，SOC 指标相同仅因窗口未触及 floor，"
        "不能解释为模型改善或恶化。</div>"
    )
    footer = (
        "数据来源：<code>satellites/SCS-01-01/replay_benchmark/v2-socfloor40/</code>（aggregate JSON、strata CSV、"
        "worst-case CSV、CORE-S020 prediction_curves.csv）；方法文档：<code>ResearchSpace/22_…v1.md</code>、"
        "<code>ResearchSpace/23_…SOC下限40….md</code>。所有数值与参数曲线直接由上述产物读取或按原文档转录。"
    )
    body = (
        section("summary", "核心指标摘要", kpis)
        + section("setup", "基准设置与数据口径", setup)
        + section("terms", "名词口径与字段对照", glossary_html(policy, "SCS-01-01"))
        + section("metrics", "Core 主集结果（日期等权）", metrics_html)
        + section("strata", "覆盖范围与分层结果", strata_html)
        + section("case", "代表案例：CORE-S020", case_html)
        + section("worst", "最差 Core 窗口", worst_html)
        + section("reading", "结果解读", reading)
        + section("boundary", "结论边界与总结", boundary)
    )
    return page("三体01星 PBE_Pro 结果展示", hero, toc, body, footer)


# ---------- YJ-3D page --------------------------------------------------

def build_yj() -> str:
    agg = load_json(YJ / "benchmark_metrics_aggregate.json")
    core = agg["core_nonoverlap"]
    sliding = agg["sliding_stress"]
    policy = agg["policy"]
    worst = load_csv(YJ / "benchmark_worst_cases.csv")
    cats, hseries = horizon_series(agg)
    sat = core["forcing_replay"]["saturation"]
    case_id = agg["highlight_cases"][0]["case_id"]

    hero = (
        '<div class="eyebrow"><span class="chip">卫星 YJ-3D · 云尖3D星</span>'
        '<span class="chip">PBE_Pro YJ-3D 曲线预测基准 v1 · SOC 运营下限 40%</span>'
        f'<span class="chip">run_id {esc(agg["run_id"])}</span></div>'
        "<h1>云尖星 · PBE_Pro 曲线预测基准结果</h1>"
        "<p>独立建立 YJ-3D 在 40% SOC 运营下限下的自身基线。冻结时序前段训练、后段测试，"
        "不重训、不调参；forcing_replay 使用实际八路 BCR 输出与实际 TMZS003 相位，"
        "planning_replay 使用 YJ 留出太阳模型且相位仍为冻结回看相位。</p>"
        '<div class="hero-grid">'
        '<div class="hero-cell"><b>Core 窗口 / 日期</b><span>19 / 19</span></div>'
        '<div class="hero-cell"><b>Stress / legacy</b><span>57 / 6</span></div>'
        '<div class="hero-cell"><b>回放指标 / 失败</b><span>164 / 0</span></div>'
        '<div class="hero-cell"><b>40% floor energy</b><span>0.38097 kWh</span></div>'
        "</div>"
    )
    toc = [
        ("summary", "核心摘要"), ("setup", "基准设置"), ("terms", "名词口径"),
        ("metrics", "主集指标"),
        ("strata", "分层与覆盖"), ("case", "代表案例"), ("worst", "最差窗口"),
        ("reading", "结果解读"), ("boundary", "边界与总结"),
    ]
    kpi_rows = [
        ("SOC MAE · forcing", num(metric(core, "forcing_replay", "soc_curve_mae_pp"), 6) + " pp", "日期等权均值"),
        ("SOC MAE · planning", num(metric(core, "planning_replay", "soc_curve_mae_pp"), 6) + " pp", "日期等权均值"),
        ("BCR 功率 NRMSE · planning", num(metric(core, "planning_replay", "solar_array_available_power_nrmse_pct"), 6) + " %", "forcing 同口径为 0（实际 BCR 强制）"),
        ("SOC 饱和窗口", f'{sat["windows_with_saturated_soc"]} / {core["forcing_replay"]["n_cases"]}', "所有 Core 起点与端点均触上界"),
    ]
    kpis = '<div class="kpis">' + "".join(
        f'<div class="kpi"><b>{esc(k)}</b><div class="v">{v}</div><div class="s">{esc(s)}</div></div>'
        for k, v, s in kpi_rows
    ) + "</div>"

    setup = (
        '<div class="cols"><div>'
        f'<div class="fact"><b>时间切分</b>留出 cutoff <code>2026-10-09T00:00:00</code>；'
        f'模型支持 {agg["coverage"]["source_model_support_minutes"]:,} 分钟，'
        f'可用功率 {agg["coverage"]["source_power_minutes"]:,} 分钟。</div>'
        f'<div class="fact"><b>缺失分钟</b>{agg["coverage"]["source_missing_power_minutes"]:,} 分钟；'
        "其中 2026-10-22 为 1 分钟，2026-10-27 05:22 后为 1,118 分钟。"
        "不插值、不评分、不进入候选窗口。</div>"
        f'<div class="fact"><b>能量口径</b>{num(policy["rated_capacity_Ah"],2)} Ah × '
        f'{num(policy["nominal_voltage_V"],2)} V = {num(policy["rated_energy_kWh"],7)} kWh；'
        f'40% floor = <b>{num(policy["floor_energy_kWh"],8)} kWh</b>。</div>'
        "</div><div>"
        f'<div class="fact"><b>窗口设计</b>core：19 个非重叠窗口，覆盖全部 19 个留出日期；'
        "horizon 10 分钟 7 个、30 分钟 6 个、45 分钟 6 个；"
        "stress：57 个固定 seed 的 date×horizon 抽样窗口，非独立；"
        "legacy：W01–W06 共 6 个窗口，单列不进入 core 聚合。</div>"
        f'<div class="fact"><b>运行完整性</b>82 个案例 × 2 模式 = 164 条指标，0 失败；'
        "全量测试 278/278 通过（方法文档记录）。</div>"
        f'<div class="fact"><b>policy</b><code>{esc(policy["policy_id"])}</code>；'
        f'效率为暂定假设 <code>eta_charge=eta_discharge={num(policy["eta_charge"],1)}</code>。</div>'
        "</div></div>"
    )

    metric_labels = [
        ("SOC MAE（pp）", "soc_curve_mae_pp"),
        ("SOC RMSE（pp）", "soc_curve_rmse_pp"),
        ("SOC P95 绝对误差（pp）", "soc_curve_p95_abs_error_pp"),
        ("终端 SOC 误差（pp）", "terminal_soc_abs_error_pp"),
        ("BCR 功率 NRMSE（%）", "solar_array_available_power_nrmse_pct"),
        ("负载功率 NRMSE（%）", "load_power_nrmse_pct"),
        ("BCR 能量绝对误差（%）", "solar_array_available_energy_abs_relative_error_pct"),
        ("负载能量绝对误差（%）", "load_energy_abs_relative_error_pct"),
    ]
    rows = [
        [
            label,
            num(metric(core, "forcing_replay", key), 6),
            num(metric(core, "planning_replay", key), 6),
        ]
        for label, key in metric_labels
    ]
    metrics_html = (
        table(["指标（↓ 越小越好）", "forcing_replay", "planning_replay"], rows)
        + '<div class="svg-wrap">'
        + svg_group_bars(
            [(label, metric(core, "forcing_replay", key), metric(core, "planning_replay", key)) for label, key in metric_labels[:4]],
            "pp",
        )
        + "</div><div class=\"svg-wrap\">"
        + svg_group_bars(
            [(label, metric(core, "forcing_replay", key), metric(core, "planning_replay", key)) for label, key in metric_labels[4:]],
            "%",
        )
        + "</div>"
        '<div class="note">日期等权结果。BCR 功率 NRMSE 使用 <code>solar_array_available_power_nrmse_pct</code>；'
        "forcing 档强制实际八路 BCR 输出，因此该项为 0，不代表预测能力。</div>"
        + "<h3>电池可用电量与绝对误差</h3>"
        + table(
            ["指标", "forcing_replay", "planning_replay"],
            [
                ["终端电池可用电量误差（kWh）", num(metric(core,"forcing_replay","battery_available_energy_terminal_abs_error_kWh"),6), num(metric(core,"planning_replay","battery_available_energy_terminal_abs_error_kWh"),6)],
                ["曲线 RMSE（kWh）", num(metric(core,"forcing_replay","battery_available_energy_curve_rmse_kWh"),6), num(metric(core,"planning_replay","battery_available_energy_curve_rmse_kWh"),6)],
                ["终端可用 Ah 误差", num(metric(core,"forcing_replay","battery_available_Ah_terminal_abs_error"),6), num(metric(core,"planning_replay","battery_available_Ah_terminal_abs_error"),6)],
            ],
        )
    )

    hrows = []
    strata = load_csv(YJ / "benchmark_metrics_strata.csv")
    for mode in MODES:
        for h in ("10", "30", "45"):
            r = next(
                x for x in strata if x["split"] == "core_nonoverlap" and x["mode"] == mode
                and x["stratum_type"] == "horizon" and x["stratum"] == h
            )
            hrows.append([
                mode.replace("_replay", ""), h + " min", r["n_windows"],
                num(r["soc_curve_mae_pp_date_equal_mean"], 6),
                num(r["soc_curve_rmse_pp_date_equal_mean"], 6),
                num(r["battery_available_energy_terminal_abs_error_kWh_date_equal_mean"], 6),
                num(r["solar_array_available_power_nrmse_pct_date_equal_mean"], 6),
            ])
    stress_rows = []
    for mode in MODES:
        s = sliding[mode]["metrics"]
        stress_rows.append([
            mode, str(sliding[mode]["n_windows"]),
            num(s["soc_curve_mae_pp"]["mean"], 6), num(s["terminal_soc_abs_error_pp"]["mean"], 6),
            num(s["battery_available_energy_terminal_abs_error_kWh"]["mean"], 6),
            num(s["solar_array_available_power_nrmse_pct"]["mean"], 6),
        ])
    strata_html = (
        coverage_svg(agg["coverage"], "YJ-3D")
        + '<div class="svg-wrap">' + svg_line(cats, hseries, "Core 窗口时长 vs SOC RMSE（日期等权，pp）", y_fmt=".3f") + "</div>"
        + table(["模式", "时长", "窗口数", "SOC MAE pp", "SOC RMSE pp", "电池可用量终端误差 kWh", "BCR NRMSE %"], hrows)
        + '<div class="note">SOC 误差随窗口延长而增大：forcing 的 10→45 分钟 RMSE 从 '
        "0.008685 pp 增至 0.075519 pp。但所有 core 窗口的观测端点和起点 V-SOC 均触及曲线上界，"
        "不能把低 SOC 误差理解为正常运行区间的高精度。</div>"
        + "<h3>Stress 窗口（非独立样本）</h3>"
        + table(["模式", "窗口数", "SOC MAE pp 均值", "终端 SOC 误差 pp 均值", "电池可用量误差 kWh 均值", "BCR NRMSE % 均值"], stress_rows)
    )

    case_path = YJ / "cases" / "core" / case_id / "prediction_curves.csv"
    case_html = (
        f'<div class="fact"><b>{esc(case_id)}</b>2026-10-26 20:30 起，45 分钟，sun / high / multi_transition；'
        "为方法文档与聚合结果共同标注的 highlight / worst 案例。</div>"
        + '<div class="warn"><b>SOC 饱和：</b>'
        f'{sat["windows_with_saturated_soc"]}/{core["forcing_replay"]["n_cases"]} 个窗口出现观测 SOC 饱和；'
        f'饱和状态样本 {sat["saturated_state_samples"]} 个，饱和充电样本 {sat["saturated_charging_samples"]} 个；'
        "起点和端点均触及 V-SOC 曲线上界。曲线贴近 100% 并非独立绝对 SOC 真值。</div>"
        + curve_gallery(case_path)
    )
    worst_rows = [
        [
            r["worst_rank"], r["case_id"], r["mode"].replace("_replay", ""),
            r["date"], r["horizon_minutes"] + " min", r["phase_stratum"], r["load_stratum"],
            num(r["soc_curve_mae_pp"], 6), num(r["soc_curve_rmse_pp"], 6),
            num(r["terminal_soc_abs_error_pp"], 6),
        ]
        for r in worst[:6]
    ]
    worst_html = table(
        ["#", "case_id", "模式", "日期", "时长", "相位", "负载", "SOC MAE pp", "SOC RMSE pp", "终端 SOC pp"],
        worst_rows,
    )
    reading = (
        '<div class="reading">'
        '<article><h4>主集精度</h4><p>日期等权 SOC MAE：forcing 0.030639 pp、planning 0.027723 pp；'
        "RMSE：0.038893 / 0.034654 pp；SOC P95：0.063381 / 0.055307 pp。"
        "planning 的 BCR 功率 NRMSE 为 8.671146%，能量绝对误差 2.751034%。</p></article>"
        '<article><h4>horizon 影响</h4><p>10/30/45 分钟窗口的 forcing SOC RMSE 分别为 '
        "0.008685 / 0.037510 / 0.075519 pp；planning 为 0.000112 / 0.034609 / 0.074997 pp。"
        "误差随窗口增长是主要规律。</p></article>"
        '<article><h4>SOC 标签条件性</h4><p>观测 SOC 路径为窗口起点 V-SOC 锚点 + TMEA006 电流积分；'
        "V-SOC 表仅适用于约 7.84 A 放电曲线附近条件。充电滞回、温度、倍率和老化均未建模，"
        "效率 1.0 为暂定设计假设。</p></article>"
        '<article><h4>不可横向比较</h4><p>YJ-3D 与 SCS-01-01 的 SOC 标签、太阳能参考、容量/电压、'
        "任务模型、留出日期、窗口长度和历史 floor 均不同。本基准只建立 YJ 在 40% policy 下的自身基线，"
        "不宣称相对历史 0% policy 或 SCS 结果的改善。</p></article>"
        "</div>"
    )
    boundary = (
        '<div class="warn"><b>结论边界：</b>留出期 TMZS003 没有 eclipse 分钟，Core 有效相位只有 sun；'
        "14 个未判定分钟与量程异常重合，不能伪造成阴影验证。所有 core 窗口起点与端点均触及 V-SOC 上界，"
        "低误差不等于正常区间高精度。太阳参考为 BCR 输出，不是独立阵列测量；37.69 Ah 为表内容量，"
        "不是实测容量。</div>"
        '<div class="ok"><b>总结：</b>本页呈现云尖星在 19 个留出日期上的 PBE_Pro 40% floor 基线：'
        "82 个案例 × 2 模式、0 失败，Core 日期等权 SOC MAE 0.030639 / 0.027723 pp。"
        "最值得关注的是高饱和条件标签与 sun-only 相位覆盖，结果应作为该留出集上的工程基线，"
        "不外推到全寿命、地影或绝对 SOC/SOH 结论。</div>"
    )
    footer = (
        "数据来源：<code>satellites/YJ-3D/replay_benchmark/v1-socfloor40/</code>（aggregate JSON、core_metrics、"
        "strata、worst-case CSV、highlight CORE-YJD20261026T2030-H45 曲线）；方法文档：<code>ResearchSpace/24_PBE_Pro_YJ-3D曲线预测基准v1.md</code>。"
        "所有数值与参数曲线直接由上述产物读取或按原文档转录。"
    )
    body = (
        section("summary", "核心指标摘要", kpis)
        + section("setup", "基准设置与数据口径", setup)
        + section("terms", "名词口径与字段对照", glossary_html(policy, "YJ-3D"))
        + section("metrics", "Core 主集结果（日期等权）", metrics_html)
        + section("strata", "覆盖范围与分层结果", strata_html)
        + section("case", "代表案例与 SOC 饱和", case_html)
        + section("worst", "最差 Core 窗口", worst_html)
        + section("reading", "结果解读", reading)
        + section("boundary", "边界与总结", boundary)
    )
    return page("云尖星 PBE_Pro 结果展示", hero, toc, body, footer)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    files = {
        "云尖星_PBE_Pro_结果展示.html": build_yj(),
        "三体01星_PBE_Pro_结果展示.html": build_scs(),
    }
    for name, content in files.items():
        path = OUT / name
        path.write_text(content, encoding="utf-8")
        print(f"wrote {path} ({len(content):,} chars)")


if __name__ == "__main__":
    main()
