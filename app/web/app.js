// Zero-build workbench: no bundler, no framework. Everything here is a browser primitive.
import { escapeHtml, renderMarkdown, renderRowsTable } from "./markdown.js";
const $ = (id) => document.getElementById(id);
const KEY_STORE = "mini_gw_key"; // session-only: a key left in localStorage outlives the tab
const MAX_TURNS = 4;

const thread = $("thread");
const status = $("status");
const detail = $("detail");
const keyInput = $("key");
const aliasSelect = $("alias");

keyInput.value = sessionStorage.getItem(KEY_STORE) || "";
keyInput.addEventListener("change", () => sessionStorage.setItem(KEY_STORE, keyInput.value.trim()));

const SYMBOL = { CNY: "¥", USD: "$" };
let conversation = [];   // messages kept across turns when multi-turn is on
let currentBubble = null;

function clearThread() {
  thread.innerHTML = "";
  currentBubble = null;
}

function addBubble(role, text, options = {}) {
  const node = document.createElement("div");
  node.className = `msg ${role}`;
  const who = document.createElement("span");
  who.className = "who";
  who.textContent = role === "user" ? "你" : role === "assistant" ? "模型" : "工具";
  node.appendChild(who);
  const body = document.createElement("div");
  body.className = "body";
  if (options.html) body.innerHTML = options.html;
  else if (role === "assistant") body.innerHTML = renderMarkdown(text || "");
  else body.textContent = text || "";
  node.appendChild(body);
  thread.appendChild(node);
  thread.scrollTop = thread.scrollHeight;
  return body;
}

// Streaming appends raw text; re-render markdown on every flush so tables settle once complete.
function appendToBubble(body, text) {
  body.dataset.raw = (body.dataset.raw || "") + text;
  body.innerHTML = renderMarkdown(body.dataset.raw);
  thread.scrollTop = thread.scrollHeight;
}

// The model cannot reach a vendor console, but it can reach the gateway's own ledger via this tool.
const TOOL_DEFS = {
  usage: [
    {
      type: "function",
      function: {
        name: "get_usage",
        description: "Return this team's LLM spend and token usage per vendor from the gateway ledger",
        parameters: {
          type: "object",
          properties: {
            since_hours: { type: "integer", description: "Look back this many hours (1-2160)" },
          },
        },
      },
    },
  ],
};

function money(micros, currency) {
  const amount = micros / 1_000_000;
  const symbol = SYMBOL[currency] || "";
  const fixed = amount < 0.01 ? amount.toFixed(6) : amount.toFixed(4);
  return `${symbol}${fixed} <span class="dim">·</span> ${micros} 微元 ${currency}`;
}

function percent(part, whole) {
  if (!whole) return "0%";
  const value = (part / whole) * 100;
  return `${value >= 99.95 ? "99.9" : value.toFixed(value >= 10 ? 0 : 1)}%`;
}

function group(icon, html) {
  return `<span class="grp"><span class="ico">${icon}</span>${html}</span>`;
}

function renderStatus(html) {
  status.innerHTML = html;
}

function renderDetail(pairs) {
  detail.innerHTML = pairs
    .map(([label, value]) => `<div><span class="dim">${label}</span> <span>${value}</span></div>`)
    .join("");
}

function errorBar(code, text) {
  renderStatus(group("✕", `<span class="bad">${code}</span> <span class="dim">·</span> ${text}`));
}

async function loadModels() {
  const key = keyInput.value.trim();
  if (!key) return;
  const res = await fetch("/v1/models", { headers: { Authorization: `Bearer ${key}` } }).catch(() => null);
  if (!res || !res.ok) return;
  const body = await res.json();
  aliasSelect.innerHTML = "";
  for (const item of body.data) {
    const option = document.createElement("option");
    option.value = item.id;
    option.textContent = item.id;
    aliasSelect.appendChild(option);
  }
  if ([...aliasSelect.options].some((o) => o.value === "chat-qwen-direct")) {
    aliasSelect.value = "chat-qwen-direct";
  }
}

// Frames can be split anywhere by the network, so parse on newlines and keep a buffer.
function frameReader() {
  let buffer = "";
  return (chunk) => {
    buffer += chunk;
    const events = [];
    let index;
    while ((index = buffer.indexOf("\n\n")) !== -1) {
      const raw = buffer.slice(0, index);
      buffer = buffer.slice(index + 2);
      for (const line of raw.split("\n")) {
        if (!line.startsWith("data:")) continue;
        events.push(line.slice(5).trim());
      }
    }
    return events;
  };
}

