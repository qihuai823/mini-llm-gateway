# SPEC v0.3 — 并入 LiteLLM 对标结论（增量修订）

> 基础文档：`docs/SPEC_v0.2.md`（§0–§19 全部有效）
> 本文件只列**变更**。与 v0.2 冲突时，以本文件为准。
> 依据：`docs/BENCHMARK_LITELLM.md`（源码级对标，含文件行号）
> 净变更 9 处：4 处表结构、3 处语义、2 处接口/规范。

---

## 变更 1：`spend_logs` 增列，并改为「全量记录」

**问题（v0.2 自查 bug）**：删掉 `request_logs` 后，`latency_ms / ttft_ms / error_code / http_status` 没有落脚点，可观测性缺口。且被拒绝的请求（预算不足、越权、限流）在库里不可见。

**替换 v0.2 §5.3 的 `spend_logs` DDL**：

```sql
CREATE TABLE spend_logs (
  id               BIGSERIAL PRIMARY KEY,
  request_id       UUID NOT NULL UNIQUE,
  org_id           BIGINT NOT NULL,
  team_id          BIGINT NOT NULL,
  api_key_id       BIGINT NOT NULL,
  key_name         TEXT NOT NULL,
  alias            TEXT,
  deployment_id    BIGINT,
  provider         TEXT,
  upstream_model   TEXT,
  stream           BOOLEAN NOT NULL DEFAULT false,
  attempts         INT NOT NULL DEFAULT 0,
  status           TEXT NOT NULL,               -- success|failed|cancelled|rejected
  http_status      INT,
  error_code       TEXT,
  input_tokens     BIGINT NOT NULL DEFAULT 0,
  cached_tokens    BIGINT NOT NULL DEFAULT 0,
  output_tokens    BIGINT NOT NULL DEFAULT 0,
  reasoning_tokens BIGINT NOT NULL DEFAULT 0,
  usage_semantics  JSONB NOT NULL DEFAULT '{}',
  estimated        BOOLEAN NOT NULL DEFAULT false,
  incomplete       BOOLEAN NOT NULL DEFAULT false,
  price_version_id BIGINT REFERENCES price_versions(id),
  cost_micros      BIGINT NOT NULL DEFAULT 0,
  currency         TEXT NOT NULL DEFAULT 'CNY',
  ttft_ms          INT,
  latency_ms       INT,
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_spend_team_time   ON spend_logs (team_id, created_at DESC);
CREATE INDEX idx_spend_org_time    ON spend_logs (org_id, created_at DESC);
CREATE INDEX idx_spend_status_time ON spend_logs (status, created_at DESC);
```

**语义变化（覆盖 v0.2 §6.4 第 4 条）**：

> 每一次到达网关并**通过鉴权**的请求，无论成功与否，都写一行 `spend_logs`。
> `status=rejected` 的行表示"发生但未计费"（预算不足、限流、模型无权、上游全挂）。
> 鉴权失败（401）**不写**——那是攻击面，进日志不进账本。
> `cost_micros=0` 不等于"没发生"，只等于"没花钱"。

这样 `/admin/usage` 能同时出三个数：请求数、计费请求数、拒绝率。

---

## 变更 2：`budgets` 增列 `reset_at` 与 `soft_limit_micros`

**替换 v0.2 §5.4 的 `budgets` DDL**：

```sql
CREATE TABLE budgets (
  id                BIGSERIAL PRIMARY KEY,
  scope_type        TEXT NOT NULL,        -- org|team|key
  scope_id          BIGINT NOT NULL,
  period            TEXT NOT NULL,        -- daily|monthly|total
  limit_micros      BIGINT NOT NULL CHECK (limit_micros > 0),
  soft_limit_micros BIGINT,               -- 超过只告警不拦
  action            TEXT NOT NULL DEFAULT 'block',  -- block|alert
  reset_at          TIMESTAMPTZ,          -- 下一次重置时刻；total 为 NULL
  created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (scope_type, scope_id, period)
);
```

**状态机**：

| 条件 | 行为 |
| --- | --- |
| `spent + reserved >= soft_limit` 且 `< limit` | 打 `budget_soft_exceeded` 指标 + 告警日志，**放行** |
| `spent + reserved >= limit` 且 `action=block` | `429 budget_exceeded` |
| `spent + reserved >= limit` 且 `action=alert` | 告警，**放行** |
| `now >= reset_at` | 定时任务推进 `reset_at` 并清零对应 Redis 计数 |

`reset_at` 的计算规则（自然日 / 自然月，UTC）：

```
daily   → 次日 00:00:00Z
monthly → 次月 1 日 00:00:00Z
total   → NULL（永不重置）
```

必须写边界测试：2 月 28 日、闰年 2 月 29 日、12 月 31 日、以及 `reset_at` 恰好等于 `now` 的那一秒。

---

## 变更 3：预扣公式写死，并加上限保护

**替换 v0.2 §7.3 中 `reserve(scope, window, est_micros)` 的 `est_micros` 来源**：

