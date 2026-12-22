/**
 * Pure date and formatting utilities for DL Sentinel UI.
 */

export const pad = n => String(n).padStart(2, "0");

export function asDate(s) {
  // noon: never near a DST edge
  return new Date(s + "T12:00:00");
}

export function fmtDate(d) {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

export function addDays(dateStr, n) {
  const d = asDate(dateStr);
  d.setDate(d.getDate() + n);
  return fmtDate(d);
}

export function mondayOf(dateOrStr) {
  if (typeof dateOrStr === "string") {
    const dow = asDate(dateOrStr).getDay(); // 0 = Sunday
    return addDays(dateOrStr, dow === 0 ? -6 : 1 - dow);
  }
  const offset = (dateOrStr.getDay() + 6) % 7; // 0 = Monday
  const m = new Date(dateOrStr);
  m.setDate(dateOrStr.getDate() - offset);
  return m;
}

export function fmtMin(m) {
  const h = Math.floor(m / 60) % 24, mm = m % 60;
  const ampm = h >= 12 ? "PM" : "AM";
  return `${h % 12 === 0 ? 12 : h % 12}:${pad(mm)} ${ampm}`;
}

// Exported for the schedule page's week header; MONTHS stays private.
export const DAY_FULL = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];

export function prettyDate(dateStr) {
  const d = asDate(dateStr);
  return `${DAY_FULL[d.getDay()]} ${d.getDate()} ${MONTHS[d.getMonth()]} ${d.getFullYear()}`;
}

// Column heads are ~190px wide; the full name stays on hover and in the
// drawer, so nothing is actually hidden. The generic room/cart words are
// truncated here; site names are abbreviated only through the optional
// display_names config map the occurrence feed carries.
export function shortRoom(name, displayNames) {
  let s = String(name)
    .replace(/\bDL\s+Cart\b/i, "cart")
    .replace(/\bDL\s+Room\b/i, "")
    .replace(/\bCart\b/i, "cart")
    .replace(/\bRoom\s+(\d)/i, "$1")
    .replace(/\s+/g, " ").trim();
  for (const [full, short] of Object.entries(displayNames || {})) {
    s = s.split(full).join(short);
  }
  return s || String(name);
}

export function age(iso) {
  if (!iso) return "";
  const min = Math.max(0, Math.floor((Date.now() - new Date(iso)) / 60000));
  if (min < 1) return "<1m";
  if (min < 60) return min + "m";
  const h = Math.floor(min / 60), m = min % 60;
  if (h < 24) return m ? h + "h" + String(m).padStart(2, "0") + "m" : h + "h";
  const d2 = Math.floor(h / 24), hr = h % 24;
  return hr ? d2 + "d" + hr + "h" : d2 + "d";
}

export function duration(sec) {
  if (sec === null || sec === undefined) return "—";
  const m = Math.floor(sec / 60), s = sec % 60;
  return `${m}m ${String(s).padStart(2, "0")}s`;
}

/**
 * "Now" in the zone class times are written in, which need not be the
 * browser's: `{date: "YYYY-MM-DD", min}` (minute of the day) at `nowMs`.
 *
 * `zone` is an IANA name (the schedule API's `timezone`) or a UTC offset in
 * minutes (the tutoring API names no zone; tutoring_calendar.js
 * zoneOffsetMin reads one off the sessions). A name the browser does not
 * know falls back to the browser's own clock rather than failing the page.
 */
export function nowInZone(zone, nowMs = Date.now()) {
  if (typeof zone === "number" && Number.isFinite(zone)) {
    const t = new Date(nowMs + zone * 60000);
    return {
      date: `${t.getUTCFullYear()}-${pad(t.getUTCMonth() + 1)}-${pad(t.getUTCDate())}`,
      min: t.getUTCHours() * 60 + t.getUTCMinutes(),
    };
  }
  try {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    }).formatToParts(new Date(nowMs));
    const get = t => (parts.find(p => p.type === t) || {}).value;
    return {date: `${get("year")}-${get("month")}-${get("day")}`,
            min: parseInt(get("hour"), 10) * 60 + parseInt(get("minute"), 10)};
  } catch (e) {
    const d = new Date(nowMs);
    return {date: fmtDate(d), min: d.getHours() * 60 + d.getMinutes()};
  }
}

/** Observed call times require a recorded offset to name an instant. */
export function hasOffset(ts) {
  return /(?:Z|[+-]\d{2}:?\d{2})$/i.test(ts || "");
}

export function callTime(ts, zone) {
  if (!ts) return "—";
  if (!hasOffset(ts)) return `${ts.slice(11, 19) || "—"} (zone unknown)`;
  const value = new Date(ts);
  if (!Number.isFinite(value.getTime())) return "—";
  try {
    return new Intl.DateTimeFormat("en-GB", {
      timeZone: zone, hour: "2-digit", minute: "2-digit", second: "2-digit",
      hourCycle: "h23", timeZoneName: "short",
    }).format(value);
  } catch (e) {
    return value.toISOString().slice(11, 19) + " UTC";
  }
}
