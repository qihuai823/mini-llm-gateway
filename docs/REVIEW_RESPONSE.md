# 对评审意见的回应与改动记录

> 对象：`docs/REVIEW_BRIEF.md` 的评审结论
> 日期：2026-12-10
> 结论先说：**三条自我说服里，前两条我完全接受并已改代码，第三条接受论点但重写了理由。并发测试的质疑成立，已按原数字重跑。**

---

## 一、逐条回应

### 1. 「账本是唯一真相」但账本自己没持久化 —— **接受，已修**

**评审的判断是对的，而且比我自己写得更准。** 原文说这是"尚未解决的可靠性缺陷"，不是"已完成的架构权衡"。事实是：

- 账本走内存缓冲 + 后台批量写；
- 成功响应在 flush 之前就返回；
- 而预算结算在账本落盘之前就改了 Redis。

于是存在两个方向的洞：进程崩溃 → 账单丢失但预算已扣（用户被多收）；或者反过来，重建时把已花的钱抹掉（用户免费）。

**改了什么**：删掉缓冲层，请求路径同步写一行，写完才返回 200；写失败返回 500 并打 `unbilled_request` 事件。结算挪到落盘之后。

**代价（不藏）**：

| 指标 | 批量缓冲 | 同步写入 |
| --- | --- | --- |
| 并发 1 p50 | 26.3 ms | **33.9 ms（+29%）** |
| 并发 16 RPS | 75.8 | **60.8（−20%）** |

**新增证据**：

- `test_ledger_row_exists_before_the_response_returns`：拿到 200 时行已在库里（不是"关服后才刷出来"）。
- `test_ledger_write_failure_returns_500`：模拟数据库故障 → 500，账本零行。
- `test_same_request_id_never_produces_two_bills`：同 id 写两次只产生一行（`ON CONFLICT DO NOTHING`）。

**一处保留意见**：评审说"成功后可能重复结算"。我补了幂等，但方向略有不同——重复结算的风险在内部重试，不在成功响应本身；真正会重复的是 **settle**，不是响应。所以幂等做在 `settle`（Lua 里先 `ZREM` 判定票是否存在，票没了就返回 -1 不做任何扣减），而不是做在响应层。

---

### 2. 「不做幂等」的理由把三件事混在一起 —— **接受，已拆开**

评审指出应区分：请求执行幂等 / 账本写入幂等 / 预算结算幂等。这条完全成立，我原来的理由是偷懒的合并表述。

**改了什么**：

- 账本写入：`ON CONFLICT (request_id) DO NOTHING`，重复写是 no-op。
- 预算结算：Lua 里先尝试 `ZREM` 票据，返回 0 说明这张票已经结过，直接返回 -1，不再扣减。
- 请求级幂等（不重复调上游、重放响应）仍然**不做**，并在 ADR-004 里写清这是有意留下的边界，而不是"因为流式不可幂等所以全系统不做"。

**新增证据**：`test_settle_is_idempotent`（结算 100 后再结算 999，账上仍是 100）。

---

### 3. 「不上 RLS」的理由不充分 —— **接受，重写了理由**

原理由是"RLS 的 `SET LOCAL` 和 async 连接池组合容易出错"。评审说这不足以支撑结论——正确，那是"实现有复杂度"，不等于"不值得做"。

**改了什么**：ADR-001 的理由改成可检验的三条边界：

1. 当前只有一层数据访问（`app/store/repos.py`），可以要求所有查询必须经过它；
2. 隔离靠越权集成测试兜底；
3. **这是单服务、单数据访问层下的取舍，不是通用安全结论**——多服务或多访问路径时，这个前提就不成立了。

同时保留了原方案的已知弱点：漏传 `team_id` 就会越权。

---

### 4. 「200 并发抢 50 额度」缺证据 —— **质疑成立，已按原数字重跑**

这一点我得说清楚原委：我最初确实写了 200/50 的测试，但它跑挂了——不是逻辑错，是 redis-py 连接池上限（64）在 200 并发时报 `MaxConnectionsError`，我把测试降到了 50/20 让 CI 绿，却没同步改简历措辞。**这是把测试的妥协留在了叙事里，属于我的问题。**

**改了什么**：测试改用独立客户端（`max_connections=256`），按原数字跑 200/50，并断言三件事：

```python
results = await asyncio.gather(*[reserve(client, budget, 1, ...) for _ in range(200)])
assert len(granted) == 50  # 恰好放行 50
assert redis_reserved == 50  # 预扣总数等于 50
# 全部结算后
assert redis_spent == 50  # 实际花费不超过预算
assert redis_reserved == 0  # 预扣全部释放
```

现在这个数字**有测试文件对应**：`test_two_hundred_concurrent_reservations_against_fifty_units`。

---

### 5. 整数微元的理由表述不准 —— **接受，已改**

原写"NUMERIC 与 Redis 浮点无法对齐"。更准确的说法是：统一到整数单位，避免浮点累加误差，使"金额可精确重算"成为可验证的命题。ADR-003 已更新。

---

## 二、今天做完的改动清单

| 类型 | 内容 |
| --- | --- |
| 代码 | 删除 `SpendLedger` 缓冲类，改为 `write_entry()` 同步写 + `ON CONFLICT DO NOTHING` |
| 代码 | 写失败抛 `LedgerWriteFailed`，非流式返回 500 并记 `unbilled_request` |
| 代码 | 结算脚本加 `ZREM` 幂等守卫，重复结算返回 -1 |
| 代码 | 结算顺序改为「先落账、后结算」 |
| 测试 | +4：落盘先于响应、写失败 500、同 id 只一行、结算幂等 |
| 测试 | 并发测试改回 200/50 并断言四个量 |
| 文档 | ADR-001/002/004 重写理由；新增 ADR-014 记录这次修正 |
| 文档 | `BENCH.md` 增加"同步写入的代价"一节；README 数字全部更新 |

