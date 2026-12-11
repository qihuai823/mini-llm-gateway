# 模型别名一览

> 别名是**逻辑名字**，不是厂商的模型名。一个别名背后可以挂多个部署（甚至跨厂商）。
> 数据来源：`model_aliases` + `deployments` + `provider_credentials`。

| 别名 | 背后是什么 | 点它会怎样 |
| --- | --- | --- |
| **chat-fast** | 3 个部署：DeepSeek 主（p1）→ DeepSeek 备（p2）→ **Qwen**（p3） | 正常 200，走 DeepSeek；DeepSeek 挂了会自动切 Qwen |
| **chat-qwen-direct** | 1 个部署：Qwen `qwen3.8-flash` | 200，只走百炼，不经过 DeepSeek |
| **chat-mock** | 2 个部署：mock `ok`（p1）→ mock `rate-limit`（p2） | 200，p1 正常时永远走 ok |
| **chat-fail** | 1 个部署：mock `rate-limit` | **429** `upstream_rate_limited` |
| **chat-broken** | 1 个部署：mock `server-error` | **502** `upstream_error`，连点 3 次后 **503**（熔断） |
| **chat-local** | 1 个部署：Ollama `qwen2.5:3b` | 会失败（本机没装 Ollama），502 |

---

## 逐个说明

### chat-fast —— 唯一真正"高可用"的别名

```
p1  deepseek/deepseek-flash   ← 主
p2  deepseek/deepseek-flash   ← 同一个 base_url，第二把 key
p3  qwen/qwen3.8-flash        ← 唯一跨厂商的兜底
```

前两个都是 DeepSeek，只是用了两把不同的 key（`deepseek-primary` / `deepseek-backup`）。
**p3 是跨厂商切换的证据来源**：E1 用例把 DeepSeek 指向死端口后，请求落到 qwen，账本记 `attempts=3`。

### chat-qwen-direct —— 评测专用

单部署直连百炼。建它是为了让评测**不受 DeepSeek 影响**（否则 DeepSeek 一抖动，Qwen 的结论就被污染）。

### chat-mock / chat-fail / chat-broken —— 三个故障注入别名

它们的 `upstream_model` 不是模型名，而是**告诉 mock 适配器要演什么**：

| upstream_model | mock 的行为 |
| --- | --- |
| `ok` | 正常返回 |
| `rate-limit` | 永远 429 |
| `server-error` | 永远 500 |

`chat-mock` 挂了两个部署（ok 优先、rate-limit 兜底），所以它**只有在 p1 出问题时**才会触发 p2——正常用不会看到 429。

### chat-local —— 预留的本地模型

配了 `max_concurrency=1`（Ollama 对同一模型串行推理）和 `ttfb_ms=180s`（冷启动要加载权重）。
本机没装 Ollama，所以现在点它会 502。装上并 `ollama pull qwen2.5:3b` 之后就能用。

---

## 为什么下拉里没有 chat-think

`chat-think` 指向 DeepSeek `deepseek-v4-pro`（推理模型），但**只授权给了 research 团队**。

你用的是 `platform-prod`，所以看不到它。

这正好演示了权限隔离：同一个网关、同一批模型，不同 Key 看到的集合不同。想用它，换成 `research-dev` 那把 Key 即可。

---

## 一个容易混淆的点

别名 ≠ 模型。比如：

- `chat-fast` 在 DeepSeek 那边叫 `deepseek-flash`，在 Qwen 那边叫 `qwen3.8-flash`——**同一个别名，两个不同厂商的模型**。
- 这正是网关要"别名"这层抽象的原因：调用方只需要知道"我要便宜快的"，不需要知道背后是谁。
