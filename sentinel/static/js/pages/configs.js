// The Configs tab (#537): every codec room's backup dates, one room's
// version history, and a side-by-side diff of any two configs.
// Read-only towards codecs: Check now queues a read, nothing else writes.
import { FreshnessTracker, authFetch, describeFailure } from "../api.js";
import {
  CONFIG_STATUS, FILTERS, ageText, baselineText, changesText, filterRows,
  fmtWhen, sortRows, statusCounts, statusDetail, versionLabel,
} from "../configs.js";
import { el } from "../dom.js";

const freshness = new FreshnessTracker(false);
let ROWS = [];
let polling = null;

function hashParams() {
  return new URLSearchParams(window.location.hash.slice(1));
}

// -- the table ----------------------------------------------------------

function statusCell(row) {
  const td = el("td");
  const look = CONFIG_STATUS[row.status] || CONFIG_STATUS.never_read;
  const head = el("span", look.dot + " " + row.status_text, "status");
  head.style.color = look.color;
  td.appendChild(head);
  const detail = statusDetail(row);
  if (detail) td.appendChild(el("div", detail, "muted small"));
  return td;
}

function whenCell(iso, now) {
  const td = el("td", fmtWhen(iso));
  const age = ageText(iso, now);
  if (age) td.appendChild(el("div", age, "muted small"));
  return td;
}

function renderTable() {
  const now = new Date();
  const filter = document.getElementById("filter").value;
  const days = Number(document.getElementById("stale-days").value) || 30;
  document.getElementById("stale-days-wrap").style.display =
    filter === "stale" ? "" : "none";
  const rows = sortRows(filterRows(ROWS, filter, days, now));
  const tbody = document.getElementById("rooms-body");
  tbody.replaceChildren();
  rows.forEach(row => {
    const tr = document.createElement("tr");
    const name = el("td");
    const link = el("a", row.room);
    link.href = "#room=" + encodeURIComponent(row.room);
    name.appendChild(link);
    name.appendChild(el("div", row.school, "muted small"));
    tr.appendChild(name);
    tr.appendChild(statusCell(row));
    tr.appendChild(whenCell(row.last_read_ok, now));
    tr.appendChild(whenCell(row.last_confirmed_unchanged, now));
    tr.appendChild(whenCell(row.last_changed, now));
    const base = el("td", row.baseline_version_id
      ? fmtWhen(row.baseline_set_at).slice(0, 10) : "none on file");
    if (row.baseline_source) {
      base.appendChild(el("div", row.baseline_source, "muted small"));
    }
    tr.appendChild(base);
    const fw = el("td", row.version || "—");
    if (row.serial) fw.appendChild(el("div", row.serial, "muted small"));
    tr.appendChild(fw);
    const actions = el("td");
    const check = el("button", "Check now");
    check.addEventListener("click", () => startCheck([row.room]));
    actions.appendChild(check);
    tr.appendChild(actions);
    tbody.appendChild(tr);
  });
  document.getElementById("summary").textContent =
    `${rows.length} of ${ROWS.length} rooms shown. ${statusCounts(ROWS)}.`;
}

function renderNightly(nightly, job) {
  const parts = [`Nightly read from ${nightly.hour}:00, with up to ` +
                 `${nightly.retries} retries an hour apart for rooms that ` +
                 `did not answer.`];
  if (nightly.last_at) {
    parts.push(`Last pass started ${fmtWhen(nightly.last_at)}.`);
  }
  if (job) {
    if (job.status === "running") parts.push("A config read is running now.");
    else if (job.status === "failed") {
      parts.push("The last config read failed: " +
                 (job.error ? job.error.message : "unknown error") + ".");
    } else if (job.result) {
      const r = job.result;
      const when = job.finished_at ? new Date(job.finished_at).toLocaleString() : "";
      parts.push(`Last read ${when}: ${r.read} read, ${r.drifted.length} ` +
        `drifted, ${r.different_codec.length} on a different codec, ` +
        `${Object.keys(r.unread).length} unread.`);
    }
  }
  document.getElementById("nightly").textContent = parts.join(" ");
}

async function load() {
  let data;
  try {
    const r = await authFetch("/api/codec-configs");
    if (!r.ok) {
      freshness.markDead(await describeFailure(r, "HTTP " + r.status));
      return;
    }
    data = await r.json();
  } catch (e) {
    freshness.markDead(e.message || "fetch failed");
    return;
  }
  freshness.markFresh(data.generated_at);
  ROWS = data.rooms;
  renderTable();
  renderNightly(data.nightly, data.job);
  fillRoomPickers();
  if (data.job && data.job.status === "running") watchJob(data.job.id);
}

