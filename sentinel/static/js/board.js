/**
 * Class Board logic for DL Sentinel UI.
 */
import { duration } from "./dates.js";
import { el } from "./dom.js";
import { STATUS_COLOR, LEG_COLOR, authFetch } from "./api.js";
import { stackedBadges } from "./alerts.js";
import { confirmAction, endClassGate, dropRoomGate, redialConnectedGate, pullInConnectedGate } from "./gate.js";

export function agreementNote(leg) {
  if (leg.leg_state === "connected" && leg.device_status && leg.device_status !== "IN_CALL") {
    return `poller sees ${leg.device_status}`;
  }
  if (leg.leg_state === "connected" && leg.pexip_verified === false) {
    return "not confirmed by Pexip";
  }
  return null;
}

/**
 * The readiness pill's text.
 *
 * Once the rooms have joined, it says so positively (connected to this
 * class's own destination) rather than "no problems".
 */
export function readyLabel(cls) {
  const ready = (cls || {}).readiness || {};
  if (!ready.ready) return `⚠ ${(ready.reasons || []).join("; ") || "not ready"}`;
  const connected = (ready.connected_rooms || []).length;
  const total = (ready.rooms || []).length;
  if (!connected) return "✔ no problems";
  if (connected === total)
    return total === 1 ? "✔ room connected" : `✔ all ${total} rooms connected`;
  return `✔ ${connected} of ${total} rooms connected`;
}

/** The first line of the readiness pill's tooltip. */
export function readyDetail(cls, dest) {
  const ready = (cls || {}).readiness || {};
  if (!ready.ready) return (ready.reasons || []).join("; ") || "Class readiness is not confirmed.";
  const connected = (ready.connected_rooms || []).length;
  const total = (ready.rooms || []).length;
  if (!connected)
    return "No problems detected: every room is up, free and in config, and the VMR exists.";
  const where = (dest && dest.text) ? ` to ${dest.text}` : "";
  const who = (ready.connected_rooms || []).join(", ");
  return connected === total
    ? `Every room is connected${where}: ${who}.`
    : `Connected${where}: ${who}. The rest are up and free, and not yet in the call.`;
}

/**
 * The destination line on a class card: `{text, title}`.
 *
 * A direct-external class shows the bridge's registered name, and the title
 * says what Pexip cannot do for it. A bridged class resolves to `vmr` and
 * renders as a VMR class. Fallbacks: room name, dial string, then a class
 * whose registry row was deleted.
 */
export function classDestination(cls) {
  const c = cls || {};
  if (c.transport === "room_pair") {
    return {text: "Room-pair fallback", title: `Original destination: ${c.destination_label || c.vmr_alias || ""}. Return to normal requires a reviewed action.`};
  }
  const alias = c.vmr_alias || "";
  if (c.destination_kind !== "external") {
    return {text: c.destination_label || (alias ? `VMR ${alias}` : ""),
            title: ""};
  }
  const gives_up = "Pexip cannot pull a room in or confirm who joined; "
                 + "quality figures come from each room's codec.";
  if (c.external_room || c.destination_label) {
    return {
      text: c.external_room || c.destination_label,
      title: ["This class dials somebody else's bridge directly — no VMR of "
              + "ours is involved.",
              c.destination_label && `Each room dials ${c.destination_label}.`,
              gives_up].filter(Boolean).join("\n"),
    };
  }
  return {
    text: "external bridge",
    title: "This class dials somebody else's bridge directly — no VMR of "
         + "ours is involved.\nThe room it was booked on is no longer "
         + "registered, so nothing here can say what it dials. Check the "
         + "External rooms panel on the schedule page.\n" + gives_up,
  };
}

export function setBoardMsg(text, bad) {
  const node = document.getElementById("board-msg");
  if (!node) return;
  node.textContent = text;
  node.classList.toggle("bad", !!bad);
}

export async function postBoardAction(url, okMsg, refreshFn, body) {
  setBoardMsg("");
  const init = { method: "POST" };
  if (body) {
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify(body);
  }
  const r = await authFetch(url, init);
  if (!r.ok) {
    let detail = `request failed (${r.status})`;
    try { detail = (await r.json()).description || detail; } catch (e) {}
    setBoardMsg(detail, true);
    return false;
  }
  setBoardMsg(okMsg);
  if (refreshFn) setTimeout(refreshFn, 800);
  return true;
}

