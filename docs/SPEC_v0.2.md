# Mini LLM Gateway — 设计 SPEC（v0.2）

> 状态：**待评审**（评审通过后进入 M0，M0 只做真实验证与骨架，不写业务逻辑）
> 前序：`SPEC.md`（v0.1，保留不动）、`docs/SPEC_REVIEW.md`（审查报告）
> 目标：1～2 周交付，用于 Agent 开发实习求职的后端项目
> 技术栈：Python 3.12 / FastAPI / PostgreSQL / Redis

---

## 0. 相对 v0.1 的变更摘要

| 类别 | 变更 | 对应审查项 |
| --- | --- | --- |
| **计费** | 新增「归一化契约」与计费公式：`cached ⊆ input`、`reasoning ⊆ output`；金额改整数微元；`spend_logs` 加 `UNIQUE(request_id)` | A1 A2 A3 A5 |
| **预算** | 删除 `budget_counters` 表；Redis 不再"回写"而是「从账本幂等重建」；定义"允许哪种不一致"；窗口按请求开始时间 | B1 B2 B3 B4 B5 B6 |
| **租户** | `model_aliases` 加 `org_id`；`model_access` 改存 `alias_id` FK；删除 `users` 表并声明单团队假设 | C1 C2 C3 |
| **流式** | 三重断连检测；"首次 yield 即不可重试"；计费单来源；`aclose` 兜底；`stream_options` 合并与降级 | D1–D6 |
| **路由** | 断路器三态（closed/open/half_open）；同 tier 才可降级；per-credential 并发上限；**引入第二个真实厂商**做跨厂商降级；TTFB 超时不重试 | E1–E6 |
| **鉴权** | 新增 API key 两级缓存（LRU 5s + Redis 30s）+ 吊销主动失效 | F5 |
| **安全** | 新增 SSRF 防护、请求体上限、上游错误消息清洗 | H1 H2 H3 H5 |
| **范围** | 15 表 → **10 表**；管理面从全量 CRUD → **3 读 1 运维**，其余用 seed 脚本 | J1 J2 |
| **性能** | 主指标改为「网关相对开销」；新增 `docs/BENCH.md` 必填条件表 | G1 G2 G3 |
| **里程碑** | M1–M4（3 周）→ **M0–M5（8 个工作日 + 2 天缓冲）** | J2 |

---

## 1. 定位与范围

### 1.1 一句话定位

> 业务方把 `base_url` 指向本服务、换成虚拟 key，其余代码一行不改，就能获得：多上游容错、按团队计费、预算与限流、可审计的调用账本。

面试叙述：

> AI 网关的核心不是"转发"，是**把不可控的上游变成可控的内部资源**：用量可计量、成本可归属、故障可隔离、权限可收敛。我实现了 4 个机制（计费正确性 / 预算原子性 / 断路器容错 / 流式正确性），每个都可单测、可故障注入、可对账。

### 1.2 MVP 范围（第 1 周，必须完成）

**接口**
- `POST /v1/chat/completions`（stream / 非 stream）
- `GET /v1/models`、`GET /health`、`GET /ready`、`GET /metrics`

**Provider（3 个实现）**
- `deepseek`：真实上游
- `backup`：第二个真实厂商，OpenAI 兼容协议（用于跨厂商降级）
- `mock`：本地假上游，可注入 8 类故障（仅测试用，不参与 demo 正常链路）

**能力**
- 虚拟 key / team / 模型白名单 + key 两级缓存
- 计费：usage 归一 + 价格版本 + 账本 + 公式单测
- 预算：Redis Lua 原子预扣 + settle + 从账本重建
- 路由：priority + weight + 断路器三态 + 同 tier 降级 + 并发上限
- 流式：SSE 中继 + 三重断连检测 + 单来源计费
- 可观测：request_id、结构化日志、Prometheus 指标
- 交付：`docker compose up` 一键起（含 seed）

**管理面（只做 4 个）**
- `GET /admin/usage`、`GET /admin/costs/summary`、`GET /admin/deployments/health`、`POST /admin/reconcile`
- 建团队 / 发 key / 建模型 / 配价格 → **全部用 `scripts/seed.py`**，不做 CRUD API

### 1.3 P1（第 2 周，有余力才做）

`request_logs` 独立表 + `GET /admin/logs/{request_id}`；滑动窗口限流；管理面写接口；`users` + 简单 RBAC；分区表方案。

### 1.4 P2 / 明确不做（写进 README）

幂等、审计日志、RLS、管理 UI、embeddings / 图像 / 音频 / Batch、guardrails、MCP / A2A、K8s / Helm、Rust 核心、跨 org 超管、多团队成员关系。

### 1.5 演进信号

| 信号 | 才做的事 |
| --- | --- |
| 相对开销 P95 > 30ms 且瓶颈在 JSON/路由 | 热路径下沉（Rust/Go） |
| 需要非 OpenAI 协议（Gemini/Claude） | 加第二套 adapter |
| `spend_logs` > 1 亿行或写入成瓶颈 | 分区 + 列存/OLAP |
| 有真实用户 | 才补 UI 与编排 |

