"""The Schedule tab's page modules (static/js/pages/schedule/) under Node.

Each test installs tests/js/fake_dom.mjs (a stand-in document, window and
fetch), imports a page module, drives it the way the page does, and prints
what the page would show as JSON. The markup itself is the template's
business and is checked against the scripts in test_static_js.
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = "./sentinel/static/js/pages/schedule"


def _run(script):
    runner = f"""
    import {{ install, settle, options }} from "./tests/js/fake_dom.mjs";
    {script}
    process.exit(0);
    """
    res = subprocess.run(
        [shutil.which("node"), "--input-type=module", "-e", runner],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    if res.returncode != 0:
        raise AssertionError(res.stderr)
    return json.loads(res.stdout)


def _cells(tbody):
    return f"{tbody}.children.map(tr => tr.children.map(td => td.textContent))"


@unittest.skipUnless(shutil.which("node"), "node not available")
class VmrPanelTest(unittest.TestCase):
    VMRS = """{vmrs: [
      {id: 1, alias: "60001", name: "Bio", has_pin: true, managed: true,
       provision_state: "created", series: 2},
      {id: 2, alias: "60002", name: "Chem", has_pin: false, managed: true,
       provision_state: "error", provision_error: "Pexip said no", series: 0},
      {id: null, alias: "70000", name: null, has_pin: null, managed: false,
       series: 1}],
      suggested_alias: "60003"}"""

    def test_the_table_and_the_class_form_picker_come_from_one_fetch(self):
        res = _run(f"""
        const t = install({{"/api/vmrs": {self.VMRS}}});
        const vm = await import("{PAGE}/vmrs.js");
        await vm.reloadVmrs();
        const rows = t.byId("vmr-rows");
        console.log(JSON.stringify({{
          rows: {_cells('rows')},
          colors: rows.children.map(tr => tr.children[3].style.color),
          errorTip: rows.children[1].children[3].title,
          alias: t.byId("v-alias").value,
          pick: t.byId("s-vmr-pick").options.map(o => o.value),
          shared: vm.vmrs.length,
        }}));
        """)
        self.assertEqual(res["rows"], [
            ["60001", "Bio", "set", "created", "2", "EditRetire"],
            ["60002", "Chem", "none", "error", "0", "EditRetire"],
            ["70000", "—", "—", "unmanaged", "1", ""],
        ])
        self.assertEqual(res["colors"], ["var(--ok)", "var(--down)", "var(--paused)"])
        self.assertEqual(res["errorTip"], "Pexip said no")
        self.assertEqual(res["alias"], "60003")
        self.assertEqual(res["pick"], ["", "60001", "60002", "70000", "__custom__"])
        self.assertEqual(res["shared"], 3)

    def test_a_reload_never_overwrites_an_alias_being_typed(self):
        res = _run(f"""
        let suggested = "60003";
        const t = install({{"/api/vmrs": () => ({{vmrs: [], suggested_alias: suggested}})}});
        const vm = await import("{PAGE}/vmrs.js");
        await vm.reloadVmrs();
        t.byId("v-alias").value = "61000";
        suggested = "60004";
        await vm.reloadVmrs();
        const typed = t.byId("v-alias").value;
        // The suggestion just taken counts as empty: it is replaced.
        t.byId("v-alias").value = "60004";
        suggested = "60005";
        await vm.reloadVmrs();
        console.log(JSON.stringify({{typed, stale: t.byId("v-alias").value}}));
        """)
        self.assertEqual(res, {"typed": "61000", "stale": "60005"})

    def test_an_alias_with_no_vmr_row_falls_through_to_the_custom_box(self):
        res = _run(f"""
        const t = install({{"/api/vmrs": {self.VMRS}}});
        const vm = await import("{PAGE}/vmrs.js");
        await vm.reloadVmrs();
        vm.paintVmrPicker("88888");
        console.log(JSON.stringify({{
          pick: t.byId("s-vmr-pick").value, typed: t.byId("s-vmr").value,
          shown: t.byId("s-vmr-custom").style.display,
          current: vm.currentSeriesAlias(),
        }}));
        """)
        self.assertEqual(res, {"pick": "__custom__", "typed": "88888",
                               "shown": "", "current": "88888"})

    def test_save_sends_alias_on_create_and_never_a_blank_pin_on_edit(self):
        res = _run(f"""
        const t = install({{"/api/vmrs": (url, o) => o.method === "POST" ? {{}} : {self.VMRS}}});
        const vm = await import("{PAGE}/vmrs.js");
        vm.wireVmrs();
        t.byId("v-name").value = "New";
        t.byId("v-alias").value = "60003";
        await t.byId("vmr-form").dispatch("submit");
        const created = t.requests.find(r => r.method === "POST").body;
        const msg = t.byId("v-msg").textContent;
        t.requests.length = 0;
        t.byId("v-id").value = "1";
        t.byId("v-name").value = "Bio";
        await t.byId("vmr-form").dispatch("submit");
        const edited = t.requests.find(r => r.method === "POST").body;
        console.log(JSON.stringify({{created, msg, edited}}));
        """)
        self.assertEqual(res["created"], {"name": "New", "host_view": None,
                                          "guest_view": None, "alias": "60003",
                                          "pin": None})
        self.assertEqual(res["msg"], "Saved — provisioning on the next scheduler pass.")
        self.assertEqual(res["edited"], {"name": "Bio", "host_view": None,
                                         "guest_view": None, "id": 1})

    def test_retire_asks_first(self):
        res = _run(f"""
        const t = install({{"/api/vmrs": {self.VMRS}}});
        const vm = await import("{PAGE}/vmrs.js");
        await vm.reloadVmrs();
        t.answers.confirm = false;
        await t.byId("vmr-rows").children[0].children[5].children[1].click();
        console.log(JSON.stringify({{
          asked: t.dialogs.confirm.length,
          deletes: t.requests.filter(r => r.method === "DELETE").length,
        }}));
        """)
        self.assertEqual(res, {"asked": 1, "deletes": 0})


@unittest.skipUnless(shutil.which("node"), "node not available")
class ExternalRoomsPanelTest(unittest.TestCase):
    ROUTES = """{
      "/api/external-destinations/parse": (url, o) =>
        o.body.destination === "123456789.4321@zoomcrc.com"
          ? {meeting_id: "123456789", passcode: "4321", host_key: "",
             domain: "zoomcrc.com", destination: "123456789.4321@zoomcrc.com"}
          : {status: 400, body: {description: "Not a meeting address.",
                                 zoom: o.body.destination.endsWith("@zoomcrc.com")}},
      "/api/external-destinations": (url, o) => o.method === "POST" ? {id: 9}
        : {external_destinations: [
            {id: 3, name: "OAKMERE Psych", destination: "1.2@zoomcrc.com",
             destination_label: "Zoom meeting 1", series: 2}]},
    }"""

    def test_the_registry_table_and_the_class_form_picker(self):
        res = _run(f"""
        const t = install({self.ROUTES});
        const ext = await import("{PAGE}/external_rooms.js");
        await ext.reloadExternalRooms();
        const rows = t.byId("ext-rows");
        console.log(JSON.stringify({{
          rows: {_cells('rows')},
          refusal: rows.children[0].children[2].title !== "",
          byId: Object.keys(ext.externalRoomsById),
          pick: t.byId("s-ext-pick").options.map(o => [o.value, o.textContent]),
        }}));
        """)
        self.assertEqual(res["rows"], [["OAKMERE Psych", "Zoom meeting 1", "2", "Del"]])
        self.assertTrue(res["refusal"])
        self.assertEqual(res["byId"], ["3"])
        self.assertEqual(res["pick"][0], ["", "— pick a room —"])
        self.assertEqual(res["pick"][1][0], "3")

    def test_a_zoom_address_is_split_and_confirmed_before_saving(self):
        res = _run(f"""
        const t = install({self.ROUTES});
        const ext = await import("{PAGE}/external_rooms.js");
        ext.wireExternalRooms();
        t.byId("x-name").value = "OAKMERE Bio";
        // Nothing to save until the address has been checked.
        await t.byId("ext-form").dispatch("submit");
        const unchecked = t.byId("x-msg").textContent;
        t.byId("x-paste").value = "123456789.4321@zoomcrc.com";
        await t.byId("x-check").click();
        const boxes = ["x-meeting", "x-pass", "x-hostkey", "x-domain"].map(i => t.byId(i).value);
        const dials = t.byId("x-dials").textContent;
        await t.byId("ext-form").dispatch("submit");
        const saved = t.requests.filter(r => r.method === "POST" && r.url === "/api/external-destinations");
        console.log(JSON.stringify({{unchecked, boxes, dials, saved: saved.map(r => r.body)}}));
        """)
        self.assertIn("Check the address first", res["unchecked"])
        self.assertEqual(res["boxes"], ["123456789", "4321", "", "zoomcrc.com"])
        self.assertTrue(res["dials"].startswith("Will dial 123456789.4321@zoomcrc.com"))
        self.assertEqual(res["saved"], [{"name": "OAKMERE Bio", "zoom": {
            "meeting_id": "123456789", "passcode": "4321", "host_key": "",
            "domain": "zoomcrc.com"}}])

    def test_a_refused_zoom_address_is_never_saved_and_a_sip_one_is_kept_as_is(self):
        res = _run(f"""
        const t = install({self.ROUTES});
        const ext = await import("{PAGE}/external_rooms.js");
        ext.wireExternalRooms();
        t.byId("x-name").value = "Typo";
        t.byId("x-paste").value = "12345.678@zoomcrc.com";
        await t.byId("x-check").click();
        await t.byId("ext-form").dispatch("submit");
        const bad = t.byId("x-msg").textContent;
        t.byId("x-paste").value = "sip:room@partner.example.org";
        await t.byId("x-paste").dispatch("input");
        await t.byId("x-check").click();
        await t.byId("ext-form").dispatch("submit");
        const saved = t.requests.filter(r => r.method === "POST" && r.url === "/api/external-destinations");
        console.log(JSON.stringify({{bad, saved: saved.map(r => r.body)}}));
        """)
        self.assertEqual(res["bad"], "Not a meeting address.")
        self.assertEqual(res["saved"], [{"name": "Typo",
                                         "destination": "sip:room@partner.example.org"}])


@unittest.skipUnless(shutil.which("node"), "node not available")
class ClassesPanelTest(unittest.TestCase):
    SERIES = """{series: [
      {id: 1, name: "Ecology", vmr_alias: "60001", start_time: "08:00",
       end_time: "08:45", days_of_week: "0,1,2", start_date: "2026-09-01",
       end_date: "2027-06-20", participants: ["Room A"], connection_type: "local",
       paused: false, auto_reconnect: true, past: false},
      {id: 2, name: "Psych", vmr_alias: "", destination_kind: "external",
       external_destination_id: 3, start_time: "09:00", end_time: "10:00",
       days_of_week: "1", start_date: "2026-09-01", end_date: "2027-06-20",
       participants: ["Room A"], connection_type: "zoom", paused: true,
       auto_reconnect: false, past: false},
      {id: 3, name: "Assembly", vmr_alias: "60009", start_time: "13:00",
       end_time: "14:00", days_of_week: "2", start_date: "2026-10-01",
       end_date: "2026-10-01", one_off: true, participants: ["Room A"],
       connection_type: "local", paused: false, past: true}]}"""

    def test_the_list_folds_finished_classes_and_honours_the_saved_filter(self):
        res = _run(f"""
        const t = install({{"/api/schedule/series": {self.SERIES}}});
        const cls = await import("{PAGE}/classes.js");
        await cls.reloadSeries();
        const all = {_cells('t.byId("series-rows")')}.map(r => r[0]);
        const count = t.byId("s-past-count").textContent;
        t.byId("s-show-past").checked = true;
        await cls.reloadSeries();
        const withPast = t.byId("series-rows").children.length;
        localStorage.setItem("sentinel.schedule.connectionTypes", JSON.stringify({{zoom: false}}));
        cls.wireClasses();
        await cls.reloadSeries();
        const filtered = {_cells('t.byId("series-rows")')}.map(r => r[0]);
        console.log(JSON.stringify({{all, count, withPast, filtered,
                                     byId: Object.keys(cls.seriesById)}}));
        """)
        self.assertEqual(res["all"], ["Ecology", "Psych · paused · may end early"])
        self.assertEqual(res["count"], "(1 finished)")
        self.assertEqual(res["withPast"], 3)
        self.assertEqual(res["filtered"], ["Ecology", "Assembly"])
        self.assertEqual(res["byId"], ["1", "2", "3"])

    def _save(self, setup):
        return _run(f"""
        const t = install({{
          "/api/schedule/series": (url, o) => o.method === "POST" ? {{id: 7}} : {self.SERIES},
          "/api/vmrs": {{vmrs: [{{id: 1, alias: "60001", name: "Bio", managed: true,
                                 provision_state: "created", series: 1}}]}},
          "/api/external-destinations": {{external_destinations: [
            {{id: 3, name: "OAKMERE", destination: "1@zoomcrc.com", series: 1}}]}},
        }});
        const vm = await import("{PAGE}/vmrs.js");
        const ext = await import("{PAGE}/external_rooms.js");
        const cls = await import("{PAGE}/classes.js");
        await vm.reloadVmrs();
        await ext.reloadExternalRooms();
        await cls.reloadSeries();
        cls.wireClasses();
        options(t.byId("s-participants"), ["Room A", "Room B"]).options[0].selected = true;
        t.byId("s-name").value = "Chemistry";
        t.byId("s-start").value = "10:00";
        t.byId("s-end").value = "10:45";
        {setup}
        await t.byId("series-form").dispatch("submit");
        const post = t.requests.find(r => r.method === "POST" && r.url === "/api/schedule/series");
        console.log(JSON.stringify({{body: post ? post.body : null,
                                     msg: t.byId("s-msg").textContent,
                                     asked: t.dialogs.confirm.length}}));
        """)

    def test_a_one_off_vmr_class_sends_a_date_and_only_the_alias(self):
        res = self._save("""
        t.byId("s-kind").value = "one_off";
        t.byId("s-date-one").value = "2026-12-01";
        t.byId("s-dest-kind").value = "vmr";
        t.byId("s-vmr-pick").value = "60001";
        """)
        body = res["body"]
        self.assertEqual(body["date"], "2026-12-01")
        self.assertEqual(body["vmr_alias"], "60001")
        self.assertEqual(body["participants"], ["Room A"])
        for absent in ("start_date", "days_of_week", "external_destination_id",
                       "external_mode", "id"):
            self.assertNotIn(absent, body)
        self.assertEqual(res["msg"], "Saved.")

    def test_a_recurring_external_class_sends_the_room_and_its_mode(self):
        res = self._save("""
        t.byId("s-kind").value = "recurring";
        t.byId("s-date-start").value = "2026-09-01";
        t.byId("s-date-end").value = "2027-06-20";
        options(t.byId("s-days"), ["0", "1", "2"]);
        t.byId("s-days").options[0].selected = true;
        t.byId("s-days").options[2].selected = true;
        t.byId("s-dest-kind").value = "external";
        t.byId("s-ext-pick").value = "3";
        """)
        body = res["body"]
        self.assertEqual(body["external_destination_id"], 3)
        self.assertEqual(body["external_mode"], "direct")
        self.assertEqual(body["days_of_week"], "0,2")
        self.assertNotIn("vmr_alias", body)
        self.assertNotIn("date", body)

    def test_unticking_paused_on_an_edit_is_a_gated_resume(self):
        res = self._save("""
        t.answers.confirm = false;
        t.byId("s-id").value = "2";
        t.byId("s-paused").checked = false;
        t.byId("s-dest-kind").value = "external";
        t.byId("s-ext-pick").value = "3";
        """)
        self.assertEqual(res["asked"], 1)
        self.assertIsNone(res["body"])

    def test_the_occurrence_list_and_its_call_log(self):
        res = _run(f"""
        const t = install({{
          "/api/schedule/occurrences?": {{occurrences: [
            {{occurrence_id: 11, date: "2026-11-03", name: "Ecology",
              start_time: "08:00", end_time: "08:45", status: "completed"}}]}},
          "/api/schedule/occurrences/11": {{date: "2026-11-03", name: "Ecology",
            start_time: "08:00", end_time: "08:45", status: "completed",
            vmr_alias: "60001", session: {{id: 5, state: "ended"}},
            legs: [{{device_name: "Room A", state: "connected", attempts: 2,
                     max_packet_loss_pct: 0.5, note: null}}]}},
        }});
        const cls = await import("{PAGE}/classes.js");
        t.byId("o-from").value = "2026-11-03";
        t.byId("o-to").value = "2026-11-10";
        await cls.reloadOccurrences();
        const rows = {_cells('t.byId("occ-rows")')};
        const color = t.byId("occ-rows").children[0].children[3].style.color;
        await t.byId("occ-rows").children[0].children[4].children[0].click();
        await settle();
        console.log(JSON.stringify({{rows, color, legs: t.byId("occ-detail").textContent}}));
        """)
        self.assertEqual(res["rows"], [["2026-11-03", "Ecology", "08:00 - 08:45",
                                        "completed", "Legs"]])
        self.assertEqual(res["color"], "var(--ok)")
        self.assertIn("Session 5 (ended)", res["legs"])
        self.assertIn("Room A: connected  attempts=2  loss<=0.5%", res["legs"])


@unittest.skipUnless(shutil.which("node"), "node not available")
class NoSchoolPanelTest(unittest.TestCase):
    ROUTES = """{
      "/api/schedule/exceptions/preview": {cancelled: [{name: "Ecology"}], trimmed: []},
      "/api/schedule/exceptions": (url, o) => o.method === "POST"
        ? {cancelled_occurrences: 2, trimmed: [{name: "Psych"}], district: "Applegate"}
        : {exceptions: {"2026-12-24": "Holiday"},
           closures: [{date: "2026-12-01", district: "Applegate", reason: "Snow"},
                      {date: "2026-12-02", district: "Southwood", reason: "Delay",
                       until: "10:00"}],
           districts: ["Applegate", "Southwood"]},
    }"""

    def test_whole_days_and_district_closures_are_one_sorted_list(self):
        res = _run(f"""
        const t = install({self.ROUTES});
        const ns = await import("{PAGE}/no_school.js");
        t.byId("e-district").value = "Southwood";
        await ns.reloadExceptions();
        console.log(JSON.stringify({{
          rows: {_cells('t.byId("exc-rows")')},
          districts: t.byId("e-district").options.map(o => o.textContent),
          kept: t.byId("e-district").value,
        }}));
        """)
        self.assertEqual(res["rows"], [["2026-12-01", "Applegate", "All day", "Snow", "Delete"],
                                       ["2026-12-02", "Southwood", "10:00", "Delay", "Delete"],
                                       ["2026-12-24", "All", "All day", "Holiday", "Delete"]])
        self.assertEqual(res["districts"], ["All", "Applegate", "Southwood"])
        self.assertEqual(res["kept"], "Southwood")

    def test_a_closure_is_previewed_and_asked_before_it_is_added(self):
        res = _run(f"""
        const t = install({self.ROUTES});
        const ns = await import("{PAGE}/no_school.js");
        ns.wireNoSchool();
        t.byId("e-date").value = "2026-12-02";
        t.byId("e-district").value = "Applegate";
        t.byId("e-reason").value = "Snow day";
        t.answers.confirm = false;
        await t.byId("exc-form").dispatch("submit");
        const declined = t.requests.map(r => r.method + " " + r.url);
        t.requests.length = 0;
        t.answers.confirm = true;
        await t.byId("exc-form").dispatch("submit");
        await settle();
        console.log(JSON.stringify({{declined, msg: t.byId("e-msg").textContent,
          added: t.requests.find(r => r.method === "POST" && r.url === "/api/schedule/exceptions").body}}));
        """)
        self.assertEqual(res["declined"], ["POST /api/schedule/exceptions/preview"])
        self.assertEqual(res["added"], {"date": "2026-12-02", "district": "Applegate",
                                        "reason": "Snow day"})
        self.assertEqual(res["msg"], "Added — 2 classes cancelled, 1 running without Applegate.")

    def test_a_delayed_opening_sends_until_and_says_so(self):
        res = _run(f"""
        const t = install({self.ROUTES});
        const ns = await import("{PAGE}/no_school.js");
        ns.wireNoSchool();
        t.byId("e-date").value = "2026-12-02";
        t.byId("e-district").value = "Applegate";
        t.byId("e-reason").value = "Delayed opening";
        t.byId("e-until").value = "10:00";
        t.answers.confirm = true;
        await t.byId("exc-form").dispatch("submit");
        await settle();
        console.log(JSON.stringify({{
          asked: t.dialogs.confirm,
          preview: t.requests.find(r => r.url === "/api/schedule/exceptions/preview").body,
          until: t.byId("e-until").value}}));
        """)
        self.assertEqual(res["preview"], {"date": "2026-12-02", "district": "Applegate",
                                          "reason": "Delayed opening", "until": "10:00"})
        self.assertEqual(res["until"], "")
        self.assertIn("Close Applegate on 2026-12-02 until 10:00 (Delayed opening)?",
                      res["asked"][0])
        self.assertIn("only classes starting before 10:00", res["asked"][0])


@unittest.skipUnless(shutil.which("node"), "node not available")
class ImportPanelTest(unittest.TestCase):
    DRY_RUN = """{valid: true, confirm_token: "tok",
            rows: [{row: 2, status: "would_create", name: "Ecology", errors: []}]}"""
    SETUP = f"""
        const dryRun = () => ({DRY_RUN});
        const t = install({{
          "/api/schedule/import/dry-run": () => dryRun(),
          "/api/schedule/import/commit": {{valid: true, created_series_ids: [5]}},
          "/api/schedule/import/junction/dry-run": {{valid: false, rows: [
            {{row: 3, status: "needs_site", name: "Spanish", start_time: "09:00",
              end_time: "09:45", days_of_week: "0,2,4", days_from_name: false}}],
            unresolved_sites: ["Far School"]}},
          "/api/schedule/series": {{series: []}},
        }});
        const src = t.byId("imp-source");
        for (const s of ["junction", "csv"]) {{
          const b = document.createElement("button"); b.dataset.source = s; src.appendChild(b);
          const d = document.createElement("div"); d.dataset.for = s; document.body.appendChild(d);
        }}
        const imp = await import("{PAGE}/import.js");
        imp.wireImport();
        t.byId("imp-file").files = [{{name: "term.csv"}}];
    """

    def test_the_source_toggle_shows_one_form_and_is_remembered(self):
        res = _run(self.SETUP + """
        const shown = () => [...document.querySelectorAll("[data-for]")].map(n => n.style.display);
        const first = shown();
        await src.children[1].click();
        console.log(JSON.stringify({first, csv: shown(),
          pressed: src.children.map(b => b.getAttribute("aria-pressed")),
          stored: localStorage.getItem("sentinel.schedule.importSource")}));
        """)
        self.assertEqual(res["first"], ["", "none"])
        self.assertEqual(res["csv"], ["none", ""])
        self.assertEqual(res["pressed"], ["false", "true"])
        self.assertEqual(res["stored"], "csv")

    def test_commit_needs_the_dry_run_token_and_asks_first(self):
        res = _run(self.SETUP + """
        await src.children[1].click();
        await t.byId("imp-commit").click();
        const early = t.byId("imp-msg").textContent;
        await t.byId("imp-validate").click();
        const rows = t.byId("i-rows").children.map(tr => tr.children[1].style.color);
        const enabled = !t.byId("imp-commit").disabled;
        await t.byId("imp-commit").click();
        const commit = t.requests.find(r => r.url === "/api/schedule/import/commit");
        console.log(JSON.stringify({early, rows, enabled, asked: t.dialogs.confirm.length,
          token: commit.body.get("confirm_token"), msg: t.byId("imp-msg").textContent}));
        """)
        self.assertEqual(res["early"], "Run the dry-run first.")
        self.assertEqual(res["rows"], ["var(--ok)"])
        self.assertTrue(res["enabled"])
        self.assertEqual(res["asked"], 1)
        self.assertEqual(res["token"], "tok")
        self.assertEqual(res["msg"], "Imported 1 class(es).")

    def test_committed_import_warns_about_failed_provisioning_and_disables_retry(self):
        res = _run(self.SETUP + """
        t.routes["/api/schedule/import/commit"] = {valid: true, created_series_ids: [5],
          warnings: ["Schedule committed, but materialization failed: offline"]};
        await src.children[1].click();
        await t.byId("imp-validate").click();
        await t.byId("imp-commit").click();
        console.log(JSON.stringify({disabled: t.byId("imp-commit").disabled,
          message: t.byId("imp-msg").textContent}));
        """)
        self.assertTrue(res["disabled"])
        self.assertEqual(res["message"], "Imported 1 class(es).\n"
                         "Schedule committed, but materialization failed: offline")

    def test_an_answer_for_a_file_no_longer_chosen_is_dropped(self):
        # The file changes while the dry-run is out.
        res = _run(self.SETUP.replace(
            "const dryRun = () => (",
            'const dryRun = () => (t.byId("imp-file").dispatch("change"), ') + """
        await src.children[1].click();
        await t.byId("imp-validate").click();
        console.log(JSON.stringify({disabled: t.byId("imp-commit").disabled,
                                    rows: t.byId("i-rows").children.length}));
        """)
        self.assertEqual(res, {"disabled": True, "rows": 0})

    def test_the_course_export_shows_its_guesses_and_asks_for_sites(self):
        res = _run(self.SETUP + """
        t.byId("j-hide-proposed").checked = true;
        await t.byId("imp-validate").click();
        const row = t.byId("j-rows").children[0].children;
        console.log(JSON.stringify({
          url: t.requests.find(r => r.url.includes("junction")).url,
          when: row[4].textContent, guess: row[4].style.color,
          sites: t.byId("j-site-rows").children.map(tr => tr.children[0].textContent),
          msg: t.byId("imp-msg").textContent,
          days: imp.describeDays("0,2,4"),
        }));
        """)
        self.assertEqual(res["url"],
                         "/api/schedule/import/junction/dry-run?include_proposed=false")
        self.assertEqual(res["when"], "Mon/Wed/Fri 09:00–09:45")
        self.assertEqual(res["guess"], "var(--warn)")
        self.assertEqual(res["sites"], ["Far School"])
        self.assertEqual(res["msg"], "Answer the sites below, then validate again.")
        self.assertEqual(res["days"], "Mon/Wed/Fri")


@unittest.skipUnless(shutil.which("node"), "node not available")
class CalendarTest(unittest.TestCase):
    # A past Wednesday, so no now-line and no polling timer.
    DAY = "2026-01-14"
    OCCS = """[
      {occurrence_id: 21, series_id: 1, date: "2026-01-14", name: "Ecology",
       start_min: 480, end_min: 525, start_time: "08:00", end_time: "08:45",
       status: "completed", participants: ["Room A", "Room B"], vmr_alias: "60001",
       connection_type: "local"},
      {occurrence_id: 22, series_id: 2, date: "2026-01-14", name: "Psych",
       start_min: 495, end_min: 600, start_time: "08:15", end_time: "10:00",
       status: "pending", participants: ["Room B"], vmr_alias: "60002",
       connection_type: "local"}]"""

    def _calendar(self, hash_, then):
        return _run(f"""
        const feed = {{timezone: "America/New_York", dial_lead_sec: 0,
          view: {{day_start_min: 420, day_end_min: 1020}}, display_names: {{}},
          generated_at: new Date().toISOString(), occurrences: {self.OCCS}}};
        const t = install({{
          "/api/schedule/occurrences": feed,
          "/api/schedule/occurrences/2": {{legs: [], session: null}},
          "/api/schedule/exceptions": {{exceptions: {{}}, closures: []}},
        }});
        t.win.location.hash = "{hash_}";
        const cal = await import("{PAGE}/calendar.js");
        await cal.Calendar.init();
        await settle();
        const grid = t.byId("cal-grid");
        const blocks = grid.querySelectorAll(".cal-blk");
        {then}
        """)

    def test_day_view_draws_a_column_per_class_and_no_pre_roll_band(self):
        res = self._calendar(f"#view=day&date={self.DAY}", """
        console.log(JSON.stringify({
          heads: grid.querySelectorAll(".cal-head-name").map(n => n.textContent),
          blocks: blocks.map(b => [b.className, b.style.top, b.style.height]),
          preroll: grid.querySelectorAll(".cal-preroll").length,
          clash: grid.querySelectorAll(".cal-room.clash").map(n => n.textContent),
          count: t.byId("cal-count").textContent,
          when: t.byId("cal-when").textContent,
          fresh: t.byId("fresh-label").textContent,
          banner: t.byId("cal-banner-text").textContent,
          hash: t.win.location.hash,
        }));
        """)
        self.assertEqual(res["heads"], ["Ecology", "Psych"])
        # 1.06 px a minute from 07:00; a 45-minute class is "tight".
        self.assertEqual(res["blocks"][0][1:], ["63.6px", "45.7px"])
        self.assertIn("s-completed", res["blocks"][0][0])
        self.assertIn("tight", res["blocks"][0][0])
        self.assertIn("has-clash", res["blocks"][0][0])
        self.assertIn("s-pending", res["blocks"][1][0])
        self.assertEqual(res["preroll"], 0)
        self.assertEqual(res["clash"], ["Room B", "Room B"])
        self.assertEqual(res["count"], "2 classes")
        self.assertEqual(res["when"], "Wednesday 14 January 2026")
        self.assertEqual(res["fresh"], "data as of ")
        self.assertIn("Room B double-booked", res["banner"])
        self.assertEqual(res["hash"], f"#view=day&date={self.DAY}")

    def test_the_drawer_says_rooms_dial_at_the_bell(self):
        res = self._calendar(f"#view=day&date={self.DAY}", """
        await blocks[1].click();
        await settle();
        const dl = t.byId("cal-d-body").children[0];
        console.log(JSON.stringify({
          open: t.byId("cal-drawer").classList.contains("open"),
          rows: dl.children.map(n => n.textContent),
          actions: t.byId("cal-d-actions").children.map(b => b.textContent),
        }));
        """)
        self.assertTrue(res["open"])
        rows = res["rows"]
        self.assertEqual(rows[rows.index("Dials at") + 1], "8:15 AM (at the bell)")
        self.assertIn("Cancel this class", res["actions"])

    def test_only_live_occurrences_offer_end_class(self):
        for status in ("pending", "paused", "starting", "active", "degraded",
                       "failed", "completed", "cancelled", "missed"):
            for ended in (None, "2026-01-14T09:00:00Z"):
                with self.subTest(status=status, ended=ended):
                    self.OCCS = CalendarTest.OCCS.replace(
                        'status: "completed"',
                        f'status: "{status}", ended_at: {json.dumps(ended)}')
                    res = self._calendar(f"#view=day&date={self.DAY}", """
                    await blocks[0].click();
                    await settle();
                    console.log(JSON.stringify(t.byId("cal-d-actions").textContent));
                    """)
                    live = ended is None and status in ("starting", "active", "degraded", "failed")
                    self.assertEqual("End class" in res, live)
                    self.assertEqual("Open on Class Board" in res, live)

    def test_starting_class_is_labelled_starting_in_the_calendar_and_drawer(self):
        self.OCCS = CalendarTest.OCCS.replace('status: "completed"', 'status: "starting"')
        res = self._calendar(f"#view=day&date={self.DAY}", """
        const block = blocks[0];
        await block.click();
        await settle();
        console.log(JSON.stringify({label: block.getAttribute("aria-label"),
          style: block.className, detail: t.byId("cal-d-body").textContent}));
        """)
        self.assertIn("starting", res["label"])
        self.assertIn("s-starting", res["style"])
        self.assertIn("Statusstarting", res["detail"])

    def test_ending_a_failed_class_removes_its_live_controls_immediately(self):
        self.OCCS = CalendarTest.OCCS.replace('status: "completed"', 'status: "failed"')
        res = self._calendar(f"#view=day&date={self.DAY}", """
        t.routes["/api/board/occurrences/21/end"] = () => {
          feed.occurrences[0].ended_at = "2026-01-14T09:00:00Z";
          return {ok: true};
        };
        await blocks[0].click();
        await settle();
        await t.byId("cal-d-actions").children.find(b => b.textContent === "End class").click();
        await settle();
        console.log(JSON.stringify({actions: t.byId("cal-d-actions").textContent,
          end: t.requests.find(r => r.method === "POST" && r.url.endsWith("/end")),
          confirms: t.dialogs.confirm.length}));
        """)
        self.assertNotIn("End class", res["actions"])
        self.assertNotIn("Open on Class Board", res["actions"])
        self.assertEqual(res["end"]["url"], "/api/board/occurrences/21/end")
        self.assertEqual(res["confirms"], 1)

    def test_other_dates_do_not_age_into_stale_or_dead(self):
        for view in ("day", "week", "rooms"):
            for date in (self.DAY, "2099-01-14"):
                with self.subTest(view=view, date=date):
                    res = self._calendar(f"#view={view}&date={date}", """
                    cal.freshness.dataAt = new Date(Date.now() - 3600000);
                    cal.freshness.paintFreshness();
                    const snapshot = t.byId("freshness").className;
                    cal.freshness.markDead("HTTP 500");
                    console.log(JSON.stringify({live: cal.freshness.liveData,
                      snapshot, failed: t.byId("freshness").className}));
                    """)
                    self.assertFalse(res["live"])
                    self.assertNotIn("stale", res["snapshot"])
                    self.assertNotIn("dead", res["snapshot"])
                    self.assertIn("dead", res["failed"])

    def test_returning_to_today_restores_live_freshness(self):
        res = self._calendar(f"#view=day&date={self.DAY}", """
        await t.byId("cal-today").click();
        await settle();
        cal.freshness.dataAt = new Date(Date.now() - 100000);
        cal.freshness.paintFreshness();
        console.log(JSON.stringify({live: cal.freshness.liveData,
          stale: t.byId("freshness").classList.contains("stale")}));
        """)
        self.assertEqual(res, {"live": True, "stale": True})

    def test_older_loads_cannot_replace_the_selected_date_or_its_health(self):
        for fails in (False, True):
            with self.subTest(fails=fails):
                res = self._calendar(f"#view=day&date={self.DAY}", """
                const oldFetch = globalThis.fetch;
                let release;
                globalThis.fetch = (url, opts) => url.includes("from=2026-01-15")
                  ? new Promise(resolve => { release = resolve; }) : oldFetch(url, opts);
                await t.byId("cal-next").click();
                await settle();
                await t.byId("cal-prev").click();
                await settle();
                release({ok: FAILS ? false : true, status: 500,
                  json: async () => ({...feed, occurrences: []})});
                await settle();
                console.log(JSON.stringify({count: t.byId("cal-count").textContent,
                  date: t.byId("cal-date").value, error: cal.freshness.deadReason}));
                """.replace("FAILS", json.dumps(fails)))
                self.assertEqual(res, {"count": "2 classes", "date": self.DAY, "error": None})

    def test_slow_exceptions_from_an_old_load_cannot_replace_new_data(self):
        res = self._calendar(f"#view=day&date={self.DAY}", """
        const oldFetch = globalThis.fetch;
        let release;
        let hold = true;
        globalThis.fetch = (url, opts) => {
          if (url.includes("exceptions") && hold) {
            hold = false;
            return new Promise(resolve => { release = resolve; });
          }
          return oldFetch(url, opts);
        };
        await t.byId("cal-next").click();
        await settle();
        await t.byId("cal-prev").click();
        await settle();
        release({ok: true, json: async () => ({exceptions: {"2026-01-14": "OLD CLOSURE"}})});
        await settle();
        console.log(JSON.stringify({text: grid.textContent, date: t.byId("cal-date").value}));
        """)
        self.assertEqual(res["date"], self.DAY)
        self.assertNotIn("OLD CLOSURE", res["text"])

    def test_timeout_releases_polling_and_a_later_pass_recovers(self):
        for body_hangs in (False, True):
            with self.subTest(body_hangs=body_hangs):
                res = self._calendar(f"#view=day&date={self.DAY}", """
                const deadlines = new Map(), polls = new Map();
                let timerId = 0;
                globalThis.setTimeout = (fn, ms) => {
                  const id = ++timerId; deadlines.set(id, {fn, ms}); return id;
                };
                globalThis.clearTimeout = id => deadlines.delete(id);
                globalThis.setInterval = fn => {
                  const id = ++timerId; polls.set(id, fn); return id;
                };
                globalThis.clearInterval = id => polls.delete(id);
                await t.byId("cal-today").click();
                await settle();
                const original = globalThis.fetch;
                let hang = true, reads = 0, aborted = false;
                globalThis.fetch = (url, opts) => {
                  if (url.includes("occurrences?")) {
                    reads++;
                    if (hang) {
                      const pending = new Promise((resolve, reject) => {
                        opts.signal.addEventListener("abort", () => {
                          aborted = true; reject(new Error("aborted"));
                        }, {once: true});
                      });
                      return BODY_HANGS
                        ? Promise.resolve({ok: true, json: () => pending}) : pending;
                    }
                  }
                  return original(url, opts);
                };
                cal.Calendar.reload();
                await settle();
                const pending = [...deadlines.values()];
                pending.forEach(t => t.fn());
                await settle();
                const error = cal.freshness.deadReason;
                hang = false;
                [...polls.values()][0]();
                await settle();
                console.log(JSON.stringify({aborted, error, reads,
                  deadlines: pending.map(t => t.ms),
                  recovered: cal.freshness.deadReason === null,
                  remaining: deadlines.size}));
                """.replace("BODY_HANGS", json.dumps(body_hangs)))
                self.assertTrue(res["aborted"])
                self.assertEqual(res["error"], "calendar request timed out")
                self.assertEqual(res["deadlines"], [10000])
                self.assertEqual(res["reads"], 2)
                self.assertTrue(res["recovered"])
                self.assertEqual(res["remaining"], 0)

    def test_failed_exception_read_does_not_paint_a_fresh_partial_snapshot(self):
        res = self._calendar(f"#view=day&date={self.DAY}", """
        const before = grid.textContent;
        feed.occurrences = [];
        t.routes["/api/schedule/exceptions"] = {status: 503, body: {}};
        cal.Calendar.reload();
        await settle();
        console.log(JSON.stringify({same: grid.textContent === before,
          error: cal.freshness.deadReason}));
        """)
        self.assertEqual(res, {"same": True, "error": "HTTP 503"})

    def test_drawer_timeout_is_unavailable_not_not_dialled_and_can_retry(self):
        res = self._calendar(f"#view=day&date={self.DAY}", """
        let expire;
        globalThis.setTimeout = fn => { expire = fn; return 1; };
        globalThis.clearTimeout = () => {};
        const original = globalThis.fetch;
        globalThis.fetch = (url, opts) => url.endsWith("/21")
          ? new Promise((resolve, reject) => opts.signal.addEventListener("abort",
              () => reject(new Error("aborted")), {once: true}))
          : original(url, opts);
        const opening = blocks[0].click();
        await settle();
        const checking = t.byId("cal-d-body").textContent;
        expire();
        await opening;
        await settle();
        const failed = t.byId("cal-d-body").textContent;
        globalThis.fetch = original;
        await grid.querySelectorAll(".cal-blk")[0].click();
        await settle();
        console.log(JSON.stringify({checking, failed,
          recovered: t.byId("cal-d-body").textContent}));
        """)
        self.assertIn("checking call log", res["checking"])
        self.assertNotIn("not dialled", res["checking"])
        self.assertIn("Call status unavailable: calendar request timed out", res["failed"])
        self.assertNotIn("not dialled", res["failed"])
        self.assertIn("not dialled", res["recovered"])

    def test_bootstrap_timeout_still_wires_navigation_and_retries(self):
        res = _run(f"""
        const t = install({{
          "/api/schedule/occurrences": {{timezone: "America/New_York", occurrences: [],
            generated_at: new Date().toISOString()}},
          "/api/schedule/exceptions": {{exceptions: {{}}, closures: []}},
        }});
        t.win.location.hash = "#view=day&date={self.DAY}";
        const deadlines = new Map();
        let id = 0;
        globalThis.setTimeout = fn => {{ deadlines.set(++id, fn); return id; }};
        globalThis.clearTimeout = n => deadlines.delete(n);
        const original = globalThis.fetch;
        let first = true;
        globalThis.fetch = (url, opts) => {{
          if (first) {{
            first = false;
            return new Promise((resolve, reject) => opts.signal.addEventListener("abort",
              () => reject(new Error("aborted")), {{once: true}}));
          }}
          return original(url, opts);
        }};
        const cal = await import("{PAGE}/calendar.js");
        const ready = cal.Calendar.init();
        await settle();
        [...deadlines.values()][0]();
        await ready;
        await settle();
        await t.byId("cal-next").click();
        await settle();
        console.log(JSON.stringify({{date: t.byId("cal-date").value,
          error: cal.freshness.deadReason, pending: deadlines.size}}));
        """)
        self.assertEqual(res, {"date": "2026-01-15", "error": None, "pending": 0})

    def test_failed_bootstrap_retries_server_today_before_choosing_a_date(self):
        res = _run(f"""
        const t = install({{
          "/api/schedule/occurrences": {{timezone: "America/New_York",
            occurrences: {self.OCCS}, generated_at: new Date().toISOString()}},
          "/api/schedule/exceptions": {{exceptions: {{}}, closures: []}},
        }});
        t.win.location.hash = "#view=week";
        const original = globalThis.fetch;
        let first = true;
        const urls = [];
        globalThis.fetch = (url, opts) => {{
          if (url.includes("occurrences")) {{
            urls.push(url);
            if (first) {{ first = false; return Promise.reject(new Error("offline")); }}
          }}
          return original(url, opts);
        }};
        const cal = await import("{PAGE}/calendar.js");
        await cal.Calendar.init();
        await settle();
        console.log(JSON.stringify({{urls, date: t.byId("cal-date").value,
          error: cal.freshness.deadReason}}));
        """)
        self.assertEqual(res, {
            "urls": ["/api/schedule/occurrences", "/api/schedule/occurrences",
                     "/api/schedule/occurrences?from=2026-01-12&to=2026-01-16"],
            "date": self.DAY, "error": None})

    def test_reopened_drawer_ignores_the_same_occurrences_old_response(self):
        res = self._calendar(f"#view=day&date={self.DAY}", """
        const original = globalThis.fetch;
        let release, aborted = false;
        globalThis.fetch = (url, opts) => {
          if (url.endsWith("/21")) {
            opts.signal.addEventListener("abort", () => { aborted = true; });
            return new Promise(resolve => { release = resolve; });
          }
          return original(url, opts);
        };
        const first = blocks[0].click();
        await settle();
        await t.byId("cal-d-close").click();
        globalThis.fetch = original;
        await grid.querySelectorAll(".cal-blk")[0].click();
        await settle();
        const fresh = t.byId("cal-d-body").textContent;
        release({ok: false, status: 503});
        await first;
        await settle();
        console.log(JSON.stringify({aborted, fresh,
          after: t.byId("cal-d-body").textContent}));
        """)
        self.assertTrue(res["aborted"])
        self.assertEqual(res["after"], res["fresh"])
        self.assertIn("not dialled", res["after"])
        self.assertNotIn("unavailable", res["after"])

    def test_week_view_is_one_column_per_weekday(self):
        res = self._calendar(f"#view=week&date={self.DAY}", """
        console.log(JSON.stringify({
          heads: grid.querySelectorAll(".cal-head-name").map(n => n.textContent),
          cols: grid.querySelectorAll(".cal-col").map(c => c.children.length),
          when: t.byId("cal-when").textContent,
        }));
        """)
        self.assertEqual(res["heads"], ["Monday", "Tuesday", "Wednesday",
                                        "Thursday", "Friday"])
        self.assertEqual(res["cols"], [0, 0, 2, 0, 0])
        self.assertEqual(res["when"], "Week of 2026-01-12 → 2026-01-16")


@unittest.skipUnless(shutil.which("node"), "node not available")
class SchedulePageEntryTest(unittest.TestCase):
    def test_main_wires_every_panel_and_loads_the_page(self):
        res = _run(f"""
        const t = install({{
          "/api/status": {{devices: [{{name: "Room A", type: "codec", ip: "10.0.0.1"}},
                                     {{name: "Pexip", type: "pexip"}}]}},
          "/api/schedule/layouts": {{layouts: [{{value: "one_main", label: "Full"}}],
                                    default: "one_main"}},
          "/api/vmrs": {{vmrs: [], suggested_alias: "60001"}},
          "/api/external-destinations": {{external_destinations: []}},
          "/api/schedule/series": {{series: []}},
          "/api/schedule/exceptions": {{exceptions: {{}}, closures: [], districts: []}},
          "/api/schedule/occurrences": {{timezone: "America/New_York", occurrences: [],
                                        generated_at: new Date().toISOString()}},
        }});
        t.win.location.hash = "#view=day&date=2026-01-14";
        await import("{PAGE}/main.js");
        await settle(200);
        console.log(JSON.stringify({{
          rooms: t.byId("s-participants").options.map(o => o.value),
          layout: t.byId("s-layout").options.map(o => o.textContent),
          alias: t.byId("v-alias").value,
          from: /^\\d{{4}}-\\d{{2}}-\\d{{2}}$/.test(t.byId("o-from").value),
          empty: t.byId("cal-empty").textContent,
          fetched: [...new Set(t.requests.map(r => r.url.split("?")[0]))].sort(),
        }}));
        """)
        self.assertEqual(res["rooms"], ["Room A"])
        self.assertEqual(res["layout"], ["Default (Full)", "Full"])
        self.assertEqual(res["alias"], "60001")
        self.assertTrue(res["from"])
        self.assertEqual(res["empty"], "No classes scheduled for Wednesday 14 January 2026.")
        self.assertEqual(res["fetched"], [
            "/api/closings/decisions", "/api/closings/health",
            "/api/external-destinations", "/api/schedule/exceptions",
            "/api/schedule/layouts", "/api/schedule/occurrences",
            "/api/schedule/series", "/api/status", "/api/vmrs"])


@unittest.skipUnless(shutil.which("node"), "node not available")
class ClosingsCardTest(unittest.TestCase):
    """The read-only Closings (shadow) card on the No-School Days panel."""
    DECISIONS = """{mode: "shadow", decisions: [
      {date: "2026-11-13", district: "Hilltop", verdict: "would_close",
       verdict_words: "would close", until_time: null,
       decided_at: "2026-11-12 19:05", before_deadline: true,
       impact: {cancelled: [{name: "French 3", start_time: "08:00",
                             occurrence_id: 1135}], trimmed: [], listed: []}},
      {date: "2026-11-13", district: "Southwood", verdict: "would_delay",
       verdict_words: "would delay", until_time: "10:00",
       decided_at: "2026-11-13 07:50", before_deadline: false,
       impact: {cancelled: [], trimmed: [], listed: []}}]}"""
    HEALTH = """{mode: "shadow", sources_ok: 18, sources_total: 19,
      last_pass_at: "2026-11-12 19:05", sources: [
        {label: "Metro TV North County", last_parse_state: "fetch_error",
         last_error_class: "tls"},
        {label: "Valley News North", last_parse_state: "ok_empty"}]}"""

    def test_the_card_lists_verdicts_with_their_impact_and_health(self):
        res = _run(f"""
        const t = install({{"/api/closings/decisions": {self.DECISIONS},
                            "/api/closings/health": {self.HEALTH}}});
        const m = await import("{PAGE}/closings.js");
        await m.reloadClosings();
        const rows = t.byId("closings-rows");
        console.log(JSON.stringify({{
          rows: {_cells('rows')},
          health: t.byId("closings-health").textContent,
        }}));
        """)
        self.assertEqual(res["rows"], [
            ["2026-11-13", "Hilltop", "would close", "2026-11-12 19:05",
             "cancel French 3 08:00 (occ 1135)"],
            ["2026-11-13", "Southwood", "would delay (until 10:00)",
             "2026-11-13 07:50 (after deadline)", "no class affected"]])
        self.assertEqual(res["health"],
                         "Sources OK: 18/19, last pass 2026-11-12 19:05. "
                         "Failing: Metro TV North County (tls)")

    def test_nothing_seen_and_watcher_off(self):
        res = _run(f"""
        const t = install({{"/api/closings/decisions": {{decisions: []}},
                            "/api/closings/health": {{mode: "off"}}}});
        const m = await import("{PAGE}/closings.js");
        await m.reloadClosings();
        console.log(JSON.stringify({{
          rows: {_cells('t.byId("closings-rows")')},
          health: t.byId("closings-health").textContent,
        }}));
        """)
        self.assertEqual(res["rows"], [["Nothing seen for our districts."]])
        self.assertEqual(res["health"], "Watcher off (closings.mode).")


if __name__ == "__main__":
    unittest.main()
