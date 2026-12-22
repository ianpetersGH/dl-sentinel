/**
 * Tutoring tab: the pure logic behind sentinel/templates/tutoring.html.
 *
 * Everything here is a function of its arguments — no DOM, no fetch — so
 * tests/test_tutoring_js.py can run it under Node. The template owns the
 * DOM and the requests; it asks this module what to say.
 *
 * The tab is independent of the DL pages (see sentinel/tutoring/__init__.py):
 * it shares their look, the session/CSRF helpers in api.js and the gate
 * wording helper in gate.js, and nothing else.
 */

import { prettyDate } from "./dates.js";

// The monitor's states (sentinel/tutoring/states.py STATES), in the order a
// session moves through them. Colour is never the only channel: every badge
// carries its word too.
export const TUTORING_STATES = [
  "scheduled", "waiting", "live", "completed", "late_start", "not_started",
  "unknown",
];

const STATE_LABEL = {
  scheduled: "Scheduled",
  waiting: "Waiting",
  live: "Live",
  completed: "Completed",
  late_start: "Late start",
  not_started: "Not started",
  unknown: "Unknown",
};

const STATE_COLOR = {
  scheduled: "var(--paused)",
  waiting: "var(--in-call)",
  live: "var(--ok)",
  completed: "var(--ok)",
  late_start: "var(--warn)",
  not_started: "var(--down)",
  unknown: "var(--paused)",
};

/** {label, color} for a state; an unrecognised one reads as itself. */
export function stateBadge(state) {
  return {
    label: STATE_LABEL[state] || String(state || "—"),
    color: STATE_COLOR[state] || "var(--paused)",
  };
}

/**
 * The start, against the schedule. `late` comes from the server, which
 * owns the grace period; a meeting already running at the bell (a negative
 * delay, typical on a shared personal meeting ID) is simply on time.
 */
export function delayText(s) {
  if (!s || s.start_delay_min === null || s.start_delay_min === undefined) {
    return "—";
  }
  const m = s.start_delay_min;
  if (s.late) return `${m} min late`;
  if (m > 0) return `on time (+${m} min)`;
  return "on time";
}

/** Head counts: now while live, then peak and distinct joiners. */
export function participantsText(s) {
  if (!s) return "—";
  const parts = [];
  if (s.state === "live" || (s.state === "waiting" && s.participants_now)) {
    parts.push(`${s.participants_now ?? 0} in now`);
  }
  if (s.peak_participants !== null && s.peak_participants !== undefined) {
    parts.push(`peak ${s.peak_participants}`);
  }
  if (s.distinct_participants !== null && s.distinct_participants !== undefined) {
    parts.push(`${s.distinct_participants} joined`);
  }
  return parts.length ? parts.join(" · ") : "—";
}

/** When the meeting actually ran, local 24-hour clock. */
export function actualText(s) {
  if (!s || !s.actual_start) return "—";
  return `${s.actual_start}–${s.actual_end || (s.state === "live" ? "now" : "?")}`;
}

/** The meeting ID as Zoom prints it: 000 000 0000. */
export function meetingIdText(id) {
  const d = String(id || "");
  if (d.length === 10) return `${d.slice(0, 3)} ${d.slice(3, 6)} ${d.slice(6)}`;
  if (d.length === 11) return `${d.slice(0, 3)} ${d.slice(3, 7)} ${d.slice(7)}`;
  if (d.length === 9) return `${d.slice(0, 3)} ${d.slice(3, 6)} ${d.slice(6)}`;
  return d;
}

/**
 * The banner above the calendar, or null for none. Not configured is the
 * normal state until the Zoom app exists, and must say so plainly: every
 * session reads "unknown" until then, and that must not look like a fault.
 */
export function zoomBanner(monitor) {
  if (!monitor) return null;
  if (!monitor.zoom_configured) {
    return {
      level: "warn",
      text: "Zoom API not configured — sessions are listed from the "
        + "imported schedule, but whether they started and who joined "
        + "cannot be checked. Add the Zoom credentials to the top-level "
        + "zoom block in sentinel_config.json "
        + "(docs/runbook.md, \"Tutoring monitor\").",
    };
  }
  if (monitor.enabled === false) {
    return {level: "warn",
            text: "The tutoring monitor is turned off (tutoring.enabled is "
              + "false): nothing is being polled."};
  }
  if (monitor.backoff_until) {
    return {level: "warn",
            text: "Zoom asked Sentinel to slow down; polling resumes at "
              + `${new Date(monitor.backoff_until).toLocaleTimeString()}.`};
  }
  if (monitor.last_error) {
    return {level: "down", text: `Last Zoom error: ${monitor.last_error}`};
  }
  return null;
}