---

## 2. 技术栈

| 层 | 选型 |
| --- | --- |
| 语言 | Python 3.12（`uv` 管理依赖） |
| Web | FastAPI + Uvicorn（uvloop） |
| 校验 | Pydantic v2 + pydantic-settings |
| DB | PostgreSQL 16 + SQLAlchemy 2.0 async + Alembic |
| 缓存/计数 | Redis 7（Lua 脚本，整数计数） |
| HTTP | httpx.AsyncClient（连接池 + 四类超时） |
| 测试 | pytest + pytest-asyncio + `httpx.ASGITransport`；k6 压测 |
| 质量 | ruff + mypy（核心模块 strict）+ pytest-cov |
| 密钥 | `cryptography` AES-GCM；主密钥来自 env |

---

## 3. 分层与目录

```
mini-llm-gateway/
├─ app/
│  ├─ main.py                 # 装配、生命周期、shutdown 钩子
│  ├─ api/                    # 只做参数校验与响应（薄）
│  │  ├─ chat.py  models.py  health.py
│  │  └─ admin/{usage,costs,health,reconcile}.py
│  ├─ auth/{virtual_key,scope,master,key_cache}.py
│  ├─ routing/{resolver,selector,breaker,retry,tier}.py
│  ├─ providers/{base,registry,deepseek,backup,mock}.py
│  ├─ usage/{normalize,pricing,ledger,batch_writer}.py
│  ├─ quota/{budget_lua,budget,ratelimit,concurrency}.py
│  ├─ stream/{sse,relay,disconnect}.py
│  ├─ obs/{context,logging,metrics,redact}.py
│  ├─ store/{models.py,repos/*.py}     # 唯一可碰 DB 的层
│  └─ errors.py                        # 错误码 + 上游映射
├─ migrations/            # Alembic
├─ tests/{unit,integration,concurrency,fault,live}/
├─ scripts/{seed.py,reconcile.py,bench/}
├─ docker-compose.yml  Makefile
└─ docs/{SPEC_REVIEW.md,SPEC_v0.2.md,ARCH.md,BENCH.md,fixtures/,adr/}
```

**分层铁律（CI 可查）**：只有 `store/` 能 import SQLAlchemy；`api/` 不含业务判断；所有查询必须显式带租户作用域参数。

---

## 4. 请求生命周期

```
[中间件] 分配 request_id → 请求体上限(1MB, 413) → 并发计数+1
   ↓
[鉴权] Bearer sk-mini-xxx → key_hash → LRU/Redis 缓存 → 命中则跳过 DB
       → 校验 status/expiry → Principal{org_id, team_id, key_id}
   ↓
[模型校验] alias 存在于本 org，且在本 team 白名单 → 否则 403/404
   ↓
[限流] 固定窗口 INCR（超限 → 429，不排队）
   ↓
[预算] 估算上限成本 → Lua 原子预扣 → 不足 → 429 budget_exceeded（未打上游，零成本）
   ↓
[路由] alias → deployments（排除 open 断路器）→ 按 priority 分组 → 组内加权随机
       → 选中的 deployment 并发计数+1（超限 → 换/429）
   ↓
[调用] adapter.build_request → httpx（connect/ttfb/idle/total 四类超时）
   ↓
[归一] adapter.normalize_usage（**在此完成子集剥离**）
   ↓
[结算] 按价格版本算 cost_micros → 写 spend_logs（不可撤销）
       → 调 Redis settle(reserved→spent) → 断路器记账
   ↓
[收尾] finally：并发计数-1、预扣兜底、指标、日志
```

**失败路径**（详见 §9.2）

| 阶段 | 失败 | 行为 | 计费 |
| --- | --- | --- | --- |
| 鉴权/白名单/限流/预算 | 全部 | 直接返回，不打上游 | 不计 |
| 连接失败 / 无响应头 | 可重试 | 同组换一个，最多 N 次 | 不计 |
| 上游 4xx | 透传 | 不重试不降级 | 不计 |
| 上游 429 | 断路器 open | 读 Retry-After；降级到下一 priority/tier | 不计 |
| 上游 5xx（无输出） | 换/降级 | 同组重试 → 跨组降级 | 不计 |
| **TTFB 超时** | **不重试** | 直接降级（避免双重计费） | 不计 |
| 已 yield 任何内容 | 终止 | 发 error event，结束 | 按已产出 |
| 客户端断连 | cancel 上游 | 按已接收结算，`incomplete` | 按已产出 |

---

## 5. 数据模型（MVP：10 张表）

金额统一 **整数微元** `*_micros BIGINT`（1 元 = 1,000,000 微元）。时间统一 `TIMESTAMPTZ`(UTC)。

### 5.1 租户（3 张）

