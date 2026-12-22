// The Schedule tab's calendar: day, week and rooms views, and the detail
// drawer.
import { FreshnessTracker, STATUS_COLOR, LEG_COLOR, authFetch, describeFailure } from "../../api.js";
import { callTime, DAY_FULL, asDate, addDays, mondayOf, fmtMin, nowInZone, prettyDate, shortRoom } from "../../dates.js";
import { actionButton } from "../../dom.js";
import { withClosures, closureLabelsByDate, destinationInfo, whenText, connectionVisible } from "../../schedule.js";
import { clashes, column, gutter, lanes, placeBlock, placeInLane, placeable, windowFor } from "../../calendar.js";
import { confirmAction, restoreOccurrenceGate, endOccurrenceGate } from "../../gate.js";
import { seriesById, connShown, editSeries, copySeries } from "./classes.js";
import { externalRoomsById } from "./external_rooms.js";

// The page's "data as of" stamp; the calendar's poll is what keeps it fresh.
export const freshness = new FreshnessTracker(true);

// {device name: {href, ip}} — each room's codec web page, for the room
// chips and the drawer. Rooms missing from it are shown as plain text.
let codecLinks = {};
export function setCodecLinks(links) { codecLinks = links; }

// -- calendar view ----------------------------------------------------
//
// Time on the vertical axis, one vertical column per class, blocks sized to
// the period. The grid selects and inspects; it never edits. A block is an
// occurrence *of a series*, so dragging one would be ambiguous between "this
// Wednesday" and "every Wednesday until January" — and either reading
// silently rewrites a standing instruction that makes real codecs dial. New
// and Edit stay on the form below.
const STATE_LABEL = {
  pending: "scheduled", paused: "paused", starting: "starting", active: "on air", degraded: "degraded",
  completed: "completed", failed: "failed", missed: "missed",
  cancelled: "cancelled",
};
let view = "day";
let date = null;                      // 'YYYY-MM-DD', the selected day
let awaitingServerToday = false;      // bootstrap failed before learning the zone
let selectedId = null;
let occurrences = [];
let exceptions = {};
let closureLabels = {};     // {date: ["Valleyview closed (Snow day)"]}
let meta = {timezone: "UTC",
            view: {day_start_min: 420, day_end_min: 1020},
            display_names: {}};
let timer = null;
let loadSeq = 0;
let loading = false;
let loadController = null;
let drawerController = null;
let drawerSeq = 0;
let resetScroll = false;
const REQUEST_TIMEOUT_MS = 10000;

// Date helpers come from dates.js; do not shadow them with local copies.

// "Today" and "now" are wall-clock ideas in the zone class times are
// authored in, which is not necessarily the browser's (dates.js nowInZone).
const todayLocal = () => nowInZone(meta.timezone).date;
// The now-line's minute on the grid, on today only.
const nowLine = showNow => (showNow ? nowInZone(meta.timezone).min : null);

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;   // never innerHTML: names are operator input
  return n;
}

// -- data ------------------------------------------------------------
async function readJson(url, parentSignal) {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (parentSignal) {
    if (parentSignal.aborted) cancel();
    else parentSignal.addEventListener("abort", cancel, {once: true});
  }
  let timedOut = false;
  const timeout = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, REQUEST_TIMEOUT_MS);
  try {
    const r = await authFetch(url, {signal: controller.signal});
    if (!r.ok) throw new Error("HTTP " + r.status);
    // Keep the deadline through body consumption, not just response headers.
    return await r.json();
  } catch (error) {
    if (timedOut) throw new Error("calendar request timed out");
    throw error;
  } finally {
    clearTimeout(timeout);
    if (parentSignal) parentSignal.removeEventListener("abort", cancel);
  }
}

function range() {
  if (view === "week") {
    const mon = mondayOf(date);
    return [mon, addDays(mon, 4)];        // Mon-Fri; weekends hold no classes
  }
  return [date, date];
}