// -- Check now ------------------------------------------------------------

async function startCheck(rooms) {
  const msg = document.getElementById("check-msg");
  msg.textContent = "Starting a read…";
  const r = await authFetch("/api/codec-configs/check", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(rooms ? {rooms} : {}),
  });
  if (!r.ok) {
    msg.textContent = await describeFailure(r, "Could not start (HTTP " + r.status + ").");
    return;
  }
  const job = await r.json();
  msg.textContent = "Reading " + (rooms ? rooms.join(", ") : "every codec room") +
    "… (read-only)";
  watchJob(job.id);
}

function watchJob(id) {
  if (polling) clearInterval(polling);
  polling = setInterval(async () => {
    const r = await authFetch("/api/agent/jobs/" + id);
    if (!r.ok) { clearInterval(polling); polling = null; return; }
    const job = await r.json();
    if (job.status === "running") return;
    clearInterval(polling);
    polling = null;
    document.getElementById("check-msg").textContent =
      job.status === "succeeded" ? "Read finished." :
        "Read failed: " + (job.error ? job.error.message : "unknown error");
    await load();
    const room = hashParams().get("room");
    if (room) showRoom(room);
  }, 3000);
}

// -- one room's history ---------------------------------------------------

async function fetchHistory(room) {
  const r = await authFetch("/api/codec-configs/rooms/" + encodeURIComponent(room));
  if (!r.ok) throw new Error(await describeFailure(r, "HTTP " + r.status));
  return r.json();
}

async function showRoom(room) {
  const panel = document.getElementById("room-panel");
  panel.style.display = "";
  document.getElementById("room-title").textContent = room;
  const body = document.getElementById("versions-body");
  body.replaceChildren();
  let data;
  try {
    data = await fetchHistory(room);
  } catch (e) {
    document.getElementById("room-status").textContent = e.message;
    return;
  }
  const row = data.room;
  document.getElementById("room-status").textContent =
    row.status_text + ". Backed up " + fmtWhen(row.last_read_ok) +
    ", confirmed unchanged " + fmtWhen(row.last_confirmed_unchanged) +
    ". Baseline: " + baselineText(row) + ".";
  const roomLink = document.getElementById("room-page-link");
  roomLink.href = "/room/" + encodeURIComponent(room);
  data.versions.forEach(v => {
    const tr = document.createElement("tr");
    tr.appendChild(el("td", "#" + v.id));
    tr.appendChild(el("td", fmtWhen(v.captured_at)));
    tr.appendChild(el("td", fmtWhen(v.last_seen_at)));
    const tags = [v.source === "baseline" ? "baseline file" : "read"];
    if (v.is_baseline) tags.push("current baseline");
    if (v.is_latest) tags.push("latest read");
    tr.appendChild(el("td", tags.join(", ")));
    tr.appendChild(el("td", (v.version || "—") + (v.serial ? " / " + v.serial : "")));
    tr.appendChild(el("td", changesText(v.changes)));
    const actions = el("td");
    const vsBase = el("button", "Diff vs baseline");
    vsBase.addEventListener("click", () =>
      runDiff("baseline:" + room, String(v.id), room));
    actions.appendChild(vsBase);
    const dl = el("a", "Download");
    dl.href = "/api/codec-configs/versions/" + v.id + "/download";
    actions.appendChild(dl);
    tr.appendChild(actions);
    body.appendChild(tr);
  });
}

// -- the diff -------------------------------------------------------------

function fillRoomPickers() {
  ["a", "b"].forEach(side => {
    const select = document.getElementById(side + "-room");
    if (select.options.length) return;
    ROWS.map(r => r.room).sort().forEach(name => {
      const opt = el("option", name);
      opt.value = name;
      select.appendChild(opt);
    });
    select.addEventListener("change", () => fillVersions(side));
    fillVersions(side);
  });
}

async function fillVersions(side, wanted) {
  const room = document.getElementById(side + "-room").value;
  const select = document.getElementById(side + "-version");
  select.replaceChildren();
  [["latest:" + room, "Latest read"], ["baseline:" + room, "Baseline"]]
    .forEach(([value, label]) => {
      const opt = el("option", label);
      opt.value = value;
      select.appendChild(opt);
    });
  if (!room) return;
  try {
    const data = await fetchHistory(room);
    data.versions.forEach(v => {
      const opt = el("option", versionLabel(v));
      opt.value = String(v.id);
      select.appendChild(opt);
    });
  } catch (e) { /* the two named refs still work */ }
  if (side === "a" && !wanted) select.value = "baseline:" + room;
  if (wanted) select.value = wanted;
}

