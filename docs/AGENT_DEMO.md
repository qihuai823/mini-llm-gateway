# Agent 接入演示

> 目的：证明这个网关能被**真正的 Agent 应用**接入，而不是一个孤立的后端服务。
> 这个演示是评审建议的第 3 天任务，也直接暴露了一个会挡住所有 Agent 的缺口（见第 5 节）。

---

## 1. 它演示了什么

一个最小 Agent 循环：模型要求调用工具 → 本地执行 → 结果回传给模型 → 模型给出最终答案。三步全部经过网关。

```
examples/agent_demo.py
  ├─ scenario tools    真实工具调用循环（走 DeepSeek）
  ├─ scenario fault    主部署故障 → 断路器接管
  └─ scenario budget   预算耗尽 → 拒绝
```

Agent 侧只用了 OpenAI 兼容协议（`/v1/chat/completions` + `tools` + `tool_choice`），**不依赖任何 SDK**，所以换成官方 `openai` 客户端也是一行 base_url 的事。

---

## 2. 怎么跑

```bash
python scripts/seed.py --force            # 打印虚拟 key
PROD_KEY=sk-mini-... python examples/agent_demo.py --scenario tools
```

---

## 3. 真实输出

### 3.1 工具调用（走真实 DeepSeek）

```
== tool calling ==
turn 1 -> HTTP 200, request 77edd473541e
  model asked for 1 tool call(s)
  ran get_weather({'city': 'Shanghai'}) -> 22C, light rain
turn 2 -> HTTP 200, request 851041bbf96c
  final answer: Shanghai: 22C with light rain — you may want to bring an umbrella if you're heading out.
  usage: {'prompt_tokens': 372, 'completion_tokens': 26, 'total_tokens': 398,
          'prompt_cache_hit_tokens': 128, 'prompt_cache_miss_tokens': 244}
```

两轮各自有独立的 `x-mini-request-id`，第二轮 usage 里出现了 **128 个缓存命中 token**——真实厂商的 prompt cache 通过网关被正确记录下来，并按缓存单价计费。

### 3.2 故障接管

```
== fault handling ==
  attempt 1: HTTP 502 upstream_error
  attempt 2: HTTP 502 upstream_error
  attempt 3: HTTP 502 upstream_error
  attempt 4: HTTP 503 no_healthy_deployment
  attempt 5: HTTP 503 no_healthy_deployment
```

达到失败阈值后断路器打开，第 4 次开始**不再打上游**。Agent 侧看到的是明确的 503，而不是挂起等待。

### 3.3 预算耗尽

```
== budget ==
  attempt 1: 200 (billable)
  attempt 2: 200 (billable)
  attempt 3: 200 (billable)
  attempt 4: HTTP 429 budget_exceeded
```

预算在请求前拦截，拒绝时**没有产生任何上游成本**。

---

## 3.4 多步 Agent 任务：预算在多轮中途生效

`examples/agent_task.py` 跑一个真正的多步任务：比较上海、北京、成都三地的天气和空气质量，推荐最适合出行的城市。两个工具、六个查询、两轮模型调用，全部经网关。

**正常跑：**

```
turn 1: 200  prompt=374 completion=235 reasoning=45
  工具 get_weather({'city': '上海'}) -> 22C 小雨
  工具 get_air_quality({'city': '上海'}) -> 良（AQI 62）
  工具 get_weather({'city': '北京'}) -> 18C 晴
  ...
turn 2: 200  prompt=695 completion=348 reasoning=182
最终回答：
**推荐今天最适合出行的城市：成都。**

账本（这次任务产生的每一行）：
  d9a566f4 deepseek deepseek-flash attempts=1 success in=374 cached=128 out=235 reasoning=45 cost=357 USD
  06526afe deepseek deepseek-flash attempts=1 success in=695 cached=512 out=348 reasoning=182 cost=476 USD

合计：{'USD': 833}
轮数：2  工具调用：6  降级：False
```

两个细节值得注意：