async function load() {
  const mine = ++loadSeq;
  if (loadController) loadController.abort();
  const controller = new AbortController();
  loadController = controller;
  loading = true;
  retime();
  const [from, to] = range();
  try {
    const url = awaitingServerToday ? "/api/schedule/occurrences"
      : `/api/schedule/occurrences?from=${from}&to=${to}`;
    const [data, ex] = await Promise.all([
      readJson(url, controller.signal),
      readJson("/api/schedule/exceptions", controller.signal),
    ]);
    if (mine !== loadSeq) return;
    occurrences = (data.occurrences || []).map(withClosures);
    if (data.timezone) meta.timezone = data.timezone;
    if (data.view) meta.view = data.view;
    if (data.worst_decile_rooms) meta.worst_decile_rooms = data.worst_decile_rooms;
    if (data.room_scorecard) meta.room_scorecard = data.room_scorecard;
    if (data.display_names) meta.display_names = data.display_names;
    if (awaitingServerToday) {
      // The failed bootstrap's placeholder was not a date chosen by the
      // operator. Let the server pick today, then fetch the selected view's
      // complete range (a week may need more than the default one-day read).
      date = data.occurrences?.[0]?.date || todayLocal();
      awaitingServerToday = false;
      document.getElementById("cal-date").value = date;
      load();
      return;
    }
    exceptions = ex.exceptions || {};
    closureLabels = closureLabelsByDate(ex.closures);
    retime();
    freshness.markFresh(data.generated_at);
    render();
  } catch (e) {
    // An old request cannot overwrite the selected date or its health.
    if (mine === loadSeq) freshness.markDead(e.message || "fetch failed");
  } finally {
    controller.abort();            // cancel a sibling read after failure
    if (mine === loadSeq) {
      loading = false;
      loadController = null;
    }
  }
}

// -- geometry ---------------------------------------------------------
// calendar.js's, shared with the Tutoring tab. The window comes from
// windowFor(list, meta): the configured window is a default, not a cage —
// a class outside it expands the grid in whole hours, so a 06:30 class is
// never invisible.

function block(occ, win, clashRooms, lane) {
  const status = occ.status in STATE_LABEL ? occ.status : "pending";
  const b = el("button", "cal-blk s-" + status);
  b.type = "button";
  placeBlock(b, occ, win);
  if (clashRooms && clashRooms.length) b.classList.add("has-clash");
  if (occ.occurrence_id === selectedId) b.classList.add("sel");
  placeInLane(b, lane);

  // Name first: it is the key an operator scans for. Time is already
  // encoded by position and status by colour, so those are the rows that
  // get dropped as the block shrinks.
  b.appendChild(el("div", "cal-blk-name", occ.name));
  const rooms = (occ.participants || []).length;
  b.appendChild(el("div", "cal-blk-time",
    `${fmtMin(occ.start_min)} – ${fmtMin(occ.end_min)} · ${rooms} room${rooms === 1 ? "" : "s"}`));
  b.appendChild(el("div", "cal-blk-state", STATE_LABEL[status]));
  b.setAttribute("aria-label",
    `${occ.name}, ${fmtMin(occ.start_min)} to ${fmtMin(occ.end_min)}, ${STATE_LABEL[status]}`);
  // Comprehensive tooltip so the block is fully inspectable on hover
  // even when narrow. Cancel reason is appended if called off.
  const timeRange = `${fmtMin(occ.start_min)} – ${fmtMin(occ.end_min)}`;
  const roomStr = `${rooms} room${rooms === 1 ? "" : "s"}`;
  const tipParts = [occ.name, `${timeRange} · ${roomStr}`, STATE_LABEL[status] || status];
  if (occ.cancel_reason) tipParts.push(`Cancelled: ${occ.cancel_reason}`);
  if (occ.closed_rooms.length && occ.status !== "cancelled") {
    // Runs short: say so on the block, where it is scanned.
    b.appendChild(el("div", "cal-blk-state", `without ${occ.closed_rooms.length}`));
    tipParts.push(`Without ${occ.closed_rooms.join(", ")}: ${occ.closure_note}`);
  }
  b.title = tipParts.join("\n");
  b.addEventListener("click", () => selectOccurrence(occ, clashRooms));
  return b;
}

// Greedy first-fit by start time — the standard calendar overlap layout.
// lanes() and clashes() come from calendar.js. Conflict display
// is display only: scheduler.find_conflict() remains the authority at
// write time; the grid catches double-bookings that were never saved
// through it — CSV imports, rows predating the check, a one-off landing
// on a series.

