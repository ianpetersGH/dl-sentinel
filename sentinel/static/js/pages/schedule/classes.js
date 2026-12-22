// The Schedule tab's classes: the list, the add/edit form, the
// connection-type filter, and the scheduled-and-call-log list below it.
import { STATUS_COLOR, authFetch, describeFailure } from "../../api.js";
import { callTime } from "../../dates.js";
import { cell, actionButton } from "../../dom.js";
import { whenText, destinationInfo, destinationFormState, destinationPanels, destinationPayload, CONNECTION_TYPES, setConnectionTypes, allConnectionTypes, toggleConnectionFilter, connectionShowsAll, connectionVisible } from "../../schedule.js";
import { confirmAction, deleteSeriesGate, resumeSeriesGate } from "../../gate.js";
import { currentSeriesAlias, paintVmrPicker, applyVmrPick, reloadVmrs } from "./vmrs.js";
import { externalRoomsById, paintExtPicker, reloadExternalRooms } from "./external_rooms.js";
import { Calendar } from "./calendar.js";

export async function reloadOccurrences() {
  const from = document.getElementById("o-from").value;
  const to = document.getElementById("o-to").value;
  if (!from || !to) return;
  const r = await authFetch(`/api/schedule/occurrences?from=${from}&to=${to}`);
  const tbody = document.getElementById("occ-rows");
  tbody.replaceChildren();
  if (!r.ok) return;
  const data = await r.json();
  data.occurrences.forEach(o => {
    const tr = document.createElement("tr");
    cell(tr, o.date);
    cell(tr, o.name);
    cell(tr, `${o.start_time} - ${o.end_time}`);
    const status = cell(tr, o.status);
    status.style.color = STATUS_COLOR[o.status] || "var(--text)";
    const actions = cell(tr, "");
    actions.appendChild(actionButton("Legs", "", () => showLegs(o.occurrence_id)));
    tbody.appendChild(tr);
  });
  // The calendar and this list are two views of the same occurrences, so
  // anything that refreshes one refreshes the other. Calendar.reload is a
  // no-op until init picks a date, which keeps the first pass to one fetch.
  Calendar.reload();
}

// Per-room outcomes for one class. This is the call log — it survives a
// restart and outlives the series being deleted.
async function showLegs(occurrenceId) {
  const pane = document.getElementById("occ-detail");
  const r = await authFetch("/api/schedule/occurrences/" + occurrenceId);
  if (!r.ok) { pane.textContent = "Could not load that class."; return; }
  const d = await r.json();
  // What this class dials, not just its alias — and once it has
  // run, what the session actually dialled, which is the string frozen in
  // the call log and survives the registry row being deleted.
  const dest = destinationInfo(d, externalRoomsById);
  const lines = [`${d.date}  ${d.name}  ${d.start_time}-${d.end_time}  [${d.status}]`,
                 dest.label];
  if (!d.session) {
    lines.push("", "No call was placed for this class.");
  } else {
    // On an external class only, and for the case the line above cannot
    // cover: the call log froze the string that was actually dialled, so
    // this still reads correctly after the registry row is deleted, and
    // it is the one place a class that ran before its room was repointed
    // says what it really reached. A VMR class's session says "VMR 12345"
    // and the line above already did, so it is left exactly as it was.
    const dialled = d.session.destination_label || d.session.destination;
    lines.push(`Session ${d.session.id} (${d.session.state})`
               + (dest.external && dialled ? ` → ${dialled}` : ""), "");
    d.legs.forEach(l => {
      const bits = [`  ${l.device_name}: ${l.state}`];
      if (l.attempts) bits.push(`attempts=${l.attempts}`);
      if (l.pexip_verified) bits.push("pexip-verified");
      if (l.connected_at) bits.push(`up ${callTime(l.connected_at, d.timezone || "America/New_York")}`);
      if (l.disconnected_at) bits.push(`down ${callTime(l.disconnected_at, d.timezone || "America/New_York")}`);
      if (l.max_packet_loss_pct !== null && l.max_packet_loss_pct !== undefined)
        bits.push(`loss<=${l.max_packet_loss_pct.toFixed(1)}%`);
      if (l.quality_flag) bits.push(`quality: ${l.quality_flag}`);
      if (l.note) bits.push(l.note);
      if (l.last_error) bits.push(`error: ${l.last_error}`);
      lines.push(bits.join("  "));
    });
  }
  pane.textContent = lines.join("\n");
}