export async function endClass(cls, refreshFn, confirmFn) {
  if (!confirmAction(endClassGate(cls), confirmFn)) return;
  setBoardMsg(`Ending ${cls.name}…`);
  let r, body;
  try {
    r = await authFetch(`/api/board/occurrences/${cls.occurrence_id}/end`, {
      method: "POST",
    });
    body = await r.json();
  } catch (e) {
    setBoardMsg("Lost contact with the Sentinel service — check the rooms by hand.", true);
    return;
  }
  if (!r.ok) {
    setBoardMsg(body.description || `request failed (${r.status})`, true);
    return;
  }
  const failures = body.failures || [];
  if (failures.length) {
    const rooms = failures.map(f => `${f.device_name} (${f.error})`).join("; ");
    setBoardMsg(`${cls.name}: could not confirm teardown of ${rooms}. Check those rooms are off air.`, true);
  } else {
    setBoardMsg(`${cls.name} ended — every room confirmed off air.`);
  }
  if (refreshFn) setTimeout(refreshFn, 800);
}

export async function reviewFallback(cls, action, refreshFn, confirmFn = window.confirm) {
  const base = `/api/board/occurrences/${cls.occurrence_id}/fallback`;
  try {
    const prepared = await authFetch(`${base}/prepare`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action}),
    });
    const plan = await prepared.json();
    if (!prepared.ok) throw new Error(plan.description || "Could not prepare fallback");
    const route = plan.route || {};
    const text = action === "normal"
      ? `Return ${cls.name} to its scheduled destination?`
      : `${cls.name}: ${route.caller} (${route.caller_address}) will call ${route.callee} (${route.callee_address}) through the ${route.path} route.\nVerified ${route.verified_at}: ${route.evidence}`;
    if (!confirmFn(`${text}\n\n${plan.network_note}\n\nCurrent owned calls must finish cleanup before the new call starts. Continue?`)) return;
    const applied = await authFetch(`${base}/apply`, {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(plan),
    });
    let job = await applied.json();
    if (!applied.ok) throw new Error(job.description || "Could not apply fallback plan");
    setBoardMsg("Transition accepted; waiting for cleanup and both room identities.");
    while (job.status === "running") {
      await new Promise(resolve => setTimeout(resolve, 500));
      const response = await authFetch(`/api/agent/jobs/${job.id}`);
      if (!response.ok) throw new Error("Could not read transition result; check the board before retrying");
      job = await response.json();
    }
    if (job.status !== "succeeded") throw new Error(job.error?.message || "Transition failed");
    if (!job.result?.ok) throw new Error(`Transition finished with ${job.result?.state || "unknown"} call state; inspect the room legs`);
    setBoardMsg(action === "normal" ? "Both rooms connected to the scheduled destination." : "Both room-pair call identities confirmed connected.");
  } catch (error) {
    setBoardMsg(error.message || "Transition failed", true);
  } finally {
    if (refreshFn) refreshFn();
  }
}

/** Drop one room from a live class (gated here, not at the button). */
export function dropRoom(cls, leg, refreshFn, confirmFn) {
  if (!confirmAction(dropRoomGate(cls, leg), confirmFn)) return false;
  return postBoardAction(
    `/api/sessions/${cls.session_id}/legs/${encodeURIComponent(leg.device_name)}/disconnect`,
    `Dropped ${leg.device_name}.`, refreshFn);
}

/**
 * Re-dial one room, optionally switching how it is placed. A room
 * that is connected is hung up first (orchestrator.redial_leg), so that
 * case — and only that one — is gated.
 */
export function redialRoom(cls, leg, refreshFn, direction, confirmFn) {
  const how = direction === "codec" ? "Re-dial it via its codec" : "Re-dial it";
  if (leg.leg_state === "connected"
      && !confirmAction(redialConnectedGate(cls, leg, how), confirmFn)) return false;
  const url =
    `/api/sessions/${cls.session_id}/legs/${encodeURIComponent(leg.device_name)}/redial`;
  return direction
    ? postBoardAction(url, `${leg.device_name} is dialling in from its codec…`,
                      refreshFn, { direction })
    : postBoardAction(url, `Re-dialling ${leg.device_name}…`, refreshFn);
}

