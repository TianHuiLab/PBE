# -*- coding: utf-8 -*-
"""全期(2025-12→2026-11)加热器on数按月，核对背景漂移的季节来源。"""
import json
from pathlib import Path
from datetime import datetime, timedelta
import yaml
import numpy as np
import pandas as pd

OUT = Path("/data/wuyangjun/PBE/scratch_wholesat")
c = json.load(open("/data/wuyangjun/PBE/ResearchSpace/satellites/SCS-01-01/config/components.json"))
codes = [x["mode"]["code"] for x in c["components"] if x["id"].startswith("heater")]
cfg = yaml.safe_load(Path("/data/wangcong/satmindData/agents/HE_agent/configs/dev-santi/configs_q00_status_check.yaml").read_text())["clickhouse"]
from clickhouse_driver import Client
cl = Client(host=cfg["host"], port=int(cfg["tcp_port"]), user=cfg["username"],
            password=cfg["password"], database=cfg["database"], connect_timeout=10,
            send_receive_timeout=300, settings={"server_side_params": True, "max_execution_time": 300})
pairs = ",".join(f"tuple('{x}', {x})" for x in codes)
SQL = ('SELECT t, count(*) n, round(avg(value),4) avg FROM ('
       'SELECT toStartOfInterval(onboard_time_bj, INTERVAL 1 MINUTE) AS t, '
       'tupleElement(kv,1) AS param_code, '
       "toFloat64OrNull(multiIf(tupleElement(kv,2)='开','1', tupleElement(kv,2)='关','0', tupleElement(kv,2))) AS value "
       'FROM chdb_3body.master_satellite_01 ARRAY JOIN [' + pairs + '] AS kv '
       'WHERE spacecraft_id={spacecraft_id:String} '
       'AND onboard_time_bj >= toDateTime({start:String}, {tz:String}) '
       'AND onboard_time_bj < toDateTime({end:String}, {tz:String})) '
       'WHERE value IS NOT NULL GROUP BY t, param_code ORDER BY t')
# 直接按分钟聚合每code，再python求on总数
SQL2 = ('SELECT t, param_code, round(avg(value),4) avg FROM ('
        'SELECT toStartOfInterval(onboard_time_bj, INTERVAL 1 MINUTE) AS t, '
        'tupleElement(kv,1) AS param_code, '
        "toFloat64OrNull(multiIf(tupleElement(kv,2)='开','1', tupleElement(kv,2)='关','0', tupleElement(kv,2))) AS value "
        'FROM chdb_3body.master_satellite_01 ARRAY JOIN [' + pairs + '] AS kv '
        'WHERE spacecraft_id={spacecraft_id:String} '
        'AND onboard_time_bj >= toDateTime({start:String}, {tz:String}) '
        'AND onboard_time_bj < toDateTime({end:String}, {tz:String})) '
        'WHERE value IS NOT NULL GROUP BY t, param_code ORDER BY t, param_code')
cur = datetime(2025, 12, 26); end = datetime(2026, 11, 6)
rows = []
while cur < end:
    stop = min(cur + timedelta(days=14), end)
    data, cols = cl.execute(SQL2, params={"start": cur.strftime("%Y-%m-%d %H:%M:%S"),
                            "end": stop.strftime("%Y-%m-%d %H:%M:%S"),
                            "tz": "Asia/Shanghai", "spacecraft_id": "SCS-01-01"}, with_column_types=True)
    nm = [n for n, _ in cols]
    rows += [dict(zip(nm, v)) for v in data]
    print(f"  {cur:%Y-%m-%d}→{stop:%Y-%m-%d} 累计{len(rows)}", flush=True)
    cur = stop
cl.disconnect()
df = pd.DataFrame(rows)
df["t"] = pd.to_datetime(df["t"]).dt.tz_localize("Asia/Shanghai")
piv = df.pivot_table(index="t", columns="param_code", values="avg")
n_on = piv.sum(axis=1)
mon = n_on.groupby(n_on.index.to_period("M")).agg(["mean", "count"])
print("\n=== 加热器on总数 按月（全期）===")
print(mon.round(2).to_string())
mon.to_csv(OUT / "heater_monthly.csv")
# 与背景按月对照（同状态带）
bl = pd.read_csv(OUT / "bus_minute.csv"); bl["t"] = pd.to_datetime(bl["t"]).dt.tz_localize("Asia/Shanghai")
bp = bl.pivot_table(index="t", columns="param_code", values="avg")
busload = (bp["TMD016"] * bp["TMD018"])
jj = busload.to_frame().join(n_on.rename("n_on"), how="inner")
jj["month"] = jj.index.to_period("M")
print("\n=== 母线负载 & 加热器on数 按月 ===")
print(jj.groupby("month").agg(bus_mean=("load_W", "mean"), n_on_mean=("n_on", "mean"), n=("load_W", "size")).round(2).to_string())