# 预算策略与硬上限：决策、实现审查与改造方案

> 状态：**设计文档 + 只读审查**。本轮未修改任何代码，未运行任何会写账本的测试。
> 决策已定：`off` / `admit` / `strict` 三档，`admit` 为默认且明确是 best-effort。

---

## 一、策略定义（已决策）

| 模式 | 准入用什么金额 | 是否承诺硬上限 | 不可估算时 |
| --- | --- | --- | --- |
| `off` | 不预扣，不做预算拒绝 | 否（只记录实际用量与费用） | 照常放行 |
| `admit`（默认） | 契约 + 估算的预扣金额 | **否**，best-effort | 放行并标记 |
| `strict` | 只有能**证明**完整请求费用上界时才算 | **是** | **拒绝** |

### strict 的额外规则

1. **不得静默降级**。任何一项（输入上界、输出上界、推理上界、价格）无法证明，就拒绝，不能退回 `admit` 的估算。
2. 拒绝必须可解释：响应与账本要能回答"缺哪一项证明"。

### 语义边界（必须写进对外文档）

- `admit` 下，"预扣" 是**估算占用**，不是上限；
- `strict` 下，"拒绝" 是**准入拒绝**，不是"结算时补救"——结算阶段做不到硬上限（钱已花）；
- `off` 下，"不控制" 不等于 "不记录"：账本仍然完整。

---

## 二、对原方案的修正（按决策执行）

| 原方案 | 修正 |
| --- | --- |
| `max_tokens > 模型上限一半` 升级到保守策略 | **删除**。该阈值没有依据，不能进入实现 |
| 输入上界只算 `messages` 文本 | 必须覆盖**完整计费输入**：system、历史消息、tool 定义、以及其它被计费内容（图片/多模态部件） |
| 输出上界 = `max_tokens + 固定预留` | 推理 token 必须纳入上界；**无法证明推理上界时 strict 拒绝**，不能靠固定预留充当上界 |
| 价格缺失 → 预扣 0 | 预算开启时**一律拒绝**（`off` 除外） |
| 把估算称作"上界" | 必须区分三个概念（见下），估算不得包装成证明 |

### 三个必须分开的概念

| 概念 | 含义 | 谁提供 | 可证明性 |
| --- | --- | --- | --- |
| **本地估算** | `estimate_tokens` 的字符启发式 | 本项目 | ❌ 只是猜测，可能低估 |
| **厂商契约** | `max_tokens` 语义、响应里的 `finish_reason`、厂商声明的最大输出 | 厂商 | ⚠️ 依赖厂商守约 |
| **可证明上界** | 字节数上界（`tokens ≤ UTF-8 字节数`）；或已知的模型声明上限 | 数学/厂商文档 | ✅ |

`admit` 可以用本地估算；`strict` 只接受第三类。

---

## 三、只读审查：8 个问题

### 1. 当前 RESERVE 金额的计算路径

```
chat.py:107  reservation = await acquire_quota(session, settings, principal, chat_request, price)
  └─ quota/service.py:45  budget = await load_budget(...)         # 无预算 → None，直接放行
  └─ quota/service.py:49  amount = estimate_micros(price, chat_request, settings)
  └─ quota/service.py:50  if amount <= 0: return None             # ← 静默放弃控制
  └─ quota/budget.py:81   reserve(redis, budget, amount, ttl_ms=...)
        └─ lua RESERVE_SCRIPT: spent + reserved + amount > limit → -1
```

`estimate_micros`（`budget.py:38-51`）：

```python
est_input = estimate_messages_tokens(messages)  # 字符启发式
est_output = (max_tokens or default_max_tokens) + reasoning_reserve_tokens  # 固定 2048
return min(compute_cost_micros(...), max_reserve_micros)
```

**结论**：金额是"估算 + 固定推理余量"，且被 `max_reserve_micros`（5 CNY）封顶。

### 2. 每种 Provider 是否有可验证的输入/输出/推理上界

| Provider | 输入上界 | 输出上界 | 推理上界 |
| --- | --- | --- | --- |
| deepseek | ❌ 只有字符估算 | ❌ 无声明 | ❌ 无 |
| qwen（dashscope） | ❌ 同上 | ❌ 无声明 | ❌ 无（实测 `max_tokens=1` 产出 228 推理 token） |
| ollama | ❌ 同上 | ❌ 无声明 | ❌ 无 |
| mock | ✅ 固定 usage（测试替身） | ✅ 固定 5 | ✅ 0 |
| generic（自定义厂商） | ❌ | ❌ | ❌ |

