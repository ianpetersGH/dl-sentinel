// The Tutoring tab: the calendar and its drawer, the week's sessions,
// the variances panel, and the schedule import.
import { FreshnessTracker, authFetch, describeFailure } from "../api.js";
import { DAY_FULL, asDate, nowInZone, prettyDate } from "../dates.js";
import { column, gutter, lanes, placeBlock, placeInLane, placeable } from "../calendar.js";
import { el, cell, actionButton } from "../dom.js";
import { confirmAction } from "../gate.js";
import { NO_TUTOR, TUTORING_STATES, VARIANCE_CODES, actualText,
         commitImportGate, coverageText, delayText, districtIdentity,
         endDeltaText, flagWord, flagWords, flaggedSessions, isFlagged,
         meetingIdText, noFlagsText, participantsText, previewSummary,
         removeWeekGate, ruleNote, sessionTitle, stateBadge, thresholdText,
         togetherText, tutorIdentity, tutorRollup, varianceLabel,
         varianceSummary, varianceTexts, variancesOf, weekLabel,
         zoomBanner } from "../tutoring.js";
import { blockText, calendarRows, daySessions, fitWindow,
         flaggedCount, formatHash, minToHHMM, parseHash,
         ranSpan, segmentTimeline, sessionCount, stepDate,
         districtColumns, tutorColumns, tzLabel, weekDays, whenLabel,
         zoneOffsetMin } from "../tutoring_calendar.js";

const freshness = new FreshnessTracker(true);

const REFRESH_MS = 30000;

// What the calendar is showing — written to the URL hash on every render.
const cal = {
  view: "day",
  date: null,           // YYYY-MM-DD; null until the server says what today is
  flagged: false,       // "Flagged only": dim the rest
  variance: [],         // the Variances panel's chosen codes ([] = any)
};
let selectedId = null;  // the drawer's session; survives every re-render
let resetScroll = false;
let data = null;        // the last /api/tutoring/sessions payload
let rows = [];          // its sessions, with start_min / end_min
let offsetMin = null;   // the configured zone's UTC offset (zoneOffsetMin)
let timer = null;
let loadSeq = 0;
let pendingImport = null;     // {file, result} from the last valid preview
let canDelete = false;

function badgeNode(state) {
  const b = stateBadge(state);
  const node = el("span", b.label, "badge");
  node.style.color = b.color;
  return node;
}

function paintBanner(monitor) {
  const box = document.getElementById("zoom-banner");
  const banner = zoomBanner(monitor);
  box.hidden = !banner;
  if (!banner) return;
  box.textContent = banner.text;
  box.className = "banner" + (banner.level === "down" ? " down" : "");
}

function flagChip(v) {
  const chip = el("span", flagWord(v), "flag-chip");
  chip.title = v.text || varianceLabel(v.code);
  return chip;
}

// -- the configured zone's clock -----------------------------------------
// "Today" is the server's (the payload's `today`), never the browser's. The
// payload names no zone, so "now" is the browser clock moved by the zone's
// offset, which the sessions' own UTC instants give (zoneOffsetMin).

function browserOffset() {
  return -new Date().getTimezoneOffset();
}

function zoneNow() {
  return nowInZone(offsetMin ?? browserOffset(), Date.now());
}

function cornerLabel() {
  let abbrev = "";
  try {
    abbrev = new Intl.DateTimeFormat("en-US", {timeZoneName: "short"})
      .formatToParts(new Date())
      .filter(p => p.type === "timeZoneName").map(p => p.value)[0] || "";
  } catch (e) { abbrev = ""; }
  return tzLabel(offsetMin, browserOffset(), abbrev);
}

function weekHasToday() {
  return Boolean(data) && data.from <= data.today && data.today <= data.to;
}

// -- calendar ------------------------------------------------------------
// The geometry is calendar.js's, shared with the Schedule tab.

// The configured zone's minute of the day for the now-line, on today only.
const nowLine = showNow => (showNow ? zoneNow().min : null);

