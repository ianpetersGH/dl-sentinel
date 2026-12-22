"""The page modules static/js/pages/{room,reports,dashboard,tutoring}.js
under Node, with tests/js/fake_dom.mjs standing in for the browser.

Each test calls the module's start() the way its template does, lets the
fetches settle, and prints what the page shows as JSON. Each also pins the
API path the page reads, which used to be visible in the rendered template
and now lives in the module.
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGES = "./sentinel/static/js/pages"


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


@unittest.skipUnless(shutil.which("node"), "node not available")
class RoomPageTest(unittest.TestCase):
    ROOM = """{
      generated_at: new Date().toISOString(), window_days: 30,
      from_date: "2026-10-04", to_date: "2026-11-03", timezone: "America/New_York",
      device: {name: "Room A", school: "Applegate", ip: "10.0.0.5", model: "Room Kit",
        status: "OK", last_poll: null, last_seen: null, last_change: null,
        uptime_24h: 100, uptime_7d: 99.5, sparkline_24h: "",
        scorecard_30d: {attempts: 12, first_try_pct: 91.7, failed: 1,
                        mid_class_drops: 0, trend: "stable", last_failure: null},
        events: [{ts: "2026-11-03 08:00", kind: "status", from: "DOWN", to: "OK"}]},
      config: {protocol: "https", port: 443, sip_uri: "rooma@example.org",
               auto_answer: true, mute_on_connect: null, monitor: true, type: "codec"},
      legs: [{occurrence_date: "2026-11-02", series_name: "Ecology",
              session_created_at: "2026-11-02T13:00:05+00:00", state: "connected",
              connected_at: "2026-11-02T13:00:20+00:00",
              disconnected_at: "2026-11-02T13:45:20+00:00", attempts: 2,
              pexip_verified: true, dial_direction: "pexip", last_error: null}],
    }"""

    def test_recorded_drops_explain_incomplete_legacy_history(self):
        res = _run(f"""
        const room = {self.ROOM};
        room.device.scorecard_30d.mid_class_drops = 3;
        room.device.scorecard_30d.drop_count_note =
          "Recorded drops. Earlier history may be incomplete; 1 legacy leg has no counter.";
        const t = install({{"/api/room/": room}});
        const page = await import("{PAGES}/room.js");
        page.start("Room A");
        await settle();
        console.log(JSON.stringify(t.byId("scorecard").textContent));
        """)
        self.assertIn("recorded mid-class drops3", res)
        self.assertIn("1 legacy leg has no counter", res)

    def test_the_room_and_its_classes(self):
        res = _run(f"""
        const t = install({{"/api/room/": {self.ROOM}}});
        const page = await import("{PAGES}/room.js");
        page.start("Room A");
        await settle();
        const legs = t.byId("classes").querySelectorAll("tbody tr")
          .map(tr => tr.children.map(td => td.textContent));
        console.log(JSON.stringify({{
          url: t.requests[0].url, name: t.byId("room-name").textContent,
          ident: t.byId("room-ident").textContent,
          codec: t.byId("codec-link").href, shown: t.byId("page").style.display,
          title: document.title,
          stats: t.byId("scorecard").children.map(s => s.textContent),
          legs, spark: t.byId("spark-note").textContent,
          events: t.byId("events").textContent,
          note: t.byId("config-note").textContent,
        }}));
        """)
        self.assertEqual(res["url"], "/api/room/Room%20A")
        self.assertEqual(res["name"], "Room A")
        self.assertEqual(res["ident"], "Applegate · 10.0.0.5 · Room Kit")
        self.assertEqual(res["codec"], "https://10.0.0.5")
        self.assertEqual(res["shown"], "")
        self.assertEqual(res["title"], "DL SENTINEL - Room A")
        self.assertIn("first try91.7%", res["stats"])
        self.assertEqual(res["legs"], [["2026-11-02", "Ecology", "08:00:05 GMT-5",
                                        "connected", "08:00:20 GMT-5", "45m 00s",
                                        "Pexip dial-out · 2 attempts"]])
        self.assertIn("answered no poll", res["spark"])
        self.assertEqual(res["events"], "2026-11-03 08:00  status  DOWN -> OK")
        self.assertIn("“Pull room in” is available", res["note"])

    def test_utc_times_render_in_configured_zone_and_legacy_duration_is_unknown(self):
        res = _run(f"""
        const room = {self.ROOM};
        room.timezone = "Pacific/Honolulu";
        room.legs = [{{...room.legs[0], session_date: "2026-11-01",
          session_created_at: "2026-11-02T01:00:00+00:00",
          connected_at: "2026-11-02T01:00:30+00:00",
          disconnected_at: "2026-11-02T01:01:30+00:00"}},
          {{...room.legs[0], session_created_at: "2026-11-01T01:00:00",
          connected_at: "2026-11-01T01:30:00", disconnected_at: "2026-11-01T01:45:00"}},
          {{...room.legs[0], disconnected_at: null, session_state: "disconnected"}}];
        const t = install({{"/api/room/": room}});
        const page = await import("{PAGES}/room.js");
        page.start("Room A");
        await settle();
        console.log(JSON.stringify(t.byId("classes").querySelectorAll("tbody tr")
          .map(tr => tr.children.map(td => td.textContent))));
        """)
        self.assertEqual(res[0][:6], ["2026-11-01", "Ecology", "15:00:00 GMT-10",
                                     "connected", "15:00:30 GMT-10", "1m 00s"])
        self.assertEqual(res[1][2], "01:00:00 (zone unknown)")
        self.assertEqual(res[1][5], "—")
        self.assertIn("Legacy local time; timezone unknown", res[1][6])
        self.assertEqual(res[2][5], "—")

    def test_only_vmr_legs_get_an_unverified_pexip_note(self):
        res = _run(f"""
        const room = {self.ROOM};
        room.legs = ["external", "vmr"].map(kind => ({{...room.legs[0],
          destination_kind: kind, pexip_verified: false, dial_direction: "codec"}}));
        const t = install({{"/api/room/": room}});
        const page = await import("{PAGES}/room.js");
        page.start("Room A");
        await settle();
        console.log(JSON.stringify(t.byId("classes").querySelectorAll("tbody tr")
          .map(tr => tr.children.at(-1).textContent)));
        """)
        self.assertNotIn("Pexip", res[0])
        self.assertIn("not Pexip-verified", res[1])

    def test_an_unknown_room_says_so_without_claiming_lost_contact(self):
        res = _run(f"""
        const t = install({{"/api/room/": {{status: 404, body: {{description: "No room called Room Z."}}}}}});
        const page = await import("{PAGES}/room.js");
        page.start("Room Z");
        await settle();
        console.log(JSON.stringify({{
          error: t.byId("load-error").textContent,
          freshness: t.byId("freshness").style.display,
          banner: t.byId("conn-error").style.display || "",
        }}));
        """)
        self.assertEqual(res, {"error": "No room called Room Z.",
                               "freshness": "none", "banner": ""})


@unittest.skipUnless(shutil.which("node"), "node not available")
class ReportsPageTest(unittest.TestCase):
    SETUP = f"""
        const t = install({{
          "/api/status": {{devices: [{{name: "Room B", school: "Southwood"}},
                                     {{name: "Room A", school: "Applegate"}}]}},
          "/api/schedule/series": {{series: [{{id: 2, name: "Spanish"}}, {{id: 1, name: "Ecology"}}]}},
          "/api/reports/": url => {{
            const name = url.split("?")[0].split("/").pop();
            const stamp = "2026-11-03T10:00:00";
            if (name === "class_delivery") return {{generated_at: stamp,
              totals: {{success_rate: 95, scheduled: 4}},
              columns: ["group", "scheduled"], rows: [{{group: "2026-11-02", scheduled: 4}}]}};
            if (name === "media_quality") return {{generated_at: stamp, no_data: true}};
            if (name === "errors_and_failures") return {{generated_at: stamp, rows: [],
              top_errors: [["Timeout", 3]]}};
            return {{generated_at: stamp, rows: []}};
          }},
        }});
        options(t.byId("scope-kind"), ["all", "school", "room", "series"]).value = "all";
        options(t.byId("group"), ["day", "week"]).value = "day";
        const page = await import("{PAGES}/reports.js");
        page.start();
        await settle();
        const section = name => t.byId("section-" + name);
    """

    def test_drop_count_note_and_recorded_count_are_visible(self):
        setup = self.SETUP.replace(
            'if (name === "media_quality")',
            'if (name === "room_reliability") return {generated_at: stamp, '
            'columns: ["device_name", "mid_class_drops", "drop_count_note"], '
            'rows: [{device_name: "Room A", mid_class_drops: 3, '
            'drop_count_note: "1 legacy leg has no counter; earlier history may be incomplete."}]}; '
            'if (name === "media_quality")')
        res = _run(setup + """
        console.log(JSON.stringify(section("room_reliability").textContent));
        """)
        self.assertIn("recorded mid-class drops", res)
        self.assertIn("Room A3", res)
        self.assertIn("1 legacy leg has no counter", res)

    def test_unfinished_classes_are_not_labelled_as_future_only(self):
        res = _run(self.SETUP.replace("success_rate: 95, scheduled: 4",
                                     "success_rate: 95, scheduled: 4, still_to_run: 3") + """
        console.log(JSON.stringify(section("class_delivery").textContent));
        """)
        self.assertIn("pending or unfinished3", res)
        self.assertNotIn("still to run", res)

    def test_every_report_loads_for_this_week(self):
        res = _run(self.SETUP + """
        const cd = section("class_delivery");
        const bar = cd.querySelector(".stats").querySelectorAll("svg")[0];
        console.log(JSON.stringify({
          sections: t.byId("reports").children.length,
          url: t.requests.find(r => r.url.startsWith("/api/reports/class_delivery")).url,
          csv: t.byId("csv-class_delivery").href,
          stats: cd.querySelector(".stats").children.map(s => s.children[0].textContent),
          fill: bar.children[1].getAttribute("width") + " " + bar.children[1].getAttribute("fill"),
          table: cd.querySelector(".table-body").querySelectorAll("td").map(td => td.textContent),
          media: section("media_quality").querySelector(".table-body").textContent,
          errors: section("errors_and_failures").querySelectorAll("li").map(li => li.textContent),
          scope: t.byId("scope-value").disabled,
          from: t.byId("from").value, to: t.byId("to").value,
          fresh: t.byId("fresh-label").textContent,
        }));
        """)
        self.assertEqual(res["sections"], 11)
        self.assertRegex(res["url"], r"^/api/reports/class_delivery\?from=\d{4}-\d\d-\d\d"
                                     r"&to=\d{4}-\d\d-\d\d&scope=all&group=day$")
        self.assertTrue(res["csv"].endswith("&format=csv"))
        self.assertEqual(res["stats"], ["success rate", "scheduled"])
        self.assertEqual(res["fill"], "152 var(--ok)")
        self.assertEqual(res["table"], ["2026-11-02", "4"])
        self.assertIn("packet loss measured", res["media"])
        self.assertEqual(res["errors"], ["Timeout — 3"])
        self.assertTrue(res["scope"])
        self.assertLessEqual(res["from"], res["to"])
        self.assertEqual(res["fresh"], "data as of ")

    def test_scope_values_and_the_range_check(self):
        res = _run(self.SETUP + """
        t.byId("scope-kind").value = "school";
        await t.byId("scope-kind").dispatch("change");
        const schools = t.byId("scope-value").options.map(o => o.textContent);
        t.byId("scope-kind").value = "series";
        await t.byId("scope-kind").dispatch("change");
        const series = t.byId("scope-value").options.map(o => [o.value, o.textContent]);
        t.byId("from").value = "2026-11-05";
        t.byId("to").value = "2026-11-01";
        const before = t.requests.length;
        await t.byId("run").click();
        console.log(JSON.stringify({schools, series,
          label: t.byId("scope-value-label").style.display,
          msg: t.byId("range-msg").textContent, fetched: t.requests.length - before}));
        """)
        self.assertEqual(res["schools"], ["Applegate", "Southwood"])
        self.assertEqual(res["series"], [["1", "Ecology"], ["2", "Spanish"]])
        self.assertEqual(res["label"], "flex")
        self.assertEqual(res["msg"], "“To” must not be before “from”.")
        self.assertEqual(res["fetched"], 0)


@unittest.skipUnless(shutil.which("node"), "node not available")
class DashboardPageTest(unittest.TestCase):
    SETUP = f"""
        const status = {{generated_at: new Date().toISOString(),
          summary: {{up: 1, total: 2, in_call: 1, warn: 0, down: 1}},
          dial_direction: {{effective: "pexip", source: "config", config: "pexip"}},
          devices: [
            {{name: "Room A", school: "Applegate", ip: "10.0.0.5", port: 443, type: "codec",
              sip_address: "rooma@example.org", status: "IN_CALL", monitor: true, uptime_pct: 99}},
            {{name: "Room B", school: "Southwood", ip: "10.0.0.6", port: 80, type: "codec",
              status: "DOWN", monitor: true, uptime_pct: null}}]}};
        const t = install({{
          "/api/status": status,
          "/api/log": {{lines: ["one", "two"]}},
          "/api/alerts": {{active: [{{id: 1, severity: "critical", title: "Room down",
            message: "Room B is down", device_name: "Room B", ts: "2026-11-03T08:00:00"}}],
            recent_resolved: [], unalerted_failing: []}},
          "/api/sessions": {{sessions: [{{id: 7, state: "active", destination: "60001",
            legs: [{{device_name: "Room A", state: "connected", attempts: 1, pexip_verified: true}}]}}]}},
          "/api/external-destinations": {{external_destinations: []}},
          "/api/connect": {{destination: "60001@vmr"}},
          "/api/device/": {{}},
        }});
        for (const key of ["name", "school", "ip", "sip", "status", "uptime"]) {{
          const th = document.createElement("th");
          th.dataset.sort = key;
          const arrow = document.createElement("span");
          arrow.className = "sort-arrow";
          th.appendChild(arrow);
          document.body.appendChild(th);
        }}
        const page = await import("{PAGES}/dashboard.js");
        page.start();
        await settle();
        const rows = () => t.byId("rows").children.map(tr => tr.children[1].textContent);
    """

    def test_the_fleet_table_alerts_and_sessions(self):
        res = _run(self.SETUP + """
        const first = t.byId("rows").children[0].children;
        console.log(JSON.stringify({
          status: t.requests.some(r => r.url === "/api/status"),
          summary: t.byId("summary").textContent,
          tones: t.byId("summary").querySelectorAll("span").map(n => n.className),
          dial: t.byId("dial-direction").textContent,
          row: first.map(td => td.textContent),
          links: t.byId("rows").children.map(tr => tr.children[3].children[0].href),
          alerts: t.byId("alerts-panel").classList.contains("has-alerts"),
          card: t.byId("alerts-rooms").children.map(c => c.querySelector(".name").textContent),
          sessions: t.byId("sessions").children.map(d => d.children[0].textContent),
          log: t.byId("log-pane").textContent,
          hide: typeof window.hideDetail,
        }));
        """)
        self.assertTrue(res["status"])
        self.assertEqual(res["summary"], "1/2 up · 1 in call · 0 warn · 1 down")
        self.assertEqual(res["tones"], ["", "in-call", "zero", "down"])
        self.assertEqual(res["dial"], "Pexip dials rooms")
        self.assertEqual(res["row"][1:5], ["Room A", "Applegate", "10.0.0.5", "rooma@example.org"])
        self.assertEqual(res["links"], ["https://10.0.0.5", "http://10.0.0.6"])
        self.assertTrue(res["alerts"])
        self.assertEqual(res["card"], ["Room B"])
        self.assertEqual(res["sessions"], ["#7  ⇄ 60001  — ACTIVEDisconnect"])
        self.assertEqual(res["log"], "one\ntwo")
        self.assertEqual(res["hide"], "function")

    def test_sort_and_filter(self):
        res = _run(self.SETUP + """
        const name = document.querySelector('th[data-sort="name"]');
        await name.click(); const asc = rows();
        await name.click(); const desc = rows();
        await name.click(); const none = rows();
        t.byId("filter").value = "southw";
        await t.byId("filter").dispatch("input");
        console.log(JSON.stringify({asc, desc, none,
          arrow: name.children[0].textContent,
          hidden: t.byId("rows").children.map(tr => tr.hidden)}));
        """)
        self.assertEqual(res["asc"], ["Room A", "Room B"])
        self.assertEqual(res["desc"], ["Room B", "Room A"])
        self.assertEqual(res["none"], ["Room A", "Room B"])
        self.assertEqual(res["arrow"], "")
        self.assertEqual(res["hidden"], [True, False])

    def test_failed_disconnect_keeps_a_gated_retry_and_the_error(self):
        setup = self.SETUP.replace('state: "active"', 'state: "disconnect_failed"')
        setup = setup.replace('pexip_verified: true',
                              'pexip_verified: true, error: "hangup timed out"')
        res = _run(setup + """
        const session = t.byId("sessions").children[0];
        const head = session.children[0];
        const button = head.children[0];
        t.answers.confirm = false;
        await button.click();
        const declined = t.requests.filter(r => r.method === "POST").length;
        t.answers.confirm = true;
        await button.click();
        console.log(JSON.stringify({head: head.textContent, text: session.textContent,
          declined, posted: t.requests.filter(r => r.method === "POST").map(r => r.url)}));
        """)
        self.assertIn("DISCONNECT FAILED", res["head"])
        self.assertIn("Retry disconnect", res["head"])
        self.assertIn("hangup timed out", res["text"])
        self.assertEqual(res["declined"], 0)
        self.assertEqual(res["posted"], ["/api/sessions/7/disconnect"])

    def test_connect_asks_before_dialling_a_room_already_in_a_call(self):
        res = _run(self.SETUP + """
        const pick = t.byId("connect-devices");
        pick.options[0].selected = true;              // Room A, IN_CALL
        t.byId("connect-kind").value = "vmr";
        t.byId("connect-dest").value = "60001";
        t.answers.confirm = false;
        await t.byId("connect-btn").click();
        const declined = t.requests.filter(r => r.url === "/api/connect").length;
        t.answers.confirm = true;
        await t.byId("connect-btn").click();
        const sent = t.requests.find(r => r.url === "/api/connect").body;
        console.log(JSON.stringify({declined, sent, asked: t.dialogs.confirm.length,
                                    msg: t.byId("connect-msg").textContent}));
        """)
        self.assertEqual(res["declined"], 0)
        self.assertEqual(res["asked"], 2)
        self.assertEqual(res["sent"], {"devices": ["Room A"], "destination": "60001"})
        self.assertEqual(res["msg"], "dialling 60001@vmr")

    def test_pausing_a_room_asks_first(self):
        res = _run(self.SETUP + """
        t.answers.confirm = false;
        const toggle = t.byId("rows").children[0].children[0].children[1];
        await toggle.onclick({stopPropagation() {}});
        console.log(JSON.stringify({
          label: toggle.textContent, asked: t.dialogs.confirm.length,
          posted: t.requests.filter(r => r.method === "POST").length}));
        """)
        self.assertEqual(res, {"label": "⏸", "asked": 1, "posted": 0})


@unittest.skipUnless(shutil.which("node"), "node not available")
class TutoringPageTest(unittest.TestCase):
    SESSIONS = """[
      {id: 1, week_start: "2026-01-12", date: "2026-01-14", day: "Wednesday",
       start_time: "15:00", end_time: "15:30",
       starts_at_utc: "2026-01-14T20:00:00+00:00", ends_at_utc: "2026-01-14T20:30:00+00:00",
       course: "Math", district: "Applegate", tutor_name: "A. Tutor",
       tutor_email: "a@example.org", meeting_id: "2125550123", state: "scheduled",
       state_detail: null, final: false, variances: []},
      {id: 2, week_start: "2026-01-12", date: "2026-01-14", day: "Wednesday",
       start_time: "16:00", end_time: "17:00",
       starts_at_utc: "2026-01-14T21:00:00+00:00", ends_at_utc: "2026-01-14T22:00:00+00:00",
       course: "Science", district: "Southwood", tutor_name: "B. Tutor",
       tutor_email: "b@example.org", meeting_id: "2125550124", state: "scheduled",
       state_detail: null, final: false, variances: []}]"""

    def _page(self, then):
        return _run(f"""
        const t = install({{
          "/api/tutoring/sessions": {{today: "2026-01-14", week_start: "2026-01-12",
            from: "2026-01-12", to: "2026-01-18", generated_at: new Date().toISOString(),
            monitor: {{zoom_configured: false}}, sessions: {self.SESSIONS}}},
          "/api/tutoring/weeks": {{weeks: [{{week_start: "2026-01-12", sessions: 2,
            imported_at: "2026-01-10T09:00:00"}}]}},
        }});
        t.win.location.hash = "";
        const page = await import("{PAGES}/tutoring.js");
        page.start({{canDelete: true}});
        await settle();
        {then}
        """)

    def test_the_week_loads_from_the_tutoring_api_only(self):
        res = self._page("""
        console.log(JSON.stringify({
          urls: t.requests.map(r => r.url),
          banner: t.byId("zoom-banner").hidden ? "" : t.byId("zoom-banner").textContent,
          heads: t.byId("cal-grid").querySelectorAll(".cal-head-name").map(n => n.textContent),
          blocks: t.byId("cal-grid").querySelectorAll(".cal-blk").length,
          sessions: t.byId("week-rows").children.length,
          weeks: t.byId("weeks-rows").children.map(tr => tr.children[0].textContent),
          hash: t.win.location.hash,
          legend: t.byId("cal-legend").children.length,
        }));
        """)
        self.assertEqual(res["urls"], ["/api/tutoring/sessions", "/api/tutoring/weeks"])
        self.assertIn("top-level zoom block", res["banner"])
        self.assertEqual(len(res["heads"]), 2)
        self.assertEqual(res["blocks"], 2)
        self.assertEqual(res["sessions"], 2)
        self.assertEqual(res["weeks"], ["2026-01-12"])
        self.assertTrue(res["hash"].startswith("#view=day&date=2026-01-14"))
        self.assertGreater(res["legend"], 2)

    def test_a_block_opens_the_drawer_and_remove_week_asks_first(self):
        res = self._page("""
        await t.byId("cal-grid").querySelectorAll(".cal-blk")[0].click();
        await settle();
        const open = t.byId("cal-drawer").classList.contains("open");
        const name = t.byId("cal-d-name").textContent;
        t.answers.confirm = false;
        await t.byId("weeks-rows").children[0].children[3].children[1].click();
        console.log(JSON.stringify({open, name,
          detail: t.requests.some(r => r.url === "/api/tutoring/sessions/1"),
          asked: t.dialogs.confirm.length,
          deletes: t.requests.filter(r => r.method === "DELETE").length}));
        """)
        self.assertTrue(res["open"])
        self.assertIn("Math", res["name"])
        self.assertTrue(res["detail"])
        self.assertEqual(res["asked"], 1)
        self.assertEqual(res["deletes"], 0)


@unittest.skipUnless(shutil.which("node"), "node not available")
class NavBarTest(unittest.TestCase):
    """static/js/nav.js: the badges on the tab bar every page shares."""
    SETUP = """
        let nav = {};
        const t = install({"/api/nav": () => nav});
        const ul = t.byId("nav-tabs");
        for (const key of ["dashboard", "board", "schedule", "reports", "tutoring"]) {
          const li = document.createElement("li");
          const a = document.createElement("a");
          a.dataset.tab = key;
          li.appendChild(a);
          ul.appendChild(li);
        }
        const navjs = await import("./sentinel/static/js/nav.js");
        const badges = () => ul.querySelectorAll("a[data-tab]").flatMap(a => {
          const b = a.querySelector(".badge");
          return b ? [[a.dataset.tab, b.textContent, b.className, b.title]] : [];
        });
        const BUSY = {alerts: {critical: 1, warning: 2, info: 0},
                      classes: {live: 2, partial: 1}, tutoring: {live: 1}};
    """

    def test_a_busy_fleet_badges_three_tabs_with_glyph_and_tone(self):
        res = _run(self.SETUP + """
        nav = BUSY;
        await navjs.refreshBadges();
        console.log(JSON.stringify({url: t.requests[0].url, badges: badges()}));
        """)
        self.assertEqual(res["url"], "/api/nav")
        self.assertEqual(res["badges"], [
            ["dashboard", "✖ 3", "badge down", "Open alerts: 1 critical, 2 warning"],
            ["board", "◐ 2 live", "badge warn",
             "2 classes on air (1 has a room not connected)"],
            ["tutoring", "1 live", "badge live",
             "1 tutoring session in its meeting now"],
        ])

    def test_a_quiet_fleet_clears_every_badge(self):
        res = _run(self.SETUP + """
        nav = BUSY;
        await navjs.refreshBadges();
        nav = {alerts: {critical: 0, warning: 0, info: 0},
               classes: {live: 0, partial: 0}, tutoring: {live: 0}};
        await navjs.refreshBadges();
        console.log(JSON.stringify(badges()));
        """)
        self.assertEqual(res, [])

    def test_the_tone_follows_the_worst_alert(self):
        res = _run(self.SETUP + """
        const out = [];
        for (const alerts of [{critical: 0, warning: 2, info: 1},
                              {critical: 0, warning: 0, info: 1}]) {
          nav = {alerts};
          await navjs.refreshBadges();
          out.push(badges()[0].slice(1, 3));
        }
        nav = {classes: {live: 1, partial: 0}};
        await navjs.refreshBadges();
        out.push(badges()[0].slice(1, 3));
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res, [["◐ 3", "badge warn"], ["1", "badge"],
                               ["1 live", "badge live"]])

    def test_a_failed_read_keeps_the_counts_greyed(self):
        res = _run(self.SETUP + """
        nav = BUSY;
        await navjs.refreshBadges();
        t.routes["/api/nav"] = {status: 500, body: {}};
        await navjs.refreshBadges();
        const failed = {stale: ul.classList.contains("stale"), n: badges().length};
        t.routes["/api/nav"] = () => BUSY;
        await navjs.refreshBadges();
        console.log(JSON.stringify({failed, recovered: ul.classList.contains("stale")}));
        """)
        self.assertEqual(res["failed"], {"stale": True, "n": 3})
        self.assertFalse(res["recovered"])


if __name__ == "__main__":
    unittest.main()