// -- rendering --------------------------------------------------------
// A room's name as a link to its codec's web page, in a new tab, or plain
// text when the room has no codec address on file.
function roomLink(tag, cls, room, text) {
  const link = codecLinks[room];
  const node = el(link ? "a" : tag, cls, text);
  node.title = room;
  if (link) {
    node.classList.add("codec-link");
    node.href = link.href;
    node.target = "_blank";
    node.rel = "noopener noreferrer";
    node.title = `${room}\nOpen the codec's web page (${link.ip})`;
  }
  return node;
}

function roomChips(names, clashRooms) {
  const wrap = el("div", "cal-rooms");
  const worstRooms = meta.worst_decile_rooms || [];
  const scorecard = meta.room_scorecard || {};
  const shown = names.slice(0, 4);
  shown.forEach(r => {
    let cls = "cal-room";
    if (clashRooms.includes(r)) cls += " clash";
    else if (worstRooms.includes(r)) cls += " worst-decile";
    const chip = roomLink("span", cls, r, shortRoom(r, meta.display_names));
    const sc = scorecard[r];
    if (sc) {
      chip.title += `\n30-day reliability: ${sc.failed} failed / ${sc.attempts} attempts (${sc.first_try_pct != null ? sc.first_try_pct + '%' : 'n/a'} 1st try)`;
    }
    wrap.appendChild(chip);
  });
  if (names.length > 4) {
    const more = el("span", "cal-room", "+" + (names.length - 4));
    more.title = names.slice(4).join("\n");
    wrap.appendChild(more);
  }
  return wrap;
}


function renderDay(grid, list, conflicts, win, isToday) {
  grid.style.gridTemplateColumns =
    `58px repeat(${list.length}, minmax(100px, 1fr))`;
  grid.appendChild(el("div", "cal-corner", tzAbbrev()));

  list.forEach(o => {
    const clash = conflicts[o.occurrence_id] || [];
    const series = seriesById[o.series_id];
    const isPaused = Boolean(series && series.paused) || o.status === "paused";
    const head = el("div", "cal-head" + (clash.length ? " is-conflict" : "") +
                            (series === undefined ? " retired" : (isPaused ? " paused" : "")));
    const top = el("div", "cal-head-top");
    const headName = el("div", "cal-head-name", o.name);
    headName.title = o.name;
    if (isPaused) {
      const pTag = el("span", "paused-tag", " · paused");
      pTag.title = "This series is paused: Sentinel will not initiate calls for it.";
      headName.appendChild(pTag);
    }
    top.appendChild(headName);
    // "vmr 12345", or the external room's name.
    const dest = destinationInfo(o, externalRoomsById);
    const destHead = el("div", "cal-head-vmr",
                        dest.external ? dest.text : "vmr " + dest.text);
    destHead.title = dest.title || (dest.external ? dest.text : "vmr " + dest.text);
    top.appendChild(destHead);
    head.appendChild(top);
    head.appendChild(roomChips(o.participants || [], clash));
    grid.appendChild(head);
  });

  grid.appendChild(gutter(win, nowLine(isToday)));
  list.forEach(o => {
    const col = column(win, nowLine(isToday));
    col.appendChild(block(o, win, conflicts[o.occurrence_id] || [], null));
    grid.appendChild(col);
  });
}

