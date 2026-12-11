// Zero-build dashboard: hand-rolled SVG, no chart library, no CDN (works offline).
const $ = (id) => document.getElementById(id);
const KEY_STORE = "mini_gw_key";
const COLORS = ["#4c9aff", "#3fb950", "#d29922", "#f85149", "#a371f7", "#39c5cf"];

const keyInput = $("key");
keyInput.value = sessionStorage.getItem(KEY_STORE) || "";
keyInput.addEventListener("change", () => sessionStorage.setItem(KEY_STORE, keyInput.value.trim()));

const SYMBOL = { CNY: "¥", USD: "$" };

function money(micros, currency) {
  const amount = micros / 1_000_000;
  const symbol = SYMBOL[currency] || "";
  return `${symbol}${amount < 0.01 ? amount.toFixed(6) : amount.toFixed(4)}`;
}

function shortMoney(micros, currency) {
  const amount = micros / 1_000_000;
  const symbol = SYMBOL[currency] || "";
  if (amount >= 1) return `${symbol}${amount.toFixed(2)}`;
  if (amount >= 0.01) return `${symbol}${amount.toFixed(4)}`;
  return `${symbol}${amount.toFixed(6)}`;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char]);
}

function kpi(label, value, unit, cls) {
  return `<div class="card kpi"><h2>${label}</h2>
    <div class="value ${cls || ""}">${value}</div>
    <div class="unit">${unit || ""}</div></div>`;
}

function renderKpis(summary, latency, status) {
  const costs = summary.cost_by_currency || {};
  const costHtml = Object.entries(costs)
    .map(([currency, micros]) => shortMoney(micros, currency))
    .join(" + ") || "-";
  const successRate = status.success_rate === null ? "-" : `${(status.success_rate * 100).toFixed(1)}%`;
  const cache = latency.cache_ratio === null ? "-" : `${(latency.cache_ratio * 100).toFixed(1)}%`;

  $("kpis").innerHTML = [
    kpi("请求数", summary.requests.toLocaleString(), `最近 ${summary.days} 天`),
    kpi("花费", costHtml, "按币种分别累计，不跨币种相加"),
    kpi("成功率", successRate, `${status.total} 次请求`, status.success_rate !== null && status.success_rate < 0.99 ? "warn" : "ok"),
    kpi("延迟 p50 / p95", `${Math.round(latency.p50_ms || 0)} / ${Math.round(latency.p95_ms || 0)}`, "毫秒", ""),
    kpi("首 token p50", `${Math.round(latency.ttft_p50_ms || 0)}`, "毫秒（仅流式）"),
    kpi("缓存命中率", cache, "cached / input", ""),
  ].join("");
}

function niceCeil(value) {
  if (value <= 5) return 5;
  const power = 10 ** Math.floor(Math.log10(value));
  return Math.ceil(value / power) * power;
}

function renderBars(series) {
  const days = [...new Set(series.map((item) => item.day))].sort();
  const providers = [...new Set(series.map((item) => item.provider))];
  if (!days.length) {
    $("bars").innerHTML = '<div class="empty">这个时间窗口内没有记录。</div>';
    $("barLegend").innerHTML = "";
    return;
  }

  const totals = new Map();
  for (const item of series) {
    const key = `${item.day}|${item.provider}`;
    totals.set(key, (totals.get(key) || 0) + item.requests);
  }
  const dayTotals = days.map((day) => providers.reduce((sum, p) => sum + (totals.get(`${day}|${p}`) || 0), 0));
  const max = niceCeil(Math.max(...dayTotals, 1));

  const width = 720;
  const height = 220;
  const padLeft = 34;
  const padBottom = 22;
  const plotW = width - padLeft - 8;
  const plotH = height - padBottom - 8;
  const slot = plotW / days.length;
  const barW = Math.min(38, slot * 0.6);

  let svg = `<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="每日请求量">`;
  for (let line = 0; line <= 4; line += 1) {
    const y = 8 + (plotH * line) / 4;
    const value = Math.round(max - (max * line) / 4);
    svg += `<line x1="${padLeft}" y1="${y}" x2="${width - 8}" y2="${y}" stroke="#232b36" stroke-width="1"/>`;
    svg += `<text x="4" y="${y + 4}" fill="#8b96a5" font-size="10">${value}</text>`;
  }

  days.forEach((day, index) => {
    const x = padLeft + slot * index + (slot - barW) / 2;
    let cursor = 8 + plotH;
    providers.forEach((provider, providerIndex) => {
      const count = totals.get(`${day}|${provider}`) || 0;
      if (!count) return;
      const barH = (count / max) * plotH;
      cursor -= barH;
      const color = COLORS[providerIndex % COLORS.length];
      svg += `<rect x="${x}" y="${cursor}" width="${barW}" height="${barH}" fill="${color}" rx="2">
        <title>${escapeHtml(day)} · ${escapeHtml(provider)} · ${count} 次</title></rect>`;
    });
    svg += `<text x="${x + barW / 2}" y="${height - 6}" fill="#8b96a5" font-size="10" text-anchor="middle">${day.slice(5)}</text>`;
  });
  svg += "</svg>";
  $("bars").innerHTML = svg;
  $("barLegend").innerHTML = providers
    .map((provider, index) => `<span><i style="background:${COLORS[index % COLORS.length]}"></i>${escapeHtml(provider)}</span>`)
    .join("");
}

