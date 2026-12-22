/**
 * Dashboard wall display & device list logic for DL Sentinel UI.
 */
import { age } from "./dates.js";
import { STATUS_DOT, authFetch } from "./api.js";

// status.py words a codec diagnostic as "codec diagnostics: Error -
// ProvisioningStatus: ...". On the board the WARN already says it is a
// warning, so the wrapper and level are three words of framing ahead of the
// part worth reading, and they widen the status column for every row. The
// full reason stays in the row's hover, the info panel and the alerts.
const DIAGNOSTICS_PREFIX = "codec diagnostics: ";

export function shortReason(reason) {
  const r = reason || "";
  if (!r.startsWith(DIAGNOSTICS_PREFIX)) return r;
  return r.slice(DIAGNOSTICS_PREFIX.length).replace(/(^|; )(?:Error|Warning) - /g, "$1");
}

export function statusText(d) {
  if (d.status === "IN_CALL" && d.call_info) {
    return "IN CALL ⇄ " + (d.call_info.far_end || "?") + " " + (d.call_info.duration || "");
  }
  if (d.status === "WARN") {
    let t = "WARN " + shortReason(d.warn_reason);
    if (d.call_info) t += " (in call ⇄ " + (d.call_info.far_end || "?") + ")";
    return t.trim();
  }
  if (d.status === "DOWN") return "DOWN " + age(d.last_change);
  if (d.status === "PAUSED") return "PAUSED";
  return "OK";
}

// Codec uptime, not Sentinel's reachability percentage: days matter here
// (a room that last rebooted 200 days ago is the interesting one), seconds
// never do. Deliberately not dates.js's duration(), which is m/s for call
// legs and would render a term's worth of uptime as six figures of minutes.
export function uptimeText(sec) {
  const n = Number(sec);
  if (sec === null || sec === undefined || !Number.isFinite(n) || n < 0) return "n/a";
  const s = Math.floor(n);
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  if (d) return h ? `${d}d ${h}h` : `${d}d`;
  if (h) return m ? `${h}h ${m}m` : `${h}h`;
  return `${m}m`;
}

// Model / firmware / codec uptime for the info panel (not board columns).
// An uptime older than the latest poll says when it was read.
export function assetLines(d) {
  // A "generic" device is only a TCP check: no status document.
  if (d.type !== "codec") return [];
  const stale = Boolean(d.asset_seen_at && d.last_poll && d.asset_seen_at !== d.last_poll);
  const uptime = uptimeText(d.uptime_sec);
  const note = stale && uptime !== "n/a" ? ` (as of ${age(d.asset_seen_at)} ago)` : "";
  return [
    "Model: " + (d.model || "n/a"),
    "Firmware: " + (d.sw_version || "n/a"),
    "Codec uptime: " + uptime + note,
  ];
}

export function errorLines(d) {
  // The connect exception is the diagnosis: refused means something answers
  // there (wrong IP, dead software); timeout means nothing does.
  return d.error ? ["Error: " + d.error] : [];
}

export function ipSortValue(ip) {
  const parts = (ip || "").split(".").map(Number);
  if (parts.length !== 4 || parts.some(Number.isNaN)) return ip;
  return ((parts[0] * 256 + parts[1]) * 256 + parts[2]) * 256 + parts[3];
}

export function compareSortValues(a, b) {
  if (a == null && b == null) return 0;
  if (a == null) return 1;
  if (b == null) return -1;
  if (typeof a === "number" && typeof b === "number") return a - b;
  return String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: "base" });
}

export function zoomFields() {
  const digits = id => (document.getElementById(id) ? document.getElementById(id).value.replace(/[\s\-().]/g, "") : "");
  return {
    meeting_id: digits("zoom-meeting"),
    passcode: digits("zoom-passcode"),
    host_key: digits("zoom-hostkey"),
  };
}

/**
 * Preview line for a Zoom meeting typed into Connect Now: `[uri, problem]`.
 *
 * The address is the server's, built by the rule /api/connect dials with
 * (POST /api/external-destinations/parse with the parts), never spelled
 * here. Only "nothing typed yet" is answered without asking.
 */
export async function zoomPreview(fields) {
  if (!fields.meeting_id) return ["", "Enter the meeting ID."];
  let r;
  try {
    r = await authFetch("/api/external-destinations/parse", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({zoom: fields}),
    });
  } catch (e) {
    return ["", "Lost contact with the Sentinel service."];
  }
  const body = await r.json().catch(() => ({}));
  if (!r.ok) return ["", body.description || `request failed (${r.status})`];
  return [body.destination, ""];
}

/**
 * Preview line for a saved external room.
 *
 * Same `[uri, problem]` shape as zoomPreview, so the one preview pane
 * renders both without knowing which kind it is looking at. The dial
 * string is the registry's own, not one rebuilt here: a saved room was
 * already parsed, confirmed and canonicalised when it was registered, and
 * a second spelling of it invented in the browser is exactly what the
 * registry exists to stop.
 */
export function roomPreview(room) {
  if (!room || !room.destination) {
    return ["", "Pick a saved room — they are added on the schedule page."];
  }
  return [room.destination, ""];
}

// Bumped per call, so a slow answer for what was typed before never
// overwrites the preview of what is typed now.
let previewSeq = 0;

export async function updatePreview(rooms) {
  const mine = ++previewSeq;
  const connectKindEl = document.getElementById("connect-kind");
  if (!connectKindEl) return;
  const kind = connectKindEl.value;
  for (const span of document.querySelectorAll("#connect-form .dest-fields")) {
    span.classList.toggle("on", span.dataset.kind === kind);
  }
  const pane = document.getElementById("connect-preview");
  if (!pane) return;
  if (kind !== "zoom" && kind !== "room") {
    pane.textContent = "";
    pane.classList.remove("bad");
    return;
  }
  let uri, problem;
  if (kind === "room") {
    const pick = document.getElementById("connect-room");
    [uri, problem] = roomPreview((rooms || {})[pick ? pick.value : ""]);
  } else {
    [uri, problem] = await zoomPreview(zoomFields());
    if (mine !== previewSeq) return;
  }
  pane.textContent = problem || ("will dial  " + uri);
  pane.classList.toggle("bad", !!problem);
}
