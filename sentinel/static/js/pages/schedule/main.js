// The Schedule tab's entry point: wires each panel, loads the data,
// then starts the calendar. schedule.html loads this one module.
import { authFetch } from "../../api.js";
import { fmtDate } from "../../dates.js";
import { codecHrefsByName } from "../../schedule.js";
import { reloadVmrs, wireVmrs } from "./vmrs.js";
import { reloadExternalRooms, wireExternalRooms } from "./external_rooms.js";
import { reloadSeries, reloadOccurrences, wireClasses } from "./classes.js";
import { resetExceptionForm, reloadExceptions, wireNoSchool } from "./no_school.js";
import { wireImport } from "./import.js";
import { reloadMigrationSeries, wireZoomMigration } from "./zoom_migration.js";
import { reloadClosings } from "./closings.js";
import { Calendar, freshness, setCodecLinks } from "./calendar.js";

async function loadData() {
  // Load devices for participants list
  try {
    const sr = await authFetch("/api/status");
    const sdata = await sr.json();
    setCodecLinks(codecHrefsByName(sdata.devices));
    const sel = document.getElementById("s-participants");
    sel.innerHTML = "";
    sdata.devices.filter(d => d.type === "codec").forEach(d => {
      let opt = document.createElement("option");
      opt.value = d.name;
      opt.textContent = d.name;
      sel.appendChild(opt);
    });
  } catch (e) {}

  await loadLayouts();

  const today = new Date();
  const plus7 = new Date(today);
  plus7.setDate(today.getDate() + 7);
  document.getElementById("o-from").value = fmtDate(today);
  document.getElementById("o-to").value = fmtDate(plus7);

  await reloadVmrs();
  // Before the classes: the class list, the calendar and the drawer all
  // name an external class's room out of this registry, and a list
  // painted before it arrived would say "external room #2".
  await reloadExternalRooms();
  await reloadSeries();
  await reloadMigrationSeries();
  resetExceptionForm();
  await reloadExceptions();
  await reloadOccurrences();
  // Not awaited: a slow watcher read must not hold up the page.
  reloadClosings();
}

// Fetched once per page load and reused: the option list comes from the
// Management Node's own schema, so it reflects the Infinity version
// actually installed rather than a list compiled into the page.
async function loadLayouts() {
  let data;
  try {
    const r = await authFetch("/api/schedule/layouts");
    data = await r.json();
  } catch (e) { return; }
  const dflt = (data.layouts || []).find(l => l.value === data.default);
  for (const id of ["s-layout", "v-layout", "v-guest-layout"]) {
    const sel = document.getElementById(id);
    sel.innerHTML = "";
    const blank = document.createElement("option");
    blank.value = "";
    blank.textContent = dflt ? `Default (${dflt.label})`
                             : "Default (Pexip's own)";
    sel.appendChild(blank);
    (data.layouts || []).forEach(l => {
      const opt = document.createElement("option");
      opt.value = l.value;
      opt.textContent = l.label;
      sel.appendChild(opt);
    });
  }
}

freshness.initAutoPaint();
wireVmrs();
wireExternalRooms();
wireClasses();
wireNoSchool();
wireImport();
wireZoomMigration(async () => {
  await reloadExternalRooms();
  await reloadSeries();
  await reloadOccurrences();
  await reloadMigrationSeries();
});
loadData().then(() => Calendar.init());
