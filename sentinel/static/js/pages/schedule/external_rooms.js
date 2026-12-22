// The Schedule tab's external-rooms panel: the registry of bridges that
// are not ours, add (paste, check, save) and delete only.
import { authFetch, describeFailure } from "../../api.js";
import { cell, actionButton } from "../../dom.js";
import { externalRoomLabel, externalRoomBody, effectiveDomain } from "../../schedule.js";
import { confirmAction, deleteExternalRoomGate } from "../../gate.js";

// The registry of bridges that are not ours. Add and delete only on this
// page: a meeting that moves is a new room, and the old one is deleted.
export let externalRooms = [];
export let externalRoomsById = {};

// What the paste box has been through, and the gate on saving: nothing is
// stored until the operator has seen the address split into its parts.
//   unchecked — nothing to save yet
//   confirmed — the parser read it; the four boxes hold what it found
//   raw       — not a Zoom address, so it is saved exactly as pasted
//   bad       — a Zoom address the parser refused; `error` says why
let extEntry = {state: "unchecked", paste: "", parts: {}, parsed: {}, error: ""};

export async function reloadExternalRooms() {
  try {
    const r = await authFetch("/api/external-destinations");
    if (!r.ok) return;
    const data = await r.json();
    externalRooms = data.external_destinations || [];
  } catch (e) { return; }
  externalRoomsById = {};
  externalRooms.forEach(room => { externalRoomsById[room.id] = room; });

  const tbody = document.getElementById("ext-rows");
  tbody.replaceChildren();
  externalRooms.forEach(room => {
    const tr = document.createElement("tr");
    cell(tr, room.name);
    // Spelled out in full, passcode and host key included.
    const dials = cell(tr, room.destination_label || room.destination);
    dials.title = room.destination;
    const count = cell(tr, String(room.series));
    if (room.series) {
      count.title = "Deleting is refused while an active class dials this "
                  + "room. Repoint or retire those classes first.";
    }
    const actions = cell(tr, "");
    actions.appendChild(actionButton("Del", "btn-danger",
                                     () => deleteExternalRoom(room)));
    tbody.appendChild(tr);
  });
  paintExtPicker(document.getElementById("s-ext-pick").value);
}

export function paintExtPicker(selected) {
  const pick = document.getElementById("s-ext-pick");
  pick.innerHTML = "";
  const blank = document.createElement("option");
  blank.value = "";
  blank.textContent = externalRooms.length ? "— pick a room —"
                                           : "— none saved yet —";
  pick.appendChild(blank);
  externalRooms.forEach(room => {
    const opt = document.createElement("option");
    opt.value = String(room.id);
    opt.textContent = externalRoomLabel(room);
    pick.appendChild(opt);
  });
  const wanted = selected === null || selected === undefined ? "" : String(selected);
  pick.value = externalRooms.some(r => String(r.id) === wanted) ? wanted : "";
}

async function deleteExternalRoom(room) {
  if (!confirmAction(deleteExternalRoomGate(room))) return;
  const r = await authFetch("/api/external-destinations/" + room.id, {
    method: "DELETE",
  });
  const msg = document.getElementById("x-msg");
  if (!r.ok) {
    // A 409 here names the classes still dialling this room — the refusal
    // that stands in for the soft-delete flag the registry deliberately
    // does not have. Worth showing as the server wrote it: "failed" alone
    // would leave the operator with no idea what to do next.
    msg.textContent = await describeFailure(r, "Could not delete that room.");
    return;
  }
  msg.textContent = `Deleted ${room.name}.`;
  reloadExternalRooms();
}

function resetExtCheck() {
  extEntry = {state: "unchecked", paste: "", parts: {}, parsed: {}, error: ""};
  document.getElementById("x-parts").style.display = "none";
  document.getElementById("x-dials").textContent = "";
}

