# PBE_Pro Curve Benchmark v1

## 1. 结论

已在 SCS-01-01 的全部 63 个时序留出日期上实际生成并回放：

- `core_nonoverlap`：82 个连续段，每段一个窗口，共 82 个互不重叠主评估窗口；
- `sliding_stress`：3/5/8/10 分钟全部可行起点，共 1,166 个重叠压力窗口；
- `legacy_reference`：现有 W01–W05，单独展示，不进入主集汇总；
- 两档冻结模型 `forcing_replay`、`planning_replay`，共 2,496 条 raw metric；
- 预测失败数 0。

主集可做当前留出集上的主要效果判断。滑动集只代表覆盖范围和稳定性压力，
不是独立样本，不报告置信区间，也不能据此扩大泛化范围。

## 2. 数据范围

| 项目 | 数值 |
|---|---:|
| 留出日期 | 63 |
| 有效分钟 | 813 |
| 连续观测段 | 82 |
| 单段分钟点 | 6–12 |
| Core 窗口 | 82 |
| Sliding 窗口 | 1,166 |
| Core 日期等权地区 | 63 |
| 时季 | 仅 SON |

训练严格小于 `2026-09-04T00:00:00+08:00`。单机模型和太阳模型均训练至
`2026-09-03T11:00:00`。测试日期整日排除，没有测试集重拟合或调参。

## 3. 测试集设计

### 3.1 core_nonoverlap

对每个连续观测段：

```text
horizon = min(10, segment_observed_samples - 1)
window  = [segment_start, segment_start + horizon]
```

每段只生成一个窗口，`overlapping=false`、`is_independent_sample=true`。

Core 覆盖：

- 相位：sun 60、eclipse 19、mixed 3；
- Horizon：5–10 分钟，其中 7–10 分钟占 80/82；
- 观测负载：low 24、medium 33、high 25；
- 任务变化：quiet 19、single_transition 30、multi_transition 33；
- 季节：全部为 SON，不能给出跨季节结论。

### 3.2 sliding_stress

从同一批连续段生成一分钟步长滑动窗口，覆盖每个可行起点的：

```text
3, 5, 8, 10 minutes
```

覆盖：

- 3 分钟：567；
- 5 分钟：403；
- 8 分钟：160；
- 10 分钟：36；
- 相位：sun 830、eclipse 320、mixed 16；
- 负载：low 315、medium 464、high 387；
- 任务：quiet 585、single 400、multi 181。

所有滑动窗口均标记 `overlapping=true`、`is_independent_sample=false`。

### 3.3 legacy_reference

W01–W05 原始回放结果保留为参照。它们与 core 的部分连续段重叠，
但不重复计入主集统计。

## 4. 主集结果

### 4.1 日期等权汇总

| 模式 | SOC MAE pp ↓ | SOC RMSE pp ↓ | SOC NRMSE % ↓ [95% 日期聚类 CI] | 终端 SOC pp ↓ [CI] | 最低 SOC pp ↓ [CI] |
|---|---:|---:|---:|---:|---:|
| forcing | 0.9368 | 1.1072 | 1.1072 [1.0094, 1.2129] | 1.5690 [1.3656, 1.7824] | 0.4837 [0.2677, 0.7286] |
| planning | 0.8416 | 1.0072 | 1.0072 [0.9099, 1.1174] | 1.4479 [1.2474, 1.6575] | 0.4815 [0.2648, 0.7259] |

| 模式 | 可用能量 NRMSE % ↓ | 太阳 NRMSE % ↓ [CI] | 负载 NRMSE % ↓ [CI] | 太阳能量绝对相对误差 % ↓ | 负载能量绝对相对误差 % ↓ |
|---|---:|---:|---:|---:|---:|
| forcing | 1.1072 | 0 [0, 0] | 11.8001 [9.7189, 14.5508] | 0.9515 | 7.7397 |
| planning | 1.0072 | 10.8408 [9.4363, 12.3856] | 11.8001 [9.7189, 14.5508] | 5.9851 | 7.7397 |

其他：

- 电池充电功率 RMSE：forcing `18.2780 W ↓`，planning `34.0189 W ↓`；
- 电池放电功率 RMSE：forcing `5.8698 W ↓`，planning `6.4549 W ↓`；
- 任务单机功率 NRMSE 均值：两档均 `18.9481% ↓`；
- 状态对齐 `811` 点，功率对齐 `729` 步，状态/功率弃配均为 0。

