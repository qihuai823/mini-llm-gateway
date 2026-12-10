# 架构与关键决策

> 配套文档：`SPEC_v0.2.md`（设计基线）、`SPEC_v0.3.md`（增量修订）、`BENCHMARK_LITELLM.md`（对标）、`DEEPSEEK_VERIFIED.md`（云厂商实测）、`OLLAMA_VERIFIED.md`（本地模型实测）、`BENCH.md`（性能）。

---

## 1. 它是什么

一个 OpenAI 兼容的 LLM 网关。业务方把 `base_url` 指向它、换成虚拟 key，就能获得多租户隔离、成本账本、预算控制、上游故障切换。

```
                    ┌──────────────────────────────────────────┐
   OpenAI SDK ──────▶  /v1/chat/completions                     │
   (base_url 改一下)  │                                          │
                    │  中间件：request_id / 体积上限 / 日志      │
                    │      ↓                                    │
                    │  鉴权：虚拟 key → org/team/key（LRU 缓存） │
                    │      ↓                                    │
                    │  配额：RPM 限流 → 预算原子预扣             │
                    │      ↓                                    │
                    │  选路：断路器过滤 → 同 tier 优先级排序      │
                    │      ↓                                    │
                    │  执行：逐个候选尝试（并发上限、失败降级）    │
                    │      ↓                                    │
                    │  归一：usage 子集剥离 → 价格版本 → 金额     │
                    │      ↓                                    │
                    │  记账：批量异步写 spend_logs + 预算结算     │
                    └──────────────────────────────────────────┘
                              │              │
                     PostgreSQL（真相）   Redis（快路径）
```

---

## 2. 分层与职责

| 层 | 目录 | 职责 | 不做 |
| --- | --- | --- | --- |
| HTTP | `app/api/` | 路由、鉴权、请求校验、两条响应路径 | 业务判断 |
| 编排 | `app/services/` | 选路解析、上游调用、故障切换、账本写入 | 直接写 SQL |
| 校验 | `app/schemas/` | Pydantic 模型 | — |
| 配额 | `app/quota/` | 预算预扣、限流、并发、窗口计算、Lua | 记账 |
| 路由 | `app/routing/` | 断路器、候选排序 | 调用上游 |
| 上游 | `app/providers/` | 适配器、传输、用量归一 | 计费 |
| 计费 | `app/usage/` | 价格、金额、账本缓冲、估算 | 决策 |
| 流 | `app/stream/` | SSE 解析与中继 | 记账 |
| 存储 | `app/store/` | ORM、仓储 | 业务规则 |

规则：**只有 `store/` 碰数据库**；`api/` 不写业务分支；单文件不超过约 200 行。

---

## 3. 四条不可动摇的不变量

| # | 不变量 | 违反会怎样 | 守护方式 |
| --- | --- | --- | --- |
| 1 | `cached_tokens ⊆ input_tokens`，`reasoning_tokens ⊆ output_tokens` | 用户被重复计费 | adapter 归一 + 计费层再 clamp 一次 + 表驱动测试 |
| 2 | 账本只追加、绝不因单行失败而整批丢失 | 收入记录消失 | 批量失败降级为逐行插入，逐行再失败才丢并告警 |
| 3 | 预算宁可少放行，不可超支 | 成本失控 | Lua 原子预扣；Redis 不可用退回账本直查 |
| 4 | 同一次尝试只能有一个 usage 来源 | 金额翻倍 | 先到者写入，后到者丢弃 |

---

## 4. 请求生命周期（含失败路径）

```
鉴权失败        → 401，不落账（攻击面不进账本）
别名不存在      → 404，落 rejected 行
模型无权限      → 403，落 rejected 行
超出限流        → 429 rate_limited，落 rejected 行
预算不足        → 429 budget_exceeded，落 rejected 行（此时未打上游，零成本）
断路器全开      → 503 no_healthy_deployment，落 failed 行
上游 5xx/超时   → 换下一个候选；全失败则 502/504，落 failed 行
上游 429        → 有 `Retry-After ≤ 2s` 才重试一次，否则降级
已向客户端发送  → 永不重试（无法回滚）
客户端断开      → 取消上游、按已接收结算、`incomplete=true`
成功            → 200，落 success 行，结算预算
```

---

## 5. 关键决策（详见 `ADR.md`）

- 账本以 PostgreSQL 为唯一真相，Redis 只是可重建的缓存。
- 金额全链路整数微元，避免浮点误差。
- 预算预留走 Redis Lua，而不是数据库行锁。
- 幂等不做（流式天然不可幂等），由调用方负责重试。
- 不上 Postgres RLS，靠仓储层强制作用域 + 越权测试。
- 价格版本只增不改，改价不篡改历史账单。
- 断路器三态用 Lua 实现转移，半开只放一个试探。
- 同 tier 才允许降级，跨 tier 直接 503。

---

## 6. 数据流：一次计费

```
上游 usage
  ├─ prompt_tokens ────────────┐
  ├─ prompt_cache_hit_tokens ──┤ 子集剥离
  ├─ completion_tokens ────────┤
  └─ reasoning_tokens ─────────┘
                ↓
        (input−cached)·单价 + cached·缓存单价
      + (output−reasoning)·单价 + reasoning·推理单价
                ↓
        ceil 到整数微元（全整数运算，无浮点）
                ↓
        spend_logs（成本 + 价格版本快照）
                ↓
        预算结算：退还预扣差额
                ↓
        reconcile 脚本可用价格表重算并比对
```
