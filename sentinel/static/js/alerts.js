/**
 * Alerts panel logic for the DL Sentinel dashboard.
 *
 * Pure functions only — ranking, grouping, and label shaping over the
 * /api/alerts payload. The DOM work stays in dashboard.html, so everything
 * here runs under node in tests/test_js_pure_functions.py.
 */

const SEV_RANK = { critical: 0, warning: 1, info: 2 };

// Newest-first ISO timestamps sort lexicographically; ties break on id so
// the order is stable across refreshes.
function newerFirst(a, b) {
  if (a.ts !== b.ts) return a.ts > b.ts ? -1 : 1;
  return (b.id || 0) - (a.id || 0);
}

export function rankActive(active) {
  return [...(active || [])].sort((a, b) => {
    const ra = SEV_RANK[a.severity] ?? 9, rb = SEV_RANK[b.severity] ?? 9;
    if (ra !== rb) return ra - rb;
    return newerFirst(a, b);
  });
}

// The worst active severity, for the panel's left border.
export function worstSeverity(active) {
  let worst = null;
  for (const a of active || []) {
    const r = SEV_RANK[a.severity] ?? 9;
    if (worst === null || r < SEV_RANK[worst]) worst = a.severity;
    if (worst === "critical") break;
  }
  return worst;
}

// "08:45" from an ISO timestamp; the panel never needs the date — the
// resolved section is capped at 24h and active alerts are acted on today.
export function alertTime(ts) {
  const m = /T(\d{2}:\d{2})/.exec(ts || "");
  return m ? m[1] : "";
}

// The dimmed note on a resolved row: how it closed, and when.
export function resolvedNote(alert) {
  const when = alertTime(alert.resolved_at);
  return alert.resolved_how === "recovered"
    ? `auto — recovered ${when}` : `acked ${when}`;
}

// -- room cards ---------------------------------------------------------
//
// One card per room, not one row per alert; alerts not about a room (a
// class, the service) go in a column of their own.

const ROOM_PREFIX_SEP = ":\n";

/**
 * The room an alert is about: `device_name`, or else a known room named
 * by a "<room>:\n" message prefix (drift and feedback-health alerts have no
 * device_name, so a codec reading OK does not auto-resolve them).
 */
export function alertRoom(alert, roomNames) {
  if (alert.device_name) return alert.device_name;
  const msg = alert.message || "";
  const cut = msg.indexOf(ROOM_PREFIX_SEP);
  if (cut > 0) {
    const name = msg.slice(0, cut);
    if ((roomNames || []).includes(name)) return name;
  }
  return null;
}

/**
 * The message without the room the card already names:
 * "Room A (10.0.0.5) went down" -> "went down",
 * "Room A:\nslot 3 Failed: ..." -> "slot 3 Failed: ...".
 * Remaining line breaks become " · " so a line stays one line.
 */
export function shortMessage(message, room) {
  let msg = message || "";
  if (room && msg.startsWith(room)) {
    msg = msg.slice(room.length).replace(/^\s*\([^)]*\)/, "")
             .replace(/^\s*:\s*/, "").trimStart();
  }
  return msg.split("\n").map(s => s.trim()).filter(Boolean).join(" · ");
}

function worst(items) {
  return items.reduce((w, a) =>
    (SEV_RANK[a.severity] ?? 9) < (SEV_RANK[w] ?? 9) ? a.severity : w,
    items[0].severity);
}

/**
 * Split active alerts into room cards and everything else.
 *
 * rooms: [{room, severity, ids, count, ts, lines}] — worst severity first,
 * then the room with the newest alert. `lines` folds repeats of one title
 * into a single line: {title, severity, count, first, last, message}.
 * others: the alerts about no room, ranked like the rest.
 */
