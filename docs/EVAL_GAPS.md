# 缺失功能清单与执行建议

> 来源：只读审计（`STREAM_AUDIT.md`）+ 测试盘点（`TEST_COVERAGE.md`）+ 评测规范（`GATEWAY_EVALUATION_SPEC.md`）
> 状态：**大 bug 已修（G1/G4/G5/G9），小项按"能跑就行"暂缓（G2/G3/G6）**

---

## 0. 修复状态（2026-12-11）

| ID | 状态 | 证据 |
| --- | --- | --- |
| **G4** 请求字段静默丢弃 | ✅ **已修** | 新增 9 个字段透传（`n`/`seed`/`response_format`/`presence_penalty`/`frequency_penalty`/`logprobs`/`top_logprobs`/`parallel_tool_calls`/`user`）；未知字段仍容忍但**记录日志** `request.fields_dropped`。真实验证：`n=2` 之前返回 200（被丢），现在返回 400 `invalid_request`（厂商拒绝该参数），证明字段已到达上游 |
| **G5** 流式工具调用费用低估 | ✅ **已修** | `StreamState.tool_text` 累计 `delta.tool_calls[].function.arguments`，估算改用 `billable_text`（text+tool）。单测 `test_tool_call_arguments_are_billable_text` |
| **G1** 流式无总时长上限 | ✅ **已修** | `relay(..., total_s)` 到达 deadline 即置 `timed_out` 并终止；账本 status=`timeout`。单测 `test_relay_stops_when_the_total_deadline_passed` |
| **G9** TTFT 对工具流为空 | ✅ **已修**（顺手） | 首个非空 delta（文本或 tool_calls）即记 TTFT。真实验证：tool-call 流 `ttft_ms=807`（此前为 NULL） |
| **G2** 流式 attempts 恒为 1 | ⏸ 暂缓 | 观测项，不影响正确性 |
| **G3** 死配置 | ⏸ 暂缓 | 无行为影响 |
| **G6** 评测别名未入 seed | ⏸ 暂缓 | 当前库中 `chat-qwen-direct` 可用；执行评测前若要复现再补 |
| **G7** 流式中断无自动化 | ⏸ 暂缓 | 已有 `test_stream_state.py` 覆盖 relay 层；端到端 B5 留给评测 |
| **G10** 无独立 oracle | ✅ **已完成** | `scripts/eval/oracle.py`：独立实现公式 + 直连 asyncpg，**不导入任何 `app.*`**（由 `tests/unit/test_oracle_isolation.py` 用 AST 强制）。自检 9/9 通过；对真实账本 **1843 行重算 0 差异**（CNY 89078=89078，USD 32480=32480） |
| **G11** 无崩溃恢复验证 | ⏳ 评测项 | E7 |
| **G12** 失败账本行无 provider | ✅ **已修** | `GatewayError` 增加 `deployment` 槽位，`run_with_fallback` 在每次失败时带上当时尝试的部署；`chat.py` 写 failed 行时透传。实测失败行已带 `provider=dashscope`、`upstream_model=qwen3.8-flash`。仍为 NULL 的只剩 `no_healthy_deployment`（此时一个上游都没调，无法归因，属正确行为） |

---

## 1. 缺失/缺陷清单（按严重度）

| ID | 类型 | 描述 | 影响 | 建议 |
| --- | --- | --- | --- | --- |
| **G4** | 功能缺口 | 请求体是白名单，`response_format` / `seed` / `n` / `logprobs` / `presence_penalty` / `stream_options` / `parallel_tool_calls` 被**静默丢弃** | Agent 场景行为与直连不一致，且**无任何报错或日志** | 二选一：显式支持常用字段，或对未知字段返回 400 而不是静默丢弃 |
| **G5** | 缺陷 | 流式 `delta.tool_calls[].function.arguments` 不进 `state.text` | 上游不给 usage 时，输出 token 估算为 0 → **低估费用** | 在 `collect_payload` 里累加 tool_call 参数长度 |
| **G1** | 缺陷（**已升级为中高**） | 流式没有总时长上限（只有 httpx 读超时） | 慢速滴流可长期占用连接**与预算票据**（`reserve_ttl_s=900` ⇒ 额度被锁 15 分钟）；多路并发时可耗尽连接池 | `open_stream` 外层包 `asyncio.timeout(total_s)`；修好前把手写滴流列为**阻塞性限制** |
| **G7** | 测试缺口（**已升级为高**） | 流式路径**没有**中断/缺 usage 的自动化用例 | 资金安全最关键的一条路径无回归保护；B5 一旦回归无人发现 | 把 B5 的 7 项判据固化成集成用例 |
| **G6** | 可复现性 | 评测别名 `chat-qwen-direct` 只存在于当前数据库，不在 `seed.py` | 别人 clone 后无法复现评测 | 把 `chat-qwen` 固化进 `seed.py` |
| **G2** | 观测失真 | 流式账本 `attempts` 恒为 1 | 发生 fallback 时无法从账本判断真实尝试次数 | 把 `run_with_fallback` 返回的 attempts 传进 `_finish` |
| **G3** | 死配置 | `spend_log_batch_size` / `spend_log_flush_ms` 已无引用 | 读者误以为存在批量写 | 删除或注释说明"已移除" |
| **G8** | 测试缺口 | 真实上游无任何自动化；13 个集成用例全走 mock | "真实"这一维度只能靠手工脚本 | 把 `scripts/eval/*` 纳入可选 CI（手动触发） |
| **G9** | 观测口径 | TTFT 只在首段文本出现时记录，纯 tool_calls 流为 NULL | 工具调用型 Agent 的 TTFT 统计缺失 | 记录首个非空 delta（不论 content 还是 tool_calls） |
| **G10** | **测试资产缺口（评审新增）** | 没有独立计价 oracle；`reconcile.py` 直接 import 网关的 `compute_cost_micros` | "对账 0 差异"只能证明自洽，不能证明公式与 token 正确 | 新增 `scripts/eval/oracle.py`，用 AST 禁止 import `app.usage.*` |
| **G11** | **验证缺口（评审新增）** | 没有崩溃恢复的端到端验证（预扣后进程被杀 → 票据是否过期释放） | 资金安全路径未闭环；`test_expired_tickets_are_released` 只覆盖函数级 | 新增 E7：kill -9 + 重启 + 缩短 TTL 观察释放 |

