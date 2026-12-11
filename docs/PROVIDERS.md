# 接一家新厂商：两种方式

对标 LiteLLM 的目标是：**拿到一家厂商的 key，配一下就能用**。这里把它拆成两档。

---

## 第一档：协议相同 → 零代码

只要厂商提供 OpenAI 兼容的 `/chat/completions`，就不需要写适配器。`app/providers/registry.py` 对未注册的 provider 名**自动回退**到 `GenericOpenAICompatibleAdapter`，并把真实厂商名带进请求、账本和日志。

```powershell
python scripts/add_provider.py `
  --provider dashscope `
  --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 `
  --api-key sk-xxx `
  --alias chat-qwen-direct --create-alias `
  --upstream-model qwen3.8-flash `
  --currency CNY --price-input 800000 --price-cached 100000 --price-output 2700000
```

输出：

```
credential #1658: provider=dashscope base_url=https://dashscope.aliyuncs.com/compatible-mode/v1
alias 'chat-qwen-direct' created and granted to 2 team(s)
deployment: alias=chat-qwen-direct upstream_model=qwen3.8-flash tier=standard priority=1
price: CNY 800000 in / 2700000 out per 1M
provider 'dashscope' has no dedicated adapter; the generic OpenAI-compatible one handles it
```

**实测**（真实 key，走通用适配器）：

```
HTTP 200
answer: ok
usage: {'prompt_tokens': 67, 'completion_tokens': 32, ...}
账本: ('chat-qwen-direct', 'dashscope', 'qwen3.8-flash', 1, 'success', 140, 'CNY')
```

注意账本里记的是 `dashscope`，不是 `generic`——这一栏是**厂商名**，不是一个笼统的"兼容层"，否则成本和对账都会失去意义。

### 这一步能覆盖什么

| 场景 | 是否零代码 |
| --- | --- |
| 厂商提供 OpenAI 兼容端点（百炼、Moonshot、硅基流动、DeepInfra、vLLM、Ollama…） | ✅ |
| 只是 base_url / key / 模型名不同 | ✅ |
| 需要给同一家厂商加第二个 key 做轮询 | ✅ 再跑一次 CLI，priority 不同即可 |

---

## 第二档：协议不同 → 需要适配器

以下情况必须写代码，因为基类表达不了：

| 差异 | 例子 | 需要做什么 |
| --- | --- | --- |
| 鉴权头不同 | Azure OpenAI 用 `api-key:` 而不是 `Authorization: Bearer` | 覆盖 `prepare` 的 headers |
| 协议不同 | Anthropic Messages、Gemini generateContent | 新适配器，请求体完全不同 |
| usage 结构不同且无法归一 | 厂商把缓存 token 放在别处 | 覆盖 `normalize_usage` |
| 错误码语义不同 | 未知模型 400 vs 404 | 错误映射表加覆盖 |
| 非对话能力 | 图像、视频、rerank | 不属于本网关范围 |

写一个专用适配器通常是 10–40 行：继承 `OpenAICompatibleAdapter`，只覆盖差异部分。

---

## 为什么不是"什么都自动适配"

LiteLLM 的价值恰恰是它**手写了 100 家厂商的差异**。我们的取舍是：

- 把"共同部分"抽成一份基类（DeepSeek / Qwen / Ollama 三份重复实证过这一步是必要的）
- 把"差异部分"留在子类，写清楚每一条差异的出处（`docs/DEEPSEEK_VERIFIED.md`、`docs/QWEN_VERIFIED.md`）
- 对未知厂商默认走通用实现，**用真实调用去发现差异**，而不是预设它一定兼容

这条路径的代价：通用适配器遇到怪厂商时会静默地少解析字段（比如缓存 token 记 0）。所以 `normalize_usage` 对两个子集做了 clamp，宁可少算也不多算。

---

## 与 seed 的关系

`scripts/add_provider.py` 是**运行时**操作（直接写库），`scripts/seed.py` 是**可复现**的初始状态。

想让它成为仓库的一部分、别人 clone 下来也有，就把这条凭证/部署/价格加进 `seed.py`——两个入口改的是同一批表。

---

## 相关文件

| 文件 | 作用 |
| --- | --- |
| `app/providers/openai_compat.py` | 通用请求构造 + usage 归一 |
| `app/providers/generic.py` | 未注册厂商的兜底适配器 |
| `app/providers/registry.py` | 命名适配器优先，未知名回退 |
| `scripts/add_provider.py` | 加一家厂商的命令行入口 |
| `scripts/probe_vendor.py` | 拿到一个陌生 key 时，先探测它属于哪家 |
| `scripts/probe_qwen.py` | 探针范例：6 项行为 + 生成验证文档 |
