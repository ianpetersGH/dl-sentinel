// The dashboard (/): the fleet table, the alerts panel, the device
// detail pane, the morning sweep, and Connect Now with its sessions.
import { FreshnessTracker, STATUS_DOT, authFetch, describeFailure } from "../api.js";
import { statusText, shortReason, ipSortValue, compareSortValues, zoomFields, updatePreview, assetLines, errorLines } from "../dashboard.js";
import { externalRoomLabel } from "../schedule.js";
import { roomCards, lineTime, panelSummary, shortMessage, worstSeverity, alertTime, resolvedNote, stackedBadges } from "../alerts.js";
import { confirmAction, disconnectSessionGate, connectBusyGate } from "../gate.js";
import { el } from "../dom.js";

const freshness = new FreshnessTracker(true);

const DOTS = STATUS_DOT;
let devices = [];
let selected = null;

const rowsByName = new Map();

// Column sort: click cycles ascending -> descending -> default (unsorted,
// server order) for that column; clicking a different column always starts
// the cycle over at ascending.
const SORT_GETTERS = {
  name: d => d.name,
  school: d => d.school,
  ip: d => ipSortValue(d.ip),
  sip: d => d.sip_address,
  status: d => statusText(d),
  uptime: d => d.uptime_pct,
};
let sortState = {key: null, dir: 0};  // dir: 1 = asc, -1 = desc

function updateSortHeaders() {
  for (const th of document.querySelectorAll("th[data-sort]")) {
    const arrow = th.querySelector(".sort-arrow");
    arrow.textContent = th.dataset.sort !== sortState.key ? ""
      : sortState.dir === 1 ? " ▲" : " ▼";
  }
}

function render() {
  // Update rows in place (keyed by device name) rather than rebuilding the
  // table — keeps the DOM stable across the 5s refresh so selection, hover,
  // and an open details pane aren't disturbed. Same idea as the tkinter
  // UI's O(1)-per-row tree.item() updates.
  const needle = document.getElementById("filter").value.trim().toLowerCase();
  const tbody = document.getElementById("rows");
  const seen = new Set();
  const ordered = sortState.key
    ? [...devices].sort((a, b) =>
        sortState.dir * compareSortValues(SORT_GETTERS[sortState.key](a), SORT_GETTERS[sortState.key](b)))
    : devices;
  for (const d of ordered) {
    seen.add(d.name);
    let tr = rowsByName.get(d.name);
    if (!tr) {
      tr = document.createElement("tr");
      tr.onclick = () => showDetail(d.name);
      for (let i = 0; i < 7; i++) {
        const td = document.createElement("td");
        if (i === 6) td.className = "num";
        if (i === 0) {
          const dot = document.createElement("span");
          const btn = document.createElement("button");
          btn.className = "monitor-toggle";
          const name = d.name;
          btn.onclick = e => { e.stopPropagation(); toggleMonitor(name); };
          td.appendChild(dot);
          td.appendChild(btn);
        }
        if (i === 3) {
          td.className = "ip";
          const a = document.createElement("a");
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.onclick = e => e.stopPropagation();
          td.appendChild(a);
        }
        if (i === 4) {
          td.className = "sip";
        }
        tr.appendChild(td);
      }
      rowsByName.set(d.name, tr);
    }
    tr.className = "device st-" + d.status;
    const cells = [DOTS[d.status] || "?", d.name, d.school, d.ip, d.sip_address || "", statusText(d),
                   d.uptime_pct != null ? d.uptime_pct + "%" : "n/a"];
    cells.forEach((c, i) => {
      if (i === 0) {
        const dot = tr.children[i].firstChild;
        if (dot.textContent !== c) dot.textContent = c;
        const btn = tr.children[i].lastChild;
        const label = d.monitor ? "⏸" : "▶";
        if (btn.textContent !== label) {
          btn.textContent = label;
          btn.title = d.monitor ? "Pause monitoring" : "Resume monitoring";
        }
      } else if (i === 3) {
        const a = tr.children[i].firstChild;
        const href = (d.port === 443 ? "https://" : "http://") + d.ip;
        if (a.href !== href) a.href = href;
        if (a.textContent !== c) a.textContent = c;
      } else if (tr.children[i].textContent !== c) {
        tr.children[i].textContent = c;
      }
    });
    const reasonTitle = d.status === "WARN" && shortReason(d.warn_reason) !== (d.warn_reason || "")
      ? d.warn_reason : "";
    if (tr.children[5].title !== reasonTitle) tr.children[5].title = reasonTitle;
    tr.hidden = Boolean(needle && !(d.name.toLowerCase().includes(needle)
        || d.school.toLowerCase().includes(needle)
        || d.ip.toLowerCase().includes(needle)
        || (d.sip_address && d.sip_address.toLowerCase().includes(needle))));
    tbody.appendChild(tr);  // appends new rows, no-op move for existing order
  }
  for (const [name, tr] of rowsByName) {
    if (!seen.has(name)) { tr.remove(); rowsByName.delete(name); }
  }
}

