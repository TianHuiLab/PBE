# PBE_Pro YJ-3D 曲线预测基准 v1（SOC 运营下限 40%）

## 结论

YJ-3D 已建立独立的 PBE_Pro 40% SOC 运营下限基线。基准冻结时序前段训练、
后段测试，不重训、不调参；`forcing_replay` 使用实际 TMZS003 相位与实际
八路 BCR 输出，`planning_replay` 使用 YJ 时序留出太阳模型，相位仍为冻结
回看相位。

最终运行：

- `run_id`: `yj3d-pbe-pro-socfloor40-final-20261119+0800`
- policy: `pbe-pro-yj3d-soc-floor-40`
- 额定能量：`37.69 Ah × 25.27 V = 0.9524263 kWh`
- 40% floor energy：`0.38097052 kWh`
- 总回放：82 个案例 × 2 模式 = 164 条指标，0 失败
- 全量测试：278/278 通过

## 数据与覆盖

- 留出 cutoff：`2026-10-09T00:00:00`
- 模型支持留出分钟：26,138，覆盖 19 个日期、3 个长连续段
- `data_power_minute.csv` 可用分钟：25,019
- 缺失功率分钟：1,119；其中 2026-10-22 为 1 分钟，2026-10-27
  05:22 后为 1,118 分钟
- 缺失分钟不插值、不评分、不进入候选窗口
- core：19 个非重叠窗口，覆盖全部 19 个留出日期
- core horizon：10 分钟 7 个、30 分钟 6 个、45 分钟 6 个
- core 负载分层：low 7、medium 6、high 6
- stress：57 个固定 seed 的 date×horizon 抽样窗口，覆盖 19 日期 ×
  3 个 horizon；时间重叠、非独立，不报告 CI
- legacy：W01–W06 共 6 个窗口，单列且不进入 core 聚合

TMZS003 在本次留出期没有 `eclipse` 分钟；14 个 `未判定` 分钟集中在
2026-10-22 电池/母线与电流量程异常段，不能形成有效 SOC 主标签。因此
core 的有效相位只有 sun。该边界不表示卫星全寿命没有地影，也不把缺失或
坏标签伪造成阴影验证。

## Core 日期等权结果

| 模式 | SOC MAE ↓ | SOC RMSE ↓ | SOC P95 ↓ | 终端 SOC 误差 ↓ | 电池终端可用量误差 ↓ | BCR 功率 NRMSE ↓ | BCR 能量绝对误差 ↓ | 负载功率 NRMSE ↓ | 负载能量绝对误差 ↓ |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| forcing_replay | 0.030639 pp | 0.038893 pp | 0.063381 pp | 0.048427 pp | 0.000461 kWh | 0.000000% | 0.000000% | 10.969623% | 4.505121% |
| planning_replay | 0.027723 pp | 0.034654 pp | 0.055307 pp | 0.051898 pp | 0.000494 kWh | 8.671146% | 2.751034% | 10.969623% | 4.505121% |

## Horizon 结果

以下为按窗口简单平均，逐窗口结果见 `core_metrics.csv`。

| 模式 | Horizon | SOC MAE ↓ | SOC RMSE ↓ | 电池可用量终端误差 ↓ | BCR NRMSE ↓ | BCR 能量误差 ↓ | 负载 NRMSE ↓ | 负载能量误差 ↓ |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| forcing | 10 min | 0.005025 pp | 0.008685 pp | 0.000020 kWh | 0% | 0% | 10.992386% | 3.422960% |
| forcing | 30 min | 0.029393 pp | 0.037510 pp | 0.000461 kWh | 0% | 0% | 11.056570% | 5.365573% |
| forcing | 45 min | 0.061768 pp | 0.075519 pp | 0.000976 kWh | 0% | 0% | 10.856119% | 4.907189% |
| planning | 10 min | 0.000035 pp | 0.000112 pp | 0.000003 kWh | 9.506655% | 4.022792% | 10.992386% | 3.422960% |
| planning | 30 min | 0.027476 pp | 0.034609 pp | 0.000484 kWh | 8.028420% | 2.164496% | 11.056570% | 5.365573% |
| planning | 45 min | 0.060273 pp | 0.074997 pp | 0.001078 kWh | 8.339111% | 1.853853% | 10.856119% | 4.907189% |