```sql
CREATE TABLE organizations (
  id         BIGSERIAL PRIMARY KEY,
  name       TEXT NOT NULL UNIQUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE teams (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
  name       TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (org_id, name)
);

CREATE TABLE api_keys (
  id           BIGSERIAL PRIMARY KEY,
  team_id      BIGINT NOT NULL REFERENCES teams(id) ON DELETE RESTRICT,
  name         TEXT NOT NULL,
  key_prefix   TEXT NOT NULL UNIQUE,        -- sk-mini-abcd，可展示可检索
  key_hash     BYTEA NOT NULL UNIQUE,       -- sha256(完整 key)
  status       TEXT NOT NULL DEFAULT 'active',  -- active|revoked|expired
  expires_at   TIMESTAMPTZ,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  revoked_at   TIMESTAMPTZ
);
CREATE INDEX idx_api_keys_team ON api_keys (team_id);
```

> **决策**：key 是高熵随机串，用 `sha256` 而非 bcrypt/argon2——慢哈希是给低熵密码抗爆破的，此处无收益且会拖慢热路径。
> **决策**：不建 `users` 表。MVP 采用「key 属于 team」的单团队假设，写进 ADR-008。

### 5.2 模型与上游（4 张）

```sql
-- 逻辑模型名：**归属到 org**，解决跨租户盗用凭证
CREATE TABLE model_aliases (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
  alias      TEXT NOT NULL,                 -- chat-fast / chat-think
  description TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (org_id, alias)
);

CREATE TABLE provider_credentials (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
  provider      TEXT NOT NULL,              -- deepseek | backup | mock
  name          TEXT NOT NULL,
  base_url      TEXT NOT NULL,              -- 必须过 §13 SSRF 校验
  secret_cipher BYTEA NOT NULL,             -- AES-GCM
  secret_hint   TEXT NOT NULL,              -- 末四位，仅展示
  key_version   INT NOT NULL DEFAULT 1,
  status        TEXT NOT NULL DEFAULT 'active',
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (org_id, provider, name)
);

CREATE TABLE deployments (
  id              BIGSERIAL PRIMARY KEY,
  alias_id        BIGINT NOT NULL REFERENCES model_aliases(id) ON DELETE RESTRICT,
  credential_id   BIGINT NOT NULL REFERENCES provider_credentials(id) ON DELETE RESTRICT,
  upstream_model  TEXT NOT NULL,            -- deepseek-chat / deepseek-reasoner
  tier            TEXT NOT NULL DEFAULT 'standard',  -- fast|standard|reasoning，只允许同 tier 降级
  priority        INT NOT NULL DEFAULT 1,   -- 1 最优
  weight          INT NOT NULL DEFAULT 1 CHECK (weight > 0),
  status          TEXT NOT NULL DEFAULT 'active',
  cooldown_until  TIMESTAMPTZ,              -- 仅用于展示，真实状态在 Redis
  timeouts        JSONB NOT NULL DEFAULT
    '{"connect_ms":3000,"ttfb_ms":30000,"idle_ms":60000,"total_ms":600000}',
  max_concurrency INT NOT NULL DEFAULT 20,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (alias_id, credential_id, upstream_model)
);
CREATE INDEX idx_deployments_alias ON deployments (alias_id, priority);

-- 白名单：指向 alias_id（FK），不再存字符串
CREATE TABLE model_access (
  id         BIGSERIAL PRIMARY KEY,
  team_id    BIGINT NOT NULL REFERENCES teams(id) ON DELETE RESTRICT,
  alias_id   BIGINT NOT NULL REFERENCES model_aliases(id) ON DELETE RESTRICT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (team_id, alias_id)
);
```

> **应用层不变量（必须有测试）**：`deployments → credential` 的 `org_id` 必须等于 `deployments → alias` 的 `org_id`。SQL 无法表达，用 service 层校验 + 集成测试钉死。

### 5.3 计费（2 张）

```sql
CREATE TABLE price_versions (
  id                    BIGSERIAL PRIMARY KEY,
  provider              TEXT NOT NULL,
  upstream_model        TEXT NOT NULL,
  version               INT NOT NULL,
  currency              TEXT NOT NULL DEFAULT 'CNY',
  input_micros_per_1m   BIGINT NOT NULL,   -- 元/百万 token × 1e6
  cached_micros_per_1m  BIGINT NOT NULL,
  output_micros_per_1m  BIGINT NOT NULL,
  reasoning_micros_per_1m BIGINT,
  effective_from        TIMESTAMPTZ NOT NULL,
  is_active             BOOLEAN NOT NULL DEFAULT true,
  created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (provider, upstream_model, version)
);

-- 账本：一次请求一行，不可撤销
CREATE TABLE spend_logs (
  id               BIGSERIAL PRIMARY KEY,
  request_id       UUID NOT NULL UNIQUE,
  org_id           BIGINT NOT NULL,
  team_id          BIGINT NOT NULL,
  api_key_id       BIGINT NOT NULL,
  key_name         TEXT NOT NULL,                 -- 冗余，避免聚合 join
  alias            TEXT NOT NULL,
  deployment_id    BIGINT NOT NULL,
  provider         TEXT NOT NULL,
  upstream_model   TEXT NOT NULL,
  stream           BOOLEAN NOT NULL DEFAULT false,
  attempts         INT NOT NULL DEFAULT 1,
  input_tokens     BIGINT NOT NULL DEFAULT 0,
  cached_tokens    BIGINT NOT NULL DEFAULT 0,
  output_tokens    BIGINT NOT NULL DEFAULT 0,
  reasoning_tokens BIGINT NOT NULL DEFAULT 0,
  usage_semantics  JSONB NOT NULL DEFAULT '{}',   -- 归一化假设快照
  estimated        BOOLEAN NOT NULL DEFAULT false,
  incomplete       BOOLEAN NOT NULL DEFAULT false,
  price_version_id BIGINT REFERENCES price_versions(id),
  cost_micros      BIGINT NOT NULL DEFAULT 0,
  currency         TEXT NOT NULL DEFAULT 'CNY',
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_spend_team_time ON spend_logs (team_id, created_at DESC);
CREATE INDEX idx_spend_org_time  ON spend_logs (org_id, created_at DESC);
```