function renderDialDirection(d) {
  // The config value or a runtime override, marked when overridden.
  const chip = document.getElementById("dial-direction");
  if (!d || !d.effective) { chip.hidden = true; return; }
  const label = d.effective === "pexip" ? "Pexip dials rooms" : "rooms dial in";
  chip.textContent = d.source === "override" ? `${label} (override)` : label;
  chip.className = d.source === "override" ? "override" : "";
  chip.title = d.source === "override"
    ? `dial_direction override: ${d.effective} — set through the API/MCP; the config file says ${d.config}. Clear it to go back to the file.`
    : `dial_direction: ${d.effective}, from sentinel_config.json. Applies to the next class the scheduler starts.`;
  chip.hidden = false;
}

/** The fleet counts as spans: a count is muted at zero and coloured, by
 * what it counts, when not, so a "1 down" stands out of a quiet line. */
export function summaryParts(s) {
  const count = (n, label, tone) =>
    el("span", `${n} ${label}`, n ? tone : "zero");
  const parts = [el("span", `${s.up}/${s.total} up`)];
  for (const part of [count(s.in_call, "in call", "in-call"),
                      count(s.warn, "warn", "warn"),
                      count(s.down, "down", "down")]) {
    parts.push(document.createTextNode(" · "), part);
  }
  return parts;
}

async function refresh() {
  try {
    const r = await authFetch("/api/status");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const snap = await r.json();
    freshness.markFresh(snap.generated_at);
    devices = snap.devices;
    refreshDevicePicker();
    document.getElementById("summary").replaceChildren(...summaryParts(snap.summary));
    renderDialDirection(snap.dial_direction);
    render();
  } catch (e) {
    freshness.markDead(e.message || "fetch failed");
  }
  try {
    const r = await authFetch("/api/log");
    const log = await r.json();
    const pane = document.getElementById("log-pane");
    const atBottom = pane.scrollTop + pane.clientHeight >= pane.scrollHeight - 4;
    pane.textContent = log.lines.join("\n");
    if (atBottom) pane.scrollTop = pane.scrollHeight;
  } catch (e) { /* covered by conn-error above */ }
  refreshAlerts();
}

// -- alerts panel ----------------------------------------------------

// Remembered per browser; read by start().
let alertsExpanded = false;
let lastAlertsJson = "";

function setAlertsExpanded(on) {
  alertsExpanded = on;
  localStorage.setItem("alertsExpanded", on ? "1" : "0");
  document.getElementById("alerts-panel").classList.toggle("expanded", on);
  document.getElementById("alerts-chevron").textContent = on ? "▾" : "▸";
}

async function ackAlerts(ids) {
  try {
    const r = await authFetch("/api/alerts/ack", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ids}),
    });
    if (!r.ok) {
      alert(await describeFailure(r, "request failed (" + r.status + ")"));
      return;
    }
    refreshAlerts(true);
  } catch (e) { alert("request failed"); }
}

