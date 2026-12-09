# Mini LLM Gateway — 设计 SPEC（v0.1）

> 状态：**待评审**。评审通过后才进入 M1 实施，评审前不写业务代码。
>
> | 项 | 决定 |
> | --- | --- |
> | 项目目标 | 求职作品集 / 面试可讲（后端岗） |
> | 技术栈 | Python 3.12 + FastAPI + Postgres + Redis |
> | 交付范围 | 纯网关内核，无管理 UI，无 K8s，无 Rust |
> | 上游 | DeepSeek（3 个 key）+ 本地 mock provider |
> | 代码位置 | `D:\agent\mini-llm-gateway` |

---

## 0. 一页速览（先看这个）

**它是什么**：一个 HTTP 服务。业务方拿到一个 `sk-mini-xxxx` 的 key，把代码里原本指向 OpenAI 的 `base_url` 改成我的地址，其余一行不改就能跑。

```python
from openai import OpenAI

client = OpenAI(api_key="sk-mini-abc123", base_url="http://localhost:8080/v1")
resp = client.chat.completions.create(
    model="chat-fast",  # 逻辑模型名，不是厂商模型名
    messages=[{"role": "user", "content": "你好"}],
    stream=True,
)
```

**它在背后做了 6 件事**（这也是整个项目要证明的 6 个能力）：

| # | 能力 | 一句话说明 |
| --- | --- | --- |
| 1 | 统一接入 | 把 `chat-fast` 这种逻辑名翻译成 DeepSeek 的真实模型名，请求/响应/错误全部归一成 OpenAI 格式 |
| 2 | 多租户鉴权 | 虚拟 key → 团队 → 可访问哪些模型，越权一律 403 |
| 3 | 路由与容错 | 一个逻辑模型挂多个上游凭证，主挂了自动切备，失败按规则重试与冷却 |
| 4 | 流式透传 | SSE 边收边转，记录首字延迟（TTFT），客户端中途断开能正确收尾 |
| 5 | 成本账本 | 按 token 单价算出每次请求的钱，落库可查、可对账，误差为 0 |
| 6 | 预算与限流 | 团队/Key 级预算和 RPM 限流，原子扣减，并发下不超支 |

**一句话差异化**（面试时讲这句）：

> LiteLLM 的网关主文件有 2.4 万行、数据表 124 张，功能全但难维护。我做的 mini 版只保留 6 个核心机制，但每一个都做到「可单测、可故障注入、可对账」，用 15 张表把多租户、计费、预算讲清楚。

---

## 1. 边界：做什么，不做什么

### 1.1 做（第一版范围）

- OpenAI 兼容的 `POST /v1/chat/completions`（流式 + 非流式）
- `GET /v1/models`（返回当前 key 可见的逻辑模型）
- 两个 provider 实现：`deepseek`（真实）+ `mock`（本地可注入故障）
- 虚拟 Key / 团队 / 模型访问白名单
- 路由：优先级分组 + 组内加权 + key 级冷却 + 失败降级
- 计费：四类 token（输入/缓存命中/输出/推理）+ 价格版本 + 账本
- 预算：日/月/总额，预扣 → 结算 → 退还
- 限流：Key 级 RPM + 并发上限
- 管理 API：团队/Key/凭证/模型/价格/用量查询/对账
- 可观测：request_id 贯穿、结构化日志、Prometheus 指标

### 1.2 明确不做（并写进 README 说明理由）

| 不做 | 理由 |
| --- | --- |
| 接入 100+ 家厂商 | 多数是同一套 OpenAI 协议，接再多不增加架构价值 |
| `/v1/embeddings`、图像、音频、Batch | DeepSeek 不提供 embedding；不为凑端点而做假适配 |
| 第三方护栏（60+ 厂商） | 与"网关内核"无关，属于集成工作量 |
| MCP / A2A / Agent Harness | 是另一条产品线，会稀释主线 |
| 管理 UI | 纯 API + curl 已能演示；UI 是时间黑洞 |
| K8s / Helm / Terraform | 本地 `docker compose up` 足够证明可交付 |
| Rust 核心 | 先把 Python 的性能数字测出来，再决定要不要迁移 |

### 1.3 演进信号（写进 README，体现判断力）