function renderWeek(grid, list, conflicts, win) {
  // Columns revert to one per weekday: a column per class across five days
  // would be sixty-odd columns, which is a spreadsheet, not a calendar.
  const mon = mondayOf(date);
  const days = [0, 1, 2, 3, 4].map(i => addDays(mon, i));
  const today = todayLocal();
  grid.style.gridTemplateColumns = `58px repeat(5, minmax(190px, 1fr))`;
  grid.appendChild(el("div", "cal-corner", tzAbbrev()));

  days.forEach(d => {
    const dayList = list.filter(o => o.date === d);
    const anyClash = dayList.some(o => (conflicts[o.occurrence_id] || []).length);
    const head = el("div", "cal-head" + (anyClash ? " is-conflict" : ""));
    const top = el("div", "cal-head-top");
    top.appendChild(el("div", "cal-head-name", DAY_FULL[asDate(d).getDay()]));
    top.appendChild(el("div", "cal-head-vmr", d.slice(5)));
    head.appendChild(top);
    const chips = el("div", "cal-rooms");
    chips.appendChild(el("span", "cal-room",
      `${dayList.length} class${dayList.length === 1 ? "" : "es"}`));
    const rooms = new Set();
    dayList.forEach(o => (o.participants || []).forEach(r => rooms.add(r)));
    chips.appendChild(el("span", "cal-room", `${rooms.size} rooms`));
    if (exceptions[d] !== undefined)
      chips.appendChild(el("span", "cal-room clash", exceptions[d] || "exception day"));
    (closureLabels[d] || []).forEach(label =>
      chips.appendChild(el("span", "cal-room clash", label)));
    if (anyClash) chips.appendChild(el("span", "cal-room clash", "conflict"));
    head.appendChild(chips);
    grid.appendChild(head);
  });

  grid.appendChild(gutter(win, nowLine(days.includes(today))));
  days.forEach(d => {
    const dayList = list.filter(o => o.date === d);
    const laneOf = lanes(dayList);
    const col = column(win, nowLine(d === today));
    dayList.forEach(o => {
      col.appendChild(block(o, win, conflicts[o.occurrence_id] || [], laneOf(o)));
    });
    grid.appendChild(col);
  });
}

function renderRooms(grid, list, conflicts, win, isToday) {
  // Same grid, columns are rooms. This is the view that answers "is Room A
  // free at 1:30" without arithmetic, and a double-booking becomes two
  // blocks stacked in one column rather than a stripe to notice.
  const rooms = [];
  list.forEach(o => (o.participants || []).forEach(r => {
    if (!rooms.includes(r)) rooms.push(r);
  }));
  rooms.sort();

  grid.style.gridTemplateColumns =
    `58px repeat(${rooms.length}, minmax(150px, 1fr))`;
  grid.appendChild(el("div", "cal-corner", tzAbbrev()));

  rooms.forEach(r => {
    const busy = list.filter(o => (o.participants || []).includes(r));
    const clash = busy.some(o => (conflicts[o.occurrence_id] || []).includes(r));
    const head = el("div", "cal-head" + (clash ? " is-conflict" : ""));
    const top = el("div", "cal-head-top");
    const name = el("div", "cal-head-name");
    name.appendChild(roomLink("span", null, r, shortRoom(r, meta.display_names)));
    top.appendChild(name);
    head.appendChild(top);
    const chips = el("div", "cal-rooms");
    chips.appendChild(el("span", "cal-room" + (clash ? " clash" : ""),
      `${busy.length} class${busy.length === 1 ? "" : "es"}`));
    head.appendChild(chips);
    grid.appendChild(head);
  });

  grid.appendChild(gutter(win, nowLine(isToday)));
  rooms.forEach(r => {
    const busy = list.filter(o => (o.participants || []).includes(r));
    const laneOf = lanes(busy);
    const col = column(win, nowLine(isToday));
    busy.forEach(o => {
      const shared = (conflicts[o.occurrence_id] || []).includes(r) ? [r] : [];
      col.appendChild(block(o, win, shared, laneOf(o)));
    });
    grid.appendChild(col);
  });
}

function tzAbbrev() {
  try {
    return new Intl.DateTimeFormat("en-US", {
      timeZone: meta.timezone, timeZoneName: "short",
    }).formatToParts(new Date())
      .filter(p => p.type === "timeZoneName").map(p => p.value)[0] || "";
  } catch (e) { return ""; }
}