- 第二轮 **512 个 token 命中缓存**——第一轮的工具结果被厂商的 prompt cache 复用，网关如实记录了 `cached_tokens` 并按缓存价计费。
- 每一轮都有独立的 request id 和账本行，Agent 的成本可以按轮拆开看。

**预算演示（`--budget-demo`）：**

第一轮跑完后把预算收紧到"已花 + 20 微元"，第二轮直接被拦：

```
turn 1: 200 ... （6 次工具调用）
  -> 预算收紧到 359 微元（本轮已花 339），下一轮应被拦截
turn 2: HTTP 429 budget_exceeded
  -> 预算/限流拦截，Agent 必须降级作答

降级回答：
由于预算限制，本次无法完成全部查询。根据已完成的部分：北京天气晴朗但空气质量轻度污染；
上海小雨；成都...

账本：
  5737a8fd deepseek deepseek-flash attempts=1 success in=374 cached=128 out=220 reasoning=22 cost=339 USD
  411d257f -        -               attempts=0 rejected in=0 cached=0 out=0 reasoning=0 cost=0 CNY budget_exceeded

合计：{'USD': 339, 'CNY': 0}
轮数：2  工具调用：6  降级：True
```

这是 Agent 场景里最容易被忽略的一点：**预算是硬约束，会在任务中途生效**。Agent 必须能拿着已完成的部分给出降级答案，而不是抛异常给用户。被拒的那一行账本 `provider` 为空、`cost=0`，如实记录了"这次没有产生上游成本"。

---

## 4. 这个演示证明了什么

| 结论 | 证据 |
| --- | --- |
| Agent 的工具调用能穿过网关 | 第 3.1 节：模型返回 `tool_calls`，回传 `role: tool` 后模型给出答案 |
| 多轮任务里每一轮都被单独计价 | 第 3.4 节：两轮各有 request id、账本行和金额 |
| 缓存命中被正确计价 | 第二轮 512 个 token 命中缓存，按缓存单价算 |
| 故障不会静默变成超时 | 断路器 3 次失败后返回 503 |
| 预算是硬约束，会在任务中途生效 | 第 3.4 节：收紧后第二轮 429，Agent 降级作答 |
| 被拒绝的请求不产生成本 | 被拒行 `cost=0`、`provider` 为空 |

## 5. 这个演示暴露的问题（已修）

第一次准备演示时发现：**网关会丢掉 `tools` 字段**。请求体的 schema 用的是 `extra="ignore"`，而 `tools` / `tool_choice` 不在白名单里，所以 Agent 发来的工具定义被静默丢弃——模型于是永远不调工具，看起来"能用"，实际上 Agent 能力全废。

这是靠单元测试发现不了的（没有报错，没有异常），只有真的跑一次 Agent 才会暴露。

修复：
- `ChatCompletionBody` 增加 `tools` / `tool_choice`；
- `ChatRequest` 透传到适配器；
- DeepSeek 适配器把它写进上游请求体；
- 新增 3 个测试钉死（`tests/unit/test_tools_passthrough.py`），其中包括"assistant 的 `tool_calls` 与 `role: tool` 消息不能被剥离"。

## 6. 这个演示**没有**证明什么

- 没证明复杂 Agent 框架（LangGraph / AutoGen）的兼容性：只验证了协议层，没验证它们的重试、并发、流式解析行为。
- 没做流式工具调用：演示用的是非流式；流式下 `tool_calls` 是分片下发的，需要额外拼装。
- 没验证多步长任务：只有两轮，真实 Agent 可能几十轮，成本和预算曲线完全不同。
- 控制台里中文显示为乱码，是 Windows 终端编码问题，不是网关问题（响应字节是正确的 UTF-8）。

---

## 7. 面试时怎么讲这一段

> Agent 应用和模型之间的调用链，恰恰是最需要网关的地方：既要能透传工具调用，又要能按租户计费、按预算拦截、在上游故障时止损。
> 我写了一个最小的工具调用循环验证这条链路，结果第一次就发现网关把 `tools` 字段吞了——因为请求体 schema 只允许白名单字段。这个 bug 没有任何报错，Agent 会"正常工作"但永远不调用工具。
