# DeepSeek 行为实测报告（M0）

> 日期：2026-12-10
> 方式：直连厂商 API（`scripts/probe_deepseek.py`），不经过网关，避免用自己的实现验证自己的假设
> 原始响应：`docs/fixtures/deepseek/*.json`（已剔除请求头，不含任何密钥）
> 结论：3 条假设被证实，2 处实现需要调整，1 条能力被证伪

---

## 0. 结论先行

| 编号 | 问题 | 结论 | 对我们的影响 |
| --- | --- | --- | --- |
| V1 | 流式能否拿到 usage | **能，在最后一个数据块** | 注入 `stream_options.include_usage` 的设计正确 |
| V2 | `prompt_cache_hit_tokens` 是否为 `prompt_tokens` 子集 | **是**，且 `hit + miss == prompt` | 计费公式 `(input-cached)*p_in + cached*p_cache` 正确，不重复计费 |
| V3 | `reasoning_tokens` 是否为 `completion_tokens` 子集 | **是** | `(output-reasoning)*p_out + reasoning*p_reason` 正确 |
| V4 | `reasoning_content` 的结构 | 流式与非流式都有，是 `delta` 的独立字段 | 透传策略可行 |
| V5 | 错误响应形态 | 401 / 400 / 422，OpenAI 兼容结构 | 映射表需要微调 |
| V6 | 429 是否返回 `Retry-After` | **未验证**（没有主动压测上游） | 保持"短退避才重试"的保守策略 |
| V7 | 取消后上游是否继续计费 | **继续计费**（余额 5.06 → 5.02） | 断连取消只省带宽，不省钱，README 要写明 |
| V8 | 实际 TTFT | 147ms（直连）/ 512ms（经网关流式） | 30s 的 TTFB 超时过于宽松，可收紧 |

---

## 1. V0：模型名与预期不符（重要意外）

`GET /models` 返回的是：

```
deepseek-flash
deepseek-v4-pro
```

不是我们 seed 里写的 `deepseek-chat` / `deepseek-reasoner`。

进一步实测四个名字都能返回 200：

| 模型名 | 是否可用 | 是否返回 `reasoning_content` | 说明 |
| --- | --- | --- | --- |
| `deepseek-flash` | ✅ | ✅ | 当前主力，响应快 |
| `deepseek-v4-pro` | ✅ | ✅ | 当前高配 |
| `deepseek-chat` | ✅（旧名） | ❌ | 仍可解析，但没有思维链 |
| `deepseek-reasoner` | ✅（旧名） | ✅ | 仍可解析 |

**处理**：seed 已改成 `deepseek-flash` / `deepseek-v4-pro`。旧名作为兼容保留在文档里，代码不再使用。

> 教训：不能凭训练记忆写模型名，必须以 `/models` 或厂商文档为准。

---

## 2. V1：流式 usage

`stream_options={"include_usage": true}` 被接受，usage 出现在**最后一个数据块**：

```json
{"prompt_tokens": 6, "completion_tokens": 8, "total_tokens": 14,
 "prompt_tokens_details": {"cached_tokens": 0},
 "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 6}
```

9 个事件，usage 在索引 8（最后一个），之后是 `[DONE]`。

**结论**：`app/providers/transport.py` 的注入逻辑正确；`app/stream/relay.py` 的"取最后一个 usage"正确。

---

## 3. V2：缓存字段的包含关系（决定是否重复计费）

同样的长前缀请求两次，第二次的 usage：

```
prompt_tokens          = 1089
prompt_cache_hit_tokens =  896
prompt_cache_miss_tokens = 193
```

- `hit <= prompt` ✅
- `hit + miss == prompt` ✅（896 + 193 = 1089）

**结论**：`prompt_cache_hit_tokens` 是 `prompt_tokens` 的**子集**。我们的计费公式先减后乘，不会把命中部分按全价再收一次。这条是项目"计费正确性"的核心论据，现在有证据了。

另有一处细节：同一组数字还出现在 `prompt_tokens_details.cached_tokens`。**实现已调整**：两个字段都读，优先取 `prompt_cache_hit_tokens`，缺失时回退到 `prompt_tokens_details.cached_tokens`。

