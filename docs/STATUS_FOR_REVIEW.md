# 请对抗性评审：四个缺陷的最终状态是否被如实描述

> 这是项目作者对一条对外状态说明的自审报告，供独立评审。
> 评审对象：Mini LLM Gateway 在质量审计中发现的 P0-1、P0-2、P0-3、P1-7 四条缺陷的**最终状态**。

## 请逐条裁定

对下面每一条"状态声明"，请给出：**成立 / 夸大 / 误报 / 无法判定**，并说明理由。

然后回答：

1. 有没有把"部分修复"说成"已修复"？
2. 有没有把"未验证"说成"已缓解"？
3. 有没有把"设计取舍"包装成"缺陷已关闭"？
4. 以面试官视角，这四条里哪一条最容易被追问穿？

## 约束

- 只依据本报告附录里的证据，不要脑补未列出的内容。
- 区分"代码有改动""测试通过""实测数据""逻辑推演"四种证据等级。
- 不要为了鼓励而放宽标准。

---

# 状态声明

## P0-1 响应体 `model` 回显上游模型名 —— 声明：**已修复**

**原缺陷**：请求 `{"model":"chat-fast"}`，响应里 `model` 是 `"deepseek-flash"`。客户端按 `model` 分账/路由会被破坏。

**做了什么**：
- 非流式：解析上游 payload 后把 `model` 改写为请求的别名
- 流式：逐帧重写 `model` 再重新封装 SSE，`[DONE]` 与非 JSON 载荷原样保留
- mock 适配器的流帧补上 `model` 字段（真实厂商都会带），否则这条路径测不到

**证据**：
- 实测：`requested=chat-fast → response.model=chat-fast`；流式全部帧 `model=chat-fast`，仍以 `[DONE]` 结束
- 回归测试：`tests/integration/test_model_echo.py`（非流式 + 流式各一条）
- 提交：`b90ed93`

**状态：已修复。**

---

## P0-2 预算可被击穿 —— 声明：**strict 模式下修复；admit 模式下仍可能超支，但已明确标注**

**原缺陷**：结算阶段不校验预算上限；预扣金额只是估算，实测单请求实际花费可达预扣的 23–38 倍（推理 token 不受 `max_tokens` 约束）。

**做了什么（三层）**：

1. **结算阶段不校验上限**：**没有修，也不打算修**。结算时上游已经推理完、已经计费，此时再拦只是拒绝记账撤不回支出。硬上限只能建在准入阶段。
2. **`admit` 模式（默认）**：仍然可能超支。改动是：
   - 预扣增加 `reasoning_reserve_tokens=2048`，原 23–38 倍超支场景基本消除
   - 账本记录 `reserved_micros`，超支记指标 `mini_gw_budget_overshoots_total` 与日志
   - 价格缺失从"预扣 0 放行"改为**拒绝**
   - **仍然存在的漏洞**：admit 的输入估算只用字符启发式算 messages 文本，**不计算 tools 定义**，带工具调用时仍可能低估
3. **`strict` 模式**：新增准入硬上限
   - 输入用 UTF-8 字节上界（可证明，前提写在 `PREMISE` 常量）
   - 输出/推理用厂商声明上限 `max_output_tokens` / `max_reasoning_tokens`
   - 任何一项无法证明 → `402 budget_unevaluable`，不静默降级
   - 预扣不再被 `max_reserve_micros` 封顶（封顶会让上界变成谎言）

**证据**：
- 实测（真实厂商，加入能力声明后，端口 8081 起 strict）：
  - `chat-fast`（deepseek）：`bound_basis=bytes out_bound=393232 reserved=235946 USD`
  - `chat-qwen-direct`（qwen）：`bound_basis=bytes out_bound=262160 reserved=707868 CNY`
  - `chat-mock`：`out_bound=5 reserved=105 CNY`