function render() {
  const grid = document.getElementById("cal-grid");
  const empty = document.getElementById("cal-empty");
  const wrap = document.getElementById("cal-wrap");
  // A render rebuilds every column, which would otherwise throw the view
  // back to the leftmost class, and the page back up while the grid is
  // briefly empty — on a 15-second refresh, on a wall display, on a day
  // wide enough to scroll. Put both back afterwards. Changing the day or
  // the axis is a new question, though, and should start from the left.
  const scrollLeft = resetScroll ? 0 : wrap.scrollLeft;
  const pageY = window.scrollY;
  resetScroll = false;
  grid.replaceChildren();

  const inRange = view === "week"
    ? occurrences
    : occurrences.filter(o => o.date === date);
  const placed = inRange.filter(placeable)
                        .sort((a, b) => a.start_min - b.start_min ||
                                        a.name.localeCompare(b.name));
  const unplaceable = inRange.length - placed.length;
  // Clashes are worked out before the connection-type filter, so hiding
  // a type never hides a double-booking.
  const conflicts = clashes(placed);
  const list = placed.filter(o => connectionVisible(o, connShown));
  const filteredOut = placed.length - list.length;
  const win = windowFor(list, meta);
  const today = todayLocal();
  const isToday = date === today;

  if (!list.length) {
    wrap.style.display = "none";
    empty.style.display = "";
    empty.textContent = filteredOut
      ? `${filteredOut} class${filteredOut === 1 ? "" : "es"} hidden by the ` +
        "connection-type boxes above."
      : view === "week"
        ? "No classes scheduled this week."
        : `No classes scheduled for ${prettyDate(date)}.`;
  } else {
    wrap.style.display = "";
    empty.style.display = "none";
    if (view === "week") renderWeek(grid, list, conflicts, win);
    else if (view === "rooms") renderRooms(grid, list, conflicts, win, isToday);
    else renderDay(grid, list, conflicts, win, isToday);
    wrap.scrollLeft = scrollLeft;
  }
  window.scrollTo(window.scrollX, pageY);

  // -- labels and banner
  document.getElementById("cal-when").textContent =
    view === "week"
      ? `Week of ${mondayOf(date)} → ${addDays(mondayOf(date), 4)}`
      : prettyDate(date);
  const roomCount = new Set();
  list.forEach(o => (o.participants || []).forEach(r => roomCount.add(r)));
  document.getElementById("cal-count").textContent =
    (view === "rooms"
      ? `${roomCount.size} rooms in use`
      : `${list.length} class${list.length === 1 ? "" : "es"}`) +
    (filteredOut ? ` · ${filteredOut} hidden` : "");

  const messages = [];
  const clashIds = Object.keys(conflicts);
  if (clashIds.length) {
    const rooms = new Set();
    clashIds.forEach(id => conflicts[id].forEach(r => rooms.add(r)));
    const shownIds = new Set(list.map(o => String(o.occurrence_id)));
    const hiddenClashes = clashIds.filter(id => !shownIds.has(id)).length;
    messages.push(
      `${clashIds.length} classes share a room at the same time — ` +
      `${Array.from(rooms).join(", ")} double-booked.` +
      (hiddenClashes ? ` ${hiddenClashes} of them hidden by the ` +
                       "connection-type boxes." : ""));
  }
  if (view !== "week" && exceptions[date] !== undefined) {
    messages.push(`Exception day: ${exceptions[date] || "no reason given"}.`);
  }
  if (view !== "week" && (closureLabels[date] || []).length) {
    messages.push(`${closureLabels[date].join("; ")} — classes with rooms ` +
                  "there run without them, or are cancelled if too few sites are left.");
  }
  if (unplaceable) {
    messages.push(`${unplaceable} class(es) could not be placed on the grid ` +
                  `— no usable start/end time. They are in the list below.`);
  }
  const banner = document.getElementById("cal-banner");
  banner.style.display = messages.length ? "" : "none";
  document.getElementById("cal-banner-text").textContent = "⚠ " + messages.join("  ");
  document.getElementById("cal-banner-jump").style.display =
    clashIds.length ? "" : "none";

  writeHash();
}