// -- tutors ------------------------------------------------------------------

export const NO_TUTOR = "No tutor named";

/**
 * Who a session belongs to, for the Tutors view and the by-tutor rollup.
 * The email is the identity when there is one — lower-cased, since
 * the sheet is typed by hand — else the name as written, else one shared
 * "no tutor" bucket (key ""). Keys are prefixed so a name can never collide
 * with an email.
 */
export function tutorIdentity(s) {
  const email = String((s && s.tutor_email) || "").trim().toLowerCase();
  const name = String((s && s.tutor_name) || "").trim();
  if (email) return {key: "e:" + email, name: name || email, email};
  if (name) return {key: "n:" + name, name, email: ""};
  return {key: "", name: NO_TUTOR, email: ""};
}

/** Display-name order, with the "no tutor" bucket last. */
export function compareTutors(a, b) {
  if (!a.key !== !b.key) return a.key ? -1 : 1;
  return a.name.localeCompare(b.name, undefined, {sensitivity: "base"})
    || a.key.localeCompare(b.key);
}

// -- districts ---------------------------------------------------------------

export const NO_DISTRICT = "No district";

/**
 * What the tab calls a session: "Math - Valleyview", the course and the
 * student's district from the CSV's District row; the course alone when
 * the sheet named no district.
 */
export function sessionTitle(s) {
  const course = String((s && s.course) || "").trim() || "—";
  const district = String((s && s.district) || "").trim();
  return district ? `${course} - ${district}` : course;
}

/**
 * Which district a session belongs to, for the Districts view. The name is
 * typed by hand, so the key ignores case and surrounding space; sessions
 * with no district share one bucket (key "").
 */
export function districtIdentity(s) {
  const name = String((s && s.district) || "").trim();
  if (!name) return {key: "", name: NO_DISTRICT};
  return {key: "d:" + name.toLowerCase(), name};
}

/** Name order, with the "no district" bucket last. */
export function compareDistricts(a, b) {
  if (!a.key !== !b.key) return a.key ? -1 : 1;
  return a.name.localeCompare(b.name, undefined, {sensitivity: "base"})
    || a.key.localeCompare(b.key);
}

// -- variances -----------------------------------------------------------------
//
// Where a session's Zoom meeting departed from the imported schedule. The
// server decides (sentinel/tutoring/variances.py); this only displays the
// `variances` list. No `variances` array means no flags, and a week where
// nothing was checked reads as "no Zoom data", never "all clear".

/** In the server's order (sentinel/tutoring/states.py VARIANCES). */
export const VARIANCE_CODES = [
  "no_meeting", "late_start", "early_end", "short_together",
];

const VARIANCE_LABEL = {
  no_meeting: "No meeting",
  late_start: "Late start",
  early_end: "Ended early",
  short_together: "Limited time together",
};

export function varianceLabel(code) {
  return VARIANCE_LABEL[code] || String(code || "");
}

/**
 * The states that carry evidence about the meeting. Scheduled and waiting
 * have not happened yet, and unknown is "could not check" — none of them is
 * ever flagged, and none counts as checked.
 */
export const CHECKED_STATES = ["live", "completed", "late_start", "not_started"];

export function isChecked(s) {
  return Boolean(s) && CHECKED_STATES.includes(s.state);
}

/** The session's flags, or [] — also when the server sends none at all. */
export function variancesOf(s) {
  if (!s || !Array.isArray(s.variances)) return [];
  return s.variances.filter(v => v && typeof v.code === "string");
}

/** Does the session carry a flag — any, or one of `codes` when given? */
export function isFlagged(s, codes) {
  const vs = variancesOf(s);
  if (!codes || !codes.length) return vs.length > 0;
  return vs.some(v => codes.includes(v.code));
}

/** One flag as a block shows it: LATE 7m, EARLY 9m, 2+ 40%, NO MEETING. */
export function flagWord(v) {
  const m = v.minutes;
  switch (v.code) {
    case "no_meeting": return "NO MEETING";
    case "late_start": return m === null || m === undefined ? "LATE" : `LATE ${m}m`;
    case "early_end": return m === null || m === undefined ? "EARLY" : `EARLY ${m}m`;
    case "short_together":
      if (v.pct !== null && v.pct !== undefined) return `2+ ${v.pct}%`;
      return m === null || m === undefined ? "2+ SHORT" : `2+ ${m}m`;
    default: return varianceLabel(v.code).toUpperCase();
  }
}