// The calendar shows occurrences, which carry only the series fields
// _OCC_SELECT joins in. "Edit series" from a block needs the whole row, so
// keep what the list already fetched rather than asking again per click.
export let seriesById = {};

// Which connection types the calendar and the Classes list show.
// Kept per browser: it is a way of looking at the schedule, not a fact
// about it, so the wall display and a laptop can each hold their own.
const CONN_FILTER_KEY = "sentinel.schedule.connectionTypes";
export let connShown = allConnectionTypes();

function paintConnFilter() {
  document.querySelectorAll("#conn-filter input").forEach(box => {
    box.checked = box.dataset.conn === "all"
      ? connectionShowsAll(connShown) : connShown[box.dataset.conn] !== false;
  });
  document.getElementById("conn-filter-note").textContent =
    connectionShowsAll(connShown)
      ? "" : "Hidden classes still count toward double-booking warnings.";
}

export async function reloadSeries() {
  const r = await authFetch("/api/schedule/series");
  const data = await r.json();
  seriesById = {};
  data.series.forEach(s => { seriesById[s.id] = s; });
  const tbody = document.getElementById("series-rows");
  tbody.replaceChildren();
  const showPast = document.getElementById("s-show-past").checked;
  // One-off classes pile up fast — a term of them would bury the recurring
  // series that actually need looking after — so finished ones fold away.
  const past = data.series.filter(s => s.past).length;
  const label = document.getElementById("s-past-count");
  label.textContent = past ? `(${past} finished)` : "";
  data.series.filter(s => (showPast || !s.past) && connectionVisible(s, connShown)).forEach(s => {
    const tr = document.createElement("tr");
    if (s.past) tr.className = "past";
    const nameCell = cell(tr, s.name);
    if (s.paused) {
      const tag = document.createElement("span");
      tag.className = "paused-tag";
      tag.textContent = " · paused";
      tag.title = "This series is paused: Sentinel will not initiate calls for it.";
      nameCell.appendChild(tag);
    }
    if (s.auto_reconnect === false) {
      const tag = document.createElement("span");
      tag.className = "no-reconnect-tag";
      tag.textContent = " · may end early";
      tag.title = "Auto-reconnect is off: a room that drops mid-class is " +
                  "not re-dialled.";
      nameCell.appendChild(tag);
    }
    // The alias, or the external room this class dials.
    const dest = destinationInfo(s, externalRoomsById);
    const destCell = cell(tr, dest.text);
    if (dest.title) destCell.title = dest.title;
    const outside = document.createElement("div");
    outside.className = "hint";
    outside.textContent = s.outside_participant_expected ? "Outside participant expected" : "Only our rooms";
    destCell.appendChild(outside);
    cell(tr, `${s.start_time} - ${s.end_time}`);
    const when = cell(tr, whenText(s));
    if (s.one_off) when.className = "one-off-tag";
    const actions = cell(tr, "");
    actions.appendChild(actionButton(s.paused ? "Resume" : "Pause", "", () => togglePauseSeries(s)));
    actions.appendChild(actionButton("Edit", "", () => editSeries(s)));
    actions.appendChild(actionButton("Copy", "", () => copySeries(s)));
    // Spelled out and set apart from Edit/Copy, one misclick away.
    const del = actionButton("Delete", "btn-danger", () => deleteSeries(s));
    del.style.marginLeft = "12px";
    actions.appendChild(del);
    tbody.appendChild(tr);
  });
}

