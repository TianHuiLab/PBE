# PBE_Pro 预测模型逻辑审计报告

- 分支:`PBE_pro`(HEAD `19fdec5`)
- 范围:进阶预测入口、轨道/太阳几何、单机功率与电池簿记、V-SOC、太阳代理校准、真实回放与曲线基准(SCS-01-01 与 YJ-3D 两链路)
- 方法:逐行读码 + 捆绑/项目 Python 最小复现;关键发现由 lead 独立复核
- 说明:本报告只指出问题,未改动任何源码;文档明示的已知边界(SOC 为 V-SOC 条件标签、太阳为方案 B/BCR 代理、任务回看重构、无温度/滞回/SOH、sliding 重叠不做独立 CI、仅 SON 季节)不计为新发现。

## 0. 结论速览

| 级别 | 数量 | 代表问题 |
|---|---:|---|
| 严重 | 2 | 轨道地球角半径公式错误;半影光照分数方向反置 |
| 高 | 1(两链路) | 太阳代理时间锚点训练/预测不一致 |
| 中 | 9 | 触底未供口径、最低可用电量不同源、弃光计入 accepted、V-SOC 钳位、多项式单机时钟重置、forcing 半影虚假误差、收敛门禁 None 放行、YJ horizon/分层混淆、旧输入相位表决 |
| 低 | 19 | 归一化误读、棘轮基线、边界校验缺口、时区静默、口径/元数据一致性等 |

**最致命的两条(严重)都在 `orbital_solar_power.py` 的阴影几何**,使进阶预测的太阳供给与 SOC 系统性偏乐观;文档 20 §6 的"已验证样例数值"正是用错误几何生成的。**高优先级的太阳时间锚点问题**则使 planning 模式太阳功率随窗口位置产生系统性偏差。现有测试套件(64 项,5 项因缺外部数据报错、其余通过)**未能覆盖上述任何一条**——因为合成测试把同样的锚点假设/η=1  baked-in,掩盖了缺陷。

---

## 1. 严重(Critical)

### 1.1 地球角半径公式错误,本影时长被系统性缩短约 20%
- 位置:`orbital_solar_power.py:487-488`
```python
earth_radius_angle = math.asin(math.sin(
    self.shadow["earth_radius_m"] / radius))
```
- 为什么错:从卫星看地球的正确角半径是 `asin(Re/r)`。代码写成 `asin(sin(Re/r))`;因 `Re/r∈(0,1)⊂(-π/2,π/2)`,`asin(sin(x))≡x`,实际得到的是**小角近似 `Re/r`**而非 `asin(Re/r)`。700 km 轨道 `Re/r=0.901`:代码 0.901 rad(51.62°),正确 1.122 rad(64.29°)。太阳角半径(489-490)同写法因 `Rs/d≈0.00465` 极小而"碰巧正确",地球半径比大则误差被放大。
- 独立复现:beta=0 圆轨道本影时长 代码≈1688 s vs 正确≈2105 s(**-19.8%**);整圈母线可用太阳能高估约 +10.9%。真实样例(2026-11-18 14:00–15:10)修正后最低 SOC 0.6695→0.6522、末 SOC 0.8271→0.7962、母线可用 0.4757→0.4192 kWh;样例起点 14:00 代码判"全阳",正确几何下卫星其实已在本影。
- 影响:系统性高估太阳供给、低估阴影时长与电池放电 → SOC/可用电量偏乐观,触底风险被低估;多圈窗口按锯齿累积。
- 修复:`earth_radius_angle = math.asin(Re/r)`;太阳角半径规范为 `asin(min(1, Rs/d))`;补"beta=0 圆轨道本影时长≈圆柱解析值"回归测试;刷新文档 20 §6 样例数值。

### 1.2 半影"光照分数"实为"被遮分数",方向反置且边界非物理跳变
- 位置:`orbital_solar_power.py:498-501`(用于辐照度 `:549-553`)
```python
area = _circle_overlap_area(sun_radius_angle, earth_radius_angle, separation)
fraction = area / (math.pi * sun_radius_angle ** 2)   # 这是被遮分数
```
- 为什么错:`_circle_overlap_area`(:101-124)返回日盘被地球盘遮挡的重叠面积,`area/(πθ_s²)` 是**被遮分数**,代码却直接当作 `sun_illumination_fraction` 返回并乘辐照度。正确应为 `1 - area/(πθ_s²)`。文档 20 §4.2 声称"U=1 阳照、U=0 本影",代码在半影内 U 随深入阴影而**上升**,与声明相反。
- 独立复现(700 km,半影带 64.024°–64.557°,宽 0.533°):separation 由 64.556°→64.025°(越进阴影),代码光照分数 0.0001→0.9999、功率 0.2 W→1360.8 W(**越进阴影功率越高**);正确应 0.9999→0.0001。太阳侧边界功率从 ~1361 W 突跳到 ~0 W,本影侧反之。相位标签(:502-508)在半影带边缘也随之错置。
- 影响:半影光照分数曲线、`shadow_load_kWh` 权重(`1-fraction`,advanced:400-404)与半影功率剖面全部反置/跳变。半影带很窄(每侧约 9 s)且反置剖面近似镜像对称,单独净能量误差部分自相抵消;但与 1.1 叠加后半影带整体落在错误位置,报告曲线与逐步权重失真。
- 修复:`fraction = 1.0 - area/(πθ_s²)` 再 clip;补"半影内 fraction 随 separation 减小单调下降、边界连续"测试。

