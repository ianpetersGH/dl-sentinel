/**
 * Warning gates for every control that can destroy, interrupt, or start
 * something.
 *
 * These controls are one click away from a live classroom, and none of them
 * is undone by clicking again: a dropped room is already off air, a resumed
 * series has already dialled. So the gate belongs to the *action*, not to the
 * button — each action function calls confirmAction() before its request,
 * and a second button wired to the same action later cannot ship ungated.
 * tests/test_static_js.py holds every destructive endpoint to that.
 *
 * Each gate names what it is about to act on and what happens to it — never
 * a bare "Are you sure?" — and anything touching a class that is on air says
 * so first. The builders below are the whole catalogue: one per action, pure,
 * so the wording can be tested without a browser.
 *
 * Deliberately NOT gated, and why:
 *   - Pause series: a class on air runs to its bell and disconnects normally;
 *     nothing is dropped. Resume is the dangerous half and is gated.
 *   - Resume monitoring (dashboard): starts polling a room, dials nothing.
 *   - Acknowledge alert: hides an alert; the durable row stays in the log.
 *   - Save on the class, VMR and external-room forms: an explicit submit of
 *     a form the operator has just filled in. The one hidden effect — an
 *     edit that unticks "paused" — goes through the resume gate.
 *   - Copy series: only pre-fills the form; nothing is saved.
 *   - Cancel occurrence / Extend class: the prompt() that asks for the
 *     reason / new end time is the gate.
 *   - Import commits: gated at their own call sites, which follow a dry run
 *     that already listed every row.
 */

const ON_AIR = "⚠ ON AIR NOW — this class is live in its rooms.";

/** The confirm() text for one action. */
export function gateMessage({action, effects = [], live = false}) {
  const lines = [];
  if (live) lines.push(ON_AIR, "");
  lines.push(action);
  const rest = effects.filter(Boolean);
  if (rest.length) lines.push("", ...rest);
  return lines.join("\n");
}

/**
 * Ask, and answer whether to go ahead. confirmFn is for tests; the page
 * gets the browser's confirm().
 */
export function confirmAction(spec, confirmFn) {
  const ask = confirmFn || globalThis.confirm;
  return Boolean(ask(gateMessage(spec)));
}

function roomList(names) {
  const list = (names || []).filter(Boolean);
  if (!list.length) return "";
  const shown = list.slice(0, 8).join(", ");
  const more = list.length > 8 ? ` and ${list.length - 8} more` : "";
  return `${list.length} room${list.length === 1 ? "" : "s"}: ${shown}${more}.`;
}

function plural(n, word) {
  return `${n} ${word}${n === 1 ? "" : "es"}`;
}

// -- schedule page ----------------------------------------------------------

export function deleteSeriesGate(s) {
  return {
    action: `Delete the class "${s.name}"?`,
    effects: [
      "Every upcoming class in this series is cancelled and Sentinel stops "
        + "dialling it. Past classes stay in the call log.",
      roomList(s.participants),
      "There is no undo on this page — it would have to be re-entered.",
    ],
  };
}

export function resumeSeriesGate(s) {
  return {
    action: `Resume "${s.name}" (${s.start_time}–${s.end_time})?`,
    effects: [
      "Sentinel starts dialling this class automatically again, including "
        + "any class later today that has not started yet.",
      roomList(s.participants),
      "If it was paused on purpose, leave it paused.",
    ],
  };
}

function classList(entries, describe) {
  const shown = entries.slice(0, 8).map(describe).join("; ");
  const more = entries.length > 8 ? `; and ${entries.length - 8} more` : "";
  return shown + more + ".";
}

/**
 * A no-school day for every district ("All") or one. `preview` is
 * the server's answer to "what would this do" — {cancelled, trimmed}, each
 * [{name, start_time, closed_rooms, open_rooms}] — or null when it could
 * not be fetched: the gate still asks, it just cannot say.
 */
export function addExceptionGate(date, district, reason, preview, until) {
  const all = !district || district === "All";
  const cancelled = preview ? preview.cancelled || [] : null;
  const trimmed = preview ? preview.trimmed || [] : [];
  const effects = [all
    ? "Every district — every scheduled class that day is cancelled."
    : `Only ${district}'s rooms are affected. A class needs two sites to `
      + "run: one left with fewer is cancelled, the rest run without "
      + `${district}.`];
  if (until && !all) {
    effects.push(`Delayed opening: only classes starting before ${until} `
      + `are affected; classes from ${until} on run as scheduled.`);
  }
  if (cancelled === null) {
    effects.push("(Could not check which classes are affected.)");
  } else if (!cancelled.length && !trimmed.length) {
    effects.push(all ? "No classes are scheduled that day yet."
                     : `No class that day has a room in ${district}.`);
  } else {
    if (cancelled.length) {
      effects.push(`${plural(cancelled.length, "class")} cancelled: `
        + classList(cancelled, c => `${c.name} ${c.start_time || ""}`.trim()));
    }
    if (trimmed.length) {
      effects.push(`${plural(trimmed.length, "class")} run without ${district}: `
        + classList(trimmed, t => `${t.name} ${t.start_time || ""} — still `
          + `dials ${(t.open_rooms || []).join(", ") || "its far end"}`));
    }
  }
  return {
    action: `Close ${all ? "every district" : district} on ${date}`
      + `${until && !all ? ` until ${until}` : ""}`
      + `${reason ? ` (${reason})` : ""}?`,
    effects,
  };
}