| 信号 | 才做的事 |
| --- | --- |
| 压测出网关自身开销 P95 > 30ms，且瓶颈在 Python 序列化/路由 | 考虑把热路径下沉（Rust/Go） |
| 需要对接第 2 套非 OpenAI 协议（Gemini/Claude） | 再加一个 adapter，验证抽象成立 |
| 单实例 DB 写入成为瓶颈 | spend_log 改批量写 + 表分区 |
| 有人真的要用 | 才补 UI 和部署编排 |

---

## 2. 技术栈与工程约束

| 层 | 选型 | 说明 |
| --- | --- | --- |
| 语言 | Python 3.12 | 与 LiteLLM 同栈，LLM 生态最顺 |
| Web | FastAPI + Uvicorn | 原生支持 async + SSE |
| 校验 | Pydantic v2 / pydantic-settings | 请求体与配置 |
| DB | PostgreSQL 16 + SQLAlchemy 2.0（async）+ Alembic | 账本要事务 |
| 缓存/计数 | Redis 7（Lua 脚本） | 预算预扣、限流、幂等锁 |
| HTTP 客户端 | httpx（AsyncClient，连接池复用） | 上游调用、手动控制超时 |
| 测试 | pytest + pytest-asyncio + httpx.ASGITransport；压测 k6 或 locust | 单测不打真实 API |
| 质量 | ruff（lint+format）、mypy（strict 关键模块）、pytest-cov | CI 必过 |
| 部署 | Docker Compose（gateway + postgres + redis） | `make up` 一条命令 |
| 密钥 | `cryptography` AES-GCM 加密存 DB，主密钥来自 env | 预留 KMS 接口 |

---

## 3. 目录结构与分层

分层是为了「每层能单独测」，不是为了好看。

```
mini-llm-gateway/
├─ app/
│  ├─ main.py                # FastAPI 装配、生命周期、中间件注册
│  ├─ api/
│  │  ├─ chat.py             # POST /v1/chat/completions
│  │  ├─ models.py           # GET /v1/models
│  │  └─ admin/              # 管理面（teams/keys/models/prices/usage/reconcile）
│  ├─ auth/
│  │  ├─ virtual_key.py      # key 校验 → Principal
│  │  ├─ scope.py            # 租户作用域依赖（强制隔离）
│  │  └─ master.py           # 管理面 master key
│  ├─ routing/
│  │  ├─ resolver.py         # alias → 候选 deployment
│  │  ├─ selector.py         # 优先级 + 加权 + 健康过滤
│  │  ├─ retry.py            # 重试/降级状态机
│  │  └─ cooldown.py         # key/模型级冷却（Redis）
│  ├─ providers/
│  │  ├─ base.py             # ProviderAdapter 协议（唯一抽象）
│  │  ├─ registry.py         # 名字 → 实现
│  │  ├─ deepseek.py         # 真实上游
│  │  └─ mock.py             # 可注入故障的假上游
│  ├─ usage/
│  │  ├─ normalize.py        # 各厂商 usage → 统一 Usage 结构
│  │  ├─ pricing.py          # 价格版本 → 金额
│  │  └─ ledger.py           # 账本写入（异步批量）
│  ├─ quota/
│  │  ├─ budget.py           # 预扣 / 结算 / 退还
│  │  └─ ratelimit.py        # RPM / 并发
│  ├─ stream/
│  │  ├─ sse.py              # SSE 解析与再输出
│  │  └─ relay.py            # 流式中继 + 断连处理 + 部分计费
│  ├─ obs/
│  │  ├─ context.py          # request_id
│  │  ├─ logging.py          # JSON 日志 + 脱敏
│  │  └─ metrics.py          # Prometheus
│  ├─ store/
│  │  ├─ models.py           # SQLAlchemy ORM
│  │  └─ repos/              # 仓储层（唯一访问 DB 的地方）
│  └─ errors.py              # 错误码表 + 上游错误映射
├─ migrations/               # Alembic
├─ tests/
│  ├─ unit/                  # 纯逻辑：定价、路由决策、SSE 解析、错误映射
│  ├─ integration/           # API + 真 Postgres/Redis
│  ├─ concurrency/           # 预算超支、并发限流
│  ├─ fault/                 # 8 类故障注入矩阵
│  └─ live/                  # pytest -m live，打真实 DeepSeek（默认跳过）
├─ scripts/                  # seed.py、reconcile.py、loadtest.js
├─ docker-compose.yml
├─ Makefile
└─ docs/
   ├─ SPEC.md                # 本文件
   ├─ ARCH.md                # 架构图与决策记录（ADR）
   └─ fixtures/              # 抓包存证（DeepSeek 真实响应样本）
```

