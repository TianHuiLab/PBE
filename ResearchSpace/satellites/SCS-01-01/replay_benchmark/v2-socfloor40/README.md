# PBE_Pro Curve Benchmark v2 · SOC floor 40%

- `run_id`: `curve-benchmark-v2-socfloor40-20261119`
- `policy_id`: `pbe-pro-soc-floor-40`
- SOC floor：40%
- 额定能量：1.82 kWh
- floor energy：0.728 kWh
- Core：82
- Sliding：1,166
- 预测失败：0

## 主集

| 模式 | SOC NRMSE % ↓ | 终端 SOC pp ↓ | 终端电池可用 kWh 预测 | 实际 | 误差 kWh ↓ | 太阳功率 NRMSE % ↓ |
|---|---:|---:|---:|---:|---:|---:|
| forcing | 1.1072 | 1.5690 | 0.8849 | 0.8639 | 0.0286 | 0 |
| planning | 1.0072 | 1.4479 | 0.8829 | 0.8639 | 0.0264 | 11.9338 |

## 文件

- [Benchmark 报告](benchmark_report.html)
- [CORE-S020 专题](cases/core/CORE-S020/case_report.html)
- [逐窗口指标](benchmark_metrics_windows.csv)
- [聚合指标](benchmark_metrics_aggregate.json)
- [分层指标](benchmark_metrics_strata.csv)
- [最差案例](benchmark_worst_cases.csv)
- [Manifest](manifest.json)
- [收敛台账快照](history/)
- [CORE-S020 曲线](cases/core/CORE-S020/prediction_curves.csv)

SOC 红色虚线为 40% 运营下限。太阳阵母线可用功率 W 与逐步 Wh、
蓄电池 floor 以上 kWh/Ah 分开输出，不求和。

该 policy 与旧 5% benchmark 是不同口径，不能把差异解释为模型改善或恶化。

方法和边界见
[23 号文档](../../../../23_PBE_Pro_SOC下限40与可用能力拆分.md)。
