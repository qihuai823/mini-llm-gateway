# Gateway Evaluation v1.1 — 评测规范（评审修订版）

> v1.0 → v1.1 变更依据：`docs/EVAL_REVIEW_RESPONSE.md`（外部评审裁定）
> 前置审计：`docs/STREAM_AUDIT.md`
> 状态：**规范待审，未执行任何用例，未修改业务代码**

---

## v1.1 变更摘要

| # | 变更 | 回应 |
| --- | --- | --- |
| 1 | 新增**独立计价 oracle**（禁止 import `app.usage.*`），D6 降级为一致性快照，新增 D7 | 循环论证 |
| 2 | C4/C6/实验 2/实验 4 判据全部收紧；C6 改用 `n=2` 判别 | 判据过松 |
| 3 | 新增 **P0.5 缺陷隔离**阶段，B5 前移，G4 探针优先 | 门禁顺序 |
| 4 | B2/B3/B8/C3/D2/D3/E4 拆成"上游已报告"与"上游未报告"两支 | 判据过严/不可靠 |
| 5 | E4 改用**本机黑洞 socket** 稳定触发超时；新增 E7 崩溃恢复 | 不可靠 / 缺维度 |
| 6 | A5 重定义为路由用例，与"真实 Qwen 评测"范围分离 | 范围歧义 |
| 7 | 成本按 token 假设、重试、人工时间重算 | 估算不可信 |
| 8 | 新增**声明边界表** | 防止过度表述 |

---

## 0. 原则

1. **主证据只来自真实 Qwen**；mock 仅用于"真实不可控"场景（如稳定 5xx），且必须标注 `supplementary`。
2. **独立 oracle 原则**：任何"账单正确"的结论，必须由**不导入网关计价代码**的实现验证。`reconcile.py` 复用同一函数，只能证明自洽，不能证明正确。
3. **双向对应原则**：涉及账本的用例，必须做**请求 ID 级**双向核对（每个 200 恰有 1 条账本；每条账本恰有 1 个 200），禁止只用聚合数比较。
4. **区分上游与网关**：判据是 `error.code` + 账本 `provider` 字段，不是 HTTP 状态码。
5. **Usage 缺失不得假定为 0**：必须落入 `estimated=true` 且估算值可被独立估算器复核。
6. **不重复已有充分证据的逻辑**（见 `TEST_COVERAGE.md` 第 3 节）。
7. **不改业务代码**；需改配置的用例只改数据库行，且记录原值并在结束时回滚。

---

## 1. 评测环境

| 项 | 要求 |
| --- | --- |
| 网关 | 本地 `uvicorn` 单进程；`MINI_GW_RATE_LIMIT_RPM` 调高避免自限流 |
| 上游 | 百炼 `compatible-mode`，模型 `qwen3.8-flash` |
| 模型别名 | **必须固化进 `seed.py`**：`chat-qwen`（单部署，qwen）/ `chat-qwen-failover`（deepseek 主 + qwen 备） |
| 价格行 | `provider=qwen`、`CNY`、`0.8 / 0.1 / 2.7` 元每百万 |
| 超时桩 | 本机"黑洞" TCP 服务：`accept()` 后**不回任何字节**，用于稳定触发 TTFB 超时（网络层桩，非 mock provider） |
| 数据留存 | 原始上游响应 JSON 落 `docs/fixtures/eval/<case>-<rid>.json`；账本导出为 CSV |
| 密钥 | 只从 `.env` 读；任何输出不得包含密钥 |

---

## 2. 观测与数据留存

每个用例必须留存三份数据，缺一不可：

| 数据 | 来源 | 用途 |
| --- | --- | --- |
| `raw_upstream` | 直连厂商的**同 payload** 响应（非流式）或客户端截获的 SSE 帧（流式） | 提供真实 token 基准 |
| `ledger` | `spend_logs` 对应行 | 网关记录 |
| `oracle` | `scripts/eval/oracle.py` 输出 | 独立计算 |

