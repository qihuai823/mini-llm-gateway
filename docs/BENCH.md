# 性能基准（M5）

> 测量日期：2026-12-10
> 目的：给出**可复现**的延迟与吞吐数字，并说明瓶颈在哪。不是排行榜，别跨机器比较。

---

## 1. 测试条件（缺一条数字就作废）

| 项 | 值 |
| --- | --- |
| CPU | 16 逻辑核 |
| 操作系统 | Windows 11（26300） |
| Python | 3.12.7（CPython） |
| Web 服务器 | uvicorn 单进程、单 worker、**未开 uvloop**（Windows 不支持） |
| 上游 | `mock` provider，**进程内直接返回**，不经过网络 |
| 数据库 | PostgreSQL 16（Docker，同机） |
| 缓存 | Redis 7（Docker，同机） |
| HTTP | keep-alive，无 TLS，loopback |
| 压测端 | 同一台机器上的 Python 客户端（与网关争抢 CPU） |
| 负载模型 | 闭循环，N 个并发 worker 持续打 6–8 秒，预热 2 秒 |
| 请求体 | `{"model":"chat-mock","messages":[{"role":"user","content":"hi"}],"max_tokens":5}` |
| 限流 | 压测期间设为 1,000,000 RPM（否则 120 RPM 会先把请求挡掉） |

**这些数字属于"本机单进程"环境。** 换机器、换 Linux、开多 worker，绝对值都会变；能跨环境比较的是**相对开销**（网关耗时 − 空转耗时）。

---

## 2. 结果

### 2.1 延迟与吞吐

| 场景 | 并发 | RPS | p50 | p95 | p99 |
| --- | --- | --- | --- | --- | --- |
| `GET /health`（空转基线） | 1 | 133.5 | **7.4 ms** | 9.6 ms | 12.3 ms |
| `POST /v1/chat/completions` | 1 | 37.2 | **26.3 ms** | 32.5 ms | 36.3 ms |
| `GET /health` | 16 | 226.4 | 68.1 ms | 92.7 ms | 126.9 ms |
| `POST /v1/chat/completions` | 16 | 75.8 | 203.3 ms | 278.0 ms | 330.3 ms |
| `POST /v1/chat/completions` | 64 | 80.9 | 717.4 ms | 1401.5 ms | 1929.6 ms |

### 2.2 网关相对开销

并发 1 时，单请求总耗时 26.3 ms，空转基线 7.4 ms：

```
网关业务开销 ≈ 26.3 − 7.4 = 18.9 ms
```

### 2.3 账本开关对比（验证批量写不是瓶颈）

同一份代码，仅切换 `MINI_GW_SPEND_LOG_ENABLED`，并发 16：

| 账本 | RPS | p50 | p95 |
| --- | --- | --- | --- |
| 开（每请求一条记录） | 81.7 | 189.8 ms | 235.2 ms |
| 关（不落库） | 77.9 | 194.2 ms | 281.6 ms |

**差异在噪声范围内。** 说明批量异步写生效了：账本没有出现在热路径的关键路径上。开关打开时 RPS 反而略高，属于测量抖动。

---

## 3. 瓶颈分析（有实测支撑）

先测各依赖的单次往返成本（200 次取 p50）：

| 操作 | p50 |
| --- | --- |
| Redis `PING` | 0.72 ms |
| Redis `EVAL`（空脚本） | 0.74 ms |
| 预算预扣（Lua 脚本） | 0.89 ms |
| 数据库查询（**新开会话**） | **5.55 ms** |
| 数据库查询（复用会话） | 约 1–2 ms（估算） |

一个 `chat` 请求的固定成本：

| 来源 | 次数 | 估算 |
| --- | --- | --- |
| Redis 往返（限流、预算预扣、结算、断路器 allow/success、并发 acquire/release） | 约 8 次 | ≈ 6 ms |
| 数据库查询（别名、权限、部署列表） | 3 次 | ≈ 4–6 ms |
| JSON 解析/序列化 + 结构化日志 | 1 次 | ≈ 2 ms |
| 中间件 + 响应构造 | — | ≈ 3 ms |
| **合计** | | **≈ 16–19 ms**，与实测 18.9 ms 吻合 |

**结论：瓶颈是依赖往返次数，不是 Python 本身。** 这也解释了为什么"用 Rust 重写"不是当前该做的事——先减少往返，再谈语言。

### 已做的一次优化

`price_for` 原本每次请求都新开一个数据库会话查价格（5.5 ms）。改成"只有降级到不同模型时才重查"，因为价格已经在主流程里查过一次：

| 指标 | 优化前 | 优化后 | 变化 |
| --- | --- | --- | --- |
| 并发 1 p50 | 33.0 ms | 26.3 ms | **−20%** |
| 并发 16 RPS | 62.6 | 75.8 | **+21%** |
| 并发 64 RPS | 65.1 | 80.9 | **+24%** |

### 优化清单（按性价比排序，尚未做）

1. **别名 → 部署列表 缓存 5–10 秒**：省掉 3 次数据库查询（约 4–6 ms）。
2. **合并 Redis 脚本**：把"限流 + 预算预扣"合成一次 Lua、"结算 + 断路器成功 + 并发释放"合成一次，8 次往返降到 2 次（约省 4–5 ms）。
3. **多 worker 部署**：单进程吃不满 16 核，`--workers 4` 应能线性提升；需要先确认 Redis 共享状态无冲突（目前状态全在 Redis，理论上安全）。

预计做完 1+2，并发 1 的 p50 可以进入 10–12 ms 区间。

---

## 4. 这些数字**不能**说明什么

- 不能说明"能扛 500 RPS"：本机饱和点在 **约 81 RPS**（并发 64 时），不是 500。
- 不能说明真实上游下的表现：mock 是进程内返回，真实 DeepSeek 的 TTFB 是 147 ms 量级（见 `docs/DEEPSEEK_VERIFIED.md`），会完全盖住网关开销。
- 不能说明多机部署：单进程、单机、压测端与网关抢同一批 CPU。
- 不能说明长稳压测：每次只跑 6–8 秒，没有做内存泄漏与 GC 观察。

SPEC 里原定的"P95 < 15 ms"目标**没有达成**（实测并发 1 为 32.5 ms，其中 7.4 ms 是 HTTP 基线）。差距来源已在上表列清楚，属于"可优化"而不是"不可达"，但按事实记录为未达成。

---

## 5. 复现方式

```bash
python scripts/seed.py --force
MINI_GW_RATE_LIMIT_RPM=1000000 python -m uvicorn app.main:app --port 8080

# 空转基线
python scripts/bench/load.py --endpoint health --concurrency 1 --duration 6

# 业务路径
python scripts/bench/load.py --endpoint chat --key <platform-prod> --concurrency 1 --duration 6
python scripts/bench/load.py --endpoint chat --key <platform-prod> --concurrency 16 --duration 8

# 账本开关对比：另一个端口带上 MINI_GW_SPEND_LOG_ENABLED=false 启动
```

对账（验证账本与价格表一致）：

```bash
python scripts/reconcile.py
# priced rows: 790  stored total: 22910 micros  recomputed total: 22910  discrepancies: 0
```