测试总数：**107 passed**（+4），mypy 0 error，ruff 全过。

---

## 三、简历三条的重写（采纳评审措辞，但第二条换成已通过的测试）

> **Mini LLM Gateway｜Python / FastAPI / PostgreSQL / Redis**
>
> - **计费与账本**：对接 DeepSeek 验证缓存命中与推理 Token 的 usage 语义，采用整数微元实现分段计价；账本同步落盘后返回成功；838 条账单经独立重算，金额差异为 0。
> - **预算控制**：基于 Redis Lua 实现原子预扣与幂等结算；**200 并发竞争 50 单位额度，恰好放行 50，实际花费不超过预算**；计数器可从 PostgreSQL 账本重建。
> - **故障容错**：实现三态断路器（冷却退避 + 半开单探）；Mock 故障注入下验证连续失败熔断、同 tier 候选切换与账单追踪。

三条都与测试文件一一对应，没有"跨厂商高可用"这类没有验证的表述。

---

## 四、Day 2 已完成：租户隔离从"有测试"变成"有机制"

评审第 3 条虽然被接受，但指出隔离依赖自觉。这一条不能靠多写测试解决，而是靠**把违规变成构建期错误**。

### 4.1 层规则（机器执行）

新增 `tests/unit/test_layering.py`：AST 扫描全仓，`app/store/` 之外**禁止 import SQLAlchemy 的查询构造部分**（`select` / `insert` / `func` / `dialects` …），只允许 `AsyncSession` 作为类型注解。

为了让它通过，把三处越界查询搬进仓储层：

| 原位置 | 搬到哪里 |
| --- | --- |
| `quota/budget.py` 的 `SUM(spend_logs)` | `app/store/spend.py::sum_cost_since` |
| `quota/budget.py` 的 budget 查询 | `app/store/repos.py::load_budget_rows` |
| `api/admin.py` 的 deployment 查询 | `app/store/repos.py::list_deployments_summary` |

**规则本身做了变异验证**：往 `quota/service.py` 里塞一行 `from sqlalchemy import select`，测试立刻失败并指出文件与行号；还原后恢复全绿。

### 4.2 六条越权路径

`tests/integration/test_tenant_isolation.py`，两个 org 互相对照：

| # | 路径 | 断言 |
| --- | --- | --- |
| 1 | 跨 org 别名不可见 | 404 `model_not_found` |
| 2 | 同名别名各自解析到本 org | 200，账单 `org_id` 是调用方 |
| 3 | 别名存在但团队无授权 | 403 `model_not_allowed` |
| 4 | 部署借用他租户凭证 | `load_deployments` 抛 `NoDeployment` |
| 5 | 吊销 key | 401 `key_revoked` |
| 6 | 过期 key | 401 `key_expired` |

**说明**：评审原列表里的"读用量""读账本"需要管理面读接口，本项目没有（`/admin` 只有一个部署健康检查，且设计上就是跨 org 的 master key）。因此用第 2 条"账单写入作用域"替代——验证的是同一个风险：账本会不会记错租户。

### 4.3 顺手修掉一个测试不确定性

集成测试共用进程内 key 缓存，导致"吊销后立刻请求"偶尔仍命中缓存。已在 conftest 里每个测试之间清空缓存——这同时说明生产环境的吊销延迟（5 秒）是真实存在的，不是测试假象。

测试总数：**166 passed**（其中 50 个是层规则对每个模块的逐一检查）。

---

## 五、Day 3 已完成：Agent 接入演示

`examples/agent_demo.py` 跑通三段：

| 场景 | 结果 |
| --- | --- |
| 工具调用（真实 DeepSeek） | 两轮循环，模型请求 `get_weather` → 本地执行 → 回传 → 最终答案；两轮各有 request id，第二轮 usage 含 **128 个缓存命中 token** |
| 故障接管 | 3 次 502 后断路器打开，第 4 次起 503，不再打上游 |
| 预算耗尽 | 3 次计费后 429，拒绝时零上游成本 |

完整输出见 `docs/AGENT_DEMO.md`。

**演示直接抓到一个会废掉所有 Agent 的缺口**：请求体 schema 用白名单（`extra="ignore"`），`tools` / `tool_choice` 被静默丢弃，模型因此永远不调用工具——没有任何报错，Agent 会"看起来正常"。已修复并加 3 个测试钉死，其中一个专门验证 `assistant.tool_calls` 与 `role: tool` 消息不会被剥离。

---

## 六、我不打算改的（明确记录）

| 项 | 理由 |
| --- | --- |
| ~~第二家真实厂商~~ | **已做**：接入阿里云百炼（Qwen），并把 `chat-fast` 配成 DeepSeek 主、Qwen 备。`scripts/demo_failover.py` 把 DeepSeek 部署指向不可达地址，实测自动切到 Qwen（账本 `provider=qwen, attempts=3`），见 `docs/QWEN_VERIFIED.md` |
| 完整请求幂等 API | 与"账单幂等"是不同问题，后者已做 |
| 多 worker 压测 | **已补**：2 worker 114.9 RPS、4 worker 127.9 RPS 且 0 错误，见 `BENCH.md` 2.4 |
| 断连计费作为主成果 | 自动化测试无法复现，且厂商取消后仍计费 |

---

## 七、一句话总结这次修正

> 之前的问题不是功能不够，而是**把未完成的可靠性写成了已完成的架构选择**。
> 现在账本真的落盘了，代价（+7.6ms）也写在文档里，而不是藏在"唯一真相"这个说法背后。