### 5.4 预算（1 张）

```sql
CREATE TABLE budgets (
  id            BIGSERIAL PRIMARY KEY,
  scope_type    TEXT NOT NULL,        -- org|team|key
  scope_id      BIGINT NOT NULL,
  period        TEXT NOT NULL,        -- daily|monthly|total
  limit_micros  BIGINT NOT NULL CHECK (limit_micros > 0),
  action        TEXT NOT NULL DEFAULT 'block',
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (scope_type, scope_id, period)
);
```

> **不建 `budget_counters` 表**。DB 里 `spend_logs` 是唯一真相，Redis 里是可重建的缓存（见 §7）。

---

## 6. 计费契约（本项目最核心的规则）

### 6.1 归一化不变量

```
cached_tokens    ⊆ input_tokens      （缓存命中是输入的子集）
reasoning_tokens ⊆ output_tokens     （思维链是输出的子集）
```

**这两个包含关系由 adapter 的 `normalize_usage()` 保证**，计费层不再做任何猜测。归一化时必须同时写入 `usage_semantics`：

```json
{"cache_subset_of_input": true, "reasoning_subset_of_output": true, "source": "upstream"}
```

若未来接入的厂商语义相反（并列而非包含），该字段为 `false`，计费公式切换。**历史账本因此永远可解释。**

### 6.2 计费公式

```
billable_input  = input_tokens  - cached_tokens
billable_output = output_tokens - reasoning_tokens

cost_micros = ceil(
      billable_input   * input_micros_per_1m    / 1_000_000
    + cached_tokens    * cached_micros_per_1m   / 1_000_000
    + billable_output  * output_micros_per_1m   / 1_000_000
    + reasoning_tokens * reasoning_micros_per_1m/ 1_000_000
)
```

- 用 Python `Decimal` 计算，最后 `ROUND_HALF_UP` 到整数微元。**同一输入永远同一输出**（可测）。
- `reasoning_micros_per_1m` 为 NULL 时按 `output` 价计。
- 价格缺失 → 记 `cost_micros=0` 并打 `pricing_missing` 指标告警（**不静默当免费**）。

### 6.3 单来源规则

一次请求的 token 只能来自一个来源：

| 来源 | 条件 | 标记 |
| --- | --- | --- |
| `upstream` | 上游返回了 usage | `estimated=false` |
| `estimated` | 上游未返回（流式中断、无 include_usage） | `estimated=true` |

**先到者写入，后到者丢弃**（防止断连后上游 usage 再到达造成双记）。

### 6.4 计费测试矩阵（必须全绿）

| 用例 | input | cached | output | reasoning | 期望 |
| --- | --- | --- | --- | --- | --- |
| 无缓存无推理 | 100 | 0 | 50 | 0 | 100·p_in + 50·p_out |
| 全缓存命中 | 100 | 100 | 50 | 0 | 100·p_cache + 50·p_out |
| 部分缓存 | 100 | 30 | 50 | 0 | 70·p_in + 30·p_cache + 50·p_out |
| 推理模型 | 100 | 0 | 80 | 30 | 100·p_in + 50·p_out + 30·p_reason |
| 推理无单价 | 100 | 0 | 80 | 30 | 100·p_in + 80·p_out（reasoning 按 output 价） |
| 价格缺失 | 100 | 0 | 50 | 0 | 0 + 告警指标 +1 |
| 零 token | 0 | 0 | 0 | 0 | 0 |

---

## 7. 预算一致性模型

### 7.1 角色划分

| 存储 | 角色 | 权限 |
| --- | --- | --- |
| `spend_logs`（PG） | **唯一真相** | 只追加，不修改；任何对账都从它重算 |
| Redis `budget:reserved:{scope}:{window}` | 防并发超支的闸门 | 带 TTL；丢失可重建 |
| Redis `budget:spent:{scope}:{window}` | 账本的高速缓存 | 可从 PG 重建 |

