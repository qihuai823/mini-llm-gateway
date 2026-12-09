# SPEC v0.1 独立审查报告

> 审查对象：`SPEC.md`（v0.1）
> 审查方式：只读审阅，不修改源码、不装依赖、不调真实 API
> 审查目标：1～2 周交付一个可用于 Agent 开发实习求职的后端项目
> 结论文件：`docs/SPEC_v0.2.md`（修订稿）
>
> **总体判断**：v0.1 的架构方向（分层、账本式计费、原子预扣、断路器式容错）是对的，不必推倒重来。
> 但存在 **12 个 P0 缺陷**：3 个会让账目算错、2 个会让预算失效、2 个会导致越权、1 个让容错演示失去工程意义、
> 2 个让性能目标不可达、1 个是安全漏洞、1 个是范围超标。
> 另有 **36 个 P1** 是"边界未定义，实现时必然自行发明"的空白。
> 最大问题不是设计错，而是**范围超出 1～2 周**：15 张表 + 全量管理 API 至少 3 周。

---

## 0. 结论摘要

| 级别 | 数量 | 含义 |
| --- | --- | --- |
| **P0** | 12 | 必须在写代码前改 SPEC，否则实现出来就是错的（算错钱 / 超支 / 越权 / 目标不可达 / 安全洞） |
| **P1** | 36 | 强烈建议本轮改，属于"边界未定义，实现时必然自行发明"的空白 |
| **P2** | 7 | 记录在案，延后到 MVP 之后，或写进 ADR 说明为什么不现在做 |

合计 55 条。按主题分布（与 §2 各行逐一对应）：

| 主题 | P0 | P1 | P2 |
| --- | --- | --- | --- |
| A 计费正确性 | 3 | 3 | 0 |
| B 预算一致性 | 2 | 4 | 0 |
| C 多租户隔离 | 2 | 4 | 1 |
| D 流式 / 断连 | 0 | 6 | 1 |
| E 路由容错 | 1 | 5 | 0 |
| F 幂等 / 限流 / 清理 | 1 | 5 | 1 |
| G 性能可复现性 | 1 | 2 | 0 |
| H 安全 | 1 | 3 | 2 |
| I 数据模型 | 0 | 3 | 1 |
| J 范围与排期 | 1 | 1 | 1 |
| **合计** | **12** | **36** | **7** |

---

## 1. 七个重点核查项的逐项结论

### 1.1 Redis 预算预扣 ↔ PostgreSQL 持久化的一致性

**结论：v0.1 这里有根本性缺口，是 12 个 P0 里的 2 个。**

v0.1 的说法是「Redis 原子预扣，DB 是账本真相，Redis 定期回写」。这句话三个环节都没定义：

1. **回写语义未定义。** "回写"是覆盖（DB = Redis 快照）还是增量（DB += delta）？
   - 覆盖：Redis 重启丢数据后，一次回写会把 DB 的 `spent` **改小**，等于给用户退款，账目直接错。
   - 增量：需要 delta 队列，重复回写就重复累加，同样错。
   - 两者都不能用，说明**这个设计本身没有正确的实现方式**。

2. **Redis 丢失后没有重建路径。** v0.1 隐含假设 Redis 是可靠的。实际上 Redis 重启、`FLUSHALL`、或淘汰策略触发后，预算计数器归零 → 所有限制失效 → **超支**。这是内部网关最典型的线上事故。

3. **两个真相源冲突。** `budget_counters.spent` 和 `spend_logs` 汇总值是同一个东西的两种表达。对账时以谁为准？v0.1 没说，于是"误差 0"这个验收指标**在定义上不成立**。

4. **数值类型不兼容。** DB 用 `NUMERIC(18,8)`，Redis 没有 decimal 类型，只能用 float 或整数。用 float 累加 10 万次会有可见误差；用整数就必须定标度（1e-6？1e-8？）。v0.1 完全没提，这会让"对账误差 0"变成不可能完成的目标。

5. **TTL 兜底会掩盖 bug 而非修复 bug。** v0.1 用 10 分钟 TTL 释放预扣，但 `total_ms` 默认正好是 600000（10 分钟）。一个真的跑了 9 分 50 秒的请求，会在结算前就被 TTL 释放，随后的 settle 变成"凭空增加 spent"。而且 TTL 到期释放**本身就是在抹掉已发生的花费**。

6. **窗口跨界错配。** 请求 23:59:50 开始（今天窗口），00:00:10 结束（明天窗口）。若 settle 按 `now()` 取窗口，钱会记到明天，今天的预算看起来没花。

**推荐方案（v0.2 已采用）**：