**依据**：
- `price_versions` 表（`models.py:126-147`）没有 `max_output_tokens` / `context_window` / 推理上限字段；
- `deployments` 表（`models.py:91-107`）没有模型能力字段；
- 依赖里没有 tokenizer（`pyproject.toml` 无 `tiktoken`）；
- `app/schemas/chat.py:16` 的 `MAX_OUTPUT_TOKENS = 200_000` 是**请求校验上限**，不是模型声明上限。

**结论：目前没有任何真实 Provider 具备可验证的输出/推理上界。**

### 3. 现有价格表是否足以计算最坏情况费用

**够一半。**

`price_versions` 有：`input / cached / output / reasoning` 单价（每百万）、币种、版本、生效时间、`peak_multiplier_bp`、`peak_windows`、`peak_weekdays_only`。

所以：**给定 token 数，最坏费用可以精确算出来**（含高峰乘数，`compute_cost_micros` 已实现）。

缺的是：**token 数本身的上界**，以及"价格缺失"的处理——`resolve_price` 查不到时返回 `None`，`estimate_micros` 返回 0，`acquire` 因此 `return None`，**完全不设防**。

### 4. Lua 原子预扣是否覆盖所有预算请求

**基本覆盖，但有三个旁路。**

覆盖：`chat.py:107` 在 `if body.stream` 分支**之前**调用，流式与非流式都走同一个 `acquire`；Lua 里 `spent + reserved + amount > limit` 是原子的，并发不会超卖预留。

旁路：

| 旁路 | 位置 | 后果 |
| --- | --- | --- |
| 没有配置预算 | `service.py:46-47` | 直接放行（设计如此） |
| `amount <= 0`（价格缺失） | `service.py:49-51` | **有预算也不控制** |
| Redis 异常 → 降级 | `service.py:61-62`、`77-83` | 用 DB 花费判断，但 DB 不含"在途预留"，且失败后返回 `None`（无预留） |

### 5. 预留过期、请求中断、进程异常

| 情形 | 现状 | 结论 |
| --- | --- | --- |
| 正常结束 | `settle` 原子扣预留、加实际花费 | ✅ |
| 客户端中断（流式） | `chat_stream` 的收尾跑在独立任务里，仍会 `settle` | ✅ |
| 请求异常 | `chat.py:168` `settle_quota(..., 0)` 全额释放 | ✅ |
| 进程崩溃 | 预留留在 ZSET，TTL `reserve_ttl_s=900`；`sweep_expired_tickets` 每 `budget_window_sweep_interval_s=60` 秒清扫 | ⚠️ 最多 15 分钟内预算被占住；不丢钱 |
| **账本写了但 settle 没跑**（崩溃在两者之间） | 账本有行，Redis `spent` 没加 | ❌ **该窗口的花费计数永久偏低** |
| 窗口滚动 | `scope_key` 含 `window_token(reset_at)`，滚动后自动换 key | ✅ 不需要重置 |

`rebuild()`（`budget.py:146`）能从账本重建计数器，但**从未被调用**（`app`/`scripts` 里都没有调用点），配置项 `budget_rebuild_interval_s`（`config.py:49`）也是死配置。

**对硬上限的影响**：准入依赖的 `spent` 可能低于真实花费，且没有对账机制把它拉回。

### 6. 如何保证结算幂等

两层，都是对的：

1. Redis：`SETTLE_SCRIPT` 先 `ZREM ticket`，返回 0 说明这个 ticket 已经结算过 → 直接返回 `-1`，不重复加钱（`budget.py:111-128`）。
2. 账本：`spend_logs.request_id` 唯一 + `ON CONFLICT DO NOTHING`（`store/spend.py:19`）。

所以重复结算不会双记。但**"幂等"不等于"对账"**：结算失败只记日志（`service.py:91-92`），计数器不会自愈。

### 7. 新增 `bound_basis`、`estimated_input_tokens`、`output_bound_tokens` 是否需要 Schema 迁移

**需要**，而且这个项目没有 Alembic：

