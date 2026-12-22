// The Schedule tab's VMR panel, and the class form's VMR picker it feeds.
import { authFetch, describeFailure } from "../../api.js";
import { cell, actionButton } from "../../dom.js";
import { confirmAction, retireVmrGate } from "../../gate.js";
import { applyDestKind } from "./classes.js";

// The series form's alias picker is built from the same fetch that draws
// the table, so creating a VMR and then using it never needs a reload.
export let vmrs = [];
let suggestedAlias = "";

export async function reloadVmrs() {
  try {
    const r = await authFetch("/api/vmrs");
    const data = await r.json();
    vmrs = data.vmrs || [];
    var staleAlias = suggestedAlias;
    suggestedAlias = data.suggested_alias || "";
  } catch (e) { return; }

  const tbody = document.getElementById("vmr-rows");
  tbody.replaceChildren();
  vmrs.forEach(v => {
    const tr = document.createElement("tr");
    cell(tr, v.alias);
    cell(tr, v.name || "—");
    cell(tr, v.has_pin === null ? "—" : (v.has_pin ? "set" : "none"));
    const state = cell(tr, "");
    if (!v.managed) {
      state.textContent = "unmanaged";
      state.style.color = "var(--paused)";
      state.title = "Typed onto a class or created by an import. DL " +
                    "Sentinel keeps it alive but does not own it.";
    } else {
      state.textContent = v.provision_state;
      state.style.color = v.provision_state === "created" ? "var(--ok)"
                        : v.provision_state === "error" ? "var(--down)"
                        : "var(--warn)";
      if (v.provision_error) state.title = v.provision_error;
    }
    cell(tr, String(v.series));
    const actions = cell(tr, "");
    if (v.id !== null) {
      actions.appendChild(actionButton("Edit", "", () => editVmr(v)));
      actions.appendChild(actionButton("Retire", "btn-danger",
                                       () => retireVmr(v)));
    }
    tbody.appendChild(tr);
  });

  paintVmrPicker(currentSeriesAlias());
  // Saving or retiring a VMR repaints that picker under whatever the class
  // form is currently showing, which may be an external class. Re-derive
  // the panels from the kind afterwards so a repaint can never leave the
  // form in a state its own toggle did not choose.
  applyDestKind();
  // Re-arm the form with the next free number, but only while it is idle:
  // never overwrite an alias someone is typing, and never touch the
  // read-only field of a VMR being edited. The suggestion this pass
  // replaces counts as empty — after a save it is the number that was just
  // taken, so leaving it would offer a guaranteed 409.
  const aliasBox = document.getElementById("v-alias");
  const idle = !document.getElementById("v-id").value;
  if (idle && (!aliasBox.value || aliasBox.value === staleAlias)) {
    aliasBox.value = suggestedAlias;
  }
}

export function currentSeriesAlias() {
  const pick = document.getElementById("s-vmr-pick");
  if (pick.value && pick.value !== "__custom__") return pick.value;
  return document.getElementById("s-vmr").value;
}

// `selected` may name an alias that has no VMR row — an imported class, or
// one someone typed before this panel existed. That falls through to the
// custom field rather than being silently dropped on the next save.
export function paintVmrPicker(selected) {
  const pick = document.getElementById("s-vmr-pick");
  pick.innerHTML = "";
  const blank = document.createElement("option");
  blank.value = "";
  blank.textContent = "— pick a VMR —";
  pick.appendChild(blank);
  vmrs.forEach(v => {
    const opt = document.createElement("option");
    opt.value = v.alias;
    opt.textContent = v.name ? `${v.alias} — ${v.name}`
                             : `${v.alias} (unmanaged)`;
    pick.appendChild(opt);
  });
  const custom = document.createElement("option");
  custom.value = "__custom__";
  custom.textContent = "Other — type an alias…";
  pick.appendChild(custom);

  if (selected && vmrs.some(v => v.alias === selected)) {
    pick.value = selected;
  } else if (selected) {
    pick.value = "__custom__";
    document.getElementById("s-vmr").value = selected;
  } else {
    pick.value = "";
  }
  applyVmrPick();
}

