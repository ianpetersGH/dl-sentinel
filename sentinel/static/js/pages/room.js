// The room page (/room/<name>): one room's identity, now, 30-day
// scorecard, sparkline, classes, events and config.
import { FreshnessTracker, STATUS_DOT, LEG_COLOR, authFetch } from "../api.js";
import { age, duration, callTime, hasOffset } from "../dates.js";
import { el } from "../dom.js";
import { assetLines, statusText } from "../dashboard.js";
import { CONFIG_STATUS, baselineText, fmtWhen, statusDetail } from "../configs.js";

// The device name this page is about, from the URL; set by start().
let ROOM = null;
const freshness = new FreshnessTracker(true);

function fmt(v, dash = "—") {
  return v === null || v === undefined || v === "" ? dash : String(v);
}

function codecUrl(cfg, dev) {
  const scheme = cfg.protocol === "http" || Number(cfg.port) === 80 ? "http://" : "https://";
  return scheme + dev.ip + (Number(cfg.port) === 443 || Number(cfg.port) === 80 ? "" : ":" + cfg.port);
}

function renderIdentity(data) {
  const dev = data.device;
  document.getElementById("room-name").textContent = dev.name;
  document.getElementById("room-ident").textContent =
    [dev.school, dev.ip, dev.model || dev.type].filter(Boolean).join(" · ");
  const link = document.getElementById("codec-link");
  if (dev.ip) {
    link.href = codecUrl(data.config, dev);
    link.title = `Open ${dev.name}'s own web interface (${dev.ip})`;
    link.style.display = "";
  } else {
    // Real config entries have no address on file; a link to nowhere is
    // worse than none.
    link.style.display = "none";
  }
}

function renderNow(dev) {
  const lines = [
    (STATUS_DOT[dev.status] || "?") + " " + statusText(dev),
    "Polled: " + (dev.last_poll ? age(dev.last_poll) + " ago" : "never"),
    // last_seen advances only on a poll that found the room up.
    "Last answered: " +
      (dev.last_seen ? age(dev.last_seen) + " ago" : "never"),
    "In this state since: " +
      (dev.last_change ? age(dev.last_change) + " ago" : "the service started"),
    "Uptime (Sentinel reachability): 24h " +
      (dev.uptime_24h != null ? dev.uptime_24h + "%" : "n/a") + " · 7d " +
      (dev.uptime_7d != null ? dev.uptime_7d + "%" : "n/a"),
    ...assetLines(dev),
  ];
  if (dev.error) lines.push("Last error: " + dev.error);
  document.getElementById("now").textContent = lines.join("\n");
}

function renderScorecard(data) {
  const sc = data.device.scorecard_30d || {};
  document.getElementById("window-head").textContent =
    `Last ${data.window_days} days — ${data.from_date} to ${data.to_date}`;
  const box = document.getElementById("scorecard");
  box.replaceChildren();
  const stats = [
    ["classes dialled", sc.attempts || 0],
    ["first try", sc.first_try_pct != null ? sc.first_try_pct + "%" : "n/a"],
    ["failed", sc.failed || 0],
    ["recorded mid-class drops", sc.mid_class_drops || 0],
    ["trend", sc.trend || "stable"],
    ["last failure", fmt(sc.last_failure, "none")],
  ];
  stats.forEach(([label, value]) => {
    const stat = el("div", null, "stat");
    stat.appendChild(el("div", label, "stat-label"));
    stat.appendChild(el("div", String(value), "stat-value"));
    box.appendChild(stat);
  });
  if (sc.drop_count_note) box.appendChild(el("p", sc.drop_count_note, "drop-count-note"));
}

// The leg's own outcome in the words the board uses, plus why it is worth
// looking at: an error string, or a packet-loss reading bad enough to have
// been flagged.
function legNote(leg) {
  const bits = [];
  if (leg.dial_direction) bits.push(leg.dial_direction === "pexip" ? "Pexip dial-out" : "codec dial");
  if (leg.attempts > 1) bits.push(`${leg.attempts} attempts`);
  if (leg.redials) bits.push(`${leg.redials} re-dial${leg.redials === 1 ? "" : "s"}`);
  if (leg.state === "connected" && leg.destination_kind !== "external" && !leg.pexip_verified) bits.push("not Pexip-verified");
  if (leg.quality_flag) bits.push(`quality ${leg.quality_flag}` +
    (leg.max_packet_loss_pct != null ? ` (${leg.max_packet_loss_pct}% loss)` : ""));
  if (leg.last_error) bits.push(leg.last_error);
  if ([leg.session_created_at, leg.connected_at, leg.disconnected_at,
       leg.session_ended_at].some(ts => ts && !hasOffset(ts))) {
    bits.push("Legacy local time; timezone unknown");
  }
  return bits.join(" · ");
}

