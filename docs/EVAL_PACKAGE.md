# 评审包：LLM Gateway 评测准备审计（v1.1 · 评审修订版）

> 用法：整份上传给评审模型，配合聊天框里的一段提示词。
> 本包自包含：审计结论、评测规范、覆盖矩阵、缺口清单、以及对上一轮评审的逐条裁定。

---

## 给评审者的说明

**本轮性质**：这是一份**修订后的**评测规范。上一轮评审（外部模型）指出了 7 类问题，我在文末（第四部分）做了逐条裁定：**接受 / 部分接受 / 不成立**，并在评测规范里落实了修订。

**当前阶段**：规范待审，**尚未执行任何用例**，未修改业务代码。

**这一轮我想要的批评**（请只针对这些，不要重复上一轮的结论）：

1. 修订是否真的解决了上一轮的核心问题？特别是"独立 oracle"（P2/D7）和"请求 ID 级双向核对"（实验 4）是否足够？
2. 第四部分里我提出的**三条反驳**是否成立？如果我是错的，请指出我引用的代码事实哪里有问题。
3. 修订后的判据是否**又引入了新的自证**或新的不可靠假设？
4. P0.5「缺陷隔离」阶段的设计是否足以防止已知缺陷污染后续评测？
5. 成本重算（约 1000 次调用 / 0.2 元 / 4.4 小时人工）是否仍有明显低估？
6. 还有没有"看似验证、实则自证"的用例？请给出编号。

**已知约束**：

- 主评测只用真实 Qwen 上游，mock 仅作"真实不可控"场景的补充并标注；
- 必须区分上游错误与网关内部错误；
- 流式中断导致 usage 缺失时不得假定费用为零；
- 只读阶段，不改业务代码。

---

## 项目 60 秒背景

网关做的事：把「虚拟 Key 鉴权 → 多部署选路 → 预算原子预扣 → 上游调用 → 计费落账」串成一条可对账链路。

- 上游：DeepSeek（主）、Qwen/百炼、Ollama（未安装）、mock（故障注入）
- 计费：整数微元，支持峰谷倍率与嵌套 usage 字段
- 预算：Redis Lua 原子预扣 + 票据幂等结算 + TTL 清扫
- 容错：三态断路器、同 tier 切换、并发槽位
- 现状：215 项测试、mypy strict 0 error、CI 全绿、7 分钟长稳（1619 次真实请求 0 漏账）

---

# 第一部分：流式链路审计

> 审计对象：`mini-llm-gateway`（commit `4b5954a`）
> 方式：只读代码，**未修改任何业务代码，未发起任何真实上游请求**
> 结论区分两种证据：**[代码]** 由源码直接导出、**[运行时]** 需要实测才能确认

---

## 0. 先纠正两个前提

| 你的假设 | 实际情况 |
| --- | --- |
| "Provider 使用 OpenAI SDK 接入 Qwen" | ❌ 不成立。项目**没有** `openai` 依赖，用 `httpx` 手写 OpenAI 兼容协议（`pyproject.toml` 无 openai；`app/providers/openai_compat.py` 直接构造 HTTP 请求） |
| "是否支持流式响应尚未确认" | ❌ 已支持。`stream: true` → SSE 逐帧透传，有完整实现与 7 个 SSE 单测（`tests/unit/test_sse.py`） |

这两条会直接影响评测设计：**不存在"SDK 是否吞掉 usage"的问题**，问题变成"协议实现是否忠实转发"。

---

## 1. 结论摘要

1. **流式实现完整**：`stream` 参数生效、`stream_options.include_usage` 自动注入、`[DONE]` 与空 `choices` 的 usage 帧都正确识别。
2. **Usage 缺失不等于零费用**：中断/缺 usage 时走**估算**并标记 `estimated=true`，不会记 0。这一点符合你给的约束。
3. **六个已知缺口**（见第 5 节），其中 3 个会影响评测结论的可解释性，建议在评测前处理或显式绕开。

---

## 2. 逐项检查

### 2.1 stream 参数是否支持

**[代码]** 支持，链路完整：

```
ChatCompletionBody.stream            app/schemas/chat.py:26
  → to_chat_request(stream=...)      app/schemas/chat.py:67
  → ChatRequest.stream               app/providers/base.py
  → body["stream"] = ...             app/providers/openai_compat.py:26
  → 分支到 stream_response           app/api/chat.py:138
```

`stream=True` 时返回 `StreamingResponse(media_type="text/event-stream")`，并带 `cache-control: no-cache`、`x-accel-buffering: no`（`app/api/chat_stream.py:100-104`）。

### 2.2 是否传递 `stream_options.include_usage`

**[代码]** 是，且**无条件注入**：

```python
# app/providers/openai_compat.py:31-32
if request.stream:
    body["stream_options"] = {"include_usage": True}
```

注意：客户端自己传的 `stream_options` 会被**丢弃**——`ChatCompletionBody` 是白名单（`extra="ignore"`），且 `to_chat_request` 不携带该字段。见缺口 G4。

### 2.3 最后一个 Usage Chunk / 空 choices / `[DONE]`

**[代码]** 三者都处理了，且顺序正确：

```python
# app/stream/relay.py:25-42
if payload == DONE_MARKER:          # [DONE] → finished=True，不解析
    state.finished = True
    return
event = json.loads(payload)         # 非 JSON 帧直接忽略
if isinstance(event.get("usage"), dict):
    state.usage = event["usage"]    # ← 在 choices 判断之前，所以 choices=[] 的 usage 帧也能收
choices = event.get("choices")
if not isinstance(choices, list) or not choices:
    return                          # ← 空 choices 不会崩，也不会误当内容
```

关键点：**usage 的提取发生在"空 choices 提前 return"之前**，这正是 OpenAI 流式协议里最后一帧的形态（`choices: []` + `usage: {...}`）。这个顺序是对的。

`[DONE]` 常量定义在 `app/stream/sse.py:3`，单元测试 `test_done_marker_is_returned_verbatim` 覆盖了"原样透传"。

### 2.4 SSE 透传方式