---

## 2. 高(High)

### 2.1 太阳代理时间锚点训练/预测不一致(两链路结构性缺陷)
- 证据链(SCS-01-01):
  - 训练:`solar_power_calibration.py:110-124` 按**真实连续阳照段起点**重置 `elapsed`,`time_feature.reset_at="every continuous sunlight segment"`;产物为强时间依赖三次多项式 `P(t)=371.45+548.45t−2135.72t²+1492.94t³`(support [0,0.983] h)。
  - 契约:`unit_power_model.py:1846-1847` **强制 `phase_segments[0].start == 预测窗口起点`**,调用方无法表达"阳照段早在窗口前开始"。
  - 预测:`solar_power_provider.py:231-232` `elapsed=(midpoint - segment["start"])/3600`,即从窗口起点计。
  - 测试集:`stage2_testset.py:78-91` 单段覆盖窗口;真实案例 `CORE-S001` 阳照段起点=窗口起点 10:29(数据连续段边界,非出阴影时刻)。
- 为什么错:同一物理分钟,训练侧 elapsed 锚在真实出阴影时刻(可能在窗口前数十分),预测侧锚在窗口起点 → 对 mid-pass 窗口 elapsed 被错误重置为 0,多项式在错误时间点取值。
- 独立复现:9 min 阳照窗口若真实 elapsed≈0.5 h,窗口起点重置预测均值≈397 W vs 真实 mid-pass≈266 W(**高估约 49%**);真实 elapsed≈0.3 h 时亦高估约 37 W。偏差随窗口在阳照段中的位置变化,属系统性、位置依赖偏差。
- 影响:planning 模式太阳功率/SOC 系统性偏乐观;是 planning 太阳能 NRMSE(~10.8%)与 mixed/高负载窗口误差的重要来源。forcing 用实际方案 B 代理(`_ForcingSolarProvider`)不受此条影响。
- YJ-3D 同源:`yj3d_power_forecast.py:266-289` 训练按相位长段重置,但 TMZS003 几乎恒 sun,"段"长达 ~14 天 → 产物 `support_hours=[0,343.03]` 与"每阳照段重置"语义自相矛盾;预测窗口 ≤45 min 全 sun,elapsed 恒 0.008–0.74 h。因 YJ 模型由负载项主导(`P≈14.55+0.951·load`,时间系数 −0.0327 W/h),**净数值影响有限(数 W 级)**,主要危害是特征语义失真/support 误导/把无效时间项带入模型(纯时间多项式 CV 比常数还差:constant 26.64 W、degree3 505 W)。
- 修复:让训练与预测共用同一锚点——预测段起点应映射到训练所用真实阳照段起点(放宽 `:1846-1847` 约束并传入真实出阴影时刻或 `elapsed_offset`);YJ 要么用 BCR 跌落/轨道周期检测真实阳照段重置 elapsed,要么弃用 elapsed 项(纯负载模型)并修正 `time_feature`/`support_hours` 文案。

---

## 3. 中(Medium)

### 3.1 触底"未供电能"记在储存侧,比母线侧真实缺口大 1/η_dis
- 位置:`unit_power_model.py:1612-1619`(进阶透传 `advanced_energy_forecast.py:482-483`)
- `requested=-net_Wh/η_dis`(储存侧),`unserved_Wh += requested-accepted` 是储存侧少放量;负载真正没被供到的是母线侧 `(requested-accepted)*η_dis`。字段名 `unserved_energy_at_floor_kWh` 与报表"未供电能"是母线语义,且与 `bus_supply_capability_step_kWh` 不自洽(`load-Σbus_supply ≠ unserved`)。
- 复现:η_dis=0.97 时高估 3.09%(比值 1.03093);进阶样例 `load-Σbus_supply=2.995 Wh` vs `unserved=3.088 Wh`。现有测试用 η=1 故未覆盖。
- 修复:改记 `(requested-accepted)*η_dis`,或重命名为储存侧字段并另增母线侧未供字段,使恒等式成立;补 η<1 触底测试。

### 3.2 advanced `minimum_state` 的可用电量/相位与基类最低 SOC 不同源
- 位置:`advanced_energy_forecast.py:454-465` 取 `soc_end.idxmin()` 行的 `available_to_soc_floor_end_*`/光照相位;基类 `unit_power_model.py:1549` `minimum_soc=min(初始SOC, 各步soc_end)`。
- 为什么错:单调充电窗口最低点是 t=start 的初始 SOC,但追加字段取自首步末行 → 两组字段对应不同时刻/SOC,违背文档 20 §5.3"最低 SOC 及**对应**到 floor 的可用量"。
- 复现:minimum.soc=0.70(t=start)但 available_to_soc_floor_Ah 对应 soc_end=0.7098,高估约 1.5%(随步长/充电功率放大)。
- 修复:追加字段统一以基类 `minimum_soc/minimum_time` 同源重算,相位取 minimum_time 所在行。

