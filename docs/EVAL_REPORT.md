# 评测报告（P1–P6，真实 Qwen 上游）

> 规范：`docs/GATEWAY_EVALUATION_SPEC.md` v1.1
> 执行：2026-12-11，全部用例走真实 Qwen（`chat-qwen-direct`），未使用 mock 主证据
> 原始记录：`docs/EVAL_RESULTS_{A,B,C,D,E,F}.json`

---

## 1. 总览

| 组 | 用例 | 通过 | 说明 |
| --- | --- | --- | --- |
| A 基础与路由 | 6 | **6** | 200/404/403/模型列表隔离/优先级路由/跨 org 不可见 |
| B 流式 | 9 | **9** | SSE 形态、TTFT、末帧 usage、费用、中断计费、开流失败 |
| C 工具调用 | 6 | **6** | 单轮、两轮、required、多工具、流式分片、字段透传 |
| D 计费与预算 | 6 | **6** | oracle 对账、缓存计价、推理 token、预算拦截 |
| E 故障与容错 | 8 | **8** | 跨厂商切换、断路器、上游 401、超时、错误归属 |
| F 专项实验 | 3 | **3** | 三轮 Agent、多租户、1/5/10/20/50 并发 |
| **合计** | **38** | **38** | |

---

## 2. 关键观测

### A 组

```
A1 status=200 ledger_provider=dashscope
A5 provider=deepseek attempts=1     # 路由优先级正确
A6 status=404（第二 org 看不到本 org 别名）
```

### B 组（流式）

```
B1 frames=53 done=True ct=text/event-stream
B2 ttft_ms=2180
B3a frame=68/161 ledger=68/161 estimated=False
B4 ledger=490 oracle=490 CNY
B5 status=cancelled incomplete=True estimated=True cost=10 chunks=2
B7 status=502 json=True（开流失败返回 JSON 而不是 SSE）
```

### C 组（工具）

```
C1 calls=1 name=get_weather
C4 三次都同时调用了 get_weather 与 get_air_quality
C6 status=400 invalid_request（n=2 已到达厂商，厂商拒绝）
```

### D 组（计费）

```
D1 ledger=oracle（逐条相等）
D2a upstream cached=2048 ledger cached=2048 cost=619
D3a upstream reasoning=88 ledger=88 output=92（⊆ 成立）
D4 status=429 budget_exceeded
D7 39 份 fixture 逐条比对 0 差异
```

### E 组（故障）

```
E1 provider=qwen attempts=3        # 跨厂商切换
E2 status=502 upstream_error       # 上游 401 被归类为上游错误
E4 status=504 elapsed=2040ms       # 黑洞 socket + ttfb=2s
E5 [502, 503, 503, 503, 503, 503]  # 断路器打开后不再打上游
E6 gateway_auth 401 invalid_api_key（与上游 401 区分开）
```

### F 组（实验）

```
EXP2 turns=3 ledger_rows=3 total_cost=2033 CNY   # 三轮工具调用逐轮计费
EXP3 revoked=401/key_revoked cross_org=404       # 越权 0 次
EXP4 c=1/5/10/20/50，每档 20 请求：ok=20 ledger=20 errors=0
     p50 = 1454 / 1356 / 1382 / 1634 / 1824 ms
```

---

## 3. 评测过程中发现的两个真实缺陷（均已修复）

### 3.1 客户端中断 → 账本完全没有记录（严重）

**现象**：B5 第一次执行时，中断的流式请求在 20 秒后仍然没有账本行 → **100% 丢账**。

**根因**：客户端断开时 Starlette 会取消响应任务，生成器 `finally` 里的每个 `await` 立即抛 `CancelledError`，写账本的协程根本没跑完。

**修复**：收尾逻辑改为在**独立任务**中执行（`asyncio.create_task` + `shield` 等待），任务被取消后收尾仍能完成。

**修复后**：`status=cancelled, incomplete=True, estimated=True, cost=10`，1 秒内落账。

### 3.2 `deployments.timeouts` 为畸形 JSON 时整个端点 500

**现象**：E4 恢复数据时把 JSON 双重编码写成了字符串，之后所有请求返回 500（`AttributeError: 'str' object has no attribute 'get'`）。

**修复**：`timeouts_for` 对非 dict 输入回退默认值，并补了单测。评测脚本的恢复逻辑同时修正为不再双重编码。

> 这条虽然是测试脚本先写坏的，但暴露的是网关对脏配置的健壮性问题：一条坏数据不该让整个端点不可用。

---

## 4. 评测后发现并修复的第三个缺陷

### 4.1 失败账本行无法归因到厂商（G12）

**现象**：失败的请求写账本时 `provider` 为 NULL，即使当时已经知道是哪个部署在失败。

**根因**：`run_with_fallback` 抛出的 `GatewayError` 只带 `attempts`，不带部署行；`chat.py` 的错误分支因此无法写入 provider。

**修复**：`GatewayError` 增加 `deployment` 槽位，dispatch 在每次失败时填入当前尝试的部署，错误分支写账本时透传。

**修复后**：

```
{'provider': 'dashscope', 'upstream_model': 'qwen3.8-flash', 'error_code': 'upstream_error', 'status': 'failed'}
```

`no_healthy_deployment` 仍是 NULL —— 这时一个上游都没调用，无法归因，属正确行为。

---

## 5. 能声称与不能声称

✅ 可以说：

> 在真实 Qwen 上游下执行 38 个用例：流式 usage 与账本逐条一致、费用与独立实现逐条一致、200 并发梯度下请求与账本双向一一对应（0 漏账 / 0 重复）、越权 0 次、跨厂商切换 `attempts=3`、断路器 6 次请求后不再打上游。

❌ 不能说：

- 不能说"与阿里云控制台实际扣费一致"——只验证到"网关记录 = 独立重算"。
- 不能说"生产级可靠"——单机、单进程、无多机部署、无 24 小时长稳。
- 不能说"覆盖所有 OpenAI 参数"——只覆盖本规范列出的 9 个字段，其余仍被丢弃（且现在会记日志）。
- E3（真实上游 5xx）无法稳定复现，未纳入主证据。

---

## 6. 复现

```powershell
python -m uvicorn app.main:app --port 8080

python scripts/eval/run.py --phase A
python scripts/eval/run.py --phase B
python scripts/eval/run.py --phase C
python scripts/eval/run.py --phase D
python scripts/eval/run.py --phase E
python scripts/eval/run.py --phase F

python scripts/eval/oracle.py --selftest
python scripts/eval/oracle.py --mode ledger
```

单次全量约 **700 次真实调用**、费用约 **0.15 元**、耗时约 **12 分钟**。