**oracle 约束**（用 AST 检查强制，复用 `test_layering` 思路）：

- 禁止 import `app.usage.*`、`app.services.*`
- 可以读 `price_versions` 表的**数值列**（配置，不是算法）
- 公式在 oracle 内部独立实现：`ceil((in-miss×P_in + cached×P_cached + out×P_out) × peak_bp / (1e6 × 1e4))`

---

## 3. A 组：基础请求与路由（6 Case）

| ID | 输入 | 预期 | 观测 | 失败判据 |
| --- | --- | --- | --- | --- |
| **A1** | `chat-qwen`，单轮短问，`max_tokens=16` | 200；content 非空；`usage.prompt_tokens>0` | `status` `usage` `rid` `ledger` | 非 200；usage 缺失；无账本行；`ledger.provider != qwen` |
| **A2** | `model=no-such-model` | 404 `model_not_found`；账本 `rejected`、`provider` 空 | `status` `code` `ledger` | 5xx；或无账本行 |
| **A3** | platform key 调 `chat-think`（只授权 research） | 403 `model_not_allowed` | `status` `code` `ledger` | 200 |
| **A4** | `GET /v1/models` | `data[].id` == 该团队授权集合 | 响应体 | 出现未授权别名 |
| **A5** | 调 `chat-fast`（deepseek 主、qwen 备） | 账本 `provider=deepseek`、`attempts=1` | `ledger` | 落到 qwen（主部署被误判不可用） |

> **A5 范围说明**：本条只验证**路由优先级**，与"本轮用真实 Qwen"无关。若 P0 探测发现 DeepSeek 不可用（余额/网络），本条**跳过并记录**，不得改用 Qwen 顶替结论。

| **A6** | 两 org 同名别名各自调用 | 都 200；账本 `org_id` 各自正确 | `ledger.org_id` | 一方命中对方部署 |

---

## 4. B 组：流式与 Usage（9 Case）

| ID | 输入 | 预期 | 失败判据 |
| --- | --- | --- | --- |
| **B1** | `stream=true`，问句**必须产生文本** | 200；`text/event-stream`；≥2 帧；以 `data: [DONE]` 结束 | 非 SSE；无 `[DONE]`；帧被改写 |
| **B2** | 同 B1（保证产生文本首帧） | 账本 `ttft_ms` 非空且 < 总耗时 | 为空；或 ≥ 总耗时 |
| **B2b** | 纯工具调用流（`tools` + 要求先调工具） | 记录 `ttft_ms` 实际值；**为空属已知行为（G9），不判失败** | 仅记录，不设失败条件 |
| **B3a** | 同 B1，**若**末帧 `choices=[]` 且含 usage | 账本 token 与末帧 usage 完全一致；`estimated=false` | 不一致 |
| **B3b** | 同 B1，**若**末帧不含 usage | 账本 `estimated=true` 且 token>0；计入"usage 缺失率" | `estimated=false` 且 token=0；或账本 0 费用 |
| **B4** | 同 B1 | `ledger.cost_micros` == **oracle 输出**（不是网关公式） | 差 1 微元以上 |
| **B5** | 收到首帧后 300ms 主动断开 | 见下方 7 项 | 任一未满足 |
| **B6** | 客户端不传 `stream_options` | 客户端侧末帧**带 usage**，且与账本一致 | 末帧无 usage 且账本 `estimated=false` |
| **B7** | base_url 指向死端口，`stream=true` | 502 `upstream_error`；响应为 JSON；账本 `failed` | 200 SSE |
| **B8** | 同 B1，抓完整字节 | `[DONE]` 前 usage 帧 ≤1 个；其余帧 `choices` ≥1 | 多个 usage 帧 |

### B5 判据（重写，7 项全过才算通过）