- **单一时相真相**：`spend_logs` 是唯一账本，`budget_counters` 表从 MVP 中删除。任何一致性校验都从 `spend_logs` 重算。
- **Redis 只做两件事**：`reserved`（防并发超支，带 TTL）与 `spent`（可随时从 DB 重建的缓存）。
- **重建优先于回写**：启动时 + 定时（如 5 分钟）从 `SELECT SUM(cost) FROM spend_logs WHERE window` 重建 Redis 计数器。重建是幂等的，回写不是——**这是关键差别**。
- **明确"允许哪种不一致"**：
  - ❌ 不允许：DB 丢账（现金收入记录丢失）
  - ✅ 允许：Redis 计费短暂偏高（多预留 → 少放行 → 偏保守 → 用户投诉而非公司损失）
  - ✅ 允许：Redis 计费短暂偏低（重建后修正，最多 5 分钟内可能小幅超支，接受）
- **写入顺序固定**：先写 `spend_logs`（不可撤销），再调整 Redis。第二步失败不影响正确性，下次重建自动收敛。
- **金额统一整数微元**：内部一律 `cost_micros BIGINT`（1e-6 货币单位），DB 存 `NUMERIC(18,8)` 但计算走整数，Redis 存整数。彻底消除浮点误差。
- **窗口按"请求开始时间"确定**，settle 写回同一个窗口 key，不用 `now()`。
- **Redis 不可用时的行为显式定义**：预算检查降级为"直查 DB（慢但正确）"，并在 `/metrics` 打 `budget_degraded=1`。不选 fail-open（内部网关宁可慢，不可超支）。

**取舍理由**：这套方案牺牲了"Redis 与 DB 强一致"，换来的是"任何时刻都能从 DB 恢复出正确状态"。对一个 1～2 周项目来说，这是唯一负担得起的一致性模型；而"能说清哪种不一致可容忍"恰恰是面试时最值钱的表达。

---

### 1.2 Token 计费是否存在重复计算

**结论：会，而且几乎必然发生。这是本次审查发现的最硬的问题。**

v0.1 的 `spend_logs` 有 `input_tokens / cached_tokens / output_tokens / reasoning_tokens` 四列，但没有定义**它们之间的包含关系**。计费时最自然的写法是：

```python
cost = input_tokens * p_in + cached_tokens * p_cache + output_tokens * p_out + reasoning_tokens * p_reason
```

如果 DeepSeek 的 `prompt_tokens` **包含**缓存命中部分（业界普遍如此，`prompt_cache_hit_tokens` 是 `prompt_tokens` 的子集），那么命中缓存的 token 被算了两次：一次按全价，一次按缓存价。**结果偏高，用户在不知情的情况下多付钱。**

同理 `completion_tokens` 通常**包含** `reasoning_tokens`，再叠加一次就是第二次重复。

**推荐方案**：在 SPEC 里写死「归一化契约」，把它变成可测的数学命题：

```
不变量（必须由单测钉死）：
  cached_tokens    ⊆ input_tokens       （缓存命中是输入的子集）
  reasoning_tokens ⊆ output_tokens      （思维链是输出的子集）

计费公式：
  billable_input  = input_tokens  - cached_tokens
  billable_output = output_tokens - reasoning_tokens
  cost = billable_input  * p_input
       + cached_tokens   * p_cached
       + billable_output * p_output
       + reasoning_tokens* p_reasoning
```

配套要求：

1. `spend_logs` 增加 `usage_semantics JSONB`（或两个布尔列 `cache_includes_input` / `reasoning_includes_output`），把**归一化假设随行记录**。将来接第二家厂商语义相反时，历史账本仍可解释。
2. 每个 provider adapter 必须实现 `normalize_usage(raw) -> Usage`，并**在 adapter 层完成"去掉子集"的动作**，而不是让计费层猜。
3. `usage/` 模块的测试用**表驱动**：给一组已知 usage + 已知价格，断言金额精确到微元。这张表就是"不重复计费"的证据。

**取舍理由**：把"包含关系"显式建模，代价是多一个字段和一层 adapter 逻辑；收益是这个项目最容易被面试官追问的地方（"你怎么保证没算重复"）能直接拿出测试用例。不做，就等于把一个已知必错的逻辑埋进核心链路。

---

### 1.3 多租户关联与数据隔离

**结论：有两个 P0 级漏洞，会导致真实越权。**

**漏洞 1（P0）：alias 是全局的，deployment 却挂在某个 org 的凭证下。**

v0.1 中：
- `model_aliases.alias` 全局唯一，**没有 org_id**
- `deployments.credential_id` → `provider_credentials.org_id`（属于某个 org）
- `model_access` 决定团队能用哪些 alias

于是出现这个路径：B 团队被授予 alias `chat-fast` 的访问权，而 `chat-fast` 的 deployment 恰好指向 **A 组织的 DeepSeek 凭证**。B 团队用合法 key 调 `chat-fast`，请求就用 A 的 key 和 A 的余额发出去了，而账单记在 B 团队名下。**既越权，又错账。**

v0.1 没定义 alias 的归属，这就是空白被实现填满时的必然结果。