### 3.3 `solar_to_bus_kWh` 含满电弃光电量,advanced 却标为 "accepted"
- 位置:`unit_power_model.py:1591` 全额累加 `solar_step_Wh`;`:1603-1610` 电池到顶后 accepted 受限,盈余无弃光/分流字段;`advanced_energy_forecast.py:471` `"solar_to_bus_accepted_kWh": energy["solar_to_bus_kWh"]`。
- 影响:电池满电的阳照窗口高估入母线太阳能量(可占阳照能量大头)。
- 修复:accepted 口径改为 `load+charge_bus-discharge_to_bus`,或新增 `shunt/curtailed_kWh` 字段。

### 3.4 V-SOC 越界静默钳位 + 曲线 SOC 下限(0.10)高于 soc_floor(0.05)
- 位置:`unit_power_model.py:1154-1163`(`np.interp` 端点钳位);`config/v_soc_curve.json` 点 SOC∈[0.10,1.00]、最低电压 22.82 V;`design_params.json` soc_floor=0.05。
- 为什么错:电压 <22.82 V(深放电)→ SOC 恒 0.10,初始 SOC 被高估(预测偏乐观);SOC∈[0.05,0.10) 区间电压输出饱和失真;曲线定义域与 floor 不对齐。
- 修复:越界电压报错或显式外推告警;曲线定义域与 soc_floor 对齐。

### 3.5 多项式单机 elapsed 在任务起点强制归零,restore 间隙冻结功率
- 位置:`unit_power_model.py:1576-1577`(elapsed 从 `_original_start`=任务起点)、`_expand_override_tasks:1963-1970`(restore 用快照恒定功率)、`_normalize_task_plan:1931-1940`(不传递 `elapsed_offset_seconds`,虽 :1570 支持)。
- 为什么错:训练口径是"连续运行片段起点起的小时数"(`_fit_polynomial:496`);对**已在运行、任务只是延续 active** 的多项式单机,elapsed 被错误重置,功率跳回 P(0)。与 2.1 太阳锚点同构。
- 复现:laser_processor_2 型持续开机 70 W → 任务起点跌回 50 W 再爬升。生产模型仅 1/25 单机为多项式,影响面小;对上升型曲线低估负载→高估 SOC。
- 修复:计划入口暴露 `elapsed_offset_seconds`,或 restore→同模式任务时继承运行时长;文档明确"任务=新开机"语义。

### 3.6 forcing 半影(mixed)分钟观测太阳置 0 但预测保留代理 → 虚假太阳能量误差
- 位置:`replay_advanced_forecast.py:784-789`(`solar_applicable = observed_phase=="sun"`,mixed→None);`curve_benchmark.py:933-936`(只把 eclipse 置 0,mixed 保持 NaN)、`:988-995`(能量求和 `.fillna(0)`)。
- 为什么错:同一"观测太阳"在功率 RMSE 里排除 mixed、在能量里当 0 计入,两侧口径不一致;forcing 预测侧半影功率=代理>0 → forcing 太阳能量误差凭空非零,违背该模式"隔离负载/电池误差"声明。
- 复现/产物:1 sun+1 mixed 区间 forcing 功率 RMSE=0 但能量绝对相对误差 53.3%;`v2-socfloor40` aggregate forcing 太阳功率 RMSE/NRMSE=0 但能量绝对相对误差 date_equal=0.566%、window_mean=1.834%;core 有 3 个 mixed 案例(S013/S020/S025)。
- 修复:mixed 区间两侧同掩码(能量求和也排除),或观测侧改用 `_actual_solar_power` 半影代理;补 mixed 单元测试。

### 3.7 收敛门禁:收敛向量指标为 None 时静默 PASS
- 位置:`replay_advanced_forecast.py:1346-1351`(`current is None` 直接算"不更差");`missing_metric_policy`(:141-153)只豁免 solar/load 的 None,未豁免收敛向量。
- 复现:prev soc=8.0、current soc=None、终端/最低改善 → PASS。
- 影响:终端/最低 SOC 没算出来反而能过门禁,缺测 run 可被记为 PASS,台账可信度受损。
- 修复:收敛向量三项 current 为 None 时判 REJECT/INCOMPLETE。

### 3.8 YJ-3D core 窗口 horizon 与负载/任务分层 `index%3` 锁相混淆
- 位置:`yj3d_curve_benchmark.py:952/968/969`:`CORE_HORIZONS[index%3]`、`load_targets[index%3]`、`task_targets[index%3]` 同周期。
- 为什么错:horizon10↔low↔quiet、30↔medium↔single、45↔high↔multi 结构锁相;doc 24" SOC 误差随 horizon 增长,45 min 明显高于 10 min"无法区分 horizon 效应与负载/任务层差异。SCS 基准无此问题(`curve_benchmark.py:758` 按段长定 horizon,分层取自真实数据)。
- 修复:horizon 分配与分层目标解耦(独立随机/轮换或显式配额),或在报告声明混淆并不做纯 horizon 归因。