**分层铁律**：`api` 只做参数校验与响应；业务逻辑在 `routing/usage/quota`；**只有 `store/` 能碰 DB**。违反即 review 打回。

---

## 4. 请求生命周期

```
1. 中间件：生成 request_id、读 body、限流前置检查、并发计数 +1
2. 鉴权：Authorization: Bearer sk-mini-xxx
        → sha256 查 api_keys → 校验状态/过期 → 得到 Principal(org, team, key)
3. 校验：模型别名在该 team 的白名单里？不在 → 403 model_not_allowed
4. 预算：估算上限成本 → Redis 预扣
        不足 → 429 budget_exceeded（此时还没打上游，一分钱不花）
5. 路由：alias → 候选 deployments（排除冷却中）
        → 按 priority 分组，组内按 weight 加权随机 → 选中一个
6. 调用：adapter.build_request() → httpx 打上游
        - 非流式：拿完整响应
        - 流式：SSE 边收边转发，记录 TTFT
7. 归一：usage 转统一结构（缺失则估算并标记 estimated）
8. 结算：按价格版本算金额 → 预扣差额退还 → 写 spend_logs + request_logs
9. 收尾：并发计数 -1、指标上报、日志输出
```

失败路径单独定义（见 §8.2），原则：**只有"上游还没产出任何 token"的失败才允许重试**。

---

## 5. 数据模型（15 张表）

每张表都要能回答「为什么存在」。金额统一 `NUMERIC(18,8)`，时间统一 `TIMESTAMPTZ`（UTC）。

### 5.1 租户与身份（4 张）

```sql
CREATE TABLE organizations (
  id          BIGSERIAL PRIMARY KEY,
  name        TEXT NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE teams (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL REFERENCES organizations(id),
  name        TEXT NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (org_id, name)
);

CREATE TABLE users (
  id          BIGSERIAL PRIMARY KEY,
  team_id     BIGINT NOT NULL REFERENCES teams(id),
  email       TEXT NOT NULL UNIQUE,
  role        TEXT NOT NULL DEFAULT 'member',   -- owner | admin | member
  status      TEXT NOT NULL DEFAULT 'active',
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 虚拟 key：企业只存 hash，永不存明文
CREATE TABLE api_keys (
  id            BIGSERIAL PRIMARY KEY,
  team_id       BIGINT NOT NULL REFERENCES teams(id),
  user_id       BIGINT REFERENCES users(id),
  name          TEXT NOT NULL,
  key_prefix    TEXT NOT NULL UNIQUE,      -- sk-mini-abcd（可检索、可展示）
  key_hash      BYTEA NOT NULL UNIQUE,     -- sha256(完整 key)
  status        TEXT NOT NULL DEFAULT 'active',  -- active | revoked | expired
  expires_at    TIMESTAMPTZ,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_used_at  TIMESTAMPTZ,
  revoked_at    TIMESTAMPTZ
);
CREATE INDEX idx_api_keys_team ON api_keys (team_id);
```

> **设计点**：key 是高熵随机串（32 字节），用 `sha256` 即可，不需要 bcrypt/argon2——后者的慢哈希是给低熵密码用的。这条要能讲出来。

### 5.2 模型与上游（4 张）