### 7.2 允许哪种不一致（显式声明）

| 场景 | 是否允许 | 理由 |
| --- | --- | --- |
| PG 丢账 | ❌ **绝不允许** | 收入记录丢失，无法恢复 |
| Redis `spent` 短暂偏高（多算） | ✅ 允许 | 结果偏保守，最多误拒几个请求 |
| Redis `spent` 短暂偏低（少算） | ✅ 允许 | 重建后收敛，窗口内可能小幅超支 |
| Redis `reserved` 泄漏 | ✅ 允许（有 TTL） | 会短暂误拒，不会超支 |

### 7.3 流程

```
reserve(scope, window, est_micros):
  Lua 原子执行：
    spent   = GET spent_key   or 0
    reserved= GET reserved_key or 0
    limit   = ARGV
    if spent + reserved + est > limit: return -1     → 429 budget_exceeded
    if INCRBY reserved_key est == est:  EXPIRE reserved_key TTL
    return ticket_id

settle(ticket, actual_micros):
  1) INSERT spend_logs（**先写不可撤销的账本**）
  2) Lua：reserved -= ticket.est ; spent += actual ; 清理过期
  3) 若第 2 步失败 → 只记日志与指标，靠重建收敛
```

**写入顺序固定为「先 DB 后 Redis」**：DB 失败 = 请求失败（不返回成功）；Redis 失败 = 只影响精度，不影响正确性。

### 7.4 重建（替代 v0.1 的"回写"）

- 触发：启动时、每 5 分钟、`POST /admin/reconcile` 时。
- 逻辑：`SELECT scope, SUM(cost_micros) FROM spend_logs WHERE created_at >= window_start GROUP BY scope` → `SET spent_key`（**幂等覆盖，不是增量累加**）。
- **这是与 v0.1 最本质的差别**：覆盖式重建可重复执行任意次都得到同一结果，增量回写不行。

### 7.5 关键参数

| 参数 | 值 | 说明 |
| --- | --- | --- |
| ticket TTL | **15 分钟** | 必须 > `total_ms`(10min) + 缓冲，避免结算前被释放 |
| 窗口边界 | UTC 00:00 / 月初 | 由**请求开始时间**决定，写入 ticket |
| Redis 不可用 | 降级查 DB（慢但正确）+ `budget_degraded=1` | **不 fail-open** |
| 重建并发 | 单实例持有 `SELECT ... FOR UPDATE` 或 Redis 分布式锁 | 防两个实例同时重建 |

---

## 8. 流式契约

### 8.1 状态机

```
CONNECTING ──上游200──> STREAMING ──上游[DONE]──> COMPLETED
    │                        │
    │上游错误                 ├─客户端断开──> CANCELLED  (cancel 上游, incomplete=true)
    └──> FAILED(可重试,       ├─上游错误────> ABORTED    (发 error event, incomplete=true)
         若未 yield)         └─idle超时────> ABORTED
```

### 8.2 断连检测（三重，缺一不可）

1. 每次循环前 `await request.is_disconnected()`（轮询，可能有延迟）
2. 捕获 `asyncio.CancelledError`（ASGI server 断连时会 cancel 任务）
3. 捕获 `BrokenPipeError` / `ClientDisconnect`（写 socket 失败）

任一触发 → `task.cancel()` 上游请求 → `await response.aclose()` → 按已接收 token 结算 → `incomplete=true`。

### 8.3 "已发送"的判定

**第一次 `yield` 任何数据给客户端之后，禁止重试。** 因为无法回滚已发出的内容。判定点在生成器内部，用一个 `sent_any: bool` 标记。

### 8.4 `stream_options` 处理

- 客户端未传 → 注入 `{"include_usage": true}`
- 客户端已传 → **深合并**，保留用户字段，仅补 `include_usage`
- 上游返回 400 且错误信息指向该字段 → **去掉该字段重发一次**。这是「参数修正重试」，与「故障重试」严格区分：不计入 `attempts` 的失败次数、不触发断路器。

### 8.5 计费来源

- 收到上游 usage 块 → `source=upstream`
- 在断连/结束时仍未收到 → tokenizer 累加估算 → `source=estimated`
- 两者不可混算（§6.3）

### 8.6 已知不可消除的偏差（写进 README）

取消 HTTP 请求**不保证**上游停止生成，上游可能仍计费。我方只能按已接收 token 记账。这是网关类系统的固有精度上限，不掩盖。

---

## 9. 路由与断路器

### 9.1 断路器三态（Redis 存储，DB 只存展示用 `cooldown_until`）

```
CLOSED ──连续失败≥阈值──> OPEN ──冷却到期──> HALF_OPEN
   ↑                                          │
   └────────── 试探成功 ──────────────────────┘
                    │试探失败
                    └──────> OPEN（冷却时间加倍，上限 300s）
```