### 3.9 energy_balancer 缺测回退表决误判相位(旧输入)
- 位置:`energy_balancer.py:213-224`:`sun=I_solar>=threshold`(NaN→False 参与邻域多数表决)、`rolling(5,center=True,min_periods=1)` 边缘平票 `roll>=0.5` 判"日照"。
- 复现:`[NaN,NaN,20,NaN,NaN]` 中间实测 20 A 被判"地影";`[20,0]` 第二个 0 A 因平票判"日照"。
- 影响:旧输入(无 `__mn/__mx` 极值列)分工况能量 e_sun/e_ecl 错配;现代含极值列分钟数据走 :205-212 不受影响。
- 修复:表决只在 known 样本上做(缺测不投票),平票判"未判定",边缘要求最小有效样本数。

---

## 4. 低(Low,边界/健壮性/口径一致性)

| # | 位置 | 问题 | 修复方向 |
|---|---|---|---|
| 4.1 | `unit_power_model.py:1032-1033` | `_normalize_soc(1.02)→0.0102`:小数 SOC 略超 1(102% 噪声)被灾难性误读为 1.02% | 入口显式声明单位;(1,1.5] 报错而非猜百分数 |
| 4.2 | `replay_advanced_forecast.py:1405-1409` | REJECT 的 run 成为下次比较基线(棘轮效应),误差可相对接受基线漂移后"被洗白" | 与最近一次 PASS/历史最优比较 |
| 4.3 | `replay_advanced_forecast.py:975-993` | 终端/最低 SOC 缺配时回退"最后对齐样本"无标志(当前 dropped=0 未触发) | 缺配输出 None 并记 `terminal_aligned=False` |
| 4.4 | `replay_advanced_forecast.py:435-456` + `curve_benchmark.py:60` | 留出边界校验只查起点日期(终点未查);curve_benchmark 从未调用该校验(当前无实际泄漏) | 按整窗 [start,end] 校验;基准强制执行 |
| 4.5 | `unit_power_model.py:1466` | 初始 SOC<floor 窗口硬拒绝 → 40% 政策下选择偏差风险(当前 failures=[] 未触发) | 低 SOC 起点单独分层报告,不静默剔除 |
| 4.6 | `interval_energy.py:44` | 原始时间带时区而 minute_phase naive(或反之)时 reindex 全 NaN → 静默全归"未判定" | 积分前统一时区;不一致显式告警 |
| 4.7 | `energy_balancer.py:283` | 评估器对观测 SOC 施加设计 soc_floor 截断(默认不触发;floor=0.4 时把观测 10% 抬到 40%) | 评估保留观测原值(仅 [0,1] 饱和),floor 只用于预测簿记 |
| 4.8 | `orbital_solar_power.py:601-613` vs `advanced_energy_forecast.py:485-492` | 两处"本影时长"口径不一致:timeline 步平均标签 vs 摘要几何分段(step=300 s 时差 29%) | 统一口径或文档明确两种度量 |
| 4.9 | `unit_power_model.py:1779-1784` | 跨午夜窗口不支持紧凑 HH:MM(显式报错,非静默) | 文档注明或支持 +1d 记法 |
| 4.10 | `unit_power_model.py:832-835` + `solar_power_calibration.py:127-128` | 留出评分用全量统计量(runtime_clip/winsor cap 含测试折)→ 改善率偏乐观(轻度泄漏) | clip/cap 仅由训练折估计 |
| 4.11 | `unit_power_model.py:2090-2093` | forecast_from_plan 未检查 `snapshot.missing_unit_power_W`(第三方 provider 以 0 填充并登记 missing 时静默通过) | 同时断言 `not missing_unit_power_W` |
| 4.12 | `unit_power_model.py:1148-1150` | SOC 平台段反查电压取平台上沿(生产曲线严格递增,当前无影响) | 平台段显式定义反查规则 |
| 4.13 | `yj3d_power_forecast.py:342-347` | load_aware 采纳阈值拿"被否决多项式分"当基线(constant 回退时 selected_rmse 误标),两侧 CV 样本/cap/episode 不同 | constant 回退写 constant_rmse;同口径比较 |
| 4.14 | `yj3d_power_forecast.py:90` vs `yj3d_curve_benchmark.py:815` | active 阈值 `>=` 与 `>` 不一致;`:815` `fillna(0)` 把缺测当 idle 制造虚假跳变 | 统一 `>=`;缺测不填 0 计跳变 |
| 4.15 | `yj3d_curve_benchmark.py:1352-1353` | legacy 窗口 load_p33=p67=0 → load_stratum 恒 high(core/stress 不受影响) | legacy 注入真实分位数或标记不适用 |
| 4.16 | `unit_power_model.py:2339-2346` | YJ 单机报告太阳口径陈旧(称 TMEA003×TMEA007/乘效率/负荷跟随封顶),实际为八路 BCR 和、eff=1、无余量 | 更新 YJ 分支报告文案 |
| 4.17 | `yj3d_power_forecast.py:813-816` | V-SOC `soc/100 if soc>1` 启发式:标定表含 soc_pct≤1 时误判(当前未触发) | 依列名/量纲显式转换 |
| 4.18 | `yj3d_power_forecast.py:362` vs `solar_power_provider.py:264` | 训练 target_clip_W(.999)未在预测侧施加(极端负载下可越界,概率低) | 预测侧施加一致上限或声明不截断 |
| 4.19 | `curve_benchmark.py:445-446` + `replay_advanced_forecast.py:1204-1211` | 分层阈值取自测试集(描述性,无模型反馈);replay 聚合为窗口等权(当前 5 案例=5 日期等价) | 文档注明阈值来源;案例共享日期时改日期等权 |

