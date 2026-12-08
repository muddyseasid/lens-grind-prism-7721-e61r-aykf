# `lens_grind_ab` 规格契约说明

## 1. 核心数据契约
- `LensOrderRequest`:
  - `order_id: str`（非空工单号）
  - `optician_id: str`（配镜技师编号）
  - `material: str`（镜片基材：`CR-39`, `1.60_MR8`, `1.67_MR7`, `1.74_MR174`, `POLYCARB`）
  - `sphere_d: float`（球镜度数，常规范围 `[-14.0, +8.0]`）
  - `cylinder_d: float`（柱镜度数，常规范围 `[-6.0, 0.0]`）
  - `add_power_d: float`（下加光度数，常规范围 `[+0.75, +3.50]`）
  - `corridor_mm: int`（渐进通道长度：`11 | 13 | 15`）
  - `pd_mm: float`（单眼瞳距，常规范围 `[24.0, 39.0]`）
  - `request_ts: int`（UTC Unix 秒时间戳）
- `EditionSpec`:
  - `edition_id: str`, `revision: int >= 1`, `effective_from: int`, `effective_until: int`（半开区间 `[effective_from, effective_until)`）
  - `config_hash: str`（SHA-256 十六进制摘要）

## 2. 数学公式与数值容限
- **确定性分桶**：`slot = int.from_bytes(sha256(f"{salt}:{layer_id}:{order_id}").digest()[:8], "big") % total_slots`，`total_slots = 10000`。
- **SRM 卡方统计量**：$\chi^2 = \sum_{i=1}^k \frac{(O_i - E_i)^2}{\max(E_i, \epsilon)}$，当 $\chi^2$ 超出自由度对应的显著性阈值时触发 `SRM_CHI2_ALERT`。
- **Welford 单趟在线归约**：$\delta = x_n - \mu_{n-1}$，$\mu_n = \mu_{n-1} + \delta / n$，$M_{2,n} = M_{2,n-1} + \delta (x_n - \mu_n)$，标准化分母使用 $\sqrt{\max(M_{2,n} / \max(n-1, 1), 0) + \epsilon}$，$\epsilon = 10^{-9}$。
- **抗尖峰稳健熔断（焦度计污染隔离）**：单趟扫描中每个试验组独立维护 Welford 干净过程矩（剔除已隔离尖峰）、256 槽近期读数锚环与定长砂轮磨损窗口。硬超限读数先以干净过程均值/标准差做 $z$ 预检，再对锚环计算中位数与 $\mathrm{MAD}$ 稳健尺度（$\hat\sigma = 1.4826 \cdot \mathrm{MAD}$），当稳健 $z \ge$ `spike_z_threshold`（默认 6）且前置磨损窗口未被持续超限时判为焦度计尖峰并隔离，不计入熔断违约；持续水平漂移（窗口违约占比 $\ge$ `wear_window_ratio` 且中位数逼近容限）判为砂轮渐磨并熔断回切。恒等关系：`硬超限数 = 隔离尖峰数 + 稳健违约数`。
- **极端读数防溢出归约**：当 $|x| > 10^{150}$ 时 Welford 乘积可能溢出，累加器并行维护按历史峰值 $P$ 归一化的缩放 Welford 矩，读取时按 $P^2$ 还原，保证均值、方差、标准差与全部 $z$ 分数在 $|x| \le 1.8 \times 10^{308}$ 内均为有限值。
- **空批次契约**：无任何样本（或某试验组无样本）时返回 `EMPTY_BREAKER_BATCH`，`tripped=false`，全部统计字段为 0，绝不产生除零或静默默认熔断。
- **试验组隔离**：非有限（NaN/Inf）探头读数记为 `invalid_samples` 且仅污染其所属 arm 的归约状态；其他 arm 的统计与熔断结论不受影响。
- **平移 LogSumExp 与温度校准**：
  $$\text{LogSumExp}(z) = m + \log \sum_j \exp(z_j - m), \quad m = \max_j z_j$$
  $$\hat{p}_j = \frac{\exp((z_j - m)/T)}{\sum_k \exp((z_k - m)/T)}$$
  相对高精度 `Decimal` 参考实现绝对误差容限 `atol <= 1e-6`。
- **自由能 OOD 拒识**：基于标准化特征马氏距离平方与负 LogSumExp 能量组合得分，低于 `ood_energy_threshold` 时输出 `OPTICAL_OOD_REJECTED`。

## 3. 版本传播与缓存失效键
- 复合缓存键：`f"{code_version}:{config_hash}:{upstream_digest}"`
- 任何 `lens_exp_registry` 发版/回滚或 `prism_fault_breaker` 熔断操作都会更新 SQLite `lab_editions.config_hash`，迫使下游模块 `axis_mutex_matrix`、`prism_fault_breaker` 与 `edger_ab_ledger` 拒绝旧快照并重算。

## 4. 诊断与退化状态码
- `OK`: 正常完成互斥分流与校验
- `EDITION_WINDOW_CONFLICT`: 半开生效窗口存在时间重叠
- `STALE_REVISION_REJECTED`: 乐观锁版本号低于当前最新提交
- `SRM_CHI2_ALERT`: 分组流量比例与目标配比显著偏离
- `PRISM_BREAKER_TRIPPED`: 棱镜误差或光心偏离超限，已回切安全基线磨轮配方（`trigger` 区分 `ROBUST_BREACH_RATE` 违约率熔断与 `WHEEL_WEAR_DRIFT` 砂轮渐磨熔断）
- `EMPTY_BREAKER_BATCH`: 质检批次无样本，显式无样本回执且不熔断
- `INSUFFICIENT_BREAKER_SAMPLES`: 有效样本低于 `min_breaker_samples`，不触发熔断
- `OPTICAL_OOD_REJECTED`: 处方特征超出分布内界限，拒识并降级基线
- `EMPTY_POSITIVE_COHORT` / `ALL_NEGATIVE_BUCKET`: 评估队列无正样本或全负预测
- `STORAGE_DEGRADED`: 存储路径不可写，降级为只读内存兜底模式
- `CACHE_STALE_INVALIDATED`: 上游配置哈希已变，拒绝旧缓存并强制重算