| 状态 | 选路行为 |
| --- | --- |
| CLOSED | 正常参与加权随机 |
| OPEN | 不参与 |
| HALF_OPEN | 只允许 1 个请求通过，其余跳过 |

Redis key：`cb:{deployment_id}` → `{state, failures, opened_at, cooldown_ms}`。

### 9.2 多凭证故障切换的适用矩阵（面试必答）

| 故障类型 | 换 key 有效？ | 换厂商有效？ | 说明 |
| --- | --- | --- | --- |
| 单 key 被吊销 / 配错 | ✅ | — | 典型场景 |
| 上游域名/区域不可达 | ✅（若 base_url 不同） | ✅ | 典型场景 |
| **账号级限流（RPM/TPM 打满）** | ❌ | ✅ | 同账号 key 共享配额 |
| **账号余额耗尽** | ❌ | ✅ | 同账号共享余额 |
| 模型下线 / 下线通知 | ❌ | ✅ | 只能换厂商 |
| 上游 5xx 抖动 | ⚠️ 可能有效 | ✅ | 若同账号则未必 |

**结论**：只做"多 key"不足以支撑"容错"叙事，必须引入第二个厂商。这是 v0.2 相对 v0.1 的最大架构修正（审查项 E2）。

### 9.3 选路算法

```
candidates = deployments(alias) 排除 state=OPEN 且 status=active
按 priority 升序 → 取当前最优 priority 组
组内按 weight 加权随机
若该 deployment 并发已满(max_concurrency) → 跳过并试下一个
若整组不可用 → 降级到下一 priority 组，**但 tier 必须相同**
全部不可用 → 503 no_healthy_deployment
```

### 9.4 重试边界（定死）

| 情况 | 重试 | 降级 | 理由 |
| --- | --- | --- | --- |
| 连接失败 / DNS 失败 | ✅ ≤2 | ✅ | 无副作用 |
| 收到 429 | ❌ | ✅（读 `Retry-After` 设冷却） | 重试会加剧限流 |
| 上游 5xx 且**确认无输出** | ✅ ≤1 | ✅ | 无副作用 |
| 上游 4xx（400/401/403/404/422） | ❌ | ❌ | 请求本身有问题 |
| **TTFB 超时** | ❌ | ✅ | **重试可能双重计费** |
| 已 yield 给客户端 | ❌ | ❌ | 无法回滚 |

---

## 10. 鉴权与租户隔离

### 10.1 两级 key

| key | 存放 | 作用域 |
| --- | --- | --- |
| Master key | env `MINI_GW_MASTER_KEY`，不进 DB | 超管，可跨 org 访问 `/admin/*` |
| Virtual key | DB（hash）+ 缓存 | 单 team，仅数据面 |

### 10.2 Virtual key 两级缓存

```
请求 → 进程内 LRU（1万条，TTL 5s）
     → miss → Redis（TTL 30s）
     → miss → SELECT by key_hash
     → 回填两级
```

- **吊销主动失效**：`revoke` 时删 Redis key + 广播（单实例时代即删本地 LRU 对应项）。
- **最大吊销延迟 = 30 秒**，必须在 README 写清。这是安全与时延的显式取舍。

### 10.3 隔离铁律

1. `Principal` 由依赖注入产生，**业务代码禁止从请求体/query 取 `team_id`**。
2. 仓储层所有查询函数**必须**带 `team_id` 或 `org_id` 参数（类型签名强制）。
3. `/admin/*` 可传 `team_id`，但必须校验属于 master key 的 org 范围。
4. 越权测试：`tests/integration/test_tenant_isolation.py` 覆盖 6 条路径（读用量、读账本、调他人模型、跨 org alias、跨 org 凭证、跨团队 key）。

---

## 11. API 契约

### 11.1 数据面（虚拟 key）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/chat/completions` | 支持 `stream` |
| GET | `/v1/models` | OpenAI 格式，仅返回本 key 可见 alias |
| GET | `/health` `/ready` `/metrics` | 无需鉴权（内网） |

接受字段：`model / messages / stream / stream_options / temperature / top_p / max_tokens / stop / tools / user`。其余字段忽略并打 `unsupported_field` 指标。

### 11.2 管理面（master key）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/admin/usage?team_id&from&to&group_by=day\|model\|key` | 用量聚合 |
| GET | `/admin/costs/summary?org_id&from&to` | 成本汇总 |
| GET | `/admin/deployments/health` | 断路器状态（演示用） |
| POST | `/admin/reconcile` | 对账：重算账本，返回差异条数与金额 |

### 11.3 Header

| Header | 作用 |
| --- | --- |
| `Authorization` | virtual / master key |
| `X-Request-Id` | 客户端可指定，否则网关生成 UUIDv7 |
| 响应 `X-Mini-Request-Id` | 回带，便于报障 |

---

## 12. 错误码表

```json
{"error":{"message":"...","type":"invalid_request_error","code":"model_not_allowed","request_id":"..."}}
```