```sql
-- 逻辑模型名：业务方看到的名字
CREATE TABLE model_aliases (
  id          BIGSERIAL PRIMARY KEY,
  alias       TEXT NOT NULL UNIQUE,        -- chat-fast / chat-think
  description TEXT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 上游凭证（provider key 密文）
CREATE TABLE provider_credentials (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL REFERENCES organizations(id),
  provider      TEXT NOT NULL,             -- deepseek | mock
  name          TEXT NOT NULL,
  base_url      TEXT NOT NULL,
  secret_cipher BYTEA NOT NULL,            -- AES-GCM 密文
  secret_hint   TEXT NOT NULL,             -- 末四位，日志/UI 展示用
  key_version   INT NOT NULL DEFAULT 1,
  status        TEXT NOT NULL DEFAULT 'active',
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (org_id, provider, name)
);

-- 一个逻辑模型 → 多个物理部署（各自绑一个凭证）
CREATE TABLE deployments (
  id              BIGSERIAL PRIMARY KEY,
  alias_id        BIGINT NOT NULL REFERENCES model_aliases(id),
  credential_id   BIGINT NOT NULL REFERENCES provider_credentials(id),
  upstream_model  TEXT NOT NULL,           -- deepseek-chat / deepseek-reasoner
  priority        INT NOT NULL DEFAULT 1,  -- 1 最优，失败降级到 2
  weight          INT NOT NULL DEFAULT 1,  -- 同优先级内加权
  status          TEXT NOT NULL DEFAULT 'active',
  cooldown_until  TIMESTAMPTZ,
  timeouts        JSONB NOT NULL DEFAULT
                  '{"connect_ms":3000,"ttfb_ms":30000,"idle_ms":60000,"total_ms":600000}',
  max_concurrency INT,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (alias_id, credential_id, upstream_model)
);
CREATE INDEX idx_deployments_alias ON deployments (alias_id, priority);

-- 团队可见哪些逻辑模型
CREATE TABLE model_access (
  id          BIGSERIAL PRIMARY KEY,
  team_id     BIGINT NOT NULL REFERENCES teams(id),
  alias       TEXT NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (team_id, alias)
);
```

### 5.3 计费（2 张）

```sql
-- 价格表按版本存，改价不篡改历史账单
CREATE TABLE price_versions (
  id                  BIGSERIAL PRIMARY KEY,
  provider            TEXT NOT NULL,
  upstream_model      TEXT NOT NULL,
  version             INT NOT NULL,
  currency            TEXT NOT NULL DEFAULT 'CNY',
  input_per_1m        NUMERIC(12,4) NOT NULL,
  cached_input_per_1m NUMERIC(12,4) NOT NULL,   -- 缓存命中价（DeepSeek 有）
  output_per_1m       NUMERIC(12,4) NOT NULL,
  reasoning_per_1m    NUMERIC(12,4),            -- 推理模型
  effective_from      TIMESTAMPTZ NOT NULL,
  is_active           BOOLEAN NOT NULL DEFAULT true,
  created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (provider, upstream_model, version)
);

-- 账本：一行 = 一次请求（未来按月分区）
CREATE TABLE spend_logs (
  id               BIGSERIAL PRIMARY KEY,
  request_id       UUID NOT NULL,
  org_id           BIGINT NOT NULL,
  team_id          BIGINT NOT NULL,
  api_key_id       BIGINT NOT NULL,
  alias            TEXT NOT NULL,
  deployment_id    BIGINT NOT NULL,
  provider         TEXT NOT NULL,
  upstream_model   TEXT NOT NULL,
  input_tokens     INT NOT NULL DEFAULT 0,
  cached_tokens    INT NOT NULL DEFAULT 0,
  output_tokens    INT NOT NULL DEFAULT 0,
  reasoning_tokens INT NOT NULL DEFAULT 0,
  estimated        BOOLEAN NOT NULL DEFAULT false,  -- true = 上游没给 usage，自己算的
  incomplete       BOOLEAN NOT NULL DEFAULT false,  -- true = 流式被中断
  price_version_id BIGINT REFERENCES price_versions(id),
  cost             NUMERIC(18,8) NOT NULL DEFAULT 0,
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_spend_team_time ON spend_logs (team_id, created_at DESC);
CREATE INDEX idx_spend_request   ON spend_logs (request_id);
```

### 5.4 预算与限流（2 张）

