# 真实上游压测（受控并发，非 mock）

> 时间：2026-12-14
> 模型：`chat-qwen-direct`（阿里云百炼 `qwen3.8-flash`）
> 脚本：`scripts/stress_real.py`
> 网关配置：`MINI_GW_RATE_LIMIT_RPM=100000`（默认 120 RPM 会先触发网关自身限流，测出的就不是并发能力）

## 0. 结论

| 并发 | 时长 | 请求数 | 成功 | 其他 | RPS | 客户端 p50 | 客户端 p95 | 客户端 p99 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 20 | 139.5s | 1645 | **1643** | 2 × 504 | 11.77 | 1305.7 ms | 2352.9 ms | 3467.6 ms |
| 50 | 62.0s | 2302 | **766** | 1536 × 503, 1 × 504 | 12.35 | 2213.5 ms | 3363.8 ms | 4133.5 ms |

记账核对（两次都成立）：

```
c=20:  ledger rows=1643  missing=0  tokens vendor 103509/109975 == ledger 103509/109975
c=50:  ledger rows= 766  missing=0  tokens vendor  48258/50773  == ledger  48258/50773
```

## 1. c=20：主要是真实上游耗时，网关开销 < 2%

```
client   p50 1305.7 ms   p95 2352.9 ms   p99 3467.6 ms
gateway  p50 1269.0 ms   p95 2301.0 ms   p99 3412.0 ms   （账本 latency_ms）
```

差值 ≈ 36.7 ms，其中包含本地 HTTP、JSON 序列化和客户端解析。对照 mock 基准（`BENCH.md` 网关自身 33.9 ms），两者同量级——**真实链路上的时间几乎全是厂商的**。

2 次 504 是 `upstream_timeout`（ttfb 超时），占 0.12%。账本状态 `failed`，成本 0，符合预期。

## 2. c=50 为什么大面积 503

1536 次 503 的错误码全是 `no_healthy_deployment`，**不是厂商限流**，而是网关自己的**每部署并发上限**：

```
chat-qwen-direct   qwen   qwen3.8-flash   max_concurrency=20
```

`app/services/dispatch.py::_acquire` 抢不到槽位就跳过该部署，全部跳过 → 503。所以 c=50 时同时只有 20 个在飞，RPS 仍停在 ~12（≈ 20 ÷ 1.7s），与 c=20 相当——**瓶颈在配置的并发上限，不在厂商**。

这也暴露出一个**错误码语义问题**：并发打满和"所有部署都不健康/熔断"共用同一个 `no_healthy_deployment`，调用方分不清该退避还是该扩容。建议后续拆成 `deployment_saturated` 与 `no_healthy_deployment` 两个码，本轮未改。

## 3. 这不是"厂商压测"

- 单机单进程，客户端与服务端同机，无网络延迟因素
- 时长只有 2 分钟 / 1 分钟，**不是 24h 长稳**
- 未测试多副本、多机部署
- 未触达厂商 TPM/RPM 上限，测到的是网关自身并发限制

## 4. 复现

```powershell
# 先起一个高限流的网关（默认 120 RPM 会先触发网关限流）
$env:MINI_GW_RATE_LIMIT_RPM = "100000"
python -m uvicorn app.main:app --port 8081

python scripts/stress_real.py --url http://127.0.0.1:8081 --model chat-qwen-direct `
  --concurrency 20 --duration 120 --max-tokens 16

python scripts/stress_real.py --url http://127.0.0.1:8081 --model chat-qwen-direct `
  --concurrency 50 --duration 60 --max-tokens 16 --out docs/EVAL_RESULTS_STRESS_C50.json
```

结果文件：`docs/EVAL_RESULTS_STRESS.json`（c=20）、`docs/EVAL_RESULTS_STRESS_C50.json`（c=50）。