**[代码]** 逐块**原样转发**，不改写、不重组：

```python
# app/stream/relay.py:60-67
async for text in chunks:
    if await request.is_disconnected():
        state.aborted = True
        return
    for payload in parser.feed(text):     # 仅用于旁路解析
        ...
    yield text.encode("utf-8")            # 原始文本直接下发
```

`SseParser`（`app/stream/sse.py`）只负责**旁路解析**（统计事件、抽 usage、拼文本），不参与转发。所以帧边界、注释行、CRLF 都不会被网关改变。

### 2.5 工具调用在流式下是否被破坏

**[代码]** 不会被破坏——因为是字节级透传，`delta.tool_calls` 的分片原样下发。

但有一个副作用：`collect_payload` 只累加 `delta.content`（`app/stream/relay.py:44-51`），**不累加 `delta.tool_calls[].function.arguments`**。后果见缺口 G5。

### 2.6 Usage 提取与计价

非流式：`usage_of()` 优先用上游 `usage`，缺失则用估算（`app/services/chat.py:150-154`、`169-174`）。

流式：`_finish()` 里

```python
# app/api/chat_stream.py:129-131
usage = (
    adapter.normalize_usage(state.usage) if state.usage is not None
    else estimated_usage(chat_request, state.text)
)
```

**没有 usage 时不是 0，是估算**，且 `usage.source == "estimated"` → 账本 `estimated=true`（`app/services/ledger_writer.py:62`）。

### 2.7 中断 / 取消时的行为

**[代码]** 三层信号，任一触发即标记中止：

| 信号 | 位置 |
| --- | --- |
| 每次循环 `await request.is_disconnected()` | `app/stream/relay.py:61` |
| `GeneratorExit` / `ConnectionError` | `app/stream/relay.py:71-73` |
| `finally` 保证收尾 | `app/api/chat_stream.py:84-98` |

收尾时：`status = "cancelled"`（若 aborted）、`incomplete=true`、`metrics.stream_cancellations` +1，**随后仍写账本并结算**（`app/api/chat_stream.py:132-148`）。

**这正好满足你那条约束**：流式中断导致 usage 缺失时，费用是**估算值**，不是零。已有测试 `test_missing_usage_falls_back_to_estimate` 覆盖非流式路径；流式路径的同类测试**目前没有**（见覆盖矩阵 B5）。

### 2.8 TTFT

**[代码]** 首帧有 content 时记录（`app/stream/relay.py:49-50`），写入账本 `ttft_ms`（`app/api/chat_stream.py:145`）。

注意：TTFT 只在**有文本内容**时记录。如果模型先返回 `role` 帧或纯 `tool_calls` 帧，TTFT 不会被记录——对工具调用型 Agent，这个字段会是空。属观测口径问题，不是缺陷。

---

## 3. 超时与取消

| 超时 | 非流式 | 流式 |
| --- | --- | --- |
| connect | ✅ `build_http_timeout` | ✅ 同 |
| TTFB（读超时） | ✅ `read=min(ttfb, idle)` | ✅ 同 |
| idle | ✅ 同上（被 TTFB 覆盖，取更小值） | ✅ 同 |
| **total** | ✅ `asyncio.timeout(total_s)`（`transport.py:58`） | ❌ **没有包裹**（`transport.py:79-84`） |

**这是缺口 G1**：一条持续滴流但永不结束的流，不会被总时长上限截断。

---

## 4. 运行时未验证项（必须实测才能确认）

以下结论**不能**从代码推出，需在评测中确认：

1. Qwen 的流式响应是否**总是**带 usage 帧（此前探针 `docs/QWEN_VERIFIED.md` Q3/Q4 显示：带 `stream_options` 有，不带也有——但那是一次性探测，不是统计）。
2. 真实网络下 `request.is_disconnected()` 在本项目 ASGI 栈里能否及时触发（测试传输不传递断开信号）。
3. 客户端中断后，上游连接是否真的被 `aclose()` 释放（`app/api/chat_stream.py:121-124` 有兜底，但未观测）。
4. 流式下 `tool_calls` 分片的实际序列（需按字节核对）。

---

## 5. 缺口清单（本次审计发现）

| ID | 缺口 | 影响 | 严重度 |
| --- | --- | --- | --- |
| **G1** | 流式无总时长上限 | 慢速滴流可长期占用连接与预算票据 | 中 |
| **G2** | 流式账本 `attempts` 恒为 1（`chat_stream.py:139`） | 发生 fallback 时观测失真 | 低 |
| **G3** | `spend_log_batch_size` / `spend_log_flush_ms` 是死配置（批量缓冲已移除） | 误导读者以为有批量写 | 低 |
| **G4** | 请求体白名单：`response_format` / `seed` / `n` / `logprobs` / `stream_options` 被静默丢弃 | Agent 场景可能改变模型行为，且**无任何报错** | **中高** |
| **G5** | 流式 `tool_calls` 的 `arguments` 不进 `state.text` | 上游不给 usage 时，output 估算为 0（低估费用） | 中 |
| **G6** | 评测用的 `chat-qwen-direct` 别名只存在于当前库，不在 `seed.py` | 别人 clone 后无法复现评测 | 中 |

G4 最值得先确认：它与流式无关，但会影响"Agent 兼容"这一组评测结论——如果测试用例用了 `response_format`，模型行为会和直连不同，而网关没有任何提示。

---

## 6. 证据索引

| 主题 | 文件:行 |
| --- | --- |
| stream 分支 | `app/api/chat.py:138-152` |
| SSE 响应头 | `app/api/chat_stream.py:100-104` |
| include_usage 注入 | `app/providers/openai_compat.py:31-32` |
| SSE 解析 | `app/stream/sse.py:12-35` |
| usage/空 choices/DONE | `app/stream/relay.py:25-51` |
| 断开与收尾 | `app/stream/relay.py:60-73`、`app/api/chat_stream.py:84-98` |
| 估算回退 | `app/api/chat_stream.py:129-131`、`app/services/chat.py:169-174` |
| 账本字段 | `app/services/ledger_writer.py:42-69` |
| 上游超时 | `app/providers/transport.py:31-39`、`58`、`79-84` |

