# 长稳测试（Soak）

> 目的：证明网关能**连续跑**，而不仅仅是能跑一次。
> 与 `BENCH.md` 的压测不同——压测看吞吐上限，长稳看的是**会不会越跑越歪**：漏账、内存增长、错误堆积。

---

## 1. 结论

```
duration          420s
requests sent     1619
  200             1619
  failures        0
latency p50/p95/p99  545 / 1088 / 1301 ms
ledger rows       1619 (expected 1619)
unbilled 200s     0
```

**1619 次真实 DeepSeek 请求，0 失败，0 漏账。**

对账（冷启动重算全部账本行）：

```
priced rows:      1624
  USD: stored=32480 micros recomputed=32480 micros
discrepancies:    0
```

即：每一次返回 200 的请求都恰好对应一条账本行，且金额用价格表重算后**分毫不差**。

---

## 2. 怎么跑

```powershell
# 1. 起网关（关掉限流，否则会先撞到 120 RPM）
$env:MINI_GW_RATE_LIMIT_RPM = "1000000"
python -m uvicorn app.main:app --port 8080

# 2. 另开窗口
python scripts/soak.py --duration 420 --rate 4

# 3. 对账
python scripts/reconcile.py
```

长跑版本（24 小时、每秒 1 次、走 mock 不产生上游成本）：

```powershell
python scripts/soak.py --duration 86400 --rate 1 --model chat-mock
```

---

## 3. 延迟为什么是 545ms，比压测的 33.9ms 高

因为这两组数字量的不是同一件事：

| 场景 | p50 | 说明 |
| --- | --- | --- |
| `BENCH.md` 的 chat 压测 | 33.9 ms | 走 **mock** 上游，量的是网关自身开销 |
| 本长稳测试 | 545 ms | 走**真实 DeepSeek**，包含网络往返和模型推理 |

长稳的意义不在延迟数字，而在 **1619 次请求没有一次漏账**。

---

## 4. 这个测试能发现什么

| 风险 | 检查方式 | 本次结果 |
| --- | --- | --- |
| 漏账（返回 200 但没记账） | 200 的 request id 数 vs 账本行数 | 1619 = 1619 |
| 记账算错 | `reconcile.py` 冷重算 | 0 差异 |
| 错误堆积（越跑越容易失败） | 全程失败计数 | 0 |
| 连接池耗尽 | 单进程长时间运行 | 无异常 |
| 计数器漂移 | Redis 预算计数 vs 账本汇总 | 结算后残留 0（见 `test_two_hundred_concurrent...`） |

---

## 5. 已知局限

- **只有 7 分钟**，不是 24 小时。跑得久才可能暴露内存缓慢增长、连接泄漏这类问题。
- **没有做内存采样**：本机没有 `psutil`，网关在另一个进程里，取 RSS 需要额外的采样侧。想补的话，起服务后用 PowerShell 定时 `Get-Process -Id <pid>` 记 WorkingSet，再和本报告合看。
- **单一上游**：整轮只打 DeepSeek，没有覆盖跨厂商切换在长时间下的表现。
- **单进程**：没有验证多 worker 下的长稳（多 worker 的吞吐见 `BENCH.md` 2.4）。

这几条写在这里，是为了让"0 漏账"这个结论的适用范围清楚：**它证明的是计费链路在 1600 次真实调用下不漏不差，不证明系统能承受长期生产负载。**