**推荐方案**：`model_aliases` 增加 `org_id`，alias 的唯一约束改为 `UNIQUE (org_id, alias)`；`model_access` 改存 `alias_id`（FK），不再存字符串。SQL 里再加一条硬约束：`deployments` 的 `credential_id` 所属 org 必须等于 `alias_id` 所属 org（应用层校验 + 测试）。

**漏洞 2（P0）：`model_access` 用 alias 字符串而非外键。**

改名即断链，且无法保证引用完整性。改为 `alias_id BIGINT REFERENCES model_aliases(id)`。

**其余问题（P1/P2）**：

| 问题 | 处理 |
| --- | --- |
| `users.team_id` 单团队假设未声明 | v0.2 直接**删掉 users 表**（MVP 不需要），在 ADR 里写明"单团队假设，多团队成员关系属 P2" |
| master key 没有 org 归属，`/admin/teams` 权限模型缺失 | 明确 master key = **超管**（跨 org），只存在环境变量里，不进 DB；未来多租户管理面再引入 org-admin key |
| `spend_logs` 缺 `user_id`，`request_logs` 缺 `org_id` | 账本补 `org_id`（已有）+ `key_name` 冗余，避免聚合时全表 join |
| 账本可删？ | **不可删**。用 `api_keys.status='revoked'` 软删，FK 一律 `ON DELETE RESTRICT` |
| 是否上 Postgres RLS | **不上**。RLS 与连接池 + async 事务上下文组合容易出错，收益不抵成本。替代：仓储层强制注入 `team_id` 参数 + 专门越权测试。**写进 ADR**，这是一个能讲的设计决策 |

---

### 1.4 SSE 断连、取消、部分计费和重试边界

**结论：v0.1 覆盖了场景，但 5 个关键判定点没有定义，实现时必然靠猜。**

| 空白 | 风险 | v0.2 的确定规则 |
| --- | --- | --- |
| **断连怎么检测** | `request.is_disconnected()` 是轮询，客户端断开后可能很久才被发现，期间继续消耗上游额度 | 三重保障：①每次循环 `await request.is_disconnected()`；②捕获 `asyncio.CancelledError`（ASGI server 断连时会 cancel 任务）；③捕获 `BrokenPipeError`。任一触发即 cancel 上游 |
| **什么时候算"已发送"** | 决定还能不能重试。v0.1 只说"已产出 token 不重试"，但产出 ≠ 已发送 | 定义：**第一次 `yield` 给客户端之后**视为已发送，此后永不重试（因为无法回滚） |
| **部分计费的 token 从哪来** | 断连时上游 usage 还没返回，只能估算；若事后又收到 usage 会算两次 | 规则：流式中**先按 tokenizer 累加估算并 `estimated=true` 落账**；若在断开前已收到上游 usage 块，则用上游值。**同一请求只允许一个来源，以先到者为准，后到者丢弃** |
| **cancel 能否让上游停止计费** | 不能。HTTP 取消不保证服务端停止生成 | 明确写"我方按已接收 token 记账；上游可能多计，差额不可消除"。**不假装能做到精确** |
| **httpx 响应体未关闭** | 连接泄漏，压测时耗尽连接池 | `finally` 里 `await response.aclose()`；流式生成器用 `async with` 包裹 |

**还有一个 v0.1 没写、但一定会踩的坑**：强制注入 `stream_options={"include_usage": true}` 时，如果客户端自己也传了 `stream_options`，直接覆盖用户入参是错的（应 merge），且部分上游可能不接受该字段。v0.2 定为：**merge 用户字段 + 上游 400 时自动降级为不带该字段重发一次**（这是一次"重试"，但属于参数修正，需在实现时明确它与计费重试的区别）。

**重试边界的最终规则（v0.2 §9.2）**：

```
可重试：连接失败 / 未收到任何响应头 / 上游 429（读 Retry-After）/ 上游 5xx 且已确认无输出
不可重试：TTFB 超时（上游可能仍在生成 → 双重计费风险）→ 改为「不重试，直接降级到下一 deployment」
不可重试：已向客户端 yield 任何内容
```

**TTFB 超时不重试**这一条与 v0.1 矛盾（v0.1 把"超时"整体归入可重试）。这是需要修正的实质变更。

---

### 1.5 多凭证故障切换的真实适用范围

**结论：v0.1 高估了这个能力。按当前设计，M2 的验收单是"演示性正确、工程上无效"的。**

三个具体问题：

**问题 1（P1）：同一账号的多个 key 共享配额和余额。**
v0.1 建议建 3 个 DeepSeek key 做故障切换，但同时承认"共享配额"。那么：
- 场景 A：账号级限流（RPM 打满）→ 换 key **完全无效**，因为配额是账号级的
- 场景 B：余额耗尽 → 换 key **完全无效**，因为余额是账号级的
- 场景 C：单个 key 被吊销 / 填错 → 换 key **有效**
- 场景 D：上游 URL 不可达（区域故障）→ 换 key **有效**（若 base_url 不同）