// Pause is not gated: a class on air runs to its bell. Resume starts real
// dial-outs, and several series are paused on purpose.
async function togglePauseSeries(s) {
  const action = s.paused ? "resume" : "pause";
  if (s.paused && !confirmAction(resumeSeriesGate(s))) return;
  const r = await authFetch(`/api/schedule/series/${s.id}/pause`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({paused: !s.paused})
  });
  if (!r.ok) {
    const data = await r.json().catch(() => ({}));
    alert(data.error || data.description || `Failed to ${action} series`);
    return;
  }
  const data = await r.json().catch(() => ({}));
  document.getElementById("s-msg").textContent =
    [`${s.name} ${action}d.`, data.note || ""].join(" ").trim();
  reloadSeries();
  reloadOccurrences();
}

// Only the fields for the selected kind are shown *and* required — a
// hidden required input makes the form silently unsubmittable.
function applyKind() {
  const kind = document.getElementById("s-kind").value;
  for (const div of document.querySelectorAll(".when-fields")) {
    div.classList.toggle("on", div.dataset.kind === kind);
  }
  const oneOff = kind === "one_off";
  document.getElementById("s-date-one").required = oneOff;
  document.getElementById("s-date-start").required = !oneOff;
  document.getElementById("s-date-end").required = !oneOff;
  document.getElementById("s-days").required = !oneOff;
}

// The destination toggle: one picker shown and required at a time. The
// decisions are pure functions in schedule.js (destinationFormState /
// destinationPanels / destinationPayload), tested under Node; this is the
// DOM wiring.

// What the form's own controls currently say, as the plain shape
// destinationPanels() and destinationPayload() take. Read in one place so
// the two can never be handed different answers.
function destState() {
  return {
    kind: document.getElementById("s-dest-kind").value,
    vmr_alias: currentSeriesAlias(),
    external_destination_id: document.getElementById("s-ext-pick").value,
    bridged: document.getElementById("s-ext-bridged").checked,
    customAlias: document.getElementById("s-vmr-pick").value === "__custom__",
  };
}

// The one place any `required` on this form's destination fields is set,
// and the one place the two halves are shown or hidden. Every control that
// can change the answer — the kind, the VMR picker, the bridge checkbox —
// comes back through here, so the two can never drift apart.
export function applyDestKind() {
  applyVmrPick();
  const panels = destinationPanels(destState());
  document.getElementById("s-dest-vmr").style.display =
    panels.showVmr ? "" : "none";
  document.getElementById("s-dest-external").style.display =
    panels.showExternal ? "" : "none";
  document.getElementById("s-layout-wrap").style.display =
    panels.showLayout ? "" : "none";
  document.getElementById("s-vmr").required = panels.requireAlias;
  document.getElementById("s-ext-pick").required = panels.requireRoom;
}

// Shared by edit and copy, which disagree about what they carry — see
// destinationFormState, which is where that is worked out.
function fillDestination(row) {
  const state = destinationFormState(row);
  document.getElementById("s-dest-kind").value = state.kind;
  paintVmrPicker(state.vmr_alias);
  paintExtPicker(state.external_destination_id);
  document.getElementById("s-ext-bridged").checked = state.bridged;
  applyDestKind();
}

export function editSeries(s) {
  document.getElementById("s-id").value = s.id;
  document.getElementById("s-name").value = s.name;
  fillDestination(s);
  document.getElementById("s-start").value = s.start_time;
  document.getElementById("s-end").value = s.end_time;
  document.getElementById("s-kind").value = s.one_off ? "one_off" : "recurring";
  applyKind();
  if (s.one_off) {
    document.getElementById("s-date-one").value = s.start_date;
  } else {
    document.getElementById("s-date-start").value = s.start_date;
    document.getElementById("s-date-end").value = s.end_date;
  }

  const days = s.days_of_week.split(",");
  Array.from(document.getElementById("s-days").options).forEach(opt => {
    opt.selected = days.includes(opt.value);
  });

  // participants arrives as a real list — the API decodes the stored JSON
  // column now, so every consumer stopped re-parsing it.
  Array.from(document.getElementById("s-participants").options).forEach(opt => {
    opt.selected = s.participants.includes(opt.value);
  });
  // Series written before this field existed report it as true.
  document.getElementById("s-auto-reconnect").checked = s.auto_reconnect !== false;
  document.getElementById("s-paused").checked = Boolean(s.paused);
  document.getElementById("s-outside-participant").checked = Boolean(s.outside_participant_expected);
  // "" is the blank option: no explicit layout, so the config default wins.
  document.getElementById("s-layout").value = s.host_view || "";
  document.getElementById("s-form-title").textContent = "Editing: " + s.name;
  document.getElementById("s-cancel-edit").style.display = "";
}