// -- detail drawer ----------------------------------------------------
async function selectOccurrence(occ, clashRooms) {
  const mine = ++drawerSeq;
  if (drawerController) drawerController.abort();
  const controller = new AbortController();
  drawerController = controller;
  selectedId = occ.occurrence_id;
  render();
  document.getElementById("cal-d-name").textContent = occ.name;
  const body = document.getElementById("cal-d-body");
  body.replaceChildren();
  document.getElementById("cal-drawer").classList.add("open");

  const dl = el("dl");
  const row = (k, v, color) => {
    dl.appendChild(el("dt", null, k));
    const d = el("dd", null, v);
    if (color) d.style.color = color;
    dl.appendChild(d);
  };
  const series = seriesById[occ.series_id];
  row("Status", STATE_LABEL[occ.status] || occ.status,
      STATUS_COLOR[occ.status] || "var(--text)");
  row("When", `${fmtMin(occ.start_min)} – ${fmtMin(occ.end_min)}`);
  row("Date", prettyDate(occ.date));
  // One row for whichever kind of destination this class has:
  // "VMR 12345", or the external room, which has no alias to show.
  const dest = destinationInfo(occ, externalRoomsById);
  row(dest.external ? "Bridge" : "VMR", dest.text);
  if (dest.title) dl.lastChild.title = dest.title;
  if (series) row("Repeats", whenText(series));
  if (occ.status === "cancelled" && occ.cancel_reason) {
    row("Reason", occ.cancel_reason, "var(--paused)");
  }
  if (occ.closed_rooms.length) {
    row("Closed", `${occ.closed_rooms.join(", ")} — ${occ.closure_note}`,
        "var(--paused)");
  }
  if (occ.status === "paused") {
    row("Initiation", "Sentinel will not initiate (paused)", "var(--paused)");
  } else {
    row("Dials at", `${fmtMin(occ.start_min)} (at the bell)`);
  }
  body.appendChild(dl);

  if (clashRooms && clashRooms.length) {
    body.appendChild(el("div", "cal-drawer-warn",
      "⚠ Conflicts with another class on: " + clashRooms.join(", ")));
  }

  body.appendChild(el("h4", null, "Rooms"));
  const table = el("table");
  const thead = el("thead"), htr = el("tr");
  ["Room", "State", "Joined", "Loss"].forEach(h => htr.appendChild(el("th", null, h)));
  thead.appendChild(htr); table.appendChild(thead);
  const tb = el("tbody"); table.appendChild(tb);
  body.appendChild(table);

  // Placeholder rows until the call log answers, so the drawer never
  // looks empty for a class that simply has not dialled yet.
  const roomCell = r => {
    const c = el("td");
    c.appendChild(roomLink("span", null, r, shortRoom(r, meta.display_names)));
    return c;
  };
  (occ.participants || []).forEach(r => {
    const tr = el("tr");
    tr.appendChild(roomCell(r));
    const s = el("td", null, "checking call log…");
    s.colSpan = 3; s.style.color = "var(--paused)";
    tr.appendChild(s);
    tb.appendChild(tr);
  });
  // Left out by a district closure: listed, never dialled.
  occ.closed_rooms.forEach(r => {
    const tr = el("tr");
    tr.appendChild(roomCell(r));
    const s = el("td", null, "closed — not dialled");
    s.colSpan = 3; s.style.color = "var(--paused)";
    tr.appendChild(s);
    tb.appendChild(tr);
  });

  renderActions(occ);

  let detail = null;
  try {
    detail = await readJson("/api/schedule/occurrences/" + occ.occurrence_id,
                            controller.signal);
  } catch (e) {
    if (mine === drawerSeq && selectedId === occ.occurrence_id) {
      const tr = el("tr"), cell = el("td", "cal-drawer-note",
        "Call status unavailable: " + (e.message || "request failed"));
      cell.colSpan = 4;
      tr.appendChild(cell);
      tb.replaceChildren(tr);
    }
    return;
  } finally {
    if (mine === drawerSeq) drawerController = null;
  }
  if (!detail || mine !== drawerSeq || selectedId !== occ.occurrence_id) return;

  // A successful empty call log is the evidence for "not dialled".
  for (const tr of tb.children) {
    const cell = tr.children[1];
    if (cell && cell.textContent === "checking call log…") cell.textContent = "not dialled";
  }

  if (detail.session && detail.session.dial_direction) {
    row("Dial direction", detail.session.dial_direction === "pexip" ? "Pexip dial-out" : "codec dial");
  }

  if (detail.legs && detail.legs.length) {
    tb.replaceChildren();
    detail.legs.forEach(l => {
      const tr = el("tr");
      tr.appendChild(roomCell(l.device_name));
      const c1 = el("td", null, l.state || "—");
      c1.style.color = LEG_COLOR[l.state] || "var(--text)";
      tr.appendChild(c1);
      tr.appendChild(el("td", null,
        callTime(l.connected_at, meta.timezone)));
      const loss = l.max_packet_loss_pct;
      const c3 = el("td", null,
        loss === null || loss === undefined ? "—" : loss.toFixed(1) + "%");
      if (l.quality_flag === "degraded") c3.style.color = "var(--warn)";
      tr.appendChild(c3);
      tb.appendChild(tr);

      const notes = [];
      if (l.dial_direction) notes.push(l.dial_direction === "pexip" ? "Pexip dial-out" : "codec dial");
      if (l.attempts > 1) notes.push(`attempt ${l.attempts}`);
      if (l.quality_flag) notes.push("quality: " + l.quality_flag);
      if (l.note) notes.push(l.note);
      if (l.last_error) notes.push("error: " + l.last_error);
      if (notes.length) {
        const nr = el("tr");
        const nd = el("td", "cal-drawer-note", "↳ " + notes.join(" · "));
        nd.colSpan = 4;
        nr.appendChild(nd);
        tb.appendChild(nr);
      }
    });
  }
}

