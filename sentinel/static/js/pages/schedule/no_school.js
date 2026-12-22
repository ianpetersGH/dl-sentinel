// The Schedule tab's no-school days: exception days and district closures.
import { authFetch, describeFailure } from "../../api.js";
import { fmtDate } from "../../dates.js";
import { el, cell, actionButton } from "../../dom.js";
import { confirmAction, addExceptionGate, deleteExceptionGate } from "../../gate.js";
import { reloadOccurrences } from "./classes.js";

// Today in the browser: the default for a new no-school day, and the
// earliest one the form offers (a closure is for today or later).
function todayIso() { return fmtDate(new Date()); }

export function resetExceptionForm() {
  document.getElementById("e-district").value = "All";
  document.getElementById("e-reason").value = "Snow day";
  document.getElementById("e-until").value = "";
  const d = document.getElementById("e-date");
  d.min = todayIso();
  d.value = todayIso();
}

export async function reloadExceptions() {
  const r = await authFetch("/api/schedule/exceptions");
  const data = await r.json();
  // Every district the fleet has, after "All". Rebuilt each time so
  // a room added to config shows up without a page reload.
  const pick = document.getElementById("e-district");
  const chosen = pick.value || "All";
  pick.replaceChildren(el("option", "All"));
  (data.districts || []).forEach(d => pick.appendChild(el("option", d)));
  pick.value = [...pick.options].some(o => o.value === chosen) ? chosen : "All";

  const rows = Object.entries(data.exceptions)
    .map(([date, reason]) => ({date, district: "All", reason}))
    .concat((data.closures || []).map(c => ({...c})))
    .sort((a, b) => (a.date + a.district).localeCompare(b.date + b.district));
  const tbody = document.getElementById("exc-rows");
  tbody.replaceChildren();
  for (const e of rows) {
    const tr = document.createElement("tr");
    cell(tr, e.date);
    cell(tr, e.district);
    cell(tr, e.until || "All day");
    cell(tr, e.reason || "");
    const actions = cell(tr, "");
    actions.appendChild(actionButton("Delete", "btn-danger",
      () => deleteException(e.date, e.reason, e.district)));
    tbody.appendChild(tr);
  }
}

async function addNoSchoolDay(e) {
  e.preventDefault();

  const payload = {
    date: document.getElementById("e-date").value,
    district: document.getElementById("e-district").value,
    reason: document.getElementById("e-reason").value,
  };
  // Blank is all day; a time is a delayed opening (district only).
  const until = document.getElementById("e-until").value;
  if (until) payload.until = until;
  const msg = document.getElementById("e-msg");
  // Say which classes go, and which run short, before anything is saved.
  // The server works it out: it has the rule and the room list.
  // A refusal here (a past date, an unknown district) is shown as is; a
  // lost connection still asks, it just cannot say.
  let preview = null;
  try {
    const q = await authFetch("/api/schedule/exceptions/preview", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    if (!q.ok) { msg.textContent = await describeFailure(q, "Could not check that day."); return; }
    preview = await q.json();
  } catch (err) { /* fall through with preview = null */ }
  if (!confirmAction(addExceptionGate(payload.date, payload.district,
                                      payload.reason, preview,
                                      payload.until))) return;

  const r = await authFetch("/api/schedule/exceptions", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)
  });
  if (!r.ok) {
    msg.textContent = await describeFailure(r, "Failed to add the no-school day.");
  } else {
    const data = await r.json();
    const n = data.cancelled_occurrences || 0;
    const t = (data.trimmed || []).length;
    msg.textContent = "Added"
      + (n ? ` — ${n} class${n === 1 ? "" : "es"} cancelled` : "")
      + (t ? `${n ? "," : " —"} ${t} running without ${data.district}` : "")
      + ".";
    resetExceptionForm();
    reloadExceptions();
    reloadOccurrences();
  }
}

async function deleteException(date, reason, district) {
  // The browser's date, not the schedule's zone: close enough to flag
  // "that's today", which is all this is for.
  if (!confirmAction(deleteExceptionGate(date, reason, date === todayIso(),
                                         district))) return;
  const query = district && district !== "All"
    ? "?district=" + encodeURIComponent(district) : "";
  const r = await authFetch("/api/schedule/exceptions/" + encodeURIComponent(date) + query, {
    method: "DELETE"
  });
  if (!r.ok) { alert(await describeFailure(r, "Delete failed.")); return; }
  document.getElementById("e-msg").textContent = "No-school day removed.";
  reloadExceptions();
  reloadOccurrences();
}

export function wireNoSchool() {
  document.getElementById("exc-form").onsubmit = addNoSchoolDay;
}