---

## 4. V3：推理 token 的包含关系

`deepseek-v4-pro` 的一次请求：

```
completion_tokens = 31
completion_tokens_details.reasoning_tokens = 29
```

`reasoning <= completion` ✅，29 是 31 的子集，不是额外相加。

**结论**：`(output - reasoning) * p_out + reasoning * p_reason` 正确。

额外发现：`deepseek-flash` 在普通对话里也会产生大量 reasoning token（一次 65 个 completion 里 44 个是 reasoning）。这意味着**便宜的模型不一定便宜**，按 reasoning 单价计费时实际成本可能远高于直觉。这正好是网关该暴露的信息。

---

## 5. V4：`reasoning_content` 的形态

- 非流式：`choices[0].message.reasoning_content` 存在
- 流式：每个 `delta` 里可能有 `reasoning_content`，字段集合是 `[role, content, reasoning_content]`

实测一次流式：reasoning 68 字符，content 1 字符——**思维链远长于答案**。

**结论**：原样透传即可。它是非标准字段，README 需标注"OpenAI 兼容客户端会忽略它"。

---

## 6. V5：错误响应

| 场景 | HTTP | `error.code` |
| --- | --- | --- |
| 无效 key | 401 | `authentication_error` |
| 模型名不存在 | 400 | `invalid_request_error` |
| 缺必填字段 | 422 | `invalid_request_error` |

注意：**模型不存在时厂商返回 400 而不是 404**。我们的 404 只用于"别名在本网关不存在"，这两个语义要分清。

映射表核对：我们的 `GLOBAL_MAP` 把 400 → `invalid_request`、422 → `invalid_request`、429 → `upstream_rate_limited`、5xx → `upstream_error`，与实测一致，无需改动。

---

## 7. V7：取消之后还在计费（证伪了一条预期）

| 时刻 | 余额 |
| --- | --- |
| 取消前 | 5.06 CNY |
| 收到 13 个 chunk 后断开 | — |
| 5 秒后 | **5.02 CNY** |

**结论：客户端断开不会让上游停止计费。** 0.04 元对应一次约 500 token 的生成。

这对项目有两个直接后果：

1. `README` 必须写清楚：断连取消只释放连接和本地资源，**不能省钱**；真正的成本控制只能靠预算和 `max_tokens`。
2. `incomplete=true` 的账本行，金额仍然是"已产生"的真实成本，不能当成 0。

这是本次实测最有价值的一条——它把一句想当然的设计假设证伪了。

---

## 8. V8：TTFT

- 直连 `deepseek-flash`：**147ms**
- 经本网关（流式）：**512ms**（含 DB 鉴权、选路、连接建立）

30 秒的 TTFB 超时相对实际值宽松了两个数量级。建议 M3 收紧到 10 秒，并用真实分布校准。

---

## 9. 未验证项

| 项 | 原因 | 什么时候补 |
| --- | --- | --- |
| 429 是否带 `Retry-After` | 不主动压测上游（会真实消耗配额，且属于滥用） | 等自然遇到，或用一个专门的测试账号 |
| 上游 5xx 的响应体形态 | 无法主动触发 | 同上 |
| 取消时上游是否继续"生成完整内容" | 只能看到余额变化，看不到上游内部 | 可接受为已知偏差 |

---

## 10. 对代码的改动清单

| 文件 | 改动 | 依据 |
| --- | --- | --- |
| `app/providers/deepseek.py` | 缓存字段双读 + 回退 | V2 |
| `scripts/seed.py` | 模型名改为 `deepseek-flash` / `deepseek-v4-pro`；从 `.env` 读 provider key | V0 |
| `scripts/seed.py` | 价格表改为新模型名，仍标注为占位 | V0 |
| `docs/SPEC_v0.3.md` §16 | 待验证清单 → 已验证 | V1–V8 |
| `README.md` | 写明"取消不省钱" | V7 |

**没有改的**：计费公式、流式解析、错误映射表——三条假设都被证实，原设计成立。