---

# 第二部分：评测规范（v1.1）

> v1.0 → v1.1 变更依据：`docs/EVAL_REVIEW_RESPONSE.md`（外部评审裁定）
> 前置审计：`docs/STREAM_AUDIT.md`
> 状态：**规范待审，未执行任何用例，未修改业务代码**

---

## v1.1 变更摘要

| # | 变更 | 回应 |
| --- | --- | --- |
| 1 | 新增**独立计价 oracle**（禁止 import `app.usage.*`），D6 降级为一致性快照，新增 D7 | 循环论证 |
| 2 | C4/C6/实验 2/实验 4 判据全部收紧；C6 改用 `n=2` 判别 | 判据过松 |
| 3 | 新增 **P0.5 缺陷隔离**阶段，B5 前移，G4 探针优先 | 门禁顺序 |
| 4 | B2/B3/B8/C3/D2/D3/E4 拆成"上游已报告"与"上游未报告"两支 | 判据过严/不可靠 |
| 5 | E4 改用**本机黑洞 socket** 稳定触发超时；新增 E7 崩溃恢复 | 不可靠 / 缺维度 |
| 6 | A5 重定义为路由用例，与"真实 Qwen 评测"范围分离 | 范围歧义 |
| 7 | 成本按 token 假设、重试、人工时间重算 | 估算不可信 |
| 8 | 新增**声明边界表** | 防止过度表述 |

---

## 0. 原则

1. **主证据只来自真实 Qwen**；mock 仅用于"真实不可控"场景（如稳定 5xx），且必须标注 `supplementary`。
2. **独立 oracle 原则**：任何"账单正确"的结论，必须由**不导入网关计价代码**的实现验证。`reconcile.py` 复用同一函数，只能证明自洽，不能证明正确。
3. **双向对应原则**：涉及账本的用例，必须做**请求 ID 级**双向核对（每个 200 恰有 1 条账本；每条账本恰有 1 个 200），禁止只用聚合数比较。
4. **区分上游与网关**：判据是 `error.code` + 账本 `provider` 字段，不是 HTTP 状态码。
5. **Usage 缺失不得假定为 0**：必须落入 `estimated=true` 且估算值可被独立估算器复核。
6. **不重复已有充分证据的逻辑**（见 `TEST_COVERAGE.md` 第 3 节）。
7. **不改业务代码**；需改配置的用例只改数据库行，且记录原值并在结束时回滚。

---

## 1. 评测环境

| 项 | 要求 |
| --- | --- |
| 网关 | 本地 `uvicorn` 单进程；`MINI_GW_RATE_LIMIT_RPM` 调高避免自限流 |
| 上游 | 百炼 `compatible-mode`，模型 `qwen3.8-flash` |
| 模型别名 | **必须固化进 `seed.py`**：`chat-qwen`（单部署，qwen）/ `chat-qwen-failover`（deepseek 主 + qwen 备） |
| 价格行 | `provider=qwen`、`CNY`、`0.8 / 0.1 / 2.7` 元每百万 |
| 超时桩 | 本机"黑洞" TCP 服务：`accept()` 后**不回任何字节**，用于稳定触发 TTFB 超时（网络层桩，非 mock provider） |
| 数据留存 | 原始上游响应 JSON 落 `docs/fixtures/eval/<case>-<rid>.json`；账本导出为 CSV |
| 密钥 | 只从 `.env` 读；任何输出不得包含密钥 |

---

## 2. 观测与数据留存

每个用例必须留存三份数据，缺一不可：

| 数据 | 来源 | 用途 |
| --- | --- | --- |
| `raw_upstream` | 直连厂商的**同 payload** 响应（非流式）或客户端截获的 SSE 帧（流式） | 提供真实 token 基准 |
| `ledger` | `spend_logs` 对应行 | 网关记录 |
| `oracle` | `scripts/eval/oracle.py` 输出 | 独立计算 |

**oracle 约束**（用 AST 检查强制，复用 `test_layering` 思路）：

- 禁止 import `app.usage.*`、`app.services.*`
- 可以读 `price_versions` 表的**数值列**（配置，不是算法）
- 公式在 oracle 内部独立实现：`ceil((in-miss×P_in + cached×P_cached + out×P_out) × peak_bp / (1e6 × 1e4))`

---

## 3. A 组：基础请求与路由（6 Case）

| ID | 输入 | 预期 | 观测 | 失败判据 |
| --- | --- | --- | --- | --- |
| **A1** | `chat-qwen`，单轮短问，`max_tokens=16` | 200；content 非空；`usage.prompt_tokens>0` | `status` `usage` `rid` `ledger` | 非 200；usage 缺失；无账本行；`ledger.provider != qwen` |
| **A2** | `model=no-such-model` | 404 `model_not_found`；账本 `rejected`、`provider` 空 | `status` `code` `ledger` | 5xx；或无账本行 |
| **A3** | platform key 调 `chat-think`（只授权 research） | 403 `model_not_allowed` | `status` `code` `ledger` | 200 |
| **A4** | `GET /v1/models` | `data[].id` == 该团队授权集合 | 响应体 | 出现未授权别名 |
| **A5** | 调 `chat-fast`（deepseek 主、qwen 备） | 账本 `provider=deepseek`、`attempts=1` | `ledger` | 落到 qwen（主部署被误判不可用） |

> **A5 范围说明**：本条只验证**路由优先级**，与"本轮用真实 Qwen"无关。若 P0 探测发现 DeepSeek 不可用（余额/网络），本条**跳过并记录**，不得改用 Qwen 顶替结论。

| **A6** | 两 org 同名别名各自调用 | 都 200；账本 `org_id` 各自正确 | `ledger.org_id` | 一方命中对方部署 |

---

## 4. B 组：流式与 Usage（9 Case）