async function runTool(key, name, args) {
  if (name !== "get_usage") return `unknown tool ${name}`;
  const hours = Number(args.since_hours) || 24;
  const res = await fetch(`/v1/usage?since_hours=${hours}`, { headers: { Authorization: `Bearer ${key}` } });
  if (!res.ok) return `usage lookup failed: HTTP ${res.status}`;
  const body = await res.json();
  const lines = [`过去 ${hours} 小时的用量（来自网关账本）：`];
  for (const row of body.rows) {
    const yuan = (row.cost_micros / 1_000_000).toFixed(6);
    lines.push(
      `- ${row.provider}: ${row.requests} 次请求, 输入 ${row.input_tokens} / 缓存命中 ${row.cached_tokens}` +
        ` / 输出 ${row.output_tokens} token, 费用 ${row.cost_micros} 微元（${yuan} ${row.currency}）`,
    );
  }
  if (!body.rows.length) lines.push("- 窗口内没有记录");
  return { text: lines.join("\n"), rows: body.rows };
}

async function fetchRequestInfo(key, requestId) {
  if (!requestId) return null;
  const res = await fetch(`/v1/requests/${requestId}`, { headers: { Authorization: `Bearer ${key}` } });
  return res.ok ? await res.json() : null;
}

async function readStream(res, appendText) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  const feed = frameReader();
  const calls = [];
  let usage = null;
  let finishReason = null;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    for (const raw of feed(decoder.decode(value, { stream: true }))) {
      if (raw === "[DONE]") continue;
      let event;
      try {
        event = JSON.parse(raw);
      } catch {
        continue;
      }
      if (event.usage) usage = event.usage;
      const choice = (event.choices || [])[0];
      if (!choice) continue;
      if (choice.finish_reason) finishReason = choice.finish_reason;
      const delta = choice.delta || {};
      if (delta.content) appendText(delta.content);
      for (const call of delta.tool_calls || []) {
        const slot = calls[call.index] || (calls[call.index] = { id: "", type: "function", function: { name: "", arguments: "" } });
        if (call.id) slot.id = call.id;
        if (call.function && call.function.name) slot.function.name += call.function.name;
        if (call.function && call.function.arguments) slot.function.arguments += call.function.arguments;
      }
    }
  }
  return { usage, finishReason, calls: calls.filter(Boolean) };
}