- 建表/补列的唯一机制是 `scripts/init_db.py` 的 `Base.metadata.create_all()` + 一个手写 `PATCHES` 元组（幂等 `ALTER ... ADD COLUMN IF NOT EXISTS`）；
- `create_all()` **不会**给已存在的表加列。

**顺带发现一个真实缺陷**：`spend_logs.reserved_micros` 是我上一轮手工 `ALTER` 加到本机库的，**没有写进 `PATCHES`**。新库靠 `create_all` 能建出来，但**升级已有库时会缺列**，账本写入会失败。

### 8. strict 模式必须拒绝哪些请求

| # | 必须拒绝 | 依据 |
| --- | --- | --- |
| 1 | 价格缺失（`resolve_price` → `None`） | 没有价格就没有费用上界 |
| 2 | 无法证明**输入**上界（未实现字节上界时的默认状态） | token 数不确定 |
| 3 | 无法证明**输出**上界（模型无声明 `max_output_tokens`） | `max_tokens` 不是输出上界 |
| 4 | 无法证明**推理**上界（模型可能产出不被 `max_tokens` 约束的推理 token） | 实测 1 → 228 |
| 5 | 未知厂商 / 自定义 `base_url` | 无法引用任何契约 |
| 6 | 带多模态部件（图片/音频）等未计入估算的计费内容 | 输入上界不完整 |
| 7 | `n > 1`（多候选） | 输出费用 × n，现有公式未覆盖 |
| 8 | Redis 不可用、无法原子预扣 | 无法保证并发下不超卖 |
| 9 | 预算已无法覆盖上界（正常拒绝） | 业务语义 |

---

## 四、当前代码与目标设计的差距

| 目标 | 现状 | 差距 |
| --- | --- | --- |
| 三档模式 | 只有"有预算就估扣除" | 缺 `budget_enforcement` 配置与分支 |
| strict 的输入上界 | 字符启发式 | 缺字节上界实现（可做，无需外部依赖） |
| strict 的输出上界 | `max_tokens + 2048` | 缺模型声明上限字段 |
| strict 的推理上界 | 无 | 缺声明或推理预算参数 |
| 价格缺失处理 | 静默放行 | 需改为拒绝（`admit` 记标记，`strict` 拒） |
| 输入覆盖完整计费内容 | 只算消息文本 | 缺 tools / 多模态 / `n` |
| 预留与账本对账 | `rebuild()` 存在但未接线 | 需定时对账，否则计数器会漂低 |
| 解释性字段 | `reserved_micros`（且未进 PATCHES） | 缺 `bound_basis` / `estimated_input_tokens` / `output_bound_tokens` |

---

## 五、按文件的最小修改方案（本轮不实施）

| 文件 | 改动 | 规模 |
| --- | --- | --- |
| `app/config.py` | 新增 `budget_enforcement: Literal["off","admit","strict"] = "admit"` | 1 行 |
| `app/usage/bound.py`（新） | `input_bound_tokens(messages, tools, n, parts)`：字节上界；`output_bound_tokens(model_caps, request)` | ~60 行 |
| `app/usage/pricing.py` 或 `app/quota/budget.py` | `estimate_micros` 接受 `bound_basis`，按模式返回 `(amount, basis)` 或 `Unprovable` | ~40 行 |
| `app/quota/service.py` | 分支：off 跳过；admit 现有逻辑 + 标记；strict 无证明则抛 `budget_unevaluable` | ~30 行 |
| `app/errors.py` | 新增 `ErrorCode.budget_unevaluable`（映射 402/400） | ~3 行 |
| `app/store/models.py` | `PriceVersion.max_output_tokens`、`max_reasoning_tokens`（可空）；`SpendLog.bound_basis/estimated_input_tokens/output_bound_tokens` | ~6 行 |
| `scripts/init_db.py` | `PATCHES` 追加 5 条 `ALTER ... IF NOT EXISTS`（含补回的 `reserved_micros`） | ~6 行 |
| `app/services/ledger_writer.py` 与 `app/usage/ledger.py` | 写入三个新字段 | ~10 行 |
| `app/main.py` | 接线 `rebuild()` + `budget_rebuild_interval_s` 对账任务 | ~15 行 |

**不做的事**：不改 SETTLE 语义（结算仍然不拦，只记账）；不改 `admit` 的默认行为。

---

## 六、必须新增的测试

