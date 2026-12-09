# 对标 LiteLLM：可借鉴清单

> 对标对象：`D:\agent\litellm-src`（commit `8054a3cd`，v1.114.0）
> 方法：读源码，不看 README。每条都给出文件与行号，可复核。
> 产出：12 条采纳、3 条拒绝、1 条我们反超。净变更见 `docs/SPEC_v0.3.md`。

---

## 0. 一句话结论

LiteLLM 在"功能广度"上没法对标，但它的**数据模型选择**和**几个边界用例**比我们 v0.2 想得更细。最值钱的 4 条：账本字段要含 TTFT 与状态、预算窗口用绝对 `reset_at`、预扣前要有 `projected_cost` 公式、key 缓存要能主动驱逐。其中第 1 条直接暴露了 v0.2 的一个自查 bug。

---

## 1. 采纳（12 条）

### A1. 账本必须记录 TTFT、总延迟、状态、错误码

**LiteLLM 做法**：`LiteLLM_SpendLogs` 表有 `completionStartTime`（首字时间）、`request_duration_ms`、`status`、`cache_hit`。见 `litellm/proxy/schema.prisma:956-1000`。

**我们的问题**：v0.2 为了把表从 15 张砍到 10 张，删掉了 `request_logs`，但**没有把它的 `latency_ms / ttft_ms / error_code / http_status` 迁进 `spend_logs`**。于是账本里查不到"这次请求多快"，性能地图没了。

**决定**：`spend_logs` 增加 `ttft_ms`、`latency_ms`、`status`、`error_code` 四列。

---

### A2. 账本要记录**所有**请求，不只是成功的

**LiteLLM 做法**：`LiteLLM_SpendLogs` 有 `status` 字段，失败请求也落行（`litellm/proxy/schema.prisma:986`）。

**我们的问题**：v0.2 的计费口径写着"无产出不计费，但记访问日志"，可我删了访问日志表。结果是**被拒绝的请求（预算不足、限流、越权）在库里完全不可见**，无法回答"这个团队今天被拒了多少次、为什么"。

**决定**：`spend_logs` 记录每一次到达网关的请求，`cost_micros=0` 的行表示"未计费但有发生"。`status ∈ {success, failed, cancelled, rejected}`。这比"只记成功的账本"完整得多，也让 `/admin/usage` 能出错误率。

---

### A3. 预算窗口用**绝对重置时间点**，不用每次从 `now()` 推

**LiteLLM 做法**：`LiteLLM_VerificationToken.budget_reset_at`（`schema.prisma:744`）+ `compute_budget_reset_at()` / `normalize_budget_window_start()`（`litellm/proxy/common_utils/timezone_utils.py`，被 `budget_reservation.py:51-55` 引用）。窗口起点是**存量字段**，不是每次计算。

**我们的问题**：v0.2 说"窗口由请求开始时间决定"，但没说这个窗口怎么算、边界怎么对齐、谁来推进。实现时必然各写一套，跨窗口结算会漂。

**决定**：`budgets` 表加 `reset_at TIMESTAMPTZ`（下一次重置时刻，自然日/自然月，UTC）。预扣时读 `reset_at` 作为窗口 key 的一部分；到点由定时任务推进并重置 Redis 计数。**窗口成为一个可观测的状态，而不是一个函数。**

---

### A4. 预扣前需要显式的 `projected_cost` 公式

**LiteLLM 做法**：`BudgetManager.projected_cost()`（`litellm/budget_manager.py:107-113`）先算 prompt 的 token 和成本，再和当前花费相加做判断。

**我们的问题**：v0.2 只说"估算上限成本"，没给公式。这是实现时最容易被含糊带过的地方，而它会直接决定预扣准不准。

**决定**（写死）：

```
est_input  = tokenizer_estimate(messages)        # 保守：宁可高估
est_output = request.max_tokens or deployment.default_max_tokens or 1024
reserve    = est_input * p_input + est_output * p_output
reserve    = min(reserve, MAX_RESERVE_MICROS)    # 上限保护，防单请求锁死预算
```

`MAX_RESERVE_MICROS` 默认 5 元，可配。没有这个上限，一个 `max_tokens=100000` 的请求会一次性预扣掉整个团队的额度。