| ID | 输入 | 预期 | 失败判据 |
| --- | --- | --- | --- |
| **B1** | `stream=true`，问句**必须产生文本** | 200；`text/event-stream`；≥2 帧；以 `data: [DONE]` 结束 | 非 SSE；无 `[DONE]`；帧被改写 |
| **B2** | 同 B1（保证产生文本首帧） | 账本 `ttft_ms` 非空且 < 总耗时 | 为空；或 ≥ 总耗时 |
| **B2b** | 纯工具调用流（`tools` + 要求先调工具） | 记录 `ttft_ms` 实际值；**为空属已知行为（G9），不判失败** | 仅记录，不设失败条件 |
| **B3a** | 同 B1，**若**末帧 `choices=[]` 且含 usage | 账本 token 与末帧 usage 完全一致；`estimated=false` | 不一致 |
| **B3b** | 同 B1，**若**末帧不含 usage | 账本 `estimated=true` 且 token>0；计入"usage 缺失率" | `estimated=false` 且 token=0；或账本 0 费用 |
| **B4** | 同 B1 | `ledger.cost_micros` == **oracle 输出**（不是网关公式） | 差 1 微元以上 |
| **B5** | 收到首帧后 300ms 主动断开 | 见下方 7 项 | 任一未满足 |
| **B6** | 客户端不传 `stream_options` | 客户端侧末帧**带 usage**，且与账本一致 | 末帧无 usage 且账本 `estimated=false` |
| **B7** | base_url 指向死端口，`stream=true` | 502 `upstream_error`；响应为 JSON；账本 `failed` | 200 SSE |
| **B8** | 同 B1，抓完整字节 | `[DONE]` 前 usage 帧 ≤1 个；其余帧 `choices` ≥1 | 多个 usage 帧 |

### B5 判据（重写，7 项全过才算通过）

| # | 检查 | 观测 |
| --- | --- | --- |
| 1 | 断开被检测 | 账本 `status=cancelled` |
| 2 | 上游连接释放 | 网关日志无 `stream.close_failed`；随后 3 次正常请求均 200 |
| 3 | 账本标记 | `incomplete=true` |
| 4 | 缺 usage 时进估算 | `estimated=true` **且** `input_tokens>0` **且** `output_tokens≥0` |
| 5 | 估算值合理 | 与独立估算器（同算法独立实现）偏差 ≤30% |
| 6 | 票据最终状态 | Redis `reserved` 回落到 0（或该票已结算） |
| 7 | 不重复结算 | 重复收尾后 `reserved` 不再变化（连测 2 次） |

---

## 5. C 组：Tool Calling（6 Case）

| ID | 输入 | 预期 | 失败判据 |
| --- | --- | --- | --- |
| **C1** | `tools=[get_weather]`，问上海天气 | `finish_reason=tool_calls`；`function.name=get_weather`；arguments 可解析 | 无 tool_calls；arguments 不可解析 |
| **C2** | 回传 `role=tool` + `tool_call_id` + 结果 | 200；返回最终答案且不再调工具 | 再次返回 tool_calls；或 400 |
| **C3** | `tool_choice=required` | **只验证网关是否如实转发**：若上游 200 → 必有 tool_calls；若上游 400 → 记录"厂商不支持"，**不计入网关通过项** | 网关把上游 400 变成 5xx |
| **C4** | 设计为**必须两工具**的问题（先查天气再查 AQI） | `{tool_calls.name}` ⊇ `{get_weather, get_air_quality}`；连跑 3 次统计命中率 | 3 次均只调 1 个工具时，记为"模型行为未覆盖"，**不判网关失败**，但须如实记录 |
| **C5** | 流式 + tools，抓原始帧 | `delta.tool_calls` 分片出现；按 `index` 可拼出完整 arguments | 拼装失败 |
| **C6** | `n=2` + 直连/经网关对比 | 直连返回 **2 个 choices**，网关返回 **1 个** → 证明 `n` 被丢弃（G4 确认） | 两者返回相同 choices 数（说明字段未被丢弃） |

> C6 的期望是**暴露缺陷**。若网关意外返回 2 个 choices，说明 G4 已在别处修好，应更新缺口清单。

---

## 6. D 组：计费与预算（7 Case）

| ID | 输入 | 预期 | 失败判据 |
| --- | --- | --- | --- |
| **D1** | 非流式单轮 | `ledger.cost_micros` == **oracle**（独立实现） | 差 1 微元以上 |
| **D2a** | 长前缀连发两次，**若**上游报告 `cached_tokens>0` | 账本 `cached_tokens` 与上游一致，且按缓存单价计费 | 未记录；或按未命中价 |
| **D2b** | 同上，**若**上游未报告缓存 | 记录"未命中"；不判失败 | 仅记录 |
| **D3a** | 触发思考模式，**若** `reasoning_tokens>0` | 账本 `reasoning_tokens` ⊆ `output_tokens`，按输出价 | 超集；或未记录 |
| **D3b** | **若**无 reasoning 字段 | 判"未覆盖"，不判失败 | 仅记录 |
| **D4** | 团队预算调到极小值 | 429 `budget_exceeded`；账本 `rejected`、`cost=0`、`provider` 空 | 200；或产生上游调用 |
| **D5a** | 函数级重复结算 | 第二次返回"已结算"，`reserved` 只释放一次 | 扣两次 |
| **D5b** | **端到端**重复收尾（模拟响应重放） | 同一 `request_id` 不产生第二条账本；`reserved` 最终为 0 | 双账本；或额度未释放 |
| **D6** | `reconcile.py` | `discrepancies: 0`（**仅一致性快照**，不作为正确性证据） | 任何差异 |
| **D7** | **独立 oracle 对账**：30 条真实样本逐条比对 | `raw usage` == `ledger tokens`；`oracle cost` == `ledger cost`；不一致条数 = 0 | 任一不一致 |

---

## 7. E 组：故障与容错（7 Case）