| HTTP | code | 场景 | 计费 |
| --- | --- | --- | --- |
| 400 | `invalid_request` | 字段缺失/类型错 | 否 |
| 401 | `invalid_api_key` / `key_revoked` / `key_expired` | 鉴权失败 | 否 |
| 403 | `model_not_allowed` | 无白名单 | 否 |
| 404 | `model_not_found` | alias 不存在 | 否 |
| 405 | `method_not_allowed` | — | 否 |
| 408 | `request_timeout` | 客户端侧超时（网关内部） | 否 |
| 413 | `payload_too_large` | 超 1MB | 否 |
| 415 | `unsupported_media_type` | 非 JSON | 否 |
| 422 | `validation_error` | Pydantic 失败 | 否 |
| 429 | `rate_limited` | 超 RPM | 否 |
| 429 | `budget_exceeded` | 预扣失败 | 否 |
| 429 | `upstream_rate_limited` | 上游 429 且无降级 | 否 |
| 500 | `internal_error` | 网关异常 | 否 |
| 502 | `upstream_error` | 上游非 2xx 且无降级 | 否（无输出时） |
| 503 | `no_healthy_deployment` | 全部断路器 OPEN | 否 |
| 504 | `upstream_timeout` | 超时 | 否（无输出时） |
| 499 | `client_disconnected` | 仅日志，不回包 | 按已产出 |

---

## 13. 安全

| 项 | 要求 |
| --- | --- |
| **SSRF（P0）** | `base_url` 只允许 https；解析后拒绝：私网段、环回、链路本地（含 `169.254.169.254`）、`.internal`；禁止跟随重定向；`seed` 脚本先白名单校验 |
| 请求体上限 | 1MB，超限 413 |
| 密钥 | AES-GCM 密文；日志只打 `secret_hint`；`.env` 不进 git；提交前 `detect-secrets` |
| 日志脱敏 | prompt 原文不入库不落日志，只存 `HMAC(salt, 归一化 messages)`；响应只记字节数 |
| 上游错误清洗 | 只透传 `error.message` 且截断 200 字符；不透传上游原始 body（可能回显 prompt） |
| 超时兜底 | 四类超时全部必填，禁止无限等待 |
| 依赖 | `uv lock` 固定版本 |

---

## 14. 可观测

- **日志**：JSON 单行，字段 `ts/level/request_id/team_id/alias/deployment_id/attempt/status/latency_ms/ttft_ms/error_code`。
- **指标**（`/metrics`）：`gateway_requests_total{code}`、`gateway_upstream_latency_ms`、`gateway_ttft_ms`、`gateway_overhead_ms`、`budget_degraded`、`breaker_state{deployment}`、`pricing_missing_total`、`spend_log_flush_failures`。
- **清理钩子**（shutdown 顺序，不可颠倒）：①flush 待写 spend_logs → ②取消后台任务 → ③关闭 httpx → ④关闭 Redis/PG 连接池。**漏 ① = 丢账。**

---

## 15. 性能验收（可复现条件）

### 15.1 主指标改法

| 指标 | 定义 | 为什么这么定 |
| --- | --- | --- |
| **网关相对开销** | `端到端 P95 − 直连 mock 的 P95` | 与硬件无关，可复现，能跨机器对比 |
| 绝对吞吐拐点 | k6 加压至错误率 >1% 时的 RPS | 必须与硬件一起报告 |
| 计费准确率 | 账本汇总 vs 独立重算的差异条数 | 目标 0 |
| 预算正确性 | 100 并发 / 预算 1000 → 实际消耗 ≤ 1000 | 目标必达 |
| 容错完备 | 8 类故障注入结果符合 §9.4 | 目标 8/8 |
| 可启动性 | `docker compose up` 到 `/ready` 200 | < 30s |

### 15.2 `docs/BENCH.md` 必填条件（缺一条则数字作废）

机器规格（CPU/内存/OS）· Python 版本 + 是否 uvloop · 单/多 worker · payload（messages 长度、max_tokens）· 流式与否 · **是否开启 DB 写入**（必须给两套数字）· Redis 往返次数 · mock 固有延迟分布 · k6 的 VU/duration/ramp · keep-alive 与否 · 是否 TLS。

### 15.3 关键性能预算

| 每请求开销 | 次数 |
| --- | --- |
| api_key 查询 | 缓存命中时 0，miss 时 1（目标命中率 >99%） |
| Redis 往返 | 限流 1 + 预算预扣 1 + 结算 1 + 断路器 1 = 4 |
| PG 写入 | spend_logs 1（**批量 flush：100 条或 200ms**） |

> 500 RPS 意味着 2000 Redis ops/s + 500 行/秒的 DB 写入。批量写是硬要求，逐条 insert 撑不住。

---

## 16. 待真实验证清单（UNVERIFIED，禁止当作已知事实）