也就是说，**真正能演示的只有 C 和 D**。必须把这张矩阵写进 SPEC，否则面试官一句"同账号限流换 key 有什么用"就把这个亮点戳破了。

**问题 2（P0）：没有真实的跨厂商降级对象。**
v0.1 的 provider 只有 `deepseek` 和 `mock`。`deepseek-chat` 失败后降级到 mock 没有工程意义（mock 不产出真实回答）。这意味着"M2 的跨厂商容错"**在真实场景下无法演示**。

三个选项：

| 选项 | 成本 | 效果 |
| --- | --- | --- |
| A. 只用不同 base_url 的两个 DeepSeek 凭证（官方 + 代理/备用域名） | 低 | 只能演示 D，叙事偏弱 |
| B. 引入第二个真实 provider（硅基流动/Gemini）做跨厂商降级 | 中（半天接一个 OpenAI 兼容厂商） | **叙事最强**："主厂商挂了，自动切另一家，业务无感" |
| C. 把 mock 设计成"可限速的真实感后端" | 低 | 只能用于测试，不能用于 demo |

**推荐 B**，但用"OpenAI 兼容的第二个厂商"而非 Gemini（Gemini 需第二套协议，成本高收益低）。理由：跨厂商降级是 AI 网关最核心的价值主张之一，缺了它，这个项目在架构上就退化成了"带重试的反向代理"。

**问题 3（P1）：cooldown 缺状态机。**
v0.1 只有"冷却到 `cooldown_until`"一个状态。会出现两个问题：
- 冷却到期后，**下一个请求突然全量打过去**（没有试探），如果凭证还是坏的，会连续失败
- 没有"成功一次即恢复"的路径

v0.2 改为标准断路器三态：`closed → open(cooldown) → half_open(只放 1 个试探请求) → closed`。这是**面试必考的模式**，而且实现成本只有几十行。

**问题 4（P1）：雪崩。**
所有流量打到 backup → backup 也打满 → 也进冷却 → 全站 503。v0.2 补：每个 credential 有 `max_concurrency`，超出立即返回 429 而不是排队（快速失败 > 排队积压）。

**问题 5（P1）：降级必须同档。**
`chat-fast` 降级到 `deepseek-reasoner` 会导致：价格 10 倍、延迟 10 倍、输出风格完全不同。业务方拿到的东西"能用但很怪"。v0.2 规定：**降级只能在同一"档位组"内进行**，档位在 deployment 上显式标注。

---

### 1.6 幂等、并发限流及资源清理

**结论：MVP 里最该砍的就是幂等，最该补的是 API key 缓存。**

| 项 | 问题 | v0.2 决策 |
| --- | --- | --- |
| 幂等 | `response_snapshot JSONB` 可能存几 MB 响应；`in_flight` 崩溃残留无处理；并发同 key 语义未定 | **MVP 砍掉**。理由：1～2 周内做对幂等的成本 > 收益，且流式请求本来就无法幂等。改为"客户端重试由调用方负责"+ README 说明。**保留设计到 P2** |
| 限流算法 | 未定义算法；"拒绝还是排队"未定 | MVP 用 **Redis 固定窗口计数（Lua INCR + EXPIRE）**，显式接受边界突刺（最多 2 倍瞬时）；**拒绝不排队**。滑动窗口留 P2，并在 ADR 里写清为什么先选简单方案 |
| 并发限流 | Redis INCR 后若请求崩溃，计数永不复原 | 与预算同一套机制：**带 TTL 的 ticket**，settle 时 DECR；异常路径 `finally` 兜底 |
| **API key 查询** | v0.1 **完全没提**。若每请求查一次 DB，500 RPS 就是 500 QPS 打到 Postgres，性能目标直接不可达 | **P0 级遗漏**。加两级缓存：进程内 LRU（1 万条，TTL 5s）+ Redis（TTL 30s）。**吊销时必须主动失效**，并在响应里带 `key_cache_ttl` 说明最大延迟——这是安全与性能的显式取舍 |
| 资源清理 | 无清单 | v0.2 补 shutdown 钩子：①flush 待写账本 ②关闭 httpx client ③关闭 Redis/DB 连接池 ④取消后台任务。**漏掉第 ①项 = 丢账** |
| 清理任务 | 无 | P2：幂等表 TTL 清理（MVP 无幂等表，故不涉及） |

---

### 1.7 性能验收指标是否有可复现条件

**结论：v0.1 的「P95 < 15ms」不可复现，属于简历上的雷。**

缺的条件至少有 8 个：机器规格（几核/内存）、Python 版本与是否 uvloop、payload 大小与 token 数、是否流式、是否计入 DB 写入、是否计入 Redis 往返、mock 的固有延迟、k6 的 VU 数与持续时间、是否 keep-alive、是否 TLS。

