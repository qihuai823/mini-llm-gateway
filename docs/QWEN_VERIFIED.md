# Qwen（阿里云百炼）行为实测

> 数据来源：真实调用 `https://dashscope.aliyuncs.com/compatible-mode/v1`，2026-12-10。
> 原始响应保存在 `docs/fixtures/qwen/`，用 `python scripts/probe_qwen.py` 可以重跑。

---

## 1. 六项结论

| # | 项 | 结果 | 对网关的影响 |
| --- | --- | --- | --- |
| Q1 | `/models` | HTTP 200，**197 个模型**（其中 123 个 qwen） | 模型列表按 key 的权限返回，不能假设固定集合 |
| Q2 | 非流式 usage | `prompt_tokens=68`、`completion_tokens=32`、`total_tokens=100` | 与 OpenAI 字段一致 |
| Q3 | 流式 + `stream_options` | 21 个事件，最后一个带完整 usage | 网关注入的参数被接受 |
| Q4 | 流式**不传** `stream_options` | **仍然带 usage**（24 个事件） | 与 DeepSeek 不同：DeepSeek 不传就没有 usage |
| Q5 | 工具调用 | HTTP 200，1 个 `tool_calls`，`finish_reason=tool_calls` | Agent 工具调用可用 |
| Q6 | 未知模型 | **HTTP 404**（DeepSeek 是 400） | 错误映射不能按状态码硬编码 |

---

## 2. usage 字段的实际结构

```json
{
  "prompt_tokens": 68,
  "completion_tokens": 32,
  "total_tokens": 100,
  "prompt_tokens_details": {"cached_tokens": 0, "text_tokens": 68},
  "completion_tokens_details": {"reasoning_tokens": 28, "text_tokens": 32}
}
```

三个要点：

1. **缓存命中在 `prompt_tokens_details.cached_tokens`**，DeepSeek 是顶层 `prompt_cache_hit_tokens`。
2. **推理 token 在 `completion_tokens_details.reasoning_tokens`**，与 DeepSeek 同构。
3. `qwen3.8-flash` **默认开思考模式**：一次"回复一个词"的请求产生了 28 个推理 token。这会直接体现在费用和延迟上。

网关的 `OpenAICompatibleAdapter.normalize_usage` 同时读两种结构，并对两个子集做 clamp（`cached ≤ input`、`reasoning ≤ output`），所以两个厂商共用一份实现。

---

## 3. 价格（CNY / 百万 token）

来源：<https://help.aliyun.com/zh/model-studio/qwen3-8-flash>，华北2（北京），原价。

| 计费项 | 价格 |
| --- | --- |
| 输入 | 0.8 元 |
| 输出 | 2.7 元 |
| 输入（缓存命中） | 0.1 元 |

没有峰谷区分，所以价格行的 `peak_multiplier_bp` 留空。

---

## 4. 跨厂商故障切换（这是接 Qwen 的真正目的）

`scripts/demo_failover.py` 把 DeepSeek 的两个部署都指向一个不可达地址，然后发真实请求：

```
== 正常情况 ==
HTTP 200
ledger: ('chat-fast', 'deepseek', 'deepseek-flash', 1, 'success', 15, 'USD')

== DeepSeek 两个部署均不可达 ==
HTTP 200
ledger: ('chat-fast', 'qwen', 'qwen3.8-flash', 3, 'success', 155, 'CNY')
```

**`attempts=3`** 表示前两个 DeepSeek 部署各失败一次，第三次落到 Qwen 并成功。账本如实记录了 `provider=qwen` 和币种 `CNY`。

在此之前，"跨厂商切换"只有 mock 能验证；现在是真实 HTTP + 真实厂商。

---

## 5. 已知差异与限制

| 项 | 说明 |
| --- | --- |
| 币种不同 | DeepSeek 收 USD，Qwen 收 CNY，账本按行记录币种，但**跨厂商的总额会把两种币种相加**，见 `docs/PRICING.md` |
| 默认思考模式 | `qwen3.8-flash` 默认产生推理 token，同样的提示词成本高于 DeepSeek flash |
| 错误码不同 | 未知模型 404 vs 400，映射表不能只看状态码 |
| 流式 usage 更宽松 | 不传 `stream_options` 也给 usage，这不是所有厂商的通例 |
| 限流策略 | 百炼按账号月消费动态限流，网关看到的只是上游 429 |