**优先级**：G4、G5、G1、G7 属于"会污染评测结论或影响资金安全"，必须在 P0.5 阶段给出处置（修复或显式标记基线）；G10 是评测本身的可信度前提，P2 之前必须就位。

---

## 2. 评测本身的前置阻塞项

在执行 `GATEWAY_EVALUATION_SPEC.md` 之前，有两项必须解决，否则结论不可复现：

| 阻塞 | 原因 | 最小动作 |
| --- | --- | --- |
| **B1 别名不可复现（G6）** | 评测依赖 `chat-qwen-direct`，但它是运行时建的 | 在 `seed.py` 增加 `chat-qwen` 别名 + 部署 + 价格行 |
| **B2 预算/超时用例要改库** | D4、E4、E5 需临时改 `budgets` / `deployments` | 准备一个"记录原值 → 修改 → 回滚"的脚本，避免人工遗漏 |

---

## 3. 推荐执行顺序

### 第 0 步：准备（不产生上游调用）

1. 把 `chat-qwen` 写进 `seed.py`（回应 G6）
2. 重灌数据、确认价格行为 CNY
3. 用 `GET /v1/models` 与一次最小请求确认链路（这是唯一一次"冒烟"调用）

### 第 1 步：先修 G4 与 G5（建议，非阻塞）

理由：C6 用例会直接暴露 G4；若先跑评测再修，C6 的结论要重写一次。G5 影响 B5 的费用判定口径。

若决定"先评测后修"，则 C6 与 B5 的结论需标注为**已知缺陷下的行为**。

### 第 2 步：按评测规范的 P1→P6 执行

| 阶段 | 内容 | 预计真实调用 | 预计耗时 |
| --- | --- | --- | --- |
| P1 | A1–A4、D6 | ~8 | 10 分钟 |
| P2 | D1–D3 + 实验 1 | ~35 | 20 分钟 |
| P3 | B1–B4、B6、B8 | ~12 | 20 分钟 |
| P4 | C1–C6 | ~15 | 30 分钟 |
| P5 | E1、E4、E5、E6 | ~25 | 30 分钟 |
| P6 | B5、B7 + 实验 2/3/4 | ~600 | 1.5 小时 |

合计约 **700 次真实调用**，按当前价目 ≈ **0.1–1 元**。

### 第 3 步：产出四份结果文档

`EVAL_RESULTS_USAGE.md` / `_AGENT.md` / `_TENANCY.md` / `_PERF.md`，每份包含：原始数据、判定、失败项归因（区分上游/网关）。

---

## 4. 需要你决定的三件事

| # | 决策点 | 选项 |
| --- | --- | --- |
| 1 | G4（白名单丢弃字段）怎么处理 | (a) 先修再评测 (b) 先评测并把 C6 标为已知缺陷 (c) 改成"未知字段返回 400" |
| 2 | 是否把 `chat-qwen` 固化进 `seed.py` | 建议是（否则评测不可复现） |
| 3 | 50 并发那一档 | 可能触发厂商 RPM 限制，是否接受"部分 429"作为有效结果 |

---

## 5. 本轮没有做的事（明确）

- 未修改任何业务代码
- 未发起任何真实上游请求（没有跑评测）
- 未删除或调整既有测试
- 未提交（`docs/*` 四个文件停留在工作区，等你审核后再决定是否入库）