function legSeconds(leg) {
  if (!hasOffset(leg.connected_at)) return null;
  const ended = leg.disconnected_at || leg.session_ended_at;
  if (ended && !hasOffset(ended)) return null;
  if (!ended && !(leg.state === "connected" &&
      ["active", "partial"].includes(leg.session_state))) return null;
  const end = ended ? new Date(ended) : new Date();
  const secs = Math.round((end - new Date(leg.connected_at)) / 1000);
  return Number.isFinite(secs) && secs >= 0 ? secs : null;
}

function renderClasses(data) {
  const box = document.getElementById("classes");
  box.replaceChildren();
  document.getElementById("classes-head").textContent =
    `Classes — every leg this room dialled in ${data.window_days} days (${data.legs.length}); times in ${data.timezone || "America/New_York"}`;
  if (!data.legs.length) {
    box.appendChild(el("div",
      "No calls in this window. A room with classes on the schedule and nothing " +
      "here was never dialled — check /schedule and that the scheduler is on.",
      "empty"));
    return;
  }
  const wrap = el("div", null, "table-wrap");
  const table = document.createElement("table");
  const thead = document.createElement("thead");
  const hr = document.createElement("tr");
  ["date", "class", "dialled", "outcome", "connected", "on air", "notes"]
    .forEach(c => hr.appendChild(el("th", c)));
  thead.appendChild(hr);
  table.appendChild(thead);
  const tbody = document.createElement("tbody");
  data.legs.forEach(leg => {
    const tr = document.createElement("tr");
    tr.appendChild(el("td", fmt(leg.session_date || leg.occurrence_date ||
      (leg.session_created_at || "").slice(0, 10))));
    // An ad-hoc Connect Now call has no series; the destination is the only
    // thing that says what it was.
    tr.appendChild(el("td", fmt(leg.series_name || leg.destination, "(ad-hoc)")));
    tr.appendChild(el("td", callTime(leg.session_created_at, data.timezone || "America/New_York")));
    const state = el("td", fmt(leg.state));
    state.style.color = LEG_COLOR[leg.state] || "var(--text)";
    tr.appendChild(state);
    tr.appendChild(el("td", callTime(leg.connected_at, data.timezone || "America/New_York")));
    tr.appendChild(el("td", duration(legSeconds(leg))));
    tr.appendChild(el("td", legNote(leg), leg.last_error ? "err" : "muted"));
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  wrap.appendChild(table);
  box.appendChild(wrap);
}

// A blank block means "not up" — which the bar alone cannot distinguish
// from "never polled", and a wholly blank strip just reads as broken. Both
// readings are worth saying out loud on a page someone opened *because*
// something is wrong.
function renderSparkline(spark) {
  document.getElementById("spark").textContent = spark || "";
  document.getElementById("spark-note").textContent =
    (spark || "").trim() === ""
      ? "Nothing to draw: this room answered no poll in the last 24 hours."
      : "Taller is more reachable; a gap is an hour the room was down or unpolled.";
}

function renderEvents(dev) {
  document.getElementById("events").textContent = dev.events.map(e => {
    let line = e.ts + "  " + e.kind;
    if (e.from || e.to) line += "  " + e.from + " -> " + e.to;
    if (e.detail) line += "  (" + e.detail + ")";
    return line;
  }).join("\n") || "(none)";
}

function renderConfig(data) {
  const cfg = data.config;
  const grid = document.getElementById("config");
  grid.replaceChildren();
  const rows = [
    ["sip_uri", fmt(cfg.sip_uri, "(none)")],
    ["auto_answer", cfg.auto_answer === null ? "—" : String(cfg.auto_answer)],
    ["mute_on_connect", cfg.mute_on_connect == null ? "—" : String(cfg.mute_on_connect)],
    ["monitor", String(cfg.monitor)],
    ["address", data.device.ip + ":" + fmt(cfg.port)],
    ["protocol", fmt(cfg.protocol)],
    ["type", fmt(cfg.type)],
  ];
  rows.forEach(([k, v]) => {
    grid.appendChild(el("div", k, "k"));
    grid.appendChild(el("div", v));
  });
  // The two facts that decide whether the board's "Pull room in" can work
  // at all, spelled out — they are the reason this block exists.
  const note = document.getElementById("config-note");
  if (!cfg.sip_uri) {
    note.textContent = "No sip_uri: Pexip has no address to dial, so " +
      "“Pull room in” cannot be used for this room.";
  } else if (cfg.auto_answer === false) {
    note.textContent = "auto_answer is false: Pexip can dial this room, but " +
      "nobody picks up unless somebody presses answer in the classroom.";
  } else if (cfg.auto_answer) {
    note.textContent = "sip_uri set and auto_answer on: “Pull room in” is " +
      "available for this room.";
  } else {
    note.textContent = "";
  }
}

// The codec's own configuration (#537), from the Configs tab's history.
async function renderCodecConfig() {
  const box = document.getElementById("codec-config");
  let r;
  try {
    r = await authFetch("/api/codec-configs/rooms/" + encodeURIComponent(ROOM));
  } catch (e) {
    return;
  }
  if (!r.ok) {
    box.textContent = r.status === 404
      ? "Not a codec: no configuration is kept for this device."
      : "Could not load the configuration history (HTTP " + r.status + ").";
    return;
  }
  const data = await r.json();
  const row = data.room;
  box.className = "";
  box.replaceChildren();
  const look = CONFIG_STATUS[row.status] || CONFIG_STATUS.never_read;
  const head = el("div", look.dot + " " + row.status_text);
  head.style.color = look.color;
  box.appendChild(head);
  const detail = statusDetail(row);
  if (detail) box.appendChild(el("div", detail, "muted"));
  const grid = el("div", null, "config-grid");
  [["last backed up", fmtWhen(row.last_read_ok)],
   ["last confirmed unchanged", fmtWhen(row.last_confirmed_unchanged)],
   ["last change seen", fmtWhen(row.last_changed)],
   ["baseline", baselineText(row)],
   ["versions on file", String(data.versions.length)],
  ].forEach(([k, v]) => {
    grid.appendChild(el("div", k, "k"));
    grid.appendChild(el("div", v));
  });
  box.appendChild(grid);
  const link = el("a", "History, diff and download on the Configs tab");
  link.href = "/configs#room=" + encodeURIComponent(ROOM);
  box.appendChild(link);
}

async function refresh() {
  let data;
  try {
    const r = await authFetch("/api/room/" + encodeURIComponent(ROOM));
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      const box = document.getElementById("load-error");
      box.textContent = body.description ||
        `Could not load ${ROOM} (HTTP ${r.status}).`;
      box.style.display = "block";
      // Deliberately not markDead: the service answered, and it answered
      // that there is no such room. "Lost contact with the Sentinel
      // service" over a mistyped room name sends someone to check a
      // service that is running fine. The freshness badge goes away for
      // the same reason — there is no data here whose age means anything.
      document.getElementById("freshness").style.display = "none";
      return;
    }
    data = await r.json();
  } catch (e) {
    freshness.markDead(e.message || "fetch failed");
    return;
  }
  document.getElementById("load-error").style.display = "none";
  document.getElementById("freshness").style.display = "";
  document.getElementById("page").style.display = "";
  document.title = "DL SENTINEL - " + data.device.name;
  freshness.markFresh(data.generated_at);
  renderIdentity(data);
  renderNow(data.device);
  renderScorecard(data);
  renderSparkline(data.device.sparkline_24h);
  renderClasses(data);
  renderEvents(data.device);
  renderConfig(data);
}

export function start(room) {
  ROOM = room;
  freshness.initAutoPaint();
  refresh();
  renderCodecConfig();
  setInterval(renderCodecConfig, 300000);
  // Slower than the board's 5s: this page is read, not watched, and its
  // 30-day leg query is the heaviest read in the service.
  setInterval(refresh, 20000);
}