function renderShare(summary) {
  const rows = [...(summary.by_provider || [])].sort((a, b) => b.requests - a.requests);
  const total = rows.reduce((sum, row) => sum + row.requests, 0);
  if (!total) {
    $("share").innerHTML = '<div class="empty">暂无数据。</div>';
    return;
  }
  $("share").innerHTML = rows
    .map((row, index) => {
      const pct = (row.requests / total) * 100;
      return `<div style="margin-bottom:10px">
        <div style="display:flex;justify-content:space-between;font-size:12px">
          <span>${escapeHtml(row.provider)} <span class="dim">${row.currency}</span></span>
          <span class="dim">${row.requests} 次 · ${pct.toFixed(1)}%</span>
        </div>
        <div class="bar" style="margin-top:4px"><span style="width:${pct}%;background:${COLORS[index % COLORS.length]}"></span></div>
      </div>`;
    })
    .join("");
}

function renderBudget(budget) {
  if (!budget.limit_micros) {
    $("budget").innerHTML = '<div class="empty">该团队没有配置预算。</div>';
    return;
  }
  const cny = (budget.spent_by_currency || {}).CNY || 0;
  const used = cny / budget.limit_micros;
  const cls = used > 0.9 ? "bad" : used > 0.7 ? "warn" : "ok";
  $("budget").innerHTML = `
    <div style="display:flex;justify-content:space-between;font-size:13px">
      <span>${money(cny, "CNY")} / ${money(budget.limit_micros, "CNY")} CNY</span>
      <span class="${cls}">${(used * 100).toFixed(1)}%</span>
    </div>
    <div class="bar" style="margin:8px 0 6px"><span style="width:${Math.min(used * 100, 100)}%;background:var(--${cls === "ok" ? "accent" : cls})"></span></div>
    <div class="dim" style="font-size:12px">scope=${escapeHtml(budget.scope || "-")} · 统计自 ${escapeHtml(budget.window_start.slice(0, 10))}</div>
    ${Object.keys(budget.spent_by_currency || {}).filter((c) => c !== "CNY").length
      ? `<div class="dim" style="font-size:12px;margin-top:6px">其他币种单独计：${Object.entries(budget.spent_by_currency)
          .filter(([c]) => c !== "CNY")
          .map(([c, v]) => `${shortMoney(v, c)} ${c}`)
          .join(" · ")}</div>`
      : ""}`;
}

function renderStatuses(status) {
  if (!status.total) {
    $("statuses").innerHTML = '<div class="empty">暂无数据。</div>';
    return;
  }
  $("statuses").innerHTML = `<table><thead><tr><th>状态</th><th>次数</th><th>占比</th></tr></thead><tbody>
    ${status.rows
      .map((row) => {
        const pct = (row.requests / status.total) * 100;
        const cls = row.status === "success" ? "ok" : row.status === "failed" ? "bad" : "warn";
        return `<tr><td class="${cls}">${escapeHtml(row.status)}</td><td>${row.requests}</td><td class="dim">${pct.toFixed(1)}%</td></tr>`;
      })
      .join("")}
  </tbody></table>`;
}

function renderByProvider(summary) {
  const rows = summary.by_provider || [];
  if (!rows.length) {
    $("byProvider").innerHTML = '<div class="empty">暂无数据。</div>';
    return;
  }
  $("byProvider").innerHTML = `<table><thead><tr>
      <th>厂商</th><th>请求</th><th>输入</th><th>缓存命中</th><th>输出</th><th>费用</th><th>超支</th>
    </tr></thead><tbody>
    ${rows
      .map(
        (row) => `<tr>
          <td>${escapeHtml(row.provider)}</td>
          <td>${row.requests}</td>
          <td>${row.input_tokens.toLocaleString()}</td>
          <td>${row.cached_tokens.toLocaleString()}</td>
          <td>${row.output_tokens.toLocaleString()}</td>
          <td>${shortMoney(row.cost_micros, row.currency)} ${row.currency}</td>
          <td class="${row.overshoot_micros ? "warn" : "dim"}">${row.overshoot_micros || 0}</td>
        </tr>`,
      )
      .join("")}
  </tbody></table>`;
}

async function refresh() {
  const key = keyInput.value.trim();
  if (!key) {
    $("kpis").innerHTML = '<div class="empty">先填虚拟 Key（sk-mini-…）再刷新。</div>';
    return;
  }
  sessionStorage.setItem(KEY_STORE, key);
  const days = $("days").value;
  const headers = { Authorization: `Bearer ${key}` };
  const base = "/v1/usage";

  try {
    const [summary, latency, status, budget] = await Promise.all([
      fetch(`${base}/summary?days=${days}`, { headers }).then((r) => r.json()),
      fetch(`${base}/latency?days=${days}`, { headers }).then((r) => r.json()),
      fetch(`${base}/status?days=${days}`, { headers }).then((r) => r.json()),
      fetch(`${base}/budget`, { headers }).then((r) => r.json()),
    ]);
    if (summary.error) {
      $("kpis").innerHTML = `<div class="empty bad">${escapeHtml(summary.error.message)}</div>`;
      return;
    }
    $("window").textContent = `最近 ${days} 天`;
    renderKpis(summary, latency, status);
    renderBars(summary.series || []);
    renderShare(summary);
    renderBudget(budget);
    renderStatuses(status);
    renderByProvider(summary);
  } catch (err) {
    $("kpis").innerHTML = `<div class="empty bad">加载失败：${escapeHtml(String(err))}</div>`;
  }
}

$("refresh").addEventListener("click", refresh);
$("days").addEventListener("change", refresh);
keyInput.addEventListener("change", refresh);
refresh();
