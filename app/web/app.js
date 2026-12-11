// Zero-build workbench: no bundler, no framework. Everything here is a browser primitive.
const $ = (id) => document.getElementById(id);
const KEY_STORE = "mini_gw_key";

const output = $("output");
const meta = $("meta");
const keyInput = $("key");
const aliasSelect = $("alias");

keyInput.value = localStorage.getItem(KEY_STORE) || "";
keyInput.addEventListener("change", () => localStorage.setItem(KEY_STORE, keyInput.value.trim()));

function setMeta(pairs) {
  meta.innerHTML = "";
  for (const [label, value, cls] of pairs) {
    const cell = document.createElement("div");
    cell.innerHTML = `<span>${label}</span> <span class="${cls || ""}">${value}</span>`;
    meta.appendChild(cell);
  }
}

function chip(text, cls) {
  return `<span class="chip ${cls}">${text}</span>`;
}

async function loadModels() {
  const key = keyInput.value.trim();
  if (!key) return;
  const res = await fetch("/v1/models", { headers: { Authorization: `Bearer ${key}` } });
  if (!res.ok) return;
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
function frameReader(handle) {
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
  setMeta([["状态", "请求中…"]]);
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
      output.textContent = JSON.stringify(err, null, 2);
      setMeta([
        ["状态", chip(`${res.status} ${(err.error || {}).code || ""}`, "bad")],
        ["request", requestId.slice(0, 8)],
      ]);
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

    const elapsed = Math.round(performance.now() - started);
    // Ask the gateway what it recorded, rather than trusting the client's own arithmetic.
    let detail = null;
    if (requestId) {
      const info = await fetch(`/v1/requests/${requestId}`, { headers: { Authorization: `Bearer ${key}` } });
      if (info.ok) detail = await info.json();
    }

    const pairs = [
      ["状态", chip("200", "ok"), ""],
      ["耗时", `${elapsed} ms`],
      ["request", requestId.slice(0, 8)],
      ["TTFT", ttft === null ? "-" : `${ttft} ms`],
    ];
    if (detail) {
      pairs.push(["厂商", detail.provider || "-"]);
      pairs.push(["模型", detail.upstream_model || "-"]);
      pairs.push(["token", `${detail.input_tokens} in / ${detail.output_tokens} out`]);
      pairs.push(["缓存命中", String(detail.cached_tokens)]);
      pairs.push(["费用", `${detail.cost_micros} ${detail.currency}`]);
      pairs.push(["记账", detail.estimated ? chip("估算", "warn") : chip("上游 usage", "ok")]);
    } else if (usage) {
      pairs.push(["token", `${usage.prompt_tokens} in / ${usage.completion_tokens} out`]);
    }
    setMeta(pairs);
  } catch (err) {
    // A TypeError from fetch means the request never reached the gateway at all.
    const unreachable = err instanceof TypeError;
    output.textContent = unreachable
      ? "连不上网关。\n\n请确认 uvicorn 还在运行：\n  python -m uvicorn app.main:app --port 8080\n\n（这个报错来自浏览器，不是网关返回的）"
      : String(err);
    setMeta([["状态", chip(unreachable ? "网关不可达" : "客户端异常", "bad")]]);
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
