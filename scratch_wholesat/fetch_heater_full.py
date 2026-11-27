# -*- coding: utf-8 -*-
"""取全期(2025-12-26→2026-11-06)48路加热器开关分钟状态矩阵，供训练期拟合+测试期评估。"""
import json
from pathlib import Path
from datetime import datetime, timedelta
import yaml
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
SQL = ('SELECT t, param_code, round(avg(value),4) avg FROM ('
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
    data, cols = cl.execute(SQL, params={"start": cur.strftime("%Y-%m-%d %H:%M:%S"),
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
piv.to_csv(OUT / "heater_minute_full.csv")
print("[saved] heater_minute_full.csv", piv.shape, piv.index.min(), "→", piv.index.max())