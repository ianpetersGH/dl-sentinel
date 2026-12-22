// The Schedule tab's Import a Term panel: course export or CSV template,
// dry-run first, then commit with the dry-run's token.
import { authFetch } from "../../api.js";
import { cell, actionButton } from "../../dom.js";
import { reloadSeries } from "./classes.js";

// -- Import a Term ----------------------------------------------------
//
// One panel, two sources: the course export (the default) and the
// hand-filled spreadsheet template. Commit needs the dry-run's
// confirm_token, which belongs to one source, file and set of options;
// changing any of them throws the dry-run away.
const IMPORT_SOURCE_KEY = "sentinel.schedule.importSource";
let importSource = "junction";
let importConfirmToken = null;
// Bumped by every change that throws a dry-run away, so an answer that
// arrives after the file, source or options changed is dropped instead of
// re-enabling Commit for what is no longer on screen.
let importGeneration = 0;

function importMsg(text) { document.getElementById("imp-msg").textContent = text; }

function clearDryRun() {
  importGeneration += 1;
  importConfirmToken = null;
  document.getElementById("imp-commit").disabled = true;
  renderImportRows([]);
  renderJunctionRows([]);
  renderUnresolvedSites([]);
  importMsg("");
}

function setImportSource(source, remember) {
  importSource = source === "csv" ? "csv" : "junction";
  document.querySelectorAll("#imp-source button").forEach(b => {
    const on = b.dataset.source === importSource;
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
  });
  document.querySelectorAll("[data-for]").forEach(node => {
    node.style.display = node.dataset.for === importSource ? "" : "none";
  });
  clearDryRun();
  if (remember) {
    try { localStorage.setItem(IMPORT_SOURCE_KEY, importSource); }
    catch (e) { /* private mode: the choice just will not persist */ }
  }
}

function junctionQuery(path) {
  const hide = document.getElementById("j-hide-proposed").checked;
  return hide ? `${path}?include_proposed=false` : path;
}

// POST the chosen file (plus `extra` form fields) to `path`. The course
// export importer's options ride on the query string.
async function uploadImport(path, extra) {
  const fileInput = document.getElementById("imp-file");
  if (!fileInput.files.length) {
    importMsg(importSource === "junction" ? "Choose the export file first."
                                          : "Choose a CSV file first.");
    return null;
  }
  const form = new FormData();
  form.append("file", fileInput.files[0]);
  if (extra) Object.entries(extra).forEach(([k, v]) => form.append(k, v));

  const url = importSource === "junction" ? junctionQuery(path) : path;
  const r = await authFetch(url, {method: "POST", body: form});
  let body = {};
  try { body = await r.json(); } catch (e) {}
  if (!r.ok && r.status !== 409) {
    importMsg(body.description || body.file_error || `request failed (${r.status})`);
    return null;
  }
  return body;
}

function renderImportRows(rows) {
  const table = document.getElementById("i-results");
  const tbody = document.getElementById("i-rows");
  tbody.replaceChildren();
  if (!rows || !rows.length) { table.style.display = "none"; return; }
  table.style.display = "";
  const rowColor = {would_create: "var(--ok)", would_conflict: "var(--warn)", invalid: "var(--down)"};
  rows.forEach(row => {
    const tr = document.createElement("tr");
    cell(tr, row.row);
    const status = cell(tr, row.status);
    status.style.color = rowColor[row.status] || "var(--text)";
    cell(tr, row.name || "");
    // The alias the server allocated for a bridged external row; a
    // conflict against it names that number.
    const allocated = row.vmr_alias ? `VMR alias ${row.vmr_alias} allocated.` : "";
    cell(tr, [...(row.errors || []), allocated].filter(Boolean).join(" "));
    tbody.appendChild(tr);
  });
}

// The course-export dry-run's two extra jobs are the ones the export forces:
// showing what the importer *inferred* (days, VMR, which codec each site
// matched) so the operator can catch a wrong guess before it dials, and
// collecting a destination for the sites that have no codec at all.
const DAY_LABEL = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

export function describeDays(days) {
  if (!days) return "";
  return days.split(",").map(d => DAY_LABEL[Number(d)]).join("/");
}

function renderJunctionRows(rows) {
  const table = document.getElementById("j-results");
  const tbody = document.getElementById("j-rows");
  tbody.replaceChildren();
  if (!rows || !rows.length) { table.style.display = "none"; return; }
  table.style.display = "";
  const rowColor = {
    would_create: "var(--ok)", would_update: "var(--in-call)",
    would_conflict: "var(--warn)", invalid: "var(--down)",
    needs_site: "var(--warn)", skipped: "var(--paused)",
  };
  rows.forEach(row => {
    const tr = document.createElement("tr");
    cell(tr, row.row || "");
    const status = cell(tr, row.status);
    status.style.color = rowColor[row.status] || "var(--text)";
    cell(tr, row.name || "");
    cell(tr, row.time_status || "");
    const when = row.start_time
      ? `${describeDays(row.days_of_week)} ${row.start_time}–${row.end_time}`
      : "";
    const whenCell = cell(tr, when);
    if (row.start_time && !row.days_from_name) {
      // The name said nothing about days, so M-F is a guess, not a fact.
      whenCell.title = "Days defaulted to M–F — the course name did not say.";
      whenCell.style.color = "var(--warn)";
    }
    cell(tr, row.vmr_alias || "");
    const sites = (row.participants || [])
      .concat((row.external_sites || []).map(e => `${e.site} → ${e.destination}`));
    cell(tr, sites.join(", "));
    const detail = row.detail ? [row.detail] : [];
    if (typeof row.outside_participant_expected === "boolean") {
      const expected = row.outside_participant_expected ? "yes" : "no";
      const previous = row.previous_outside_participant_expected;
      detail.push(typeof previous === "boolean" && previous !== row.outside_participant_expected
        ? `Outside participant expected: ${previous ? "yes" : "no"} → ${expected}.`
        : `Outside participant expected: ${expected}.`);
    }
    cell(tr, (row.errors || []).concat(detail).join(" "));
    tbody.appendChild(tr);
  });
}