function block(s, win, lane, textOptions) {
  const t = blockText(s, textOptions);
  const state = TUTORING_STATES.includes(s.state) ? s.state : "unknown";
  const b = el("button", null, "cal-blk s-" + state);
  b.type = "button";
  b.dataset.id = s.id;
  placeBlock(b, s, win);
  if (s.id === selectedId) b.classList.add("sel");
  if (cal.flagged && !isFlagged(s, cal.variance)) b.classList.add("dim");
  placeInLane(b, lane);

  // Course first: it is what an operator scans for. Then the time, the
  // state word and the flags — which shrink away in that order, except
  // the state word, which never does.
  const name = el("div", null, "cal-blk-name");
  if (t.flagged) name.appendChild(el("span", "⚠ ", "warn"));
  name.appendChild(document.createTextNode(t.course));
  b.appendChild(name);
  b.appendChild(el("div", t.time, "cal-blk-time"));
  b.appendChild(el("div", t.state, "cal-blk-state"));
  if (t.flags) b.appendChild(el("div", t.flags, "cal-blk-flags"));

  const track = el("span", null, "cal-ran");
  track.setAttribute("aria-hidden", "true");
  const span = ranSpan(s, Date.now());
  if (span) {
    const fill = el("span", null, "cal-ran-fill");
    fill.style.top = span.top * 100 + "%";
    fill.style.height = span.height * 100 + "%";
    track.appendChild(fill);
  }
  b.appendChild(track);

  b.title = t.title;
  b.setAttribute("aria-label", t.aria);
  b.addEventListener("click", () => openDrawer(s.id));
  return b;
}

function head(className, name, sub, chips, title) {
  const h = el("div", null, "cal-head" + (className ? " " + className : ""));
  const top = el("div", null, "cal-head-top");
  const n = el("div", name, "cal-head-name");
  n.title = title || name;
  top.appendChild(n);
  h.appendChild(top);
  if (sub) h.appendChild(sub);
  const wrap = el("div", null, "cal-chips");
  chips.forEach(c => wrap.appendChild(c));
  h.appendChild(wrap);
  return h;
}

function chip(text, warn, title) {
  const c = el("span", text, "cal-chip" + (warn ? " warn" : ""));
  if (title) c.title = title;
  return c;
}

function renderDay(grid, list, win, isToday) {
  grid.style.gridTemplateColumns = `58px repeat(${list.length}, minmax(110px, 1fr))`;
  grid.appendChild(el("div", cornerLabel(), "cal-corner"));
  list.forEach(s => {
    const tutor = el("div", s.tutor_name || NO_TUTOR, "cal-head-sub");
    tutor.title = s.tutor_email || "";
    grid.appendChild(head("", sessionTitle(s), tutor,
      [chip(meetingIdText(s.meeting_id), false, "Zoom meeting ID")]));
  });
  grid.appendChild(gutter(win, nowLine(isToday)));
  list.forEach(s => {
    const col = column(win, nowLine(isToday));
    col.appendChild(block(s, win, null));
    grid.appendChild(col);
  });
}

function renderWeek(grid, list, win, days, today) {
  // One column per weekday; Saturday and Sunday only when the week has
  // sessions on them (tutoring_calendar.js weekDays).
  grid.style.gridTemplateColumns = `58px repeat(${days.length}, minmax(190px, 1fr))`;
  grid.appendChild(el("div", cornerLabel(), "cal-corner"));
  days.forEach(d => {
    const dayList = list.filter(o => o.date === d);
    const tutors = new Set(dayList.map(o => tutorIdentity(o).key)).size;
    const flagged = flaggedCount(dayList);
    const chips = [chip(sessionCount(dayList.length)),
                   chip(`${tutors} tutor${tutors === 1 ? "" : "s"}`)];
    if (flagged) chips.push(chip(`${flagged} flagged`, true));
    const sub = el("div", d.slice(5), "cal-head-sub");
    grid.appendChild(head(flagged ? "is-flagged" : "",
                          DAY_FULL[asDate(d).getDay()], sub, chips));
  });
  grid.appendChild(gutter(win, nowLine(days.includes(today))));
  days.forEach(d => {
    const dayList = list.filter(o => o.date === d);
    const laneOf = lanes(dayList, o => o.id);
    const col = column(win, nowLine(d === today));
    dayList.forEach(o => col.appendChild(block(o, win, laneOf(o))));
    grid.appendChild(col);
  });
}

function renderTutors(grid, list, win, isToday) {
  // The selected date, one column per tutor: "who is teaching at 4:00",
  // and a tutor's overlapping sessions side by side in their column.
  const cols = tutorColumns(list);
  grid.style.gridTemplateColumns = `58px repeat(${cols.length}, minmax(150px, 1fr))`;
  grid.appendChild(el("div", cornerLabel(), "cal-corner"));
  cols.forEach(c => {
    const flagged = flaggedCount(c.sessions);
    const sub = el("div", c.email || " ", "cal-head-sub");
    const chips = [chip(sessionCount(c.sessions.length))];
    if (flagged) chips.push(chip(`${flagged} flagged`, true));
    const h = head(flagged ? "is-flagged" : "", c.name, sub, chips);
    h.dataset.tutor = c.key;
    grid.appendChild(h);
  });
  grid.appendChild(gutter(win, nowLine(isToday)));
  cols.forEach(c => {
    const laneOf = lanes(c.sessions, o => o.id);
    const col = column(win, nowLine(isToday));
    c.sessions.forEach(o => col.appendChild(block(o, win, laneOf(o))));
    grid.appendChild(col);
  });
}