没有这些，"15ms" 任何人跑都是不同数字——面试官让你当场跑一次，就露馅了。

**另外还有两个隐含矛盾**：

1. **每请求的成本**：1 次 api_key 查询 + 1 次预算预扣（Redis）+ 1 次限流（Redis）+ 1 次结算（Redis）+ 1~2 次 DB insert。500 RPS 下这是 2000+ Redis ops + 500~1000 DB 写入/秒。**单实例 Postgres 逐条 insert 撑不住**，必须批量写。v0.1 说了"异步批量"，但没定批量参数。
2. **"误差 0"的定义**：与什么比？如果与`sell_price × tokens`自比，永远为 0，没有意义。必须定义为"账本汇总 vs 按价格表独立重算"，且明确**允许的差异来源**（估算 vs 精确）。

**v0.2 的改法**：

- 把指标从"绝对延迟"改为**双指标**：`（a）网关相对开销 = 端到端 P95 − 直连 mock 的 P95`；`（b）绝对吞吐拐点`。前者与机器无关，可复现；后者必须随硬件一起报告。
- 提供 `scripts/bench/` + `docs/BENCH.md` 模板，记录 8 个条件 + 硬件信息 + k6 配置 + 原始输出。
- 给出口径：**压测时关闭 DB 写入 vs 开启 DB 写入，两套数字都报**。这样既诚实又能展示"我知道瓶颈在哪"。
- 批量写参数明确：`batch_size=100` 或 `flush_interval=200ms`，先到者触发。

---

## 2. 完整问题清单

### A. 计费正确性

| ID | 级别 | 问题 | 推荐方案 | 取舍 |
| --- | --- | --- | --- | --- |
| A1 | **P0** | `cached_tokens` 与 `input_tokens` 的包含关系未定义 → 缓存命中被算两次 | 定死 `cached ⊆ input`，计费公式 `(input-cached)*p_in + cached*p_cache`；adapter 层负责归一 | 多一层 adapter 逻辑，换掉一个必错的核心公式 |
| A2 | **P0** | `reasoning_tokens` 与 `output_tokens` 同样未定义 | 同上，`reasoning ⊆ output` | 同上 |
| A3 | **P0** | `spend_logs` 无唯一约束，重试多 attempt 时可能多行，对账无法"误差 0" | 定死**一次请求一行**，唯一键 `(request_id)`；attempt 明细进日志 | 重试成本无法逐 attempt 审计（MVP 可接受，P2 再拆表） |
| A4 | P1 | 估算值与真实 usage 可能在同一请求里混记 | 只允许一个来源，先到者为准 | 极少数情况下精度低于"两者取优"，换取确定性 |
| A5 | P1 | Redis 若用 float 会破坏"误差 0" | 全链路整数微元 `cost_micros BIGINT` | 需要一层换算代码 |
| A6 | P1 | "cancel 后上游仍可能计费"的差额未声明 | 明确记为已知不可消除偏差，写进 README | 诚实，但要求面试时能解释为什么 |

### B. 预算一致性

| ID | 级别 | 问题 | 推荐方案 | 取舍 |
| --- | --- | --- | --- | --- |
| B1 | **P0** | Redis↔DB 双写的回写语义未定义（覆盖/增量都错） | 删除回写，改为**从 spend_logs 幂等重建** | 重建有延迟（5 分钟），换取永不错账 |
| B2 | **P0** | Redis 丢失后计数器归零 → 超支 | 启动 + 定时重建；Redis 不可用时降级查 DB | 重建带来 DB 压力（5 分钟一次全量 SUM，可加索引缓解） |
| B3 | P1 | ticket TTL(10min) = total_ms(10min) 边界冲突 | TTL 必须 > `total_ms + 缓冲`（建议 15 分钟）；settle 用 ticket id 精确扣减 | — |
| B4 | P1 | 跨窗口结算记错窗口 | 窗口由**请求开始时间**决定，settle 回写同一窗口 | 需要把 window 存入 ticket |
| B5 | P1 | `budget_counters` 与 `spend_logs` 双真相源 | MVP **删除 `budget_counters` 表** | 少一张表，重启后需要重建窗口（秒级） |
| B6 | P1 | Redis 不可用时的行为未定义 | 显式降级：查 DB + 打 `budget_degraded` 指标；**不选 fail-open** | 极端情况下变慢，但不超支 |

### C. 多租户隔离

