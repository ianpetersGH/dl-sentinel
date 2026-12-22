/**
 * The Tutoring tab's calendar: Day / Week / Tutors / Districts, the
 * Schedule tab's calendar with Rooms replaced by Tutors, and by the
 * students' districts.
 *
 * Pure, like tutoring.js: grouping, the week's columns, the ran bar, block
 * text, the zone offset and the URL hash are functions of their arguments,
 * run under Node by tests/test_tutoring_js.py. The grid's geometry (scale,
 * window, block placement, lanes, gutter and columns) is calendar.js's,
 * shared with the Schedule tab; "now" in the zone is dates.js nowInZone.
 * pages/tutoring.js owns the DOM and the one request per load
 * (`GET /api/tutoring/sessions?week=`).
 *
 * Minutes are wall-clock minutes of the session's own date in the
 * configured zone, read off the payload's local "HH:MM" strings — the
 * server made every DST decision when it wrote them.
 */

import { addDays, mondayOf, pad, prettyDate } from "./dates.js";
import { placeable, windowFor } from "./calendar.js";
import { VARIANCE_CODES, compareDistricts, compareTutors, districtIdentity,
         flagWords, sessionTitle, stateBadge, tutorIdentity, varianceTexts,
         variancesOf, NO_TUTOR } from "./tutoring.js";

export const VIEWS = ["day", "week", "tutors", "districts"];

/** "15:05" -> 905; anything else -> null. */
export function hhmmToMin(text) {
  const m = /^(\d{1,2}):(\d{2})$/.exec(String(text ?? "").trim());
  if (!m) return null;
  const h = Number(m[1]), mm = Number(m[2]);
  if (h > 23 || mm > 59) return null;
  return h * 60 + mm;
}

/** The sessions with start_min / end_min added — what lanes() reads. */
export function calendarRows(sessions) {
  return (sessions || []).map(s => ({
    ...s, start_min: hhmmToMin(s.start_time), end_min: hhmmToMin(s.end_time),
  }));
}

/**
 * The vertical window: the Schedule tab's 07:00–17:00 day, widened in whole
 * hours to take in any session before or after it (an evening session runs
 * the grid on to 20:00, never off the bottom). Tutoring has no dial lead.
 */
export function fitWindow(rows) {
  return windowFor(rows || []);
}

const byStart = (a, b) => a.start_min - b.start_min
  || sessionTitle(a).localeCompare(sessionTitle(b)) || a.id - b.id;

/** One date's placeable sessions, by start then course: the Day columns. */
export function daySessions(rows, date) {
  return (rows || []).filter(o => o.date === date && placeable(o)).sort(byStart);
}

/**
 * The Week view's dates: Monday to Friday, then Saturday and Sunday only
 * when that week has sessions on them (the import accepts weekend columns).
 */
export function weekDays(anyDate, rows) {
  const mon = mondayOf(anyDate);
  const days = [0, 1, 2, 3, 4].map(i => addDays(mon, i));
  for (const i of [5, 6]) {
    const d = addDays(mon, i);
    if ((rows || []).some(o => o.date === d)) days.push(d);
  }
  return days;
}

/**
 * The Tutors view's columns for one list of sessions: one per tutor
 * (tutorIdentity), in display-name order, "No tutor named" last. A tutor's
 * name is the first one written against them.
 */
export function tutorColumns(rows) {
  const by = new Map();
  for (const o of [...(rows || [])].sort(byStart)) {
    const who = tutorIdentity(o);
    let col = by.get(who.key);
    if (!col) {
      col = {key: who.key, name: who.name, email: who.email, sessions: []};
      by.set(who.key, col);
    }
    if (col.name === col.email && who.name !== who.email) col.name = who.name;
    col.sessions.push(o);
  }
  return [...by.values()].sort(compareTutors);
}

/**
 * The Districts view's columns: one per student district (districtIdentity),
 * in name order, "No district" last — the Tutors view's shape. A district's
 * name is the first spelling written against it.
 */
export function districtColumns(rows) {
  const by = new Map();
  for (const o of [...(rows || [])].sort(byStart)) {
    const where = districtIdentity(o);
    let col = by.get(where.key);
    if (!col) {
      col = {key: where.key, name: where.name, sessions: [], tutors: 0};
      by.set(where.key, col);
    }
    col.sessions.push(o);
  }
  for (const col of by.values()) {
    col.tutors = new Set(col.sessions.map(o => tutorIdentity(o).key)).size;
  }
  return [...by.values()].sort(compareDistricts);
}

/** Prev / next: a day in Day, Tutors and Districts, a week in Week. */
export function stepDate(view, date, direction) {
  return addDays(date, (view === "week" ? 7 : 1) * direction);
}