/** Pexip dials the room. Nothing is hung up, but ringing a connected codec
 *  can interrupt the call it is in. */
export function pullInRoom(cls, leg, refreshFn, confirmFn) {
  if (leg.leg_state === "connected"
      && !confirmAction(pullInConnectedGate(cls, leg), confirmFn)) return false;
  return postBoardAction(
    `/api/sessions/${cls.session_id}/legs/${encodeURIComponent(leg.device_name)}/dialout`,
    `Pexip is dialling ${leg.device_name}…`, refreshFn);
}

/**
 * Ask for the class's new absolute end time (seeded with the current one)
 * and send it. The server's refusal text is shown verbatim.
 */
export async function extendClass(cls, refreshFn, promptFn) {
  const ask = promptFn || window.prompt;
  const answer = ask(`"${cls.name}" currently ends at ${cls.end_time}`
    + (cls.extended_by_sec ? ` (extended by ${Math.round(cls.extended_by_sec / 60)} min)` : "")
    + `.\nNew end time (HH:MM), at most `
    + `${Math.round((cls.extension_cap_sec || 0) / 60)} min past `
    + `${cls.scheduled_end_time}:`, cls.end_time);
  if (answer === null) return;
  const endTime = answer.trim();
  if (!endTime) return;

  setBoardMsg(`Extending ${cls.name}…`);
  let r, body;
  try {
    r = await authFetch(`/api/board/occurrences/${cls.occurrence_id}/extend`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ end_time: endTime }),
    });
    body = await r.json();
  } catch (e) {
    setBoardMsg("Lost contact with the Sentinel service — the class still ends at its current time.", true);
    return;
  }
  if (!r.ok) {
    setBoardMsg(body.description || `request failed (${r.status})`, true);
    return;
  }
  setBoardMsg(`${cls.name} now runs until ${body.end_time}.`);
  if (refreshFn) setTimeout(refreshFn, 800);
}