// Shows or hides the type-an-alias box. Deliberately does **not** decide
// whether it is required: applyDestKind() is the single writer of every
// `required` on this form, driven by destinationPanels(). This function is
// reached by paintVmrPicker() during an ordinary VMR-list reload, which
// can happen while the form is showing an external class — and a repaint
// that set `required` on a hidden field would make Save do nothing at all.
export function applyVmrPick() {
  const custom = document.getElementById("s-vmr-pick").value === "__custom__";
  document.getElementById("s-vmr-custom").style.display = custom ? "" : "none";
  if (!custom) document.getElementById("s-vmr").value = "";
}

function editVmr(v) {
  document.getElementById("v-id").value = v.id;
  document.getElementById("v-name").value = v.name || "";
  const alias = document.getElementById("v-alias");
  alias.value = v.alias;
  alias.readOnly = true;
  document.getElementById("v-alias-hint").textContent =
    "The alias cannot be changed — classes on the calendar dial it. " +
    "Retire this VMR and create a new one instead.";
  // The PIN is never sent back to the browser. Blank means "leave it as
  // it is"; clearing one is the explicit button next to the field.
  document.getElementById("v-pin").value = "";
  document.getElementById("v-pin").placeholder =
    v.has_pin ? "(set — type to replace)" : "";
  document.getElementById("v-layout").value = v.host_view || "";
  document.getElementById("v-guest-layout").value = v.guest_view || "";
  document.getElementById("v-form-title").textContent = "Editing: " + v.alias;
  document.getElementById("v-cancel-edit").style.display = "";
  document.getElementById("vmr-form").scrollIntoView({behavior: "smooth"});
}

function resetVmrForm() {
  document.getElementById("vmr-form").reset();
  document.getElementById("v-id").value = "";
  const alias = document.getElementById("v-alias");
  alias.readOnly = false;
  document.getElementById("v-alias-hint").textContent =
    "Pre-filled with the next free number. Cannot be changed later — " +
    "classes already on the calendar dial it.";
  document.getElementById("v-pin").placeholder = "";
  document.getElementById("v-alias").value = suggestedAlias;
  document.getElementById("v-form-title").textContent = "Add / Edit VMR";
  document.getElementById("v-cancel-edit").style.display = "none";
}

async function saveVmr(e) {
  e.preventDefault();
  const msg = document.getElementById("v-msg");

  const idVal = document.getElementById("v-id").value;
  const pin = document.getElementById("v-pin").value.trim();
  const payload = {
    name: document.getElementById("v-name").value,
    host_view: document.getElementById("v-layout").value || null,
    guest_view: document.getElementById("v-guest-layout").value || null,
  };
  if (idVal) {
    payload.id = parseInt(idVal);
    // An empty PIN box on an edit means "unchanged", not "clear it" —
    // the field starts blank because the PIN is never sent to the page.
    if (pin) payload.pin = pin;
  } else {
    payload.alias = document.getElementById("v-alias").value;
    payload.pin = pin || null;
  }

  const r = await authFetch("/api/vmrs", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload),
  });
  if (!r.ok) {
    msg.textContent = await describeFailure(r, "Failed to save VMR.");
    return;
  }
  msg.textContent = idVal ? "Saved — the change reaches Pexip on the next "
                          + "scheduler pass."
                          : "Saved — provisioning on the next scheduler pass.";
  resetVmrForm();
  reloadVmrs();
}

async function retireVmr(v) {
  if (!confirmAction(retireVmrGate(v))) return;
  const r = await authFetch("/api/vmrs/" + v.id, {
    method: "DELETE",
  });
  if (!r.ok) { alert(await describeFailure(r, "Retire failed.")); return; }
  const data = await r.json();
  document.getElementById("v-msg").textContent = data.note || "Retired.";
  reloadVmrs();
}

export function wireVmrs() {
  document.getElementById("vmr-form").onsubmit = saveVmr;
  // applyDestKind, not applyVmrPick: picking "Other — type an alias…" is
  // what makes that box required, and requirements have one writer.
  document.getElementById("s-vmr-pick").addEventListener("change", applyDestKind);
  document.getElementById("v-cancel-edit").addEventListener("click", resetVmrForm);
}
