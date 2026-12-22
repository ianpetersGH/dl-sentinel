// The Reports tab: the eleven reports for a date range and scope.
import { FreshnessTracker, authFetch } from "../api.js";
import { fmtDate, mondayOf } from "../dates.js";
import { el } from "../dom.js";

const freshness = new FreshnessTracker(false);

const REPORTS = [
  {name: "class_delivery", title: "Class Delivery", subtitle: "finished classes; pending and unfinished excluded"},
  {name: "series_reliability", title: "Per-Series Reliability"},
  {name: "time_to_connect", title: "Time to All Rooms Connected"},
  {name: "room_reliability", title: "Room Reliability"},
  {name: "endpoint_uptime", title: "Endpoint Uptime & Availability"},
  {name: "usage_minutes", title: "Usage Minutes"},
  {name: "errors_and_failures", title: "Errors & Failures"},
  {name: "service_self_report", title: "Service Self-Report", global: true},
  {name: "media_quality", title: "Media Quality"},
  {name: "schedule_inventory", title: "Schedule Inventory & Peak Concurrency"},
  {name: "exception_day_impact", title: "Exception Day Impact", global: true},
];

function applyPreset(preset) {
  const today = new Date();
  let from, to;
  if (preset === "this_week") { from = mondayOf(today); to = today; }
  else if (preset === "last_week") {
    const thisMon = mondayOf(today);
    from = new Date(thisMon); from.setDate(thisMon.getDate() - 7);
    to = new Date(thisMon); to.setDate(thisMon.getDate() - 1);
  } else if (preset === "this_month") {
    from = new Date(today.getFullYear(), today.getMonth(), 1); to = today;
  } else if (preset === "last_month") {
    from = new Date(today.getFullYear(), today.getMonth() - 1, 1);
    to = new Date(today.getFullYear(), today.getMonth(), 0);
  } else if (preset === "last_90") {
    from = new Date(today); from.setDate(today.getDate() - 90); to = today;
  } else {
    return;   // custom: leave from/to as they are
  }
  document.getElementById("from").value = fmtDate(from);
  document.getElementById("to").value = fmtDate(to);
}

// -- scope value population ------------------------------------------

async function populateScopeValues() {
  const [statusResp, seriesResp] = await Promise.all([
    authFetch("/api/status"), authFetch("/api/schedule/series?include_inactive=1"),
  ]);
  const status = await statusResp.json();
  const seriesData = await seriesResp.json();

  const schools = [...new Set(status.devices.map(d => d.school))].sort();
  const rooms = status.devices.map(d => d.name).sort();
  const series = seriesData.series
    .slice()
    .sort((a, b) => a.name.localeCompare(b.name));

  return {school: schools, room: rooms,
         series: series.map(s => ({value: s.id, label: s.name}))};
}

function fillScopeValueSelect(kind, options) {
  const select = document.getElementById("scope-value");
  select.replaceChildren();
  const values = options[kind] || [];
  values.forEach(v => {
    const opt = document.createElement("option");
    if (typeof v === "object") { opt.value = v.value; opt.textContent = v.label; }
    else { opt.value = v; opt.textContent = v; }
    select.appendChild(opt);
  });
}

// -- report rendering ---------------------------------------------------

function rateBar(pct) {
  if (pct === null || pct === undefined) return null;
  const width = 160, height = 12;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("width", width);
  svg.setAttribute("height", height);
  svg.setAttribute("class", "rate-bar");
  const bg = document.createElementNS(svg.namespaceURI, "rect");
  bg.setAttribute("width", width); bg.setAttribute("height", height);
  bg.setAttribute("fill", "var(--paused)");
  svg.appendChild(bg);
  const fg = document.createElementNS(svg.namespaceURI, "rect");
  const filled = Math.max(0, Math.min(width, width * pct / 100));
  fg.setAttribute("width", filled); fg.setAttribute("height", height);
  fg.setAttribute("fill", pct >= 90 ? "var(--ok)" : pct >= 75 ? "var(--warn)" : "var(--down)");
  svg.appendChild(fg);
  return svg;
}

function fmtCell(v) {
  if (v === null || v === undefined) return "—";
  if (typeof v === "boolean") return v ? "yes" : "no";
  return String(v);
}