function renderDistricts(grid, list, win, isToday) {
  // The selected date, one column per student district: the Tutors view
  // with the columns made districts. A block names its course only, since
  // the column already says the district.
  const cols = districtColumns(list);
  grid.style.gridTemplateColumns = `58px repeat(${cols.length}, minmax(150px, 1fr))`;
  grid.appendChild(el("div", cornerLabel(), "cal-corner"));
  cols.forEach(c => {
    const flagged = flaggedCount(c.sessions);
    const sub = el("div", `${c.tutors} tutor${c.tutors === 1 ? "" : "s"}`, "cal-head-sub");
    const chips = [chip(sessionCount(c.sessions.length))];
    if (flagged) chips.push(chip(`${flagged} flagged`, true));
    const h = head(flagged ? "is-flagged" : "", c.name, sub, chips);
    h.dataset.district = c.key;
    grid.appendChild(h);
  });
  grid.appendChild(gutter(win, nowLine(isToday)));
  cols.forEach(c => {
    const laneOf = lanes(c.sessions, o => o.id);
    const col = column(win, nowLine(isToday));
    c.sessions.forEach(o => col.appendChild(
      block(o, win, laneOf(o), {withDistrict: false})));
    grid.appendChild(col);
  });
}

function renderCalendar() {
  const grid = document.getElementById("cal-grid");
  const empty = document.getElementById("cal-empty");
  const wrap = document.getElementById("cal-wrap");
  // A refresh rebuilds every column; put the sideways scroll and the page's
  // own scroll back afterwards. A new view or date is a new question and
  // starts from the left.
  const scrollLeft = resetScroll ? 0 : wrap.scrollLeft;
  const pageY = window.scrollY;
  resetScroll = false;
  grid.replaceChildren();
  if (!data || !cal.date) return;

  const days = weekDays(cal.date, rows);
  const inRange = cal.view === "week" ? rows : rows.filter(o => o.date === cal.date);
  const list = cal.view === "week"
    ? inRange.filter(placeable).sort((a, b) => a.start_min - b.start_min)
    : daySessions(rows, cal.date);
  const unplaced = inRange.length - list.length;
  const win = fitWindow(list);
  const today = data.today;
  const isToday = cal.date === today;

  if (!list.length) {
    wrap.hidden = true;
    empty.hidden = false;
    empty.textContent = cal.view === "week"
      ? "No tutoring sessions imported for this week."
      : `No tutoring sessions imported for ${prettyDate(cal.date)}.`;
  } else {
    wrap.hidden = false;
    empty.hidden = true;
    if (cal.view === "week") renderWeek(grid, list, win, days, today);
    else if (cal.view === "tutors") renderTutors(grid, list, win, isToday);
    else if (cal.view === "districts") renderDistricts(grid, list, win, isToday);
    else renderDay(grid, list, win, isToday);
    wrap.scrollLeft = scrollLeft;
  }
  window.scrollTo(window.scrollX, pageY);

  document.getElementById("cal-when").textContent = whenLabel(cal.view, cal.date, days);
  const parts = [];
  if (cal.view === "tutors") {
    const n = new Set(list.map(o => tutorIdentity(o).key)).size;
    parts.push(`${n} tutor${n === 1 ? "" : "s"}`);
  } else if (cal.view === "districts") {
    const n = new Set(list.map(o => districtIdentity(o).key)).size;
    parts.push(`${n} district${n === 1 ? "" : "s"}`);
  }
  parts.push(sessionCount(list.length));
  const flagged = flaggedCount(list);
  if (flagged) parts.push(`${flagged} flagged`);
  if (unplaced) parts.push(`${unplaced} without a usable time`);
  document.getElementById("cal-count").textContent = parts.join(" · ");
}

function revealBlock(id) {
  const wrap = document.getElementById("cal-wrap");
  const b = wrap.querySelector(`.cal-blk[data-id="${Number(id)}"]`);
  if (!b) return;
  wrap.scrollLeft = Math.max(0, b.parentElement.offsetLeft - 68);
  b.scrollIntoView({block: "nearest"});
}

function revealTutor(key) {
  const wrap = document.getElementById("cal-wrap");
  const h = [...wrap.querySelectorAll(".cal-head")].find(n => n.dataset.tutor === key);
  if (h) wrap.scrollLeft = Math.max(0, h.offsetLeft - 68);
}

