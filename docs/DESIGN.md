# 渐进镜片车房磨边推荐互斥分流与光心超差熔断引擎 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐（在线实验分流与质量熔断）
- 工程定位：面向渐进多焦镜片车房磨边产线推荐，在 SQLite WAL 版本台账支撑下执行确定性互斥实验分流、样本比例失衡诊断与光心/棱镜超差自动熔断回切。
- 目标场景：配镜中心技师主管和实验平台工程师评估新磨轮工艺、抛光配方在线灰度效果，并在高折射率或短通道镜片出现光心偏离超差时秒级阻断风险实验组并联动刷新下游配置哈希。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `edger_req_router` | 处方规范化与 SHA-256 确定性盐值分桶 | `CLI route-order` / `POST /api/edger/allocate` | `src/lens_grind_ab/edger_req_router/` | `tests/test_edger_req_router.py` |
| `axis_mutex_matrix` | 互斥规则顺序无关优先级仲裁与半开时间窗冲突校验 | `POST /api/edger/allocate` | `src/lens_grind_ab/axis_mutex_matrix/` | `tests/test_axis_mutex_matrix.py` |
| `diopter_srm_probe` | SRM 卡方检验与 Welford 单趟稳健方差监控 | `CLI audit-srm` / `POST /api/srm/probe` | `src/lens_grind_ab/diopter_srm_probe/` | `tests/test_diopter_srm_probe.py` |
| `prism_fault_breaker` | 棱镜/光心超差熔断门控与乐观锁回切；含抗尖峰稳健熔断、arm 隔离与单趟有界内存回放 | `CLI check-breaker` / `CLI fault-replay` / `POST /api/breaker/evaluate` / `POST /api/breaker/robust-evaluate` | `src/lens_grind_ab/prism_fault_breaker/` | `tests/test_prism_fault_breaker.py`、`tests/test_robust_prism_breaker.py` |
| `rx_uplift_eval` | 平移 LogSumExp 打分、温度校准与 OOD 拒识 | `POST /api/uplift/calibrate` | `src/lens_grind_ab/rx_uplift_eval/` | `tests/test_rx_uplift_eval.py` |
| `lens_exp_registry` | 实验版本发布、生效区间判重与 `config_hash` 广播 | `CLI publish-edition` / `POST /api/editions/activate` | `src/lens_grind_ab/lens_exp_registry/` | `tests/test_lens_exp_registry.py` |
| `edger_ab_ledger` | 分流凭证持久化与基于配置指纹的缓存失效账本 | `GET /api/ledger/export` | `src/lens_grind_ab/edger_ab_ledger/` | `tests/test_edger_ab_ledger.py` |
| `lens_guard_eval` | 极端失衡与空正样本队列安全评测及 ECE 报告 | `CLI demo` / `POST /api/guard/report` | `src/lens_grind_ab/lens_guard_eval/` | `tests/test_lens_guard_eval.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 多条互斥规则同时命中同一处方 | 按配置顺序覆写导致分流结果随列表顺序漂移 | 统一按 `(tier_rank, -priority_weight, rule_id)` 确定性仲裁并输出冲突记录 | `src/lens_grind_ab/axis_mutex_matrix/service.py` | `tests/test_axis_mutex_matrix.py::TestAxisMutexMatrix::test_order_invariant_arbitration` |
| 实验版生效时间窗口重叠 | 两个互斥实验同时宣称生效导致双轨污染 | 采用半开区间 `[effective_from, effective_until)` 检测交集并标记重叠对 | `src/lens_grind_ab/lens_exp_registry/service.py` | `tests/test_lens_exp_registry.py::TestLensExpRegistry::test_overlapping_edition_windows_flagged` |
| 并发发版或熔断回切陈旧提交 | 过期请求覆盖最新有效策略或错误恢复已熔断组 | SQLite 事务内校验单调 `revision` 乐观锁并拒绝过期版本 | `src/lens_grind_ab/optical_store.py` | `tests/test_prism_fault_breaker.py::TestPrismFaultBreaker::test_stale_breaker_revision_rejected` |
| 极端实验增益 Logits (±500) | 直接 `exp(x)` 溢出产生 `inf` 或 `nan` | 计算前减去局部最大值 `max(logits)` 实现平移 LogSumExp/Softmax | `src/lens_grind_ab/rx_uplift_eval/service.py` | `tests/test_rx_uplift_eval.py::TestRxUpliftEval::test_extreme_logits_no_overflow` |
| 大偏置微米测量流方差归约与常数零方差 | `E[x^2]-E[x]^2` 灾难性抵消负数开方及除零崩 | 采用单趟 Welford 在线中心化归约并在 `sqrt(var + eps)` 注入下限保护 | `src/lens_grind_ab/diopter_srm_probe/service.py` | `tests/test_diopter_srm_probe.py::TestDiopterSrmProbe::test_large_offset_welford_and_zero_variance` |
| 焦度计尖峰混入质检导致正常订单被改派 | 单点污染读数按硬超限计入违约率，健康试验组被误熔断 | 中位数/MAD 稳健 z 隔离孤立尖峰并从磨损窗口剔除，仅持续砂轮渐磨触发熔断 | `src/lens_grind_ab/prism_fault_breaker/robust_service.py` | `tests/test_robust_prism_breaker.py::TestRobustBreakerCore::test_focimeter_spike_storm_does_not_reroute_healthy_orders` |
| 砂轮渐磨与随机尖峰难以区分 | 压尖峰会漏掉缓慢漂移，直接熔断又会误停 | 定长磨损窗口 + 中位数逼近容限双条件判定 `WHEEL_WEAR_DRIFT`，尖峰前置窗口清洁才允许隔离 | `src/lens_grind_ab/prism_fault_breaker/robust_service.py` | `tests/test_robust_prism_breaker.py::TestRobustBreakerCore::test_sustained_wheel_wear_trips_breaker_to_baseline` |
| 空质检批次与坏探头数据 | 除零崩溃，或 NaN 跨 arm 污染全部试验组 | 空批次返回 `EMPTY_BREAKER_BATCH`；非有限读数仅计入所属 arm 的 `invalid_samples` | `src/lens_grind_ab/prism_fault_breaker/robust_service.py` | `tests/test_robust_prism_breaker.py::TestRobustBreakerCore::test_non_finite_probe_readings_isolated_to_their_arm` |
| 极端读数（接近 float 上限） | Welford 乘积溢出产生 inf/nan，熔断结果不可信 | 峰值缩放 Welford 并行归约，读取时还原，全部输出保证有限 | `src/lens_grind_ab/diopter_srm_probe/service.py` | `tests/test_robust_prism_breaker.py::TestRobustBreakerCore::test_extreme_magnitude_readings_never_overflow_verdict` |
| 空正样本或全负队列离线评估 | 召回/F1 分母为零抛出 `ZeroDivisionError` 或虚高假象 | 显式区分空正样本与全负队列状态码并返回 PR-AUC 与空集计数 | `src/lens_grind_ab/lens_guard_eval/service.py` | `tests/test_lens_guard_eval.py::TestLensGuardEval::test_empty_positive_cohort_safe_status` |
| 未校准高置信度放行与分布外处方 | 模型对奇异超限处方给出 0.99 误导置信度 | 温度缩放校准降低 ECE 并以自由能/距离门限拦截 OOD 处方 | `src/lens_grind_ab/rx_uplift_eval/service.py` | `tests/test_rx_uplift_eval.py::TestRxUpliftEval::test_temperature_calibration_and_ood_gate` |
| 上游发版/熔断后下游缓存陈旧复用 | 规则更新或熔断后仍返回旧分流缓存 | 阶段 DAG 环检 + `(code_version, config_hash, upstream_digest)` 复合失效键 | `src/lens_grind_ab/edger_ab_ledger/service.py` | `tests/test_edger_ab_ledger.py::TestEdgerAbLedger::test_registry_change_invalidates_ledger_cache` |

## 4. 核心一致性与工程不变式
- **版本单调与传播一致性**：`lens_exp_registry` 每次发布、回滚或触发 `prism_fault_breaker` 熔断都会递增 `revision` 并重算 `config_hash`，迫使 `axis_mutex_matrix`、`prism_fault_breaker` 与 `edger_ab_ledger` 拒绝过期指纹并重建生效视图。
- **幂等与确定性重放**：同一处方标识与同一实验盐值在相同生效版号下重复路由 100% 落在相同槽位与分组；只读路径退化时存储层安全切换至降级状态并显式暴露诊断码。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖第三方机器学习框架、外部数据库或网络模型下载。
- 已知非目标范围：不包含 CNC 磨边机物理串口下发指令与工业相机实时图像分割。