| ID | 输入 | 预期 | 失败判据 |
| --- | --- | --- | --- |
| **E1** | DeepSeek 两个部署 base_url 改死端口，调 `chat-qwen-failover` | 200；账本 `provider=qwen`、`attempts>=2` | 5xx；或仍记 deepseek |
| **E2** | 无效 Qwen key | 502 `upstream_error`；账本 `failed` | 200；或账本 provider 空 |
| **E3** | 真实上游 5xx | **不可控，不列入主证据**；如需覆盖仅用 mock 并标 `supplementary` | — |
| **E4** | base_url 指向**本机黑洞 socket**，ttfb=2s | 504 `upstream_timeout`；账本 `failed`；耗时 ≈ 2s（±1s） | 返回 200；或 502；或耗时偏离 >1s |
| **E5** | E1 基础上连发 5 次 | 达到阈值后 503 `no_healthy_deployment`；此后上游调用数不再增长 | 持续打上游；或 500 |
| **E6** | (a) 网关错误 key (b) 上游 401 | (a) 401 `invalid_api_key`（无 provider 字段）(b) 502 `upstream_error` | 两者 code 相同 |
| **E7** | 预扣后 kill -9 网关，重启，等 TTL（设 `MINI_GW_RESERVE_TTL_S=2`） | 票据被清扫，`reserved` 回 0；账本无该请求行 | 额度永久占用；或产生幽灵账本 |

---

## 8. 阶段门禁与成本

| 阶段 | 内容 | 真实调用 | 费用(¥) | 人工(h) | 门禁（不通过即停） |
| --- | --- | --- | --- | --- | --- |
| **P0** | 环境：`chat-qwen` 入 seed、价格行、1 次冒烟 | 1 | ≈0 | 0.5 | 别名/价格缺失 |
| **P0.5** | 缺陷隔离：C6（3 次）、B5 小样本（2 次）、C5 流式工具（1 次） | ~8 | ≈0 | 0.3 | 若 G4/G5 确认 → 先修或标记基线 |
| **P1** | A1–A5 | ~8 | ≈0 | 0.2 | 账本缺失 |
| **P2** | D1、D2a/b、D3a/b、D5a/b、D7 + 实验 1（30 条） | ~45 | ≈0.01 | 0.5 | **token/cost 任一不一致 → 全停** |
| **P3** | B1–B4、B6、B8（含 B2b、B3a/b） | ~14 | ≈0 | 0.4 | usage 丢失或非 SSE |
| **P4** | C1–C5 | ~15 | ≈0 | 0.4 | tools 透传失败 |
| **P5** | E1、E2、E4、E5、E6（含 DB 改回滚） | ~25 | ≈0 | 0.6 | 错误归属混乱 |
| **P6** | E7 + 实验 2（3 轮）、实验 3（6 路径）、实验 4（5 档×100 + 4 worker×100） | ~900 | ≈0.15 | 1.5 | 漏账/重复账/预算超额 |

**总计**：约 **1000 次**真实调用、**≈0.2 元**、人工 **≈4.4 小时**。

口径假设：单轮 40/30 tokens；Agent 两轮约 700/350；流式 40/60；失败重跑按 1.2 倍计入。

---

## 9. 声明边界（写入 README 前必须对照）

| 能力 | 可声称 | 不可声称 |
| --- | --- | --- |
| 流式 | SSE 透传、usage 收集、中断估算 | 总时长上限（G1）、流式工具费用估算完整（G5） |
| 请求兼容 | 已支持字段见 schema | 完整 OpenAI 兼容（G4） |
| 计费 | 整数微元、峰谷、分档、落盘前返回 | 正确性已验证（需 P2/D7） |
| 容错 | 断路器状态机、跨厂商实测 | 流式 total timeout、attempts 精确（G2） |
| 多租户 | SQL/HTTP 层 6 条路径 | 真实上游端到端验收（实验 3） |

---

## 10. 不在本次范围

- 多机、K8s、消息队列
- 24 小时长稳（已有 7 分钟版本）
- 重复单测已覆盖的纯逻辑
- 修复任何缺口（另开一轮）

---

# 第三部分：测试覆盖矩阵

> 快照：commit `4b5954a`，`python -m pytest -q` = **215 passed**
> 目的：确认哪些证据已经充分、哪些必须靠真实上游评测补，避免重复执行。

---

## 1. 测试资产总览

| 文件 | 用例数 | 覆盖目标 | 证据强度 |
| --- | --- | --- | --- |
| `tests/unit/test_pricing.py` | 6 | 计价公式、缓存/推理不重复计费、向上取整 | **强**（纯函数，参数化） |
| `tests/unit/test_peak_pricing.py` | 9 | 峰谷窗口边界、周末、乘数先于取整、预扣也按峰价 | **强** |
| `tests/unit/test_sse.py` | 7 | 帧重组、`[DONE]`、CRLF、注释行、多行 data | **强** |
| `tests/unit/test_auth.py` | 9 | 密钥前缀/哈希、Bearer 解析、吊销与过期区分、LRU 缓存 | **强** |
| `tests/unit/test_errors.py` | 7 | 错误码映射、provider 覆盖、重试决策、消息脱敏 | **强** |
| `tests/unit/test_fallback.py` + `test_selector.py` | 9 | 同 tier 优先级、权重洗牌、候选完整性 | **强** |
| `tests/unit/test_quota_keys.py` | 5 | 日/月窗口 key 生成与翻转 | **强** |
| `tests/unit/test_security.py` | 3 | SSRF 形态、环回开关 | **强** |
| `tests/unit/test_qwen_adapter.py` | 5 | 嵌套 usage 解析、clamp、Bearer 头 | **强** |
| `tests/unit/test_ollama_adapter.py` | 9 | 无凭证不发头、`stream_options` 注入、usage 归零 | **强** |
| `tests/unit/test_tools_passthrough.py` | 3 | `tools`/`tool_choice` 进上游 body、`tool_calls` 消息不被剥离 | **中**（只验构造，未验真上游） |
| `tests/unit/test_generic_provider.py` | 5 | 未注册 provider 回退通用适配器 | **强** |
| `tests/unit/test_layering.py` | 50 | `app/store/` 外禁止构造 SQL | **强**（含变异验证） |
| `tests/integration/test_chat_api.py` | 13 | 端到端（**mock 上游**）：200/404/403/413/502、流式顺序、账本先于响应、账本失败 500、重复 request_id 不双记、usage 缺失回退估算、fallback | **中**（逻辑对，上游是 mock） |
| `tests/integration/test_quota.py` | 8 | 预扣上限、结算退款、幂等、过期释放、200 并发/50 额度、限流 | **强** |
| `tests/integration/test_breaker.py` | 6 | 三态、阈值、半开单探、冷却递增与封顶、成功复位 | **强** |
| `tests/integration/test_tenant_isolation.py` | 6 | 跨 org 别名、同名归属、无授权 403、借用凭证、吊销/过期 | **强**（SQL/HTTP 层） |
| `tests/integration/test_metrics.py` | 4 | 业务指标存在与递增 | **强** |
| `tests/probe/probe_system.py` | — | 手工探测脚本（需环境变量，非 pytest 用例） | 非自动化 |

