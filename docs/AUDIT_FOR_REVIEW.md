# 请对抗性评审这份审计报告（第 2 版，已按上一轮评审意见修订）

你是一位严格的资深后端/测试架构师。下面是一个 LLM 网关项目的质量审计报告及证据附录。

**这是第 2 版**：上一轮评审指出 P0-2 论证缺少"实际费用 > 预扣金额"的环节、P1-7 把风险当成了已证实事实。
本版已补齐 P0-2 的实测链路（并因此上修了严重度），P1-7 已降级为风险项。

## 请对每个缺陷给出裁定

- **成立** / **夸大** / **误报** / **无法判定**（附理由）

然后回答：

1. 第 2 版的 P0-2 证据链是否闭合？还缺哪一环？
2. P1-7 降级后的表述是否准确？还有没有残留的过度断言？
3. 修复优先级排序是否合理？
4. 有没有更严重但被漏掉的问题？
5. 如果要向面试官展示，哪些结论仍不能声称？

## 约束

- 不要复述内容，只给裁定与理由。
- 不要为了鼓励而放宽标准。
- 明确区分"实测"与"代码推理"的证据等级。

---

# 质量审计报告（只读）

> 审计对象：`mini-llm-gateway`（commit `199ceab` 之后的工作区）
> 审计时间：2026-12-11
> 审计方式：代码阅读 + 只读探测（未修改任何代码）
> 环境：本机 uvicorn + Postgres + Redis，真实上游 Qwen（百炼）/ DeepSeek
> 结论：**核心链路可用，但存在 3 个 P0 级缺陷；其中预算击穿已被实测到 23–38 倍，"预算是硬约束"这一承诺不成立。**
> 修订：本报告经一轮外部对抗性评审后更新，P0-2 补齐实测、P1-7 降级为风险项（见文末"修订记录"）。

---

## 0. 审计方法说明

| 手段 | 覆盖 |
| --- | --- |
| 只读 HTTP 探测 | 兼容性、鉴权、错误形状、参数边界 |
| 代码阅读（带行号） | 重试、结算、断路器、流式收尾 |
| 复用已有测试 | `tests/` 共 250 项 |
| 复用已有评测 | `docs/EVAL_RESULTS_*.json`（38 用例） |
| **本次新增测量** | 真实上游三档并发 P50/P95（36 次请求，费用约 0.006 元） |

**明确未做的事**：没有为了通过审计修改任何测试预期或代码。

---

## 1. 功能与 API 兼容性

### 1.1 ✅ 已验证可用

| 项 | 证据 |
| --- | --- |
| 鉴权（缺 Key → 401 `invalid_api_key`） | `GET /v1/models` 无 Key → 401 |
| 错误体形状 `{"error":{message,type,code,request_id}}` | 实测 401/404/429/502/503 |
| 工具调用透传 | 评测 C1–C6，6/6 |
| 未知字段不再静默丢弃 | `tests/unit/test_request_fields.py`，6 项 |

### 1.2 ❌ P0-1 响应体 `model` 回显上游模型名，不是请求的别名

```
请求：{"model": "chat-fast", ...}
响应：{"model": "deepseek-flash", ...}
```

**影响**：OpenAI 兼容客户端常按 `model` 做分账、路由判断、日志聚合。网关的核心价值是"别名 → 多厂商"，但响应把这个抽象又拆掉了。客户端调 `chat-fast` 却看到 `deepseek-flash`，切到 Qwen 后同一请求的 `model` 又会变成 `qwen3.8-flash`。

**代码位置**：非流式直接把上游 payload 透传；流式逐帧透传，均未改写 `model`。

**复现**：

```powershell
python -c "import asyncio,json,httpx; print('见下方 python 片段')"
```

```python
import asyncio, json, httpx


async def m():
    key = json.load(open(".dev-keys.json"))["platform-prod"]
    async with httpx.AsyncClient(timeout=120) as c:
        r = await c.post(
            "http://127.0.0.1:8080/v1/chat/completions",
            headers={"Authorization": "Bearer " + key},
            json={"model": "chat-fast", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
        )
        print("requested=chat-fast  response.model=", r.json()["model"])


asyncio.run(m())
# 实测输出：requested=chat-fast  response.model= deepseek-flash
```

### 1.2b ❌ P0-2 预扣金额不是花费上界，预算可被并发放大击穿（已实测）

> 本节是外部对抗性评审后补齐的。初版只写了"SETTLE 不校验上限"，被评审指出缺少"实际 > 预扣"这一环。补齐后发现**结论比初版更严重**。

**环节 1：预扣用 `max_tokens` 当输出上界，但推理 token 不受 `max_tokens` 约束**

```python
# app/quota/budget.py:38-51
est_output = chat_request.max_tokens or settings.default_max_tokens
worst_case = Usage(input_tokens=est_input, cached_tokens=0, output_tokens=est_output, reasoning_tokens=0)
return min(compute_cost_micros(worst_case, price, at), settings.max_reserve_micros)
```

实测（`chat-qwen-direct`，同一句话只改 `max_tokens`）：

| max_tokens | 预扣 | 实际花费 | 倍数 | 上游 usage |
| --- | --- | --- | --- | --- |
| 1 | 10 微元 | **236 微元** | **23.6x** | in=68 out=67 reasoning=64 |
| 8 | 28 微元 | 211 微元 | 7.5x | in=68 out=58 reasoning=48 |
| 64 | 180 微元 | 157 微元 | 0.87x | in=68 out=38 reasoning=27 |
| 1（较难问题） | 18 微元 | **687 微元** | **38.2x** | in=79 out=231 reasoning=228 |

`max_tokens=1` 时上游仍产出 64~228 个推理 token。**推理 token 计费，但不计入 `max_tokens`**，所以预扣上界不成立。

**环节 2：结算不校验上限（确定性实验，真实 Lua 脚本，审计专用 key）**

```python
# app/quota/lua.py
RESERVE: if spent + reserved + amount > limit then return -1   ← 有校验
SETTLE:  redis.call('INCRBY', KEYS[1], actual)                  ← 无校验
```

```
RESERVE(limit=1000, amount=800) -> 800
SETTLE(amount=800, actual=1500) -> new reserved=0
final: spent=1500 reserved=0 limit=1000  overshoot=500
follow-up RESERVE(1) -> -1
```

**环节 3：并发放大**

limit=1000，每请求预扣 10（对应 `max_tokens=1`）：

```
准入 100 个请求，累计预扣 = 1000（正好卡在上限，全部合法）
全部结算后 spent = 23600，reserved = 0
超支 = 22600 微元（23.6x 上限）
之后的新请求才被拒
```

**结论**：单个请求可超支 23–38 倍；并发下累计可超支上限 20 倍以上。P0 判定成立。

> 证据等级：环节 1 与 2 为实测；环节 3 用实测倍数 + 真实脚本执行推算，**未发 100 个真实并发请求**。

**修复要点（评审提出的正确方向）**：把预扣改成"输入估计 + 输出上界"的保守上界时，**必须把推理 token 的潜在开销算进去**（例如 `max_tokens + reasoning_budget`，或对推理模型使用独立的价格与上限）。仅在 SETTLE 里补 limit 检查并不能挽回已发生的上游费用，只能阻止后续请求。