function paintLegend() {
  const box = document.getElementById("cal-legend");
  box.replaceChildren();
  TUTORING_STATES.forEach(state => {
    const item = el("span");
    item.appendChild(el("i", null, "cal-swatch s-" + state));
    item.appendChild(document.createTextNode(stateBadge(state).label.toLowerCase()));
    box.appendChild(item);
  });
  const ran = el("span");
  ran.title = "The bar down a session's right edge fills where the Zoom meeting was running.";
  ran.appendChild(el("i", null, "cal-swatch ran"));
  ran.appendChild(document.createTextNode("meeting ran"));
  box.appendChild(ran);
  const flag = el("span");
  flag.appendChild(el("span", "⚠", "warn"));
  flag.appendChild(document.createTextNode("variance"));
  box.appendChild(flag);
}

// -- detail drawer ----------------------------------------------------------

function findRow(id) {
  return rows.find(o => o.id === id) || null;
}

function paintDrawer(s) {
  document.getElementById("cal-d-name").textContent = sessionTitle(s);
  const body = document.getElementById("cal-d-body");
  const nodes = [];
  const texts = varianceTexts(s);
  if (texts.length) {
    const box = el("div", null, "cal-drawer-warn");
    texts.forEach(t => box.appendChild(el("div", "⚠ " + t)));
    nodes.push(box);
  }
  const dl = el("dl");
  const row = (k, v, color) => {
    dl.appendChild(el("dt", k));
    const d = el("dd", v);
    if (color) d.style.color = color;
    dl.appendChild(d);
  };
  const badge = stateBadge(s.state);
  row("Status", badge.label + (s.state_detail ? ` — ${s.state_detail}` : ""), badge.color);
  if (!texts.length) row("Variances", noFlagsText(s), "var(--paused)");
  const length = s.scheduled_min ?? (s.end_min - s.start_min);
  row("Scheduled", `${prettyDate(s.date)}, ${s.start_time}–${s.end_time}`
      + (Number.isFinite(length) ? ` (${length} min)` : ""));
  row("Ran", actualText(s));
  row("Start", delayText(s));
  row("End", endDeltaText(s));
  row("Together", togetherText(s));
  row("People", participantsText(s));
  row("Tutor", s.tutor_name || NO_TUTOR);
  if (s.tutor_email) row("Email", s.tutor_email);
  row("Meeting", meetingIdText(s.meeting_id));
  nodes.push(dl);
  body.replaceChildren(...nodes);
}

function paintSegments(s, segments) {
  const box = document.getElementById("cal-d-segs");
  // A refresh repaints this every 30 s; an expanded list stays expanded.
  const listOpen = Boolean(box.querySelector("details[open]"));
  const nodes = [el("h4", "Joins and leaves (anonymous)")];
  if (segments === null) {
    nodes.push(el("div", "Could not load the joins and leaves.", "cal-drawer-note"));
    box.replaceChildren(...nodes);
    return;
  }
  if (!segments.length) {
    const why = s.state === "scheduled" || s.state === "waiting" ? "Nothing yet."
      : s.state === "unknown" ? "No Zoom data for this session."
      : "No one was seen in the meeting during the session.";
    nodes.push(el("div", why, "cal-drawer-note"));
    box.replaceChildren(...nodes);
    return;
  }
  const tl = segmentTimeline(s, segments, Date.now());
  if (tl) {
    const lane = el("div", null, "tl");
    const sched = el("div", null, "tl-sched");
    sched.style.left = tl.scheduled.left + "%";
    sched.style.width = tl.scheduled.width + "%";
    sched.title = `Scheduled ${s.start_time}–${s.end_time}`;
    lane.appendChild(sched);
    const ranRow = el("div", null, "tl-row ran");
    if (tl.ran) {
      const bar = el("span", null, "tl-bar");
      bar.style.left = tl.ran.left + "%";
      bar.style.width = tl.ran.width + "%";
      bar.title = "Meeting running: " + actualText(s);
      ranRow.appendChild(bar);
    }
    lane.appendChild(ranRow);
    tl.bars.forEach(b => {
      const r = el("div", null, "tl-row");
      const bar = el("span", null, "tl-bar" + (b.open ? " open" : ""));
      bar.style.left = b.left + "%";
      bar.style.width = b.width + "%";
      bar.title = b.label;
      r.appendChild(bar);
      lane.appendChild(r);
    });
    nodes.push(lane);
    const axis = el("div", null, "tl-axis");
    axis.appendChild(el("span", minToHHMM(tl.from)));
    axis.appendChild(el("span", `scheduled ${s.start_time}–${s.end_time} shaded`));
    axis.appendChild(el("span", minToHHMM(tl.to)));
    nodes.push(axis);
  }
  nodes.push(el("div", `${segments.length} join${segments.length === 1 ? "" : "s"} — `
    + "the top bar is the meeting, each row below one join.", "cal-drawer-note"));
  const details = el("details");
  details.open = listOpen;
  details.appendChild(el("summary", "As a list", "cal-drawer-note"));
  const table = el("table");
  const hr = el("tr");
  ["Joined", "Left"].forEach(h => hr.appendChild(el("th", h)));
  table.appendChild(hr);
  segments.forEach(seg => {
    const tr = el("tr");
    tr.appendChild(el("td", seg.joined || "?"));
    tr.appendChild(el("td", seg.left || (s.state === "live" ? "still in" : "—")));
    table.appendChild(tr);
  });
  details.appendChild(table);
  nodes.push(details);
  box.replaceChildren(...nodes);
}

