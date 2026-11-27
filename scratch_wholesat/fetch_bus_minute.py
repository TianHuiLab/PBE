# -*- coding: utf-8 -*-
"""SCS-01-01 整星母线遥测分钟取数（口径与 s1_fetch.py SQL_WIDE 完全一致）。

只取整星比对所需代号：TMD016 母线电压 / TMD017 太阳阵侧母线电流 / TMD018 负载电流 /
TMD019 蓄电池电压 / TMD009 太阳阵总电流 / TMK5315 阳照区标志。
分钟口径：toStartOfInterval(onboard_time_bj, 1 MINUTE)，avg 保留 4 位小数；
整星负载功率代理 = 同分钟 TMD016 均值 × TMD018 均值（与单机 observed_power_W 同口径）。
凭据：运行时从服务器环境配置读取（只读账号），不打印、不落盘。
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

RS = Path("/data/wuyangjun/PBE/ResearchSpace")
sys.path.insert(0, str(RS))
from s3_run import sha256_file  # noqa: E402

CFG_YAML = Path("/data/wangcong/satmindData/agents/HE_agent/configs/dev-santi/configs_q00_status_check.yaml")
OUT = Path("/data/wuyangjun/PBE/scratch_wholesat")
CODES = ["TMD016", "TMD017", "TMD018", "TMD019", "TMD009", "TMK5315"]
NAMES = {"TMD016": "母线电压", "TMD017": "太阳阵侧母线电流", "TMD018": "负载电流",
         "TMD019": "蓄电池电压", "TMD009": "太阳阵总电流", "TMK5315": "阳照区标志"}
START = datetime(2025, 12, 26)
END = datetime(2026, 11, 6)

SQL_WIDE = (
    'SELECT t, param_code, count(*) n, round(avg(value),4) avg, '
    'round(min(value),4) mn, round(max(value),4) mx, '
    'round(stddevSamp(value),4) sd, '
    "multiIf(uniqExactIf(raw_state, raw_state != '') = 0, '', "
    "uniqExactIf(raw_state, raw_state != '') = 1, anyIf(raw_state, raw_state != ''), "
    "'__mixed__') AS state_text "
    'FROM (SELECT toStartOfInterval(onboard_time_bj, INTERVAL 1 MINUTE) AS t, '
    'tupleElement(kv,1) AS param_code, '
    'toFloat64OrNull(tupleElement(kv,2)) AS value, '
    "if(isNull(toFloat64OrNull(tupleElement(kv,2))), "
    "ifNull(tupleElement(kv,2), ''), '') AS raw_state "
    'FROM chdb_3body.master_satellite_01 ARRAY JOIN [{pairs}] AS kv '
    'WHERE spacecraft_id={spacecraft_id:String} '
    'AND onboard_time_bj >= toDateTime({start:String}, {tz:String}) '
    'AND onboard_time_bj < toDateTime({end:String}, {tz:String})) '
    "WHERE value IS NOT NULL OR raw_state != '' "
    'GROUP BY t, param_code ORDER BY t, param_code'
).replace('{pairs}', ','.join(f"tuple('{c}', {c})" for c in CODES))


def main():
    cfg = yaml.safe_load(CFG_YAML.read_text())
    ch = cfg["clickhouse"]
    from clickhouse_driver import Client
    client = Client(host=ch["host"], port=int(ch.get("tcp_port", 9000)),
                    user=ch["username"], password=ch["password"],
                    database=ch.get("database", "chdb_3body"),
                    connect_timeout=10, send_receive_timeout=300,
                    settings={"server_side_params": True, "max_execution_time": 300})
    print("auth OK, server:", client.execute("SELECT version()")[0][0])

    out_csv = OUT / "bus_minute.csv"
    tmp = out_csv.with_suffix(".csv.tmp")
    import csv
    nrows = 0
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["t", "param_code", "param_name", "count", "avg", "mn", "mx", "sd", "state_text"])
        cursor = START
        while cursor < END:
            stop = min(cursor + timedelta(days=7), END)
            params = {"start": cursor.strftime("%Y-%m-%d %H:%M:%S"),
                      "end": stop.strftime("%Y-%m-%d %H:%M:%S"),
                      "tz": "Asia/Shanghai", "spacecraft_id": "SCS-01-01"}
            data, cols = client.execute(SQL_WIDE, params=params, with_column_types=True)
            names = [n for n, _ in cols]
            for vals in data:
                r = dict(zip(names, vals))
                t = r["t"]
                if isinstance(t, datetime):
                    t = t.strftime("%Y-%m-%d %H:%M:%S")
                w.writerow([t, r["param_code"], NAMES.get(r["param_code"], ""),
                            r["n"], r["avg"], r["mn"], r["mx"], r["sd"], r.get("state_text", "")])
                nrows += 1
            print(f"  {cursor:%Y-%m-%d} → {stop:%Y-%m-%d}: 累计 {nrows} 行", flush=True)
            cursor = stop
    client.disconnect()
    digest = sha256_file(tmp)
    manifest = {
        "satellite_id": "SCS-01-01", "source": "chdb_3body.master_satellite_01",
        "window_start_inclusive": START.isoformat(), "window_end_exclusive": END.isoformat(),
        "timezone": "Asia/Shanghai", "time_column": "onboard_time_bj",
        "aggregation_seconds": 60, "param_codes": CODES, "row_count": nrows,
        "data_sha256": digest, "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
        "caliber": "与 ResearchSpace/s1_fetch.py SQL_WIDE 相同（分钟 avg，round 4）",
    }
    tmp.replace(out_csv)
    (OUT / "bus_minute.manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(f"[saved] {out_csv}  rows={nrows}  sha256={digest[:16]}…")


if __name__ == "__main__":
    main()