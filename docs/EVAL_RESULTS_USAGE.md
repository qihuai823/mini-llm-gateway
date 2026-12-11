# 评测结果：真实 Qwen Usage 与网关账单一致性

> 对应规范：`GATEWAY_EVALUATION_SPEC.md` 专项实验 1（P2 阶段）
> 执行时间：2026-12-11 12:30 前后
> 数据：`docs/fixtures/eval/` 下的 39 份原始响应

---

## 1. 结论

**39 条真实请求，token 逐条相等，费用逐条相等，0 差异。**

```
fixtures 39  mismatches 0
```

三类样本：

| 类型 | 数量 | 说明 |
| --- | --- | --- |
| `single-*` | 19 | 单轮非流式，同 payload 另发一次直连厂商做对照 |
| `tool1-*` | 10 | 工具调用第一轮（要求模型调用工具） |
| `tool2-*` | 10 | 工具调用第二轮（回传 `role=tool` 结果） |

---

## 2. 方法（为什么这次不是循环论证）

三份数据互相独立：

| 数据 | 来源 | 谁生成 |
| --- | --- | --- |
| `usage` | 网关响应体里厂商返回的 usage | **厂商** |
| `ledger tokens / cost` | `spend_logs` 对应行 | 网关 |
| `oracle cost` | `scripts/eval/oracle.py` 重算 | **独立实现**（不 import 任何 `app.*`，AST 强制） |

比对逻辑：`usage tokens == ledger tokens`，且 `oracle(ledger tokens) == ledger cost`。

- 第一条能抓：网关解析 usage 时的字段错位、clamp 错误、漏字段。
- 第二条能抓：计价公式错、峰谷判定错、舍入错、价格版本取错。

以前的 `reconcile.py` 只能做第二条，且用的是同一份代码——这正是评审指出的循环论证。

---

## 3. 样本细节（摘录）

```
tool2-a787453d  tokens in=407 out=91 reasoning=43   cost 572 vs oracle 572
tool2-baceba9a  tokens in=375 out=117 reasoning=71  cost 616 vs oracle 616
tool2-9ac22bd7  tokens in=386 out=50  reasoning=22  cost 444 vs oracle 444
```

注意 `reasoning_tokens` 非零且 `⊆ output_tokens`——思考模式的推理 token 按输出价计费，这一点在真实数据上得到确认（此前只有单测覆盖）。

---

## 4. 顺带发现的两件事

### 4.1 一次真实上游超时被正确记录

40 次网关调用里有 **1 次 504 `upstream_timeout`**（Qwen 侧慢响应，非网关问题）。账本如实记为 `status=failed, error_code=upstream_timeout, http_status=504`。

这不是失败，是**证据**：真实上游异常能被正确分类而不是变成 200 或 500。

### 4.2 新增缺口 G12：失败账本行没有 provider

上面那条 failed 行的 `provider` 是 `NULL`。原因：`chat.py` 在 `GatewayError` 分支写账本时没有带 `row`，所以即使已经知道是哪个部署失败，账本也归因不到具体上游。

影响：**无法回答"是 DeepSeek 挂得多还是 Qwen 挂得多"**。对多厂商网关来说这是个实际缺陷（不是纯观测问题）。

建议修法：`run_with_fallback` 抛错时把最后尝试的 `DeploymentRow` 带出来，写账本时带上。

### 4.3 一处 40 分之 1 的未捕获

第一次抓取时有一个样本因上述超时未落 fixture，因此 `single` 是 19 条而不是 20 条。已如实记录，未重跑补齐。

---

## 5. 复现

```powershell
# 1. 起网关
python -m uvicorn app.main:app --port 8080

# 2. 抓样本（20 单轮 + 10 次两轮工具调用）
python scripts/eval/capture.py --samples 20 --tool-samples 10

# 3. 独立 oracle 比对
python scripts/eval/oracle.py --mode fixtures --fixtures docs/fixtures/eval
```

---

## 6. 这份结果能支撑什么说法

✅ 可以说：

> 在真实 Qwen 上游下抓取 39 条请求（含多轮工具调用），网关记录的 token 与厂商返回逐条一致，费用与一个**不依赖网关代码**的独立实现逐条一致，差异为 0。

❌ 不能说：

- 不能说"所有场景都正确"——只覆盖了非流式 + 两轮工具调用，**流式未纳入本轮**（B 组待跑）。
- 不能说"账单与厂商对账单一致"——只验证到"网关记录 = 独立重算"，没有和阿里云控制台的实际扣费核对过。