| # | 检查 | 观测 |
| --- | --- | --- |
| 1 | 断开被检测 | 账本 `status=cancelled` |
| 2 | 上游连接释放 | 网关日志无 `stream.close_failed`；随后 3 次正常请求均 200 |
| 3 | 账本标记 | `incomplete=true` |
| 4 | 缺 usage 时进估算 | `estimated=true` **且** `input_tokens>0` **且** `output_tokens≥0` |
| 5 | 估算值合理 | 与独立估算器（同算法独立实现）偏差 ≤30% |
| 6 | 票据最终状态 | Redis `reserved` 回落到 0（或该票已结算） |
| 7 | 不重复结算 | 重复收尾后 `reserved` 不再变化（连测 2 次） |

---

## 5. C 组：Tool Calling（6 Case）

| ID | 输入 | 预期 | 失败判据 |
| --- | --- | --- | --- |
| **C1** | `tools=[get_weather]`，问上海天气 | `finish_reason=tool_calls`；`function.name=get_weather`；arguments 可解析 | 无 tool_calls；arguments 不可解析 |
| **C2** | 回传 `role=tool` + `tool_call_id` + 结果 | 200；返回最终答案且不再调工具 | 再次返回 tool_calls；或 400 |
| **C3** | `tool_choice=required` | **只验证网关是否如实转发**：若上游 200 → 必有 tool_calls；若上游 400 → 记录"厂商不支持"，**不计入网关通过项** | 网关把上游 400 变成 5xx |
| **C4** | 设计为**必须两工具**的问题（先查天气再查 AQI） | `{tool_calls.name}` ⊇ `{get_weather, get_air_quality}`；连跑 3 次统计命中率 | 3 次均只调 1 个工具时，记为"模型行为未覆盖"，**不判网关失败**，但须如实记录 |
| **C5** | 流式 + tools，抓原始帧 | `delta.tool_calls` 分片出现；按 `index` 可拼出完整 arguments | 拼装失败 |
| **C6** | `n=2` + 直连/经网关对比 | 直连返回 **2 个 choices**，网关返回 **1 个** → 证明 `n` 被丢弃（G4 确认） | 两者返回相同 choices 数（说明字段未被丢弃） |

> C6 的期望是**暴露缺陷**。若网关意外返回 2 个 choices，说明 G4 已在别处修好，应更新缺口清单。

---

## 6. D 组：计费与预算（7 Case）

| ID | 输入 | 预期 | 失败判据 |
| --- | --- | --- | --- |
| **D1** | 非流式单轮 | `ledger.cost_micros` == **oracle**（独立实现） | 差 1 微元以上 |
| **D2a** | 长前缀连发两次，**若**上游报告 `cached_tokens>0` | 账本 `cached_tokens` 与上游一致，且按缓存单价计费 | 未记录；或按未命中价 |
| **D2b** | 同上，**若**上游未报告缓存 | 记录"未命中"；不判失败 | 仅记录 |
| **D3a** | 触发思考模式，**若** `reasoning_tokens>0` | 账本 `reasoning_tokens` ⊆ `output_tokens`，按输出价 | 超集；或未记录 |
| **D3b** | **若**无 reasoning 字段 | 判"未覆盖"，不判失败 | 仅记录 |
| **D4** | 团队预算调到极小值 | 429 `budget_exceeded`；账本 `rejected`、`cost=0`、`provider` 空 | 200；或产生上游调用 |
| **D5a** | 函数级重复结算 | 第二次返回"已结算"，`reserved` 只释放一次 | 扣两次 |
| **D5b** | **端到端**重复收尾（模拟响应重放） | 同一 `request_id` 不产生第二条账本；`reserved` 最终为 0 | 双账本；或额度未释放 |
| **D6** | `reconcile.py` | `discrepancies: 0`（**仅一致性快照**，不作为正确性证据） | 任何差异 |
| **D7** | **独立 oracle 对账**：30 条真实样本逐条比对 | `raw usage` == `ledger tokens`；`oracle cost` == `ledger cost`；不一致条数 = 0 | 任一不一致 |

---

## 7. E 组：故障与容错（7 Case）