```sql
CREATE TABLE budgets (
  id           BIGSERIAL PRIMARY KEY,
  scope_type   TEXT NOT NULL,      -- org | team | key
  scope_id     BIGINT NOT NULL,
  period       TEXT NOT NULL,      -- daily | monthly | total
  limit_amount NUMERIC(18,8) NOT NULL,
  action       TEXT NOT NULL DEFAULT 'block',  -- block | alert
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (scope_type, scope_id, period)
);

-- DB 是账本真相，Redis 是快路径；定期回写用于崩溃恢复与对账
CREATE TABLE budget_counters (
  scope_type   TEXT NOT NULL,
  scope_id     BIGINT NOT NULL,
  window_start TIMESTAMPTZ NOT NULL,
  spent        NUMERIC(18,8) NOT NULL DEFAULT 0,
  reserved     NUMERIC(18,8) NOT NULL DEFAULT 0,
  updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (scope_type, scope_id, window_start)
);
```

### 5.5 可观测与幂等（3 张）

```sql
-- 访问日志：不含 prompt 原文，只存哈希
CREATE TABLE request_logs (
  id                BIGSERIAL PRIMARY KEY,
  request_id        UUID NOT NULL,
  team_id           BIGINT NOT NULL,
  api_key_id        BIGINT NOT NULL,
  endpoint          TEXT NOT NULL,
  alias             TEXT,
  stream            BOOLEAN NOT NULL DEFAULT false,
  http_status       INT,
  error_code        TEXT,
  upstream_attempts INT NOT NULL DEFAULT 0,
  latency_ms        INT,
  ttft_ms           INT,
  prompt_hash       TEXT,      -- sha256(归一化后的 messages)
  client_ip         INET,
  user_agent        TEXT,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_reqlog_team_time ON request_logs (team_id, created_at DESC);
CREATE INDEX idx_reqlog_error     ON request_logs (error_code, created_at DESC);

CREATE TABLE idempotency_keys (
  api_key_id        BIGINT NOT NULL,
  idempotency_key   TEXT NOT NULL,
  request_hash      TEXT NOT NULL,      -- 同 key 不同 body → 409
  status            TEXT NOT NULL,      -- in_flight | completed | failed
  response_snapshot JSONB,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at        TIMESTAMPTZ NOT NULL,
  PRIMARY KEY (api_key_id, idempotency_key)
);

CREATE TABLE audit_logs (
  id         BIGSERIAL PRIMARY KEY,
  actor      TEXT NOT NULL,          -- master | user:xxx
  action     TEXT NOT NULL,          -- key.create / budget.update ...
  target     TEXT NOT NULL,
  detail     JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

---

## 6. API 契约

### 6.1 对外（OpenAI 兼容，鉴权：虚拟 key）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/chat/completions` | 主接口，支持 `stream: true` |
| GET | `/v1/models` | 返回当前 key 可见的逻辑模型列表 |
| GET | `/health` | 存活 |
| GET | `/ready` | 就绪（DB/Redis 可用） |
| GET | `/metrics` | Prometheus 指标 |

请求体只接受 OpenAI 字段子集：`model / messages / stream / stream_options / temperature / top_p / max_tokens / stop / tools / user`。其余字段**显式忽略并打日志**（不静默丢弃，方便排查）。

### 6.2 管理面（鉴权：`Authorization: Bearer $MINI_GW_MASTER_KEY`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST/GET | `/admin/teams` | 建/列团队 |
| POST | `/admin/keys` | 发 key，**明文只在响应里返回一次** |
| POST | `/admin/keys/{id}/revoke` | 吊销 |
| POST/GET | `/admin/credentials` | 上游凭证（响应只回 `secret_hint`） |
| POST/GET | `/admin/aliases`、`/admin/deployments` | 逻辑模型与部署 |
| POST/GET | `/admin/prices` | 价格版本 |
| POST/PATCH | `/admin/budgets` | 预算 |
| GET | `/admin/usage?team_id&from&to&group_by=day\|model\|key` | 用量聚合 |
| GET | `/admin/logs/{request_id}` | 单请求全链路（账本 + 访问日志） |
| POST | `/admin/reconcile` | **对账**：重算历史账本，返回误差条数 |

### 6.3 关键 Header

| Header | 作用 |
| --- | --- |
| `Authorization` | 虚拟 key / master key |
| `Idempotency-Key` | 非流式请求幂等（24h TTL） |
| `X-Request-Id` | 客户端可指定，不指定则网关生成 |
| 响应 `X-Mini-Request-Id` | 回带 request_id，便于用户报障 |