async function loadSegments(id) {
  let detail = null;
  try {
    const r = await authFetch("/api/tutoring/sessions/" + id);
    if (r.ok) detail = await r.json();
  } catch (e) { detail = null; }
  if (selectedId !== id) return;              // the drawer moved on
  const s = findRow(id);
  if (!s) return;
  paintSegments(s, detail && Array.isArray(detail.segments) ? detail.segments : null);
}

function drawerOpen() {
  return document.getElementById("cal-drawer").classList.contains("open");
}

function openDrawer(id) {
  const s = findRow(id);
  if (!s) return;
  const changed = selectedId !== id || !drawerOpen();
  selectedId = id;
  renderCalendar();
  paintDrawer(s);
  if (changed) {
    document.getElementById("cal-d-segs").replaceChildren(
      el("div", "Loading the joins and leaves…", "cal-drawer-note"));
  }
  document.getElementById("cal-drawer").classList.add("open");
  loadSegments(id);
}

// On a refresh: repaint from the new data, keep the old timeline up until
// the new one arrives. A session no longer in the loaded week keeps the
// drawer as it was, as the schedule's does.
function refreshDrawer() {
  if (!drawerOpen() || selectedId === null) return;
  const s = findRow(selectedId);
  if (!s) return;
  paintDrawer(s);
  loadSegments(selectedId);
}

function closeDrawer() {
  if (!drawerOpen() && selectedId === null) return;
  document.getElementById("cal-drawer").classList.remove("open");
  selectedId = null;
  renderCalendar();
}

// -- the week's table ---------------------------------------------------------

function renderTable() {
  document.getElementById("week-label").textContent = data ? weekLabel(data.week_start) : "";
  const body = document.getElementById("week-rows");
  body.replaceChildren();
  const sessions = data ? data.sessions : [];
  if (!sessions.length) {
    const tr = document.createElement("tr");
    const td = cell(tr, "No tutoring sessions imported for this week.");
    td.colSpan = 10; td.className = "empty";
    body.appendChild(tr);
  }
  for (const s of sessions) {
    const tr = document.createElement("tr");
    cell(tr, `${s.day.slice(0, 3)} ${s.date}`);
    cell(tr, `${s.start_time}–${s.end_time}`);
    cell(tr, sessionTitle(s));
    cell(tr, s.tutor_name).title = s.tutor_email || "";
    cell(tr, meetingIdText(s.meeting_id));
    const st = cell(tr, "");
    st.appendChild(badgeNode(s.state));
    if (s.state_detail) st.title = s.state_detail;
    cell(tr, actualText(s));
    cell(tr, delayText(s));
    cell(tr, participantsText(s));
    const flags = cell(tr, flagWords(s));
    flags.className = "flag-words";
    flags.title = varianceTexts(s).join("\n");
    body.appendChild(tr);
  }
}

// -- variances -----------------------------------------------------------------

function clickableRow(tr, action, label) {
  tr.className = "clickable";
  tr.tabIndex = 0;
  tr.title = label;
  tr.addEventListener("click", action);
  tr.addEventListener("keydown", e => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); action(); }
  });
}

function toggleVariance(code) {
  cal.variance = cal.variance.includes(code)
    ? cal.variance.filter(c => c !== code)
    : VARIANCE_CODES.filter(c => c === code || cal.variance.includes(c));
  syncControls();
  renderVariances();
  renderCalendar();
  writeHash();
}