/** The label beside the date picker. */
export function whenLabel(view, date, days) {
  if (view !== "week") return prettyDate(date);
  const shown = days && days.length ? days : weekDays(date, []);
  return `Week of ${shown[0]} → ${shown[shown.length - 1]}`;
}

// -- blocks --------------------------------------------------------------------

/**
 * Everything a block says, and its tooltip. The name is the session's
 * title ("Math - Valleyview"); `withDistrict: false` drops the district from
 * the name, for the Districts view, whose column already says it. The
 * tooltip always carries the whole title.
 */
export function blockText(s, {withDistrict = true} = {}) {
  const badge = stateBadge(s.state);
  const time = `${s.start_time}–${s.end_time}`;
  const flags = flagWords(s);
  const texts = varianceTexts(s);
  const tutor = s.tutor_name || NO_TUTOR;
  const title = sessionTitle(s);
  const course = withDistrict ? title : (s.course || "—");
  return {
    name: (flags ? "⚠ " : "") + course,
    course,
    flagged: Boolean(flags),
    time,
    state: badge.label,
    color: badge.color,
    flags,
    title: [title, tutor, time,
            badge.label + (s.state_detail ? ` — ${s.state_detail}` : ""),
            ...texts].join("\n"),
    aria: [title, time, tutor, badge.label, ...texts].join(", "),
  };
}

// -- when the meeting ran ------------------------------------------------------

/**
 * A stored instant as minutes on the session's own clock, measured from the
 * scheduled start's UTC instant, so a meeting opened the evening before on
 * a shared link lands before the window rather than late in it. The local
 * "HH:MM" is the fallback.
 */
export function sessionMinute(s, iso, hhmm) {
  const start = hhmmToMin(s.start_time);
  const base = Date.parse(s.starts_at_utc);
  const at = iso ? Date.parse(iso) : NaN;
  if (start !== null && Number.isFinite(base) && Number.isFinite(at)) {
    return start + (at - base) / 60000;
  }
  return hhmmToMin(hhmm);
}

function nowMinute(s, nowMs) {
  const start = hhmmToMin(s.start_time);
  const base = Date.parse(s.starts_at_utc);
  if (start === null || !Number.isFinite(base) || nowMs === null
      || nowMs === undefined) return null;
  return start + (nowMs - base) / 60000;
}

/**
 * The ran bar: the part of the scheduled window [S, E] in which the
 * meeting was running — [max(A_s, S), min(A_e, E)] — as minutes and as
 * fractions of the window (`top`, `height`). A_e is the recorded end, else
 * now while live, else E (it ran, and no end is recorded: it ran to the
 * end). null when nothing was running inside the window: no meeting, or
 * one that only started after the scheduled end.
 */
export function ranSpan(s, nowMs) {
  const S = hhmmToMin(s.start_time), E = hhmmToMin(s.end_time);
  if (S === null || E === null || E <= S) return null;
  const aStart = sessionMinute(s, s.actual_start_utc, s.actual_start);
  if (aStart === null) return null;
  let aEnd = sessionMinute(s, s.actual_end_utc, s.actual_end);
  if (aEnd === null) aEnd = s.state === "live" ? (nowMinute(s, nowMs) ?? E) : E;
  const from = Math.max(aStart, S), to = Math.min(aEnd, E);
  if (to <= from) return null;
  return {from, to, top: (from - S) / (E - S), height: (to - from) / (E - S)};
}

/**
 * The drawer's timeline: the scheduled window, when the meeting ran, and
 * each anonymous join/leave segment, as percentages of an axis that covers
 * the window and the segments, at most an hour either side of it. An open
 * segment runs to now while live, else to the scheduled end.
 */
export function segmentTimeline(s, segments, nowMs) {
  const S = hhmmToMin(s.start_time), E = hhmmToMin(s.end_time);
  if (S === null || E === null || E <= S) return null;
  const now = nowMinute(s, nowMs);
  const live = s.state === "live";
  const openEnd = live && now !== null ? now : E;
  const bars = [];
  for (const seg of segments || []) {
    const from = sessionMinute(s, seg.joined_at_utc, seg.joined);
    if (from === null) continue;
    let to = sessionMinute(s, seg.left_at_utc, seg.left);
    const open = to === null;
    if (open) to = Math.max(openEnd, from);
    bars.push({from, to, open, joined: seg.joined || "?",
               left: open ? null : (seg.left || "?")});
  }
  const lo = Math.max(S - 60, Math.min(S, ...bars.map(b => b.from)));
  const hi = Math.min(E + 60, Math.max(E, ...bars.map(b => b.to)));
  const span = hi - lo;
  const place = (a, b) => {
    const from = Math.min(Math.max(a, lo), hi), to = Math.min(Math.max(b, lo), hi);
    return {left: (from - lo) / span * 100, width: Math.max(to - from, 0) / span * 100};
  };
  const ran = ranSpan(s, nowMs);
  return {
    from: lo, to: hi,
    scheduled: place(S, E),
    ran: ran ? place(ran.from, ran.to) : null,
    bars: bars.sort((a, b) => a.from - b.from)
      .map(b => ({...place(b.from, b.to), open: b.open,
                  label: `${b.joined}–${b.open ? (live ? "still in" : "?") : b.left}`})),
  };
}