export function legRow(cls, leg, refreshFn) {
  const tr = document.createElement("tr");

  const nameTd = document.createElement("td");
  if (leg.ip) {
    const a = document.createElement("a");
    a.href = (leg.port === 443 ? "https://" : "http://") + leg.ip;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = leg.device_name;
    a.title = `Open ${leg.device_name} web UI (${leg.ip})`;
    nameTd.appendChild(a);
  } else {
    nameTd.textContent = leg.device_name;
  }
  // An external site is not a room of ours and has no room page.
  if (!leg.external) {
    const diag = document.createElement("a");
    diag.href = "/room/" + encodeURIComponent(leg.device_name);
    diag.textContent = " ⓘ";
    diag.className = "room-link";
    diag.title = `Troubleshoot ${leg.device_name}: 30-day history, its classes, and its config`;
    nameTd.appendChild(diag);
  }
  // A room in the call twice, or in another call too; the calls it names
  // on hover. Sentinel only flags them; it never hangs one up.
  for (const badge of stackedBadges(leg.stacked_calls)) {
    const b = el("span", badge.title, badge.className);
    b.title = badge.detail;
    nameTd.appendChild(b);
  }
  // A Zoom-bound room: whether Zoom has it in the meeting (#373). Zoom's
  // own words go in as text.
  for (const badge of stackedBadges(leg.zoom_far_end)) {
    const b = el("span", badge.title, badge.className);
    b.title = badge.detail;
    nameTd.appendChild(b);
  }
  tr.appendChild(nameTd);

  // An external site has no school: show what it is instead.
  tr.appendChild(el("td", leg.external
    ? (leg.destination_label || "external site")
    : (leg.school || "—"), "muted"));

  const state = el("td", leg.leg_state || "—");
  state.style.color = LEG_COLOR[leg.leg_state] || "var(--text)";
  if (leg.dial_direction) {
    state.title = leg.dial_direction === "pexip" ? "Pexip dial-out" : "codec dial";
  }
  tr.appendChild(state);

  tr.appendChild(el("td", leg.device_status || "—", "muted"));
  tr.appendChild(el("td", duration(leg.duration_sec)));

  const quality = el("td", leg.quality_flag
    ? (leg.max_packet_loss_pct !== null && leg.max_packet_loss_pct !== undefined
        ? `${leg.quality_flag} (${leg.max_packet_loss_pct.toFixed(1)}%)`
        : leg.quality_flag)
    : "—");
  if (leg.quality_flag === "degraded") quality.style.color = "var(--warn)";
  tr.appendChild(quality);

  const sug = leg.suggested_action || {};
  const note = agreementNote(leg) || leg.error || leg.note || (sug.action ? sug.why : "") || "";
  const noteCell = el("td", note, agreementNote(leg) ? "disagree" : "muted");
  if (sug.why) noteCell.title = sug.why;
  tr.appendChild(noteCell);

  const actions = el("td");
  const live = cls.session_id !== null && cls.session_id !== undefined;

  const viaPexip = leg.dial_direction === "pexip";

  const redial = el("button", "Re-dial");
  redial.disabled = !live || sug.action === "wait";
  if (sug.action === "redial") redial.className = "btn-primary";
  if (sug.action === "check_network") redial.title = "Codec off air; Re-dial will not succeed";
  else if (leg.dial_direction && !leg.external) {
    redial.title = viaPexip
      ? "Have Pexip dial this room again (how this leg was placed)"
      : "Have the codec dial in again (how this leg was placed)";
  }
  redial.addEventListener("click", () => redialRoom(cls, leg, refreshFn));
  actions.appendChild(redial);

  // Switch a Pexip-dialled leg to codec dial-in for the rest of the class,
  // without touching the global dial_direction.
  if (viaPexip && !leg.external) {
    const viaCodec = el("button", "Re-dial via codec");
    viaCodec.disabled = !live || sug.action === "wait";
    viaCodec.title = "Switch this room to dialling in from its codec for the "
                   + "rest of the class, and dial now";
    viaCodec.addEventListener("click", () => redialRoom(cls, leg, refreshFn, "codec"));
    actions.appendChild(viaCodec);
  }

  const pull = el("button", "Pull in");
  const pullBlocked = sug.blocked_reason;
  // An external site has no codec: blocked_reason disables Pull in.
  pull.disabled = !live || !!pullBlocked || sug.action === "wait";
  pull.title = pullBlocked ? `Pull in unavailable: ${pullBlocked}` : "Have Pexip dial this room";
  if (sug.action === "dialout") pull.className = "btn-primary";
  pull.addEventListener("click", () => pullInRoom(cls, leg, refreshFn));
  actions.appendChild(pull);

  const drop = el("button", "Drop", "btn-danger");
  drop.disabled = !live || leg.leg_state !== "connected" || !!leg.external;
  if (leg.external) {
    drop.title = "An external site cannot be dropped from here — end the "
               + "class, or have the far end leave";
  }
  drop.addEventListener("click", () => dropRoom(cls, leg, refreshFn));
  actions.appendChild(drop);

  // A room a district closure left out is listed but not in the call.
  if (leg.closed) {
    tr.classList.add("closed");
    actions.querySelectorAll("button").forEach(b => {
      b.disabled = true;
      b.title = `${leg.note || "District closed"} — not in today's class`;
    });
  }

  tr.appendChild(actions);
  if (cls.transport === "room_pair") {
    actions.replaceChildren(el("span", `${leg.peer_role || "room"}: use whole-class fallback controls`));
  }
  return tr;
}

/**
 * Whether the class has reached its current end, extension included; the
 * server refuses an Extend from then on.
 */
export function pastEnd(cls, now) {
  const end = Date.parse((cls || {}).ends_at);
  return !Number.isNaN(end) && now >= end;
}