function renderVariances() {
  const sessions = data ? data.sessions : [];
  const sm = varianceSummary(sessions, data ? data.variances : undefined);
  document.getElementById("var-sub").textContent = [
    "schedule vs Zoom" + (data ? `, week of ${data.week_start}` : ""),
    thresholdText(data && data.monitor),
  ].filter(Boolean).join(" · ");
  const coverage = document.getElementById("var-coverage");
  coverage.textContent = coverageText(sm);
  // No Zoom data, or a server that does not report variances, must not
  // look like a clean week.
  coverage.classList.toggle("nodata",
    (!sm.checked && sm.noData > 0) || (sm.checked > 0 && !sm.reported));
  const detail = document.getElementById("var-detail");
  detail.hidden = !(sm.checked && sm.reported);
  if (detail.hidden) return;

  const chips = document.getElementById("var-chips");
  chips.replaceChildren();
  VARIANCE_CODES.forEach(code => {
    const n = sm.counts[code] || 0;
    const b = actionButton(`${varianceLabel(code)} ${n}`,
                           "var-chip" + (n ? "" : " zero"), () => toggleVariance(code));
    b.type = "button";
    b.setAttribute("aria-pressed", String(cal.variance.includes(code)));
    b.title = cal.variance.includes(code) ? "Showing only these — click to clear"
                                          : "Show only sessions with this flag";
    chips.appendChild(b);
  });

  const body = document.getElementById("var-rows");
  body.replaceChildren();
  const flagged = flaggedSessions(sessions, cal.variance);
  if (!flagged.length) {
    const tr = document.createElement("tr");
    const td = cell(tr, cal.variance.length
      ? "No sessions this week with the chosen flags."
      : "No variances this week.");
    td.colSpan = 7; td.className = "empty";
    body.appendChild(tr);
  }
  for (const s of flagged) {
    const tr = document.createElement("tr");
    cell(tr, `${s.day.slice(0, 3)} ${s.date}`);
    cell(tr, `${s.start_time}–${s.end_time}`);
    cell(tr, sessionTitle(s));
    cell(tr, s.tutor_name || NO_TUTOR).title = s.tutor_email || "";
    const f = cell(tr, "");
    variancesOf(s).forEach(v => f.appendChild(flagChip(v)));
    cell(tr, actualText(s));
    cell(tr, togetherText(s));
    clickableRow(tr, () => focusSession(s), "Show this session on the calendar");
    body.appendChild(tr);
  }

  const headRow = document.getElementById("var-tutor-head");
  headRow.replaceChildren();
  ["Tutor", "Checked", "Flagged", ...VARIANCE_CODES.map(varianceLabel)]
    .forEach(h => headRow.appendChild(el("th", h)));
  const tbody = document.getElementById("var-tutor-rows");
  tbody.replaceChildren();
  for (const t of tutorRollup(sessions)) {
    const tr = document.createElement("tr");
    cell(tr, t.name).title = t.email || "";
    cell(tr, `${t.checked} of ${t.sessions}`);
    const fl = cell(tr, String(t.flagged));
    if (t.flagged) fl.className = "warn";
    VARIANCE_CODES.forEach(code => {
      const n = t.counts[code] || 0;
      const c = cell(tr, n ? String(n) : "·");
      c.className = n ? "warn" : "muted";
    });
    clickableRow(tr, () => focusTutor(t), "Show this tutor's day on the calendar");
    tbody.appendChild(tr);
  }
}

function showCalendar() {
  document.getElementById("cal-panel").scrollIntoView({behavior: "smooth", block: "start"});
}

// A flagged session: its day, in the Day view, with the drawer open.
async function focusSession(s) {
  cal.view = "day";
  cal.date = s.date;
  selectedId = s.id;
  resetScroll = true;
  syncControls();
  showCalendar();
  await load();
  openDrawer(s.id);
  revealBlock(s.id);
}

// A tutor: the Tutors view on the day of their first flagged session.
async function focusTutor(t) {
  cal.view = "tutors";
  cal.date = t.first.date;
  resetScroll = true;
  syncControls();
  showCalendar();
  await load();
  revealTutor(t.key);
}

// -- loading -----------------------------------------------------------------

function renderAll() {
  renderCalendar();
  renderTable();
  renderVariances();
  writeHash();
}

