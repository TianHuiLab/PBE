# -*- coding: utf-8 -*-
"""取01星测试期48路加热器开关分钟状态，核对背景负载是否由真实加热器投切造成。"""
import json
from pathlib import Path
import yaml
import numpy as np
import pandas as pd

OUT = Path("/data/wuyangjun/PBE/scratch_wholesat")
c = json.load(open("/data/wuyangjun/PBE/ResearchSpace/satellites/SCS-01-01/config/components.json"))
heaters = [x for x in c["components"] if x["id"].startswith("heater")]
codes = [x["mode"]["code"] for x in heaters]
id_by_code = {x["mode"]["code"]: x["id"] for x in heaters}

cfg = yaml.safe_load(Path("/data/wangcong/satmindData/agents/HE_agent/configs/dev-santi/configs_q00_status_check.yaml").read_text())["clickhouse"]
from clickhouse_driver import Client
cl = Client(host=cfg["host"], port=int(cfg["tcp_port"]), user=cfg["username"],
            password=cfg["password"], database=cfg["database"],
            connect_timeout=10, send_receive_timeout=300,
            settings={"server_side_params": True, "max_execution_time": 300})
pairs = ",".join(f"tuple('{x}', {x})" for x in codes)
SQL = (
    'SELECT t, param_code, count(*) n, round(avg(value),4) avg '
    'FROM (SELECT toStartOfInterval(onboard_time_bj, INTERVAL 1 MINUTE) AS t, '
    'tupleElement(kv,1) AS param_code, '
    "toFloat64OrNull(multiIf(tupleElement(kv,2)='开','1', tupleElement(kv,2)='关','0', tupleElement(kv,2))) AS value "
    'FROM chdb_3body.master_satellite_01 ARRAY JOIN [' + pairs + '] AS kv '
    'WHERE spacecraft_id={spacecraft_id:String} '
    'AND onboard_time_bj >= toDateTime({start:String}, {tz:String}) '
    'AND onboard_time_bj < toDateTime({end:String}, {tz:String})) '
    'WHERE value IS NOT NULL GROUP BY t, param_code ORDER BY t, param_code'
)
from datetime import datetime, timedelta
cur = datetime(2026, 9, 4); end = datetime(2026, 11, 6)
rows = []
while cur < end:
    stop = min(cur + timedelta(days=7), end)
    data, cols = cl.execute(SQL, params={"start": cur.strftime("%Y-%m-%d %H:%M:%S"),
                            "end": stop.strftime("%Y-%m-%d %H:%M:%S"),
                            "tz": "Asia/Shanghai", "spacecraft_id": "SCS-01-01"},
                            with_column_types=True)
    names = [n for n, _ in cols]
    for vals in data:
        rows.append(dict(zip(names, vals)))
    cur = stop
cl.disconnect()
df = pd.DataFrame(rows)
df["t"] = pd.to_datetime(df["t"]).dt.tz_localize("Asia/Shanghai")
df["unit"] = df["param_code"].map(id_by_code)
piv = df.pivot_table(index="t", columns="unit", values="avg")
piv.to_csv(OUT / "heater_minute.csv")
print("heater分钟矩阵:", piv.shape, "范围", piv.index.min(), "→", piv.index.max())

# 与背景对照
r = pd.read_csv(OUT / "wholesat_per_minute.csv", index_col=0, parse_dates=True)
j = r[["bg_true_vis_W", "obs_bus_W", "err_V_t0_W"]].join(piv, how="inner")
on_cols = list(piv.columns)
j["n_heater_on"] = j[on_cols].sum(axis=1)          # 48路开关on总数(含主备)
# 主备配对：zone active = 主 or 备
zones = {}
for x in heaters:
    nm = x["name"]
    key = nm.replace("主开关状态", "").replace("备开关状态", "").replace("开关状态", "")
    zones.setdefault(key, []).append(x["id"])
zone_on = pd.DataFrame({k: j[v].max(axis=1) for k, v in zones.items()})
j["n_zone_on"] = zone_on.sum(axis=1)
print("\n背景 vs 加热器on数 相关:")
print("  corr(bg, n_heater_on) =", round(j.bg_true_vis_W.corr(j.n_heater_on), 3))
print("  corr(bg, n_zone_on)   =", round(j.bg_true_vis_W.corr(j.n_zone_on), 3))
print("  corr(bus, n_heater_on)=", round(j.obs_bus_W.corr(j.n_heater_on), 3))
print("\nn_heater_on 分布:", j.n_heater_on.describe(percentiles=[.5]).round(2).to_dict())
print("\n按加热器on数分档的背景:")
j["hb"] = pd.cut(j.n_heater_on, [-1, 0, 2, 4, 6, 10, 48])
print(j.groupby("hb", observed=True)["bg_true_vis_W"].agg(["count", "mean", "median"]).round(1).to_string())
# 关键台阶段核对
for s, t, nm in [("2026-09-08 10:50", "2026-09-08 11:10", "09-08背景骤降"),
                 ("2026-09-24 10:30", "2026-09-24 10:42", "09-24背景骤降"),
                 ("2026-09-10 20:45", "2026-09-10 21:00", "09-10背景骤升")]:
    sub = j.loc[s:t]
    print(f"\n{nm}: n_heater_on {sub.n_heater_on.min():.0f}→{sub.n_heater_on.max():.0f}, "
          f"bg {sub.bg_true_vis_W.min():.0f}→{sub.bg_true_vis_W.max():.0f}W")
    print(sub[["obs_bus_W", "bg_true_vis_W", "n_heater_on", "n_zone_on"]].round(1).to_string())
j.to_csv(OUT / "heater_vs_background.csv")