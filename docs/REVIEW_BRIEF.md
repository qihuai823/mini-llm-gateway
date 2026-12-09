# 项目评审材料：Mini LLM Gateway

> **修订提示（2026-12-10）**：本文件是评审前的快照。评审之后已修正账本持久化、结算幂等与并发测试，
> 最新状态与数字见 `docs/REVIEW_RESPONSE.md`。下文凡是提到"批量异步写账本"与"26.3 ms"的地方均已过时。
>
> 这份文件是给外部评审者（ChatGPT / 同事 / 面试官）看的**自包含**材料。
> 你不需要访问代码仓库，所有关键信息、代码片段、实测数字都在这里。
> 阅读顺序建议：第 1 节 → 第 6 节（设计决策）→ 第 7 节（已知缺陷）→ 第 9 节（想请你回答的问题）。

---

## 1. 背景与目标

| 项 | 内容 |
| --- | --- |
| 身份 | 学生，目标岗位是 Agent 开发 / 后端实习 |
| 时间预算 | 1–2 周（实际用 6 个阶段完成） |
| 技术栈 | Python 3.12 + FastAPI + PostgreSQL 16 + Redis 7 |
| 项目定位 | 仿 LiteLLM 的**迷你版 LLM 网关**：统一 OpenAI 兼容接口，多租户，成本账本，预算控制，上游故障切换 |
| 为什么不做大 | 目标不是复刻 LiteLLM 的功能广度（它 2.4 万行主文件、124 张表），而是把**四个机制做深并留下证据**：计费正确性、预算原子性、断路器容错、流式正确性 |

一句话差异化：LiteLLM 功能全但难维护；本项目只保留 6 个机制，但每一个都可单测、可故障注入、可对账。

---

## 2. 交付物

```
51 个源文件 2,750 行 · 13 个测试文件 976 行 · 8 份文档 111 KB · 8 个 commit
103 tests passed · mypy strict 0 error · ruff 全过
```

对外能力：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/chat/completions` | 流式 + 非流式 |
| GET | `/v1/models` | 当前 key 可见的逻辑模型 |
| GET | `/health` `/ready` `/metrics` | 存活 / 就绪（含 DB+Redis）/ Prometheus |
| GET | `/admin/deployments/health` | 断路器状态（master key） |

---

## 3. 数据模型（10 张表）

| 表 | 职责 |
| --- | --- |
| `organizations` / `teams` / `api_keys` | 租户与虚拟 key（key 只存 sha256 + 可展示前缀） |
| `model_aliases` / `model_access` | 逻辑模型名（归属 org）+ 团队白名单（外键） |
| `provider_credentials` | 上游凭证（AES-GCM 密文 + 末四位提示） |
| `deployments` | 一个逻辑模型 → 多个物理部署（provider、上游模型、tier、优先级、权重、并发上限） |
| `price_versions` | 价格版本（只增不改，改价不篡改历史账单） |
| `spend_logs` | 账本：一次请求一行，含四类 token、状态、TTFT、延迟、成本、价格版本快照 |
| `budgets` | 预算（scope、周期、限额、软限额、下次重置时间） |

---

## 4. 六条请求路径（含失败处理）

```
鉴权失败        → 401，不落账（攻击面不进账本）
别名不存在      → 404，落 rejected 行
模型无权限      → 403，落 rejected 行
超出限流        → 429 rate_limited，落 rejected 行
预算不足        → 429 budget_exceeded，落 rejected 行（此时未打上游，零成本）
断路器全开      → 503 no_healthy_deployment，落 failed 行
上游 5xx/超时   → 换下一个候选；全失败则 502/504，落 failed 行
上游 429        → 有 Retry-After ≤ 2s 才重试一次，否则降级
已向客户端发送  → 永不重试（无法回滚）
客户端断开      → 取消上游、按已接收结算、incomplete=true
成功            → 200，落 success 行，结算预算
```

---

## 5. 已实测的证据（都能复现）

### 5.1 对账：790 行账本，误差 0

```
$ python scripts/reconcile.py
priced rows:      790
stored total:     22910 micros
recomputed total: 22910 micros
discrepancies:    0
```

### 5.2 真实厂商链路（DeepSeek）

| 项 | 实测 |
| --- | --- |
| 流式 usage | 支持，出现在最后一个数据块 |
| `prompt_cache_hit_tokens` 与 `prompt_tokens` | **子集关系成立**，且 `hit + miss == prompt`（896 + 193 = 1089） |
| `reasoning_tokens` 与 `completion_tokens` | **子集关系成立**（29 ⊆ 31） |
| 真实请求账单 | 35 in / 65 out / 44 reasoning → **265 微元**，与手算一致 |
| 取消后是否继续计费 | **继续计费**（余额 5.06 → 5.02），说明"断连取消省钱"是错的 |
| 错误码 | 401 authentication_error / 400 invalid_request_error / 422 invalid_request_error（模型不存在返回 400 而非 404） |
| 模型名 | `/models` 返回 `deepseek-flash` 与 `deepseek-v4-pro`，旧名 `deepseek-chat` 仍可解析 |

### 5.3 预算

```
预算调到 100 微元后连续请求：
call 1: 200 ok
call 2: 200 ok
call 3: 200 ok          （3 × 29 = 87 微元）
call 4: 429 budget_exceeded
call 5: 429 budget_exceeded