```
est_input   = token_estimate(messages)                 # 保守估算，宁高不低
est_output  = request.max_tokens
              or deployment.default_max_tokens
              or 1024
est_micros  = est_input * p_input + est_output * p_output
est_micros  = min(est_micros, MAX_RESERVE_MICROS)      # 默认 5_000_000 微元（5 元）
```

**为什么需要上限**：`max_tokens=100000` 的单请求会把整个团队的日预算一次性锁死，而且这个锁要等到请求结束才释放。没有上限，一个坏客户端就能让团队停摆一小时。

**新增指标**：`reserve_clamped_total`——上限被打满的次数。持续 >0 说明上限设小了或有人在滥用。

---

## 变更 4：预算窗口由 `reset_at` 决定，不由 `now()` 推导

**替换 v0.2 §7.5 的「窗口边界」一行**：

| 项 | 规则 |
| --- | --- |
| 窗口 key | `{scope_type}:{scope_id}:{period}:{reset_at_iso}` |
| 窗口起点 | `reset_at - period_seconds`（`total` 用纪元起点） |
| 结算归属 | 用**预扣时拿到的 `reset_at`**，不重新计算 |
| 推进 | 定时任务（60s）扫描 `reset_at <= now()` 的预算，推进并清零 Redis |

好处：跨窗口的长请求不会把花费记到错的窗口；对账时窗口是一个**存量事实**，可以直接 `GROUP BY`。

---

## 变更 5：429 重试规则细化

**替换 v0.2 §9.4 重试表中「收到 429」一行**：

| 情况 | 重试 | 降级 | 条件 |
| --- | --- | --- | --- |
| 429 且 `Retry-After ≤ 2s` | ✅ **限 1 次** | 重试失败后降级 | 短退避，抖动可用 |
| 429 且 `Retry-After > 2s` 或无该头 | ❌ | ✅ 立即降级 | 长退避，换路更快 |
| 其余 4xx | ❌ | ❌ | 请求本身有问题 |

**新增实现约束（`app/errors.py`）**：所有重试判定必须走 `should_retry_status(status, attempt, retry_after_s) -> bool`，业务层禁止出现裸 `if status == 500`。理由：判定逻辑集中后，改策略只改一个函数，且可被单测覆盖。

---

## 变更 6：错误映射分为「全局 + provider 覆盖」

**替换 v0.2 §12 的映射实现方式**（错误码表本身不变）：

```python
GLOBAL_MAP: dict[int, ErrorCode] = {...}
PROVIDER_OVERRIDES: dict[str, dict[int, ErrorCode]] = {
    "deepseek": {402: ErrorCode.upstream_insufficient_balance},
    "backup": {...},
}


def map_upstream(provider: str, status: int) -> ErrorCode:
    return PROVIDER_OVERRIDES.get(provider, {}).get(status) or GLOBAL_MAP.get(status) or ErrorCode.upstream_error
```

新增错误码：`upstream_insufficient_balance`（HTTP 402 映射，语义是"厂商余额不足"，与我们的 `budget_exceeded` 严格区分——后者是我们自己的预算，前者是上游的账户）。

**这个区分很重要**：两者都是"没钱了"，但一个是"客户欠费"，一个是"我们欠费"，运维动作完全不同。

---

## 变更 7：Key 缓存接口预留驱逐广播

**替换 v0.2 §10.2 的实现要求**：

```python
class KeyCache:
    async def get(self, key_hash: bytes) -> Principal | None: ...
    async def put(self, key_hash: bytes, principal: Principal) -> None: ...
    async def evict_and_broadcast(self, key_hash: bytes) -> None: ...
```

MVP 实现单实例版（删本地 LRU + `DEL redis_key`）。多实例广播留 P2，但**方法签名现在就要定**，否则将来要改所有调用点。

---

## 变更 8：测试三条纪律（写入 `docs/ARCH.md`）

1. 只测行为，不测结构；"只有故意改回去才会失败"的测试不写。
2. 测试必须在被测代码被破坏时失败（以 mutation 视角审视）。
3. 不把外部事实当断言（厂商价格、第三方字段、当前日期）。要断言我们自己的不变量：两行金额一致、字段由另一字段派生、同输入同输出。

---

## 变更 9：迁移只做 DDL

Alembic 迁移内禁止 `UPDATE / DELETE / INSERT ... SELECT`。数据订正写成独立脚本，不进迁移链。

---

## 新增 ADR

| ADR | 结论 |
| --- | --- |
| ADR-009 | 预算预留用 Redis Lua + 账本重建，不用 DB 行锁。取舍：允许最多 5 分钟计数偏差，换热路径不碰 DB |
| ADR-010 | 账本记录全量请求（含 rejected），鉴权失败除外。取舍：表增长更快，换错误率可查 |
| ADR-011 | 429 短退避可重试一次。取舍：可能放大限流，但避免瞬时抖动就切厂商 |

---

## 对 v0.2 里程碑的影响

无新增里程碑，`spend_logs` 的 4 个新列和 `budgets` 的 2 个新列在 M1 建表时一次性到位。M2 的"计费矩阵 7 个用例"扩展为 9 个（新增 rejected 行与 status 断言）。

**工作量影响：+0.5 天**（增加 rejected 路径的测试与 `/admin/usage` 的拒绝率聚合）。