// -- room cards ----------------------------------------------------------

function mk(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function ackButton(label, ids, aria) {
  const btn = mk("button", "ack-btn", label);
  btn.type = "button";
  btn.setAttribute("aria-label", aria);
  btn.onclick = e => {
    e.stopPropagation();
    btn.disabled = true;           // no double-ack while the request is out
    ackAlerts(ids);
  };
  return btn;
}

// A room in a call twice, or in another call too, or a Zoom-bound room
// Zoom does not have in the meeting, from its fleet row.
// The details name remote URIs and conferences, so they go in as text.
function appendStackedBadges(head, room) {
  const dev = devices.find(d => d.name === room);
  const findings = [...((dev && dev.stacked_calls) || []),
                    ...((dev && dev.zoom_far_end) || [])];
  for (const badge of stackedBadges(findings)) {
    const b = mk("span", badge.className, badge.title);
    b.title = badge.detail;
    head.appendChild(b);
  }
}

function roomLink(room) {
  const a = mk("a", null, "room page ›");
  a.href = "/room/" + encodeURIComponent(room);
  a.onclick = e => e.stopPropagation();
  return a;
}

// One room, every alert it has open: its problems one line each (repeats
// folded to "×N"), then one Ack for the lot.
function roomCard(r) {
  const card = mk("div", "alert-card " + r.severity);
  const head = mk("div", "head");
  head.appendChild(mk("span", "dot"));
  const name = mk("span", "name", r.room);
  name.title = r.room;
  head.appendChild(name);
  appendStackedBadges(head, r.room);
  const dev = devices.find(d => d.name === r.room);
  if (dev && dev.ip) head.appendChild(mk("span", "ip", dev.ip));
  card.appendChild(head);
  for (const l of r.lines) {
    const line = mk("div", "alert-line " + l.severity);
    line.appendChild(mk("span", "t", lineTime(l)));
    line.appendChild(mk("span", "title",
      l.count > 1 ? `${l.title} ×${l.count}` : l.title));
    const m = mk("span", "m", l.message);
    m.title = l.message;
    line.appendChild(m);
    card.appendChild(line);
  }
  const foot = mk("div", "foot");
  foot.appendChild(roomLink(r.room));
  foot.appendChild(ackButton(r.count > 1 ? `✓ Ack room (${r.count})` : "✓ Ack",
                             r.ids, `Acknowledge all alerts for ${r.room}`));
  card.appendChild(foot);
  return card;
}

// A room still failing with no open alert. No ack — there is
// nothing open — it stays, outlined, until the room recovers.
function stillFailingCard(name) {
  const card = mk("div", "alert-card still-failing");
  const head = mk("div", "head");
  head.appendChild(mk("span", "dot"));
  head.appendChild(mk("span", "name", name));
  appendStackedBadges(head, name);
  card.appendChild(head);
  const d = devices.find(x => x.name === name) || {};
  const status = d.status ? `Still ${d.status}` : "Still failing";
  const reason = d.warn_reason ? ` (${d.warn_reason})` : "";
  card.appendChild(mk("div", "still",
    `${status}${reason}. It has no open alert; it stays here until it recovers.`));
  const foot = mk("div", "foot");
  foot.appendChild(roomLink(name));
  card.appendChild(foot);
  return card;
}

// A room in more than one call with no open alert (acked with both calls
// up, or cleared and back in one class). No ack: it stays while the fleet
// row carries the finding.
function stackedOnlyCard(name) {
  const card = mk("div", "alert-card still-failing");
  const head = mk("div", "head");
  head.appendChild(mk("span", "dot"));
  head.appendChild(mk("span", "name", name));
  appendStackedBadges(head, name);
  card.appendChild(head);
  card.appendChild(mk("div", "still",
    "It has no open alert; it stays here while the room is in more than one call. Hover the badge for the calls."));
  const foot = mk("div", "foot");
  foot.appendChild(roomLink(name));
  card.appendChild(foot);
  return card;
}

// A Zoom-bound room that reads connected but Zoom does not have in the
// meeting (#373), before its alert or after an ack. It stays while the
// fleet row carries the finding.
function farEndOnlyCard(name) {
  const card = mk("div", "alert-card still-failing");
  const head = mk("div", "head");
  head.appendChild(mk("span", "dot"));
  head.appendChild(mk("span", "name", name));
  appendStackedBadges(head, name);
  card.appendChild(head);
  card.appendChild(mk("div", "still",
    "Connected to Zoom, but not in the meeting yet. It alerts if this lasts; hover the badge for what Zoom says."));
  const foot = mk("div", "foot");
  foot.appendChild(roomLink(name));
  card.appendChild(foot);
  return card;
}

// An alert about no room: a class, a teardown, the service itself.
function otherCard(a) {
  const card = mk("div", "alert-card " + a.severity);
  const head = mk("div", "head");
  head.appendChild(mk("span", "other-title", a.title));
  head.appendChild(mk("span", "when", alertTime(a.ts)));
  card.appendChild(head);
  card.appendChild(mk("div", "msg", shortMessage(a.message)));
  const foot = mk("div", "foot");
  foot.appendChild(ackButton("✓ Ack", [a.id], `Acknowledge ${a.title}`));
  card.appendChild(foot);
  return card;
}

function resolvedRow(a) {
  const row = mk("div", "alert-row " + a.severity);
  row.appendChild(mk("span", "ts", alertTime(a.ts)));
  row.appendChild(mk("span", "title", (a.device_name ? a.device_name + " · " : "") + a.title));
  row.appendChild(mk("span", "msg", shortMessage(a.message, a.device_name)));
  row.appendChild(mk("span", "note", resolvedNote(a)));
  return row;
}

// How many cards fit across, for the collapsed view's single row. Must
// match the grid's minmax() in the stylesheet.
const CARD_MIN_W = 400, CARD_GAP = 10;
function cardsPerRow() {
  const w = document.getElementById("alerts-rooms").clientWidth
         || document.getElementById("alerts-panel").clientWidth || 900;
  return Math.max(1, Math.floor((w + CARD_GAP) / (CARD_MIN_W + CARD_GAP)));
}

let alertIds = [];

function renderAlerts(data) {
  const panel = document.getElementById("alerts-panel");
  const active = data.active || [];
  const names = devices.map(d => d.name);
  const {rooms, others} = roomCards(active, names);
  const carded = new Set(rooms.map(r => r.room));
  const still = (data.unalerted_failing || []).filter(n => !carded.has(n));
  // A room in more than one call whose alert is gone still gets a
  // card, since the badge lives on one.
  const stackedOnly = devices
    .filter(d => (d.stacked_calls || []).length && !carded.has(d.name)
                 && !still.includes(d.name))
    .map(d => d.name);
  // Likewise a Zoom-bound room Zoom does not have in the meeting: the
  // board shows it at once, the alert waits out a grace period.
  const farEndOnly = devices
    .filter(d => (d.zoom_far_end || []).length && !carded.has(d.name)
                 && !still.includes(d.name) && !stackedOnly.includes(d.name))
    .map(d => d.name);
  alertIds = active.map(a => a.id);

  // The panel appearing IS the signal — so a failing device with no open
  // alert must still make it appear.
  panel.classList.toggle("has-alerts",
    active.length > 0 || still.length > 0 || stackedOnly.length > 0
    || farEndOnly.length > 0);
  panel.classList.toggle("expanded", alertsExpanded);
  panel.classList.toggle("worst-warning", worstSeverity(active) !== "critical");
  document.getElementById("alerts-chevron").textContent = alertsExpanded ? "▾" : "▸";
  document.getElementById("alerts-ack-all").style.display = active.length ? "" : "none";

  // Rebuild only on change, so an ack button is not destroyed under an
  // in-flight click — same idea as refreshSessions(). The fold depends on
  // the width, and the still-failing cards on each room's status.
  const perRow = alertsExpanded ? 0 : cardsPerRow();
  const json = JSON.stringify([active, data.recent_resolved, still,
    still.map(n => (devices.find(d => d.name === n) || {}).status),
    // A stacked-call badge comes and goes with the fleet row, not an alert.
    devices.filter(d => (d.stacked_calls || []).length)
           .map(d => [d.name, d.stacked_calls]),
    devices.filter(d => (d.zoom_far_end || []).length)
           .map(d => [d.name, d.zoom_far_end]),
    alertsExpanded, perRow]);
  if (json === lastAlertsJson) return;
  lastAlertsJson = json;

  const countsEl = document.getElementById("alerts-counts");
  countsEl.replaceChildren();
  panelSummary(rooms, others, still, stackedOnly, farEndOnly).forEach(([cls, text], i) => {
    if (i) countsEl.appendChild(document.createTextNode(" · "));
    countsEl.appendChild(mk("span", cls, text));
  });

  // Collapsed: one row of room cards and the top class/system alert.
  const roomEls = rooms.map(roomCard).concat(still.map(stillFailingCard),
                                             stackedOnly.map(stackedOnlyCard),
                                             farEndOnly.map(farEndOnlyCard));
  const shownRooms = alertsExpanded ? roomEls : roomEls.slice(0, perRow);
  const shownOthers = alertsExpanded ? others : others.slice(0, 1);
  const hidden = roomEls.length - shownRooms.length + others.length - shownOthers.length;
  document.getElementById("alerts-more").textContent =
    hidden > 0 ? `+${hidden} more ▸ click to expand` : "";

  document.getElementById("alerts-rooms").replaceChildren(...shownRooms);
  const othersEl = document.getElementById("alerts-others");
  othersEl.replaceChildren();
  if (shownOthers.length) {
    othersEl.appendChild(mk("div", "col-label", "CLASSES & SYSTEM"));
    shownOthers.forEach(a => othersEl.appendChild(otherCard(a)));
  }

  const resolvedEl = document.getElementById("alerts-resolved");
  resolvedEl.replaceChildren();
  const resolved = data.recent_resolved || [];
  if (resolved.length) {
    resolvedEl.appendChild(mk("div", "col-label", "RECENTLY RESOLVED (24H)"));
    resolved.forEach(a => resolvedEl.appendChild(resolvedRow(a)));
  }
}

async function refreshAlerts(force) {
  try {
    const r = await authFetch("/api/alerts");
    if (!r.ok) return;
    if (force) lastAlertsJson = "";
    renderAlerts(await r.json());
  } catch (e) { /* covered by conn-error above */ }
}

let alertsResizeTimer = null;

async function showDetail(name) {
  selected = name;
  const r = await authFetch("/api/device/" + encodeURIComponent(name));
  if (!r.ok) return;
  const d = await r.json();
  document.getElementById("detail-title").textContent = d.name;
  document.getElementById("detail-room-link").href =
    "/room/" + encodeURIComponent(d.name);
  document.getElementById("detail-body").textContent = [
    "School: " + d.school,
    "IP: " + d.ip + ":" + d.port,
    "Type: " + d.type,
    "SIP URI: " + (d.sip_uri || "n/a"),
    "Codec SIP: " + (d.sip_address || "n/a"),
    "Current status: " + d.status + (d.warn_reason ? " (" + d.warn_reason + ")" : ""),
    ...errorLines(d),
    "24h uptime: " + (d.uptime_24h != null ? d.uptime_24h + "%" : "n/a"),
    "7d uptime: " + (d.uptime_7d != null ? d.uptime_7d + "%" : "n/a"),
    ...assetLines(d),
    // "Last seen" means answered, not polled — so a room that has
    // never answered says so rather than showing this minute's poll.
    "Last seen: " + (d.last_seen || "never"),
    "Last polled: " + (d.last_polled || "never"),
  ].join("\n");
  document.getElementById("detail-spark").textContent = d.sparkline_24h;
  const sc = d.scorecard_30d;
  if (sc) {
    document.getElementById("detail-30d").textContent =
      `attempts: ${sc.attempts || 0}, failed: ${sc.failed || 0}, first-try: ${sc.first_try_pct != null ? sc.first_try_pct + '%' : 'n/a'}, mid-class drops: ${sc.mid_class_drops || 0}, last failure: ${sc.last_failure || 'none'}, trend: ${sc.trend || 'stable'}`;
  } else {
    document.getElementById("detail-30d").textContent = "(no history)";
  }
  document.getElementById("detail-events").textContent = d.events.map(e => {

    let line = e.ts + "  " + e.kind;
    if (e.from || e.to) line += "  " + e.from + " -> " + e.to;
    if (e.detail) line += "  (" + e.detail + ")";
    return line;
  }).join("\n") || "(none)";
  const mbtn = document.getElementById("detail-monitor");
  mbtn.textContent = d.monitor ? "⏸ pause monitoring" : "▶ resume monitoring";
  mbtn.onclick = () => toggleMonitor(d.name);
  document.getElementById("detail-pane").style.display = "block";
}

function hideDetail() {
  selected = null;
  document.getElementById("detail-pane").style.display = "none";
}

// -- pause / resume --------------------------------------------------

async function toggleMonitor(name) {
  const d = devices.find(x => x.name === name);
  if (!d) return;
  const pausing = d.monitor;
  if (pausing && !confirm(
      `Pause monitoring for ${name}?\n\n` +
      "The room stops being polled and DOWN alerts for it are silenced. " +
      "Once a day paused rooms are pinged, and any that answer are " +
      "resumed automatically.")) return;
  try {
    const r = await authFetch("/api/device/" + encodeURIComponent(name) + "/monitor", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({monitor: !pausing}),
    });
    if (!r.ok) {
      alert(await describeFailure(r, "request failed (" + r.status + ")"));
      return;
    }
    // Mirror the server's immediate snapshot update so the toggle doesn't
    // appear to bounce back until the next 5s refresh.
    d.monitor = !pausing;
    if (pausing) { d.status = "PAUSED"; d.warn_reason = null; d.call_info = null; }
    render();
    if (selected === name) showDetail(name);
  } catch (e) { alert("request failed"); }
}