---

## 2. 评测用例 → 现有证据

| 用例 | 现有证据 | 强度 | 是否需要真实上游重跑 |
| --- | --- | --- | --- |
| A1 非流式 200 | `test_success_writes_priced_ledger_row` | 中 | **需要**（真实 usage） |
| A2 未知模型 404 | `test_unknown_model_returns_404_not_500` | 强 | 否 |
| A3 无授权 403 | `test_model_without_access_returns_403` | 强 | 否 |
| A4 模型列表隔离 | `test_models_endpoint_lists_only_granted_aliases` | 强 | 否 |
| A5 优先级路由 | `test_fallback` / `test_selector`（单测） | 中 | **需要**（真实账本 provider） |
| A6 同名别名归属 | `test_tenant_isolation::test_2` | 强 | 否（实验 3 再确认响应码） |
| B1 SSE 形态 | `test_streaming_returns_sse_ordering`（mock） | 中 | **需要** |
| B2 TTFT 记录 | **无断言** | 无 | **需要** |
| B3 末帧 usage | **无断言** | 无 | **需要** |
| B4 流式计费 | `test_pricing` 公式强；端到端无 | 中 | **需要** |
| B5 中断计费 | **无** | 无 | **需要（新增）** |
| B6 include_usage 注入 | `test_ollama_adapter::test_streaming_asks_for_usage_in_the_final_frame` | 强 | 否 |
| B7 开流失败 | **无** | 无 | **需要（新增）** |
| B8 帧顺序 | `test_sse` 解析层强 | 强 | 部分（真实厂商帧序需确认） |
| C1 工具调用透传 | `test_tools_passthrough`（body 构造） | 中 | **需要** |
| C2 两轮对话 | **无端到端** | 无 | **需要** |
| C3 `tool_choice=required` | **无** | 无 | **需要** |
| C4 多工具 | **无** | 无 | **需要** |
| C5 流式 tool_calls | **无** | 无 | **需要** |
| C6 白名单探针 | **无** | 无 | **需要（预期暴露缺口 G4）** |
| D1 账单一致 | `test_success_writes_priced_ledger_row` + 公式单测 | 中 | **需要** |
| D2 缓存计价 | `test_cached_tokens_are_not_billed_twice`（公式） | 中 | **需要**（真实缓存命中） |
| D3 推理 token | `test_reasoning_tokens_are_not_billed_twice` | 强 | 否（公式已证） |
| D4 预算耗尽 | `test_quota` 多项 | 强 | 否 |
| D5 结算幂等 | `test_settle_is_idempotent` | 强 | 否 |
| D6 对账 | 人工跑过（`SOAK.md` 记录 0 差异） | 中 | 否（可再跑一次作快照） |
| E1 跨厂商切换 | `scripts/demo_failover.py`（手工，已验证） | 中 | 否（脚本可复现，建议纳入评测记录） |
| E2 无效上游 key | **无** | 无 | **需要** |
| E4 上游超时 | **无** | 无 | **需要** |
| E5 断路器端到端 | `test_breaker` 状态机强；端到端无 | 中 | **需要** |
| E6 错误归属区分 | `test_errors` 映射表 | 强 | 部分（需在真实 401 下确认） |

---

## 3. 已充分、本轮不重复执行

以下 6 类证据足以支撑结论，**评测阶段不再重复跑**：

1. 计价公式与取整（`test_pricing`、`test_peak_pricing`）
2. SSE 解析与 `[DONE]`（`test_sse`）
3. 密钥解析、吊销、过期、缓存（`test_auth`）
4. 错误码映射与重试决策（`test_errors`）
5. 预算原子性：200 并发 / 50 额度、结算幂等、过期释放（`test_quota`）
6. 断路器状态机（`test_breaker`）、租户隔离 SQL 层（`test_tenant_isolation`）

---

## 4. 结构性发现

| 发现 | 含义 |
| --- | --- |
| 集成测试的 13 个用例**全部走 mock 上游** | "真实上游"这一维度在自动化测试里是**空白** |
| 流式相关自动化只有 1 个（顺序断言） | 流式是本项目最复杂的路径，却是测试最薄的地方 |
| `tests/probe/probe_system.py` 不是 pytest 用例 | 已有手工探测能力，但未纳入回归 |
| 50 个 layering 用例是结构性检查 | 计入 215 但非业务行为，引用测试数时应说明 |

其中前两条正是本次评测要补的：**真实上游**（A/C/E 组）与**流式深度**（B 组）。

---

# 第四部分：缺口清单（含评审新增 G10/G11）

> 来源：只读审计（`STREAM_AUDIT.md`）+ 测试盘点（`TEST_COVERAGE.md`）+ 评测规范（`GATEWAY_EVALUATION_SPEC.md`）
> 状态：**仅记录，未修改任何代码**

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

---

# 第五部分：对上一轮评审的逐条裁定与反驳

> 评审来源：外部模型对 `docs/EVAL_PACKAGE.md` 的严格评审
> 本文档只做裁定与变更说明，修订后的规范见 `docs/GATEWAY_EVALUATION_SPEC.md`
> 状态：**未执行任何用例，未修改业务代码**

---

## 1. 总裁定