---

## 5. 检查过但确认无误的关键点(节选)

- 净功率方向与充放电符号正确(`net=solar-load`;充电 `net·η_c` 入存储、放电 `缺口/η_d` 出存储);效率施加侧与文档 20 §4.6 一致,母线/储存侧字段命名正确,无重复效率。
- 能量恒等式 `ΔSOC×容量=Σ(充入存储-放出存储)×dt` 成立;SOC floor/ceiling 截断顺序正确;`available_to_soc_floor=(soc-floor).clip(0)×容量` 正确。
- 单位换算(Ah×V/1000、W×s/3600/1000、interval_energy W·s→kWh)正确;时间边界 [start,end) 与非整步任务切分能量守恒。
- 背景负载只扣减一次(`总负载-Σ任务单机快照功率`),非任务单机并入恒定背景;t=start 恢复当前功率使总负载=快照。
- 快照缺测真报错(不补零/不最近替代);整日排除在拟合前;CV 按运行片段分组、基线中位数仅用训练折;校准规则(14× 分离、10% 改善+支撑单调+端点守卫、电推进 A/B 仅缺失侧借用)与 README 逐条吻合。
- 状态/功率对齐 h+1 状态点/h 功率步(core 811/729,弃配 0);缺分钟拒绝不插值;窗口生成 core horizon=min(10,n-1)、sliding 可行起点、overlapping 标记正确。
- 日期等权两级聚合 + 以日期为重采样单位的 percentile bootstrap CI(固定 seed)正确;SOC NRMSE 分母=满量程 1.0(=RMSE_pp)与 registry/文档一致。
- SOC floor 40:0.728 kWh=0.4×65×28 交叉校验;放电到 floor 停止、unserved 单列;母线 W/Wh 与电池 kWh/Ah 分列禁止求和;5% 旧结果经 `policy_change_not_improvement` 标记 not_comparable,design soc_floor=0.05 未篡改。
- 冻结模型无运行时重拟合;run_id 重复双重拒绝;copy_audit same_file 正确;历史 append-only;时区统一 Asia/Shanghai。
- YJ:放电母线侧换算正确、SOC 标签电流积分符号正确、eclipse 0W、A/B 物理聚合 `min_count=len(members)` 缺测不补 0、数据泄漏防护到位(训练截止/排除 19 测试日/late 模型排除主 planning)。
- 轨道:NOAA 太阳星历独立重算一致、开普勒求解残差 0、负入射余弦已 max(0,·)、LVLH 右手正交归一、负荷跟随上界正确。

## 6. 测试覆盖盲区(为何这些缺陷未被现有测试发现)

- 远端 `python3 -m unittest`(8 个预测相关测试模块)64 项:5 项 ERROR 均因缺外部数据 CSV(`out/energy_v2_result.csv`、`bcr_output_minute.csv` 等,已 gitignore),3 项 skip,其余通过。
- 合成测试把缺陷假设 baked-in:太阳/单机多项式测试的 phase_segments 起点=窗口起点(与训练锚点不一致被掩盖);电池测试用 η=1(掩盖 3.1 口径);阴影几何测试断言的是错误公式生成的"期望值"(掩盖 1.1/1.2);YJ 分层测试未检查 horizon/分层独立性(掩盖 3.8)。
- 建议新增回归:beta=0 本影时长解析对照、半影 fraction 单调/边界连续、mid-pass 窗口太阳锚点一致性、η<1 触底未供母线侧恒等式、单调充电 minimum_state 同源、mixed 区间 forcing 能量两侧同掩码、收敛向量 None 拒绝、YJ horizon/分层解耦。

## 7. 修复优先级建议

1. **P0(立即)**:1.1 地球角半径、1.2 半影分数反置 —— 直接污染所有进阶预测的太阳/SOC,且文档样例数值需一并刷新。
2. **P1(高)**:2.1 太阳时间锚点(放宽契约 + 传入真实阳照起点/elapsed_offset;YJ 弃用无效时间项或检测真实阳照段)。
3. **P2(中)**:3.1–3.9 簿记口径自洽与评估逻辑(尤其 3.6 forcing 半影、3.7 收敛门禁 None、3.8 YJ 混淆影响已发布结论的可信度)。
4. **P3(低)**:第 4 节边界/健壮性/元数据一致性,随版本逐步清理。