---

## 7. 错误码表

统一响应体（与 OpenAI 兼容）：

```json
{"error": {"message": "...", "type": "invalid_request_error", "code": "model_not_allowed", "request_id": "..."}}
```

| HTTP | code | 触发场景 | 是否计费 |
| --- | --- | --- | --- |
| 400 | `invalid_request` | body 缺字段/类型错 | 否 |
| 400 | `invalid_json` | 无法解析 JSON | 否 |
| 401 | `invalid_api_key` | key 不存在 / 格式错 | 否 |
| 401 | `key_revoked` | key 已吊销 | 否 |
| 401 | `key_expired` | key 过期 | 否 |
| 403 | `model_not_allowed` | 该 team 无此模型权限 | 否 |
| 404 | `model_not_found` | alias 不存在 | 否 |
| 409 | `idempotency_conflict` | 同 key 不同 body | 否 |
| 422 | `validation_error` | Pydantic 校验失败 | 否 |
| 429 | `rate_limited` | 超 RPM / 并发 | 否 |
| 429 | `budget_exceeded` | 预算不足（预扣失败） | 否 |
| 429 | `upstream_rate_limited` | 上游 429，且无可用降级 | 否（无产出） |
| 500 | `internal_error` | 网关自身异常 | 否 |
| 502 | `upstream_error` | 上游返回非 2xx 且无法降级 | 否（无产出时） |
| 503 | `no_healthy_deployment` | 全部 deployment 冷却中 | 否 |
| 504 | `upstream_timeout` | 超时 | 否（无产出时） |
| 499 | `client_disconnected` | 客户端中断（**只记日志，不回包**） | 按已产出部分计 |

---

## 8. 六个核心机制的设计

### 8.1 鉴权与租户隔离

- **两级**：master key（env，仅管理面）vs 虚拟 key（DB，仅数据面）。
- **Principal 注入**：`Depends(get_principal)` 产出 `org_id/team_id/key_id`，**所有查询必须从 Principal 取作用域**，禁止从请求参数取 `team_id`。管理面查询允许传 `team_id`，但必须与 master key 的 org 匹配。
- **越权测试**：专门的 `tests/integration/test_tenant_isolation.py`，A 团队 key 访问 B 团队账单必须 403/404。

### 8.2 路由与容错状态机

```
选候选（排除 cooldown_until > now 的 deployment）
  → 按 priority 升序分组
  → 取当前最优组，按 weight 加权随机选一个
  → 调用
      ├ 成功 → 返回
      ├ 上游 4xx（请求本身有问题）→ 直接透传，不重试、不降级
      ├ 上游 429 → 该 credential 冷却 latency-aware（读 Retry-After，兜底指数退避）
      │            若还有更高 priority 组 → 降级重试；否则 429
      ├ 上游 5xx / 连接错 / 超时（且尚未产出 token）→ 同组换一个，最多 N 次
      └ 已产出 token 后出错 → 不重试，按已产出结算，流式给客户端一个 error 事件
```

**冷却粒度很关键**：区分「这个 key 被限流」(credential 级) 和「这个模型整体不可用」(alias 级)，否则一个坏 key 会拖垮所有模型。

### 8.3 流式（最容易翻车的地方）

| 问题 | 处理 |
| --- | --- |
| chunk 边界切在 JSON 中间 | 按 `\n\n` 缓冲，逐事件解析，未完成的行留到下一块 |
| 上游 usage 只在最后一块返回 | 强制注入 `stream_options.include_usage=true`；若上游不支持则估算并标 `estimated` |
| 首字延迟 TTFT | 记录第一个 delta 到达时间，写入 `request_logs.ttft_ms` |
| 客户端断开 | `await request.is_disconnected()` 或发送异常 → **主动 cancel 上游请求** → 按已产出 token 结算 → `incomplete=true` |
| 上游中途报错 | 不再补发数据，发一个 OpenAI 格式的 error event 后结束 |
| 心跳/超时 | idle 超时（60s 无 chunk）视为失败 |

### 8.4 计费口径（写死，不许含糊）