export function roomCards(active, roomNames) {
  const byRoom = new Map();
  const others = [];
  for (const a of active || []) {
    const room = alertRoom(a, roomNames);
    if (!room) { others.push(a); continue; }
    if (!byRoom.has(room)) byRoom.set(room, []);
    byRoom.get(room).push(a);
  }
  const rooms = [];
  for (const [room, items] of byRoom) {
    const ranked = rankActive(items);
    const lines = new Map();
    for (const a of ranked) {
      const line = lines.get(a.title);
      if (line) {
        line.count += 1;
        if (a.ts < line.first) line.first = a.ts;
        if (a.ts > line.last) line.last = a.ts;
      } else {
        lines.set(a.title, {title: a.title, severity: a.severity, count: 1,
                            first: a.ts, last: a.ts,
                            message: shortMessage(a.message, room)});
      }
    }
    rooms.push({room, severity: worst(items), ids: items.map(a => a.id),
                count: items.length,
                ts: items.reduce((t, a) => (a.ts > t ? a.ts : t), ""),
                lines: [...lines.values()]});
  }
  rooms.sort((a, b) => {
    const ra = SEV_RANK[a.severity] ?? 9, rb = SEV_RANK[b.severity] ?? 9;
    if (ra !== rb) return ra - rb;
    return a.ts > b.ts ? -1 : a.ts < b.ts ? 1 : 0;
  });
  return {rooms, others: rankActive(others)};
}

// "08:15" or "08:15–08:26" for a folded line.
export function lineTime(line) {
  const a = alertTime(line.first), b = alertTime(line.last);
  return a === b ? a : `${a}–${b}`;
}

/**
 * The header: [[class, text], ...]. Counted in rooms, then class/system
 * alerts, rooms still failing with no open alert, rooms in more than
 * one call with no open alert (acked, or cleared and back in one class),
 * and Zoom-bound rooms Zoom does not have in the meeting, no open alert.
 */
export function panelSummary(rooms, others, stillFailing, stackedOnly, farEndOnly) {
  const out = [];
  const n = sev => rooms.filter(r => r.severity === sev).length;
  const plural = (k, word) => `${k} ${word}${k === 1 ? "" : "s"}`;
  if (n("critical")) out.push(["c-critical", `${plural(n("critical"), "room")} critical`]);
  if (n("warning")) out.push(["c-warning", `${plural(n("warning"), "room")} warning`]);
  if (n("info")) out.push(["", `${plural(n("info"), "room")} info`]);
  if ((others || []).length) out.push(["c-warning", `${(others || []).length} class/system`]);
  if ((stillFailing || []).length) {
    out.push(["c-warning", `${plural(stillFailing.length, "room")} still failing, no open alert`]);
  }
  if ((stackedOnly || []).length) {
    out.push(["c-warning", `${plural(stackedOnly.length, "room")} in more than one call, no open alert`]);
  }
  if ((farEndOnly || []).length) {
    out.push(["c-warning", `${plural(farEndOnly.length, "room")} not in the Zoom meeting, no open alert`]);
  }
  return out;
}

// -- a room in a call twice ----------------------------------------------

/**
 * The badges for a room's `stacked_calls`: one per title, with each
 * distinct detail under that title on its own line of the tooltip. A room
 * in two live classes can carry the same title twice, and should not wear
 * the same badge twice.
 *
 * The details name remote URIs, which come from outside: callers render
 * them as textContent and title, never as HTML.
 */
export function stackedBadges(findings) {
  const byTitle = new Map();
  for (const f of findings || []) {
    if (!f || !f.title) continue;
    // Only a known severity becomes a class name.
    const severity = Object.hasOwn(SEV_RANK, f.severity || "") ? f.severity : "info";
    const badge = byTitle.get(f.title);
    if (!badge) {
      byTitle.set(f.title, {title: f.title, severity,
                            details: f.detail ? [f.detail] : []});
      continue;
    }
    if (f.detail && !badge.details.includes(f.detail)) badge.details.push(f.detail);
    if (SEV_RANK[severity] < SEV_RANK[badge.severity]) badge.severity = severity;
  }
  return [...byTitle.values()].map(b => ({
    title: b.title,
    className: `stacked-badge ${b.severity}`,
    detail: b.details.join("\n"),
  }));
}