| ID | 级别 | 问题 | 推荐方案 | 取舍 |
| --- | --- | --- | --- | --- |
| C1 | **P0** | alias 全局、deployment 属某 org → 跨租户盗用凭证 | `model_aliases.org_id` + `UNIQUE(org_id, alias)`；deployment 与 alias 必须同 org | 多一个字段 + 一条校验 |
| C2 | **P0** | `model_access` 存 alias 字符串，无 FK | 改 `alias_id` FK | 列表查询需 join（可缓存） |
| C3 | P1 | `users` 单团队假设未声明 | MVP 删表，ADR 声明假设 | 少一个实体，P2 再加 |
| C4 | P1 | master key 无 org 归属 | 定义为超管，仅存 env，不进 DB | 管理面仍是单租户管理 |
| C5 | P1 | 账本聚合需全表 join | `spend_logs` 补 `org_id`、`key_name` 冗余 | 存储略增，查询显著变快 |
| C6 | P2 | 无 RLS，仅应用层隔离 | 不上 RLS，写 ADR；用仓储层强制注入 + 越权测试 | 依赖开发者纪律，用测试兜底 |
| C7 | P1 | 删除策略缺失 | 账本不可删；FK 用 `RESTRICT`；key 用软删 | — |

### D. 流式 / 断连

| ID | 级别 | 问题 | 推荐方案 |
| --- | --- | --- | --- |
| D1 | P1 | `is_disconnected` 轮询不可靠 | 三重检测（轮询 + `CancelledError` + `BrokenPipeError`） |
| D2 | P1 | "已发送"判定点未定义 | 首次 `yield` 即视为已发送，此后不重试 |
| D3 | P1 | 部分计费的 token 来源未定义 | 只允许一个来源，以先收到者为准 |
| D4 | P1 | cancel 后上游计费差额未声明 | 明确为已知偏差 |
| D5 | P1 | httpx response 未关闭 → 连接泄漏 | `finally: await response.aclose()` |
| D6 | P1 | 注入 `stream_options` 与用户入参冲突 | 深合并；上游 400 时降级重发一次（与计费重试区分开） |
| D7 | P2 | 是否"后台跑完以便审计" | 不做，断连即 cancel |

### E. 路由容错

| ID | 级别 | 问题 | 推荐方案 |
| --- | --- | --- | --- |
| E1 | P1 | 未说明同账号多 key 的适用/不适用矩阵 | SPEC 里加 4 行矩阵（见 §1.5） |
| E2 | **P0** | 无真实跨厂商降级对象 → M2 验收无工程意义 | **引入第二个 OpenAI 兼容厂商**（硅基流动 / 其他），保留 mock 仅用于测试 |
| E3 | P1 | 冷却缺 half-open 试探 | 断路器三态状态机 |
| E4 | P1 | 降级可能跨档（chat→reasoner），价格/风格突变 | deployment 标 `tier`，只在同 tier 内降级 |
| E5 | P1 | 雪崩（backup 被打满） | per-credential `max_concurrency`，超限快速失败 |
| E6 | P1 | TTFB 超时重试 → 双重计费 | TTFB 超时不重试，改为降级 |

### F. 幂等 / 限流 / 清理

| ID | 级别 | 问题 | 推荐方案 |
| --- | --- | --- | --- |
| F1 | P1 | `in_flight` 残留 | MVP 不做幂等，问题消失；P2 做时加 TTL + 僵尸检测 |
| F2 | P1 | 同 key 并发语义未定 | 同上，P2 |
| F3 | P1 | `response_snapshot` 无上限 | 同上，P2（届时限制 ≤64KB，超出不缓存） |
| F4 | P1 | 限流算法未定 | 固定窗口 + 拒绝不排队，ADR 记录为何不用滑动窗口 |
| F5 | **P0** | API key 每请求查 DB，与 500 RPS 目标矛盾 | 两级缓存（LRU 5s + Redis 30s）+ 吊销主动失效 |
| F6 | P1 | 无 shutdown 清理清单 | 补 4 项钩子，**flush 账本优先** |
| F7 | P2 | 清理任务 | MVP 无需（无幂等表） |

### G. 性能可复现性

| ID | 级别 | 问题 | 推荐方案 |
| --- | --- | --- | --- |
| G1 | **P0** | "P95 < 15ms" 缺 8 个前提条件 | 改为「相对开销」+ 记录全部条件 + `docs/BENCH.md` |
| G2 | P1 | 500 RPS 未核算每请求的 Redis/DB 次数 | 明确批量写参数；报告"开/关 DB 写入"两套数字 |
| G3 | P1 | "误差 0" 比较对象不明 | 定义为"账本汇总 vs 独立重算"，并列出允许差异来源 |

### H. 安全

| ID | 级别 | 问题 | 推荐方案 |
| --- | --- | --- | --- |
| H1 | **P0** | `base_url` 可配任意地址 → SSRF（可打内网、云元数据 `169.254.169.254`） | URL 白名单（scheme + host）+ 解析后禁私网/环回/链路本地 + 禁止重定向 |
| H2 | P1 | 无请求体大小限制 | 中间件限制 1MB，返回 413 |
| H3 | P1 | 上游错误体可能回显 prompt | 错误消息白名单化，只透传 `message` 且截断，其余丢弃 |
| H4 | P2 | `prompt_hash` 用裸 sha256 可被字典攻击 | 改 `HMAC(server_salt, prompt)` |
| H5 | P1 | 缺 413/415/408 错误码 | 补全错误码表 |
| H6 | P2 | 无限流前置的 IP 防护 | 不做，内网假设 |

