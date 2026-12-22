/**
 * API and Freshness utilities for DL Sentinel UI.
 */

export const STATUS_COLOR = {
  pending: "var(--paused)",
  paused: "var(--paused)",
  starting: "var(--in-call)",
  active: "var(--in-call)",
  degraded: "var(--warn)",
  completed: "var(--ok)",
  failed: "var(--down)",
  missed: "var(--down)",
  cancelled: "var(--paused)",
};

export const LEG_COLOR = {
  connected: "var(--ok)",
  retrying: "var(--warn)",
  dialing: "var(--in-call)",
  pending: "var(--paused)",
  paused: "var(--paused)",
  failed: "var(--down)",
  disconnected: "var(--paused)",
  closed: "var(--paused)",       // a district closure left it out
};

export const STATUS_DOT = {
  OK: "●",
  IN_CALL: "◉",
  WARN: "◐",
  DOWN: "✖",
  PAUSED: "○",
};

export function csrfToken() {
  if (typeof document === "undefined" || !document.querySelector) return "";
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.content : "";
}

export function loginUrl() {
  if (typeof window === "undefined" || !window.location) return "/login";
  const here = window.location.pathname + window.location.search;
  return "/login?next=" + encodeURIComponent(here);
}

/**
 * Same-origin request wrapper for every authenticated page.
 *
 * Browser cookies travel automatically. Unsafe methods also receive the
 * session's CSRF value; a process restart invalidates the signed session and
 * a 401 sends the operator back through login instead of leaving stale data
 * and live controls on screen.
 */
export async function authFetch(input, init = {}) {
  const options = {...init};
  const method = String(options.method || "GET").toUpperCase();
  const headers = new Headers(options.headers || {});
  if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
    const csrf = csrfToken();
    if (csrf) headers.set("X-CSRF-Token", csrf);
  }
  options.headers = headers;
  const response = await fetch(input, options);
  if (response.status === 401 && typeof window !== "undefined") {
    window.location.assign(loginUrl());
  }
  return response;
}

export const STALE_SEC = 90;
export const DEAD_SEC = 300;

export class FreshnessTracker {
  constructor(isLiveData = true) {
    this.liveData = isLiveData;
    this.dataAt = null;
    this.deadReason = null;
  }

  markFresh(iso) {
    const t = iso ? new Date(iso) : new Date();
    if (!isNaN(t.getTime())) this.dataAt = t;
    this.deadReason = null;
    const banner = document.getElementById("conn-error");
    if (banner) banner.style.display = "none";
    this.paintFreshness();
  }

  markDead(reason) {
    this.deadReason = reason || "no contact";
    const banner = document.getElementById("conn-error");
    if (banner) {
      banner.textContent =
        "Lost contact with the Sentinel service (" + this.deadReason +
        ") — what is shown below is the last data received, not what is happening now.";
      banner.style.display = "block";
    }
    this.paintFreshness();
  }

  paintFreshness() {
    const box = document.getElementById("freshness");
    const asof = document.getElementById("asof");
    const label = document.getElementById("fresh-label");
    if (!box || !asof || !label) return;

    const age = this.dataAt === null ? Infinity : Math.max(0, (Date.now() - this.dataAt.getTime()) / 1000);
    const dead = Boolean(this.deadReason) || (this.liveData && age >= DEAD_SEC);
    const stale = !dead && this.liveData && age >= STALE_SEC;

    if (this.dataAt === null) {
      asof.removeAttribute("datetime");
      asof.textContent = "—";
    } else {
      asof.dateTime = this.dataAt.toISOString();
      asof.textContent = age < STALE_SEC ? Math.round(age) + "s ago" : this.dataAt.toLocaleTimeString();
    }
    label.textContent = dead ? "NO CONTACT — last data " : "data as of ";
    box.classList.toggle("stale", stale);
    box.classList.toggle("dead", dead);
  }

  initAutoPaint() {
    setInterval(() => this.paintFreshness(), 1000);
    this.paintFreshness();
  }
}

export async function describeFailure(r, fallback) {
  try {
    const err = await r.json();
    return err.description || fallback;
  } catch (e) {
    return fallback;
  }
}
