# PBE_Pro SOC 下限 40% 与可用能力拆分

## 1. 结论

PBE_Pro 运营预测已切换为独立 policy：

- 任意电池 SOC 下限：`40%`；
- 额定容量：`65 Ah`；
- 母线标称电压：`28 V`；
- 额定能量：`65 × 28 = 1820 Wh = 1.82 kWh`；
- 下限能量：`0.40 × 1.82 = 0.728 kWh`；
- 蓄电池可用电量：
  `max(0, remaining_energy_kWh - 0.728)`；
- 蓄电池可用 Ah：
  `max(0, SOC - 0.40) × 65`；
- 放电 bookkeeping 在 40% floor 处停止；未满足部分记录为 `unserved_energy_at_floor_kWh`。

太阳阵和蓄电池的可供能力不再合成单一“可用电量”：

- 太阳阵：母线侧可用功率 W，以及逐步可用能量 Wh；
- 蓄电池：高于 40% floor 的存储能量 kWh/Ah；
- 两者单位与物理边界不同，禁止直接相加。

旧 5% benchmark、配置、history 和产物未修改。40% 版本使用新的：

```text
policy_id = pbe-pro-soc-floor-40
run_id = curve-benchmark-v2-socfloor40-20261119
core_case_set = PBE_Pro-Curve-Benchmark-v2-socfloor40-core_nonoverlap
```

## 2. Policy 配置

文件：

`satellites/SCS-01-01/replay_benchmark/policies/soc_floor_40.json`

关键字段：

```json
{
  "policy_id": "pbe-pro-soc-floor-40",
  "soc_floor": 0.4,
  "floor_energy_kWh": 0.728,
  "comparison_policy": "policy_change_not_improvement"
}
```

入口：

```powershell
python curve_benchmark.py `
  --profile-dir satellites/SCS-01-01 `
  --out-dir satellites/SCS-01-01/replay_benchmark/v2-socfloor40 `
  --policy-config satellites/SCS-01-01/replay_benchmark/policies/soc_floor_40.json `
  --run-id curve-benchmark-v2-socfloor40-20261119
```

不传 `--policy-config` 时继续使用 profile 的历史 5% floor，旧基准可复现。

## 3. 新增曲线字段

逐案例 `prediction_curves.csv` / `replay_series.csv` 口径：

| 字段 | 单位 | 说明 |
|---|---|---|
| `solar_array_available_power_W` | W | 预测的太阳阵母线侧当前可用功率 |
| `observed_solar_array_available_power_W` | W | 实际方案 B 太阳代理；阴影期强制为 0 |
| `solar_array_available_energy_step_Wh` | Wh/step | `power_W × duration_s / 3600` |
| `battery_available_energy_Wh` | Wh | 预测蓄电池高于 40% floor 的可用电量 |
| `battery_available_energy_kWh` | kWh | 上式 / 1000 |
| `battery_available_Ah` | Ah | 预测的 floor 以上可用 Ah |
| `predicted_battery_available_energy_kWh` | kWh | 预测值显式列 |
| `observed_battery_available_energy_kWh` | kWh | 实际 V-SOC 条件下的 floor 以上电量 |
| `predicted_solar_array_available_energy_step_Wh` | Wh/step | 预测太阳阵逐步能量 |
| `observed_solar_array_available_energy_step_Wh` | Wh/step | 实际太阳代理逐步能量 |

保留：

- SOC；
- 剩余 Ah/kWh；
- 总负载和背景负载；
- 电池充电/放电；
- 逐单机功率；
- `soc_floor`。

### 3.1 两个新 RMSE 口径

- `solar_array_available_power_nrmse_pct`：
  覆盖全部时间步，阴影期为 0 W，再除以实际全窗口均值；
- `battery_available_energy_curve_nrmse_pct`：
  对 floor 以上电池可用电量曲线计算 RMSE，再除以额定 1.82 kWh。

它们与旧的“仅在阳照有效样本上评价太阳多项式”的 `solar_power_nrmse_pct`
不是同一个分母，不能混用。

## 4. 图表

总报告：

`satellites/SCS-01-01/replay_benchmark/v2-socfloor40/benchmark_report.html`

CORE-S020 专题：

`satellites/SCS-01-01/replay_benchmark/v2-socfloor40/cases/core/CORE-S020/case_report.html`

图中包含：

- SOC 实际/forcing/planning 曲线；
- 红色虚线 `SOC = 40% · 运营下限`；
- 蓄电池 floor 以上可用电量 kWh；
- 太阳阵母线可用功率 W；
- 太阳阵逐步可用能量 Wh；
- CORE-S020 终点指标表。

## 5. 主集结果

82 个 core、63 个日期，两种模式均 0 失败；sliding 1,166 个窗口同时重跑。

日期等权主集：