| # | 待验证 | 影响 | Plan B |
| --- | --- | --- | --- |
| V1 | `stream_options.include_usage` 是否支持、usage 在第几块 | 流式计费精度 | 估算 + `estimated=true` |
| V2 | `prompt_cache_hit_tokens` 是否为 `prompt_tokens` 子集 | **是否重复计费** | 若并列则公式改相加 |
| V3 | `reasoning_tokens` 是否为 `completion_tokens` 子集 | 同上 | 同上 |
| V4 | `delta.reasoning_content` 结构与时机 | 透传策略 | 仅透传 `content` |
| V5 | 余额不足/限流的 HTTP 码与错误体 | 错误映射 | 未知码归 `upstream_error` |
| V6 | 是否返回 `Retry-After` | 冷却自适应 | 固定指数退避 1→2→4s，上限 60s |
| V7 | 取消后上游是否继续计费 | 取消是否值得 | 按保守假设计费 |
| V8 | 实际 TTFT 与最大上下文 | 超时默认值 | 30s/60s 保守设 |

**产出要求**：M0 用真实 key 各打一次，原始响应存 `docs/fixtures/deepseek/*.json`，逐条标注结论。**冲突以实现为准并回改本 SPEC。**

---

## 17. 里程碑与验收单

### M0 探路（0.5 天）
- [ ] V1–V8 全部有结论，fixtures 落盘
- [ ] 确认第二个厂商选型与接入方式
- [ ] 回改 SPEC 中与实测不符的部分

### M1 骨架与直连（1.5 天）
- [ ] `docker compose up` 起 gateway + pg + redis + seed
- [ ] 10 张表迁移通过，seed 生成 1 org / 2 team / 3 key / 3 alias / 6 deployment / 价格
- [ ] `deepseek` + `backup` + `mock` 三 adapter 非流式打通
- [ ] SSRF 校验单测通过

### M2 流式与计费（2 天）
- [ ] SSE 中继跑通，TTFT 记录
- [ ] 三重断连检测各自有测试（mock 模拟）
- [ ] `normalize_usage` + `usage_semantics` 落库
- [ ] §6.4 计费矩阵 7 个用例全绿
- [ ] 单请求单行 `spend_logs`（唯一键生效）

### M3 预算与限流（1.5 天）
- [ ] Lua 预扣/settle 通过
- [ ] 100 并发 / 预算 1000 → 不超支
- [ ] Redis flush 后重建收敛（测试：清理 Redis → 重建 → 金额一致）
- [ ] 固定窗口限流 + 并发上限生效
- [ ] Redis 不可用降级路径有测试

### M4 路由与容错（1.5 天）
- [ ] 断路器三态状态机测试（closed→open→half_open→closed）
- [ ] 同 tier 降级；跨 tier 拒绝降级
- [ ] 跨厂商降级 demo：deepseek 故障 → backup 接管
- [ ] 8 类故障注入矩阵 8/8

### M5 证据化（1 天）
- [ ] `scripts/bench/` + `docs/BENCH.md`（含两套 DB 写入数字）
- [ ] `scripts/reconcile.py`：对账差异 0
- [ ] `docs/ARCH.md` + 8 条 ADR
- [ ] README：一条命令起服务、无真实 key 也能 demo
- [ ] 全量测试绿 + 覆盖率报告

**合计：8 个工作日 + 2 天缓冲 = 10 个工作日。**

---

## 18. ADR 清单（M5 交付，每条 1 页）

| ADR | 主题 | 一句话结论 |
| --- | --- | --- |
| 001 | 不上 Postgres RLS | 连接池+async 事务上下文易错，改用仓储层强制 + 越权测试 |
| 002 | 账本为唯一真相 | Redis 只做加速，回写改为幂等重建 |
| 003 | 金额用整数微元 | 消除浮点误差，使"对账误差 0"成为可证命题 |
| 004 | 流式不做幂等 | 流式本质不可幂等，让调用方负责重试 |
| 005 | 限流先固定窗口 | 接受边界突刺，换取实现简单；滑动窗口列 P1 |
| 006 | 先不做表分区 | 数据量未到，迁移成本高于收益 |
| 007 | 引入第二厂商 | 单厂商无法演示跨厂商容错，架构上必须 |
| 008 | 单团队假设 | MVP 不建 users 表，多团队成员关系列 P2 |

---

## 19. 待你确认（评审本 SPEC 时回答）

| # | 问题 | 建议 |
| --- | --- | --- |
| Q1 | 第二个真实厂商用哪家 | 硅基流动（注册即用、有免费额度、OpenAI 兼容） |
| Q2 | 接受 MVP 砍掉幂等吗 | 接受，README 声明"重试由调用方负责" |
| Q3 | `reasoning_content` 透传策略 | 透传 + 标注非标准扩展 |
| Q4 | 性能主指标用「相对开销」 | 是；绝对吞吐随硬件报告 |
| Q5 | 时间按 1 周还是 2 周 | 按 2 周排（含 M5、P1 可选） |

---

*本 SPEC 是 v0.2 开发依据。实现与 SPEC 冲突时，先改 SPEC 再改代码；实测推翻假设时，回改 SPEC 并记录在 ADR。*