/** Minutes past midnight as "HH:MM", wrapping past either end of the day. */
export function minToHHMM(m) {
  const t = ((Math.round(m) % 1440) + 1440) % 1440;
  return `${pad(Math.floor(t / 60))}:${pad(t % 60)}`;
}

// -- the configured zone ---------------------------------------------------------

/**
 * The configured zone's UTC offset in minutes, read off the server's own
 * conversion of a session's local start to UTC — the payload names no
 * zone, and "now" must be the zone's, not the browser's. A session on
 * `today` is preferred (a DST change falls on a Sunday). null when no
 * session can say.
 */
export function zoneOffsetMin(sessions, today) {
  const usable = s => /^\d{4}-\d{2}-\d{2}$/.test(String(s.date))
    && hhmmToMin(s.start_time) !== null && Number.isFinite(Date.parse(s.starts_at_utc));
  const list = (sessions || []).filter(usable);
  const pick = list.find(s => s.date === today) || list[0];
  if (!pick) return null;
  const [y, m, d] = pick.date.split("-").map(Number);
  const wall = Date.UTC(y, m - 1, d) + hhmmToMin(pick.start_time) * 60000;
  return Math.round((wall - Date.parse(pick.starts_at_utc)) / 60000);
}

/** "UTC-4", "UTC+5:30", "UTC". */
export function offsetLabel(offsetMin) {
  if (!offsetMin) return "UTC";
  const sign = offsetMin < 0 ? "-" : "+";
  const a = Math.abs(offsetMin), h = Math.floor(a / 60), m = a % 60;
  return `UTC${sign}${h}${m ? ":" + pad(m) : ""}`;
}

/**
 * The calendar corner's zone label: the browser's abbreviation when the
 * browser sits in the configured zone's offset (the usual case), else the
 * offset, so a laptop elsewhere is never shown its own zone.
 */
export function tzLabel(offsetMin, browserOffsetMin, browserAbbrev) {
  if (offsetMin === null || offsetMin === undefined) return browserAbbrev || "";
  if (offsetMin === browserOffsetMin && browserAbbrev) return browserAbbrev;
  return offsetLabel(offsetMin);
}

// -- URL hash --------------------------------------------------------------------

/**
 * `#view=day|week|tutors|districts&date=YYYY-MM-DD`, plus `flagged=1` (dim blocks
 * without a flag) and `variance=code,code` (the Variances panel's filter).
 * Anything unrecognised is dropped, not guessed at.
 */
export function isIsoDate(text) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(text || ""));
  if (!m) return false;
  const t = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  return t.getUTCFullYear() === Number(m[1]) && t.getUTCMonth() === Number(m[2]) - 1
    && t.getUTCDate() === Number(m[3]);
}

export function parseHash(hash) {
  const p = new URLSearchParams(String(hash || "").replace(/^#/, ""));
  const out = {flagged: p.get("flagged") === "1", variance: []};
  const view = p.get("view");
  if (VIEWS.includes(view)) out.view = view;
  const date = p.get("date");
  if (isIsoDate(date)) out.date = date;
  const wanted = String(p.get("variance") || "").split(",").map(c => c.trim());
  out.variance = VARIANCE_CODES.filter(c => wanted.includes(c));
  return out;
}

export function formatHash({view, date, flagged, variance}) {
  let h = `#view=${view}&date=${date}`;
  if (flagged) h += "&flagged=1";
  const codes = VARIANCE_CODES.filter(c => (variance || []).includes(c));
  if (codes.length) h += "&variance=" + codes.join(",");
  return h;
}

// -- heads ---------------------------------------------------------------------

/** "3 sessions" / "1 session". */
export function sessionCount(n) {
  return `${n} session${n === 1 ? "" : "s"}`;
}

/** How many of a list carry a flag, for the Week and Tutors heads. */
export function flaggedCount(list) {
  return (list || []).filter(s => variancesOf(s).length > 0).length;
}
