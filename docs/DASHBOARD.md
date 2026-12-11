# 用量看板

> 地址：`http://127.0.0.1:8080/ui/dashboard.html`
> 实现：零构建单页 + **手绘 SVG**，没有图表库、没有 CDN 依赖（离线可演示）。

---

## 五个分区

| 区域 | 数据来源 | 说明 |
| --- | --- | --- |
| KPI 卡片 | `/v1/usage/summary` + `/latency` + `/status` | 请求数、花费（按币种）、成功率、p50/p95、首 token、缓存命中率 |
| 每日请求量 | `summary.series` | 按天 × 厂商堆叠柱状图 |
| 厂商占比 | `summary.by_provider` | 横向条形，带币种标记 |
| 预算 | `/v1/usage/budget` | 本月限额 vs 已花，>70% 变黄、>90% 变红 |
| 结果分布 | `/v1/usage/status` | success / failed / rejected / cancelled |

---

## 后端接口（新增）

| 接口 | 返回 |
| --- | --- |
| `GET /v1/usage/summary?days=7` | 按天 × 厂商的请求数、token、费用；`cost_by_currency` 汇总 |
| `GET /v1/usage/latency?days=7` | `p50_ms` / `p95_ms` / `ttft_p50_ms` / `cache_ratio`（SQL `percentile_cont` 算） |
| `GET /v1/usage/status?days=7` | 各状态次数 + `success_rate` |
| `GET /v1/usage/budget` | 团队限额、本月已花（按币种） |

全部用**虚拟 Key** 鉴权、按 team 隔离——不需要把 master key 放进浏览器。

---

## 两个刻意的设计决定

**① 不跨币种相加**

Qwen 记 CNY、DeepSeek 记 USD。看板把费用按币种并列展示（`¥0.22 + $0.035`），**不合成一个数**——合成的数在现实里不存在，而且和厂商账单对不上。

**② 不造假数据**

账本里只有今天的记录（所有流量都是今天产生的），所以 7 天视图只有一根柱子。这是真实状态，不做演示用的伪造历史。

---

## 索引

看板查询按 `created_at` 过滤，已加：

```sql
create index if not exists ix_spend_logs_created_at on spend_logs (created_at);
create index if not exists ix_spend_logs_team_created on spend_logs (team_id, created_at);
```

2200 行时无所谓，10 万行时是必要项。