function renderActions(occ) {
  const acts = document.getElementById("cal-d-actions");
  acts.replaceChildren();
  const series = seriesById[occ.series_id];

  if (!occ.ended_at && ["starting", "active", "degraded", "failed"].includes(occ.status)) {
    acts.appendChild(actionButton("Open on Class Board", "",
      () => { location.href = "/board"; }));
    acts.appendChild(actionButton("End class", "btn-danger",
      () => endClass(occ)));
  }
  // One class on one date, as opposed to Del (the whole series) or an
  // exception day (the whole district).
  if (occ.status === "pending" || occ.status === "paused") {
    acts.appendChild(actionButton("Cancel this class", "btn-danger",
      () => cancelOccurrence(occ)));
  }
  if (occ.status === "cancelled") {
    acts.appendChild(actionButton("Restore", "", () => restoreOccurrence(occ)));
  }
  if (series) {
    acts.appendChild(actionButton("Edit series", "", () => {
      editSeries(series);
      document.getElementById("series-form").scrollIntoView({behavior: "smooth"});
    }));
    acts.appendChild(actionButton("Copy", "", () => copySeries(series)));
  }
}

async function cancelOccurrence(occ) {
  // prompt, not confirm: the reason is what the calendar shows on hover
  // and what the exported schedule carries, so it is worth asking for.
  // Cancel on the prompt aborts; an empty reason is allowed.
  const reason = window.prompt(
    `Cancel "${occ.name}" on ${prettyDate(occ.date)}? Reason (optional):`, "");
  if (reason === null) return;
  const r = await authFetch(
    `/api/schedule/occurrences/${occ.occurrence_id}/cancel`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({reason: reason}),
    });
  if (!r.ok) { alert(await describeFailure(r, "Could not cancel that class.")); return; }
  load();
}

async function restoreOccurrence(occ) {
  if (!confirmAction(restoreOccurrenceGate(
      occ, fmtMin(occ.start_min), occ.date === todayLocal()))) return;
  const r = await authFetch(
    `/api/schedule/occurrences/${occ.occurrence_id}/cancel`, {method: "DELETE"});
  if (!r.ok) { alert(await describeFailure(r, "Could not restore that class.")); return; }
  load();
}

async function endClass(occ) {
  if (!confirmAction(endOccurrenceGate(occ))) return;
  const r = await authFetch(`/api/board/occurrences/${occ.occurrence_id}/end`, {
    method: "POST",
  });
  if (!r.ok) { alert(await describeFailure(r, "Could not end that class.")); return; }
  await load();
  // End class leaves a failed outcome in the calendar. Refresh its open
  // drawer's controls from ended_at instead of retaining the live buttons.
  const updated = occurrences.find(o => o.occurrence_id === occ.occurrence_id);
  if (updated && selectedId === occ.occurrence_id) renderActions(updated);
}

function closeDrawer() {
  ++drawerSeq;
  if (drawerController) drawerController.abort();
  drawerController = null;
  document.getElementById("cal-drawer").classList.remove("open");
  selectedId = null;
  render();
}

