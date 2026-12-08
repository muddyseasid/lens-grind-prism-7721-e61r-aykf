> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 渐进镜片车房磨边推荐互斥分流与光心超差熔断引擎 (`lens_grind_ab`)

纯 Python 3.11 标准库实现的渐进多焦镜片车房磨边推荐在线 A/B 互斥分流与光心超差自动熔断引擎，涵盖确定性盐值分桶、互斥矩阵优先级仲裁、SRM 卡方检验与 Welford 稳健方差统计、棱镜与光心超差熔断回切、温度校准与 OOD 拒识、版本台账与级联缓存失效。

## 快速运行

```bash
# 运行标准库全量单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行常规与退化演示
PYTHONPATH=src python3 -m lens_grind_ab.cli demo
PYTHONPATH=src python3 -m lens_grind_ab.cli degraded

# 抗尖峰质检回放（多 arm 隔离，空批次显式回执）与单核万条净读数性能基准
PYTHONPATH=src python3 -m lens_grind_ab.cli fault-replay
PYTHONPATH=src python3 -m lens_grind_ab.cli bench --count 10000 --runs 9

# 启动 HTTP 诊断与分流服务（映射宿主机 20221 端口）
PYTHONPATH=src python3 -m lens_grind_ab.server --host 0.0.0.0 --port 8000
```

## 容器部署

```bash
docker compose up --build -d
curl -s http://127.0.0.1:20221/healthz
curl -s http://127.0.0.1:20221/routes
```

## 核心子系统

- `edger_req_router`: 渐进镜片处方标准化与确定性 SHA-256 盐值分桶路由
- `axis_mutex_matrix`: 互斥实验域优先级仲裁与半开生效时间窗冲突核验
- `diopter_srm_probe`: 样本比例失衡 (SRM) 卡方探针与 Welford 单趟在线方差归约
- `prism_fault_breaker`: 光心偏移与棱镜超差自动熔断与乐观锁安全回切门控；`RobustPrismFaultBreaker` 以中位数/MAD 稳健 z 隔离焦度计尖峰、以定长磨损窗口识别砂轮渐磨，单趟有界内存回放且按 arm 隔离坏探头
- `rx_uplift_eval`: 平移 LogSumExp 增益打分、温度缩放概率校准与自由能 OOD 拒识
- `lens_exp_registry`: SQLite WAL 持久化实验版号台账与 `config_hash` 级联失效广播
- `edger_ab_ledger`: 分流裁决回执、熔断凭证与基于代码版号/配置哈希的缓存账本
- `lens_guard_eval`: 极端失衡与空正样本队列下的无除零安全评测与校准对比
