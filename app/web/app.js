// Zero-build workbench: no bundler, no framework. Everything here is a browser primitive.
const $ = (id) => document.getElementById(id);
const KEY_STORE = "mini_gw_key";

const output = $("output");
const status = $("status");
const detail = $("detail");
const keyInput = $("key");
const aliasSelect = $("alias");

keyInput.value = localStorage.getItem(KEY_STORE) || "";
keyInput.addEventListener("change", () => localStorage.setItem(KEY_STORE, keyInput.value.trim()));

const SYMBOL = { CNY: "¥", USD: "$" };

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

async function send() {
  const key = keyInput.value.trim();
  if (!key) {
    output.textContent = "先填虚拟 Key";
    return;
  }
  localStorage.setItem(KEY_STORE, key);

  const body = {
    model: aliasSelect.value,
    messages: [{ role: "user", content: $("prompt").value }],
    max_tokens: Number($("maxTokens").value) || 256,
    stream: $("stream").value === "1",
  };

  output.textContent = "";
  renderStatus(group("◌", "请求中…"));
  renderDetail([]);
  $("send").disabled = true;
  const started = performance.now();

  try {
    const res = await fetch("/v1/chat/completions", {
      method: "POST",
      headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });

    const requestId = res.headers.get("x-mini-request-id") || "";
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      const code = (err.error || {}).code || res.status;
      output.textContent = JSON.stringify(err, null, 2);
      errorBar(code, `${res.status} · ${(err.error || {}).message || ""}`);
      renderDetail([["request", requestId.slice(0, 8)]]);
      return;
    }

    let usage = null;
    let ttft = null;

    if (body.stream) {
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      const feed = frameReader();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        for (const payload of feed(decoder.decode(value, { stream: true }))) {
          if (payload === "[DONE]") continue;
          let event;
          try {
            event = JSON.parse(payload);
          } catch {
            continue;
          }
          if (event.usage) usage = event.usage;
          const choice = (event.choices || [])[0];
          const delta = choice && choice.delta;
          if (!delta) continue;
          if (delta.content) {
            if (ttft === null) ttft = Math.round(performance.now() - started);
            output.textContent += delta.content;
          }
        }
      }
    } else {
      const json = await res.json();
      usage = json.usage || null;
      output.textContent = ((json.choices || [])[0] || {}).message?.content || "";
    }

    const elapsed = performance.now() - started;

    // Ask the gateway what it recorded rather than trusting the client's own arithmetic.
    let info = null;
    if (requestId) {
      const res2 = await fetch(`/v1/requests/${requestId}`, { headers: { Authorization: `Bearer ${key}` } });
      if (res2.ok) info = await res2.json();
    }

    const seconds = elapsed / 1000;
    if (info) {
      const speed = seconds > 0 ? Math.round(info.output_tokens / seconds) : 0;
      renderStatus(
        [
          group("◷", `1 轮 · ${seconds.toFixed(2)}s · ${speed} tok/s`),
          group("💰", money(info.cost_micros, info.currency)),
          group("🗄", `缓存命中 ${percent(info.cached_tokens, info.input_tokens)}`),
        ].join(""),
      );
      const okStatus = info.status === "success";
      const ttftShown = ttft ?? info.ttft_ms;
      renderDetail([
        ["状态", okStatus ? '<span class="ok">200</span>' : `<span class="bad">${info.http_status}</span>`],
        ["厂商", info.provider || "-"],
        ["模型", info.upstream_model || "-"],
        ["token", `${info.input_tokens} in / ${info.output_tokens} out`],
        ["TTFT", ttftShown === null || ttftShown === undefined ? "-" : `${ttftShown} ms`],
        ["request", requestId.slice(0, 8)],
        ["记账", info.estimated ? '<span class="warn">估算</span>' : '<span class="ok">上游 usage</span>'],
      ]);
    } else {
      const speed = seconds > 0 && usage ? Math.round(usage.completion_tokens / seconds) : 0;
      renderStatus(
        [
          group("◷", `1 轮 · ${seconds.toFixed(2)}s · ${speed} tok/s`),
          group("token", `${usage ? usage.prompt_tokens : 0} in / ${usage ? usage.completion_tokens : 0} out`),
        ].join(""),
      );
    }
  } catch (err) {
    const unreachable = err instanceof TypeError;
    output.textContent = unreachable
      ? "连不上网关。\n\n请确认 uvicorn 还在运行：\n  python -m uvicorn app.main:app --port 8080\n\n（这个报错来自浏览器，不是网关返回的）"
      : String(err);
    errorBar(unreachable ? "网关不可达" : "客户端异常", unreachable ? "检查 8080" : "见左侧输出");
  } finally {
    $("send").disabled = false;
  }
}

$("send").addEventListener("click", send);
keyInput.addEventListener("blur", loadModels);
for (const button of document.querySelectorAll(".scenarios button")) {
  button.addEventListener("click", () => {
    aliasSelect.value = button.dataset.alias;
    $("prompt").value = button.dataset.prompt;
  });
}
loadModels();