1. **优选上游 usage**：DeepSeek 返回的 `prompt_tokens / completion_tokens / prompt_cache_hit_tokens / completion_tokens_details.reasoning_tokens` 直接映射。
2. **缺失则估算**：用 tokenizer 估算，`estimated=true`，账本里永远能区分精确与估算。
3. **价格快照**：账本行存 `price_version_id`，改价不影响历史。
4. **失败请求**：无产出不计费但记访问日志；流式已产出部分照计。
5. **对账**：`POST /admin/reconcile` 用 `spend_logs × price_versions` 重算，误差必须为 0。

### 8.5 预算：为什么必须原子

朴素实现（先查再扣）在并发下必超支：

```python
if spent + estimate > limit:  # 先查
    reject()
await call_upstream()  # 这中间别的请求也通过了检查
await add_spend(actual)  # 再扣
```

正确做法（Redis Lua 单脚本原子完成「读+比较+预扣」）：

```
reserve(scope, window, amount):
  1) 当前 reserved + 新 amount <= limit ?  是则 reserved += amount，返回 ticket
  2) 否则返回 false → 429 budget_exceeded
settle(ticket, actual):
  reserved -= ticket.amount; spent += actual; 差额自然退还
```

兜底：预扣 ticket 带 TTL（如 10 分钟），进程崩溃后自动释放，避免"永久预扣把配额锁死"。**这条是面试高频追问点。**

### 8.6 幂等

- 仅非流式支持；`Idempotency-Key` + `api_key_id` 唯一约束。
- 首次请求写 `in_flight` → 完成写 `completed + 响应快照` → 重复请求直接回放快照。
- 同 key 但 body 哈希不同 → 409 `idempotency_conflict`。
- 24h TTL，由定时任务清理。

---

## 9. DeepSeek 适配要点

| 项 | 值 / 处理 |
| --- | --- |
| Base URL | `https://api.deepseek.com`（OpenAI 兼容路径 `/v1`） |
| 模型 | `deepseek-chat`（通用）、`deepseek-reasoner`（推理） |
| 逻辑别名 | `chat-fast` → `deepseek-chat`；`chat-think` → `deepseek-reasoner` |
| 缓存计费 | `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens` → 映射到 `cached_input` 计价维度 |
| 推理 token | `completion_tokens_details.reasoning_tokens` → 单独计价维度 |
| 思维链字段 | 流式 `delta.reasoning_content`（非 OpenAI 标准字段） |

**待实测清单（M1 第一件事，用真实 key 打一遍，原始响应存 `docs/fixtures/`）**：

| # | 要验证什么 | 影响哪个设计 |
| --- | --- | --- |
| 1 | 流式是否支持 `stream_options.include_usage`，usage 出现在哪一块 | §8.3 / §8.4 是否要估算 |
| 2 | `reasoning_content` 在流式和响应里的确切结构 | 是否作为非标准字段透传 |
| 3 | 余额不足 / 限流的错误体长什么样、HTTP 码是多少 | §7 映射表 |
| 4 | 上游是否返回 `Retry-After` | §8.2 冷却策略 |
| 5 | 首字节延迟与最大上下文的实际值 | 超时默认值是否合理 |

> `reasoning_content` 的处理待你定（见 §12 的 Q2）。

---

## 10. 工程规范

| 主题 | 规范 |
| --- | --- |
| 密钥 | provider key 只存 AES-GCM 密文；日志只打 `secret_hint`；`.env` 不入库；提交前 `detect-secrets` |
| 日志脱敏 | prompt 原文一律不入库不入日志，只存 `prompt_hash`；响应只记长度 |
| 测试分层 | 单测 100% 打 mock；集成测用真 Postgres/Redis；`pytest -m live` 打真实上游（默认跳过，CI 不配 key） |
| 压测 | 全部打 mock provider，绝不用真 key 压 |
| 迁移 | 一个 Alembic 版本一个语义变更；`make db-reset` 可重建 |
| 提交 | Conventional Commits；每个里程碑一个 tag |
| CI | ruff + mypy + unit + integration（service container），全绿才可合并 |

---

## 11. 里程碑与验收单

### M1 透传骨架（约 2-3 天）

