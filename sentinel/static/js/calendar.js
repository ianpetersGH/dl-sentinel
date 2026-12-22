/**
 * The calendar the Schedule and Tutoring tabs both draw: time down the
 * page, a column per class, session, day, room or tutor. The geometry is
 * here once: the scale, the window, where a block sits and how it
 * shrinks, side-by-side lanes for overlaps, and the hour gutter and
 * column with the now-line. Each page builds its own heads and blocks and
 * asks this module where they go. The styles are in sentinel.css.
 */
import { fmtMin } from "./dates.js";
import { el } from "./dom.js";

// px per minute: the 07:00-17:00 day in about 640px, on both tabs.
export const PX_PER_MIN = 1.06;

/** Has a start and an end, in that order: can be drawn. */
export function placeable(o) {
  return o.start_min !== null && o.start_min !== undefined
    && o.end_min !== null && o.end_min !== undefined && o.end_min > o.start_min;
}

/**
 * The grid's [start, end] minutes: the configured window (`meta.view`,
 * default 07:00-17:00), widened in whole hours to fit anything outside it,
 * so a 06:30 class or an evening session is never off the grid. Rooms dial
 * at the bell, so nothing needs room before its start (the schedule API's
 * dial_lead_sec is always 0).
 */
export function windowFor(list, meta = {}) {
  const viewMeta = meta.view || {};
  let start = viewMeta.day_start_min !== undefined && viewMeta.day_start_min !== null ? viewMeta.day_start_min : 420;
  let end = viewMeta.day_end_min !== undefined && viewMeta.day_end_min !== null ? viewMeta.day_end_min : 1020;
  (list || []).filter(placeable).forEach(o => {
    start = Math.min(start, Math.floor(o.start_min / 60) * 60);
    end = Math.max(end, Math.ceil(o.end_min / 60) * 60);
  });
  return [Math.max(start, 0), Math.min(end, 24 * 60)];
}

/** Pixels from the top of the grid to minute `m`. */
export const yOf = (m, win) => (m - win[0]) * PX_PER_MIN;

/**
 * Blocks drop detail as they shrink rather than clip it: `tight` drops a
 * row, `short` lays what is left in one line. What each page drops is its
 * own CSS; the Tutoring tab never drops the state word.
 */
export function shrinkClass(heightPx) {
  if (heightPx < 34) return "tight short";
  if (heightPx < 56) return "tight";
  return "";
}

/** A block's place: top and height in px, never under 16px tall. */
export function blockBox(o, win) {
  const height = Math.max((o.end_min - o.start_min) * PX_PER_MIN - 2, 16);
  return {top: yOf(o.start_min, win), height, shrink: shrinkClass(height)};
}

/** Put block `b` for `o` in its place, with its shrink classes. */
export function placeBlock(b, o, win) {
  const box = blockBox(o, win);
  b.style.top = box.top + "px";
  b.style.height = box.height + "px";
  box.shrink.split(" ").filter(Boolean).forEach(c => b.classList.add(c));
}

/** Narrow block `b` to its lane (from lanes()), when overlaps share a column. */
export function placeInLane(b, lane) {
  if (!lane) return;
  b.style.left = `calc(${lane.index * lane.width}% + 3px)`;
  b.style.right = `calc(${(lane.count - lane.index - 1) * lane.width}% + 3px)`;
}

/** The hour labels down the left, and the now tag when `nowMin` (the
 * minute of the day in the configured zone) is given and on the grid. */
export function gutter(win, nowMin = null) {
  const g = el("div", null, "cal-gutter");
  g.style.height = (win[1] - win[0]) * PX_PER_MIN + "px";
  for (let m = win[0]; m <= win[1]; m += 60) {
    const h = el("div", fmtMin(m).replace(":00", ""), "cal-hr");
    h.style.top = yOf(m, win) + "px";
    g.appendChild(h);
  }
  if (nowMin !== null && nowMin >= win[0] && nowMin <= win[1]) {
    const tag = el("div", fmtMin(nowMin), "cal-nowtag");
    tag.style.top = yOf(nowMin, win) + "px";
    g.appendChild(tag);
  }
  return g;
}

/** One column, hour-ruled, shaded above the now-line when `nowMin` is
 * given and on the grid. */
export function column(win, nowMin = null) {
  const col = el("div", null, "cal-col");
  col.style.height = (win[1] - win[0]) * PX_PER_MIN + "px";
  col.style.setProperty("--hourpx", 60 * PX_PER_MIN + "px");
  if (nowMin !== null && nowMin >= win[0] && nowMin <= win[1]) {
    const past = el("div", null, "cal-past");
    past.style.height = yOf(nowMin, win) + "px";
    col.appendChild(past);
    const line = el("div", null, "cal-nowline");
    line.style.top = yOf(nowMin, win) + "px";
    col.appendChild(line);
  }
  return col;
}

export function clashes(list) {
  const out = {};
  const add = (id, rooms) => {
    const seen = out[id] || (out[id] = []);
    rooms.forEach(r => { if (!seen.includes(r)) seen.push(r); });
  };
  for (let i = 0; i < list.length; i++) {
    for (let j = i + 1; j < list.length; j++) {
      const a = list[i], b = list[j];
      if (a.date !== b.date) continue;
      if (a.start_min >= b.end_min || b.start_min >= a.end_min) continue;
      const shared = (a.participants || []).filter(r => (b.participants || []).includes(r));
      if (!shared.length) continue;
      add(a.occurrence_id, shared);
      add(b.occurrence_id, shared);
    }
  }
  return out;
}

// Greedy first-fit by start time. `key` names an item; it defaults to the
// schedule's occurrence_id, so the schedule page is unchanged, and the
// Tutoring tab passes its own session id rather than faking one.
const byOccurrence = o => o.occurrence_id;

export function lanes(list, key = byOccurrence) {
  const cols = [];
  const sorted = list.slice().sort((a, b) => a.start_min - b.start_min);
  const index = new Map();
  sorted.forEach(o => {
    let placed = false;
    for (let i = 0; i < cols.length && !placed; i++) {
      if (o.start_min >= cols[i][cols[i].length - 1].end_min) {
        cols[i].push(o); index.set(key(o), i); placed = true;
      }
    }
    if (!placed) { cols.push([o]); index.set(key(o), cols.length - 1); }
  });
  const count = Math.max(cols.length, 1);
  return o => ({ index: index.get(key(o)) || 0, count, width: 100 / count });
}