function renderTable(container, columns, rows) {
  container.replaceChildren();
  if (!rows || !rows.length) {
    container.appendChild(el("div", "No data for this range.", "empty"));
    return;
  }
  const cols = columns && columns.length ? columns : Object.keys(rows[0]);
  const wrap = el("div", null, "table-wrap");
  const table = document.createElement("table");
  const thead = document.createElement("thead");
  const hr = document.createElement("tr");
  const labels = {mid_class_drops: "recorded mid-class drops", drop_count_note: "drop history"};
  cols.forEach(c => hr.appendChild(el("th", labels[c] || c.replaceAll("_", " "))));
  thead.appendChild(hr);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  rows.forEach(row => {
    const tr = document.createElement("tr");
    cols.forEach(c => tr.appendChild(el("td", fmtCell(row[c]),
      c === "drop_count_note" ? "drop-count-note" : undefined)));
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  wrap.appendChild(table);
  container.appendChild(wrap);
}

function renderStats(container, obj, withBars) {
  container.replaceChildren();
  Object.entries(obj).forEach(([key, value]) => {
    const stat = el("div", null, "stat");
    const label = key === "still_to_run" ? "pending or unfinished" : key.replaceAll("_", " ");
    stat.appendChild(el("div", label, "stat-label"));
    let text = value;
    if (value !== null && typeof value === "object") text = JSON.stringify(value);
    stat.appendChild(el("div", fmtCell(text), "stat-value"));
    if (withBars && key.endsWith("rate") && typeof value === "number") {
      const bar = rateBar(value);
      if (bar) stat.appendChild(bar);
    }
    container.appendChild(stat);
  });
}

function buildSection(spec) {
  const section = el("section", null, "report");
  section.id = `section-${spec.name}`;
  const h2 = el("h2", spec.title);
  if (spec.subtitle) h2.appendChild(el("span", spec.subtitle, "subtitle"));
  const csv = el("a", "Export CSV", "csv-link");
  csv.id = `csv-${spec.name}`;
  h2.appendChild(csv);
  section.appendChild(h2);
  section.appendChild(el("div", null, "stats"));      // populated later
  section.appendChild(el("div", "loading…", "table-body"));
  return section;
}

function paramsFor(spec) {
  const params = new URLSearchParams({
    from: document.getElementById("from").value,
    to: document.getElementById("to").value,
  });
  if (!spec.global) {
    const kind = document.getElementById("scope-kind").value;
    const value = document.getElementById("scope-value").value;
    params.set("scope", kind === "all" ? "all" : `${kind}:${value}`);
  }
  if (spec.name === "class_delivery") {
    params.set("group", document.getElementById("group").value);
  }
  return params;
}

async function refreshSection(spec) {
  const section = document.getElementById(`section-${spec.name}`);
  const statsDiv = section.querySelector(".stats");
  const bodyDiv = section.querySelector(".table-body");
  const csv = document.getElementById(`csv-${spec.name}`);
  const params = paramsFor(spec);
  csv.href = `/api/reports/${spec.name}?${params.toString()}&format=csv`;

  let result;
  try {
    const r = await authFetch(`/api/reports/${spec.name}?${params.toString()}`);
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(body.description || `request failed (${r.status})`);
    }
    result = await r.json();
  } catch (e) {
    bodyDiv.replaceChildren(el("div", `Could not load: ${e.message}`, "empty"));
    statsDiv.replaceChildren();
    return null;
  }
  const stamp = result.generated_at || null;

  const summary = result.totals || result.summary;
  if (summary) renderStats(statsDiv, summary, spec.name === "class_delivery");
  else statsDiv.replaceChildren();

  if (spec.name === "media_quality" && result.no_data) {
    bodyDiv.replaceChildren(el("div",
      "No data — no call in this range had its packet loss measured " +
      "(not the same as “no problems”).",
      "no-data"));
    return stamp;
  }

  bodyDiv.replaceChildren();
  renderTable(bodyDiv, result.columns, result.rows);

  if (spec.name === "errors_and_failures" && result.top_errors && result.top_errors.length) {
    const heading = el("div", "Top recurring errors", "stat-label");
    heading.style.marginTop = "10px";
    bodyDiv.appendChild(heading);
    const list = document.createElement("ul");
    result.top_errors.forEach(([text, count]) => {
      list.appendChild(el("li", `${text} — ${count}`));
    });
    bodyDiv.appendChild(list);
  }
  return stamp;
}

async function refreshAll() {
  document.getElementById("load-msg").textContent = "";
  const from = document.getElementById("from").value;
  const to = document.getElementById("to").value;
  if (!from || !to) {
    document.getElementById("range-msg").textContent = "Pick a from and to date.";
    return;
  }
  if (to < from) {
    document.getElementById("range-msg").textContent = "“To” must not be before “from”.";
    return;
  }
  document.getElementById("range-msg").textContent = "";
  document.getElementById("load-msg").textContent = "Loading reports…";
  const stamps = (await Promise.all(REPORTS.map(refreshSection))).filter(Boolean);
  document.getElementById("load-msg").textContent = "";
  // Eleven independent queries; the newest stamp is when the page as a whole
  // stopped being a guess. None at all means the service did not answer.
  if (stamps.length) freshness.markFresh(stamps.sort()[stamps.length - 1]);
  else freshness.markDead("no report would load");
}

async function init() {
  const main = document.getElementById("reports");
  REPORTS.forEach(spec => main.appendChild(buildSection(spec)));

  const scopeOptions = await populateScopeValues();
  const scopeKind = document.getElementById("scope-kind");
  const scopeValueLabel = document.getElementById("scope-value-label");
  const scopeValue = document.getElementById("scope-value");

  function onScopeKindChange() {
    const kind = scopeKind.value;
    if (kind === "all") {
      scopeValueLabel.style.display = "none";
      scopeValue.disabled = true;
    } else {
      scopeValueLabel.style.display = "flex";
      scopeValue.disabled = false;
      fillScopeValueSelect(kind, scopeOptions);
    }
  }
  scopeKind.addEventListener("change", onScopeKindChange);
  onScopeKindChange();

  document.getElementById("preset").addEventListener("change", e => {
    applyPreset(e.target.value);
  });
  applyPreset("this_week");

  document.getElementById("run").addEventListener("click", refreshAll);
  document.getElementById("print-btn").addEventListener("click", () => window.print());

  refreshAll();
}

export function start() {
  freshness.initAutoPaint();
  init();
}