export function deleteExceptionGate(date, reason, isToday, district) {
  const all = !district || district === "All";
  return {
    action: `Remove the no-school day for ${all ? "every district" : district} `
      + `on ${date}${reason ? ` (${reason})` : ""}?`,
    effects: [
      all ? "Every class that day is put back on the schedule, and Sentinel "
            + "dials them automatically."
          : `${district}'s rooms go back into their classes that day, and `
            + "any class the closure called off is put back and dials "
            + "automatically.",
      isToday ? "That date is TODAY — classes that have not started yet "
        + "will dial at their start time." : "",
    ],
  };
}

/** start is the display time ("08:30"); the calendar holds minutes. */
export function restoreOccurrenceGate(occ, start, isToday) {
  return {
    action: `Restore "${occ.name}" on ${occ.date}?`,
    effects: [
      `It goes back on the schedule and Sentinel dials its rooms at `
        + `${start}.`,
      isToday ? "That is TODAY." : "",
    ],
  };
}

export function endOccurrenceGate(occ) {
  return {
    live: true,
    action: `End "${occ.name}" now?`,
    effects: ["Every room is disconnected. The class does not restart."],
  };
}

export function retireVmrGate(v) {
  const n = v.series || 0;
  return {
    action: `Retire VMR ${v.alias}${v.name ? ` (${v.name})` : ""}?`,
    effects: [
      "It is deleted from the Pexip Management Node.",
      n ? `${plural(n, "class")} still point at it.` : "",
    ],
  };
}

export function deleteExternalRoomGate(room) {
  return {
    action: `Delete external room "${room.name}"?`,
    effects: [
      "It is removed outright. Classes that already ran keep the address "
        + "they actually dialled.",
    ],
  };
}

// -- class board ------------------------------------------------------------

export function endClassGate(cls) {
  return {
    live: true,
    action: `End "${cls.name}" now?`,
    effects: [
      "Every room is disconnected. The class does not restart.",
      roomList((cls.legs || []).filter(l => !l.closed).map(l => l.device_name)),
    ],
  };
}

export function dropRoomGate(cls, leg) {
  const others = (cls.legs || []).filter(
    l => l.device_name !== leg.device_name && l.leg_state === "connected").length;
  return {
    live: true,
    action: `Drop ${leg.device_name} from "${cls.name}"?`,
    effects: [
      `It is hung up now. The class keeps running for the other `
        + `${others} connected room${others === 1 ? "" : "s"}.`,
      "It is not reconnected automatically — Re-dial or Pull in brings it "
        + "back.",
    ],
  };
}

/** Only a connected room needs this: re-dialling one that is off air
 *  interrupts nothing. */
export function redialConnectedGate(cls, leg, how) {
  return {
    live: true,
    action: `${leg.device_name} is connected to "${cls.name}" right now. `
      + `${how}?`,
    effects: [
      "It is hung up first and dialled again, so it drops off air for a "
        + "moment — and stays off if the new dial fails.",
    ],
  };
}

export function pullInConnectedGate(cls, leg) {
  return {
    live: true,
    action: `${leg.device_name} is already connected to "${cls.name}". `
      + "Have Pexip ring it anyway?",
    effects: [
      "The codec is rung while it is in this call, which can interrupt it.",
    ],
  };
}

// -- dashboard --------------------------------------------------------------

export function disconnectSessionGate(s) {
  if (s.state === "disconnect_failed") return {
    live: true,
    action: `Retry unconfirmed hangups for session #${s.id}?`,
    effects: [
      "Only calls still identified as belonging to this session are hung up.",
      "Newer calls are left alone. Unreadable rooms remain unconfirmed.",
      roomList((s.legs || []).map(l => l.device_name)),
    ],
  };
  return {
    live: true,
    action: `Disconnect session #${s.id} (⇄ ${s.destination_label || s.destination})?`,
    effects: [
      "Every room in it is hung up now.",
      roomList((s.legs || []).map(l => l.device_name)),
    ],
  };
}

export function connectBusyGate(busy, destination) {
  return {
    action: `Connect to ${destination || "this destination"} anyway?`,
    effects: [
      `Already in a call: ${busy.join(", ")}.`,
      "Dialling out from a room that is in a call can drop or hold the call "
        + "it is in — if that is a class, the class loses the room.",
    ],
  };
}
