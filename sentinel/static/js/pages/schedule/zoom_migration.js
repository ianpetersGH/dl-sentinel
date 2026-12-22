// Every mutation sends the exact plan last displayed. Recovery never repeats
// a create automatically; the server owns the durable journal and stale check.
import { authFetch } from "../../api.js";

let current = null;
let rollbackReviewed = false;
let changed = () => {};
let nextBefore = null;
let busy = false;
const byId = id => document.getElementById("zm-" + id);
const buttons = ["prepare", "apply", "refresh", "rollback-plan", "rollback", "abandon",
                 "status", "reconcile", "no-meeting", "find", "older", "load-saved"];
const STORAGE = "sentinel.zoomMigration.reference";

function describe(series) {
  if (!series) return "";
  const destination = series.destination_kind === "external"
    ? `Zoom / external room ${series.external_destination_id || "to be registered"} (${series.external_mode})`
    : `VMR ${series.vmr_alias}`;
  return `${series.name}: ${destination}\n${series.start_date} to ${series.end_date}, `
    + `${series.start_time}–${series.end_time}\nOutside participant expected: `
    + (series.outside_participant_expected ? "yes" : "no");
}

function paint() {
  if (busy) {
    buttons.forEach(id => { byId(id).disabled = true; });
    return;
  }
  const state = current?.state;
  const uncertain = ["creating", "uncertain"].includes(state);
  const pending = ["planned", "meeting_ready"].includes(state);
  buttons.forEach(id => { byId(id).disabled = false; });
  byId("apply").disabled = !pending;
  byId("apply").textContent = state === "planned" ? "Create Zoom meeting" : "Switch class";
  byId("refresh").disabled = !pending;
  byId("rollback-plan").disabled = state !== "applied";
  byId("rollback").disabled = state !== "applied" || !rollbackReviewed;
  byId("abandon").disabled = !pending;
  byId("reconcile").disabled = !uncertain;
  byId("no-meeting").disabled = !uncertain;
  byId("older").disabled = !nextBefore;
  byId("load-saved").disabled = !byId("saved").value;
  if (!current) return;
  byId("token").value = current.token;
  const restored = state === "rolled_back";
  const plan = rollbackReviewed || restored ? current.rollback_plan : current.plan;
  const lines = [`Progress: ${state}`, restored ? "Restored schedule" : rollbackReviewed ? "Rollback review" : "Migration review",
    rollbackReviewed ? "Current schedule" : "Prior schedule", describe(plan.before),
    restored || (state === "applied" && !rollbackReviewed) ? "Current schedule" : "Proposed schedule",
    describe(state === "applied" && !rollbackReviewed ? current.applied_series || plan.after : plan.after)];
  if (current.zoom_context?.account_id) lines.push(`Reviewed Zoom account: ${current.zoom_context.account_id}`);
  if (current.origin_zoom_context?.account_id) lines.push(`Originating Zoom account: ${current.origin_zoom_context.account_id}`);
  if (current.meeting) {
    lines.push(`Meeting: ${current.meeting.meeting_id}`, `Room dial string: ${current.meeting.crc || "unavailable"}`);
    if (current.meeting.host_email) lines.push(`Host: ${current.meeting.host_email}`);
    if (current.meeting.settings_applied) lines.push("Room settings:\n" +
      Object.entries(current.meeting.settings_applied).map(([key, value]) => `${key}: ${value}`).join("\n"));
    if (current.meeting.join_url) lines.push(`Join link: ${current.meeting.join_url}`);
  } else if (plan.meeting_request) {
    lines.push(`Create recurring meeting: ${plan.meeting_request.topic}`, `Host: ${plan.meeting_request.host_email}`);
  }
  lines.push(...(plan.warnings || []).map(w => "Warning: " + w));
  if (current.created_destination) lines.push(`Retained destination: ${current.created_destination.name}`);
  if (current.followup_warning) lines.push(current.followup_warning);
  if (current.recovery) lines.push(current.recovery);
  lines.push(current.resource_policy);
  byId("review").textContent = lines.filter(Boolean).join("\n\n");
}