| # | 用例 | 目的 |
| --- | --- | --- |
| 1 | `off`：预算耗尽仍放行，账本记全 | 关闭模式不拦 |
| 2 | `admit`：估算超限 → 拒绝；价格缺失 → 放行且标记 | 默认语义 |
| 3 | `strict` + 价格缺失 → 拒绝，code = `budget_unevaluable` | 不静默降级 |
| 4 | `strict` + 无模型声明上限 → 拒绝 | 输出上界不可证 |
| 5 | `strict` + 有声明上限 → 准入，且 `reserved_micros == 上界费用` | 上界可算时正确预扣 |
| 6 | 字节上界单调性：任何消息/工具/`n` 增加都不减少上界 | 上界覆盖完整输入 |
| 7 | `n=3` 时上界 ×3 | 多候选 |
| 8 | 多模态部件计入上界 | 输入完整性 |
| 9 | 结算幂等：同一 ticket `settle` 两次只加一次 | 已有行为回归 |
| 10 | 账本已写、settle 未跑 → `rebuild()` 后 `spent` 追上 | 对账自愈 |
| 11 | 升级路径：旧库执行 `init_db.py` 后三个新列存在（含 `reserved_micros`） | 迁移可用 |

所有用例都是**只读或使用隔离的测试租户**，不触碰当前账本。

---

## 七、strict 目前能支持哪些 Provider / Model

| | 能否通过 strict |
| --- | --- |
| deepseek / qwen / ollama | ❌ **全部不能**（无输出/推理声明） |
| generic 自定义厂商 | ❌ |
| mock（测试替身） | ✅ 固定 usage，上界可算 |

**结论：`strict` 现在只能用于 mock。** 要让它对真实厂商生效，必须先有 `price_versions.max_output_tokens`（以及推理上限或"厂商支持推理预算"的标记）——这属于数据建模，不是开关。

---

## 八、为什么无法提供硬保证（必须承认的部分）

1. **`max_tokens` 不是输出上界**。推理模型的 reasoning token 计费且不受它约束（实测 `max_tokens=1` → 228 推理 token）。没有厂商声明，输出费用就没有上界。
2. **输入 token 数在发送前只能估计**。只有"字节数上界"是可证明的，而它会把中文高估约 3 倍。
3. **结算阶段无法补救**。钱在上游已经花掉，拒绝结算只是拒绝记账。
4. **厂商可能超发**。即使有声明，我们无法验证厂商是否守约。
5. **计数可能漂低**。`spent` 计数器在"账本写了但 settle 没跑"时偏低，而 `rebuild()` 尚未接线。

所以准确表述只能是：

> `strict` 把"超支"从"可能发生"变成"只能发生在厂商违约时"；`admit` 只是把超支记录下来。

**任何"预算绝不会超"的说法都不成立，除非同时具备：模型声明上限 + 厂商守约 + 计数对账。**

---

## 九、实现状态（本轮已落地）

### 9.1 三档准入

| 模式 | 预扣金额 | 价格缺失 | Redis 不可用 | 对账不新鲜 |
| --- | --- | --- | --- | --- |
| `off` | 不预扣 | 放行 | 放行 | 放行 |
| `admit` | 字符估算 + 推理余量（封顶 5 CNY） | **拒绝** | 降级到 DB 校验 | 放行 |
| `strict` | 字节上界 + 声明上限，**不封顶** | **拒绝** | **拒绝** | **拒绝** |

拒绝码统一为 `budget_unevaluable`（HTTP 402），message 里带原因：`price_missing` /
`model_output_cap_undeclared` / `reasoning_cap_undeclared` / `multimodal_content` /
`reconciliation_stale` / `never_reconciled` / `counter_unavailable` / `rate_limiter_unavailable`。

### 9.2 关键文件

| 文件 | 内容 |
| --- | --- |
| `app/usage/bound.py` | 字节上界、声明上限、`Unprovable`、`PREMISE` 常量 |
| `app/quota/service.py` | 三档分支；strict 的 fail-closed |
| `app/quota/reconcile.py` | 对账 + 健康判定（`ok` / `reconcile_failed` / `never_reconciled` / `reconciliation_stale` / `counter_unavailable`） |
| `app/main.py` | 启动时对账一次 + 每 `budget_rebuild_interval_s` 周期对账 |
| `app/api/health.py` | `/ready` 增加 `budget_counters` 字段（不影响 ready 判定） |
| `app/quota/budget.py` | `Reservation` 携带 `bound_basis` / `estimated_input_tokens` / `output_bound_tokens` |
| `app/usage/ledger.py`、`app/services/ledger_writer.py` | 三个字段写入账本 |
| `app/store/models.py`、`scripts/init_db.py` | 能力字段 + 账本字段 + 幂等迁移 |