SOC 曲线包括相同初始状态锚点和每个窗口终点。SOC 标签为 TMD019/V-SOC
条件映射，电压量化台阶会直接影响最低 SOC 和终端误差。

### 4.2 分层结果

相位：

| 相位 | n / 日期 | forcing SOC NRMSE ↓ | forcing 终端 SOC ↓ | planning SOC NRMSE ↓ | planning 太阳能 NRMSE ↓ |
|---|---:|---:|---:|---:|---:|
| sun | 60 / 51 | 0.9785 | 1.3790 | 0.8425 | 10.5485 |
| eclipse | 19 / 17 | 1.5788 | 2.1318 | 1.5788 | N/A |
| mixed | 3 / 3 | 2.7295 | 6.1347 | 2.8418 | 31.0813 |

Mixed 窗口最少，但 SOC 和任务/负载误差最差；其结论受 3 个窗口、
3 个日期限制。Eclipse 的 SOC 误差明显高于太阳窗口。

Horizon：

| horizon | n | forcing SOC NRMSE ↓ | planning SOC NRMSE ↓ | 负载 NRMSE ↓ |
|---|---:|---:|---:|---:|
| 7 | 12 | 0.9045 | 0.8071 | 6.8745 |
| 8 | 12 | 1.1431 | 1.1398 | 11.1188 |
| 9 | 22 | 1.1866 | 1.0768 | 10.7940 |
| 10 | 34 | 1.2901 | 1.1385 | 16.3527 |

误差总体随 horizon 延长而增加；10 分钟窗口的 SOC、终端和负载误差均较高。
5/6 分钟各只有 1 个窗口，不单独用于趋势结论。

负载分位：

| 负载层 | n / 日期 | forcing SOC NRMSE ↓ | forcing 终端 SOC ↓ | planning 太阳能 NRMSE ↓ |
|---|---:|---:|---:|---:|
| low | 24 / 22 | 0.9075 | 1.0035 | 12.4724 |
| medium | 33 / 32 | 1.0172 | 1.6042 | 8.8866 |
| high | 25 / 19 | 1.5889 | 2.3704 | 30.6349 |

高负载窗口的 SOC/终端误差最差；低负载的负载 NRMSE 反而较大，主要是
NRMSE 分母较小，不应解释为低负载模型更差。

任务变化：

| 任务层 | n / 日期 | forcing SOC NRMSE ↓ | forcing 终端 SOC ↓ | planning SOC NRMSE ↓ |
|---|---:|---:|---:|---:|
| quiet | 19 / 17 | 1.4301 | 2.2397 | 1.4034 |
| single | 30 / 28 | 0.9626 | 1.2690 | 0.8391 |
| multi | 33 / 27 | 1.2395 | 1.8528 | 1.1243 |

`quiet` 并不更好，说明未列背景负载变化、固定背景负载和 SOC 电压量化
仍然构成重要误差来源；任务变化数量本身不能解释全部 SOC 误差。

## 5. 滑动压力集

| 模式 | SOC NRMSE median ↓ | SOC NRMSE P95 ↓ | SOC NRMSE max ↓ | 终端 SOC P95 ↓ | 太阳能 NRMSE P95 ↓ | 负载 NRMSE P95 ↓ | 负载 max ↓ |
|---|---:|---:|---:|---:|---:|---:|---:|
| forcing | 0.5753 | 1.8482 | 6.0092 | 2.4526 | 0 | 25.2454 | 101.8153 |
| planning | 0.5016 | 1.8692 | 6.3747 | 2.4526 | 33.5595 | 25.2454 | 101.8153 |

滑动窗口可以显著放大短时相位、任务和负载变化的影响。其最大值只表示压力覆盖，
不能作为独立样本的置信上限，也不能把 1,166 个重叠窗口当作 1,166 个独立案例。

## 6. 最差 Core 窗口

按 SOC 曲线 NRMSE 排序：

### forcing_replay

1. `CORE-S009`：2.9054%，eclipse，9 分钟，high load，quiet；
2. `CORE-S073`：2.8929%，eclipse，10 分钟，high load，multi；
3. `CORE-S025`：2.7895%，mixed，9 分钟，high load，quiet；
4. `CORE-S020`：2.7566%，mixed，9 分钟，high load，multi；
5. `CORE-S013`：2.6423%，mixed，10 分钟，high load，multi。

### planning_replay