// The server returns a pre-filled body, nothing
// is created until this (edited) form is submitted through the normal
// create path — same validation, same conflict check.
export async function copySeries(s) {
  const msg = document.getElementById("s-msg");

  const r = await authFetch(`/api/schedule/series/${s.id}/copy`, {
    method: "POST",
  });
  if (!r.ok) {
    let detail = `request failed (${r.status})`;
    try { detail = (await r.json()).description || detail; } catch (e) {}
    msg.textContent = detail;
    return;
  }
  const copy = await r.json();

  resetSeriesForm();
  document.getElementById("s-name").value = copy.name;
  fillDestination(copy);
  document.getElementById("s-start").value = copy.start_time;
  document.getElementById("s-end").value = copy.end_time;

  const oneOff = copy.start_date === copy.end_date;
  document.getElementById("s-kind").value = oneOff ? "one_off" : "recurring";
  applyKind();
  if (oneOff) {
    document.getElementById("s-date-one").value = copy.start_date;
  } else {
    document.getElementById("s-date-start").value = copy.start_date;
    document.getElementById("s-date-end").value = copy.end_date;
  }

  const days = copy.days_of_week.split(",");
  Array.from(document.getElementById("s-days").options).forEach(opt => {
    opt.selected = days.includes(opt.value);
  });
  Array.from(document.getElementById("s-participants").options).forEach(opt => {
    opt.selected = copy.participants.includes(opt.value);
  });

  document.getElementById("s-auto-reconnect").checked = copy.auto_reconnect !== false;
  document.getElementById("s-outside-participant").checked = Boolean(copy.outside_participant_expected);
  document.getElementById("s-paused").checked = false;
  document.getElementById("s-layout").value = copy.host_view || "";
  document.getElementById("s-form-title").textContent = "Copying: " + s.name;
  document.getElementById("s-cancel-edit").style.display = "";
  document.getElementById("series-form").scrollIntoView({behavior: "smooth"});
}

function resetSeriesForm() {
  document.getElementById("series-form").reset();
  document.getElementById("s-id").value = "";
  document.getElementById("s-form-title").textContent = "Add / Edit Class";
  document.getElementById("s-cancel-edit").style.display = "none";
  document.getElementById("s-paused").checked = false;
  paintVmrPicker("");
  paintExtPicker("");
  // A new class is a VMR class dialling one of ours unless it is told
  // otherwise, and an external one is direct (provisions nothing).
  // form.reset() has already unchecked the box; this
  // puts the panels back in step with it.
  document.getElementById("s-dest-kind").value = "vmr";
  applyDestKind();
  applyKind();
}