> 本报告由 lead 汇总 audit-physics / audit-unit2 / audit-replay2 / audit-yj3d 四路审计并独立复核关键发现生成;复现脚本均为临时分析,未改动任何被审计源文件。---

# 修复实施与重算结果(2026-12-03 增补)

按用户指示"修复上述问题,重新训练和预测一遍",已在 PBE_pro 分支落地修复并重算。数据可行性:本机缺逐单机分钟观测(`energy_v2_components.csv`/`data_power_minute.csv`)与 YJ `bcr_output_minute.csv`,ClickHouse 可达但无口令;故采用可行路径——用 `scratch_wholesat/bus_minute.csv` 重建母线级 result、重训太阳模型、用冻结案例+修复后运行时重跑预测。

## A. 修复落地清单(对应上文发现编号)

| 发现 | 状态 | 修复位置 | 回归测试 |
|---|---|---|---|
| 1.1 地球角半径 asin(sin) | ✅修复 | orbital_solar_power.py:487-490 改 asin(Re/r)、asin(min(1,Rs/d)) | test_prediction_fixes.ShadowGeometryTests |
| 1.2 半影光照分数反置 | ✅修复 | orbital_solar_power.py:498-501 改 1-area/(πθ_s²) | 同上(单调下降+边界) |
| 2.1 太阳时间锚点 | ✅修复(契约) | unit_power_model.py 首段允许 start≤time;harness 按真实阳照段起点扩展 | PhaseAnchorContractTests |
| 3.1 未供能量储存侧 | ✅修复 | unit_power_model.py unserved×η_dis(母线侧) | BookkeepingCaliberTests |
| 3.2 minimum_state 不同源 | ✅修复 | advanced_energy_forecast.py 以基类 minimum_soc 同源重算 | MinimumStateInvariantTests |
| 3.3 弃光计入 accepted | ✅修复 | unit_power_model.py 增 solar_to_bus_accepted/solar_curtailed;advanced 映射 accepted | BookkeepingCaliberTests |
| 3.4 V-SOC 越界静默 | ✅修复(告警) | unit_power_model.py 越界电压显式告警(曲线定义域与 floor 对齐属设计决策,未改配置) | VSocRangeTests |
| 3.5 多项式单机时钟重置 | ✅部分修复 | 计划入口暴露 elapsed_offset_seconds(运行态 after_mode 自动续钟语义待产品确认,未擅自改) | — |
| 3.6 forcing 半影虚假误差 | ✅修复 | curve_benchmark.py mixed 双侧同掩码 | fix-eval MixedSolarEnergyTests |
| 3.7 收敛门禁 None 放行 | ✅修复 | replay_advanced_forecast.py 收敛向量 None→REJECT | fix-eval EvalFixRegressionTests |
| 3.8 YJ horizon/分层锁相 | ✅修复 | yj3d_curve_benchmark.py horizon 与 load/task 目标解耦 | test_yj_balancer_fixes.CoreStratumDecouplingTests |
| 3.9 平衡器缺测表决 | ✅修复 | energy_balancer.py 缺测不投票、平票判未判定 | FallbackVoteMissingDataTests |
| 4.1 _normalize_soc 歧义 | ✅修复 | (1,1.5] 报错,>1.5 才百分数 | NormalizeSocTests |
| 4.2 REJECT 棘轮基线 | ✅修复 | replay 比较最近一次 PASS | fix-eval |
| 4.3 终端缺配无标志 | ✅修复 | terminal_aligned 旗标+缺配置 None | fix-eval |
| 4.4 留出边界校验缺口 | ✅修复 | 整窗校验+curve_benchmark 强制调用 | fix-eval |
| 4.5 初始 SOC<floor 硬拒绝 | ⚠️保留 | 保留响亮失败(防选择偏差),文档注明 | — |
| 4.6 interval 时区静默 | ✅修复 | interval_energy.py 统一时区+告警 | IntervalTimezoneAlignmentTests |
| 4.7 观测 SOC 被 floor 抬升 | ✅修复 | energy_balancer.py 仅 [0,1] 饱和+旗标 | ObservedSocNoDesignFloorTests |
| 4.8 本影时长两口径 | ⚠️文档 | 步平均标签 vs 几何分段,文档注明(未改数值口径) | — |
| 4.9 跨午夜 HH:MM | ⚠️文档 | 保留显式报错,文档注明须写全 ISO | — |
| 4.10 CV 全量截断泄漏 | ✅修复 | solar_power_calibration.py 逐折 cap | (重训 CV 微变佐证) |
| 4.11 missing_unit_power 未查 | ✅修复 | forecast_from_plan 断言 missing 为空 | — |
| 4.12 SOC 平台反查 | ✅修复 | _soc_to_voltage 平台取中点 | — |
| 4.13 YJ 基线口径 | ✅修复 | constant 回退 selected_rmse=constant_rmse;YJ 侧注明残余口径差 | BaselineConstantFallbackCaliberTests |
| 4.14 YJ 阈值 >=/> | ✅修复 | 统一 >=,缺测不计跳变 | ActiveThresholdConsistencyTests |
| 4.15 YJ legacy 恒 high | ✅修复 | 注入真实分位数 | LegacyLoadStratumTests |
| 4.16 YJ 报告口径陈旧 | ✅修复 | unit_power_model.py YJ 分支文案改 BCR 输出侧/eff=1/无余量 | — |
| 4.17 YJ soc>1 启发式 | ✅修复 | (1,1.5] 报错 | VSocNormalizationTests |
| 4.18 预测侧未截断 | ✅修复 | solar_power_provider.py 施加训练域上限 | — |
| 4.19 日期等权+阈值来源 | ✅修复 | replay 日期等权;分层阈值来源注明 | fix-eval |

