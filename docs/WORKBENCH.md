# 工作台（Playground）

> 地址：`http://127.0.0.1:8080/ui`
> 实现：零构建单页（`app/web/index.html` + `app/web/app.js`），由 FastAPI `StaticFiles` 原样提供，没有 Node、没有打包步骤。

---

## 它演示什么

一个页面把整条链路摊开：**发请求 → 流式吐字 → 网关记账 → 回读账单**。

| 区域 | 内容 |
| --- | --- |
| 左栏 | 虚拟 Key、模型别名（从 `/v1/models` 拉取）、max_tokens、流式开关、**工具选择**、prompt |
| 故障按钮 | 一键切到 `chat-broken`（上游 500）/ `chat-fail`（上游 429）/ `chat-mock`（mock 上游） |
| 右栏 | 流式输出正文 |
| 指标行 | 状态、耗时、request id、TTFT、厂商、模型、token、缓存命中、**费用**、记账来源（上游 usage / 估算） |

关键点：**费用不是前端算的**。流式结束后前端拿 `x-mini-request-id` 再调 `GET /v1/requests/{id}`，读的是网关账本里的真实记录。

### 工具：让模型查得到花费

「工具」下拉选 `get_usage` 后，前端会把工具定义发给模型；模型要求调用时，前端自己调 `GET /v1/usage`
把结果作为 `role=tool` 消息回传，再发下一轮。于是"今天 deepseek 花了多少"这类问题，模型能基于
**网关账本的真实数字**回答，而不是说"我查不了"。

多轮时状态栏会显示轮数、累计费用（按币种分别累计）和累计 token。

---

## 为什么用虚拟 Key 而不是 master key

工作台要展示"这条花了多少钱"，直觉做法是让前端拿 master key 调管理接口——那等于把管理员凭证放进浏览器。

改成新增一个按租户作用域的读接口：

```
GET /v1/requests/{request_id}      # 虚拟 Key 鉴权，只能查自己团队的账本行
```

前端因此只需要用户自己的 `sk-mini-…`，越权查别人的请求会得到 404。

---

## 相关文件

| 文件 | 作用 |
| --- | --- |
| `app/web/index.html` | 页面骨架 + 内联样式 |
| `app/web/app.js` | 流式解析、指标渲染、场景按钮 |
| `app/api/requests.py` | 单条用量查询接口 |
| `app/store/spend.py::find_spend_log` | 该接口的 SQL（按 team 过滤） |
| `tests/integration/test_request_detail.py` | 鉴权、越权 404、回读成功、非法 id |

---

## 已知边界

- Key 存在浏览器 `localStorage`，**仅适合本地演示**；公网部署要换成登录态。
- 只做了 Playground；账本浏览、预算面板、路由健康尚未做（后端读接口也还没有）。
- 没有鉴权失败的重试引导：Key 错时右栏直接显示网关返回的错误体。
- 前端不含任何业务逻辑，所有数字来自网关，改动后端即可反映。
