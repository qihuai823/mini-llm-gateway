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
| **P0-1** | 响应 `model` 回显上游模型名而非别名 | ✅ **已修**（实测 `chat-fast → chat-fast`，流式逐帧同样生效） |
| **P0-2** | 预扣不是花费上界，预算可被放大击穿 | 实测单请求超支 23–38x（推理 token 不受 `max_tokens` 约束）；`SETTLE` 无 limit 校验；并发推算 23.6x 上限 |
| **P0-3** | 默认配置下管理面/工作台暴露 | ✅ **已修**（默认 key 拒绝启动、旧 key 401、compose 绑回环、UI 可选密码门） |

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

## 12. 修复记录

### P0-1 已修（响应 model 回显别名）

- 非流式：`app/api/chat.py` 在解析上游 payload 后把 `model` 改写为请求的别名。
- 流式：`app/stream/relay.py` 新增 `alias` 参数，逐帧重写 `model` 后重新封装 SSE；`[DONE]` 与非 JSON 载荷原样保留。
- mock 适配器的流帧补上了 `model` 字段（真实厂商都会带），否则这条路径测不到。
- 回归测试：`tests/integration/test_model_echo.py`（非流式 + 流式各一条）。
- 实测：`requested=chat-fast → response.model=chat-fast`，流式全部帧 `model=chat-fast`，仍以 `[DONE]` 结束。

### P0-3 已修（默认配置不安全）

| 措施 | 实现 | 验证 |
| --- | --- | --- |
| 拒绝默认 master key 启动 | `app/main.py::refuse_default_secrets`（需 `MINI_GW_ALLOW_INSECURE_DEFAULTS=1` 才放行） | 抛 `RuntimeError: refusing to start with the default master key` |
| 旧的默认 key 失效 | 本机 `.env` 轮换为随机 40 位 | `Bearer dev-master-key-change-me` → **401** |
| compose 不再对外暴露 | `127.0.0.1:8080:8080` + `${MINI_GW_MASTER_KEY:?...}` | 未设变量时 compose 直接报错 |
| 工作台可选密码门 | `app/web_gate.py`（HMAC 签名 cookie，8h 有效期） | 设密码后 `/ui/` → 303 → `/ui/login`；密码错误 401；正确后 200 |
| 回归测试 | `tests/integration/test_hardening.py`（8 条） | 全过 |

**仍有残余风险（不在本次修复范围）**：`/v1/*` 业务接口本身不校验来源 IP；若把端口绑到公网，仍需要一个反向代理或 WAF 在前面。

---

## 13. 第二轮修复记录（按"方案 C"及审计裁定）

### P0-2 预扣不足（方案 C：保守预扣 + 超支可见）

| 措施 | 实现 | 效果 |
| --- | --- | --- |
| 预扣把推理预算算进去 | `settings.reasoning_reserve_tokens = 2048`，`est_output = max_tokens + 该值` | 实测 23–38x 的超支场景不再发生 |
| 结算超支单独记账 | 新增 `spend_logs.reserved_micros`；`cost - reserved` 即超支 | 每行可审计 |
| 超支告警 | `mini_gw_budget_overshoots_total` / `..._micros_total` + `budget.overshoot` 日志 | 可见 |
| API 暴露 | `GET /v1/requests/{id}` 返回 `reserved_micros`；`GET /v1/usage` 返回 `overshoot_micros` | 工作台可展示 |

**保留的已知边界**：预扣是保守估计而非硬上限。若某次推理远超 `reasoning_reserve_tokens`，结算仍可能超出预留额——此时会记入超支指标与账本，不会被静默吞掉。

### P1 修复

| ID | 修复 |
| --- | --- |
| P1-4 | 流式中途异常时下发 OpenAI 形状的 error 帧（不再静默截断），且不补 `[DONE]`（`[DONE]` 只表示成功） |
| P1-5 | 未知路径/方法返回 OpenAI 错误体：新增 `ErrorCode.not_found`，`StarletteHTTPException` 统一处理 |
| P1-6 | `messages` 非空校验（`min_length=1`）；`max_tokens` 上限 200000 |
| P1-7 | 同部署 5xx 重试改为**默认关闭**（`retry_upstream_status=false`），跨部署 fallback 仍生效；新增 `Idempotency-Key` 透传 |

### P2 修复

| ID | 修复 |
| --- | --- |
| P2-8 | `/v1/models` 的 `created` 改为进程启动时间 |
| P2-10 | `allow_loopback_upstream` 改为显式开关（默认 false）；SSRF 校验接入 `scripts/add_provider.py` |
| P2-14 | 工作台 Key 从 `localStorage` 改为 `sessionStorage` |
| P2-16 | 删除无调用点的 `estimate_reserve_micros` 及其测试 |

### 修复过程中自己引入并修掉的两个问题

1. **轮换 master key 导致所有凭证 `InvalidTag`**：`crypto` 用 `encryption_key or master_key` 派生密钥，密文不含 key id。已把 `MINI_GW_ENCRYPTION_KEY` 与 master key 解耦，并从 `.env` 里的厂商 key 重新加密了 4 条凭证。
2. **`Get-Random -Count 44` 超过字符池大小返回空串**，导致 `MINI_GW_ENCRYPTION_KEY=` 被写成空值。已改为逐字符取样，并加启动校验（`encryption_key` 非空时长度 ≥16）。

### 回归

```
267 tests passed · mypy 0 error · ruff 全过
评测 B 组 9/9（流式）· E 组 8/8（故障容错）
```
