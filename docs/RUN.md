# 怎么跑起来

两条路径。**A 是本地直接跑（已验证）**，B 是 docker 全栈（配置校验通过，镜像构建未在本机验证过，因为环境没有 Docker 守护进程权限）。

---

## A. 本地跑（推荐，5 分钟）

前提：PostgreSQL 和 Redis 已经在跑（用 `docker compose up -d postgres redis` 起这两个，或者你自己装的实例）。

### 1. 装依赖（只需一次）

```powershell
cd D:\agent\mini-llm-gateway
python -m pip install -e ".[dev]"
```

### 2. 建表 + 灌数据

```powershell
python scripts/init_db.py
python scripts/seed.py --force
```

`seed.py` 会打印 4 个虚拟 key，并同时写一份到 `.dev-keys.json`（已 gitignore），后面的脚本直接读它。

### 3. 起网关（这个窗口别关）

```powershell
python -m uvicorn app.main:app --port 8080
```

看到 `Application startup complete` 就好了。

### 4. 开第二个窗口，自检

```powershell
cd D:\agent\mini-llm-gateway
python scripts/smoke.py
```

期望输出（五项全 PASS）：

```
PASS  health       HTTP 200
PASS  ready        HTTP 200 db=True redis=True
PASS  models       HTTP 200 ['chat-broken', 'chat-fail', 'chat-fast', 'chat-local', 'chat-mock']
PASS  chat (mock)  HTTP 200 request=63159f42f1c8
PASS  metrics      HTTP 200 business_metrics=True
```

想顺带验证**真实上游**（会花几厘钱）：

```powershell
python scripts/smoke.py --live
```

### 5. 手动打一次请求

```powershell
curl.exe -X POST http://127.0.0.1:8080/v1/chat/completions `
  -H "Authorization: Bearer <上一步打印的 platform-prod key>" `
  -H "Content-Type: application/json" `
  --data-raw '{"model":"chat-mock","messages":[{"role":"user","content":"hi"}]}'
```

> PowerShell 5.1 不支持 `&&`，上面的反引号是续行符。JSON 用单引号包住即可原样传给 curl。

### 6. 看账本

```powershell
python -c "import asyncio;from sqlalchemy import text;from app.config import get_settings;from app.store.db import get_sessionmaker`nasync def m():`n    sm=get_sessionmaker(get_settings())`n    async with sm() as s:`n        print((await s.execute(text('select alias,status,input_tokens,output_tokens,cost_micros,currency from spend_logs order by id desc limit 5'))).all())`nasyncio.run(m())"
```

或者用对账脚本（会重算所有账本行并报告差异）：

```powershell
python scripts/reconcile.py
```

期望：`discrepancies: 0`。

---

## B. Docker 全栈

```powershell
docker compose up -d --build
docker compose logs -f gateway
```

**这条路径已验证**：镜像能构建，容器启动时自动建表（`CMD` 里先跑 `scripts/init_db.py`），`/ready` 返回 `database=true redis=true`。

容器起来后灌数据（在上面那个 compose 环境里执行一次）：

```powershell
docker compose exec -T gateway python scripts/seed.py --force
python scripts/smoke.py --key <上面打印的 platform-prod key>
```

期望和 A 路径一样，五项全 PASS。

两个已知环境问题：

- **镜像源不可达时构建会失败**。本机 Docker 配置的镜像站返回错误，需要先从可用镜像站拉基础镜像再打标签：

  ```powershell
  docker pull docker.m.daocloud.io/library/python:3.12-slim
  docker tag docker.m.daocloud.io/library/python:3.12-slim python:3.12-slim
  ```

- 只停网关、保留数据库：`docker compose stop gateway`（用 `down` 会把 postgres/redis 也停掉，影响 A 路径）。

---

## 常见问题

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `/ready` 返回 503 且 `database=false` | Postgres 没起或连接串不对 | 检查 `MINI_GW_DATABASE_URL`，或 `docker compose up -d postgres` |
| `/ready` 返回 503 且 `redis=false` | Redis 没起 | `docker compose up -d redis` |
| 所有请求返回 429 `rate_limited` | 默认限流 120 RPM，压测时会先撞到它 | 设 `MINI_GW_RATE_LIMIT_RPM=1000000` 再起服务 |
| `seed.py` 报 `already seeded` | 库里已有数据 | 加 `--force`（会清空账本） |
| `smoke.py` 说 no key | 还没 seed，或 `.dev-keys.json` 不在 | 先 `python scripts/seed.py --force` |
| 中文在控制台显示成乱码 | Windows 终端编码，不是网关问题 | 响应字节是正确 UTF-8，用 `curl.exe` 落文件看 |

---

## 想跑的东西一览

| 目的 | 命令 |
| --- | --- |
| 自检 | `python scripts/smoke.py` |
| 真实上游 + 工具调用 + 预算演示 | `python examples/agent_demo.py --scenario all` |
| 对账 | `python scripts/reconcile.py` |
| 压测 | `python scripts/bench/load.py --endpoint chat --key <key> --concurrency 16` |
| 全量测试 | `python -m pytest -q` |
| 厂商行为复核 | `python scripts/probe_deepseek.py`（需要 `.env` 里的 key） |

## 安全默认值（必读）

应用**拒绝**用出厂默认的 master key 启动。第一次运行必须先设置：

```powershell
# 生成一个随机 key 写进 .env
python -c "import secrets; print('MINI_GW_MASTER_KEY=' + secrets.token_urlsafe(32))" | Out-File -Append .env
```

只想临时跑一下（本机、用完就扔），可以显式放开：

```powershell
$env:MINI_GW_ALLOW_INSECURE_DEFAULTS = "1"
```

工作台默认无密码（只在本机回环绑定）。要对外提供时设置：

```powershell
$env:MINI_GW_UI_PASSWORD = "至少8位"
```

## 关于加密密钥

凭证用 AES-GCM 加密后存库，密钥来自 `MINI_GW_ENCRYPTION_KEY`（未设置时退化为 master key）。

**轮换 master key 前必须先设置独立的 `MINI_GW_ENCRYPTION_KEY`**，否则已有凭证会全部无法解密（表现为 `InvalidTag`，请求 500）。

```powershell
python -c "import secrets; print('MINI_GW_ENCRYPTION_KEY=' + secrets.token_urlsafe(32))" | Out-File -Append .env
```

## 轮换虚拟 Key

Key 泄露（贴进对话、截图、工单）后用它作废：

```powershell
python scripts/rotate_key.py platform-prod
```

- 旧 token 立即在数据库失效，新 token 只写进 `.dev-keys.json`（不打印）
- 鉴权缓存是**进程内 5 秒 TTL**，所以最长约 5 秒后旧 token 完全失效；这段时间内旧 token 仍可能通过
- 浏览器里存的旧 Key 会立刻失效，需要重新填