export function classCard(cls, liveStatuses, refreshFn, now = Date.now()) {
  const card = el("div", null, "class-card");
  const head = el("div", null, "class-head");
  head.appendChild(el("h2", cls.name));

  const status = el("span", cls.status, "pill");
  status.style.color = STATUS_COLOR[cls.status] || "var(--text)";
  head.appendChild(status);

  const times = el("span", `${cls.start_time}–${cls.end_time}`, "muted");
  if (cls.extended_by_sec) {
    // The scheduled end is worth keeping visible: "why is this room still on
    // air at 10:20" is the question an extension creates.
    times.textContent += ` (+${Math.round(cls.extended_by_sec / 60)}m)`;
    times.title = `Scheduled to end at ${cls.scheduled_end_time}; extended to ${cls.end_time}.`;
  }
  head.appendChild(times);
  const dest = classDestination(cls);
  const destSpan = el("span", dest.text, "muted");
  if (dest.title) destSpan.title = dest.title;
  head.appendChild(destSpan);
  head.appendChild(el("span", cls.running ? "in progress" : "not started", "muted"));
  if ((cls.closed_rooms || []).length) {
    const short = el("span", `without ${cls.closed_rooms.length} closed `
      + `room${cls.closed_rooms.length === 1 ? "" : "s"}`, "pill ready-warn");
    short.title = `${cls.closure_note || "District closed"}: `
      + cls.closed_rooms.join(", ");
    head.appendChild(short);
  }

  // The light answers "is anything known to be wrong"; it never claims the
  // rooms are reachable, which only dialling them could establish.
  const ready = cls.readiness || {};
  const reasons = ready.reasons || [];
  const warnings = ready.dialout_warnings || [];
  const readySpan = el("span", readyLabel(cls), "pill " + (ready.ready ? "ready-ok" : "ready-warn"));
  readySpan.title = ready.ready
    ? [readyDetail(cls, dest),
       ready.dialout_state === "verified"
         ? "Dial-out to every room was verified by a recent probe."
         : "Dial-out has not been verified — no room has been probed recently.",
       ...warnings].join("\n")
    : [...reasons, ...warnings].join("\n");
  head.appendChild(readySpan);

  const extend = el("button", "Extend…");
  extend.style.marginLeft = "auto";
  const capped = (cls.extended_by_sec || 0) >= (cls.extension_cap_sec || 0);
  const over = pastEnd(cls, now);
  extend.disabled = !liveStatuses.includes(cls.status) || capped || over;
  if (!liveStatuses.includes(cls.status))
    extend.title = `This class is ${cls.status}, not running.`;
  else if (over)
    extend.title = "Class is past its end — it is being hung up.";
  else if (capped)
    extend.title = `Already extended by the maximum `
                 + `${Math.round((cls.extension_cap_sec || 0) / 60)} minutes.`;
  else
    extend.title = "Push this class's end time back — the rooms stay on air until then";
  extend.addEventListener("click", () => extendClass(cls, refreshFn));
  head.appendChild(extend);

  const end = el("button", "End class", "btn-danger");
  end.disabled = !liveStatuses.includes(cls.status);
  if (end.disabled)
    end.title = `This class is ${cls.status}, not running.`;
  else if (cls.status === "failed")
    end.title = "The dial failed, but a room may still be connected — this hangs up anything that is.";
  end.addEventListener("click", () => endClass(cls, refreshFn));
  head.appendChild(end);
  const fallback = el("button", cls.transport === "room_pair" ? "Retry room pair" : "Review room-pair fallback");
  fallback.disabled = !liveStatuses.includes(cls.status) || !cls.fallback?.ready
    || (cls.transport === "room_pair" && cls.session_state === "active");
  fallback.title = (cls.fallback?.reasons || []).join("; ") || cls.fallback?.network_note || "";
  fallback.addEventListener("click", () => reviewFallback(cls, "room_pair", refreshFn));
  head.appendChild(fallback);
  if (cls.transport === "room_pair") {
    const normal = el("button", "Return to normal");
    normal.disabled = cls.session_state === "connecting";
    normal.addEventListener("click", () => reviewFallback(cls, "normal", refreshFn));
    head.appendChild(normal);
  }
  card.appendChild(head);

  const table = document.createElement("table");
  const thead = document.createElement("thead");
  const hrow = document.createElement("tr");
  ["Room", "School", "Leg", "Poller", "Duration", "Quality", "Detail", "Actions"]
    .forEach(h => hrow.appendChild(el("th", h)));
  thead.appendChild(hrow);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  cls.legs.forEach(leg => tbody.appendChild(legRow(cls, leg, refreshFn)));
  table.appendChild(tbody);
  card.appendChild(table);
  return card;
}