async function toggleSweep() {
  const pane = document.getElementById("sweep-pane");
  if (pane.style.display === "block") { pane.style.display = "none"; return; }
  const r = await authFetch("/api/sweep");
  const sweep = await r.json();
  let out = "DL Sentinel Morning Sweep — " + new Date().toLocaleString() + "\n\n";
  if (sweep.all_green) {
    out += "Everything is green. No action needed.";
  } else {
    for (const school of Object.keys(sweep.problems_by_school)) {
      out += school.toUpperCase() + ":\n";
      for (const p of sweep.problems_by_school[school]) {
        out += "  - " + p.name + " (" + p.ip + "): " + p.status
             + (p.last_seen ? " — last seen " + p.last_seen
                            : " — never answered a poll") + "\n";
      }
      out += "\n";
    }
  }
  pane.textContent = out;
  pane.style.display = "block";
}

// -- Connect Now / sessions ------------------------------------------

const LEG_CLASS = {connected: "st-OK", dialing: "st-IN_CALL", retrying: "st-WARN",
                   pending: "st-PAUSED", failed: "st-DOWN", disconnected: "st-PAUSED"};

function refreshDevicePicker() {
  const sel = document.getElementById("connect-devices");
  const current = new Set(Array.from(sel.selectedOptions).map(o => o.value));
  const codecs = devices.filter(d => d.type === "codec");
  if (sel.options.length === codecs.length &&
      Array.from(sel.options).every((o, i) => o.value === codecs[i].name)) return;
  sel.innerHTML = "";
  for (const d of codecs) {
    const opt = document.createElement("option");
    opt.value = d.name;
    opt.textContent = d.name + " (" + d.school + ")";
    opt.selected = current.has(d.name);
    sel.appendChild(opt);
  }
}