async function send() {
  const key = keyInput.value.trim();
  if (!key) {
    clearThread();
    addBubble("assistant", "先填虚拟 Key");
    return;
  }
  sessionStorage.setItem(KEY_STORE, key);

  const toolChoice = $("tools").value;
  const tools = toolChoice === "none" ? null : TOOL_DEFS[toolChoice];
  const stream = $("stream").value === "1";
  const multiTurn = $("multi").value === "1";
  const prompt = $("prompt").value;
  const messages = multiTurn ? [...conversation, { role: "user", content: prompt }] : [{ role: "user", content: prompt }];
  const deterministic = $("det").value === "1";
  const typedTemperature = $("temperature").value.trim();

  if (!multiTurn) conversation = [];
  conversation = messages;
  if (multiTurn || thread.children.length === 0) addBubble("user", prompt);
  else {
    clearThread();
    addBubble("user", prompt);
  }
  renderStatus(group("◌", "请求中…"));
  renderDetail([]);
  $("send").disabled = true;
  const started = performance.now();
  const turns = [];
  let finishReason = null;

  try {
    for (let turn = 1; turn <= MAX_TURNS; turn += 1) {
      const payload = {
        model: aliasSelect.value,
        messages,
        max_tokens: Number($("maxTokens").value) || 1024,
        stream,
      };
      if (deterministic) {
        payload.temperature = 0;
      } else if (typedTemperature !== "") {
        payload.temperature = Number(typedTemperature);
      }
      if (tools) {
        payload.tools = tools;
        payload.tool_choice = "auto";
      }

      const res = await fetch("/v1/chat/completions", {
        method: "POST",
        headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const requestId = res.headers.get("x-mini-request-id") || "";

      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        clearThread();
        addBubble("assistant", "", { html: `<pre>${escapeHtml(JSON.stringify(err, null, 2))}</pre>` });
        errorBar((err.error || {}).code || res.status, `${res.status} · ${(err.error || {}).message || ""}`);
        renderDetail([["request", requestId.slice(0, 8)]]);
        return;
      }

      let message;
      if (stream) {
        let text = "";
        const streamed = await readStream(res, (piece) => {
          text += piece;
          if (!currentBubble) currentBubble = addBubble("assistant", "");
          appendToBubble(currentBubble, piece);
        });
        message = { role: "assistant", content: text || null };
        if (streamed.finishReason) finishReason = streamed.finishReason;
        if (streamed.calls.length) message.tool_calls = streamed.calls;
      } else {
        const body = await res.json();
        message = body.choices[0].message;
        finishReason = body.choices[0].finish_reason || null;
        if (message.content) addBubble("assistant", message.content);
      }

      const info = await fetchRequestInfo(key, requestId);
      if (info) turns.push(info);

      const toolCalls = message.tool_calls || [];
      if (!toolCalls.length) {
        const elapsed = (performance.now() - started) / 1000;
        const totals = {};
        let inputTokens = 0;
        let outputTokens = 0;
        let cachedTokens = 0;
        for (const item of turns) {
          totals[item.currency] = (totals[item.currency] || 0) + item.cost_micros;
          inputTokens += item.input_tokens;
          cachedTokens += item.cached_tokens;
          outputTokens += item.output_tokens;
        }
        const speed = elapsed > 0 ? Math.round(outputTokens / elapsed) : 0;
        const costHtml = Object.entries(totals)
          .map(([currency, micros]) => money(micros, currency))
          .join(" &nbsp;+&nbsp; ");
        const clock = turns.length > 1 ? `${turns.length} 轮 · ${elapsed.toFixed(2)}s · ${speed} tok/s` : `${elapsed.toFixed(2)}s · ${speed} tok/s`;
        renderStatus(
          [
            group("◷", clock),
            group("💰", costHtml || "-"),
            group("🗄", `缓存命中 ${percent(cachedTokens, inputTokens)}`),
          ].join(""),
        );
        const last = turns[turns.length - 1] || {};
        const truncated = finishReason === "length";
        if (truncated) {
          addBubble("tool", "输出被 max_tokens 截断（finish_reason=length），把 max_tokens 调大再试。");
        }
        conversation.push({ role: "assistant", content: message.content || "" });
        const reservedTotal = turns.reduce((sum, item) => sum + (item.reserved_micros || 0), 0);
        const costTotal = turns.reduce((sum, item) => sum + item.cost_micros, 0);
        renderDetail([
          ["状态", '<span class="ok">200</span>'],
          [
            "结束原因",
            truncated
              ? '<span class="warn">length（被截断）</span>'
              : `<span class="${finishReason === "stop" || finishReason === null ? "ok" : "warn"}">${finishReason || "-"}</span>`,
          ],
          ["厂商", last.provider || "-"],
          ["模型", last.upstream_model || "-"],
          ["token", `${inputTokens} in / ${outputTokens} out`],
          ["预扣", reservedTotal ? `${reservedTotal} 微元` : "-"],
          ["超支", costTotal > reservedTotal && reservedTotal ? `<span class="warn">+${costTotal - reservedTotal} 微元</span>` : '<span class="ok">无</span>'],
          ["工具调用", String(Math.max(turns.length - 1, 0))],
          ["request", String(last.request_id || "").slice(0, 8)],
          ["记账", last.estimated ? '<span class="warn">估算</span>' : '<span class="ok">上游 usage</span>'],
        ]);
        return;
      }

      messages.push(message);
      conversation.push(message);
      currentBubble = null;
      for (const call of toolCalls) {
        let args = {};
        try {
          args = JSON.parse(call.function.arguments || "{}");
        } catch {
          args = {};
        }
        const result = await runTool(key, call.function.name, args);
        const table = renderRowsTable(result.rows || [], [
          { label: "厂商", key: "provider" },
          { label: "请求", key: "requests" },
          { label: "输入", key: "input_tokens" },
          { label: "缓存", key: "cached_tokens" },
          { label: "输出", key: "output_tokens" },
          { label: "费用(微元)", key: "cost_micros" },
          { label: "币种", key: "currency" },
        ]);
        addBubble("tool", "", {
          html: `<code>${escapeHtml(call.function.name)}(${escapeHtml(JSON.stringify(args))})</code>${
            table || `<pre>${escapeHtml(result.text)}</pre>`
          }`,
        });
        messages.push({ role: "tool", tool_call_id: call.id, content: result.text });
        conversation.push({ role: "tool", tool_call_id: call.id, content: result.text });
      }
    }
    addBubble("tool", `达到 ${MAX_TURNS} 轮上限，停止。`);
  } catch (err) {
    const unreachable = err instanceof TypeError;
    clearThread();
    addBubble(
      "assistant",
      unreachable
        ? "连不上网关。\n\n请确认 uvicorn 还在运行：\n  python -m uvicorn app.main:app --port 8080\n\n（这个报错来自浏览器，不是网关返回的）"
        : String(err),
    );
    errorBar(unreachable ? "网关不可达" : "客户端异常", unreachable ? "检查 8080" : "见左侧输出");
  } finally {
    $("send").disabled = false;
  }
}

$("reset").addEventListener("click", () => {
  conversation = [];
  clearThread();
  renderStatus("");
  renderDetail([]);
  addBubble("assistant", "新对话已开始。");
});

$("send").addEventListener("click", send);
keyInput.addEventListener("blur", loadModels);
for (const button of document.querySelectorAll(".scenarios button")) {
  button.addEventListener("click", () => {
    aliasSelect.value = button.dataset.alias;
    $("prompt").value = button.dataset.prompt;
  });
}
loadModels();
