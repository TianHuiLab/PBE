# PBE_Pro Curve Benchmark v1 产物

- 卫星：SCS-01-01
- `run_id`：`curve-benchmark-v1-core-sliding-20261118`
- Core：82 个互不重叠窗口
- Sliding：1,166 个重叠压力窗口
- 日期：63
- 有效分钟：813
- 冻结模型预测失败：0

## 主集基线

| 模式 | SOC MAE pp ↓ | SOC NRMSE % ↓ | 终端 SOC pp ↓ | 最低 SOC pp ↓ | 太阳能 NRMSE % ↓ | 负载 NRMSE % ↓ |
|---|---:|---:|---:|---:|---:|---:|
| forcing | 0.9368 | 1.1072 | 1.5690 | 0.4837 | 0 | 11.8001 |
| planning | 0.8416 | 1.0072 | 1.4479 | 0.4815 | 10.8408 | 11.8001 |

## 主要文件

- [离线报告](benchmark_report.html)
- [主集与压力集机器摘要](benchmark_metrics_aggregate.json)
- [Core+Sliding 逐窗口 raw metrics（2,496 行）](benchmark_metrics_windows.csv)
- W01–W05 legacy raw metrics：修复后的生成器单独输出；历史 v1 初版未拆出
- [分层指标](benchmark_metrics_strata.csv)
- [最差窗口](benchmark_worst_cases.csv)
- [案例索引](index.csv)
- [Manifest](manifest.json)
- [预测请求](inputs.jsonl)
- [真实标签](labels.jsonl)
- [Core 案例](cases/core/)
- [Sliding 案例](cases/sliding/)
- [收敛台账快照](history/)

## 使用边界

`core_nonoverlap` 是主效果判断集；`sliding_stress` 只用于压力和稳定性覆盖，
窗口互相重叠，不能当作独立样本。W01–W05 保留为 legacy reference，
不重复计入主集汇总。

当前数据只有 63 个 SON 日期、813 个分钟点和 6–12 分钟短段；
SOC 为 TMD019/V-SOC 条件标签，太阳为方案 B 代理，任务为历史功率变化反推。
不能据此宣称全季节、全寿命或飞行级泛化能力。

完整方法与结果见
[22 号方法文档](../../../../22_PBE_Pro曲线预测基准v1.md)。

## 复现

```powershell
cd ResearchSpace
python curve_benchmark.py `
  --profile-dir satellites/SCS-01-01 `
  --run-id curve-benchmark-v1-core-sliding-20261118
```

同一 `run_id` 会拒绝覆盖。