YJ 太阳 elapsed 时间特征(审计 yj3d #1):因模型负载主导、净数值影响数 W 级,本次以文案注明语义失真为主,未弃用该项(弃用需 YJ 原始数据重训,受阻)。

## B. 测试

远端 `python3 -m unittest`(18 个预测相关模块):**Ran 201,196 通过,5 ERROR(全为环境性缺外部 CSV:4 个 SCS curve_benchmark 需 components、1 个 YJ 需 bcr),4 skip**。新增回归测试 47 项(test_prediction_fixes 9 + fix-eval 16 + test_yj_balancer_fixes 22)全部通过。修复前后环境性 ERROR 集合一致,未引入新的非环境性失败。

## C. 重新训练

- **SCS 太阳模型**:用重建 result(21157 分钟,与原始 source_rows 逐位一致)重训,排除 63 测试日。系数与已发布 holdout **完全一致**(`373.7739, 530.3281, -2098.9474, 1471.2097`,n_sun=13445,support [0,0.983]),证明数据重建保真;仅 CV 分数因 4.10 逐折截断微变(constant 139.031→139.009,selected 128.920→128.896)。产物 `power_model/solar_power_model_retrained_fix.json`。
- **单机模型**:缺逐单机观测,无法从原始重训;保留冻结 holdout 模型,修复均在运行时(锚点/簿记/几何),重跑预测即生效。
- **YJ 太阳/单机**:缺 bcr_output_minute.csv 等,重训受阻。

## D. 重新预测与基准重算

**进阶样例(P0 几何修复验证)** `advanced_forecast/example_output_fixed/`:
| 量 | 修复前(错误几何) | 修复后 |
|---|---:|---:|
| 最低 SOC | 0.6695 | 0.6522 |
| 末 SOC | 0.8271 | 0.7962 |
| 母线可用太阳能 kWh | 0.4757 | 0.4191 |
| 本影时长 min | 26.22 | 31.49 |
| 阳照时长 min | 43.45 | 38.34 |

修复前样例系统性偏乐观(本影短算~20%、太阳能高估~13.5%);文档 20 §6 数值已据此更正。

**SCS 曲线基准重算** `replay_benchmark/v3-fixed/`(冻结 82 core + 1166 sliding 案例,forcing+planning,2496 行,0 失败;重训太阳+锚点修复+修复后评估):
- **Core(82 窗)**:forcing 与 planning 全部头部指标与已发布 v1 **逐位一致**。原因:① 数据重建保真;② core 窗口起点均为长数据缺口(>5min)后的连续段起点,训练 `_episodes` 同样在缺口处重置 elapsed,故 core 锚点本就一致,锚点修复不改变 core;③ forcing 逻辑与簿记口径修复不改变 SOC 轨迹与这些头部指标。这验证了 harness 与数据重建的正确性。
- **Sliding(1166 窗)**:640/830 个 sun 首段窗口锚点被扩展(最多 8 min)。planning **太阳功率 NRMSE 改善**:median 8.52→7.72、mean 11.59→10.49(锚点修复直接目标);planning SOC NRMSE median 0.5016→0.5234、mean 0.6956→0.7089(略升,因原太阳高估与负载/量化误差存在偶然抵消,纠正太阳后抵消减弱)。forcing 不变。
- **锚点发现的精确化**:审计 2.1 的"mid-pass 高估"对**段内滑动窗口**成立(已修复并改善太阳功率预测);对 core 窗口因起点即缺口后 episode 起点而不成立。最坏 49% 高估对应真实 elapsed≈0.5h 的假设窗口,实际 sliding 扩展≤8min(0.13h),量级较小。

**前后对比表**见 `replay_benchmark/v3-fixed/comparison_vs_published.json`。

## E. 受阻项(需原始数据/口令)

- 单机模型从原始重训、YJ 太阳/单机重训、YJ 基准重跑:需 `data_power_minute.csv`/`energy_v2_components.csv`/`bcr_output_minute.csv` 或 ClickHouse 口令。提供后可完整重训重跑。
- YJ 逐分钟观测序列未冻结,YJ 基准 SOC 曲线 NRMSE 无法在本机重算。

## F. 复现

```bash
cd /data/wuyangjun/PBE
python3 scratch_wholesat/reconstruct_scs_result.py        # 重建 result(21157 分钟)
cd ResearchSpace
python3 solar_power_calibration.py --result-csv satellites/SCS-01-01/out/energy_v2_result.csv \
  --exclude-dates-file satellites/SCS-01-01/power_model/validation_split.json \
  --out satellites/SCS-01-01/power_model/solar_power_model_retrained_fix.json
python3 advanced_energy_forecast.py --request satellites/SCS-01-01/advanced_forecast/example_advanced_input.json \
  --models satellites/SCS-01-01/power_model/unit_power_models.json \
  --orbit-config satellites/SCS-01-01/advanced_forecast/synthetic_orbit_solar.json \
  --profile-dir satellites/SCS-01-01/config --out-dir satellites/SCS-01-01/advanced_forecast/example_output_fixed
cd .. && python3 scratch_wholesat/rerun_scs_benchmark.py   # 重跑 1248 案例×2 模式
python3 scratch_wholesat/compare_results.py              # 前后对比
```---

# G. 根因量化归因(2026-12-04 增补):终端 SOC 偏差的主因是 V-SOC 标签伪影,而非负载/太阳

对 82 个 core 窗口逐分钟积分负载/太阳能量误差,按额定能量 1.82 kWh 折算 SOC pp,
残差 = 实际终端 SOC 误差 −(负载贡献+太阳贡献),捕捉 V-SOC 电压量化、充放电效率与
floor/ceiling。产物 `replay_benchmark/v3-fixed/soc_error_attribution.csv`。

## G.1 归因结果(mean |贡献|,pp)

| 模式 | 终端SOC误差 | 负载贡献 | 太阳贡献 | 残差 |
|---|---:|---:|---:|---:|
| forcing(太阳oracle) | 1.719 | 0.147 | 0.000 | **1.713** |
| planning | 1.601 | 0.147 | 0.219 | **1.725** |

负载能量误差 mean 2.68 Wh(max 28.95)、太阳能量误差 mean 3.99 Wh(max 32.76),
折算 SOC 仅 ~0.15–0.22 pp。**终端 SOC 偏差的 ~99% 是残差**,即 V-SOC 条件标签伪影。

最差窗口分解(planning):
| 案例 | 相位 | 终端误差 | 负载 | 太阳 | 残差 |
|---|---|---:|---:|---:|---:|
| CORE-S020 | mixed | −6.766 | +0.331 | −0.094 | **−7.003** |
| CORE-S025 | mixed | −6.514 | −0.182 | −0.191 | **−6.142** |
| CORE-S013 | mixed | −6.229 | +1.590 | −0.198 | **−7.621** |
| CORE-S073 | eclipse | +4.243 | +0.180 | 0 | **+4.063** |
| CORE-S058 | eclipse | +4.173 | +0.097 | 0 | **+4.077** |

即便 S013 有 222 W 负载误差,其负载贡献仅 1.59 pp,残差仍达 −7.62 pp。

## G.2 残差的物理来源(逐分钟遥测核实)

- **充电滞回伪影**(mixed 窗口主因):`CORE-S020` 20:36 出阴影瞬间 V_bat 27.390→27.778→27.990 V,
  观测 SOC 2 分钟内 77.0→82.83→86.19%(+9.2 pp)。2 分钟不可能真实充入 ~164 Wh;这是
  **放电 V-SOC 曲线套用到充电期抬高的端电压**(表面电荷/滞回)造成的标签跳变。平滑簿记预测
  不跳 → 终端 −6.77 pp。S025/S013 同型。
- **电压量化台阶**(eclipse 窗口主因):`CORE-S073` V_bat=27.790 V 平台持续 6 分钟,观测 SOC
  冻结 83.016%,随后台阶式下降;预测平滑下降 → 终端 +4.24 pp。S058/S071/S009 同型。

这与文档明示边界一致(SOC 为 TMD019/V-SOC 条件标签、充电滞回未建模、电压量化台阶影响
终端/最低 SOC),本次首次**定量**确认其为终端 SOC 偏差的支配项。

## G.3 改进优先级重定向

- **最高价值**:SOC 观测口径——充电感知 V-SOC 映射(方向曲线/滞回修正)或库仑计数参考,
  或在相位切换分钟剔除滞回跳变后评估。注意审计已测方向 V-SOC 候选充电 MAE 反而恶化(1.87→2.91 pp)
  未采纳,故需更稳健的滞回建模而非简单切换曲线。
- **次要**:负载/任务重构与背景负载(mean ~0.15 pp)、太阳代理充电尖峰(mean ~0.22 pp)。
  这些在 §D/偏差报告中定位的 222 W/236 W 瞬时误差虽大,但对终端 SOC 的净能量贡献小,
  且部分与残差抵消(planning 终端误差 1.601 < forcing 1.719,即太阳预测误差偶然抵消了部分残差)。

**结论**:就"预测 vs 遥测 SOC 差异"而言,模型平滑簿记本身合理;最大差异来自遥测 SOC 标签
的量化与滞回伪影。把改进资源投向 SOC 观测口径(而非负载/太阳)才能实质降低终端 SOC 偏差。