- 测试：`tests/integration/test_budget_modes.py`（off 不拦 / admit 拦截 / strict 无声明拒绝 / strict 有声明准入并记录 provenance / strict 对账不健康时 fail-closed）、`tests/unit/test_bound.py`（13 条）
- 提交：`61ecd87`、`2b67f38`

**明确写出的残余边界**（文档 `docs/BUDGET_HARD_CAP.md` 第八、九、十节）：
1. **预算计数器不分币种**：USD 与 CNY 按 1:1 扣同一份额度
2. 依赖厂商守约；厂商超发仍会超
3. 对账最终一致；计数器不新鲜时 strict 直接拒绝
4. 多模态输入无 token 上界，strict 直接拒绝

**状态：strict 下"预算可被击穿"关闭；admit 下该缺陷仍存在，但性质从"未知漏洞"变成"明示的 best-effort"。**

---

## P0-3 默认部署不安全 —— 声明：**已修复**

**原缺陷**：默认 master key `dev-master-key-change-me` 可用；`/ui` 无鉴权；compose 绑 `0.0.0.0`。

**做了什么**：

| 措施 | 验证 |
| --- | --- |
| 默认 master key 拒绝启动（需 `MINI_GW_ALLOW_INSECURE_DEFAULTS=1` 才放行） | 抛 `RuntimeError: refusing to start with the default master key` |
| 本机 key 轮换为随机值 | `Bearer dev-master-key-change-me` → 401 |
| compose 绑定 `127.0.0.1:8080` + `${MINI_GW_MASTER_KEY:?...}` | 未设变量时 compose 直接报错 |
| `/ui` 可选密码门（HMAC 签名 cookie，8h） | 设密码后 `/ui/` → 303 → `/ui/login`，密码错 401，正确后 200 |

**证据**：
- 测试：`tests/integration/test_hardening.py`（8 条）
- 提交：`b90ed93`

**残余风险**（未被修复）：
- `/v1/*` 不校验来源 IP
- 鉴权缓存是**进程内 5 秒 TTL**，轮换 Key 后旧 Key 最长 5 秒内仍可能通过
- 不设 `MINI_GW_UI_PASSWORD` 时 `/ui` 仍开放（本地开发默认）

**状态：已修复，残余风险已列出。**

---

## P1-7 超时重试可能导致重复计费 —— 声明：**未关闭，只做了缓解**

**原缺陷**：第一次请求可能已被上游处理并计费，但响应丢失；网关重试后上游扣两次，账本只记可观测的一次。

**后来做了什么**（均为缓解，非修复）：

| 改动 | 状态 |
| --- | --- |
| `should_retry_status` 对 5xx 重试**默认关闭**（`retry_upstream_status=False`） | 改了 |
| 429 带 `Retry-After`≤2s 仍重试 | 保留 |
| **同部署超时重试**（`UpstreamTimeout` / `UpstreamUnavailable`，`max_upstream_attempts=2`） | **仍然存在** |
| **跨部署 fallback**（每次都是全新请求） | **仍然存在** |
| `Idempotency-Key` 透传 | 加了，但依赖调用方提供、厂商支持 |
| attempt 级追踪 | 没有，只有 `request_id` |
| "上游到底扣没扣费"的验证 | **从未验证** |

**证据**：
- `app/errors.py::should_retry_status` 增加 `retry_server_errors` 参数，默认 `False`
- `app/services/chat.py:116-129`：`UpstreamTimeout` / `UpstreamUnavailable` 仍 `continue` 重试
- `tests/unit/test_errors.py`：500/503 默认不重试；`retry_server_errors=True` 时才重试
- 提交：`2d49237`

**准确表述**：
> 同一部署超时后重试，可能让上游处理两次、而账本只记下可观测到的那一次。这个风险**没有被消除，也没有被验证**。

**状态：未关闭。** 它需要真实厂商的计费对账实验，或者 attempt 级幂等键，两样都没有。

---

# 汇总表（被评审的声明）