async function request(action, body, rollback = false) {
  if (busy) return;
  busy = true;
  const token = byId("token").value.trim();
  const path = action === "prepare" ? "/prepare"
    : `/${encodeURIComponent(token)}${action === "status" ? "" : "/" + action}`;
  buttons.forEach(id => { byId(id).disabled = true; });
  byId("message").textContent = "Working…";
  try {
    const response = await authFetch("/api/schedule/zoom-migrations" + path, {
      method: action === "status" ? "GET" : "POST",
      headers: {"Content-Type": "application/json"},
      ...(action === "status" ? {} : {body: JSON.stringify(body || {})}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.description || `Request failed (${response.status})`);
    current = result;
    rollbackReviewed = rollback;
    byId("ack").checked = false;
    try { localStorage.setItem(STORAGE, current.token); } catch (e) {}
    byId("message").textContent = current.state === "meeting_ready"
      ? "Meeting ready. Review its settings and warnings, then switch the class."
      : current.state === "applied" ? "Class switched. The previous schedule is available for rollback."
      : current.state === "rolled_back" ? "Prior schedule restored. The Zoom meeting was retained."
      : "Saved progress loaded. Review the details below.";
    if (["applied", "rolled_back"].includes(current.state)) await changed();
  } catch (error) {
    byId("message").textContent = error.message || "Request failed. Read saved progress before retrying.";
  } finally {
    busy = false;
    paint();
  }
}

export async function reloadMigrationSeries() {
  const response = await authFetch("/api/schedule/series");
  if (!response.ok) return;
  const data = await response.json();
  const selected = byId("series").value;
  byId("series").replaceChildren();
  (data.series || []).forEach(series => {
    const option = document.createElement("option");
    option.value = String(series.id); option.textContent = series.name;
    byId("series").appendChild(option);
  });
  if (data.series?.some(s => String(s.id) === selected)) byId("series").value = selected;
}

async function loadJournal(older = false) {
  if (busy) return;
  busy = true;
  paint();
  try {
    const query = older && nextBefore ? `?before=${nextBefore}` : "";
    const response = await authFetch("/api/schedule/zoom-migrations" + query);
    const data = await response.json();
    if (!response.ok) throw new Error(data.description || "Could not read saved migrations.");
    if (!older) byId("saved").replaceChildren();
    data.migrations.forEach(entry => {
      const option = document.createElement("option");
      option.value = entry.token;
      option.textContent = `${entry.series_name}: ${entry.state} (${entry.updated_at})`;
      byId("saved").appendChild(option);
    });
    if (!older && byId("saved").options.length) byId("saved").value = byId("saved").options[0].value;
    nextBefore = data.next_before;
    byId("message").textContent = data.migrations.length ? "Select a saved migration to inspect it." : "No saved migrations found.";
  } catch (error) { byId("message").textContent = error.message; }
  finally { busy = false; paint(); }
}

export function wireZoomMigration(onChanged = () => {}) {
  changed = onChanged;
  byId("panel").addEventListener("toggle", () => {
    if (byId("panel").open) return reloadMigrationSeries();
  });
  byId("mode").addEventListener("change", () => {
    const creating = byId("mode").value === "create";
    byId("new").hidden = !creating;
    byId("existing").style.display = creating ? "none" : "";
  });
  byId("form").addEventListener("submit", event => {
    event.preventDefault();
    const body = {series_id: Number(byId("series").value),
      outside_participant_expected: byId("outside").checked,
      outside_sites_ready: byId("sites-ready").checked};
    if (byId("name").value.trim()) body.destination_name = byId("name").value.trim();
    if (byId("mode").value === "create") body.create = {
      host_email: byId("host").value.trim(), topic: byId("topic").value.trim(), recurring: true};
    else body.meeting_id = byId("meeting").value.trim();
    return request("prepare", body);
  });
  byId("apply").addEventListener("click", () => {
    if (current && confirm(current.state === "planned" ? "Create this recurring Zoom meeting now?"
      : "Switch this class to the reviewed Zoom destination now?")) {
      return request("apply", {plan: current.plan, acknowledge_warnings: byId("ack").checked});
    }
  });
  byId("refresh").addEventListener("click", () => request("refresh-plan"));
  byId("status").addEventListener("click", () => request("status"));
  byId("find").addEventListener("click", () => loadJournal());
  byId("older").addEventListener("click", () => loadJournal(true));
  byId("load-saved").addEventListener("click", () => {
    byId("token").value = byId("saved").value;
    return request("status");
  });
  byId("rollback-plan").addEventListener("click", () => request("rollback-plan", {}, true));
  byId("rollback").addEventListener("click", () => {
    if (current && rollbackReviewed && confirm("Restore the prior class schedule? The Zoom meeting will be retained.")) {
      return request("rollback", {plan: current.rollback_plan});
    }
  });
  byId("reconcile").addEventListener("click", () => request("reconcile", {meeting_id: byId("recovered").value.trim()}));
  byId("no-meeting").addEventListener("click", () => {
    if (confirm("Have you checked the host's Zoom account and confirmed no meeting was created?")) {
      return request("reconcile", {no_meeting_created: true});
    }
  });
  byId("abandon").addEventListener("click", () => {
    if (confirm("Abandon this migration? Any created meeting stays recorded for cleanup.")) return request("abandon");
  });
  try { byId("token").value = localStorage.getItem(STORAGE) || ""; } catch (e) {}
  paint();
}