function connectKind() { return document.getElementById("connect-kind").value; }

// The external-room registry, id → row, fetched once; rooms are managed
// on /schedule.
let externalRooms = {};

async function loadExternalRooms() {
  let data;
  try {
    const r = await authFetch("/api/external-destinations");
    if (!r.ok) return;
    data = await r.json();
  } catch (e) { return; }
  const sel = document.getElementById("connect-room");
  sel.innerHTML = "";
  externalRooms = {};
  const rooms = data.external_destinations || [];
  if (!rooms.length) {
    const none = document.createElement("option");
    none.value = "";
    none.textContent = "— none saved yet —";
    sel.appendChild(none);
  }
  for (const room of rooms) {
    externalRooms[String(room.id)] = room;
    const opt = document.createElement("option");
    opt.value = String(room.id);
    opt.textContent = externalRoomLabel(room);
    sel.appendChild(opt);
  }
  updatePreview(externalRooms);
}

async function doConnect() {
  const msg = document.getElementById("connect-msg");
  const names = Array.from(document.getElementById("connect-devices").selectedOptions)
                     .map(o => o.value);
  const body = {devices: names};
  if (connectKind() === "zoom") body.zoom = zoomFields();
  else if (connectKind() === "room") {
    // The id, not the string this page happens to be holding. The server
    // resolves it against the registry as it stands now, so a room deleted
    // since the page loaded is refused by name instead of being dialled at
    // an address nothing of ours knows about any more.
    const id = document.getElementById("connect-room").value;
    if (!id) {
      msg.classList.remove("ok");
      msg.textContent = "Pick a saved room, or add one on the schedule page.";
      return;
    }
    body.external_destination_id = parseInt(id);
  }
  else body.destination = document.getElementById("connect-dest").value.trim();
  // Nothing server-side refuses a room that is already in a call, and a
  // codec told to dial out mid-call can drop the call it is in.
  const busy = names.filter(n => (devices.find(d => d.name === n) || {}).status === "IN_CALL");
  if (busy.length) {
    const label = connectKind() === "zoom" ? "the Zoom meeting"
      : connectKind() === "room" ? (externalRooms[String(body.external_destination_id)] || {}).name
      : body.destination;
    if (!confirmAction(connectBusyGate(busy, label))) return;
  }
  msg.textContent = "";
  msg.classList.remove("ok");
  try {
    const r = await authFetch("/api/connect", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      msg.classList.remove("ok");
      msg.textContent = (err.description || "request failed (" + r.status + ")");
      return;
    }
    const data = await r.json().catch(() => ({}));
    // Show what the server actually dialled, not what we previewed.
    msg.classList.add("ok");
    msg.textContent = data.destination ? ("dialling " + data.destination) : "";
    refreshSessions();
  } catch (e) { msg.classList.remove("ok"); msg.textContent = "request failed"; }
}