### 9.3 迁移

`PATCHES` 现在是幂等的 `ADD COLUMN IF NOT EXISTS`，包含此前遗漏的 `spend_logs.reserved_micros`。

| 库 | 结果 |
| --- | --- |
| 已有库（mini_gw，重复执行两次） | 8 个新列齐全 |
| 全新库（mini_gw_fresh，`create_all` + PATCHES） | 8 个新列齐全 |

### 9.4 strict 支持范围（实测，2026-12-12）

| 别名 / 模型 | strict 结果 | 原因 |
| --- | --- | --- |
| `chat-mock`（mock/ok） | ✅ 200，`bound_basis=bytes`，`reserved=105` | mock 契约固定：`max_output_tokens=5`、`max_reasoning_tokens=0` |
| `chat-qwen-direct`（qwen） | ❌ 402 `budget_unevaluable` | 未声明输出/推理上限 |
| `chat-fast`（deepseek） | ❌ 402 | 同上 |
| `chat-local`（ollama） | ❌ 402 | 同上 |
| `chat-broken`（mock/server-error） | ✅ 准入后 502 | 契约已声明，失败来自上游行为 |

### 9.5 对账是否会破坏在途预留

不会。`rebuild()` 只写 `budget:spent:*`；在途预留存放在 `budget:reserved:*` 与 ticket ZSET，重建不触碰它们。

**残留竞态**：在"读账本"与"写 Redis"之间发生的结算会被覆盖，下一轮周期修复。因此对账是最终一致，**不能替代准入时的安全校验**——这也是 `strict` 在计数器不新鲜时直接拒绝的原因。

### 9.6 本轮明确没做的

- 没有引入 tokenizer：`strict` 只用字节上界。
- 没有自动填充任何模型的能力声明（全部人工维护，`source_url` + `verified_at` 为空即视为未声明）。
- 没有把 `admit` 的估算称为上界：账本里 `bound_basis=heuristic` 与 `bytes` 明确区分。
- 没有宣称 strict 绝不超支：厂商违约（超出声明上限）时仍会超。

---

## 十、能力声明（2026-12-12 核实）

人工维护，只写入厂商页面明确写出的数字。

| Provider | 模型 | max_output_tokens | max_reasoning_tokens | 依据 |
| --- | --- | --- | --- | --- |
| deepseek | deepseek-flash | 393216（384K） | 393216 | [Models & Pricing](https://api-docs.deepseek.com/quick_start/pricing)：MAX OUTPUT 384K；思考模式默认开启且无独立数值，故推理按同一上限 |
| deepseek | deepseek-v4-pro | 393216 | 393216 | 同上 |
| qwen / dashscope | qwen3.8-flash | 131072 | 262144 | [qwen3.8-flash 模型信息](https://help.aliyun.com/zh/model-studio/qwen3-8-flash)：最大输出 131072，最大思维链长度 262144 |
| ollama | qwen2.5:3b | 8192 | 0 | [ollama qwen2.5:3b](https://ollama.com/library/qwen2.5:3b)：can generate up to 8K tokens；无思考模式 |
| mock | ok / server-error / rate-limit / no-usage / slow | 5 | 0 | 本地 mock 契约固定 |

实现方式：`scripts/declare_caps.py`（幂等），同时写进 `scripts/seed.py`，新库直接带上声明。

### 已知缺口：预算计数不分币种

`budget:spent` / `budget:reserved` 是**单一整数**，不区分币种。strict 下：

- `chat-fast`（DeepSeek，USD）单次预留 ≈ 235946（微美元）
- `chat-qwen-direct`（Qwen，CNY）单次预留 ≈ 707868（微元）

两者直接相加进同一个计数器，**USD 与 CNY 按 1:1 消耗同一份额度**。这是既有缺陷（`docs/PRICING.md` 已记录），strict 让它更明显。真要修，需要按币种拆分计数器或引入汇率，属于下一轮的设计题。