SOC 误差随 horizon 增长，45 分钟明显高于 10 分钟；但所有 core 窗口的
观测端点和起点 V-SOC 都触及曲线上界，不能把低 SOC 误差理解为正常运行
区间的高精度。

## SOC 饱和与条件标签

- 19/19 个 core 窗口出现观测 SOC 饱和
- 饱和状态样本：166
- 饱和充电样本：123
- 19/19 个窗口起点和端点均触及 V-SOC 曲线上界
- 观测 SOC 路径为：窗口起点 V-SOC 锚点 + TMEA006 电流积分
- V-SOC 表仅适用于约 7.84 A 放电曲线附近条件
- 充电滞回、温度、倍率和老化均未建模
- `eta_charge=eta_discharge=1.0` 是 provisional 设计假设

因此，SOC 和电池可用量的低误差主要反映满电饱和与条件标签，不是独立绝对
SOC 真值，也不是 SOH 或容量结论。

## Legacy 与 Stress

W01–W06 legacy reference 不属于 core：

| 模式 | SOC MAE ↓ | 终端 SOC 误差 ↓ | 电池可用量终端误差 ↓ | BCR NRMSE ↓ | 负载 NRMSE ↓ |
| --- | ---: | ---: | ---: | ---: | ---: |
| forcing | 0.023607 pp | 0.029977 pp | 0.000286 kWh | 0% | 10.555178% |
| planning | 0.021499 pp | 0.038265 pp | 0.000364 kWh | 8.618075% | 10.555178% |

57 个 stress 窗口仅作覆盖/稳定性压力检查，非独立样本：

| 模式 | SOC MAE ↓ | 终端 SOC 误差 ↓ | 电池可用量终端误差 ↓ | BCR NRMSE ↓ | 负载 NRMSE ↓ |
| --- | ---: | ---: | ---: | ---: | ---: |
| forcing | 0.025621 pp | 0.037729 pp | 0.000359 kWh | 0% | 10.082912% |
| planning | 0.026971 pp | 0.039925 pp | 0.000380 kWh | 8.362657% | 10.082912% |

## 与 SCS-01-01 的关系

YJ-3D 与 SCS-01-01 的结果不可直接横向比较。SOC 标签、太阳能参考、容量/
电压、任务模型、留出日期、窗口长度和历史 floor 均不同。本基准只建立 YJ
在 40% policy 下的自身基线，不声明相比历史 0% policy 或 SCS 结果的改善。

## 产物

- 总报告：`satellites/YJ-3D/replay_benchmark/v1-socfloor40/benchmark_report.html`
- 汇总 JSON：`satellites/YJ-3D/replay_benchmark/v1-socfloor40/benchmark_metrics_aggregate.json`
- 逐窗口指标：`satellites/YJ-3D/replay_benchmark/v1-socfloor40/benchmark_metrics_windows.csv`
- 分层指标：`satellites/YJ-3D/replay_benchmark/v1-socfloor40/benchmark_metrics_strata.csv`
- 最差案例：`satellites/YJ-3D/replay_benchmark/v1-socfloor40/benchmark_worst_cases.csv`
- Manifest：`satellites/YJ-3D/replay_benchmark/v1-socfloor40/manifest.json`
- 收敛台账：`satellites/YJ-3D/replay_evaluation/history/convergence_history.json`
- 入口：`ResearchSpace/yj3d_curve_benchmark.py`
- 测试：`ResearchSpace/tests/test_yj3d_curve_benchmark.py`