db total: 87 | redis spent: ['87'] | redis reserved: ['0']
删掉 redis spent 键后从账本重建 = 87，与 db 一致
```

### 5.4 断路器

```
broken call 1: 502 upstream_error
broken call 2: 502 upstream_error
broken call 3: 502 upstream_error     ← 达阈值，熔断
broken call 4: 503 no_healthy_deployment
broken call 5: 503 no_healthy_deployment
admin 查看：deployment 990 state=open failures=3
```

### 5.5 性能（本机单进程，条件见下）

| 场景 | 并发 | RPS | p50 | p95 |
| --- | --- | --- | --- | --- |
| `/health` 空转基线 | 1 | 133.5 | 7.4 ms | 9.6 ms |
| `chat` 全链路 | 1 | 37.2 | 26.3 ms | 32.5 ms |
| `chat` 全链路 | 16 | 75.8 | 203 ms | 278 ms |
| `chat` 全链路 | 64 | 80.9 | 717 ms | 1402 ms |

条件：16 逻辑核 / Windows 11 / Python 3.12.7 / uvicorn 单进程单 worker / 上游是**进程内 mock**（不经过网络）/ 压测端与网关同机 / 闭循环 6–8 秒。

账本开关对比（并发 16）：开 81.7 RPS，关 77.9 RPS —— 差异在噪声内，说明批量异步写没进关键路径。

---

## 6. 关键设计决策（选择 / 理由 / 代价）

**① 账本是唯一真相，Redis 只是可重建的缓存**

不做"增量回写"，改为从账本 `SUM` 覆盖式重建。理由：回写不可重复执行——重放一次多算一次钱；Redis 丢数据时还会把数据库金额改小（等于退款）。代价：重建有最长 5 分钟窗口偏差。

**② 金额全链路整数微元**

`BIGINT` 微元（1 元 = 10⁶）。理由：`NUMERIC` 与 Redis 的浮点无法对齐，"对账误差 0"无法成立。代价：多一层换算与统一 `ceil` 规则。

**③ 预算预留用 Redis Lua，而不是数据库行锁**

一次 `EVAL` 完成 读 spent + 读 reserved + 比较 + 扣减。理由：并发下"先查后扣"必然超支，LiteLLM 用 DB 行锁解决（2000 行代码），我们用可重建的计数器。代价：Redis 成为正确性依赖，必须配降级（Redis 挂了退回账本直查）与过期回收（ticket ZSET + 后台清扫）。

**④ 断路器三态用 Lua 实现状态转移**

closed → open → half_open → closed。半开只放一个试探请求（靠 Lua 原子性保证，不用锁）。冷却指数退避 5s→10s→20s…上限 300s。

**⑤ 同 tier 才允许降级**

`chat-fast`（便宜模型）失败时不允许降级到 reasoning 模型。理由：价格差 10 倍、延迟差 10 倍、输出风格完全不同，业务方拿到的东西"能用但很怪"。跨 tier 直接 503。

**⑥ 网关不接受客户端传入的 request id**

最初采用 `X-Request-Id`，后来改成自己生成。理由：这个 id 是账本主键，让调用方决定它等于让调用方决定"记谁的行"——重复 id 会触发唯一约束，一次冲突连带整批账目被丢弃（实测丢过 4 行）。

**⑦ 价格不做进程内缓存**

做过 60 秒缓存，结果缓存返回了已被删除的价格版本 id，账本插入违反外键，整行被丢弃。已回退，只在"降级到不同模型"时才重查。理由：用账本正确性换 5ms 不划算。

**⑧ 不做幂等**

流式天然不可幂等；非流式做幂等约需 1.5 天。明确写在 README："重试由调用方负责"。理由：宁可少一个亮点，也不要一个假装能用、实际会重复计费的机制。

**⑨ 不上 PostgreSQL 行级安全（RLS）**

靠仓储层强制传 `team_id`/`org_id` + 越权集成测试。理由：RLS 的 `SET LOCAL` 与 async 连接池复用组合容易出错，收益不抵成本。

**⑩ 用 mock provider 做故障注入，不接第二家真实厂商**

mock 可注入 429/500/慢响应/空响应/无 usage/坏 JSON，100% 可控可重复。代价：牺牲"跨厂商"叙事。诚实记录：同账号多 key 共享配额，所以"换 key 应对限流"在真实场景里**无效**。

---

## 7. 已知缺陷与未达成项（我认为这是最该被审的部分）

### 7.1 明确未达成的指标

| 原目标 | 实测 | 状态 |
| --- | --- | --- |
| 网关开销 P95 < 15 ms | 32.5 ms（并发 1，含 7.4ms HTTP 基线） | **未达成** |
| 500 RPS | 饱和在 ~81 RPS（单进程单机） | **未达成** |

差距来源已定位：每请求约 8 次 Redis 往返（≈6ms）+ 3 次数据库查询 + 一次会话新开（已优化掉 5.5ms）。优化清单列在 `BENCH.md`：别名→部署缓存、合并 Redis 脚本、多 worker，预计可把 p50 压到 10–12ms。

### 7.2 只有代码没有证据的部分

- **客户端断连计费**：代码里做了三重断连检测，但 ASGI 测试传输不传递断开信号，无法在自动化测试里复现；而且实测证明厂商取消后仍计费，"取消省钱"这个卖点本身不成立。

### 7.3 结构性弱点

- `spend_logs` 未分区，数据量上来后查询与 vacuum 会有压力（触发条件已记录：>1 亿行）。
- 单进程部署，key 缓存与账本缓冲都在进程内存，多实例需要额外处理（Redis 缓存层已预留接口但未实现）。
- 管理面只有 1 个只读接口，其余（发 key、建团队、配价格）靠 seed 脚本。
- 幂等、滑动窗口限流、审计日志均未实现。
- 用 `create_all` 建表，不是 Alembic 迁移（与设计文档不符）。

### 7.4 我怀疑自己做错的地方

1. **预扣金额用 `max_tokens` 上限估算**：客户端不传 `max_tokens` 时用默认 1024，预扣会远大于实际花费（一次"hi"预扣 3080 微元，实际花 29）。小预算场景会误拒。这是保守选择，但用户体验差。
2. **固定窗口限流**有边界突刺（最多 2 倍瞬时）。
3. **账本缓冲在内存**：进程被 `kill -9` 会丢最后一批（正常关闭有 flush）。
4. **`attempts` 语义**：单部署内重试与跨部署降级都计一次，可能让"重试次数"这个指标看起来偏小。
5. **测试覆盖偏重集成**：纯单元测试只有 3 个文件，很多逻辑靠真连数据库/Redis 的集成测试验证，跑得慢（15 秒）。

---

## 8. 核心代码片段（供判断实现质量）

### 8.1 计费（整数微元 + 子集剥离）

```python
def billable_split(usage: Usage) -> Billable:
    """cached 是 input 的子集，reasoning 是 output 的子集，先减再乘。"""
    cached = min(max(usage.cached_tokens, 0), max(usage.input_tokens, 0))
    reasoning = min(max(usage.reasoning_tokens, 0), max(usage.output_tokens, 0))
    return Billable(
        input_tokens=max(usage.input_tokens - cached, 0),
        cached_tokens=cached,
        output_tokens=max(usage.output_tokens - reasoning, 0),
        reasoning_tokens=reasoning,
    )