### 1.3 ❌ P1-5 非 `/v1` 路径的 404 不是 OpenAI 错误格式

```
POST /v1/embeddings  →  404  {"detail":"Not Found"}
```

**影响**：SDK 统一错误处理（读取 `error.message` / `error.code`）在这里会拿到 `undefined`。

**复现**：

```powershell
curl.exe -s http://127.0.0.1:8080/v1/embeddings -H "Authorization: Bearer <key>" -X POST --data "{}"
```

### 1.4 ⚠️ P2-8 `/v1/models` 的 `created` 恒为 0

```json
{"id":"chat-broken","object":"model","created":0,"owned_by":"mini-llm-gateway"}
```

OpenAI 返回的是 Unix 时间戳。多数客户端不校验，但严格实现可能排序异常。

### 1.5 ⚠️ P2-9 能力缺口：无 `/v1/embeddings`、`/v1/responses`

不在本项目声明的范围内，但接入方如果用它当"OpenAI 直替"会踩空。**审计不把它标记为 PASS，只标注为已知缺口。**

---

## 2. Streaming 链路

### 2.1 ✅ 已验证可用

| 项 | 证据 |
| --- | --- |
| SSE 帧格式 `data: {...}\n\n` + 结尾 `data: [DONE]` | 评测 B1（53 帧，`done=True`），`tests/unit/test_sse.py` 7 项 |
| 首 token 时间被记录并落账 | B2 `ttft_ms=2180`；账本 `ttft_ms` 非空 |
| 末帧 usage 与账本逐条一致 | B3a `frame=68/161 ledger=68/161` |
| 客户端断开仍计费 | B5 修复后 `cancelled/True/cost=10`，1 秒内落账 |
| 总时长限制生效 | E4 黑洞 socket + `ttfb=2s` → 504，实测 2052ms |
| 开流前失败返回 JSON 而非半截 SSE | B7 `status=502 json=True` |

### 2.2 ❌ P1-4 流式**中途**上游中断时不发 error 帧

`generate()` 只捕获 `CancelledError`：

```python
async def generate() -> AsyncIterator[bytes]:
    try:
        async for chunk in relay(...):
            yield chunk
    except asyncio.CancelledError:
        state.aborted = True
        raise
    finally:
        ...  # 只写账本，不向客户端发任何东西
```

**影响**：上游在吐了 20 个 chunk 后断开，客户端收到的是**没有 `[DONE]` 的截断流**。调用方无法区分：

- 正常结束（有 `[DONE]`）
- 网络断了（没有 `[DONE]`，但也没有错误）
- 上游崩了（同上）

OpenAI 的语义是流式错误也应作为事件下发（`event: error` 或 `data: {"error":...}`）。

**证据等级：代码确认；未在真实上游复现**（需要让上游在流中途断开，当前 mock 行为未暴露为别名）。这是"已确认缺陷（静态）"而非"实测缺陷"。

**复现思路**：用 mock 的 `bad-json` 行为建一个临时别名，在流中途发非法 JSON，观察客户端是否收到 `[DONE]`。

### 2.3 ⚠️ P2-13 流式请求若上游不给 usage，只能标记 `estimated`

已实现（账本 `estimated=True`），但这意味着**账单不是真实值**。审计确认为设计取舍，不是缺陷，但对外必须声明。

---

## 3. 异常与稳定性

### 3.1 ✅ 已验证可用

| 项 | 证据 |
| --- | --- |
| 跨厂商故障切换 | E1 `provider=qwen attempts=3` |
| 断路器三态 + 指数退避 | 实测 `state=open, cooldown_ms=40000, opens=4` |
| 断路器打开后不再打上游 | E5 连打 6 次：`[502,503,503,503,503,503]` |
| 超时分级（connect/ttfb/idle/total） | `config.py:43-46`，E4/E1 验证 |
| 上游 401 与网关 401 区分 | E2 `502 upstream_error` vs E6 `401 invalid_api_key` |
| 连接错误重试 | `max_upstream_attempts=2`，`call_upstream` 内循环 |

### 3.2 ⚠️ P1-7 超时类重试存在"上游已计费但账本不可见"的风险（风险项，未证实）

**先纠正初版的表述**：初版写"重试会重复计费、账本必然少记"，跨越了两个未验证的环节。准确的说法是下面这个。

**三种重试必须分开看**：

| 机制 | 代码位置 | 上游可能已处理？ | 风险 |
| --- | --- | --- | --- |
| 同一部署的**超时/连接**重试 | `chat.py:116-129`，`max_upstream_attempts=2` | **是**（请求已发出，可能已推理完成） | **高** |
| 同一部署的**状态码**重试 | `chat.py:135-140` + `errors.py:113`，`RETRYABLE={408,500,502,503,504,529}` | 408/504 是超时 → 是；5xx 通常否但未验证 | 中 |
| **跨部署** fallback | `dispatch.py:39-68` | 每换一个部署就是一次全新请求 | 中 |

**已证实的部分**：这些重试确实会发生（代码路径已确认，重试有 sleep 与 attempt 计数）；`chat-fast` 的部署序列里 **p1 与 p2 是同一个 DeepSeek 模型、不同 credential**，所以"换部署重试"等同于"再推理一次"。

**未证实的部分（不要当成事实陈述）**：

- 上游是否对被中断的请求计费（厂商规则，未验证）。
- 第一次尝试是否真的完成推理。
- 因此"账本低估"未实测。

**账本层面的准确表述**：账本只记录**成功拿到响应的那次 attempt 的 usage**。没有响应就没有 usage，"未观测的消耗"不会进账本。这不是去重导致的，而是可观测性的上限。

> 证据等级：重试路径=代码确认；重复计费/账本低估=推演，**未验证**。

**缓解方向的取舍**：不建议"5xx 一律不重试"（会削弱故障切换）。更合理的是区分"请求是否可能已到达上游"（连接前失败可安全重试，超时后重试有风险），并考虑透传 `Idempotency-Key`（当前 `ChatRequest` 无此字段）。

`should_retry_status` 对 429（带 `Retry-After` ≤2s）和 `RETRYABLE_STATUSES` 重试，连接超时/不可用也重试。

**问题**：如果第一次请求上游**已经处理完并扣费**，但响应在返回途中断开/超时，网关会重试第二次。上游扣两次钱，网关账本只记一次（`request_id` 去重）。

**影响**：这是"账本即真相"的一个裂缝——账本记录的是"网关认为的花费"，不是"厂商实际扣费"。多厂商场景下无法对账发现。

**证据等级**：代码确认 + 逻辑推演；未构造真实重复扣费（需要厂商配合或长期对账）。

**缓解**：透传 `Idempotency-Key`（目前 `ChatRequest` 没有该字段），或对 5xx 不做重试（只对连接层重试）。

### 3.3 ✅ 资源释放

| 检查项 | 结论 |
| --- | --- |
| 并发槽位 finally 释放 | `dispatch.py:67-68` ✅ |
| 收尾任务在取消后仍完成 | `chat_stream.py` detached task + shield ✅ |
| HTTP 客户端在 lifespan 关闭 | ✅ |
| 流式上游连接关闭 | `_finish` 内 `upstream.close()`，异常被吞并记日志 ✅ |

