// The No-School Days panel's read-only "Closings (shadow)" card (#535):
// what the closings watcher would do for the coming school days, and how
// its sources are doing. It has no controls; acting stays by hand.
import { authFetch } from "../../api.js";
import { el, cell } from "../../dom.js";

// "cancel French 3 08:00; trim French 1 and 2 13:05" from an impact.
export function impactText(impact) {
  if (!impact) return "";
  const parts = [];
  for (const [label, key] of [["cancel", "cancelled"], ["trim", "trimmed"],
                              ["ends after", "listed"]]) {
    for (const e of impact[key] || []) {
      const ref = e.occurrence_id ? ` (occ ${e.occurrence_id})` : "";
      parts.push(`${label} ${e.name} ${e.start_time}${ref}`);
    }
  }
  return parts.length ? parts.join("; ") : "no class affected";
}

export function healthLine(health) {
  if (!health) return "";
  if (health.mode !== "shadow") return "Watcher off (closings.mode).";
  const failing = (health.sources || [])
    .filter(s => s.last_parse_state && !s.last_parse_state.startsWith("ok_"))
    .map(s => `${s.label} (${s.last_error_class || s.last_parse_state})`);
  return `Sources OK: ${health.sources_ok}/${health.sources_total}`
    + (health.last_pass_at ? `, last pass ${health.last_pass_at}` : ", no pass yet")
    + (failing.length ? `. Failing: ${failing.join(", ")}` : "");
}

export async function reloadClosings() {
  const box = document.getElementById("closings-shadow");
  if (!box) return;
  const summary = document.getElementById("closings-health");
  const tbody = document.getElementById("closings-rows");
  try {
    const [dr, hr] = await Promise.all([
      authFetch("/api/closings/decisions"), authFetch("/api/closings/health")]);
    const decisions = dr.ok ? (await dr.json()).decisions || [] : [];
    const health = hr.ok ? await hr.json() : null;
    summary.textContent = healthLine(health);
    tbody.replaceChildren();
    if (!decisions.length) {
      const tr = document.createElement("tr");
      const td = cell(tr, "Nothing seen for our districts.");
      td.colSpan = 5;
      tbody.appendChild(tr);
      return;
    }
    for (const d of decisions) {
      const tr = document.createElement("tr");
      cell(tr, d.date);
      cell(tr, d.district);
      cell(tr, d.verdict_words + (d.until_time ? ` (until ${d.until_time})` : ""));
      cell(tr, `${d.decided_at || ""}${d.before_deadline ? "" : " (after deadline)"}`);
      cell(tr, impactText(d.impact));
      tbody.appendChild(tr);
    }
  } catch (err) {
    summary.textContent = "Could not read the closings watcher.";
  }
}