// `ref` is baseline:<room>, latest:<room>, or a version id of the room
// already picked on that side.
async function setSide(side, ref) {
  const colon = ref.indexOf(":");
  if (colon > 0) {
    document.getElementById(side + "-room").value = ref.slice(colon + 1);
    await fillVersions(side, ref);
  } else {
    document.getElementById(side + "-version").value = ref;
  }
}

function diffLine(text, kind) {
  const td = el("td");
  if (text) td.appendChild(el("code", text, kind));
  else td.appendChild(el("span", "(not set)", "muted"));
  return td;
}

function renderDiff(result) {
  const out = document.getElementById("diff-result");
  out.replaceChildren();
  const head = document.getElementById("diff-head");
  head.replaceChildren();
  ["a", "b"].forEach(side => head.appendChild(el("div",
    side.toUpperCase() + ": " + result[side].label + " (" +
    (result[side].version || "?") + ")")));
  head.appendChild(el("div", result.counts.changed + " changed, " +
    result.counts.removed + " only in A, " + result.counts.added +
    " only in B"));
  const notes = document.getElementById("diff-notes");
  notes.replaceChildren();
  result.notes.forEach(n => notes.appendChild(
    el("div", n, n.startsWith("WARNING") ? "warning" : "muted")));
  if (!result.sections.length) {
    out.appendChild(el("div", "No differences" +
      (result.show_all ? "." : " (with the hidden settings left out)."), "muted"));
    return;
  }
  result.sections.forEach(section => {
    out.appendChild(el("h3", section.name));
    const table = document.createElement("table");
    table.className = "diff";
    const head = document.createElement("tr");
    ["", "A", "B"].forEach(h => head.appendChild(el("th", h)));
    table.appendChild(head);
    [["changed", "changed"], ["removed", "only in A"], ["added", "only in B"]]
      .forEach(([kind, label]) => {
        section[kind].forEach(entry => {
          const tr = document.createElement("tr");
          tr.className = kind;
          tr.appendChild(el("td", label, "muted small"));
          tr.appendChild(diffLine(entry.line_a, kind));
          tr.appendChild(diffLine(entry.line_b, kind));
          table.appendChild(tr);
        });
      });
    out.appendChild(table);
  });
}

async function runDiff(aRef, bRef, bRoom) {
  if (aRef) await setSide("a", aRef);
  if (bRef && bRoom) {
    document.getElementById("b-room").value = bRoom;
    await fillVersions("b", bRef);
  } else if (bRef) {
    await setSide("b", bRef);
  }
  const a = document.getElementById("a-version").value;
  const b = document.getElementById("b-version").value;
  const all = document.getElementById("show-all").checked ? "1" : "0";
  const msg = document.getElementById("diff-msg");
  msg.textContent = "Comparing…";
  const r = await authFetch("/api/codec-configs/diff?" +
    new URLSearchParams({a, b, all}).toString());
  if (!r.ok) {
    msg.textContent = await describeFailure(r, "HTTP " + r.status);
    return;
  }
  msg.textContent = "";
  renderDiff(await r.json());
  document.getElementById("diff-panel").scrollIntoView({behavior: "smooth"});
}

// -- start ----------------------------------------------------------------

function onHash() {
  const room = hashParams().get("room");
  if (room) showRoom(room);
  else document.getElementById("room-panel").style.display = "none";
}

export function start() {
  freshness.initAutoPaint();
  const filter = document.getElementById("filter");
  Object.entries(FILTERS).forEach(([value, label]) => {
    const opt = el("option", label);
    opt.value = value;
    filter.appendChild(opt);
  });
  filter.addEventListener("change", renderTable);
  document.getElementById("stale-days").addEventListener("input", renderTable);
  document.getElementById("check-all").addEventListener("click", () => startCheck(null));
  document.getElementById("compare").addEventListener("click", () => runDiff());
  document.getElementById("room-close").addEventListener("click", () => {
    window.location.hash = "";
  });
  window.addEventListener("hashchange", onHash);
  load().then(onHash);
  setInterval(load, 60000);
}
