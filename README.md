# Mini LLM Gateway

[![ci](https://github.com/qihuai823/mini-llm-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/qihuai823/mini-llm-gateway/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.12-blue)](https://www.python.org/)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

一个面向 Agent 应用的 LLM 网关内核：统一 OpenAI 兼容接口，多租户虚拟 Key，成本账本，预算预扣，上游故障切换。

目标不是复刻 LiteLLM 的功能广度，而是把四个机制做深、做到可验证：**计费正确性、预算原子性、断路器容错、流式正确性**。

上游：DeepSeek、Qwen（阿里云百炼）两家真实云厂商 + 本机 Ollama + 可注入故障的 mock。

设计文档：

| 文件 | 内容 |
| --- | --- |
| `docs/ARCH.md` | 架构图、分层职责、四条不变量（先看这个） |
| `docs/BENCH.md` | 性能基准：可复现的条件、数字、瓶颈分析 |
| `docs/ADR.md` | 13 条架构决策记录 |
| `docs/DEEPSEEK_VERIFIED.md` | 厂商行为实测（8 项，含一条被证伪的假设） |
| `docs/SPEC_v0.2.md` | 设计基线（评审通过） |
| `docs/SPEC_v0.3.md` | 并入 LiteLLM 对标结论的增量修订（冲突时以此为准） |
| `docs/BENCHMARK_LITELLM.md` | 源码级对标：借鉴 12 条、拒绝 3 条、反超 1 条 |
| `docs/SPEC_REVIEW.md` | v0.1 的独立审查（55 条问题） |

## 快速开始

```bash
cp .env.example .env      # 填 master key 与上游 key
docker compose up -d      # postgres + redis + gateway
make init-db              # 建表
make seed                 # 写入演示数据
curl localhost:8080/health
```

## 当前进度

| 里程碑 | 内容 | 状态 |
| --- | --- | --- |
| M0 | DeepSeek 8 项行为实测 | 完成（见 `docs/DEEPSEEK_VERIFIED.md`） |
| M1 | 骨架 / 建表 / adapter / 鉴权 / 非流式打通 | 完成 |
| M2 | 流式 + 计费 + 账本 | 完成 |
| M3 | 预算 + 限流 | 完成 |
| M4 | 路由 + 断路器 | 完成 |
| M5 | 压测 + 对账 + 文档 | 完成 |
| M6 | Agent 接入演示（评审后新增） | 完成（见 `docs/AGENT_DEMO.md`） |

性能（本机单进程，详见 `docs/BENCH.md`）：并发 1 时 `chat` p50 **33.9 ms**（空转基线 7.4 ms），并发 16 吞吐 **60.8 RPS**。账本同步写入，成功响应以账单落盘为前提。

## 工作台

起服务后打开 **http://127.0.0.1:8080/ui**：流式输出、TTFT、厂商、token、**真实费用**一屏可见
（费用取自账本，不是前端算的）。零构建单页，无需 Node。详见 `docs/WORKBENCH.md`。

## 已实现

- 10 张表的 ORM 模型（含账本、价格版本、预算窗口）
- provider 适配层：`deepseek` 与 `qwen`（两家真实云厂商，共用 `OpenAICompatibleAdapter`）+ `ollama`（真实本机模型）+ `mock`（可注入 429/500/空响应/坏 JSON/慢响应）
- 虚拟 Key 鉴权：sha256 摘要 + 本地 TTL 缓存 + 吊销与过期分开报错 + `evict_and_broadcast`
- 选路：优先级分组 + 组内加权随机
- `POST /v1/chat/completions`（流式 + 非流式）
- 流式中继：SSE 逐事件解析、TTFT 记录、客户端断连检测、断连即取消上游
- 计费：`cached ⊆ input`、`reasoning ⊆ output` 两条不变量，整数微元，向上取整到微元
- 账本：全量记录（success / failed / rejected），**同步写入**——写入失败则返回 500 而不是"免费放行"，含 TTFT 与延迟
- 上游容错：连接失败/超时重试、429 短退避重试、错误映射、错误消息清洗
- **预算**：Redis Lua 原子预扣，Lua 内完成读-比较-扣减；结算时按实际金额退款；窗口由 `reset_at` 决定
- **限流**：按 key 的固定窗口 RPM，拒绝不排队
- **降级**：Redis 不可用时退回账本直查（慢但正确），预算计数可从 `spend_logs` 幂等重建
- 过期预扣自动回收（后台清扫），进程崩溃不会永久锁死配额
- **断路器**：closed / open / half_open 三态；失败达阈值即打开，冷却指数退避；半开只放一个试探
- **故障切换**：同 tier 内按优先级逐个尝试，跨 tier 拒绝降级；每次尝试都受断路器和并发上限约束
- **并发保护**：每个 deployment 有槽位上限，满了直接跳过而不是排队
- **管理面**：`GET /admin/deployments/health` 查看断路器状态（master key 鉴权）
- 错误码体系：统一 OpenAI 兼容响应体，provider 覆盖映射，重试判定单一入口
- SSRF 防护：协议、私网、环回、链路本地、URL 内嵌凭证
- 请求上下文：request_id 贯穿、响应头回带、结构化日志、1MB 请求体上限
- seed 脚本：2 组织 / 3 团队 / 4 个虚拟 Key / 6 个别名 / 8 个部署 / 价格 / 预算
- **对账**：`scripts/reconcile.py` 用价格表重算全部账本行并比对差异
- **压测**：`scripts/bench/load.py` 闭循环负载，输出 RPS 与分位延迟

## 尚未实现

幂等（决策见 ADR-004）、滑动窗口限流、账本分区、管理面写接口、多 worker 部署验证。

## 开发

```bash
python -m pip install -e ".[dev]"
python -m pytest -q        # 166 passed（含真连 Postgres + Redis 的集成测试）
python -m ruff check .     # All checks passed
python -m mypy app         # Success: no issues found
python scripts/probe_deepseek.py   # 直连厂商，验证 8 项行为
```

## 代码结构

```
app/api/        HTTP 层：路由、鉴权、两条响应路径（chat.py / chat_stream.py）
app/services/   编排层：选路解析、上游调用、账本写入
app/schemas/    请求校验
app/routing/    选路策略
app/providers/  适配器 + 传输层
app/usage/      计费、账本、估算
app/quota/      预算预扣、限流、窗口计算、Lua 脚本
app/stream/     SSE 解析与中继
app/store/      ORM 与仓储
```

单文件上限约 200 行；`api/` 不做业务判断，业务不直接碰 DB。

## 验证过的路径

```
200  正常请求 / 流式请求        → 账本记一条，流式 TTFT 有值
200  真实 DeepSeek             → 峰时请求 35 微元（USD），与纸面计算一致（见 docs/PRICING.md）
200  真实 Qwen（百炼）          → 按 CNY 计价，单次约 100–160 微元（随推理 token 数浮动），usage 的嵌套字段被正确解析（见 docs/QWEN_VERIFIED.md）
200  DeepSeek 不可达时自动切 Qwen → 账本记 provider=qwen, attempts=3（scripts/demo_failover.py）
429  预算耗尽                   → budget_exceeded；花光预算后下一次被拒
429  上游限流                   → upstream_rate_limited，账本 status=failed
403  无模型权限                 → model_not_allowed，账本 status=rejected
404  模型不存在 / 跨租户别名    → 账本 status=rejected
413  请求体超限（含 chunked）    → payload_too_large，不落账
502  主部署连续失败 3 次         → 断路器打开
503  断路器打开后                → no_healthy_deployment，不再打上游
```

预算对账：删掉 Redis 里的 spent 键后，从账本重建得到同一金额，与 `spend_logs` 汇总完全一致。

故障切换：主部署 500、备部署正常的别名，请求返回 200，账本记录的是备部署的 `upstream_model`，`attempts=2`。

| 多步 Agent 任务（含预算降级） | `python examples/agent_task.py --budget-demo` |
| 长稳测试 | `python scripts/soak.py --duration 420 --rate 4` |

## 已知限制

- **客户端断开不省钱**：实测取消后上游仍在计费（余额 5.06 → 5.02）。取消只释放连接，真正的成本控制靠预算与 `max_tokens`。
- **峰谷定价有已知偏差**：价格按官方页面填成了真实值，但**无法识别中国法定节假日**，节假日厂商全天非高峰而我们仍按工作日规则算峰时，因此只会多收不会少收。见 `docs/PRICING.md`。
- **429 的 `Retry-After` 未验证**：没有主动压测上游，重试策略按保守假设实现。
- **网关自带 request id**：不采用客户端传入的 `x-request-id`，避免调用方影响账本主键。
- **本地模型只验证机制，不验证质量**：`chat-local` 指向本机 Ollama，用来证明"换上游不改代码"。7B 以下的小模型撑不起 Agent 场景，不要拿它当生产能力。
- **Ollama 的 usage 只有两个字段**：没有缓存命中与推理 token，所以 `cached_tokens` / `reasoning_tokens` 恒为 0，不是"没命中缓存"，是"厂商没报"。
- **Ollama 的价格是配额单位，不是钱**：本地推理边际成本为 0，但价格填 0 会让预算预扣被整段跳过（`estimate_micros` 返回 0）。因此 seed 填了一组象征价，只用于让预算闸继续生效。
- **本机串行推理**：Ollama 对同一模型串行处理，所以本地部署的 `max_concurrency` 固定为 1，否则请求会在 Ollama 内部排队并把 TTFB 拖穿超时。

## 约定

- 金额一律整数微元（1 元 = 1_000_000 微元），禁止浮点
- `cached_tokens` 是 `input_tokens` 的子集，`reasoning_tokens` 是 `output_tokens` 的子集
- 重试判定只能走 `app.errors.should_retry_status`，业务代码不写裸状态码判断
- 迁移只做 DDL，不改数据
- 测试只测行为，不测结构

## 用量看板

打开 **http://127.0.0.1:8080/ui/dashboard.html**：按天请求量、厂商占比、成功率、p50/p95、首 token、缓存命中、预算余量。
零构建、手绘 SVG、无 CDN 依赖。详见 `docs/DASHBOARD.md`。

## 预算准入三档（off / admit / strict）

| 模式 | 准入依据 | 是否承诺硬上限 | 无法证明成本时 |
| --- | --- | --- | --- |
| `off` | 不预扣 | 否 | 放行 |
| `admit`（默认） | 字符估算 + 推理余量 | **否**，best-effort | 价格缺失则拒绝 |
| `strict` | UTF-8 字节上界 + 厂商声明上限 | 是（厂商守约前提下） | 拒绝 |

```powershell
$env:MINI_GW_BUDGET_ENFORCEMENT = "strict"
```

strict 依赖 `price_versions.max_output_tokens / max_reasoning_tokens`，这两个字段由人工按官方文档填写
（`scripts/declare_caps.py`），未声明即拒绝。设计与边界见 `docs/BUDGET_HARD_CAP.md`。

**已知缺口**：预算计数器不分币种，USD 与 CNY 按 1:1 消耗同一份额度。