def compute_cost_micros(usage: Usage, price: Price) -> int:
    parts = billable_split(usage)
    reasoning_price = price.reasoning_micros_per_1m or price.output_micros_per_1m
    numerator = (
        parts.input_tokens * price.input_micros_per_1m
        + parts.cached_tokens * price.cached_micros_per_1m
        + parts.output_tokens * price.output_micros_per_1m
        + parts.reasoning_tokens * reasoning_price
    )
    return 0 if numerator <= 0 else -(-numerator // 1_000_000)  # ceil 到微元
```

### 8.2 预算原子预扣（Lua）

```lua
local spent = tonumber(redis.call('GET', KEYS[1]) or '0')
local reserved = tonumber(redis.call('GET', KEYS[2]) or '0')
local limit = tonumber(ARGV[1])
local amount = tonumber(ARGV[2])
if spent + reserved + amount > limit then
  return -1
end
redis.call('INCRBY', KEYS[2], amount)
redis.call('ZADD', KEYS[3], ARGV[3], ARGV[4])   -- 过期索引，用于崩溃回收
return spent + reserved + amount
```

### 8.3 断路器：允许通行 + 半开单探（Lua）

```lua
local state = redis.call('HGET', KEYS[1], 'state')
if not state then return 1 end
if state == 'closed' then return 1 end
local now = tonumber(ARGV[1])
if state == 'open' then
  local opened_at = tonumber(redis.call('HGET', KEYS[1], 'opened_at') or '0')
  local cooldown = tonumber(redis.call('HGET', KEYS[1], 'cooldown_ms') or '0')
  if now >= opened_at + cooldown then
    redis.call('HSET', KEYS[1], 'state', 'half_open', 'probe', '1')
    return 1
  end
  return 0
end
-- half_open：只放一个试探
local probe = tonumber(redis.call('HGET', KEYS[1], 'probe') or '0')
if probe == 0 then
  redis.call('HSET', KEYS[1], 'probe', '1')
  return 1
end
return 0
```

### 8.4 故障切换（伪代码）

```python
for row in sequence:                      # 同 tier，按优先级 + 权重排序
    if not await breaker.allow(row):      # 熔断中则跳过
        continue
    if not await concurrency.acquire(row): # 并发满则跳过（不排队）
        continue
    try:
        result = await operation(row)
    except GatewayError as exc:
        if exc.code not in FALLBACK_CODES:
            raise
        await breaker.record_failure(row)  # 记失败、可能熔断
        last_error = exc
        continue
    else:
        await breaker.record_success(row)
        return result, row
    finally:
        await concurrency.release(row)
raise last_error or no_healthy_deployment
```

---

## 9. 想请评审者回答的问题

1. **定位**：这个项目对"Agent 开发实习"岗位够用吗？还是说它更像后端基础设施项目，与 Agent 岗的匹配度不足？
2. **深度 vs 广度**：只有 1 家真实厂商 + mock，会不会被认为"只是带重试的代理"？
3. **数据模型**：10 张表里有没有明显多余或缺失的？`spend_logs` 把访问日志和账本合并，是不是错的选择？
4. **计费**：用 `max_tokens` 做预扣上限、按实际结算，这个模型的边界问题在哪？有没有更成熟的行业做法？
5. **一致性**："账本为真相 + Redis 可重建"和"DB 行锁"两种方案，各在什么规模下更合适？
6. **取舍记录**：ADR 里那 13 条，有没有明显站不住脚的自我说服？
7. **性能**：单进程 81 RPS 饱和、p50 26ms，这个水平作为"作品集项目"是否可接受？还是应该先把往返次数压下来？
8. **测试**：集成测试依赖真实的 Postgres/Redis，跑一次 15 秒。这种测试结构在真实团队里可接受吗？
9. **最该补的一件事**：如果只有 3 天时间，应该补什么？（候选：多 worker 压测、幂等、管理面 CRUD、还是把这些优化做完）
10. **简历表述**：第 10 节那三条 bullet，有没有过度包装或表述失真的地方？

---

## 10. 拟写入简历的三条（请重点审这三条是否站得住）

> **计费正确性**：对接真实厂商验证缓存命中与推理 token 的子集关系，用整数微元实现四段计价；790 行账本经独立重算，误差为 0。

> **预算原子性**：用 Redis Lua 把"读-比较-扣减"合成单次原子操作；200 并发抢 50 额度恰好放行 50；计数器可从账本幂等重建，Redis 丢失后金额一致。

> **容错**：实现三态断路器（指数退避 + 半开单探），主部署连续失败 3 次后熔断，第 4 次请求不再打上游；同 tier 内按优先级降级，账本记录实际命中的部署。

---

## 11. 附：目录结构

```
app/
  api/          chat.py（入口）、chat_stream.py（流式）、admin.py、health.py
  services/     chat.py（选路解析/上游调用）、dispatch.py（故障切换）、ledger_writer.py
  schemas/      chat.py（请求校验）
  routing/      fallback.py（候选排序）、breaker.py（三态断路器）
  quota/        budget.py、keys.py、lua.py、ratelimit.py、concurrency.py、service.py
  providers/    base.py、deepseek.py、mock.py、registry.py、transport.py
  usage/        pricing.py、ledger.py、estimate.py
  stream/       sse.py、relay.py
  store/        models.py、repos.py、db.py
  auth/         virtual_key.py、key_cache.py
tests/
  unit/         errors、security、pricing、sse、auth、selector、fallback、quota_keys
  integration/  chat_api、quota、breaker（真连 Postgres + Redis，无环境时自动 skip）
  probe/        probe_system.py（12 个对抗场景）
scripts/        seed.py、init_db.py、reconcile.py、probe_deepseek.py、bench/load.py
docs/           ARCH.md、BENCH.md、ADR.md、DEEPSEEK_VERIFIED.md、SPEC_v0.2/v0.3、BENCHMARK_LITELLM.md、SPEC_REVIEW.md
```
