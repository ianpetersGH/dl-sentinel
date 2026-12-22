/**
 * Pure helpers for the Configs tab (#537): status labels, dates, the
 * table's filters and its order. No DOM here, so node can test them.
 */

// Shape as well as colour, as the dashboard's dots do.
export const CONFIG_STATUS = {
  matches: {dot: "●", color: "var(--ok)"},
  drifted: {dot: "◐", color: "var(--warn)"},
  different_codec: {dot: "✖", color: "var(--down)"},
  unread: {dot: "○", color: "var(--warn)"},
  never_read: {dot: "○", color: "var(--paused)"},
  no_baseline: {dot: "○", color: "var(--paused)"},
  // The dashboard's paused dot.
  paused: {dot: "○", color: "var(--paused)"},
};

const STATUS_WORDS = {
  matches: "match the baseline",
  drifted: "drifted",
  different_codec: "on a different codec",
  unread: "unread",
  never_read: "never read",
  no_baseline: "with no baseline",
  paused: "paused",
};

/** "30 match the baseline, 2 drifted" for a set of rows. */
export function statusCounts(rows) {
  const counts = {};
  rows.forEach(r => { counts[r.status] = (counts[r.status] || 0) + 1; });
  return Object.keys(STATUS_WORDS).filter(s => counts[s])
    .map(s => counts[s] + " " + STATUS_WORDS[s]).join(", ");
}

export const FILTERS = {
  all: "Every room",
  attention: "Needs a look",
  drifted: "Drifted",
  different_codec: "Different codec",
  unread: "Unread or never read",
  stale: "Not confirmed in N days",
};

/** "2026-08-10 15:46" from a stored local ISO time; "—" for none. */
export function fmtWhen(iso) {
  if (!iso) return "—";
  return String(iso).slice(0, 16).replace("T", " ");
}

/** Whole days from a stored local ISO time to `now`; null for none. */
export function daysSince(iso, now) {
  if (!iso) return null;
  const then = new Date(String(iso).slice(0, 19));
  if (isNaN(then.getTime())) return null;
  return Math.max(0, Math.floor((now.getTime() - then.getTime()) / 86400000));
}

export function ageText(iso, now) {
  const days = daysSince(iso, now);
  if (days === null) return "";
  if (days === 0) return "today";
  if (days === 1) return "yesterday";
  return days + " days ago";
}

/** Rows the chosen filter keeps; `days` is the stale filter's N. */
export function filterRows(rows, filter, days, now) {
  return rows.filter(row => {
    switch (filter) {
      // A paused room is off on purpose: nothing to look at.
      case "attention": return row.status !== "matches" && row.status !== "paused";
      case "drifted": return row.status === "drifted";
      case "different_codec": return row.status === "different_codec";
      case "unread": return row.status === "unread" || row.status === "never_read";
      case "stale": {
        if (row.status === "paused") return false;
        const age = daysSince(row.last_confirmed_unchanged, now);
        return age === null || age >= days;
      }
      default: return true;
    }
  });
}

/** Oldest confirmation first, never-confirmed at the very top. */
export function sortRows(rows) {
  return rows.slice().sort((a, b) => {
    const x = a.last_confirmed_unchanged || "", y = b.last_confirmed_unchanged || "";
    if (x !== y) return x < y ? -1 : 1;
    return a.room.localeCompare(b.room);
  });
}

/** The baseline column: date and the file it came from. */
export function baselineText(row) {
  if (!row.baseline_version_id) return "none on file";
  return fmtWhen(row.baseline_set_at).slice(0, 10) +
    (row.baseline_source ? " (" + row.baseline_source + ")" : "");
}

/** A line under the status naming what is behind it. */
export function statusDetail(row) {
  if (row.status === "unread" || row.status === "never_read") {
    const last = {matches: "matched the baseline", drifted: "had drifted",
                  different_codec: "was a different codec"}[row.last_good_status];
    const parts = [];
    if (row.last_error) parts.push(row.last_error);
    if (last) parts.push("last good read " + last);
    return parts.join("; ");
  }
  if (row.status === "different_codec") return row.device_change || "";
  if (row.status === "drifted" && row.firmware_change) {
    return "firmware " + row.firmware_change;
  }
  return "";
}

/** A version's one-line label for the version pickers. */
export function versionLabel(v) {
  const tags = [];
  if (v.is_baseline) tags.push("baseline");
  if (v.is_latest) tags.push("latest");
  const what = v.source === "baseline" ? "baseline file" : "read";
  return "#" + v.id + " " + fmtWhen(v.captured_at) + " " + what +
    (v.version ? ", " + v.version : "") +
    (tags.length ? " [" + tags.join(", ") + "]" : "");
}

/** What a version changed from the one before it. */
export function changesText(changes) {
  if (!changes) return "first on file";
  const parts = [];
  if (changes.changed) parts.push(changes.changed + " changed");
  if (changes.added) parts.push(changes.added + " added");
  if (changes.removed) parts.push(changes.removed + " removed");
  return parts.join(", ") || "only settings that move by themselves";
}