/** Every flag on a session, compact: "LATE 7m · 2+ 40%"; "" for none. */
export function flagWords(s) {
  return variancesOf(s).map(flagWord).join(" · ");
}

/** The server's full sentences, for the tooltip and the drawer. */
export function varianceTexts(s) {
  return variancesOf(s).map(v => v.text || varianceLabel(v.code));
}

/**
 * What the drawer says when a session has no flags, so that "nothing to
 * flag" and "nothing to go on" never read alike.
 */
export function noFlagsText(s) {
  if (!s) return "—";
  if (s.state === "scheduled" || s.state === "waiting") return "not checked yet";
  if (!isChecked(s)) return "no Zoom data";
  if (!Array.isArray(s.variances)) return "not reported by this server";
  return "none";
}

/** The end against the schedule, from the server's `end_early_min`. */
export function endDeltaText(s) {
  const m = s ? s.end_early_min : null;
  if (m === null || m === undefined) return "—";
  if (variancesOf(s).some(v => v.code === "early_end")) return `${m} min early`;
  if (m > 0) return `on time (−${m} min)`;
  if (m < 0) return `ran ${-m} min over`;
  return "on time";
}

/** Time with two or more people in the meeting: "12 of 30 min (40%)". */
export function togetherText(s) {
  if (!s || s.together_min === null || s.together_min === undefined) return "—";
  const of = s.scheduled_min === null || s.scheduled_min === undefined
    ? " min" : ` of ${s.scheduled_min} min`;
  const pct = s.together_pct === null || s.together_pct === undefined
    ? "" : ` (${s.together_pct}%)`;
  return `${s.together_min}${of}${pct}`;
}

/** The thresholds, from monitor.status(): "late > 5 min · together < 75%". */
export function thresholdText(monitor) {
  if (!monitor) return "";
  const has = v => v !== null && v !== undefined;
  const parts = [];
  if (has(monitor.late_start_grace_min)) parts.push(`late > ${monitor.late_start_grace_min} min`);
  if (has(monitor.early_end_grace_min)) parts.push(`early > ${monitor.early_end_grace_min} min`);
  if (has(monitor.min_together_pct)) {
    parts.push(monitor.min_together_pct === 0
      ? "time-together check off" : `together < ${monitor.min_together_pct}%`);
  }
  return parts.join(" · ");
}

/**
 * A week's variances at a glance: counts per code, how many sessions were
 * flagged, and how many could be checked at all — the number the panel
 * must say before it says anything else. `serverCodes` is the list
 * payload's own `variances` (the codes the server knows): its presence is
 * what says the server reports variances, even for a week of no sessions.
 */