1. `CORE-S025`：2.9847%，mixed，9 分钟，high load，quiet；
2. `CORE-S009`：2.9054%，eclipse，9 分钟，high load，quiet；
3. `CORE-S073`：2.8929%，eclipse，10 分钟，high load，multi；
4. `CORE-S020`：2.7787%，mixed，9 分钟，high load，multi；
5. `CORE-S013`：2.7619%，mixed，10 分钟，high load，multi。

共同特征是 eclipse/mixed、高负载、较长窗口。该共同性只是当前样本的描述特征，
不是已经证明的根因。

## 7. 与 W01–W05 的差异

Core 日期等权指标相对 legacy 五窗口均值：

| 模式 | SOC NRMSE 差 | 终端 SOC 差 | 最低 SOC 差 | 太阳能 NRMSE 差 | 负载 NRMSE 差 |
|---|---:|---:|---:|---:|---:|
| forcing | +0.0166 pp | +0.3082 pp | +0.1834 pp | 0 | +1.5720 pp |
| planning | +0.0379 pp | +0.3244 pp | +0.1812 pp | +0.5998 pp | +1.5720 pp |

正差表示 core 误差更大。W01–W05 是此前选定的 5 个窗口，不等于完整留出分布的
无偏概括；82 窗口主集更完整，但也仍只覆盖当前 63 个日期。

## 8. 产物

根目录：`satellites/SCS-01-01/replay_benchmark/v1/`

| 文件/目录 | 内容 |
|---|---|
| `cases/core/` | 82 个 core 案例：input、current_state、task_plan、label、metadata、observed_soc |
| `cases/sliding/` | 1,166 个滑动案例，同一案例结构 |
| `manifest.json` | 输入/代码 SHA-256、案例文件哈希、窗口和分层 |
| `index.csv` | 所有案例索引和分层标签 |
| `inputs.jsonl` | 预测请求、当前状态与历史反推任务 |
| `labels.jsonl` | 真实 SOC、能量标签与元数据 |
| `benchmark_metrics_windows.csv` | core+sliding 的 2,496 行 raw metrics |
| `legacy_reference_metrics.csv` | W01–W05 的 10 行 legacy raw metrics |
| `benchmark_metrics_aggregate.json` | 主集日期聚类统计、CI、滑动覆盖和 legacy 对照 |
| `benchmark_metrics_strata.csv` | 相位/时长/负载/任务/季节/月分层 |
| `benchmark_worst_cases.csv` | 两模式各 20 个最差 core 窗口 |
| `benchmark_report.html` | 离线报告与 worst-case 曲线 |
| `benchmark_failures.csv` | 失败案例；本次为空 |
| `history/` | 全局收敛台账快照和本次 benchmark 条目 |

## 9. 收敛台账

- 全局台账：
  `satellites/SCS-01-01/replay_evaluation/history/`
- Benchmark case_set：
  `PBE_Pro-Curve-Benchmark-v1-core_nonoverlap`
- 当前为首次 benchmark 基线，两模式均为 `PASS`，不声称相对改善；
- sliding_stress 不进入收敛门禁；
- 同一 `run_id` 重复运行会被拒绝。
- `--history-dir` 位于 `--out-dir` 内时，程序比较绝对路径和同一文件对象；
  source/destination 相同则跳过复制，并在 aggregate/manifest 的 `copy_audit`
  中记录 `same_file=true, copied=false`。

## 10. 复现

```powershell
cd ResearchSpace
python curve_benchmark.py `
  --profile-dir satellites/SCS-01-01 `
  --run-id curve-benchmark-v1-core-sliding-20261118
```

## 11. 边界

- `core_nonoverlap` 可做当前留出集的主要效果判断，但不能外推到全季节、全寿命；
- 63 个日期只有 813 个有效分钟，82 段均很短，terminal/minimum SOC 极易受量化影响；
- SOC 是 TMD019/V-SOC 条件标签，不是绝对容量或 SOH；
- 太阳是方案 B 代理，不是独立阵列测量；
- 电池充放电是母线差额推断，不是独立电池电流或物理闭合；
- 任务为 `retrospective_reconstructed_plan`，不是事前上注计划；
- planning 相位由回看案例提供，不是物理轨道模型预测；
- 滑动集重叠，只用于压力覆盖，不做独立样本置信区间；
- 当前没有温度、滞回、SOH、完整负载拓扑和可信在轨 TLE/姿态，因此不能给出飞行级结论。