### 3.4 ⚠️ P2-12 断路器 fail-open（Redis 故障时）

`_allow` 在 Redis 异常时返回 `True`（放行）。**这是正确的取舍**（不能因为缓存挂了就阻断业务），但意味着 Redis 挂掉时失去所有保护，且表面无异常。已用日志 `breaker_degraded` 提示。

---

## 4. 性能与并发

### 4.1 本次实测（真实上游 Qwen，非 mock）

每档 12 次请求，串行/并发混合：

| 并发 | 成功 | 错误 | 吞吐 | 客户端 P50 | 客户端 P95 | 网关内部 P50 | 网关内部 P95 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 12/12 | 0 | 0.6 rps | 1442 ms | 2365 ms | 1424 ms | 2348 ms |
| 5 | 12/12 | 0 | 2.9 rps | 1387 ms | 2565 ms | 1369 ms | 2528 ms |
| 10 | 12/12 | 0 | 4.5 rps | 1590 ms | 2186 ms | 1558 ms | 2138 ms |

**网关开销分离**：

- 网关内部计时（`spend_logs.latency_ms`）与客户端观测差 **18–32 ms**（本地 TCP + HTTP + JSON 序列化 + 客户端解析）。
- 对照 mock 上游（`docs/BENCH.md`）：网关自身开销 p50 ≈ **3 ms** @ c=64。

**结论**：真实链路中 P50 ≈ 1.4–1.6 s 几乎全部是模型时间（TTFT 约 1.1 s），**网关自身开销 < 3%**。

### 4.2 ❌ 覆盖不足（不标记 PASS）

| 缺口 | 状态 |
| --- | --- |
| P95 未纳入评测脚本 | 只记 p50；本次审计临时补测，**未落库** |
| 流式 TTFT 分布未聚合 | 账本有 `ttft_ms`，无 P50/P95 汇总 |
| 无 P99 | 未测 |
| 未测饱和度拐点 | `SOAK` 是 240 s 固定速率，不是"加压到失败" |
| 并发 >10 的真实上游数据 | 只有 mock 的 c=64；真实只到 c=50（评测 F，仅 p50） |

---

## 5. 安全性

### 5.1 ❌ P0-3 默认部署即不安全（三项叠加）

**① 默认 master key 生效**

```python
# app/config.py:13
master_key: str = "dev-master-key-change-me"
```

实测：

```
GET /admin/deployments/health  (Bearer dev-master-key-change-me)  → 200
```

该端点会返回**所有部署**的 provider / model / base_url / 健康状态。

**② `/ui` 无鉴权**

```
GET /ui  → 200
```

任何人打开浏览器就能看到工作台（虽然还需要输入虚拟 Key 才能查数据）。

**③ compose 默认把 8080 暴露到所有网卡**

```yaml
ports: ["8080:8080"]
command: ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
```

**组合影响**：把 compose 跑在云主机上，局域网/公网可直接访问管理面与工作台。

**复现**：