async function doDisconnect(s) {
  if (!confirmAction(disconnectSessionGate(s))) return;
  const r = await authFetch("/api/sessions/" + s.id + "/disconnect", {
    method: "POST",
  });
  if (!r.ok) alert(await describeFailure(r, "Disconnect failed (" + r.status + ")"));
  refreshSessions();
}

let lastSessionsJson = "";

async function refreshSessions() {
  try {
    const r = await authFetch("/api/sessions");
    const data = await r.json();
    // Rebuild only when something actually changed, so the Disconnect
    // buttons aren't destroyed/recreated under an in-flight click.
    const json = JSON.stringify(data.sessions);
    if (json === lastSessionsJson) return;
    lastSessionsJson = json;
    const pane = document.getElementById("sessions");
    pane.innerHTML = "";
    for (const s of data.sessions) {
      const div = document.createElement("div");
      div.className = "session " + s.state;
      const head = document.createElement("div");
      head.textContent = "#" + s.id + "  ⇄ " + (s.destination_label || s.destination)
                       + "  — " + s.state.replaceAll("_", " ").toUpperCase();
      if (["connecting", "active", "partial", "disconnect_failed"].includes(s.state)) {
        const btn = document.createElement("button");
        btn.textContent = s.state === "disconnect_failed" ? "Retry disconnect" : "Disconnect";
        btn.style.marginLeft = "10px";
        btn.onclick = () => doDisconnect(s);
        head.appendChild(btn);
      }
      div.appendChild(head);
      const legs = document.createElement("div");
      legs.className = "legs";
      for (const l of s.legs) {
        const line = document.createElement("div");
        line.className = LEG_CLASS[l.state] || "";
        let txt = (DOTS[l.state === "connected" ? "OK" : l.state === "failed" ? "DOWN" : "PAUSED"] || "·")
                + " " + l.device_name + " — " + l.state;
        if (l.attempts > 1) txt += " (try " + l.attempts + ")";
        // Pexip is not in an external call at all, so "unverified by Pexip"
        // there would read as a fault in a class that is running fine.
        if (l.state === "connected" && !l.pexip_verified &&
            s.destination_kind !== "external") txt += " · unverified by Pexip";
        if (l.error) txt += " · " + l.error;
        line.textContent = txt;
        legs.appendChild(line);
      }
      div.appendChild(legs);
      pane.appendChild(div);
    }
  } catch (e) { /* covered by conn-error banner */ }
}