// One request per load: the whole week of the selected date. The first
// load sends no week, so the server picks this week, and the selected date
// becomes the server's today.
async function load() {
  const mine = ++loadSeq;
  let payload;
  try {
    const r = await authFetch("/api/tutoring/sessions" + (cal.date ? "?week=" + cal.date : ""));
    if (!r.ok) throw new Error("HTTP " + r.status);
    payload = await r.json();
  } catch (e) {
    if (mine === loadSeq) {
      freshness.markDead(e.message || "fetch failed");
      // Keep trying, so a restart of the service heals the page.
      if (!timer) timer = setInterval(poll, REFRESH_MS);
    }
    return false;
  }
  if (mine !== loadSeq) return false;         // a newer request superseded it
  data = payload;
  rows = calendarRows(payload.sessions);
  offsetMin = zoneOffsetMin(payload.sessions, payload.today) ?? offsetMin;
  if (!cal.date) cal.date = payload.today;
  syncControls();
  paintBanner(payload.monitor);
  renderAll();
  // A week that is over or not begun is a snapshot, like a report: it is
  // not polled, so it must not turn stale on age alone.
  freshness.liveData = weekHasToday();
  freshness.markFresh(payload.generated_at);
  retime();
  refreshDrawer();
  return true;
}

async function loadWeeks() {
  try {
    const r = await authFetch("/api/tutoring/weeks");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const body = await r.json();
    paintWeeks(body.weeks);
  } catch (e) {
    freshness.markDead(e.message || "fetch failed");
  }
}

function paintWeeks(weeks) {
  const body = document.getElementById("weeks-rows");
  body.replaceChildren();
  if (!weeks.length) {
    const tr = document.createElement("tr");
    const td = cell(tr, "Nothing imported yet.");
    td.colSpan = 4; td.className = "empty";
    body.appendChild(tr);
  }
  for (const w of weeks) {
    const tr = document.createElement("tr");
    cell(tr, w.week_start);
    cell(tr, String(w.sessions));
    cell(tr, w.imported_at ? w.imported_at.replace("T", " ").slice(0, 16) : "—");
    const actions = cell(tr, "");
    actions.appendChild(actionButton("View", null, () => viewWeek(w.week_start)));
    if (canDelete) actions.appendChild(actionButton("Remove", null, () => removeWeek(w)));
    body.appendChild(tr);
  }
}

function viewWeek(weekStart) {
  cal.view = "week";
  cal.date = weekStart;
  resetScroll = true;
  syncControls();
  showCalendar();
  load();
}

async function poll() {
  await Promise.all([load(), loadWeeks()]);
}

// Poll only while the loaded week holds today and the tab is visible.
function retime() {
  if (timer) { clearInterval(timer); timer = null; }
  if (weekHasToday() && !document.hidden) timer = setInterval(poll, REFRESH_MS);
}

async function removeWeek(week) {
  if (!confirmAction(removeWeekGate(week))) return;
  const r = await authFetch("/api/tutoring/weeks/" + week.week_start, {method: "DELETE"});
  if (!r.ok) {
    alert(await describeFailure(r, "Remove failed (HTTP " + r.status + ")"));
    return;
  }
  await poll();
}

// -- URL hash and controls -------------------------------------------------------

function writeHash() {
  if (!cal.date) return;
  const h = formatHash(cal);
  if (location.hash !== h) history.replaceState(null, "", h);
}

function readHash() {
  const h = parseHash(location.hash);
  if (h.view) cal.view = h.view;
  if (h.date) cal.date = h.date;
  cal.flagged = h.flagged;
  cal.variance = h.variance;
}

function syncControls() {
  document.querySelectorAll("#cal-views button").forEach(b => {
    b.classList.toggle("on", b.dataset.view === cal.view);
    b.setAttribute("aria-pressed", String(b.dataset.view === cal.view));
  });
  document.getElementById("cal-date").value = cal.date || "";
  document.getElementById("cal-flagged").checked = cal.flagged;
  document.getElementById("cal-flagged-note").textContent = cal.variance.length
    ? "(" + cal.variance.map(varianceLabel).join(", ") + ")" : "";
}

function setView(next) {
  cal.view = next;
  resetScroll = true;
  syncControls();
  load();
}

function setDate(next) {
  cal.date = next;
  resetScroll = true;
  syncControls();
  load();
}

// -- import: preview, then commit -----------------------------------------

function issueList(items, kind) {
  const ul = el("ul", null, "issues " + kind);
  items.forEach(i => ul.appendChild(el("li", i.message)));
  return ul;
}

