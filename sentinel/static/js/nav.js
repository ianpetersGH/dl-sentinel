/**
 * The tab bar on every page (templates/base.html): its clock, and a badge
 * on a tab when that area has something to say. A quiet fleet is a quiet
 * bar: no badge at all, never a "0".
 */
import { authFetch } from "./api.js";
import { el } from "./dom.js";

export const NAV_POLL_MS = 15000;

// Shapes as well as colours (STATUS_DOT's ✖ and ◐), so a badge's tone
// never rests on colour alone.
const GLYPH = { down: "✖ ", warn: "◐ " };

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

/**
 * What each tab's badge says, from GET /api/nav: {tab: {text, tone, title}},
 * a tab with nothing to say left out. Parts the caller's role cannot open
 * are absent from the payload, so they are absent here too.
 */
export function tabBadges(nav) {
  const out = {};
  const a = nav.alerts;
  if (a) {
    const critical = a.critical || 0, warning = a.warning || 0, info = a.info || 0;
    const n = critical + warning + info;
    if (n) {
      const tone = critical ? "down" : warning ? "warn" : "";
      const parts = [[critical, "critical"], [warning, "warning"], [info, "info"]]
        .filter(([k]) => k).map(([k, label]) => `${k} ${label}`);
      out.dashboard = {text: (GLYPH[tone] || "") + n, tone,
                       title: `Open alerts: ${parts.join(", ")}`};
    }
  }
  const c = nav.classes;
  if (c && c.live) {
    const tone = c.partial ? "warn" : "live";
    const short = c.partial
      ? ` (${plural(c.partial, "has", "have")} a room not connected)` : "";
    out.board = {text: (GLYPH[tone] || "") + `${c.live} live`, tone,
                 title: `${plural(c.live, "class", "classes")} on air${short}`};
  }
  const t = nav.tutoring;
  if (t && t.live) {
    out.tutoring = {text: `${t.live} live`, tone: "live",
                    title: `${plural(t.live, "tutoring session", "tutoring sessions")} in its meeting now`};
  }
  return out;
}

/** Put `badges` (tabBadges) on the tab links, replacing what was there. */
export function paintBadges(badges) {
  const tabs = document.getElementById("nav-tabs");
  if (!tabs) return;
  tabs.classList.remove("stale");
  for (const link of tabs.querySelectorAll("a[data-tab]")) {
    const old = link.querySelector(".badge");
    if (old) old.remove();
    const b = badges[link.dataset.tab];
    if (!b) continue;
    const badge = el("span", b.text, b.tone ? `badge ${b.tone}` : "badge");
    badge.title = b.title;
    link.appendChild(badge);
  }
}

/** A failed read keeps the last counts, greyed: unknown, not quiet. */
export function markBadgesStale() {
  const tabs = document.getElementById("nav-tabs");
  if (tabs) tabs.classList.add("stale");
}

export async function refreshBadges() {
  try {
    const r = await authFetch("/api/nav");
    if (!r.ok) throw new Error("HTTP " + r.status);
    paintBadges(tabBadges(await r.json()));
  } catch (e) {
    markBadgesStale();
  }
}

function tickClock() {
  const clock = document.getElementById("nav-clock");
  if (clock) clock.textContent = new Date().toLocaleTimeString(
    [], {hour: "numeric", minute: "2-digit", second: "2-digit"});
}

export function start() {
  tickClock();
  setInterval(tickClock, 1000);
  refreshBadges();
  // A hidden tab skips its polls and catches up the moment it is shown.
  setInterval(() => { if (!document.hidden) refreshBadges(); }, NAV_POLL_MS);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshBadges();
  });
}