function renderUnresolvedSites(sites) {
  const panel = document.getElementById("j-sites");
  const tbody = document.getElementById("j-site-rows");
  tbody.replaceChildren();
  if (!sites || !sites.length) { panel.style.display = "none"; return; }
  panel.style.display = "";
  sites.forEach(site => {
    const tr = document.createElement("tr");
    cell(tr, site);
    const td = document.createElement("td");
    const input = document.createElement("input");
    input.type = "text";
    // A registered external room can be named here too.
    input.placeholder = "SIP URI, Zoom meeting ID, or a room name — ours or a registered external one";
    input.size = 44;
    const save = actionButton("Save", "", async () => {
      const value = input.value.trim();
      if (!value) { importMsg("Enter a destination for " + site); return; }
      const body = /^[\d\s\-().]+$/.test(value)
        ? {site, zoom: {meeting_id: value}}
        : {site, destination: value};
      const r = await authFetch("/api/schedule/import/junction/sites", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body),
      });
      let payload = {};
      try { payload = await r.json(); } catch (e) {}
      if (!r.ok) { importMsg(payload.description || `could not save (${r.status})`); return; }
      importMsg(`Saved ${site} → ${payload.destination}. Validate again.`);
      save.disabled = true;
      input.disabled = true;
    });
    td.appendChild(input);
    td.appendChild(save);
    tr.appendChild(td);
    tbody.appendChild(tr);
  });
}

async function validateImport() {
  const source = importSource;
  clearDryRun();
  const generation = importGeneration;
  importMsg("Validating…");
  const body = await uploadImport(source === "junction"
    ? "/api/schedule/import/junction/dry-run" : "/api/schedule/import/dry-run");
  // The file, source or options changed while the request was out: this
  // answer is about something no longer on screen.
  if (body === null || generation !== importGeneration) return;
  if (body.file_error) { importMsg(body.file_error); return; }

  if (source === "csv") {
    renderImportRows(body.rows);
    if (body.valid) {
      importConfirmToken = body.confirm_token;
      document.getElementById("imp-commit").disabled = false;
      importMsg(`${body.rows.length} row(s) would be created. Review below, then commit.`);
    } else {
      importMsg("Fix the rows below and validate again — nothing is imported until every row is clean.");
    }
    return;
  }
  renderJunctionRows(body.rows);
  renderUnresolvedSites(body.unresolved_sites);
  if (body.valid) {
    importConfirmToken = body.confirm_token;
    document.getElementById("imp-commit").disabled = false;
    const writes = body.rows.filter(r => r.status === "would_create"
                                    || r.status === "would_update").length;
    importMsg(`${writes} course(s) would be written. Check the days and VMRs below, then commit.`);
  } else if (body.unresolved_sites && body.unresolved_sites.length) {
    importMsg("Answer the sites below, then validate again.");
  } else {
    importMsg("Nothing is imported until every row is clean — see below.");
  }
}

// Commit what the dry-run showed. The gate and both commit paths live in
// this one function, so neither source can be committed ungated.
async function commitImport() {
  const source = importSource;
  if (!importConfirmToken) { importMsg("Run the dry-run first."); return; }
  if (source === "csv"
      ? !confirm('Import this schedule now? This creates every row shown as "would create".')
      : !confirm("Import this term now? Classes shown as \"would update\" are rewritten in place.")) return;
  importMsg("Importing…");

  const body = await uploadImport(source === "junction"
    ? "/api/schedule/import/junction/commit" : "/api/schedule/import/commit",
    {confirm_token: importConfirmToken});
  if (body === null) return;
  if (body.valid) {
    const summary = source === "junction"
      ? `Imported ${body.created_series_ids.length} new class(es), `
        + `updated ${body.updated_series_ids.length}.`
      : `Imported ${body.created_series_ids.length} class(es).`;
    importMsg([summary, ...(body.warnings || [])].join("\n"));
    document.getElementById("imp-commit").disabled = true;
    importConfirmToken = null;
    reloadSeries();
    return;
  }
  if (source === "junction") {
    importMsg("This file no longer validates cleanly — run the dry-run again.");
    renderJunctionRows(body.rows);
  } else {
    // file_error first: a bridged row whose alias was claimed since the
    // dry-run is refused with one while every row stays green, and it
    // explains that aliases and rows were rolled back.
    importMsg(body.file_error
      || "This file no longer validates cleanly — run the dry-run again.");
    renderImportRows(body.rows);
  }
}

export function wireImport() {
  document.querySelectorAll("#imp-source button").forEach(b =>
    b.addEventListener("click", () => {
      if (b.dataset.source !== importSource) setImportSource(b.dataset.source, true);
    }));
  document.getElementById("imp-file").addEventListener("change", clearDryRun);
  document.getElementById("j-hide-proposed").addEventListener("change", clearDryRun);
  {
    let saved = null;
    try { saved = localStorage.getItem(IMPORT_SOURCE_KEY); } catch (e) {}
    setImportSource(saved || "junction", false);
  }
  document.getElementById("imp-validate").addEventListener("click", validateImport);
  document.getElementById("imp-commit").addEventListener("click", commitImport);
}