| 评审要点 | 裁定 | 说明 |
| --- | --- | --- |
| ①计费验证存在循环论证 | **接受（最严重）** | D1/D6/实验 1 确实缺少独立 oracle；`reconcile.py` 复用网关同一计价函数，是"同一函数算两遍" |
| ②失败判据过松（C4/C6/实验2/实验4） | **接受** | 四条全部重写，且 C6 给出可观测的判别字段（`n=2`） |
| ③门禁顺序不合理、缺陷污染后续 | **接受** | 新增 P0.5「缺陷隔离」阶段，B5 前移，G4 探针优先 |
| ④缺维度（取消+票据生命周期、崩溃恢复、重试幂等、请求 ID 级完整性） | **接受（多 worker 一项部分接受）** | 见第 3 节反驳 B |
| ⑤成本/耗时估算不可信 | **接受** | 补 token 假设、重试口径、人工时间三项 |
| ⑥严重度排序（G1 被低估、G7 不只是测试缺口） | **接受** | G1 升为「中高」，G7 升为「高」并绑定 B5 |
| ⑦"把代码存在写成能力已验证" | **部分接受** | 第 1–5 项在包内**已列为缺口 G1–G5**，非声称已实现；但承认 README/简历层面有过度表述风险，新增「声明边界表」 |
| ⑧B2/B3/B8/C3/D2/D3/E4 判据过严或不可靠 | **接受（B3/B8 部分反驳）** | 见第 3 节反驳 A |
| ⑨A5 与"本轮用 Qwen"范围冲突 | **接受（好 catch）** | A5 重定义为「路由优先级」用例，与"真实 Qwen 评测"分开标注 |

---

## 2. 逐条变更（v1.0 → v1.1）

### 2.1 独立 oracle（回应 ①）

**问题**：v1.0 的 D1 说"与手算一致"，但没定义手算实现；D6 的 `reconcile.py` 直接 `import compute_cost_micros`——与网关同一函数、同一价格表、同一舍入。**它只能发现"价格版本解析错、峰谷窗口错、币种混"，发现不了"公式错"或"token 记错"。**

**修订**：
- 新增 `scripts/eval/oracle.py`，**禁止 import `app.usage.*`**（用 AST 检查强制，复用 `test_layering` 的思路）；
- 价格来源：直接读 `price_versions` 表的数值列（这是配置，不是算法），公式在 oracle 里独立实现；
- token 来源：**原始上游响应 JSON**，落盘 `docs/fixtures/eval/`，与账本无关；
- 三方比对：`raw usage` ↔ `ledger tokens` ↔ `oracle cost`，任一不一致即失败；
- D6 降级为「一致性快照」（只证明账本列与公式自洽），新增 **D7 独立 oracle 对账** 作为真正的账本正确性证据。

### 2.2 判据收紧（回应 ②）

| 用例 | v1.0 | v1.1 |
| --- | --- | --- |
| **C4** | `tool_calls ≥ 1` | 问题设计为必须两工具；要求 `{name}` ⊇ `{weather, aqi}`；连续 3 次统计命中率，未命中记为「模型行为」而非网关失败，但必须如实记录 |
| **C6** | 比较两边是否都输出 JSON | 改用 `n=2` 判别：直连返回 2 个 `choices`，网关（白名单无 `n`）返回 1 个 → **直接证明字段被丢弃**；另加 `seed`/`response_format` 探针 |
| **实验 2** | 账本行数 == 轮数 | 每轮校验：`tool_call_id` ↔ `role=tool` 消息 ↔ 下一轮 prompt 出现；每轮 cost > 0；无重复 `request_id`；逐轮 cost 之和 == 汇总 |
| **实验 4** | 200 数 == 账本行数 | 双向逐 ID 核对：①每个 200 恰有 1 条账本；②每条账本恰有 1 个 200；③重复 `request_id` = 0；④非 200 请求的账本 status 必须 ∈ {rejected, failed}；⑤预算 spent == 独立汇总 |

### 2.3 门禁重排（回应 ③）

**v1.0**：P1 基础 → P2 计费 → P3 流式 → P4 工具 → P5 故障 → P6 中断+并发

**v1.1**：

| 阶段 | 内容 | 为什么提前 |
| --- | --- | --- |
| **P0** | 环境：`chat-qwen` 固化进 seed、价格行、一次冒烟 | 不变 |
| **P0.5** | **缺陷隔离**：G4 探针（`n=2`，3 次）、B5 中断小样本（2 次）、G5 确认（构造流式工具调用） | **新增**：先用最低成本确认已知缺陷是否污染后续 |
| **P1** | A1–A5（+ A4） | 只读、无风险 |
| **P2** | **独立 oracle 计费**：D1'、D2'、D3'、D7 + 实验 1 | 计费是核心，且必须有独立 oracle 才继续 |
| **P3** | 流式：B1–B4、B6'、B8' | 依赖 P2 的计费基线 |
| **P4** | 工具：C1–C5 | 依赖 P3 的流式结论 |
| **P5** | 故障：E1、E2、E4'、E5、E6 | 需改 DB，放在结论稳定后 |
| **P6** | 多租户 + 并发梯度（实验 3、4）；崩溃恢复（新 E7） | 成本最高，最后 |

**B5 从 P6 前移到 P0.5**（小样本）+ P6（完整 7 项判据）。

### 2.4 判据过严的修正（回应 ⑧，接受部分）

| 用例 | 问题 | v1.1 |
| --- | --- | --- |
| **B2** | 纯 tool_calls 流 TTFT 为空（已知口径） | 明确 B2 输入必须产生**文本首帧**；另设 B2b 记录"纯工具流 TTFT 为空"为已知行为 |
| **B3/B8** | 假设 Qwen 一定返回 usage 帧 | 拆成两支：**若**末帧含 usage → 比对；**若不含** → 不允许判失败，转为 `estimated=true` 且 token > 0（并计入"usage 缺失率"统计） |
| **C3** | 厂商 400 也被记为"不支持" | 明确：C3 只验证**网关是否如实转发**；厂商不支持 = 兼容性观察，不计入网关通过项 |
| **D2** | 要求 `cached_tokens>0` 必然出现 | 拆两支：①**若**上游报告 cached>0 → 网关必须按缓存价；②是否命中属上游行为，不得判失败 |
| **D3** | 要求 reasoning>0 | 同上拆两支：字段存在时校验 ⊆ output 且按输出价；不产生时判"未覆盖"而非失败 |
| **E4** | `ttfb=1ms` 不稳定 | 改为**本机黑洞 TCP 服务**（accept 后不回包）作为 base_url → 稳定触发 TTFB 超时；这是网络层桩，不是 mock provider |

