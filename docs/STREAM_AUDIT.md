# 流式链路审计（只读）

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