- [ ] `docker compose up` 能起 gateway + postgres + redis
- [ ] `POST /v1/chat/completions` 非流式跑通（走 mock provider）
- [ ] 流式 SSE 跑通，curl 能看到逐块输出
- [ ] request_id 贯穿日志，能按 id 捞到全链路
- [ ] DeepSeek 真实 smoke 通过（`pytest -m live`）
- [ ] 待实测清单 5 条全部有结论并存证

### M2 路由与容错（约 3-4 天）

- [ ] 同一 alias 挂 2 个 credential，主失败自动切备
- [ ] key 级冷却生效，冷却期内不再选中该 credential
- [ ] 四种超时（connect / ttfb / idle / total）各自可配、各自有测试
- [ ] 上游错误映射表覆盖 §7 全部条目
- [ ] mock 支持注入 8 类故障

### M3 租户与账本（约 4-5 天）

- [ ] 虚拟 key 签发/校验/吊销，明文只返回一次
- [ ] 团队模型白名单生效，越权 403，有隔离测试
- [ ] 账本落库，金额 = token × 价格版本，`reconcile` 误差 0
- [ ] 预算预扣/结算/退还，100 并发不超支
- [ ] RPM 与并发限流生效

### M4 证据化（约 3-4 天）

- [ ] 管理 API 全量可用（含 `/admin/usage`、`/admin/reconcile`）
- [ ] `/metrics` 暴露 QPS、延迟、错误率、上游调用数
- [ ] k6 压测脚本 + 一份压测报告（含自身开销）
- [ ] 8 类故障注入矩阵全部通过，有结果表格
- [ ] `docs/ARCH.md` 架构图 + 5 条 ADR（关键技术决策记录）
- [ ] README 一页跑通指南（无任何真实 key 也能 demo）

---

## 12. 验收指标（写进简历的数字来源）

| 指标 | 目标 | 怎么测 |
| --- | --- | --- |
| 网关自身开销 | mock 上游下 **P95 < 15ms** | k6 固定 1 provider echo，减去 mock 自身延迟 |
| 吞吐 | **500 RPS** 无错误、内存平稳 | k6 逐步加压到拐点 |
| 计费准确 | 1000 条模拟请求对账**误差 0** | `scripts/reconcile.py` |
| 预算正确 | 100 并发 / 预算 1000 → **不超支** | `tests/concurrency/` |
| 容错完备 | **8 类故障** 全部符合预期 | `tests/fault/` 矩阵表 |
| 可启动性 | `docker compose up` 到可用 **< 30s** | 计时脚本 |

⚠️ **纪律**：不编造用户量、QPS、成本节省；所有数字必须能用仓库内脚本复现。

---

## 13. 风险

| 风险 | 影响 | 应对 |
| --- | --- | --- |
| 只有一家真实上游，适配器叙事偏薄 | 面试被质疑"这算网关吗" | 用「接口 + 2 个实现（deepseek/mock）」，并在 M4 补 Gemini 原生适配（协议不同） |
| 范围膨胀（想加 UI / guardrail / MCP） | 做不完 | 严格执行 §1.2 不做清单，新想法先记 TODO |
| 流式 + 计费组合的边界情况多 | 返工 | §8.3 表格里的 6 种情况先写测试再实现 |
| DeepSeek 余额/限流导致 demo 失败 | 演示翻车 | demo 全程走 mock；真实调用只做 smoke |
| 一个人做，没有 code review | 质量滑坡 | 每里程碑结束用 `docs/ARCH.md` 自检 + 跑全量测试 |

---

## 14. 需要你确认的 3 件事

| # | 问题 | 我的建议 |
| --- | --- | --- |
| Q1 | 时间预算几周？（决定 M1~M4 是压缩还是加缓冲） | 按 3 周排，业余按 5 周 |
| Q2 | 流式里 DeepSeek 的 `reasoning_content`（思维链）怎么处理？ | **原样透传该字段 + README 说明是非标准扩展**；不合并进 `content`，避免污染答案 |
| Q3 | 确认「不做 embeddings / UI / K8s」？ | 确认，理由已写在 §1.2 |

---

*本 SPEC 是开发的唯一依据。实现与 SPEC 冲突时，先改 SPEC 再改代码。*