export function start() {
  freshness.initAutoPaint();
  for (const th of document.querySelectorAll("th[data-sort]")) {
    th.addEventListener("click", () => {
      const key = th.dataset.sort;
      if (sortState.key !== key) sortState = {key, dir: 1};
      else if (sortState.dir === 1) sortState.dir = -1;
      else sortState = {key: null, dir: 0};
      updateSortHeaders();
      render();
    });
  }
  alertsExpanded = localStorage.getItem("alertsExpanded") === "1";
  document.getElementById("alerts-head").addEventListener("click", () => {
    setAlertsExpanded(!alertsExpanded);
    refreshAlerts(true);
  });
  document.getElementById("alerts-ack-all").addEventListener("click", e => {
    e.stopPropagation();
    // Not gated: an ack only hides an alert; its durable row stays.
    if (alertIds.length) ackAlerts(alertIds);
  });
  // The collapsed row holds as many cards as fit, so a resize re-folds it.
  window.addEventListener("resize", () => {
    clearTimeout(alertsResizeTimer);
    alertsResizeTimer = setTimeout(() => refreshAlerts(true), 200);
  });
  // The detail pane's close button is an inline onclick.
  window.hideDetail = hideDetail;
  document.getElementById("connect-btn").addEventListener("click", doConnect);
  // Wrapped rather than passed by reference: updatePreview takes the room
  // map, and an event listener would hand it the change event instead.
  document.getElementById("connect-kind").addEventListener(
    "change", () => updatePreview(externalRooms));
  document.getElementById("connect-room").addEventListener(
    "change", () => updatePreview(externalRooms));
  for (const id of ["zoom-meeting", "zoom-passcode", "zoom-hostkey"]) {
    document.getElementById(id).addEventListener(
      "input", () => updatePreview(externalRooms));
  }
  updatePreview(externalRooms);
  loadExternalRooms();

  document.getElementById("filter").addEventListener("input", render);
  document.getElementById("sweep-btn").addEventListener("click", toggleSweep);
  refresh();
  refreshSessions();
  setInterval(refresh, 5000);
  setInterval(refreshSessions, 3000);
}