---

### A5. `soft_budget`：超预算先告警，不一定拦

**LiteLLM 做法**：`LiteLLM_VerificationToken.soft_budget_cooldown`（`schema.prisma:723`），软预算触发告警而非拒绝。

**我们的问题**：v0.2 的 `budgets.action` 只有 `block|alert`，但没定义 `alert` 的语义到底是什么。

**决定**：`budgets` 增加 `soft_limit_micros`。语义：花费过 `soft_limit` 打 `budget_soft_exceeded` 指标 + 日志，请求继续；过 `limit_micros` 才是 `action=block → 429` 或 `action=alert → 只告警`。两条线，两个用途。

---

### A6. Key 缓存要能**主动驱逐并广播**

**LiteLLM 做法**：`UserApiKeyCache`（`litellm/proxy/common_utils/user_api_key_cache.py`）+ `evict_and_broadcast()`（见 `integrations/lens/proxy/privacy_endpoints.py:67` 的调用），基于 `DualCache`（内存 + Redis 两层，`litellm/caching/dual_cache.py:64`）。

**我们的问题**：v0.2 只有"LRU 5s + Redis 30s + 吊销时删缓存"，没定义多实例时怎么通知。单实例能跑，扩到两实例就出现"吊销了但另一台还在放行"。

**决定**：接口先定成 `evict_and_broadcast(key_hash)`，MVP 实现单实例版（删本地 LRU + Redis），多实例版留 P2。**先把接口签名占住**，比事后改调用点便宜。

---

### A7. 重试判定用一个显式函数，且 429 也属于可重试

**LiteLLM 做法**：`should_retry(status_code)`（`litellm/utils.py:9427-9450`）对 408、409、429、5xx 返回 True，注释写明是 OpenAI 客户端逻辑的复刻。

**我们的问题**：v0.2 写"429 不重试，只降级"。理由是怕放大限流，但漏了一个真实场景：上游 429 附带 `Retry-After: 1`，这时立刻换下一个 deployment 反而更浪费（可能只是瞬时抖动）。

**决定**：折中规则写死 —— `429` 且 `Retry-After ≤ 2s` 且 `attempts < 2` → 重试一次；否则降级。同时保留 `should_retry_status()` 作为**唯一判定入口**，禁止在业务代码里散落 `if status == 500`。

---

### A8. 错误映射要分 provider 覆盖，不能只有一张全局表

**LiteLLM 做法**：`litellm/litellm_core_utils/exception_mapping_utils.py` 里有十几处 `elif original_exception.status_code == 429`，每个 provider 一套映射分支。

**我们的问题**：v0.2 只有一张全局映射表。接入第二家厂商后，`402`（余额不足）在各家的语义不同，一张表会错。

**决定**：`errors.py` 提供 `GLOBAL_MAP` + `PROVIDER_OVERRIDES: dict[str, dict[int, ErrorCode]]`，查找顺序是 provider 覆盖 → 全局 → 兜底 `upstream_error`。

---

### A9. 自然月不是 30 天

**LiteLLM 做法**：`duration_parser.py` 的 `normalize_budget_window_start` / `get_budget_window_start` 按日历算窗口，`DAYS_IN_A_MONTH` 只用于近似（`litellm/constants.py`）。

**决定**：`monthly` 用自然月（UTC 每月 1 日 00:00 对齐），`daily` 用自然日。写测试钉住 2 月、闰年、跨年三个边界。

---

### A10. 测试纪律（来自该仓库的 AGENTS.md，比代码更值钱）

原文几条，直接采纳为我们的测试规范：

- 测试**只测行为，不测实现结构**；只有"有人故意改回去"才能让它失败的测试，不要写。
- 测试必须**在代码被破坏时失败**（以 mutation testing 的视角审视）。
- **不要把不归我们管的外部事实当断言**（厂商价格、第三方字段、今天的日期）。要断言我们自己的不变量，比如"两行金额一致""某字段由另一字段派生"。

**为什么采纳**：这个项目的卖点是"可验证"，测试写虚了整个项目就空了。

---

### A11. 不写解释性注释

**LiteLLM 做法**：该仓库 AGENTS.md 明确禁止 AI 风格的废话注释，只允许"复杂业务逻辑的必要说明""工具指令（如 lint 抑制）""TODO"。

