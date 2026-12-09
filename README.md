# Mini LLM Gateway

一个面向 Agent 应用的 LLM 网关内核：统一 OpenAI 兼容接口，多租户虚拟 Key，成本账本，预算预扣，上游故障切换。

目标不是复刻 LiteLLM 的功能广度，而是把四个机制做深、做到可验证：**计费正确性、预算原子性、断路器容错、流式正确性**。

设计文档：

| 文件 | 内容 |
| --- | --- |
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
| M0 | DeepSeek 8 项行为实测 | 待做（需要真实 key） |
| M1 | 骨架 / 建表 / adapter / 鉴权 / 非流式打通 | 代码完成，DB 通路待验证 |
| M2 | 流式 + 计费 | 未开始 |
| M3 | 预算 + 限流 | 未开始 |
| M4 | 路由 + 断路器 | 未开始 |
| M5 | 压测 + 对账 + 文档 | 未开始 |

## 已实现

- 10 张表的 ORM 模型（含账本、价格版本、预算窗口）
- provider 适配层：`deepseek`（真实）+ `mock`（可注入 429/500/空响应/坏 JSON/慢响应）
- 虚拟 Key 鉴权：sha256 摘要 + 本地 TTL 缓存 + 吊销与过期分开报错 + `evict_and_broadcast`
- 选路：优先级分组 + 组内加权随机
- `POST /v1/chat/completions`（非流式）：鉴权 → 别名解析 → 白名单 → 选路 → 上游调用 → 用量归一
- 上游容错：连接失败/超时重试、429 短退避重试、错误映射、错误消息清洗
- 错误码体系：统一 OpenAI 兼容响应体，provider 覆盖映射，重试判定单一入口
- SSRF 防护：协议、私网、环回、链路本地、URL 内嵌凭证
- 请求上下文：request_id 贯穿、响应头回带、结构化日志、1MB 请求体上限
- seed 脚本：1 组织 / 2 团队 / 3 个虚拟 Key / 3 个别名 / 5 个部署 / 价格 / 预算

## 尚未实现

SSE 流式中继、计费结算、预算预扣、断路器三态、管理面 API。这些是 M2–M4 的内容。

## 开发

```bash
python -m pip install -e ".[dev]"
python -m pytest -q        # 48 passed
python -m ruff check .     # All checks passed
```

## 约定

- 金额一律整数微元（1 元 = 1_000_000 微元），禁止浮点
- `cached_tokens` 是 `input_tokens` 的子集，`reasoning_tokens` 是 `output_tokens` 的子集
- 重试判定只能走 `app.errors.should_retry_status`，业务代码不写裸状态码判断
- 迁移只做 DDL，不改数据
- 测试只测行为，不测结构