| ID | 声明 |
| --- | --- |
| P0-1 | 已修复 |
| P0-2 | strict 下修复；admit 下仍可能超支，已明确标注 |
| P0-3 | 已修复 |
| P1-7 | 未关闭，只做了缓解 |

---

# 附录：证据原件

## A1 非流式语义改写（`app/api/chat.py`）

```python
# Echo the alias the caller asked for, not the vendor's model name (gap: clients key
# accounting and routing on this field, and the alias is the gateway's abstraction).
if isinstance(payload, dict) and "model" in payload:
    payload["model"] = body.model
```

## A2 流式逐帧改写（`app/stream/relay.py`）

```python
def _frame(payload: str, alias: str) -> bytes:
    """One SSE frame carrying `payload`, with the model name forced to the requested alias."""
    if payload != DONE_MARKER:
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            event = None
        if isinstance(event, dict) and "model" in event:
            event["model"] = alias
            payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return f"data: {payload}\n\n".encode()
```

## A3 拒默认 master key 启动（`app/main.py`）

```python
def refuse_default_secrets(settings: Settings) -> None:
    if settings.master_key == DEFAULT_MASTER_KEY and not settings.allow_insecure_defaults:
        raise RuntimeError(
            "refusing to start with the default master key: set MINI_GW_MASTER_KEY "
            "(or MINI_GW_ALLOW_INSECURE_DEFAULTS=1 for a throwaway local instance)"
        )
```

## A4 三档准入核心（`app/quota/service.py`，节选）

```python
    mode = settings.budget_enforcement
    if mode == "off":
        return None
    ...
    if price is None:
        metrics.quota_rejections.labels(reason="price_missing").inc()
        raise _unevaluable("price_missing", "no active price row for this model")

    if mode == "strict":
        amount, basis, estimated_input, output_bound = await _strict_amount(redis, settings, price, chat_request)
    else:
        amount, basis, estimated_input, output_bound = _admit_amount(settings, price, chat_request, now)
    ...
    except Exception as exc:  # noqa: BLE001
        if mode == "strict":
            raise _unevaluable("counter_unavailable", str(exc)) from exc
        return await _degraded_check(session, budget, amount, exc)
```

## A5 字节上界与前提（`app/usage/bound.py`）

```python
def byte_input_bound(messages, tools) -> int:
    """Provable input bound under a byte-level BPE premise."""
    if _is_multimodal(messages):
        raise Unprovable(MULTIMODAL, "image/audio parts have no reliable token bound")
    return len(billable_payload(messages, tools))


PREMISE = (
    "Token count is bounded by UTF-8 byte length only for byte-level BPE encoders where a token "
    "encodes at least one byte. Under any other tokenizer this number is conservative but the "
    "guarantee does not hold."
)
```

## A6 重试策略（`app/errors.py`）

```python
def should_retry_status(status, *, attempt, max_attempts, retry_after_s=None, retry_server_errors=False):
    if attempt + 1 >= max_attempts:
        return False
    if status == 429:
        return retry_after_s is not None and retry_after_s <= RETRY_AFTER_MAX_S
    if status not in RETRYABLE_STATUSES:
        return False
    return retry_server_errors
```

## A7 能力声明来源（`docs/BUDGET_HARD_CAP.md` §10）

| Provider | 模型 | max_output_tokens | max_reasoning_tokens | 依据 |
| --- | --- | --- | --- | --- |
| deepseek | deepseek-flash | 393216（384K） | 393216 | api-docs.deepseek.com/quick_start/pricing |
| deepseek | deepseek-v4-pro | 393216 | 393216 | 同上 |
| qwen | qwen3.8-flash | 131072 | 262144 | help.aliyun.com/zh/model-studio/qwen3-8-flash |
| ollama | qwen2.5:3b | 8192 | 0 | ollama.com/library/qwen2.5:3b |
| mock | 5 种行为 | 5 | 0 | 本地契约 |

---

以上。请开始逐条裁定。