| ID | 输入 | 预期 | 失败判据 |
| --- | --- | --- | --- |
| **E1** | DeepSeek 两个部署 base_url 改死端口，调 `chat-qwen-failover` | 200；账本 `provider=qwen`、`attempts>=2` | 5xx；或仍记 deepseek |
| **E2** | 无效 Qwen key | 502 `upstream_error`；账本 `failed` | 200；或账本 provider 空 |
| **E3** | 真实上游 5xx | **不可控，不列入主证据**；如需覆盖仅用 mock 并标 `supplementary` | — |
| **E4** | base_url 指向**本机黑洞 socket**，ttfb=2s | 504 `upstream_timeout`；账本 `failed`；耗时 ≈ 2s（±1s） | 返回 200；或 502；或耗时偏离 >1s |
| **E5** | E1 基础上连发 5 次 | 达到阈值后 503 `no_healthy_deployment`；此后上游调用数不再增长 | 持续打上游；或 500 |
| **E6** | (a) 网关错误 key (b) 上游 401 | (a) 401 `invalid_api_key`（无 provider 字段）(b) 502 `upstream_error` | 两者 code 相同 |
| **E7** | 预扣后 kill -9 网关，重启，等 TTL（设 `MINI_GW_RESERVE_TTL_S=2`） | 票据被清扫，`reserved` 回 0；账本无该请求行 | 额度永久占用；或产生幽灵账本 |

---

## 8. 阶段门禁与成本

| 阶段 | 内容 | 真实调用 | 费用(¥) | 人工(h) | 门禁（不通过即停） |
| --- | --- | --- | --- | --- | --- |
| **P0** | 环境：`chat-qwen` 入 seed、价格行、1 次冒烟 | 1 | ≈0 | 0.5 | 别名/价格缺失 |
| **P0.5** | 缺陷隔离：C6（3 次）、B5 小样本（2 次）、C5 流式工具（1 次） | ~8 | ≈0 | 0.3 | 若 G4/G5 确认 → 先修或标记基线 |
| **P1** | A1–A5 | ~8 | ≈0 | 0.2 | 账本缺失 |
| **P2** | D1、D2a/b、D3a/b、D5a/b、D7 + 实验 1（30 条） | ~45 | ≈0.01 | 0.5 | **token/cost 任一不一致 → 全停** |
| **P3** | B1–B4、B6、B8（含 B2b、B3a/b） | ~14 | ≈0 | 0.4 | usage 丢失或非 SSE |
| **P4** | C1–C5 | ~15 | ≈0 | 0.4 | tools 透传失败 |
| **P5** | E1、E2、E4、E5、E6（含 DB 改回滚） | ~25 | ≈0 | 0.6 | 错误归属混乱 |
| **P6** | E7 + 实验 2（3 轮）、实验 3（6 路径）、实验 4（5 档×100 + 4 worker×100） | ~900 | ≈0.15 | 1.5 | 漏账/重复账/预算超额 |

**总计**：约 **1000 次**真实调用、**≈0.2 元**、人工 **≈4.4 小时**。

口径假设：单轮 40/30 tokens；Agent 两轮约 700/350；流式 40/60；失败重跑按 1.2 倍计入。

---

## 9. 声明边界（写入 README 前必须对照）

| 能力 | 可声称 | 不可声称 |
| --- | --- | --- |
| 流式 | SSE 透传、usage 收集、中断估算 | 总时长上限（G1）、流式工具费用估算完整（G5） |
| 请求兼容 | 已支持字段见 schema | 完整 OpenAI 兼容（G4） |
| 计费 | 整数微元、峰谷、分档、落盘前返回 | 正确性已验证（需 P2/D7） |
| 容错 | 断路器状态机、跨厂商实测 | 流式 total timeout、attempts 精确（G2） |
| 多租户 | SQL/HTTP 层 6 条路径 | 真实上游端到端验收（实验 3） |

---

## 10. 不在本次范围

- 多机、K8s、消息队列
- 24 小时长稳（已有 7 分钟版本）
- 重复单测已覆盖的纯逻辑
- 修复任何缺口（另开一轮）