// The first half of paste-and-confirm: the server splits the
// string, nothing is saved, and the operator gets to look at the parts.
async function checkExternalPaste() {
  const paste = document.getElementById("x-paste").value.trim();
  const msg = document.getElementById("x-msg");
  msg.textContent = "";
  if (!paste) {
    resetExtCheck();
    msg.textContent = "Paste the address they sent first.";
    return;
  }
  let r;
  try {
    r = await authFetch("/api/external-destinations/parse", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({destination: paste}),
    });
  } catch (e) {
    msg.textContent = "Lost contact with the Sentinel service.";
    return;
  }
  if (!r.ok) {
    // The refusal says whether the paste was a Zoom address at all: the
    // server's rule, not a second copy of it here.
    const refusal = await r.json().catch(() => ({}));
    const detail = refusal.description || "That address could not be read.";
    if (refusal.zoom) {
      // A Zoom address the parser refuses is a typo in a Zoom address.
      // Saving it anyway stores something that looks right and never
      // connects — the exact failure the confirm step exists to catch.
      extEntry = {state: "bad", paste, parts: {}, parsed: {}, error: detail};
      document.getElementById("x-parts").style.display = "none";
      msg.textContent = detail;
      return;
    }
    // Not Zoom's at all: a partner's SIP bridge or a Teams CVI, which the
    // registry is deliberately general enough to hold. The server
    // validates it loosely and stores it as it stands.
    extEntry = {state: "raw", paste, parts: {}, parsed: {}, error: ""};
    document.getElementById("x-parts").style.display = "none";
    msg.textContent = detail + " Not a Zoom address — it will be saved "
                    + "exactly as pasted.";
    return;
  }
  const parsed = await r.json();
  // `parts` is what the boxes hold and the operator may edit; `parsed` is
  // what the parser said and is kept alongside, because an emptied Domain
  // box must fall back to the host that was pasted rather than to the
  // server's default — see effectiveDomain.
  const found = {
    meeting_id: parsed.meeting_id || "",
    passcode: parsed.passcode || "",
    host_key: parsed.host_key || "",
    domain: parsed.domain || "",
  };
  extEntry = {state: "confirmed", paste, error: "",
              parts: {...found}, parsed: found};
  document.getElementById("x-meeting").value = extEntry.parts.meeting_id;
  document.getElementById("x-pass").value = extEntry.parts.passcode;
  document.getElementById("x-hostkey").value = extEntry.parts.host_key;
  document.getElementById("x-domain").value = extEntry.parts.domain;
  document.getElementById("x-parts").style.display = "";
  document.getElementById("x-dials").textContent =
    `Will dial ${parsed.destination} — check each box against their mail. `
    + "A passcode sitting in the host key box is the mistake this catches.";
}

// The boxes are editable so that a part in the wrong one can be moved
// without re-pasting; the address is rebuilt from them by the server on
// save, so the line above stops claiming to know what will be dialled.
function readExtParts() {
  extEntry.parts = {
    meeting_id: document.getElementById("x-meeting").value.trim(),
    passcode: document.getElementById("x-pass").value.trim(),
    host_key: document.getElementById("x-hostkey").value.trim(),
    domain: document.getElementById("x-domain").value.trim(),
  };
  // Naming the host it will be saved on, because that is the one part the
  // operator can leave blank and still get a working-looking address: the
  // "Will dial …" line is gone once the boxes are touched, and a silently
  // defaulted domain would otherwise never be seen at all.
  document.getElementById("x-dials").textContent =
    "Edited — the address is rebuilt from these four boxes when you save, "
    + `on ${effectiveDomain(extEntry)}.`;
}

function resetExternalForm() {
  document.getElementById("ext-form").reset();
  resetExtCheck();
}

async function saveExternalRoom(e) {
  e.preventDefault();
  const msg = document.getElementById("x-msg");
  if (extEntry.state === "bad") { msg.textContent = extEntry.error; return; }
  const built = externalRoomBody(document.getElementById("x-name").value,
                                 extEntry);
  if (built.error) { msg.textContent = built.error; return; }

  const r = await authFetch("/api/external-destinations", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(built.body),
  });
  if (!r.ok) {
    msg.textContent = await describeFailure(r, "Failed to save that room.");
    return;
  }
  resetExternalForm();
  msg.textContent = "Saved — it is now on the class form and in Connect Now.";
  reloadExternalRooms();
}

export function wireExternalRooms() {
  document.getElementById("ext-form").onsubmit = saveExternalRoom;
  document.getElementById("x-check").addEventListener("click", checkExternalPaste);
  document.getElementById("x-cancel").addEventListener("click", () => {
    resetExternalForm();
    document.getElementById("x-msg").textContent = "";
  });
  document.getElementById("x-paste").addEventListener("input", () => {
    // A changed paste has not been confirmed, whatever the last one was.
    resetExtCheck();
    document.getElementById("x-msg").textContent = "";
  });
  for (const id of ["x-meeting", "x-pass", "x-hostkey", "x-domain"]) {
    document.getElementById(id).addEventListener("input", readExtParts);
  }
}