### 2.5 范围澄清（回应 ⑨）

A5 的歧义来自我：背景写"DeepSeek 主、Qwen 备"，而本轮评测主用 Qwen。

**v1.1 明确**：
- A5 的目标是**路由优先级**，不是"评测 Qwen"；它用 `chat-fast` 观察账本 `provider=deepseek`，属于**路由断言**。
- 本轮所有其它用例走 `chat-qwen`（独立别名），与 `chat-fast` 的路由拓扑无关。
- 若在 P0.5 发现 DeepSeek 不可用（余额/网络），A5 降级为"跳过并记录"，不得改用 Qwen 顶替结论。

---

## 3. 三条反驳（有代码依据）

### 反驳 A：B3/B8 不是自证——客户端收到的是网关**原样转发**的字节

评审说"注入成功和解析成功都发生在同一套网关逻辑里"。这对 **B6 成立**（B6 只看账本自己的 `estimated` 标记），但**对 B3/B8 不成立**。

依据：`app/stream/relay.py:67` 是 `yield text.encode("utf-8")`——**原始文本直接下发，不经 JSON 反序列化再序列化**。`collect_payload` 只旁路解析，不参与转发。

所以"客户端观测到的末帧 usage" 与 "账本" 是两个独立来源：
- 前者是**网关对外发出的字节**（客户端可独立截获、可被任何第三方工具验证）；
- 后者是**网关内部写入的记录**。

这属于"外部可观测 vs 内部记录"的对比，不是自证。真正缺的是**上游字节本身**（网关收到的），那需要抓包或加 tap——我在 v1.1 里把它单列为"未覆盖项"，而不是假装 B3 能证明。

**B6 按评审意见改写**：不再看 `estimated` 标记，改为"客户端侧末帧是否带 usage + 上游直连同一 prompt 是否带 usage"两路对照。

### 反驳 B：多 worker 并非完全未验证

评审 Q1 说"缺多 Worker 下 Redis/数据库交互的实际行为"。**部分不成立**：

`docs/BENCH.md` 2.4 已有实测：

| workers | RPS | 错误 |
| --- | --- | --- |
| 1 | 64.4 | 0 |
| 2 | 114.9 | 0 |
| 4 | 127.9 | 0 |

4 worker 下 0 错误，说明预算 Lua、限流、断路器、并发槽位在**多进程间无本地状态冲突**。

**但评审的核心担忧成立**：那是压测（mock 上游、6–8 秒），不是**长稳 + 账本一致性**。所以 v1.1 在 P6 加一条：4 worker 下跑 100 次真实请求，校验请求 ID ↔ 账本双向一致、预算 counter 与账本汇总一致。

### 反驳 C："把代码存在写成能力已验证"的 1–5 项，在包内本就是缺口

评审第 4 节 A 列了 5 条"不能按已实现描述"：流式无总时长、流式 tool_calls 估算不完整、请求体兼容性不完整、attempts 恒为 1、TTFT 对工具流不完整。

**这 5 条在 `STREAM_AUDIT.md` 第 5 节里分别编号为 G1、G5、G4、G2、G9，没有任何一条被写成"已实现"。** 评审把它们列出来是对的，但归因为"文档把代码存在写成能力已验证"不准确——包内的表述是缺口清单。

**不过这条批评在别处成立**：`README.md` 与简历稿里确实有"完整 OpenAI 兼容""流式已支持"这类概括性表述，容易被读成"全部能力已验证"。因此 v1.1 新增**声明边界表**（见下），并要求 README 同步。

---

## 4. 新增：声明边界表（防止过度表述）

| 能力 | 可声称 | 不可声称 |
| --- | --- | --- |
| 流式 | 已实现 SSE 透传、usage 收集、中断计费估算 | ❌ 总时长上限（无）、❌ 流式工具调用费用估算完整（G5） |
| 请求兼容 | 已支持 model/messages/stream/max_tokens/temperature/top_p/std/stop/tools/tool_choice | ❌ 完整 OpenAI 兼容（G4：`n`/`seed`/`response_format`/`logprobs` 被丢弃） |
| 计费 | 整数微元、峰谷倍率、缓存/推理分档、落盘前返回 | ❌ 账单正确性已验证（需 P2 的独立 oracle） |
| 容错 | 三态断路器状态机、同 tier 切、跨厂商实测 | ❌ 流式 total timeout、❌ attempts 精确（G2） |
| 多租户 | 6 条越权路径在 SQL/HTTP 层验证 | ❌ 真实上游下的端到端验收（实验 3 未做） |

---

## 5. 成本口径（回应 ⑤）

v1.0 的"700 次 / 1 元 / 3 小时"没有说清假设。v1.1 明确：

| 假设 | 取值 |
| --- | --- |
| 非流式单轮 | 约 40 prompt + 30 completion tokens |
| 流式单轮 | 约 40 + 60（含推理） |
| Agent 两轮 | 约 700 + 350 |
| 失败重跑 | 每用例最多 2 次，按 1.2 倍计入 |
| 人工时间 | 环境准备 0.5h + 每阶段复核 0.3h + 故障回滚 0.3h |
| 单价 | Qwen flash：¥0.8 / ¥2.7 每百万 token |

按此重算见 v1.1 第 8 节表格（含人工时间分列）。

---

## 6. 本次没有做的

- 未执行任何用例（遵守"暂不跑 700 次"）
- 未修改业务代码
- 未修改 README/简历（声明边界表的同步是后续动作，需你确认）