**决定**：本项目沿用。注释只写"为什么不能改成别的写法"，不写"这行在做什么"。

---

### A12. 数据库迁移只改结构，不重写数据

**LiteLLM 做法**：`proxy/AGENTS.md` 规定迁移里禁止 `UPDATE/DELETE/INSERT...SELECT`，因为迁移在启动时同步执行，大表上等于停机。并且有测试 `check_migrations_no_data_rewrites.py` 强制。

**决定**：我们的 Alembic 迁移同样只做 DDL。数据订正走一次性脚本，不进迁移链。MVP 只有初始迁移，但规矩先立。

---

## 2. 拒绝（3 条，附理由）

### R1. 不做 `model_max_budget`（按模型预算）

**LiteLLM 做法**：`LiteLLM_VerificationToken.model_spend` / `model_max_budget` / `budget_limits`（`schema.prisma:750-767`），支持"这个 key 在 A 模型上最多花 10 块"。

**为什么不做**：它把预算维度从 3 个（org/team/key）扩到 4 个（+model），预扣逻辑的组合数翻倍，而面试里讲不出额外价值。表里预留 `scope_type` 枚举值即可，不实现。

---

### R2. 不做"多 key 轮询即容错"的叙事

**LiteLLM 做法**：`Router` 天然支持同一 `model_name` 挂多个 deployment（含不同 key），靠 `weight` 轮询。

**为什么不做**：我们 v0.2 已经论证过——**同账号多 key 共享配额和余额，换 key 对限流和欠费无效**。LiteLLM 能这么做是因为它的用户通常配的是不同账号/不同云厂商。我们保持"同 tier 跨厂商降级"的窄叙事，更经得起追问。

---

### R3. 不引入 `DualCache` 那样的通用缓存抽象

**LiteLLM 做法**：`BaseCache` / `DualCache` / `InMemoryCache` / `RedisCache` 一套继承体系，支持任意组合。

**为什么不做**：我们只有 key 缓存和预算计数两处，一个 `KeyCache` 类加几个 Lua 脚本就够了。为两处用途造框架，是典型的过度设计，也违反"最小代码"原则。

---

## 3. 我们反超的一点（面试可讲）

**预算预留的实现位置不同。**

LiteLLM 的预留走数据库：`litellm/proxy/spend_tracking/budget_reservation.py`（2000+ 行），依赖行锁 `FOR UPDATE` 和事务。好处是绝对一致，代价是每个请求都要打一次 DB 事务，热点 key 上会排队。

我们的做法是 Redis Lua 原子预扣 + **从账本幂等重建**：热路径只碰 Redis，DB 只在结算时写一次；一致性靠"重建可重复执行"来保证，而不是靠锁。

这个差异可以正面讲：**我们把一致性问题从"加锁"换成了"可重建"**，代价是最多 5 分钟的计数偏差，收益是热路径不碰 DB。这是个有明确取舍的工程判断，比"我抄了个网关"值钱。

---

## 4. 净变更清单（落到 v0.3）

| 变更 | 影响的文件 | 类型 |
| --- | --- | --- |
| `spend_logs` 加 `ttft_ms / latency_ms / status / error_code` | `app/store/models.py` | 表结构 |
| 所有请求都写账本行（含 rejected） | SPEC §6.4、账本写入路径 | 语义 |
| `budgets` 加 `reset_at / soft_limit_micros` | `app/store/models.py` | 表结构 |
| 预扣公式写死 + `MAX_RESERVE_MICROS` | SPEC §7.3 | 语义 |
| 429 重试规则（`Retry-After ≤ 2s`） | `app/errors.py` | 逻辑 |
| `should_retry_status()` 单一入口 | `app/errors.py` | 逻辑 |
| provider 覆盖映射表 | `app/errors.py` | 逻辑 |
| key 缓存 `evict_and_broadcast` 接口 | SPEC §10.2 | 接口 |
| 自然日/自然月窗口 | SPEC §7.5 | 语义 |
| 测试三条纪律 | `docs/ARCH.md` | 规范 |
| 迁移只做 DDL | `docs/ARCH.md` | 规范 |
