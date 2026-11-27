# SCS-01-01 进阶未来能源预测样例

本目录是进阶入口的可执行样例，不是 SCS-01-01 在轨定轨或太阳阵标定档案。

| 文件 | 用途 |
|---|---|
| `example_advanced_input.json` | 当前状态、未来程控任务和电池假设 |
| `synthetic_orbit_solar.json` | 明确标注的合成二体轨道、姿态、太阳阵和阴影配置 |
| `example_output/advanced_forecast_timeline.csv` | 逐分钟相位、太阳阵、电池容量/可用能量、总负载和逐单机功率 |
| `example_output/advanced_forecast_summary.json` | 窗口能量、最低 SOC、相位转换、参数和证据边界 |
| `example_output/advanced_forecast_curves.html` | 无外部依赖的离线 SVG 曲线报告 |

在 `ResearchSpace` 目录执行：

```powershell
python advanced_energy_forecast.py `
  --request satellites/SCS-01-01/advanced_forecast/example_advanced_input.json `
  --models satellites/SCS-01-01/power_model/unit_power_models.json `
  --orbit-config satellites/SCS-01-01/advanced_forecast/synthetic_orbit_solar.json `
  --profile-dir satellites/SCS-01-01/config `
  --out-dir satellites/SCS-01-01/advanced_forecast/example_output
```

进阶输入不接收 `phase_segments`。未来光照由轨道/太阳几何自动计算；
样例窗口产生阳照 → 半影 → 本影 → 半影 → 阳照转换。

证据边界：

- 轨道为二体规划传播，没有 J2、阻力、第三体或机动；
- 太阳方向为低精度解析星历；
- 阴影为角圆盘本影/半影近似，整阵按均匀光照分数缩放；
- 样例姿态为理想太阳跟踪；
- 太阳阵效率链和当前状态为合成值；
- 电池为额定容量 × 标称电压 bookkeeping，不是飞行级 SOC/SOH。

完整公式与输入输出口径见
[20 号方法文档](../../../20_进阶未来能源预测_轨道太阳与电池簿记.md)。