export function varianceSummary(sessions, serverCodes) {
  const list = sessions || [];
  const counts = Object.fromEntries(VARIANCE_CODES.map(c => [c, 0]));
  let flagged = 0, checked = 0, upcoming = 0, noData = 0;
  for (const s of list) {
    const vs = variancesOf(s);
    if (vs.length) flagged++;
    vs.forEach(v => { counts[v.code] = (counts[v.code] || 0) + 1; });
    if (isChecked(s)) checked++;
    else if (s.state === "scheduled" || s.state === "waiting") upcoming++;
    else noData++;
  }
  return {
    total: list.length, checked, upcoming, noData, flagged, counts,
    // Whether the server sends variances at all.
    reported: Array.isArray(serverCodes)
      || list.some(s => Array.isArray(s && s.variances)),
  };
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : (many || one + "s")}`;

/**
 * The panel's first line. "Checked N of M" leads, and when nothing could be
 * checked it says so plainly: no Zoom data is not the same as no variances.
 */
export function coverageText(summary) {
  const sm = summary;
  if (!sm || !sm.total) return "No tutoring sessions imported for this week.";
  if (!sm.checked) {
    if (sm.noData) {
      return "No Zoom data yet — none of this week's "
        + `${plural(sm.total, "session")} could be checked against Zoom, so `
        + "there is nothing to compare with the schedule. That is not the "
        + "same as no variances.";
    }
    return "Nothing to check yet — none of this week's sessions has started.";
  }
  const rest = [];
  if (sm.noData) rest.push(`${sm.noData} with no Zoom data`);
  if (sm.upcoming) rest.push(`${sm.upcoming} not started yet`);
  let text = `Checked ${sm.checked} of ${plural(sm.total, "session")}`
    + (rest.length ? ` — ${rest.join(", ")}` : "") + ".";
  if (!sm.reported) {
    text += " This server does not report variances yet, so none are shown.";
  } else if (!sm.flagged) {
    text += ` No variances in the ${plural(sm.checked, "checked session")}.`;
  } else {
    text += ` ${plural(sm.flagged, "session")} flagged.`;
  }
  return text;
}

const bySchedule = (a, b) => String(a.date).localeCompare(String(b.date))
  || String(a.start_time).localeCompare(String(b.start_time))
  || sessionTitle(a).localeCompare(sessionTitle(b));

/** The flagged sessions (any flag, or one of `codes`), in schedule order. */
export function flaggedSessions(sessions, codes) {
  return (sessions || []).filter(s => isFlagged(s, codes)).sort(bySchedule);
}

/**
 * The by-tutor rollup: sessions, checked, flagged and a count per code for
 * each tutor, most-flagged first. `first` is where a click lands — the
 * tutor's first flagged session, or their first session when none is.
 */
export function tutorRollup(sessions) {
  const by = new Map();
  for (const s of [...(sessions || [])].sort(bySchedule)) {
    const who = tutorIdentity(s);
    let row = by.get(who.key);
    if (!row) {
      row = {key: who.key, name: who.name, email: who.email, sessions: 0,
             checked: 0, flagged: 0,
             counts: Object.fromEntries(VARIANCE_CODES.map(c => [c, 0])),
             first: null, firstFlagged: null};
      by.set(who.key, row);
    }
    // The email is the identity; a name typed once is still a name.
    if (row.name === row.email && who.name !== who.email) row.name = who.name;
    row.sessions++;
    if (isChecked(s)) row.checked++;
    const vs = variancesOf(s);
    if (vs.length) {
      row.flagged++;
      vs.forEach(v => { row.counts[v.code] = (row.counts[v.code] || 0) + 1; });
      if (!row.firstFlagged) row.firstFlagged = {id: s.id, date: s.date};
    }
    if (!row.first) row.first = {id: s.id, date: s.date};
  }
  return [...by.values()]
    .map(r => ({...r, first: r.firstFlagged || r.first}))
    .sort((a, b) => b.flagged - a.flagged || compareTutors(a, b));
}

export function weekLabel(weekStart) {
  return `Week of ${prettyDate(weekStart)}`;
}

const RULE_NOTE = {
  am_rule: "AM (7–11 rule)",
  pm_rule: "PM (12, 1–6 rule)",
  explicit: "am/pm as written",
  "24h": "24-hour",
};

/** How a dry-run session's AM/PM was decided, for eyeballing. */
export function ruleNote(rule) {
  return RULE_NOTE[rule] || "";
}

/**
 * The lines above the dry-run table: what a commit would do, week by week.
 * A week's "kept" sessions keep everything already observed about them.
 */
export function previewSummary(result) {
  if (!result) return [];
  if (!result.valid) {
    const n = (result.errors || []).length;
    return [`${n} error${n === 1 ? "" : "s"} — nothing can be imported until `
      + "the file is fixed."];
  }
  const lines = [`${result.sessions.length} session`
    + `${result.sessions.length === 1 ? "" : "s"} in ${result.weeks.length} `
    + `week${result.weeks.length === 1 ? "" : "s"}.`];
  for (const w of result.weeks) {
    lines.push(`${weekLabel(w.week_start)}: ${w.added} new, ${w.kept} kept `
      + `(observations preserved), ${w.removed} removed.`);
  }
  return lines;
}

// -- gates (name the target and what happens to it) ------------------------

/** Commit replaces whole weeks; say which, and what is lost. */
export function commitImportGate(result) {
  const weeks = (result && result.weeks) || [];
  const removed = weeks.reduce((n, w) => n + (w.removed || 0), 0);
  return {
    action: `Import ${(result && result.sessions || []).length} tutoring `
      + `session(s), replacing ${weeks.length} week(s): `
      + weeks.map(w => w.week_start).join(", ") + "?",
    effects: [
      removed
        ? `${removed} existing session(s) not in this file are deleted, `
          + "with what was observed about them."
        : "",
      "Sessions that match an existing one keep their observations.",
    ],
  };
}

export function removeWeekGate(week) {
  return {
    action: `Remove the tutoring week of ${week.week_start}?`,
    effects: [
      `${week.sessions} session(s) and everything observed about them are `
        + "deleted.",
      "Re-importing the file brings the schedule back, not the observations.",
    ],
  };
}