### I. 数据模型

| ID | 级别 | 问题 | 推荐方案 |
| --- | --- | --- | --- |
| I1 | P1 | `deployments` 缺 org 归属（若 alias 全局） | 随 C1 一并解决 |
| I2 | P1 | `spend_logs` 缺 `stream`、`attempts` 字段 | 补 2 列，账本能区分流式/非流式 |
| I3 | P2 | 按月分区推迟 | 写 ADR，说明迁移成本与触发条件 |
| I4 | P1 | `request_logs` 与 `spend_logs` 职责重叠 | MVP 删除 `request_logs`，访问信息合并进 `spend_logs` + 结构化日志文件 |

### J. 范围与排期

| ID | 级别 | 问题 | 推荐方案 |
| --- | --- | --- | --- |
| J1 | **P0** | 15 张表 + 全量管理 API 需 ~3 周，超出 1～2 周 | 砍到 **10 张表**，管理面改为 **seed 脚本 + 3 个只读 API** |
| J2 | P1 | M1–M4 是 3 周排期 | 重排为 **M1–M3（8 个工作日）+ 2 天缓冲** |
| J3 | P2 | 管理 API 全量 CRUD | 除演示需要外，一律用 seed 脚本，不做 UI/CRUD |

---

## 3. DeepSeek 行为：必须实测，禁止凭猜测确认

v0.1 §9 已列 5 条，本次审查**扩到 8 条**，并给出"假设不成立时的 Plan B"。这些全部标记为 `UNVERIFIED`，**在任何文档/简历里都不得当成已知事实陈述**。

| # | 待验证 | 为什么必须验证 | 若不成立（Plan B） |
| --- | --- | --- | --- |
| V1 | `stream_options={"include_usage": true}` 是否被支持，usage 出现在哪一块 | 决定流式计费是"精确"还是"估算" | 估算 + `estimated=true`；README 说明精度边界 |
| V2 | `prompt_cache_hit_tokens` 是否为 `prompt_tokens` 的**子集** | 直接决定 A1 是否重复计费 | 若是并列关系，公式改为相加；用 `usage_semantics` 记录 |
| V3 | `completion_tokens_details.reasoning_tokens` 是否为 `completion_tokens` 的**子集** | 决定 A2 | 同上 |
| V4 | 流式 `delta.reasoning_content` 的确切结构与出现时机 | 决定透传策略 | 若无此字段，reasoner 的思维链不可见，只透传 `content` |
| V5 | 余额不足 / 限流的 HTTP 码与错误体结构 | 决定错误映射表准确性 | 按 OpenAI 标准码兜底 + 未知码归 `upstream_error` |
| V6 | 是否返回 `Retry-After` | 决定冷却时长是"自适应"还是"固定指数退避" | 固定指数退避（1s→2s→4s，上限 60s） |
| V7 | 超时/取消后上游是否继续计费 | 决定"取消是否值得" | 按保守假设计费（认为会计），账目偏高 |
| V8 | TTFT 与最大上下文实际值 | 决定超时默认值是否合理 | 按 30s / 60s 保守设，压测后调整 |

**执行要求**：M1 第一天用 `pytest -m live` 打一遍，**原始响应体原样存 `docs/fixtures/deepseek/*.json`**，并在报告里逐条标注"已验证/未验证"。文档与实测冲突时，**以实现为准并回改 SPEC**。

---

## 4. MVP 重新划分（1～2 周）

原则：**砍广度，不砍深度。** 保住 4 个"能讲"的核心机制（计费正确性、预算原子性、断路器容错、流式正确性），砍掉 5 个"只是工作量"的部分。

### 4.1 MVP（第 1 周，8 个工作日，必须全部完成）

| 能力 | 保留理由 |
| --- | --- |
| `/v1/chat/completions`（流式 + 非流式）、`/v1/models`、`/health` | 主干 |
| `deepseek` + `mock` + **第二个 OpenAI 兼容厂商**（跨厂商降级） | E2 的修复，是"网关"而非"代理"的分界线 |
| 虚拟 key + team + 模型白名单 + **key 两级缓存** | F5 的修复；多租户是后端岗核心 |
| 计费：adapter 归一 + 价格版本 + 账本 + **公式单测** | A1/A2 的修复，项目的技术心脏 |
| 预算：Redis Lua 原子预扣 + settle + **DB 重建** | B1/B2 的修复，最有区分度的机制 |
| 路由：priority + weight + **断路器三态** + 同 tier 降级 + per-credential 并发上限 | E1/E3/E4/E5 的修复 |
| 流式：SSE 中继 + 三重断连检测 + 单来源计费 | D1–D5 的修复 |
| 结构化日志 + request_id + `/metrics` | 可观测底线 |
| `docker compose up`（gateway + pg + redis + seed） | 可交付性 |

