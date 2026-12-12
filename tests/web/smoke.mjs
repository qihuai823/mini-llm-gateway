// Headless smoke test for the zero-build workbench: a tiny DOM shim, then drive the real app.js.
// Catches the class of bug a syntax check misses: missing ids, undefined fields, broken wiring.
import { readFileSync } from "node:fs";
import { pathToFileURL, fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const web = join(here, "..", "..", "app", "web");
const html = readFileSync(join(web, "index.html"), "utf8");

class El {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.className = "";
    this.value = "";
    this.textContent = "";
    this._html = "";
    this.listeners = {};
    this.options = [];
    this.disabled = false;
    this.scrollTop = 0;
  }
  set innerHTML(value) {
    this._html = String(value);
    this.children = [];
  }
  get innerHTML() {
    return this._html;
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  addEventListener(name, handler) {
    (this.listeners[name] ||= []).push(handler);
  }
  click() {
    for (const handler of this.listeners.click || []) handler({ target: this });
  }
}

const ids = [...html.matchAll(/id="([^"]+)"/g)].map((m) => m[1]);
const elements = new Map(ids.map((id) => [id, new El("div")]));
elements.get("stream").value = "1";
elements.get("multi").value = "0";
elements.get("tools").value = "usage";
elements.get("det").value = "0";
elements.get("maxTokens").value = "256";

const faultButtons = ["chat-broken", "chat-fail", "chat-mock"].map((alias) => {
  const el = new El("button");
  el.dataset.alias = alias;
  el.dataset.prompt = "x";
  return el;
});

globalThis.document = {
  getElementById: (id) => elements.get(id) ?? null,
  createElement: (tag) => new El(tag),
  querySelectorAll: (selector) => (selector === "button[data-alias]" ? faultButtons : []),
};
globalThis.sessionStorage = {
  store: new Map(),
  getItem(key) {
    return this.store.get(key) ?? null;
  },
  setItem(key, value) {
    this.store.set(key, value);
  },
};
globalThis.performance = { now: () => Date.now() };
// The page restores the key from sessionStorage before any request runs.
sessionStorage.setItem("mini_gw_key", "sk-mini-smoke-test");
elements.get("key").value = "sk-mini-smoke-test";

// --- canned backend -------------------------------------------------------
const encoder = new TextEncoder();

function sse(payloads) {
  const body = payloads.map((p) => `data: ${JSON.stringify(p)}\n\n`).join("") + "data: [DONE]\n\n";
  return new ReadableStream({
    start(controller) {
      controller.enqueue(encoder.encode(body));
      controller.close();
    },
  });
}

const requestInfo = {
  request_id: "11111111-1111-1111-1111-111111111111",
  alias: "chat-qwen-direct",
  provider: "qwen",
  upstream_model: "qwen3.8-flash",
  status: "success",
  http_status: 200,
  error_code: null,
  stream: true,
  attempts: 1,
  input_tokens: 68,
  cached_tokens: 0,
  output_tokens: 41,
  reasoning_tokens: 12,
  reserved_micros: 5622,
  cost_micros: 105,
  currency: "CNY",
  estimated: false,
  incomplete: false,
  ttft_ms: 900,
  latency_ms: 1400,
};

const usageRows = [
  { provider: "qwen", currency: "CNY", requests: 12, input_tokens: 900, cached_tokens: 64, output_tokens: 300, cost_micros: 1200, overshoot_micros: 0 },
  { provider: "deepseek", currency: "USD", requests: 40, input_tokens: 5000, cached_tokens: 0, output_tokens: 900, cost_micros: 900, overshoot_micros: 30 },
];

let chatCalls = 0;
globalThis.fetch = async (url, options = {}) => {
  const target = String(url);
  if (target.endsWith("/v1/models")) {
    return { ok: true, json: async () => ({ data: [{ id: "chat-qwen-direct" }, { id: "chat-fast" }] }) };
  }
  if (target.includes("/v1/usage")) {
    return {
      ok: true,
      json: async () => ({ window_hours: 24, requests: 52, overshoot_micros: 30, rows: usageRows }),
    };
  }
  if (target.includes("/v1/requests/")) {
    return { ok: true, json: async () => requestInfo };
  }
  if (target.endsWith("/v1/chat/completions")) {
    chatCalls += 1;
    const payload = JSON.parse(options.body || "{}");
    const wantsTools = Array.isArray(payload.tools);
    const hasToolResult = (payload.messages || []).some((m) => m.role === "tool");
    const headers = { get: () => "11111111-1111-1111-1111-111111111111" };
    if (wantsTools && !hasToolResult) {
      return {
        ok: true,
        headers,
        body: sse([
          {
            model: "qwen3.8-flash",
            choices: [
              {
                index: 0,
                delta: { tool_calls: [{ index: 0, id: "call_1", function: { name: "get_usage", arguments: '{"since_hours":24}' } }] },
                finish_reason: "tool_calls",
              },
            ],
          },
        ]),
      };
    }
    return {
      ok: true,
      headers,
      body: sse([
        { model: "qwen3.8-flash", choices: [{ index: 0, delta: { content: "已查到用量。" }, finish_reason: null }] },
        { model: "qwen3.8-flash", choices: [{ index: 0, delta: {}, finish_reason: "stop" }] },
        { model: "qwen3.8-flash", choices: [], usage: { prompt_tokens: 68, completion_tokens: 41 } },
      ]),
    };
  }
  throw new Error(`unexpected fetch: ${target}`);
};

// --- run ------------------------------------------------------------------
const failures = [];
function check(name, condition, detail = "") {
  if (condition) {
    console.log(`  ok   ${name}`);
  } else {
    failures.push(`${name} ${detail}`);
    console.log(`  FAIL ${name} ${detail}`);
  }
}

await import(pathToFileURL(join(web, "app.js")).href);
await new Promise((resolve) => setTimeout(resolve, 50));

const thread = elements.get("thread");
check("models loaded", elements.get("alias").children.length === 2);
check("history rendered", elements.get("histBody").innerHTML.includes("<table"), elements.get("histBody").innerHTML.slice(0, 80));
check("history keeps both currencies", elements.get("histBody").innerHTML.includes("USD"));

elements.get("prompt").value = "查一下团队花费";
elements.get("send").click();
await new Promise((resolve) => setTimeout(resolve, 200));

check("send issued requests", chatCalls >= 2, `calls=${chatCalls}`);
check("thread has messages", thread.children.length > 0, `children=${thread.children.length}`);

const toolBlocks = thread.children.filter((child) => child.className === "tool-call");
check("tool call rendered as collapsed block", toolBlocks.length === 1, `blocks=${toolBlocks.length}`);
if (toolBlocks.length) {
  check("tool block starts collapsed", toolBlocks[0].tagName === "details" && toolBlocks[0].open !== true);
  check("tool block has summary + raw", toolBlocks[0].children.length === 2);
  check("tool raw contains a table", toolBlocks[0].children[1].innerHTML.includes("<table"));
}

const detailHtml = elements.get("reqDetail").innerHTML;
check("request detail has Request ID", detailHtml.includes("Request ID"));
check("request detail has provider", detailHtml.includes("qwen"));
check("request detail has reservation", detailHtml.includes("预算预留"));
check("request detail shows settlement", detailHtml.includes("结算"));
check("request detail does not leak history totals", !detailHtml.includes("deepseek"));

const fault = faultButtons[0];
fault.click();
check("fault button fills alias/prompt", elements.get("alias").value === "chat-broken" && elements.get("prompt").value === "x");

elements.get("reset").click();
check("reset clears the thread", thread.children.length === 1, `children=${thread.children.length}`);

if (failures.length) {
  console.error(`\n${failures.length} check(s) failed`);
  process.exit(1);
}
console.log("\nall frontend smoke checks passed");