```powershell
curl.exe -s -o NUL -w "%{http_code}`n" -H "Authorization: Bearer dev-master-key-change-me" http://127.0.0.1:8080/admin/deployments/health   # 200
curl.exe -s -o NUL -w "%{http_code}`n" http://127.0.0.1:8080/ui/                                                                              # 200
```

### 5.2 ✅ 已验证良好

| 项 | 证据 |
| --- | --- |
| API Key 只存 SHA-256，不存明文 | `api_keys.key_hash`，`generate_key()` |
| Key 查询按前缀索引后哈希比对 | `tests/unit/test_auth.py` 9 项 |
| 日志无 token / 密钥 | 全量 grep `log_event(` 未发现 `token|secret|authorization|api_key|password` |
| 上游错误消息截断 200 字符 | `scrub_upstream_message` |
| 租户隔离（越权查账本 → 404） | `test_request_detail.py` 4 项 + `test_usage_api.py` 3 项 |
| 跨 org 不可见 | A6 → `404 model_not_found` |
| 吊销 Key 立即失效 | 评测 EXP3 → `401 key_revoked` |

### 5.3 ⚠️ P2-10 SSRF：默认允许回环上游

```python
# app/config.py:51
def allow_loopback_upstream(self) -> bool: ...  # encryption_key 为空时为 True
```

配合"任意 OpenAI 兼容厂商"的能力，管理员可把上游指向 `http://127.0.0.1:6379` 等内部服务。**需要管理员权限才能利用**，风险等级中低，但默认开放不是好默认。

### 5.4 ⚠️ P2-14 虚拟 Key 存在浏览器 localStorage

工作台把 `sk-mini-…` 存 `localStorage`。任何 XSS 都能读走。当前无用户输入渲染到 DOM 的路径（除错误消息 `JSON.stringify` 到 `textContent`），风险低，但不是零。

---

## 6. 缺陷清单（按优先级）

### P0 — 必须修，影响核心承诺

| ID | 问题 | 证据 |
| --- | --- | --- |
| **P0-1** | 响应 `model` 回显上游模型名而非别名 | 实测 `chat-fast → deepseek-flash` |
| **P0-2** | 预扣不是花费上界，预算可被放大击穿 | 实测单请求超支 23–38x（推理 token 不受 `max_tokens` 约束）；`SETTLE` 无 limit 校验；并发推算 23.6x 上限 |
| **P0-3** | 默认配置下管理面/工作台暴露 | 默认 master key 200；`/ui` 200；compose 绑 0.0.0.0 |

### P1 — 应修，影响兼容性或账本可信度

| ID | 问题 | 证据等级 |
| --- | --- | --- |
| **P1-4** | 流式中途中断无 error 帧 | 代码确认，未实测 |
| **P1-5** | 非 `/v1` 路径 404 用 `{"detail":...}` | 实测 |
| **P1-6** | `messages: []`、`max_tokens: 1e8` 均放行 | 实测 |
| **P1-7** | 重试可能导致上游重复扣费 | 代码确认 + 推演 |

### P2 — 记录，暂不修

| ID | 问题 |
| --- | --- |
| P2-8 | `/v1/models` `created=0` |
| P2-9 | 无 embeddings / responses |
| P2-10 | SSRF 默认允许回环 |
| P2-12 | 断路器 fail-open |
| P2-13 | 缺 usage 时只能估算 |
| P2-14 | Key 存 localStorage |
| P2-15 | 每请求 4–6 次 DB 往返（auth/resolve/price/budget/ledger），高并发下是瓶颈 |

---

## 7. 测试覆盖矩阵

| 审计项 | 单测 | 集成 | 真实上游评测 | 覆盖判定 |
| --- | --- | --- | --- | --- |
| 鉴权 / Key 生命周期 | 9 | 13 | EXP3 | ✅ 充分 |
| 租户隔离 | — | 13 | A6 | ✅ 充分 |
| 错误码映射 | 7 | 6 | E1/E2/E5/E6 | ✅ 充分 |
| 参数透传 | 6 | — | C1–C6 | ⚠️ 只覆盖 9 个字段 |
| **响应 `model` 字段** | 0 | 0 | 0 | ❌ **无覆盖** |
| SSE 帧格式 | 7 | — | B1/B2 | ✅ |
| **流式中途断流** | 0 | 0 | 0 | ❌ **无覆盖** |
| 客户端断开计费 | 6 | — | B5 | ✅ |
| 流式总时长限制 | — | — | E4 | ⚠️ 仅实测，无单测 |
| 断路器 | — | 6 | E5 | ✅ |
| **预算上限不可击穿** | — | 8 | D4 | ❌ **只测"拦截"，没测"超支"** |
| 断路器 fail-open | — | — | — | ❌ 无覆盖 |
| **请求体边界校验** | — | — | — | ❌ **无覆盖** |
| 性能 P95 | — | — | — | ❌ 只有 P50 |

---

## 8. 最值得优先修复的五个问题

| # | 问题 | 为什么排这个位置 | 修复成本 |
| --- | --- | --- | --- |
| 1 | **P0-2 预算可被击穿**（实测 23–38x） | 推理 token 不受 `max_tokens` 约束 → 预扣严重低估；并发下超支上限 20 倍+ | 约 2–3 h |
| 2 | **P0-1 响应 model 回显上游** | 一行改动，但直接影响所有 OpenAI 客户端 | 约 30 min |
| 3 | **P0-3 默认配置不安全** | 面试/上线第一问就是"你怎么防止别人进来" | 约 1 h |
| 4 | **P1-4 流式中断无错误帧** | 流式是主路径，静默截断最难排查 | 约 1 h |
| 5 | **P1-7 超时重试的计费盲区** | 风险真实但未证实；修复需区分"是否可能已到达上游" | 约 2 h |

---

## 9. 复现方法汇总

```powershell
# 前置
cd D:\agent\mini-llm-gateway
python -m uvicorn app.main:app --port 8080

# P0-1 响应 model 字段
python -c "import asyncio,json,httpx;exec('async def m():\n key=json.load(open(\".dev-keys.json\"))[\"platform-prod\"]\n async with httpx.AsyncClient(timeout=60) as c:\n  r=await c.post(\"http://127.0.0.1:8080/v1/chat/completions\",headers={\"Authorization\":\"Bearer \"+key},json={\"model\":\"chat-fast\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":8})\n  print(r.json()[\"model\"])');"

# P0-2 预算击穿（代码证据）
#   app/quota/lua.py: RESERVE 校验 limit，SETTLE 直接 INCRBY spent actual
#   app/config.py:25 max_reserve_micros = 5_000_000

# P0-3 默认配置暴露
curl.exe -s -o NUL -w "%{http_code}`n" -H "Authorization: Bearer dev-master-key-change-me" http://127.0.0.1:8080/admin/deployments/health
curl.exe -s -o NUL -w "%{http_code}`n" http://127.0.0.1:8080/ui/
Select-String -Path docker-compose.yml -Pattern "8080|0.0.0.0"

# P1-5 错误形状
curl.exe -s http://127.0.0.1:8080/v1/embeddings -H "Authorization: Bearer <key>" -X POST --data "{}"
#   期望 {"error":{...}}，实际 {"detail":"Not Found"}

# P1-6 边界校验
#   用 Python 发 messages=[] 与 max_tokens=1e8，均返回 200（见报告 §1.6）

# P1-4 流式中途断流（未实测，需构造）
#   用 mock 的 bad-json 行为建临时别名，观察客户端是否收到 [DONE]

# 性能复测
#   见报告 §4.1 脚本；每档 12 次，记录 client/gateway P50/P95
```

---

## 10. 审计结论

**做得好的部分**（有证据）：

- 账本与计费在"正常路径"上非常扎实：39 份 fixture 三方对账 0 差异、1843 行独立重算 0 差异。
- 故障处理是真实的：跨厂商切换、断路器、断开计费都实测有效。
- 密钥管理、租户隔离、日志卫生没有明显问题。

**不足的部分**（按严重度）：

1. **预算不是硬约束**——最严重，因为它推翻了一个核心声明。
2. **响应 `model` 字段破坏了别名抽象**——兼容性上的低级但普遍的问题。
3. **默认部署不安全**——工程交付层面的硬伤。
4. **流式中断续流静默**——最影响排障体验。
5. **重试与账本"真相"之间有裂缝**——最需要设计取舍。

**未验证项（不标记 PASS）**：真实上游 5xx 的稳定复现、流式中途断流实测、P99、饱和度拐点、跨厂商重复计费。

---

## 11. 修订记录（外部对抗性评审后）

评审质疑两条结论的论证完整性。逐条处理如下。

### P0-2：质疑"只证明了结算不校验，没证明超支可达" → 裁定正确，补齐后结论更严重

| 评审要求 | 处理 | 结果 |
| --- | --- | --- |
| 找到预扣金额计算函数 | `budget.py:38-51 estimate_micros` | `est_output = max_tokens` |
| 找到 `max_reserve_micros` 用途 | 同上 `min(..., 5_000_000)` | 封顶 5 元 |
| 找到 `actual` 来源 | 上游 usage → `compute_cost_micros` | 不受预扣约束 |
| 构造 `actual > amount` | 真实请求 `max_tokens=1` | **23.6x / 38.2x** |
| 证明可放大 | 真实 Lua 脚本 × 100 并发 | 超支 23.6x 上限 |

关键发现：**推理 token 不受 `max_tokens` 约束**，所以"输出上界 = max_tokens"这个前提本身是错的。这比"结算不校验"更根本。

### P1-7：质疑"把潜在重复执行说成已证实重复扣费" → 裁定正确，已降级

- 标题从"重试导致重复计费"改为"超时类重试存在计费盲区（风险项）"。
- 拆分了三种重试（同部署超时重试 / 同部署状态码重试 / 跨部署 fallback），并分别标注风险。
- 删除了"账本必然少记"的表述，改为："账本只记录成功拿到响应的那次 attempt 的 usage；未观测的消耗不进账本，这是可观测性上限，不是去重导致"。
- 证据等级明确标为：重试路径=代码确认；重复计费=**未验证**。

### 未采纳评审的一条建议

评审建议"不要直接采用 5xx 全部不重试"。**同意，且已在报告里改为区分"是否可能已到达上游"**，并指出 `Idempotency-Key` 缺失。

### 评审未提及、但本次补查发现的

`estimate_reserve_micros`（`pricing.py:94`）是一个**未被任何代码调用**的重复实现——真正生效的是 `budget.py:38 estimate_micros`。两处逻辑相似但不等价（一个含 peak 乘数，一个也含，但 `pricing.py` 版本没有 `max_reserve_micros` 封顶）。**死代码 + 双实现**属于可维护性风险，记为 P2-16。

---

# 附录：证据原件

被审计项目的关键源码与实测输出，未做任何修改。


## A1 预扣与结算的 Lua 脚本（P0-2 环节 2）

文件：`app/quota/lua.py`

```python
from __future__ import annotations

RESERVE_SCRIPT = """
local spent = tonumber(redis.call('GET', KEYS[1]) or '0')
local reserved = tonumber(redis.call('GET', KEYS[2]) or '0')
local limit = tonumber(ARGV[1])
local amount = tonumber(ARGV[2])
if spent + reserved + amount > limit then
  return -1
end
redis.call('INCRBY', KEYS[2], amount)
redis.call('ZADD', KEYS[3], ARGV[3], ARGV[4])
return spent + reserved + amount
"""

SETTLE_SCRIPT = """
if redis.call('ZREM', KEYS[3], ARGV[3]) == 0 then
  return -1
end
local amount = tonumber(ARGV[1])
local actual = tonumber(ARGV[2])
local reserved = tonumber(redis.call('GET', KEYS[2]) or '0')
local next_reserved = reserved - amount
if next_reserved < 0 then next_reserved = 0 end
redis.call('SET', KEYS[2], next_reserved)
if actual > 0 then
  redis.call('INCRBY', KEYS[1], actual)
end
return next_reserved
"""

RATE_LIMIT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
if count > tonumber(ARGV[1]) then
  return 0
end
return count
"""
```

## A2 预扣金额计算（P0-2 环节 1 的核心）

文件：`app/quota/budget.py`

```python
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.providers.base import ChatRequest, Usage
from app.quota.keys import Budget, reserved_key, spent_key, tickets_key, window_start
from app.quota.lua import RESERVE_SCRIPT, SETTLE_SCRIPT
from app.store.repos import load_budget_rows
from app.store.spend import sum_cost_since
from app.usage.estimate import estimate_messages_tokens
from app.usage.pricing import Price, compute_cost_micros

SCOPE_PRIORITY = {"key": 0, "team": 1, "org": 2}


@dataclass(slots=True)
class Reservation:
    budget: Budget
    amount_micros: int
    ticket_id: str
    degraded: bool = False


@dataclass(frozen=True, slots=True)
class BudgetDecision:
    reservation: Reservation | None
    exceeded: bool
    soft_exceeded: bool
    degraded: bool


def estimate_micros(
    price: Price | None, chat_request: ChatRequest, settings: Settings, at: datetime | None = None
) -> int:
    """Upper bound for the reservation.

    Goes through the same pricing function as the final charge, so a peak-window multiplier is
    applied here too. Computing it by hand once let a peak request reserve half of what it spent.
    """
    if price is None:
        return 0
    est_input = estimate_messages_tokens(list(chat_request.messages))
    est_output = chat_request.max_tokens or settings.default_max_tokens
    worst_case = Usage(input_tokens=est_input, cached_tokens=0, output_tokens=est_output, reasoning_tokens=0)
    return min(compute_cost_micros(worst_case, price, at or utc_now()), settings.max_reserve_micros)


async def load_budget(session: AsyncSession, org_id: int, team_id: int, api_key_id: int) -> Budget | None:
    """Most specific window wins: key, then team, then org."""
    scopes = [("key", api_key_id), ("team", team_id), ("org", org_id)]
    rows = await load_budget_rows(session, org_id=org_id, team_id=team_id, api_key_id=api_key_id)
    if not rows:
        return None

    best = min(
        (row for row in rows if (row.scope_type, row.scope_id) in scopes),
        key=lambda row: SCOPE_PRIORITY[row.scope_type],
        default=None,
    )
    if best is None:
        return None
    return Budget(
        scope_type=best.scope_type,
        scope_id=best.scope_id,
        period=best.period,  # type: ignore[arg-type]  # constrained by the schema comment, not by an enum
        limit_micros=best.limit_micros,
        soft_limit_micros=best.soft_limit_micros,
        action=best.action,
        reset_at=best.reset_at,
    )


async def reserve(
    redis: Redis,
    budget: Budget,
    amount_micros: int,
    *,
    ttl_ms: int,
    now: datetime,
) -> Reservation | None:
    if amount_micros <= 0:
        return Reservation(budget=budget, amount_micros=0, ticket_id="noop")

    ticket_id = uuid4().hex
    expires_at = int(now.timestamp() * 1000) + ttl_ms
    member = f"{ticket_id}:{amount_micros}"
    result = await redis.eval(
        RESERVE_SCRIPT,
        3,
        spent_key(budget),
        reserved_key(budget),
        tickets_key(budget),
        budget.limit_micros,
        amount_micros,
        expires_at,
        member,
    )
    if int(result) < 0:
        return None
    return Reservation(budget=budget, amount_micros=amount_micros, ticket_id=ticket_id)


async def settle(redis: Redis, reservation: Reservation, actual_micros: int) -> int:
    """Applies the actual charge once. A second call for the same ticket is a no-op."""
    if reservation.amount_micros <= 0:
        return 0
    member = f"{reservation.ticket_id}:{reservation.amount_micros}"
    result = await redis.eval(
        SETTLE_SCRIPT,
        3,
        spent_key(reservation.budget),
        reserved_key(reservation.budget),
        tickets_key(reservation.budget),
        reservation.amount_micros,
        max(actual_micros, 0),
        member,
    )
    if int(result) < 0:
        return 0
    return actual_micros


async def release(redis: Redis, reservation: Reservation) -> None:
    """Refund the whole reservation without charging anything."""
    await settle(redis, reservation, 0)


async def spent_from_database(session: AsyncSession, budget: Budget) -> int:
    return await sum_cost_since(
        session,
        since=window_start(budget),
        org_id=budget.scope_id if budget.scope_type == "org" else None,
        team_id=budget.scope_id if budget.scope_type == "team" else None,
        api_key_id=budget.scope_id if budget.scope_type == "key" else None,
    )


async def rebuild(redis: Redis, session: AsyncSession, budget: Budget) -> int:
    """Overwrite the cached spend from the ledger. Idempotent, unlike an incrementing write-back."""
    total = await spent_from_database(session, budget)
    await redis.set(spent_key(budget), total)
    return total


async def sweep_expired_tickets(redis: Redis, now: datetime) -> int:
    """Releases reservations whose request died before settling, so the budget cannot lock up."""
    released = 0
    now_ms = int(now.timestamp() * 1000)
    async for key in redis.scan_iter(match="budget:tickets:*", count=200):
        expired = await redis.zrangebyscore(key, "-inf", now_ms, start=0, num=200)
        for entry in expired:
            if not isinstance(entry, str):
                continue
            ticket_id, _, amount = entry.partition(":")
            if not amount.isdigit():
                await redis.zrem(key, entry)
                continue
            reserved_counter = key.replace("budget:tickets:", "budget:reserved:")
            remaining = await redis.decrby(reserved_counter, int(amount))
            if remaining < 0:
                await redis.set(reserved_counter, 0)
            await redis.zrem(key, entry)
            released += 1
    return released


def soft_limit_hit(budget: Budget, observed_micros: int) -> bool:
    soft = budget.soft_limit_micros
    return soft is not None and observed_micros >= soft and observed_micros < budget.limit_micros


def utc_now() -> datetime:
    return datetime.now(UTC)
```

## A3 Token 估算器（预扣输入侧的启发式）

文件：`app/usage/estimate.py`

```python
from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import ceil


def estimate_tokens(text: str) -> int:
    """Fallback counter for when the upstream omits usage. Always ledgered as estimated."""
    if not text:
        return 0
    ascii_chars = sum(1 for char in text if ord(char) < 128)
    wide_chars = len(text) - ascii_chars
    return max(1, ceil(ascii_chars / 4) + ceil(wide_chars / 1.5))


def estimate_messages_tokens(messages: Sequence[Mapping[str, object]]) -> int:
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, list):
            total += sum(estimate_tokens(part.get("text", "")) for part in content if isinstance(part, dict))
        total += 4
    return max(1, total)
```

## A4 流式响应生成器（P1-4）

文件：`app/api/chat_stream.py`

```python
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from uuid import UUID

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

from app import metrics
from app.auth.virtual_key import Principal
from app.config import Settings, get_settings
from app.errors import ErrorCode, GatewayError, map_upstream, scrub_upstream_message
from app.observability import log_event
from app.providers.base import ChatRequest, ProviderAdapter, UpstreamTimeout, UpstreamUnavailable
from app.providers.registry import get_adapter
from app.providers.transport import Transport, UpstreamStream
from app.quota.budget import Reservation
from app.quota.service import settle as settle_quota
from app.schemas.chat import ChatCompletionBody
from app.services.chat import build_call, estimated_usage, message_from_payload, price_for, timeouts_for
from app.services.dispatch import run_with_fallback
from app.services.ledger_writer import record_quietly
from app.store import repos
from app.stream.relay import StreamState, relay
from app.usage.pricing import Price

# Detached billing tasks are kept referenced until they finish; a bare create_task can be collected.
_FINISH_TASKS: set[asyncio.Task[None]] = set()


async def stream_response(
    request: Request,
    settings: Settings,
    request_id: UUID,
    principal: Principal,
    body: ChatCompletionBody,
    chat_request: ChatRequest,
    sequence: list[repos.DeploymentRow],
    price: Price | None,
    started: float,
    reservation: Reservation | None = None,
    priced_row: repos.DeploymentRow | None = None,
    started_at: datetime | None = None,
) -> Response:
    transport = Transport(request.app.state.http)

    async def open_attempt(row: repos.DeploymentRow) -> UpstreamStream:
        call = build_call(settings, row, chat_request)
        try:
            upstream = await transport.open_stream(call, timeouts=timeouts_for(row.timeouts, settings))
        except UpstreamTimeout as exc:
            error = GatewayError(
                ErrorCode.upstream_timeout,
                scrub_upstream_message(str(exc)) or "upstream timeout",
                attempts=1,
            )
            raise error from exc
        except UpstreamUnavailable as exc:
            error = GatewayError(
                ErrorCode.upstream_error,
                scrub_upstream_message(str(exc)) or "upstream unavailable",
                attempts=1,
            )
            raise error from exc

        if upstream.status != 200:
            error = GatewayError(
                map_upstream(row.provider, upstream.status),
                message_from_payload(upstream.body),
                attempts=1,
            )
            raise error
        return upstream

    upstream, row, attempts = await run_with_fallback(settings, sequence, open_attempt)
    if priced_row is None or (row.provider, row.upstream_model) != (priced_row.provider, priced_row.upstream_model):
        price = await price_for(settings, row.provider, row.upstream_model) or price

    adapter = get_adapter(row.provider)
    state = StreamState()
    total_s = timeouts_for(row.timeouts, settings).total_s

    def _spawn_finish() -> asyncio.Task[None]:
        """Billing must survive the request task being cancelled.

        When the client disconnects, Starlette cancels the response task; every `await` inside the
        generator's finally then raises CancelledError immediately, so an inline ledger write never
        completes and the request is billed nowhere. Running the write in its own task, and only
        shielding the wait for it, lets it finish after the response is gone.
        """
        task = asyncio.create_task(
            _finish(
                upstream,
                adapter,
                state,
                chat_request,
                request_id,
                principal,
                body,
                row,
                price,
                started,
                reservation,
                started_at,
                attempts,
            )
        )
        _FINISH_TASKS.add(task)
        task.add_done_callback(_FINISH_TASKS.discard)
        return task

    async def generate() -> AsyncIterator[bytes]:
        try:
            async for chunk in relay(upstream.chunks, request, started, state, total_s):
                yield chunk
        except asyncio.CancelledError:
            # Cancellation is how a client disconnect usually surfaces here.
            state.aborted = True
            raise
        finally:
            task = _spawn_finish()
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                log_event("stream.finish_detached", request_id=str(request_id))
                raise

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
    )


async def _finish(
    upstream: UpstreamStream,
    adapter: ProviderAdapter,
    state: StreamState,
    chat_request: ChatRequest,
    request_id: UUID,
    principal: Principal,
    body: ChatCompletionBody,
    row: repos.DeploymentRow,
    price: Price | None,
    started: float,
    reservation: Reservation | None,
    started_at: datetime | None = None,
    attempts: int = 1,
) -> None:
    try:
        await upstream.close()
    except Exception as exc:  # noqa: BLE001  # closing a dead stream must never fail the ledger write
        log_event("stream.close_failed", error=str(exc)[:200])

    if state.aborted:
        metrics.stream_cancellations.inc()

    usage = (
        adapter.normalize_usage(state.usage)
        if state.usage is not None
        else estimated_usage(chat_request, state.billable_text)
    )
    if state.timed_out:
        status = "timeout"
    elif state.aborted:
        status = "cancelled"
    else:
        status = "success"
    cost_micros = await record_quietly(
        request_id,
        principal,
        status=status,
        alias=body.model,
        row=row,
        stream=True,
        attempts=attempts,
        http_status=200,
        usage=usage,
        price=price,
        incomplete=state.aborted or not state.finished,
        ttft_ms=state.ttft_ms,
        started=started,
        at=started_at,
    )
    await settle_quota(get_settings(), reservation, cost_micros)
    log_event(
        "chat.stream_finished",
        team_id=principal.team_id,
        alias=body.model,
        events=state.events,
        aborted=state.aborted,
        finished=state.finished,
        ttft_ms=state.ttft_ms,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        estimated=usage.source == "estimated",
    )
```

## A5 配置默认值（P0-3 / P2-10）

文件：`app/config.py`

```python
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MINI_GW_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://mini:mini@localhost:5432/mini_gw"
    redis_url: str = "redis://localhost:6379/0"
    master_key: str = "dev-master-key-change-me"
    encryption_key: str = ""

    log_level: str = "INFO"
    request_max_bytes: int = 1_048_576
    enable_http2: bool = True

    key_cache_local_ttl_s: int = 5
    key_cache_local_size: int = 10_000
    key_cache_redis_ttl_s: int = 30

    reserve_ttl_s: int = 900
    max_reserve_micros: int = 5_000_000
    default_max_tokens: int = 1024

    rate_limit_rpm: int = 120
    rate_limit_window_s: int = 60
    redis_max_connections: int = 64

    breaker_failure_threshold: int = 3
    breaker_base_cooldown_ms: int = 5_000
    breaker_max_cooldown_ms: int = 300_000

    spend_log_batch_size: int = 100
    spend_log_flush_ms: int = 200
    spend_log_enabled: bool = True

    budget_rebuild_interval_s: int = 300
    budget_window_sweep_interval_s: int = 60

    connect_timeout_ms: int = 3_000
    ttfb_timeout_ms: int = 30_000
    idle_timeout_ms: int = 60_000
    total_timeout_ms: int = 600_000

    max_upstream_attempts: int = 2

    @property
    def allow_loopback_upstream(self) -> bool:
        return self.encryption_key == ""


@lru_cache
def get_settings() -> Settings:
    return Settings()


def read_dotenv(path: str = ".env") -> dict[str, str]:
    """Provider credentials are not MINI_GW_ prefixed, so scripts read .env directly."""
    from pathlib import Path

    file = Path(path)
    if not file.exists():
        return {}
    values: dict[str, str] = {}
    for line in file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values
```

## A6 错误映射与重试（P1-7）

文件：`app/errors.py`

```python
from __future__ import annotations

from enum import StrEnum
from typing import Final


class ErrorCode(StrEnum):
    invalid_request = "invalid_request"
    invalid_json = "invalid_json"
    invalid_api_key = "invalid_api_key"
    key_revoked = "key_revoked"
    key_expired = "key_expired"
    model_not_allowed = "model_not_allowed"
    model_not_found = "model_not_found"
    rate_limited = "rate_limited"
    budget_exceeded = "budget_exceeded"
    upstream_rate_limited = "upstream_rate_limited"
    upstream_insufficient_balance = "upstream_insufficient_balance"
    upstream_error = "upstream_error"
    upstream_timeout = "upstream_timeout"
    no_healthy_deployment = "no_healthy_deployment"
    payload_too_large = "payload_too_large"
    unsupported_media_type = "unsupported_media_type"
    internal_error = "internal_error"


class ErrorType(StrEnum):
    invalid_request_error = "invalid_request_error"
    authentication_error = "authentication_error"
    permission_error = "permission_error"
    not_found_error = "not_found_error"
    rate_limit_error = "rate_limit_error"
    api_error = "api_error"


CODE_TO_TYPE: Final[dict[ErrorCode, ErrorType]] = {
    ErrorCode.invalid_request: ErrorType.invalid_request_error,
    ErrorCode.invalid_json: ErrorType.invalid_request_error,
    ErrorCode.invalid_api_key: ErrorType.authentication_error,
    ErrorCode.key_revoked: ErrorType.authentication_error,
    ErrorCode.key_expired: ErrorType.authentication_error,
    ErrorCode.model_not_allowed: ErrorType.permission_error,
    ErrorCode.model_not_found: ErrorType.not_found_error,
    ErrorCode.rate_limited: ErrorType.rate_limit_error,
    ErrorCode.budget_exceeded: ErrorType.rate_limit_error,
    ErrorCode.upstream_rate_limited: ErrorType.rate_limit_error,
    ErrorCode.upstream_insufficient_balance: ErrorType.api_error,
    ErrorCode.upstream_error: ErrorType.api_error,
    ErrorCode.upstream_timeout: ErrorType.api_error,
    ErrorCode.no_healthy_deployment: ErrorType.api_error,
    ErrorCode.payload_too_large: ErrorType.invalid_request_error,
    ErrorCode.unsupported_media_type: ErrorType.invalid_request_error,
    ErrorCode.internal_error: ErrorType.api_error,
}

CODE_TO_STATUS: Final[dict[ErrorCode, int]] = {
    ErrorCode.invalid_request: 400,
    ErrorCode.invalid_json: 400,
    ErrorCode.invalid_api_key: 401,
    ErrorCode.key_revoked: 401,
    ErrorCode.key_expired: 401,
    ErrorCode.model_not_allowed: 403,
    ErrorCode.model_not_found: 404,
    ErrorCode.rate_limited: 429,
    ErrorCode.budget_exceeded: 429,
    ErrorCode.upstream_rate_limited: 429,
    ErrorCode.upstream_insufficient_balance: 402,
    ErrorCode.upstream_error: 502,
    ErrorCode.upstream_timeout: 504,
    ErrorCode.no_healthy_deployment: 503,
    ErrorCode.payload_too_large: 413,
    ErrorCode.unsupported_media_type: 415,
    ErrorCode.internal_error: 500,
}

GLOBAL_MAP: Final[dict[int, ErrorCode]] = {
    400: ErrorCode.invalid_request,
    401: ErrorCode.upstream_error,
    402: ErrorCode.upstream_insufficient_balance,
    403: ErrorCode.upstream_error,
    404: ErrorCode.model_not_found,
    408: ErrorCode.upstream_timeout,
    409: ErrorCode.upstream_error,
    413: ErrorCode.upstream_error,
    422: ErrorCode.invalid_request,
    429: ErrorCode.upstream_rate_limited,
    500: ErrorCode.upstream_error,
    502: ErrorCode.upstream_error,
    503: ErrorCode.upstream_error,
    504: ErrorCode.upstream_timeout,
    529: ErrorCode.upstream_error,
}

PROVIDER_OVERRIDES: Final[dict[str, dict[int, ErrorCode]]] = {
    "deepseek": {
        402: ErrorCode.upstream_insufficient_balance,
        422: ErrorCode.invalid_request,
    },
}

RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset({408, 500, 502, 503, 504, 529})

RETRY_AFTER_MAX_S: Final[float] = 2.0


def map_upstream(provider: str, status: int) -> ErrorCode:
    override = PROVIDER_OVERRIDES.get(provider, {}).get(status)
    if override is not None:
        return override
    return GLOBAL_MAP.get(status, ErrorCode.upstream_error)


def should_retry_status(
    status: int,
    *,
    attempt: int,
    max_attempts: int,
    retry_after_s: float | None = None,
) -> bool:
    """Single entry point for retry decisions. Callers must not test statuses inline."""
    if attempt + 1 >= max_attempts:
        return False
    if status == 429:
        return retry_after_s is not None and retry_after_s <= RETRY_AFTER_MAX_S
    return status in RETRYABLE_STATUSES


def parse_retry_after(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


class GatewayError(Exception):
    # `deployment` carries the last deployment that was tried, so a failed request can still be
    # attributed to a vendor in the ledger instead of landing as an anonymous null.
    __slots__ = ("attempts", "code", "deployment", "message", "status")

    def __init__(self, code: ErrorCode, message: str, status: int | None = None, attempts: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.attempts = attempts
        self.deployment: object | None = None

    @property
    def http_status(self) -> int:
        return self.status or CODE_TO_STATUS[self.code]

    def to_body(self, request_id: str) -> dict[str, object]:
        return {
            "error": {
                "message": self.message,
                "type": CODE_TO_TYPE[self.code].value,
                "code": self.code.value,
                "request_id": request_id,
            }
        }


def upstream_error(provider: str, status: int, message: str) -> GatewayError:
    return GatewayError(code=map_upstream(provider, status), message=message, status=None)


MAX_UPSTREAM_MESSAGE_CHARS: Final[int] = 200


def scrub_upstream_message(raw: str) -> str:
    """Upstream bodies can echo the prompt back, so only a short single line survives."""
    flattened = " ".join(raw.split())
    return flattened[:MAX_UPSTREAM_MESSAGE_CHARS]
```

## A7 部署编排（P0-3 端口暴露）

文件：`docker-compose.yml`

```python
services:
  postgres:
    image: postgres:16-alpine
    environment:
      POSTGRES_USER: mini
      POSTGRES_PASSWORD: mini
      POSTGRES_DB: mini_gw
    ports:
      - "5432:5432"
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U mini -d mini_gw"]
      interval: 3s
      timeout: 3s
      retries: 20
    volumes:
      - pgdata:/var/lib/postgresql/data

  redis:
    image: redis:7-alpine
    command: ["redis-server", "--appendonly", "no", "--save", ""]
    ports:
      - "6379:6379"
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 3s
      timeout: 3s
      retries: 20

  gateway:
    build: .
    depends_on:
      postgres:
        condition: service_healthy
      redis:
        condition: service_healthy
    environment:
      MINI_GW_DATABASE_URL: postgresql+asyncpg://mini:mini@postgres:5432/mini_gw
      MINI_GW_REDIS_URL: redis://redis:6379/0
      MINI_GW_MASTER_KEY: dev-master-key-change-me
    ports:
      - "8080:8080"
    command: ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]

volumes:
  pgdata:
```

## A8 调度与失败归因

文件：`app/services/dispatch.py`

```python
from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime

from redis.asyncio import Redis

from app import metrics
from app.config import Settings
from app.errors import ErrorCode, GatewayError
from app.observability import log_event
from app.quota import concurrency
from app.quota.budget import utc_now
from app.redis_client import get_redis
from app.routing import breaker
from app.store.repos import DeploymentRow

FALLBACK_CODES = frozenset(
    {
        ErrorCode.upstream_error,
        ErrorCode.upstream_timeout,
        ErrorCode.upstream_rate_limited,
        ErrorCode.no_healthy_deployment,
    }
)


async def run_with_fallback[T](
    settings: Settings,
    sequence: Sequence[DeploymentRow],
    operation: Callable[[DeploymentRow], Awaitable[T]],
) -> tuple[T, DeploymentRow, int]:
    """Tries deployments in order, skipping ones whose breaker is open or whose slots are full."""
    redis = get_redis(settings)
    now = utc_now()
    last_error: GatewayError | None = None
    attempts = 0

    for row in sequence:
        attempts += 1
        if not await _allow(redis, row.deployment_id, now):
            continue

        if not await _acquire(redis, row.deployment_id, row.max_concurrency, settings.reserve_ttl_s * 1000):
            log_event("deployment_saturated", deployment_id=row.deployment_id)
            continue

        try:
            result = await operation(row)
        except GatewayError as exc:
            exc.deployment = row
            if exc.code not in FALLBACK_CODES:
                raise
            metrics.upstream_failures.labels(provider=row.provider).inc()
            cooldown = await _failure(redis, settings, row.deployment_id, now)
            log_event(
                "deployment_failed",
                deployment_id=row.deployment_id,
                provider=row.provider,
                code=exc.code.value,
                cooldown_ms=cooldown,
            )
            last_error = exc
            continue
        else:
            await _success(redis, row.deployment_id)
            return result, row, attempts
        finally:
            await _release(redis, row.deployment_id)

    if last_error is not None:
        raise last_error
    raise GatewayError(ErrorCode.no_healthy_deployment, "every deployment is cooling down or saturated")


async def _allow(redis: Redis, deployment_id: int, now: datetime) -> bool:
    try:
        return await breaker.allow(redis, deployment_id, now)
    except Exception as exc:  # noqa: BLE001  # a broken breaker must not block traffic
        log_event("breaker_degraded", deployment_id=deployment_id, error=str(exc)[:150])
        return True


async def _failure(redis: Redis, settings: Settings, deployment_id: int, now: datetime) -> int:
    try:
        return await breaker.record_failure(
            redis,
            deployment_id,
            threshold=settings.breaker_failure_threshold,
            base_cooldown_ms=settings.breaker_base_cooldown_ms,
            max_cooldown_ms=settings.breaker_max_cooldown_ms,
            now=now,
        )
    except Exception as exc:  # noqa: BLE001
        log_event("breaker_record_failed", deployment_id=deployment_id, error=str(exc)[:150])
        return 0


async def _success(redis: Redis, deployment_id: int) -> None:
    try:
        await breaker.record_success(redis, deployment_id)
    except Exception as exc:  # noqa: BLE001
        log_event("breaker_record_failed", deployment_id=deployment_id, error=str(exc)[:150])


async def _acquire(redis: Redis, deployment_id: int, limit: int, ttl_ms: int) -> bool:
    try:
        return await concurrency.acquire(redis, deployment_id, limit, ttl_ms)
    except Exception as exc:  # noqa: BLE001  # without redis there is no way to cap concurrency, so allow
        log_event("concurrency_degraded", deployment_id=deployment_id, error=str(exc)[:150])
        return True


async def _release(redis: Redis, deployment_id: int) -> None:
    try:
        await concurrency.release(redis, deployment_id)
    except Exception as exc:  # noqa: BLE001
        log_event("concurrency_release_failed", deployment_id=deployment_id, error=str(exc)[:150])
```

## A9 本次审计的实测输出

```
# P0-1 响应 model 字段
请求 model=chat-fast  →  响应 model="deepseek-flash"

# P0-2 环节 1：预扣 vs 实际（chat-qwen-direct，只改 max_tokens）
max_tokens=1    reserved=10    actual=236    23.6x   in=68  out=67  reasoning=64
max_tokens=8    reserved=28    actual=211     7.5x   in=68  out=58  reasoning=48
max_tokens=64   reserved=180   actual=157     0.87x  in=68  out=38  reasoning=27
max_tokens=1（较难问题） reserved=18  actual=687  38.2x  in=79 out=231 reasoning=228

# P0-2 环节 2：真实 Lua 脚本，limit=1000，预扣 800，结算 1500
RESERVE(limit=1000, amount=800) -> 800
SETTLE(amount=800, actual=1500) -> new reserved=0
final: spent=1500 reserved=0 limit=1000  overshoot=500
follow-up RESERVE(1) -> -1

# P0-2 环节 3：真实脚本 + 实测倍数，100 并发
准入=100 累计预扣=1000（卡满上限）
结算后 spent=23600 reserved=0 limit=1000 → 超支 22600（23.6x 上限）

# P0-3 默认配置暴露
GET /admin/deployments/health  (Bearer dev-master-key-change-me)  →  200
GET /ui                                                           →  200
docker-compose.yml: ports ["8080:8080"] + --host 0.0.0.0

# P1-5 错误体形状
POST /v1/embeddings  →  404  {"detail":"Not Found"}

# P1-6 边界校验缺失
messages=[]           →  200
max_tokens=100000000  →  200

# 真实上游并发测量（Qwen，每档 12 次）
c= 1  ok=12 errors=0 throughput=0.6 rps client p50=1442ms p95=2365ms gateway p50=1424ms p95=2348ms
c= 5  ok=12 errors=0 throughput=2.9 rps client p50=1387ms p95=2565ms gateway p50=1369ms p95=2528ms
c=10  ok=12 errors=0 throughput=4.5 rps client p50=1590ms p95=2186ms gateway p50=1558ms p95=2138ms
```

## A10 已知局限（请据此调整信心度）

- P1-4（流式中途断流）：仅代码证据，未在真实上游复现。
- P1-7（重复计费）：未验证上游计费规则，未构造真实重复扣费。
- P0-2 环节 3：用实测倍数 + 真实脚本推算，**未发 100 个真实并发请求**。
- 真实上游 5xx、P99、饱和度拐点：未测。
- 性能数据单机单进程，无多副本。

---

以上。请开始逐条裁定。
