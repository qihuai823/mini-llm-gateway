# 交接说明

> 最后更新：2026-12-12
> 状态：**可交付**。`pytest` 294 项通过，mypy strict 0 error，CI 绿。

## 现在有什么

| 能力 | 验证方式 |
| --- | --- |
| OpenAI 兼容入口（chat、流式、工具、9 个可选参数） | 38 个真实上游评测用例 + 294 项测试 |
| 虚拟 Key → 团队 → 别名 → 多厂商部署 | 跨 org 隔离、吊销、过期均有测试 |
| 跨厂商故障切换 + 三态断路器 | E 组 8/8；断路器状态可在 Redis 观察 |
| 账本即真相（整数微元、上游 usage 优先） | 1843 行独立重算 0 差异；39 份 fixture 0 差异 |
| 预算准入 off / admit / strict | `tests/integration/test_budget_modes.py`；strict 用字节上界 + 声明上限 |
| 计数对账（启动一次 + 每 300s） | `/ready` 返回 `budget_counters`；`app/quota/reconcile.py` |
| 工作台 + 用量看板 | 零构建，`/ui` 与 `/ui/dashboard.html`；前端 id 检查 + 无头 DOM 冒烟进 CI |
| 安全默认值 | 拒绝默认 master key 启动；`/ui` 可选密码门；SSRF 校验在建凭证入口 |

## 明确没做到（不要对外声称）

| 项 | 现状 |
| --- | --- |
| 预算**绝**不超支 | 不成立。strict 把超支收窄到"厂商违约时"，且预算计数器不分币种 |
| 账本 = 厂商账单 | 不成立。重试可能重复计费而账本只记可观测的一次（P1-7 未验证） |
| 多轮逐轮追踪 | 只到请求级，没有 attempt/轮次级明细 |
| 浏览器人工验收 | 由操作者按清单确认，自动化只覆盖 DOM 结构与 API 行为 |
| 多模态输入上界 | strict 直接拒绝，未实现图片/视频 token 上界 |

## 常用命令

```powershell
docker compose up -d postgres redis
python scripts/init_db.py            # 幂等迁移（含历史遗漏列的补齐）
python scripts/seed.py --force       # 重建种子数据；会清空账本
python scripts/declare_caps.py       # 按官方文档写模型能力声明
python scripts/regen_dev_keys.py     # 轮换全部虚拟 Key 并写回 .dev-keys.json
python -m uvicorn app.main:app --port 8080
python -m pytest -q
python scripts/check_playground.py   # 16 项端到端
node tests/web/smoke.mjs             # 16 项前端无头冒烟
```