| 指标 | forcing | planning |
|---|---:|---:|
| SOC MAE pp ↓ | 0.9368 | 0.8416 |
| SOC NRMSE % ↓ | 1.1072 | 1.0072 |
| 终端 SOC 误差 pp ↓ | 1.5690 | 1.4479 |
| 最低 SOC 误差 pp ↓ | 0.4837 | 0.4815 |
| 终端电池可用电量 kWh 预测 | 0.8849 | 0.8829 |
| 终端电池可用电量 kWh 实际 | 0.8639 | 0.8639 |
| 终端电池可用电量误差 kWh ↓ | 0.0286 | 0.0264 |
| 终端电池可用 Ah 预测 | 31.6029 | 31.5306 |
| 终端电池可用 Ah 实际 | 30.8546 | 30.8546 |
| 终端电池可用 Ah 误差 ↓ | 1.0198 | 0.9411 |
| 太阳阵母线功率均值 W | 318.9467 | 304.6946 |
| 太阳阵功率 NRMSE % ↓ | 0 | 11.9338 |
| 太阳阵逐步能量 kWh | 0.04659 | 0.04451 |
| 太阳阵能量绝对相对误差 % ↓ | 0.5664 | 6.6277 |
| 终端太阳阵功率 W 预测 | 299.5097 | 318.0470 |
| 终端太阳阵功率 W 实际 | 299.5097 | 299.5097 |
| 终端太阳阵功率误差 W ↓ | 0 | 29.4116 |

SOC 与 5% 版本相同，因为当前 6–12 分钟窗口没有触达 40% floor。
这不能解释成 40% policy 改善或恶化；变化主要是可用电量定义和新增曲线。

## 6. CORE-S020

窗口：2026-09-16 20:28–20:37，mixed，horizon 9 分钟，high load，quiet。

| 模式 | 终端 SOC 误差 pp ↓ | 电池可用 kWh 预测 | 电池可用 kWh 实际 | 电池可用误差 kWh ↓ | 终端太阳功率 W 预测 | 终端太阳功率 W 实际 | 太阳功率误差 W ↓ |
|---|---:|---:|---:|---:|---:|---:|---:|
| forcing | 6.6756 | 0.7192 | 0.8407 | 0.1215 | 480.3119 | 480.3119 | 0 |
| planning | 6.7664 | 0.7175 | 0.8407 | 0.1231 | 378.0484 | 480.3119 | 102.2635 |

另：

- 电池可用 Ah 预测：forcing `25.6847 Ah`，planning `25.6256 Ah`；
- 电池可用 Ah 实际：`30.0238 Ah`；
- 太阳阵逐步可用能量：forcing `0.008005 kWh`，planning `0.006301 kWh`，
  实际 `0.008005 kWh`；
- planning 太阳能量绝对相对误差 `21.2911%`。

CORE-S020 在这一段从阴影过渡到阳照，因此太阳功率在小窗口后段快速上升。
终点误差不是整段恒定偏差；逐分钟图仍保留。

## 7. 历史与版本

新增 history：

- 两种模式各 1 条；
- case_set 为 v2-socfloor40；
- 首次运行状态 `PASS`，仅表示基线建立；
- 不与 v1 5% case_set 比较改善/恶化。

全量台账：

`satellites/SCS-01-01/replay_evaluation/history/`

Benchmark 快照：

`satellites/SCS-01-01/replay_benchmark/v2-socfloor40/history/`

## 8. 产物

- `replay_benchmark/v2-socfloor40/benchmark_metrics_windows.csv`
- `replay_benchmark/v2-socfloor40/benchmark_metrics_aggregate.json`
- `replay_benchmark/v2-socfloor40/benchmark_metrics_strata.csv`
- `replay_benchmark/v2-socfloor40/benchmark_worst_cases.csv`
- `replay_benchmark/v2-socfloor40/benchmark_report.html`
- `replay_benchmark/v2-socfloor40/manifest.json`
- `replay_benchmark/v2-socfloor40/cases/core/CORE-S020/case_report.html`
- `replay_benchmark/v2-socfloor40/cases/core/CORE-S020/prediction_curves.csv`
- `replay_benchmark/v2-socfloor40/cases/core/CORE-S020/case_metrics.csv`

## 9. 验证

- SOC 40% floor energy：`0.728 kWh`；
- battery available formula：通过；
- 放电在 40% 停止：通过；
- 阴影像素太阳功率 0 W：通过；
- 阳照太阳功率 >0：通过；
- solar step Wh 与功率/时长一致：通过；
- SVG 含红色虚线、`SOC = 40% · 运营下限`：通过；
- 旧 profile 5% 配置仍为 `0.05`：通过；
- v2 policy 确定性、manifest/hash、history 新 case_set：通过。

## 10. 边界

- 40% 是运营规划下限，不是电池厂设计最小容量、SOH 或真实故障阈值；
- 太阳阵可用功率仍是方案 B 代理与母线侧模型，不是独立阵列测量；
- 蓄电池可用能量来自 TMD019/V-SOC 与额定容量×标称电压 bookkeeping；
- CORE-S020 的 terminal/min SOC 仍受 V-SOC 电压量化影响；
- 当前只有 63 个 SON 留出日期、813 个分钟点、6–12 分钟短段；
- 该 policy 改变不能用于宣称模型精度改善或全季节泛化。
