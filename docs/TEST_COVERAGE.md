# 现有测试覆盖矩阵（评测前置盘点）

> 快照：commit `4b5954a`，`python -m pytest -q` = **215 passed**
> 目的：确认哪些证据已经充分、哪些必须靠真实上游评测补，避免重复执行。

---

## 1. 测试资产总览

| 文件 | 用例数 | 覆盖目标 | 证据强度 |
| --- | --- | --- | --- |
| `tests/unit/test_pricing.py` | 6 | 计价公式、缓存/推理不重复计费、向上取整 | **强**（纯函数，参数化） |
| `tests/unit/test_peak_pricing.py` | 9 | 峰谷窗口边界、周末、乘数先于取整、预扣也按峰价 | **强** |
| `tests/unit/test_sse.py` | 7 | 帧重组、`[DONE]`、CRLF、注释行、多行 data | **强** |
| `tests/unit/test_auth.py` | 9 | 密钥前缀/哈希、Bearer 解析、吊销与过期区分、LRU 缓存 | **强** |
| `tests/unit/test_errors.py` | 7 | 错误码映射、provider 覆盖、重试决策、消息脱敏 | **强** |
| `tests/unit/test_fallback.py` + `test_selector.py` | 9 | 同 tier 优先级、权重洗牌、候选完整性 | **强** |
| `tests/unit/test_quota_keys.py` | 5 | 日/月窗口 key 生成与翻转 | **强** |
| `tests/unit/test_security.py` | 3 | SSRF 形态、环回开关 | **强** |
| `tests/unit/test_qwen_adapter.py` | 5 | 嵌套 usage 解析、clamp、Bearer 头 | **强** |
| `tests/unit/test_ollama_adapter.py` | 9 | 无凭证不发头、`stream_options` 注入、usage 归零 | **强** |
| `tests/unit/test_tools_passthrough.py` | 3 | `tools`/`tool_choice` 进上游 body、`tool_calls` 消息不被剥离 | **中**（只验构造，未验真上游） |
| `tests/unit/test_generic_provider.py` | 5 | 未注册 provider 回退通用适配器 | **强** |
| `tests/unit/test_layering.py` | 50 | `app/store/` 外禁止构造 SQL | **强**（含变异验证） |
| `tests/integration/test_chat_api.py` | 13 | 端到端（**mock 上游**）：200/404/403/413/502、流式顺序、账本先于响应、账本失败 500、重复 request_id 不双记、usage 缺失回退估算、fallback | **中**（逻辑对，上游是 mock） |
| `tests/integration/test_quota.py` | 8 | 预扣上限、结算退款、幂等、过期释放、200 并发/50 额度、限流 | **强** |
| `tests/integration/test_breaker.py` | 6 | 三态、阈值、半开单探、冷却递增与封顶、成功复位 | **强** |
| `tests/integration/test_tenant_isolation.py` | 6 | 跨 org 别名、同名归属、无授权 403、借用凭证、吊销/过期 | **强**（SQL/HTTP 层） |
| `tests/integration/test_metrics.py` | 4 | 业务指标存在与递增 | **强** |
| `tests/probe/probe_system.py` | — | 手工探测脚本（需环境变量，非 pytest 用例） | 非自动化 |

---

## 2. 评测用例 → 现有证据

| 用例 | 现有证据 | 强度 | 是否需要真实上游重跑 |
| --- | --- | --- | --- |
| A1 非流式 200 | `test_success_writes_priced_ledger_row` | 中 | **需要**（真实 usage） |
| A2 未知模型 404 | `test_unknown_model_returns_404_not_500` | 强 | 否 |
| A3 无授权 403 | `test_model_without_access_returns_403` | 强 | 否 |
| A4 模型列表隔离 | `test_models_endpoint_lists_only_granted_aliases` | 强 | 否 |
| A5 优先级路由 | `test_fallback` / `test_selector`（单测） | 中 | **需要**（真实账本 provider） |
| A6 同名别名归属 | `test_tenant_isolation::test_2` | 强 | 否（实验 3 再确认响应码） |
| B1 SSE 形态 | `test_streaming_returns_sse_ordering`（mock） | 中 | **需要** |
| B2 TTFT 记录 | **无断言** | 无 | **需要** |
| B3 末帧 usage | **无断言** | 无 | **需要** |
| B4 流式计费 | `test_pricing` 公式强；端到端无 | 中 | **需要** |
| B5 中断计费 | **无** | 无 | **需要（新增）** |
| B6 include_usage 注入 | `test_ollama_adapter::test_streaming_asks_for_usage_in_the_final_frame` | 强 | 否 |
| B7 开流失败 | **无** | 无 | **需要（新增）** |
| B8 帧顺序 | `test_sse` 解析层强 | 强 | 部分（真实厂商帧序需确认） |
| C1 工具调用透传 | `test_tools_passthrough`（body 构造） | 中 | **需要** |
| C2 两轮对话 | **无端到端** | 无 | **需要** |
| C3 `tool_choice=required` | **无** | 无 | **需要** |
| C4 多工具 | **无** | 无 | **需要** |
| C5 流式 tool_calls | **无** | 无 | **需要** |
| C6 白名单探针 | **无** | 无 | **需要（预期暴露缺口 G4）** |
| D1 账单一致 | `test_success_writes_priced_ledger_row` + 公式单测 | 中 | **需要** |
| D2 缓存计价 | `test_cached_tokens_are_not_billed_twice`（公式） | 中 | **需要**（真实缓存命中） |
| D3 推理 token | `test_reasoning_tokens_are_not_billed_twice` | 强 | 否（公式已证） |
| D4 预算耗尽 | `test_quota` 多项 | 强 | 否 |
| D5 结算幂等 | `test_settle_is_idempotent` | 强 | 否 |
| D6 对账 | 人工跑过（`SOAK.md` 记录 0 差异） | 中 | 否（可再跑一次作快照） |
| E1 跨厂商切换 | `scripts/demo_failover.py`（手工，已验证） | 中 | 否（脚本可复现，建议纳入评测记录） |
| E2 无效上游 key | **无** | 无 | **需要** |
| E4 上游超时 | **无** | 无 | **需要** |
| E5 断路器端到端 | `test_breaker` 状态机强；端到端无 | 中 | **需要** |
| E6 错误归属区分 | `test_errors` 映射表 | 强 | 部分（需在真实 401 下确认） |

---

## 3. 已充分、本轮不重复执行

以下 6 类证据足以支撑结论，**评测阶段不再重复跑**：

1. 计价公式与取整（`test_pricing`、`test_peak_pricing`）
2. SSE 解析与 `[DONE]`（`test_sse`）
3. 密钥解析、吊销、过期、缓存（`test_auth`）
4. 错误码映射与重试决策（`test_errors`）
5. 预算原子性：200 并发 / 50 额度、结算幂等、过期释放（`test_quota`）
6. 断路器状态机（`test_breaker`）、租户隔离 SQL 层（`test_tenant_isolation`）

---

## 4. 结构性发现

| 发现 | 含义 |
| --- | --- |
| 集成测试的 13 个用例**全部走 mock 上游** | "真实上游"这一维度在自动化测试里是**空白** |
| 流式相关自动化只有 1 个（顺序断言） | 流式是本项目最复杂的路径，却是测试最薄的地方 |
| `tests/probe/probe_system.py` 不是 pytest 用例 | 已有手工探测能力，但未纳入回归 |
| 50 个 layering 用例是结构性检查 | 计入 215 但非业务行为，引用测试数时应说明 |

其中前两条正是本次评测要补的：**真实上游**（A/C/E 组）与**流式深度**（B 组）。