**表：10 张**（从 15 砍到 10）

保留：`organizations`、`teams`、`api_keys`、`model_access`、`provider_credentials`、`model_aliases`、`deployments`、`price_versions`、`spend_logs`、`budgets`
删除（延后）：`users`、`budget_counters`、`request_logs`、`idempotency_keys`、`audit_logs`

**管理面：3 个只读 API + 1 个运维 API**
- `GET /admin/usage`（聚合查询）
- `GET /admin/costs/summary`
- `GET /admin/deployments/health`（断路器状态，演示用）
- `POST /admin/reconcile`（对账）
- 其余（建团队/发 key/建模型/配价格）**全部用 `scripts/seed.py`**，不做 CRUD API

### 4.2 P1（第 2 周，有余力才做）

- `request_logs` 独立表 + `GET /admin/logs/{request_id}`（全链路排查）
- 滑动窗口限流（替换固定窗口）
- 管理面写接口（发 key / 建团队）
- `users` + 简单 RBAC
- 分区表 / 归档策略

### 4.3 P2（明确不做，写进 README）

幂等、审计日志、RLS、管理 UI、embeddings、guardrails、MCP/A2A、K8s、Rust、跨 org 超管、多团队成员关系。

### 4.4 里程碑与工作量

| 里程碑 | 内容 | 产出验收 | 估时 |
| --- | --- | --- | --- |
| **M0 探路** | 实测 DeepSeek 8 条（V1–V8），存 fixtures，回改 SPEC | `docs/fixtures/*` + 验证表 | 0.5 天 |
| **M1 骨架与直连** | 项目结构、compose、10 表迁移、seed、2 个 adapter、非流式打通 | `curl` 打通 deepseek + mock + 第二厂商 | 1.5 天 |
| **M2 流式与计费** | SSE 中继、断连三重检测、usage 归一、价格与账本、公式单测 | 流式可跑；计费表驱动测试全绿 | 2 天 |
| **M3 预算与限流** | Redis Lua 预扣/settle、DB 重建、固定窗口限流、并发上限 | 100 并发不超支；Redis 重启后可恢复 | 1.5 天 |
| **M4 路由与容错** | 断路器三态、同 tier 降级、冷却矩阵、故障注入 8 例 | 故障注入矩阵全过；跨厂商降级 demo 成功 | 1.5 天 |
| **M5 证据化** | 压测脚本 + BENCH.md + 对账 + README + ARCH/ADR | 压测报告；对账误差 0；一条命令起服务 | 1 天 |
| 缓冲 | 未知问题 | — | 2 天 |

**合计：8 个工作日 + 2 天缓冲 = 10 个工作日**，落在 1～2 周区间内（按每天 8 小时、单人计）。

> 若只有 1 周：砍 M5 的压测报告与 P1 全部，保留 M0–M4，交付一个"能演示但没数字"的版本。
> 若可到 2 周：M0–M5 全做 + P1 的 `request_logs` 与全链路查询。

---

## 5. 未解决问题（需要你决策）

| # | 问题 | 我的倾向 | 影响 |
| --- | --- | --- | --- |
| Q1 | 第二个真实 provider 用哪家？（硅基流动 / 其他 OpenAI 兼容） | 硅基流动，注册即用、有免费额度 | 决定 M4 能否演示跨厂商降级 |
| Q2 | 是否接受 MVP 砍掉幂等 | 接受，改为"客户端负责重试" | 少一个亮点，但省 1.5 天 |
| Q3 | `reasoning_content` 是否透传 | 透传 + 标注非标准 | 影响 V4 的验证结论如何落到实现 |
| Q4 | 是否把"网关相对开销"作为主指标（而非绝对 P95） | 是，绝对数字随硬件一并报 | 决定简历里怎么写 |
| Q5 | 时间到底是 1 周还是 2 周 | 按 2 周排，留缓冲 | 决定 P1 是否包含 |

---

## 6. 保留未变的部分（避免误伤原设计）

以下 v0.1 设计经审查**成立，v0.2 原样保留**：

- 分层目录结构（api / auth / routing / providers / usage / quota / stream / obs / store）——分层边界正确，只需补"只有 store 能碰 DB"的强制约束
- ProviderAdapter 抽象 + 注册表
- 账本式计费（每次请求一行、价格版本快照）——方向完全正确，只需补归一化契约
- Redis Lua 原子预扣的总体思路——正确，只需补重建与整数化
- 优先级 + 加权随机的路由选择
- 四类超时分离（connect / TTFB / idle / total）——这条很好，保留
- 错误码表 + OpenAI 兼容响应体
- 不编造指标、所有数字可复现的纪律
- 明确不做清单的做法本身

---

*审查完成。修订稿见 `docs/SPEC_v0.2.md`。v0.1 原文件未改动。*