async function saveSeries(e) {
  e.preventDefault();
  const msg = document.getElementById("s-msg");

  const parts = Array.from(document.getElementById("s-participants").selectedOptions).map(o => o.value);
  const idVal = document.getElementById("s-id").value;

  const payload = {
    name: document.getElementById("s-name").value,
    start_time: document.getElementById("s-start").value,
    end_time: document.getElementById("s-end").value,
    participants: parts,
    auto_reconnect: document.getElementById("s-auto-reconnect").checked,
    paused: document.getElementById("s-paused").checked,
    outside_participant_expected: document.getElementById("s-outside-participant").checked,
    host_view: document.getElementById("s-layout").value || null
  };

  // Unticking "paused" on an edit is a resume, and gets the same gate as
  // the Resume button — otherwise the form is a way round it.
  const before = idVal ? seriesById[parseInt(idVal)] : null;
  if (before && before.paused && !payload.paused
      && !confirmAction(resumeSeriesGate({...before, ...payload}))) return;

  // Exactly one destination, decided by destinationPayload().
  const destination = destinationPayload(destState());
  if (destination.error) { msg.textContent = destination.error; return; }
  Object.assign(payload, destination.fields);

  // Either a single date or a range plus weekdays — never both; the server
  // rejects a request carrying the two, rather than guessing which was meant.
  if (document.getElementById("s-kind").value === "one_off") {
    payload.date = document.getElementById("s-date-one").value;
  } else {
    payload.start_date = document.getElementById("s-date-start").value;
    payload.end_date = document.getElementById("s-date-end").value;
    payload.days_of_week = Array.from(
      document.getElementById("s-days").selectedOptions).map(o => o.value).join(",");
  }
  if (idVal) payload.id = parseInt(idVal);

  const r = await authFetch("/api/schedule/series", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)
  });
  if (!r.ok) {
    const err = await r.json();
    msg.textContent = err.description || "Failed to save series.";
  } else {
    const result = await r.json();
    resetSeriesForm();
    msg.textContent = ["Saved.", ...(result.warnings || [])].join(" ");
    reloadSeries();
    reloadOccurrences();
    // Both destination lists carry a per-row class count, and one of them
    // just changed — which one depends on what this class points at.
    reloadVmrs();
    reloadExternalRooms();
  }
}

// Surface the server's reason — a delete refused because the class is
// currently on air needs to say so, not just "failed".
async function deleteSeries(s) {
  if (!confirmAction(deleteSeriesGate(s))) return;
  const r = await authFetch("/api/schedule/series/" + s.id, {
    method: "DELETE"
  });
  if (!r.ok) { alert(await describeFailure(r, "Delete failed.")); return; }
  // Soft delete: past classes stay in the call log, so say what happened.
  const data = await r.json();
  const parts = [];
  if (data.cancelled_occurrences)
    parts.push(`${data.cancelled_occurrences} upcoming class(es) cancelled.`);
  if (data.note) parts.push(data.note);
  document.getElementById("s-msg").textContent =
    ["Series retired; its past classes remain in the log.", ...parts].join(" ");
  reloadSeries();
  reloadOccurrences();
  // A retired class stops blocking its external room's delete, so the
  // count next to that room has just changed.
  reloadExternalRooms();
}

export function wireClasses() {
  // The partner types are the boxes the server rendered from its config.
  setConnectionTypes([...document.querySelectorAll("#conn-filter input")]
    .map(box => box.dataset.conn));
  connShown = allConnectionTypes();
  // The saved filter: unreadable storage shows everything.
  try {
    const saved = JSON.parse(localStorage.getItem(CONN_FILTER_KEY) || "null");
    if (saved && typeof saved === "object") {
      CONNECTION_TYPES.forEach(t => { if (saved[t] === false) connShown[t] = false; });
    }
  } catch (e) { /* unreadable storage: show everything */ }
  document.querySelectorAll("#conn-filter input").forEach(box => {
    box.addEventListener("change", () => {
      connShown = toggleConnectionFilter(connShown, box.dataset.conn, box.checked);
      try { localStorage.setItem(CONN_FILTER_KEY, JSON.stringify(connShown)); }
      catch (e) { /* private mode: the filter just will not persist */ }
      paintConnFilter();
      reloadSeries();
      Calendar.rerender();
    });
  });
  paintConnFilter();
  document.getElementById("series-form").onsubmit = saveSeries;
  document.getElementById("s-kind").addEventListener("change", applyKind);
  document.getElementById("s-show-past").addEventListener("change", reloadSeries);
  document.getElementById("s-cancel-edit").addEventListener("click", resetSeriesForm);
  document.getElementById("s-dest-kind").addEventListener("change", () => {
    if (!document.getElementById("s-id").value) {
      document.getElementById("s-outside-participant").checked = destState().kind === "external";
    }
    applyDestKind();
  });
  document.getElementById("s-ext-bridged").addEventListener("change", applyDestKind);
  applyKind();
  applyDestKind();
  document.getElementById("o-reload").addEventListener("click", reloadOccurrences);
}