function paintPreview(result) {
  const box = document.getElementById("import-result");
  box.replaceChildren();
  previewSummary(result).forEach(line => box.appendChild(el("div", line)));
  if (result.errors && result.errors.length) box.appendChild(issueList(result.errors, "errors"));
  if (result.warnings && result.warnings.length) box.appendChild(issueList(result.warnings, "warnings"));
  if (!result.sessions || !result.sessions.length) return;
  const wrap = el("div", null, "table-wrap");
  const table = document.createElement("table");
  const headRow = document.createElement("tr");
  ["Row", "Date", "Day", "As written", "Resolved", "AM/PM", "Course", "District",
   "Tutor", "Meeting"]
    .forEach(h => headRow.appendChild(el("th", h)));
  table.appendChild(headRow);
  for (const s of result.sessions) {
    const tr = document.createElement("tr");
    cell(tr, String(s.row));
    cell(tr, s.date);
    cell(tr, s.day.slice(0, 3));
    cell(tr, s.source);
    cell(tr, `${s.start_time}–${s.end_time}`);
    cell(tr, ruleNote(s.rule));
    cell(tr, s.course);
    const district = cell(tr, s.district || "—");
    if (!s.district) district.className = "muted";
    cell(tr, s.tutor_name);
    cell(tr, meetingIdText(s.meeting_id));
    table.appendChild(tr);
  }
  wrap.appendChild(table);
  box.appendChild(wrap);
}

function chosenFile() {
  const input = document.getElementById("import-file");
  return input.files && input.files[0];
}

async function previewImport() {
  const file = chosenFile();
  const msg = document.getElementById("import-msg");
  const commit = document.getElementById("import-commit");
  pendingImport = null;
  commit.disabled = true;
  if (!file) { msg.textContent = "Choose a CSV file first."; return; }
  const form = new FormData();
  form.append("file", file);
  msg.textContent = "Checking…";
  const r = await authFetch("/api/tutoring/import/dry-run", {method: "POST", body: form});
  if (!r.ok) { msg.textContent = await describeFailure(r, "Preview failed (HTTP " + r.status + ")"); return; }
  const result = await r.json();
  paintPreview(result);
  if (result.valid) {
    pendingImport = {file, result};
    commit.disabled = false;
    msg.textContent = "Looks right? Commit to import.";
  } else {
    msg.textContent = "Fix the errors and preview again.";
  }
}

async function commitImport() {
  if (!pendingImport) return;
  if (!confirmAction(commitImportGate(pendingImport.result))) return;
  const form = new FormData();
  form.append("file", pendingImport.file);
  form.append("confirm_token", pendingImport.result.confirm_token);
  const msg = document.getElementById("import-msg");
  const r = await authFetch("/api/tutoring/import/commit", {method: "POST", body: form});
  if (!r.ok) { msg.textContent = await describeFailure(r, "Commit failed (HTTP " + r.status + ")"); return; }
  const done = await r.json();
  msg.textContent = `Imported ${done.sessions} session(s).`;
  pendingImport = null;
  document.getElementById("import-commit").disabled = true;
  document.getElementById("import-result").replaceChildren();
  // Stay on the week in view if the file replaced it; else go to the
  // file's first week.
  const weeks = done.weeks.map(w => w.week_start);
  if (weeks.length && !(data && weeks.includes(data.week_start))) {
    cal.date = weeks[0];
    resetScroll = true;
    syncControls();
  }
  await poll();
}

export function start(permissions = {}) {
  canDelete = permissions.canDelete === true;
  freshness.initAutoPaint();
  readHash();
  syncControls();
  paintLegend();
  document.querySelectorAll("#cal-views button").forEach(b => {
    b.addEventListener("click", () => setView(b.dataset.view));
  });
  document.getElementById("cal-prev").addEventListener("click", () => {
    if (cal.date) setDate(stepDate(cal.view, cal.date, -1));
  });
  document.getElementById("cal-next").addEventListener("click", () => {
    if (cal.date) setDate(stepDate(cal.view, cal.date, 1));
  });
  // No week: the server picks the current one and says what today is.
  document.getElementById("cal-today").addEventListener("click", () => setDate(null));
  document.getElementById("cal-date").addEventListener("change", e => {
    if (e.target.value) setDate(e.target.value);
  });
  document.getElementById("cal-flagged").addEventListener("change", e => {
    cal.flagged = e.target.checked;
    renderCalendar();
    writeHash();
  });
  document.getElementById("cal-d-close").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", e => {
    if (e.key === "Escape") closeDrawer();
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && weekHasToday()) poll();
    else retime();
  });
  window.addEventListener("hashchange", () => {
    readHash();
    resetScroll = true;
    syncControls();
    load();
  });
  document.getElementById("import-preview")?.addEventListener("click", previewImport);
  document.getElementById("import-commit")?.addEventListener("click", commitImport);
  document.getElementById("import-file")?.addEventListener("change", () => {
    pendingImport = null;
    document.getElementById("import-commit").disabled = true;
  });

  poll();
}