// -- URL hash: a view someone was asked to look at should be linkable
// and should survive a refresh.
function writeHash() {
  const h = `#view=${view}&date=${date}`;
  if (location.hash !== h) history.replaceState(null, "", h);
}
function readHash() {
  const p = new URLSearchParams(location.hash.replace(/^#/, ""));
  const v = p.get("view");
  if (["day", "week", "rooms"].includes(v)) view = v;
  const d = p.get("date");
  if (d && /^\d{4}-\d{2}-\d{2}$/.test(d)) {
    date = d;
    awaitingServerToday = false;
  }
}

function setView(next) {
  view = next;
  resetScroll = true;
  document.querySelectorAll("#cal-views button").forEach(b => {
    b.classList.toggle("on", b.dataset.view === next);
  });
  load();
}
function setDate(next) {
  date = next;
  awaitingServerToday = false;
  resetScroll = true;
  document.getElementById("cal-date").value = next;
  load();
}

// Poll only while looking at a date that can still change, and only while
// the tab is visible — this page sits open on a wall display all day.
function retime() {
  if (timer) { clearInterval(timer); timer = null; }
  const today = todayLocal();
  const [from, to] = range();
  // Other dates are snapshots. Age alone must not mark them stale.
  freshness.liveData = from <= today && today <= to;
  if (freshness.liveData && !document.hidden) {
    timer = setInterval(() => { if (!loading) load(); }, 15000);
  }
}

// "Today" is a wall-clock idea in the configured zone, and the browser
// only learns that zone from the API — so the first fetch goes out with no
// date at all and lets the server pick, rather than guessing from an
// unconfigured meta.timezone and landing a day out for anyone whose host
// clock sits the other side of midnight UTC.
async function bootstrap() {
  try {
    const data = await readJson("/api/schedule/occurrences");
    if (data.timezone) meta.timezone = data.timezone;
    if (data.view) meta.view = data.view;
    if (data.display_names) meta.display_names = data.display_names;
    if (!date && data.occurrences && data.occurrences.length) {
      date = data.occurrences[0].date;
    }
  } catch (e) {
    awaitingServerToday = !date;
    freshness.markDead(e.message || "request failed");
  }
  if (!date) date = todayLocal();
}

async function init() {
  readHash();                       // an explicit #date wins over the server's
  await bootstrap();
  document.getElementById("cal-date").value = date;
  document.querySelectorAll("#cal-views button").forEach(b => {
    b.classList.toggle("on", b.dataset.view === view);
    b.addEventListener("click", () => setView(b.dataset.view));
  });
  document.getElementById("cal-prev").addEventListener("click",
    () => setDate(addDays(date, view === "week" ? -7 : -1)));
  document.getElementById("cal-next").addEventListener("click",
    () => setDate(addDays(date, view === "week" ? 7 : 1)));
  document.getElementById("cal-today").addEventListener("click",
    () => awaitingServerToday ? load() : setDate(todayLocal()));
  document.getElementById("cal-date").addEventListener("change", e => {
    if (e.target.value) setDate(e.target.value);
  });
  document.getElementById("cal-d-close").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", e => {
    if (e.key === "Escape") closeDrawer();
  });
  document.getElementById("cal-banner-jump").addEventListener("click", () => {
    const b = document.querySelector(".cal-blk.has-clash");
    if (b) b.scrollIntoView({block: "center", inline: "center", behavior: "smooth"});
  });
  document.addEventListener("visibilitychange", retime);
  window.addEventListener("hashchange", () => {
    readHash();
    resetScroll = true;
    document.getElementById("cal-date").value = date;
    document.querySelectorAll("#cal-views button").forEach(b => {
      b.classList.toggle("on", b.dataset.view === view);
    });
    load();
  });
  load();
}

export const Calendar = {
  init,
  // No-op until init has chosen a date — loadData's first pass runs
  // before the calendar exists.
  reload: () => { if (date !== null) load(); },
  // Redraw what is already loaded — the connection-type filter
  // changes what is shown, not what is true, so it needs no fetch.
  rerender: () => { if (date !== null) render(); },
};
