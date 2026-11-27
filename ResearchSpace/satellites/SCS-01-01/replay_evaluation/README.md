# SCS-01-01 真实留出回放与收敛基线

本目录保存 W01–W05 的冻结模型回放结果。模型没有使用测试日期重新拟合。

## 当前基线

- `run_id`: `baseline-w01-w05-20261118`
- 案例：W01、W02、W03、W04、W05
- 有效日期：5
- 对齐状态样本：57
- 对齐功率步：52
- 状态/功率弃配：0 / 0

| 模式 | SOC MAE pp ↓ | SOC RMSE pp ↓ | SOC NRMSE % ↓ | 终端 SOC 误差 pp ↓ | 最低 SOC 误差 pp ↓ | 可用能量 NRMSE % ↓ | 太阳 NRMSE % ↓ | 负载 NRMSE % ↓ |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `forcing_replay` | 0.9285 | 1.0906 | 1.0906 | 1.2608 | 0.3003 | 1.0906 | 0.0000 | 10.2282 |
| `planning_replay` | 0.8160 | 0.9693 | 0.9693 | 1.1234 | 0.3003 | 0.9693 | 10.2409 | 10.2282 |

## 文件

| 文件 | 说明 |
|---|---|
| [current/replay_series.csv](current/replay_series.csv) | 预测、实际、带符号误差、绝对误差；SOC/容量/可用能量、太阳、负载、电池充放电和任务单机功率 |
| [current/replay_metrics.csv](current/replay_metrics.csv) | 逐案例、逐模式指标 |
| [current/replay_summary.json](current/replay_summary.json) | 聚合指标、指标方向、数据边界、模型/代码 SHA-256 与离线报告路径 |
| [current/replay_report.html](current/replay_report.html) | 无外部依赖的预测/实际/误差曲线和指标表 |
| [current/replay_manifest.json](current/replay_manifest.json) | 输出文件哈希 |
| [history/convergence_history.json](history/convergence_history.json) | 完整追加式收敛台账 |
| [history/convergence_history.csv](history/convergence_history.csv) | 面向表格工具的收敛台账 |

仓库对卫星目录内 CSV 有统一忽略规则；CSV 已实际生成，可用下方命令随时重建。

## 复现

在 `ResearchSpace` 目录执行：

```powershell
python replay_advanced_forecast.py `
  --profile-dir satellites/SCS-01-01 `
  --cases W01 W02 W03 W04 W05 `
  --modes forcing_replay planning_replay `
  --run-id baseline-w01-w05-20261118
```

再次运行同一 `run_id` 会被拒绝，避免覆盖历史记录。新基线或新模型版本必须使用
新 `run_id`，并按固定规则与当前基线比较。

## 边界

- 任务计划为 `retrospective_reconstructed_plan`；
- SOC 为 TMD019/V-SOC 条件标签；
- 太阳为方案 B 代理；
- 电池充放电为母线差额推断，不是独立电池测量；
- planning 相位来自冻结案例，没有独立 TLE/姿态预测验证；
- planning 的较低 SOC 误差不等于物理模型更准确，存在太阳/负载误差抵消。

完整方法和接受规则见
[21 号方法文档](../../../21_真实在轨预测回放与收敛评估.md)。
