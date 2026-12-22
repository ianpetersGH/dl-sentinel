"""Unit tests for pure JavaScript functions exported by static ES modules (Issue #66)."""

import json
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
JS_DIR = ROOT / "sentinel" / "static" / "js"


def _eval_js(script: str):
    """Executes a small Node.js script importing static ES modules and returns stdout JSON."""
    runner = f"""
    import * as dates from "./sentinel/static/js/dates.js";
    import * as board from "./sentinel/static/js/board.js";
    import * as cal from "./sentinel/static/js/calendar.js";
    import * as dash from "./sentinel/static/js/dashboard.js";
    import * as sched from "./sentinel/static/js/schedule.js";
    import * as alerts from "./sentinel/static/js/alerts.js";
    import * as api from "./sentinel/static/js/api.js";
    import * as gate from "./sentinel/static/js/gate.js";

    {script}
    """
    cmd = [shutil.which("node"), "--input-type=module", "-e", runner]
    # Node always emits UTF-8. Windows' preferred text encoding can differ,
    # which corrupts the UI's Unicode labels before json.loads sees them.
    res = subprocess.run(
        cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        check=True)
    return json.loads(res.stdout)


@unittest.skipUnless(shutil.which("node"), "node not available")
class JSPureFunctionsTest(unittest.TestCase):

    # -- authenticated fetch -------------------------------------------------

    def test_auth_fetch_adds_csrf_and_redirects_an_expired_session(self):
        res = _eval_js("""
        let assigned = null;
        let sent = null;
        globalThis.document = {
          querySelector: () => ({content: "csrf-from-page"}),
        };
        globalThis.window = {
          location: {
            pathname: "/schedule", search: "?from=2026-08-10",
            assign: value => { assigned = value; },
          },
        };
        globalThis.fetch = (url, opts) => {
          sent = {url, csrf: opts.headers.get("X-CSRF-Token")};
          return Promise.resolve({status: 401});
        };
        await api.authFetch("/api/schedule/series", {method: "POST"});
        console.log(JSON.stringify({sent, assigned}));
        """)
        self.assertEqual(res["sent"], {
            "url": "/api/schedule/series", "csrf": "csrf-from-page"})
        self.assertEqual(
            res["assigned"],
            "/login?next=%2Fschedule%3Ffrom%3D2026-08-10")

    # -- agreementNote --------------------------------------------------------

    def test_agreement_note(self):
        res = _eval_js("""
        const out = {
          healthy: board.agreementNote({leg_state: "connected", device_status: "IN_CALL", pexip_verified: true}),
          bugfix_space: board.agreementNote({leg_state: "connected", device_status: "IN_CALL"}),
          disagree: board.agreementNote({leg_state: "connected", device_status: "OFF"}),
          unverified: board.agreementNote({leg_state: "connected", device_status: "IN_CALL", pexip_verified: false}),
          disconnected: board.agreementNote({leg_state: "disconnected"}),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertIsNone(res["healthy"])
        self.assertIsNone(res["bugfix_space"])  # "IN_CALL" with underscore must NOT trigger agreement mismatch
        self.assertEqual(res["disagree"], "poller sees OFF")
        self.assertEqual(res["unverified"], "not confirmed by Pexip")
        self.assertIsNone(res["disconnected"])

    # -- readiness pill -------------------------------------------------------

    def test_ready_label(self):
        """The pill states the good news once the rooms are in. Before this
        a working class read "no problems" at best, and amber saying both
        rooms were busy in another call at worst."""
        res = _eval_js("""
        const conn = (n, total) => ({readiness: {
          ready: true,
          connected_rooms: Array.from({length: n}, (_, i) => `Room ${i + 1}`),
          rooms: Array.from({length: total}, () => ({})),
        }});
        const out = {
          all_in:   board.readyLabel(conn(2, 2)),
          one_room: board.readyLabel(conn(1, 1)),
          partial:  board.readyLabel(conn(1, 2)),
          none_in:  board.readyLabel(conn(0, 2)),
          not_ready: board.readyLabel({readiness: {
            ready: false, reasons: ["Room 1 is DOWN"], rooms: [{}, {}]}}),
          no_reason: board.readyLabel({readiness: {ready: false}}),
          empty:    board.readyLabel({}),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["all_in"], "✔ all 2 rooms connected")
        self.assertEqual(res["one_room"], "✔ room connected")
        self.assertEqual(res["partial"], "✔ 1 of 2 rooms connected")
        self.assertEqual(res["none_in"], "✔ no problems")
        self.assertEqual(res["not_ready"], "⚠ Room 1 is DOWN")
        self.assertEqual(res["no_reason"], "⚠ not ready")
        self.assertEqual(res["empty"], "⚠ not ready")

    def test_ready_detail(self):
        res = _eval_js("""
        const cls = {readiness: {
          ready: true, connected_rooms: ["Hillcrest DL Room 2", "Westlake DL Room 1"],
          rooms: [{}, {}]}};
        const partial = {readiness: {
          ready: true, connected_rooms: ["Hillcrest DL Room 2"], rooms: [{}, {}]}};
        const out = {
          all_in:  board.readyDetail(cls, {text: "VMR 60008"}),
          no_dest: board.readyDetail(cls, null),
          partial: board.readyDetail(partial, {text: "VMR 60008"}),
          none_in: board.readyDetail({readiness: {ready: true, rooms: [{}]}}, null),
          starting: board.readyDetail({readiness: {
            ready: false, connected_rooms: [], rooms: [{}, {}],
            reasons: ["Current class calls are not confirmed connected: Room A, Room B"]}}, null),
          unknown: board.readyDetail({}, null),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(
            res["all_in"],
            "Every room is connected to VMR 60008: "
            "Hillcrest DL Room 2, Westlake DL Room 1.")
        self.assertEqual(
            res["no_dest"],
            "Every room is connected: Hillcrest DL Room 2, Westlake DL Room 1.")
        self.assertIn("Connected to VMR 60008: Hillcrest DL Room 2.",
                      res["partial"])
        self.assertIn("No problems detected", res["none_in"])
        self.assertEqual(res["starting"], "Current class calls are not confirmed connected: Room A, Room B")
        self.assertEqual(res["unknown"], "Class readiness is not confirmed.")

    # -- clashes --------------------------------------------------------------

    def test_clashes(self):
        res = _eval_js("""
        const occs = [
          {occurrence_id: 1, date: "2026-07-24", start_min: 500, end_min: 560, participants: ["Room A", "Room B"]},
          {occurrence_id: 2, date: "2026-07-24", start_min: 530, end_min: 590, participants: ["Room B", "Room C"]},
          {occurrence_id: 3, date: "2026-07-24", start_min: 600, end_min: 660, participants: ["Room B"]},
        ];
        console.log(JSON.stringify(cal.clashes(occs)));
        """)
        self.assertEqual(res["1"], ["Room B"])
        self.assertEqual(res["2"], ["Room B"])
        self.assertNotIn("3", res)

    def test_clashes_dedupes_a_room_shared_with_two_other_classes(self):
        # #169: a stray semicolon made the dedupe guard a no-op, so a class
        # overlapping two others on the same room listed that room twice.
        # Three pairwise-overlapping classes all sharing Room B is the
        # smallest case that triggers it.
        res = _eval_js("""
        const occs = [
          {occurrence_id: 1, date: "2026-07-24", start_min: 500, end_min: 590, participants: ["Room B"]},
          {occurrence_id: 2, date: "2026-07-24", start_min: 510, end_min: 580, participants: ["Room B"]},
          {occurrence_id: 3, date: "2026-07-24", start_min: 520, end_min: 570, participants: ["Room B"]},
        ];
        console.log(JSON.stringify(cal.clashes(occs)));
        """)
        self.assertEqual(res["1"], ["Room B"])
        self.assertEqual(res["2"], ["Room B"])
        self.assertEqual(res["3"], ["Room B"])

    # -- lanes ----------------------------------------------------------------

    def test_lanes(self):
        res = _eval_js("""
        const occs = [
          {occurrence_id: 1, start_min: 500, end_min: 560},
          {occurrence_id: 2, start_min: 530, end_min: 590},
        ];
        const getLane = cal.lanes(occs);
        console.log(JSON.stringify({
          o1: getLane(occs[0]),
          o2: getLane(occs[1]),
        }));
        """)
        self.assertEqual(res["o1"], {"index": 0, "count": 2, "width": 50})
        self.assertEqual(res["o2"], {"index": 1, "count": 2, "width": 50})

    # -- windowFor ------------------------------------------------------------

    def test_window_for(self):
        res = _eval_js("""
        const occsDefault = [{start_min: 500, end_min: 600}];
        const occsEarly = [{start_min: 330, end_min: 400}]; // 05:30 start
        const meta = {dial_lead_sec: 180, view: {day_start_min: 420, day_end_min: 1020}};
        console.log(JSON.stringify({
          normal: cal.windowFor(occsDefault, meta),
          early: cal.windowFor(occsEarly, meta),
        }));
        """)
        self.assertEqual(res["normal"], [420, 1020])
        self.assertEqual(res["early"], [300, 1020])

    def test_window_for_honors_a_zero_lead_time(self):
        # The server sends dial_lead_sec: 0 (dial at the bell). 0 is falsy,
        # so the old `|| 180` fallback silently re-widened the window by the
        # retired three-minute lead.
        res = _eval_js("""
        const occs = [{start_min: 420, end_min: 480}];   // 07:00 on the hour
        console.log(JSON.stringify({
          zero: cal.windowFor(occs, {dial_lead_sec: 0, view: {day_start_min: 420, day_end_min: 1020}}),
          absent: cal.windowFor(occs, {view: {day_start_min: 420, day_end_min: 1020}}),
        }));
        """)
        # With a 0 lead the 07:00 class needs no earlier hour; the || bug
        # floored 420 - 3 minutes down to 360.
        self.assertEqual(res["zero"], [420, 1020])
        self.assertEqual(res["absent"], [420, 1020])

    # -- the shared calendar geometry (calendar.js) --------------------------

    def test_block_place_and_shrink(self):
        """One geometry for both tabs: 1.06 px a minute from the window's
        top, never under 16px, `tight` under 56px, `short` under 34px."""
        res = _eval_js("""
        const win = [420, 1020];
        const box = o => cal.blockBox(o, win);
        const fake = () => ({style: {}, cls: [], classList: {add(c) { this.owner.cls.push(c); }}});
        const b = fake(); b.classList.owner = b;
        cal.placeBlock(b, {start_min: 480, end_min: 510}, win);
        const lane = fake();
        cal.placeInLane(lane, {index: 1, count: 3, width: 100 / 3});
        const none = fake();
        cal.placeInLane(none, null);
        console.log(JSON.stringify({
          hour: box({start_min: 480, end_min: 540}),
          half: box({start_min: 480, end_min: 510}),
          five: box({start_min: 600, end_min: 605}),
          shrink: [80, 56, 55, 34, 33, 16].map(cal.shrinkClass),
          placed: [b.style.top, b.style.height, b.cls],
          lane: [lane.style.left, lane.style.right],
          none: none.style,
          placeable: [{start_min: 1, end_min: 2}, {start_min: 2, end_min: 2},
                      {start_min: null, end_min: 5}].map(cal.placeable),
        }));
        """)
        self.assertEqual(res["hour"], {"top": 63.6, "height": 61.6, "shrink": ""})
        self.assertAlmostEqual(res["half"]["height"], 29.8)
        self.assertEqual(res["half"]["shrink"], "tight short")
        self.assertEqual(res["five"]["height"], 16)
        self.assertEqual(res["shrink"], ["", "", "tight", "tight", "tight short",
                                         "tight short"])
        self.assertEqual(res["placed"][0], "63.6px")
        self.assertEqual(res["placed"][2], ["tight", "short"])
        self.assertEqual(res["lane"], ["calc(33.333333333333336% + 3px)",
                                       "calc(33.333333333333336% + 3px)"])
        self.assertEqual(res["none"], {})
        self.assertEqual(res["placeable"], [True, False, False])

    def test_gutter_and_column_draw_the_now_line_only_when_asked(self):
        res = _eval_js("""
        const { install } = await import("./tests/js/fake_dom.mjs");
        install();
        const win = [420, 600];
        const g = cal.gutter(win, 510), gNone = cal.gutter(win), gOff = cal.gutter(win, 700);
        const c = cal.column(win, 510), cNone = cal.column(win);
        console.log(JSON.stringify({
          hours: g.children.filter(n => n.className === "cal-hr").map(n => [n.textContent, n.style.top]),
          tag: g.children.filter(n => n.className === "cal-nowtag").map(n => [n.textContent, n.style.top]),
          noTag: [gNone.children.length, gOff.children.length],
          height: g.style.height,
          col: c.children.map(n => [n.className, n.style.top || n.style.height]),
          hourpx: c.style["--hourpx"], plain: cNone.children.length,
        }));
        """)
        self.assertEqual(res["hours"], [["7 AM", "0px"], ["8 AM", "63.6px"],
                                        ["9 AM", "127.2px"], ["10 AM", "190.8px"]])
        self.assertEqual(res["tag"], [["8:30 AM", "95.4px"]])
        self.assertEqual(res["noTag"], [4, 4])
        self.assertEqual(res["height"], "190.8px")
        self.assertEqual(res["col"], [["cal-past", "95.4px"], ["cal-nowline", "95.4px"]])
        self.assertEqual(res["hourpx"], "63.6px")
        self.assertEqual(res["plain"], 0)

    # -- now in the configured zone (dates.js nowInZone) ---------------------

    def test_now_in_zone_by_name_by_offset_and_falling_back(self):
        """One helper for both tabs: the schedule passes the API's IANA
        zone, the tutoring tab an offset read off its sessions."""
        res = _eval_js("""
        const t = Date.parse("2026-10-15T02:15:00Z");      // 22:15 on the 14th in New York
        const fallback = dates.nowInZone("Not/AZone", t);
        const local = new Date(t);
        console.log(JSON.stringify({
          named: dates.nowInZone("America/New_York", t),
          utc: dates.nowInZone("UTC", t),
          kolkata: dates.nowInZone("Asia/Kolkata", t),
          offset: dates.nowInZone(-240, t),
          zeroOffset: dates.nowInZone(0, t),
          fallback: fallback.date === dates.fmtDate(local)
                    && fallback.min === local.getHours() * 60 + local.getMinutes(),
          midnight: dates.nowInZone("UTC", Date.parse("2026-10-15T00:00:00Z")),
        }));
        """)
        self.assertEqual(res["named"], {"date": "2026-10-14", "min": 1335})
        self.assertEqual(res["utc"], {"date": "2026-10-15", "min": 135})
        self.assertEqual(res["kolkata"], {"date": "2026-10-15", "min": 465})
        self.assertEqual(res["offset"], {"date": "2026-10-14", "min": 1335})
        self.assertEqual(res["zeroOffset"], {"date": "2026-10-15", "min": 135})
        self.assertTrue(res["fallback"])
        self.assertEqual(res["midnight"], {"date": "2026-10-15", "min": 0})

    # -- zoomPreview: the server's address, not one built here ---------------

    def test_zoom_preview_asks_the_server(self):
        """Connect Now's Zoom preview posts the parts to the parse endpoint
        and shows the address it answers; only an empty meeting ID is
        answered without asking."""
        res = _eval_js("""
        const { install } = await import("./tests/js/fake_dom.mjs");
        const t = install({"/api/external-destinations/parse": (url, o) =>
          o.body.zoom.meeting_id === "123"
            ? {status: 400, body: {description: "Meeting ID must be 8-12 digits (got 3).", zoom: true}}
            : {destination: "12345678901.6789..123456@zoomcrc.com"}});
        const empty = await dash.zoomPreview({meeting_id: "", passcode: "", host_key: ""});
        const asked = t.requests.length;
        const good = await dash.zoomPreview({meeting_id: "12345678901", passcode: "6789", host_key: "123456"});
        const sent = t.requests[0].body;
        const refused = await dash.zoomPreview({meeting_id: "123", passcode: "", host_key: ""});
        console.log(JSON.stringify({empty, asked, good, sent, refused}));
        """)
        self.assertEqual(res["empty"], ["", "Enter the meeting ID."])
        self.assertEqual(res["asked"], 0)
        self.assertEqual(res["good"], ["12345678901.6789..123456@zoomcrc.com", ""])
        self.assertEqual(res["sent"], {"zoom": {"meeting_id": "12345678901",
                                                "passcode": "6789",
                                                "host_key": "123456"}})
        self.assertEqual(res["refused"], ["", "Meeting ID must be 8-12 digits (got 3)."])

    def test_a_slow_preview_never_overwrites_a_newer_one(self):
        res = _eval_js("""
        const { install, settle } = await import("./tests/js/fake_dom.mjs");
        let release;
        const held = new Promise(r => { release = r; });
        const t = install({});
        // The first answer is held until the second has painted.
        let calls = 0;
        globalThis.fetch = async (url, opts) => {
          calls += 1;
          if (calls === 1) await held;
          const id = JSON.parse(opts.body).zoom.meeting_id;
          return {ok: true, status: 200, json: async () => ({destination: id + "@zoomcrc.com"})};
        };
        t.byId("connect-kind").value = "zoom";
        t.byId("zoom-meeting").value = "11111111111";
        const first = dash.updatePreview({});
        t.byId("zoom-meeting").value = "22222222222";
        await dash.updatePreview({});
        release();
        await first;
        await settle();
        console.log(JSON.stringify({pane: t.byId("connect-preview").textContent,
                                    bad: t.byId("connect-preview").classList.contains("bad")}));
        """)
        self.assertEqual(res, {"pane": "will dial  22222222222@zoomcrc.com", "bad": False})

    # -- shortRoom ------------------------------------------------------------

    def test_short_room(self):
        # The abbreviations come from the display_names config map (issue
        # #101); without one only the generic room/cart truncation applies.
        res = _eval_js("""
        const dn = {
          "Woodview": "W-C-N",
          "Creekside Valley": "Centerville V.",
          "Maplecrest-Fieldcrest": "Maplecrest",
          "South Oakcrest": "S. Oakcrest",
        };
        const out = {
          wdv: dates.shortRoom("Woodview DL Room 1", dn),
          cv: dates.shortRoom("Creekside Valley DL Cart", dn),
          maplecrest: dates.shortRoom("Maplecrest-Fieldcrest Cart", dn),
          sk: dates.shortRoom("South Oakcrest Room 2", dn),
          no_map: dates.shortRoom("Woodview DL Room 1"),
          empty_map: dates.shortRoom("Creekside Valley DL Cart", {}),
          absent_key: dates.shortRoom("Creekside Valley DL Cart", {"South Oakcrest": "S. Oakcrest"}),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["wdv"], "W-C-N 1")
        self.assertEqual(res["cv"], "Centerville V. cart")
        self.assertEqual(res["maplecrest"], "Maplecrest cart")
        self.assertEqual(res["sk"], "S. Oakcrest 2")
        self.assertEqual(res["no_map"], "Woodview 1")
        self.assertEqual(res["empty_map"], "Creekside Valley cart")
        self.assertEqual(res["absent_key"], "Creekside Valley cart")

    # -- whenText -------------------------------------------------------------

    def test_when_text(self):
        res = _eval_js("""
        const out = {
          one_off: sched.whenText({one_off: true, start_date: "2026-07-24"}),
          recurring: sched.whenText({one_off: false, days_of_week: "0,2,4", start_date: "2026-01-01", end_date: "2026-06-30"}),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["one_off"], "once · Fri 2026-07-24")
        self.assertEqual(res["recurring"], "Mon,Wed,Fri · 2026-01-01 → 2026-06-30")

    # -- statusText & IP sorting ---------------------------------------------

    def test_status_text_and_ip_sorting(self):
        res = _eval_js("""
        const out = {
          in_call: dash.statusText({status: "IN_CALL", call_info: {far_end: "10.0.0.1", duration: "12m"}}),
          warn: dash.statusText({status: "WARN", warn_reason: "packet loss"}),
          warn_diag: dash.statusText({status: "WARN", warn_reason:
            "codec diagnostics: Error - ProvisioningStatus: Provisioning is in an error state."}),
          warn_diag_two: dash.statusText({status: "WARN", warn_reason:
            "codec diagnostics: Error - CameraDetected: no camera; Warning - NTP: late"}),
          warn_generic: dash.statusText({status: "WARN", warn_reason: "codec diagnostics warning"}),
          ok: dash.statusText({status: "OK"}),
          ip1: dash.ipSortValue("198.51.100.104"),
          ip2: dash.ipSortValue("198.51.100.113"),
          cmp: dash.compareSortValues(dash.ipSortValue("198.51.100.104"), dash.ipSortValue("198.51.100.113")),
          cmp_sip: dash.compareSortValues("8811@example.org", "8812@example.org"),
          cmp_sip_null: dash.compareSortValues("18100@example.org", null),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["in_call"], "IN CALL ⇄ 10.0.0.1 12m")
        self.assertEqual(res["warn"], "WARN packet loss")
        self.assertEqual(res["warn_diag"],
                         "WARN ProvisioningStatus: Provisioning is in an error state.")
        self.assertEqual(res["warn_diag_two"],
                         "WARN CameraDetected: no camera; NTP: late")
        # No detail to show: the generic reason is the whole message, kept.
        self.assertEqual(res["warn_generic"], "WARN codec diagnostics warning")
        self.assertEqual(res["ok"], "OK")
        self.assertLess(res["cmp"], 0)
        self.assertLess(res["cmp_sip"], 0)
        self.assertLess(res["cmp_sip_null"], 0)

    # -- duration & age ------------------------------------------------------

    def test_duration(self):
        res = _eval_js("""
        const out = {
          none: dates.duration(null),
          short: dates.duration(45),
          minutes: dates.duration(145),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["none"], "—")
        self.assertEqual(res["short"], "0m 45s")
        self.assertEqual(res["minutes"], "2m 25s")

    # -- codec asset panel (#133) --------------------------------------------

    def test_uptime_text(self):
        res = _eval_js("""
        const out = {
          none: dash.uptimeText(null),
          undef: dash.uptimeText(undefined),
          junk: dash.uptimeText("not a number"),
          negative: dash.uptimeText(-5),
          zero: dash.uptimeText(0),
          minutes: dash.uptimeText(2700),
          hours: dash.uptimeText(7380),
          exact_hours: dash.uptimeText(7200),
          days: dash.uptimeText(1036800),
          days_hours: dash.uptimeText(1051200),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["none"], "n/a")
        self.assertEqual(res["undef"], "n/a")
        self.assertEqual(res["junk"], "n/a")
        self.assertEqual(res["negative"], "n/a")
        self.assertEqual(res["zero"], "0m")        # a codec that just rebooted
        self.assertEqual(res["minutes"], "45m")
        self.assertEqual(res["hours"], "2h 3m")
        self.assertEqual(res["exact_hours"], "2h")
        self.assertEqual(res["days"], "12d")
        self.assertEqual(res["days_hours"], "12d 4h")

    def test_error_lines(self):
        """#282: the connect exception reaches the Details popup, so a
        refused connection and a timeout stop looking identical."""
        res = _eval_js("""
        const out = {
          refused: dash.errorLines({error: "ConnectionRefusedError: [Errno 61] Connection refused"}),
          timeout: dash.errorLines({error: "TimeoutError: timed out"}),
          healthy: dash.errorLines({error: null}),
          paused: dash.errorLines({}),
        };
        console.log(JSON.stringify(out));
        """)
        # Refused vs timed out is the whole point: something is answering
        # at that address, versus nothing is.
        self.assertEqual(res["refused"],
                         ["Error: ConnectionRefusedError: [Errno 61] Connection refused"])
        self.assertEqual(res["timeout"], ["Error: TimeoutError: timed out"])
        # A healthy or paused room contributes no line at all.
        self.assertEqual(res["healthy"], [])
        self.assertEqual(res["paused"], [])

    def test_asset_lines(self):
        res = _eval_js("""
        const fresh = {type: "codec", model: "Cisco Codec Pro",
                       sw_version: "ce11.5.1.8", uptime_sec: 1051200,
                       asset_seen_at: "2026-07-29T09:00:00", last_poll: "2026-07-29T09:00:00"};
        const out = {
          fresh: dash.assetLines(fresh),
          stale: dash.assetLines({...fresh, last_poll: "2026-07-29T09:05:00"}),
          never: dash.assetLines({type: "codec", last_poll: "2026-07-29T09:00:00"}),
          generic: dash.assetLines({type: "generic", model: "whatever"}),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["fresh"], [
            "Model: Cisco Codec Pro",
            "Firmware: ce11.5.1.8",
            "Codec uptime: 12d 4h",
        ])
        # A reading older than the latest poll is labelled, not passed off
        # as current: the room is unreachable and may have rebooted since.
        self.assertTrue(res["stale"][2].startswith("Codec uptime: 12d 4h (as of "))
        self.assertTrue(res["stale"][2].endswith(" ago)"))
        # Never answered a poll: n/a, and no misleading age note.
        self.assertEqual(res["never"], [
            "Model: n/a",
            "Firmware: n/a",
            "Codec uptime: n/a",
        ])
        # A generic (TCP-only) device has no status document to report on.
        self.assertEqual(res["generic"], [])

    # -- alerts panel (in-app alerting spec §4) -----------------------------

    def test_alerts_ranking(self):
        res = _eval_js("""
        const active = [
          {id: 1, ts: "2026-07-29T08:50:00", severity: "info", title: "Backlog"},
          {id: 2, ts: "2026-07-29T08:10:00", severity: "critical", title: "Class Missed"},
          {id: 3, ts: "2026-07-29T08:45:00", severity: "warning", title: "Unregistered"},
          {id: 4, ts: "2026-07-29T08:40:00", severity: "critical", title: "Device DOWN"},
        ];
        console.log(JSON.stringify({
          ranked: alerts.rankActive(active).map(a => a.id),
          worst: alerts.worstSeverity(active),
          calm: alerts.worstSeverity([{severity: "warning"}]),
          none: alerts.worstSeverity([]),
        }));
        """)
        # Severity first, then recency.
        self.assertEqual(res["ranked"], [4, 2, 3, 1])
        self.assertEqual(res["worst"], "critical")
        self.assertEqual(res["calm"], "warning")
        self.assertIsNone(res["none"])

    # -- room cards (#367), on the shapes production raised 2026-09-23 --------

    def test_room_cards_fold_one_room_into_one_card(self):
        res = _eval_js("""
        const M = "Pineview DL Room", R = "Stonegate Elementary VTC Cart";
        const active = [
          {id: 766, ts: "2026-09-23T08:15:50", severity: "critical", device_name: M,
           title: "Device DOWN", message: M + " (198.51.100.114) went down"},
          {id: 768, ts: "2026-09-23T08:26:00", severity: "critical", device_name: M,
           title: "Device DOWN", message: M + " (198.51.100.114) went down"},
          {id: 767, ts: "2026-09-23T08:21:56", severity: "critical", device_name: M,
           title: "Device DOWN", message: M + " (198.51.100.114) went down"},
          // Feedback health deliberately carries no device_name; its
          // message names the room first.
          {id: 763, ts: "2026-09-23T08:31:00", severity: "warning", device_name: null,
           title: "HTTP feedback failure",
           message: M + ":\\nslot 3 Failed: https://tms/feedback\\nA prepared repair is available."},
          {id: 778, ts: "2026-09-23T11:04:27", severity: "warning", device_name: R,
           title: "Flapping", message: R + " (203.0.113.14) is flapping"},
          {id: 776, ts: "2026-09-23T11:00:02", severity: "warning", device_name: null,
           title: "Auto-Disconnect Failed",
           message: "Digital Arts (2026-09-23): could not confirm teardown"},
        ];
        const {rooms, others} = alerts.roomCards(active, [M, R]);
        console.log(JSON.stringify({
          rooms: rooms.map(r => [r.room, r.severity, r.count, r.ids.slice().sort()]),
          lines: rooms[0].lines.map(l => [l.title, l.count, alerts.lineTime(l), l.message]),
          others: others.map(a => a.id),
          summary: alerts.panelSummary(rooms, others, ["Eastfield Valley Uplands DL Room"]),
        }));
        """)
        # Critical rooms first; one card per room however many alerts.
        self.assertEqual(res["rooms"], [
            ["Pineview DL Room", "critical", 4, [763, 766, 767, 768]],
            ["Stonegate Elementary VTC Cart", "warning", 1, [778]]])
        # Three DOWNs fold into one line with its time span; the room and IP
        # the card already shows are gone from the message.
        self.assertEqual(res["lines"], [
            ["Device DOWN", 3, "08:15–08:26", "went down"],
            ["HTTP feedback failure", 1, "08:31",
             "slot 3 Failed: https://tms/feedback · A prepared repair is available."]])
        # An alert about no room goes to its own column.
        self.assertEqual(res["others"], [776])
        self.assertEqual(res["summary"], [
            ["c-critical", "1 room critical"], ["c-warning", "1 room warning"],
            ["c-warning", "1 class/system"],
            ["c-warning", "1 room still failing, no open alert"]])

    def test_a_message_naming_an_unknown_room_stays_unfiled(self):
        res = _eval_js("""
        const a = {id: 1, severity: "warning", device_name: null,
                   title: "Codec Config Drift", message: "Somewhere Else:\\nvolume 30"};
        console.log(JSON.stringify({
          room: alerts.alertRoom(a, ["Brookside DL Room"]),
          short: alerts.shortMessage("Brookside DL Room is unregistered", "Brookside DL Room"),
          untouched: alerts.shortMessage("Sentinel restarted after 5 min", null),
        }));
        """)
        self.assertIsNone(res["room"])
        self.assertEqual(res["short"], "is unregistered")
        self.assertEqual(res["untouched"], "Sentinel restarted after 5 min")

    def test_alerts_labels(self):
        res = _eval_js("""
        console.log(JSON.stringify({
          time: alerts.alertTime("2026-07-29T08:45:12"),
          no_time: alerts.alertTime(null),
          acked: alerts.resolvedNote({resolved_how: "ack",
                                      resolved_at: "2026-07-29T07:40:00"}),
          auto: alerts.resolvedNote({resolved_how: "recovered",
                                     resolved_at: "2026-07-29T07:31:00"}),
        }));
        """)
        self.assertEqual(res["time"], "08:45")
        self.assertEqual(res["no_time"], "")
        self.assertEqual(res["acked"], "acked 07:40")
        self.assertEqual(res["auto"], "auto — recovered 07:31")

    # -- a room in a call twice (#392) ---------------------------------------

    def test_stacked_badges_one_per_title(self):
        # NTC on 2026-09-25: the codec and Pexip both confirmed "another
        # call"; one badge, both readings in its tooltip.
        res = _eval_js("""
        const codec = {title: "Room in another call during class",
          detail: "NTC Studio Room holds 2 live calls: sip:90021@example.org (call 3, OnHold); sip:60020@198.51.100.101 (call 4, Connected)",
          severity: "critical"};
        const node = {title: "Room in another call during class",
          detail: "NTC Studio Room is live in more than one conference: 'Joint Studio Class' (participant pex-1); 'outside' (participant gw-in)",
          severity: "critical"};
        console.log(JSON.stringify({
          both: alerts.stackedBadges([codec, node, codec]),
          info: alerts.stackedBadges([{title: "Room in more than one call",
            detail: "d", severity: "info"}]),
          odd: alerts.stackedBadges([{title: "t", severity: "x onclick"}]),
          none: alerts.stackedBadges(undefined),
          empty: alerts.stackedBadges([]),
        }));
        """)
        [badge] = res["both"]
        self.assertEqual(badge["title"], "Room in another call during class")
        self.assertEqual(badge["className"], "stacked-badge critical")
        self.assertEqual(badge["detail"].split("\n"), [
            "NTC Studio Room holds 2 live calls: sip:90021@example.org "
            "(call 3, OnHold); sip:60020@198.51.100.101 (call 4, Connected)",
            "NTC Studio Room is live in more than one conference: "
            "'Joint Studio Class' (participant pex-1); 'outside' "
            "(participant gw-in)"])
        self.assertEqual(res["info"], [{"title": "Room in more than one call",
                                        "className": "stacked-badge info",
                                        "detail": "d"}])
        # Only a known severity becomes a class name.
        self.assertEqual(res["odd"][0]["className"], "stacked-badge info")
        self.assertEqual(res["none"], [])
        self.assertEqual(res["empty"], [])

    def test_the_panel_counts_rooms_in_two_calls_with_no_open_alert(self):
        # A recovery transition auto-resolves a room's alerts, the stacked
        # one included, while both calls stay up: the room still gets a card
        # and the header says why it is there.
        res = _eval_js("""
        console.log(JSON.stringify({
          one: alerts.panelSummary([], [], [], ["NTC Studio Room"]),
          two: alerts.panelSummary([], [], [], ["NTC Studio Room", "STC Studio Room"]),
          before: alerts.panelSummary([], [], []),
        }));
        """)
        self.assertEqual(res["one"], [
            ["c-warning", "1 room in more than one call, no open alert"]])
        self.assertEqual(res["two"], [
            ["c-warning", "2 rooms in more than one call, no open alert"]])
        self.assertEqual(res["before"], [])

    def test_the_panel_counts_rooms_not_in_their_zoom_meeting(self):
        # #373: the board shows a far-end warning before its alert fires,
        # so the room gets a card and the header says why.
        res = _eval_js("""
        console.log(JSON.stringify({
          one: alerts.panelSummary([], [], [], [], ["Oakview DL Room 1"]),
          both: alerts.panelSummary([], [], [], ["A"], ["B", "C"]),
        }));
        """)
        self.assertEqual(res["one"], [
            ["c-warning", "1 room not in the Zoom meeting, no open alert"]])
        self.assertEqual(res["both"], [
            ["c-warning", "1 room in more than one call, no open alert"],
            ["c-warning", "2 rooms not in the Zoom meeting, no open alert"]])

    def test_a_leg_badge_renders_outside_strings_as_text(self):
        # Remote URIs and conference names come from codecs and Pexip. The
        # badge must set them as text and title; any innerHTML write fails.
        res = _eval_js("""
        const mk = tag => {
          const n = {tagName: tag, children: [], style: {},
            classList: {add() {}, toggle() {}},
            appendChild(c) { this.children.push(c); return c; },
            addEventListener() {}, setAttribute() {},
            querySelectorAll() { return []; }};
          Object.defineProperty(n, "innerHTML", {
            set() { throw new Error("innerHTML written"); }});
          return n;
        };
        globalThis.document = { createElement: mk, getElementById: () => null };
        const hostile = "sip:<img src=x onerror=alert(1)>@evil (call 9, OnHold)";
        const cls = {session_id: 4, name: "French 3", legs: []};
        const tr = board.legRow(cls, {device_name: "Zoom - French 3",
          external: true, leg_state: "connected", suggested_action: {},
          stacked_calls: [{title: "Room in the call twice", detail: hostile,
                           severity: "critical"}]}, null);
        const plain = board.legRow(cls, {device_name: "Maplecrest-Fieldcrest DL Room",
          leg_state: "connected", suggested_action: {}, stacked_calls: []}, null);
        const badges = td => td.children.filter(
          c => (c.className || "").startsWith("stacked-badge"));
        const [badge] = badges(tr.children[0]);
        console.log(JSON.stringify({
          text: badge.textContent, cls: badge.className, title: badge.title,
          plain: badges(plain.children[0]).length,
        }));
        """)
        self.assertEqual(res["text"], "Room in the call twice")
        self.assertEqual(res["cls"], "stacked-badge critical")
        self.assertEqual(res["title"],
                         "sip:<img src=x onerror=alert(1)>@evil (call 9, OnHold)")
        self.assertEqual(res["plain"], 0)

    # -- board actions -----------------------------------------------------

    def test_the_servers_refusal_is_what_the_board_shows(self):
        res = _eval_js("""
        const msg = {textContent: "", classList: {bad: false, toggle(c, on) { this.bad = on; }}};
        globalThis.document = {
          getElementById: id => id === "board-msg" ? msg : null,
          querySelector: () => ({content: "csrf"}),
        };
        globalThis.fetch = () => Promise.resolve({ok: false, status: 409,
          json: () => Promise.resolve({description:
            "NTC Studio Room is no longer in this class."})});
        const ok = await board.dropRoom({session_id: 4, name: "x", legs: []},
          {device_name: "NTC Studio Room", leg_state: "connected"},
          null, () => true);
        console.log(JSON.stringify({ok, text: msg.textContent, bad: msg.classList.bad}));
        """)
        self.assertEqual(res, {"ok": False, "bad": True,
                               "text": "NTC Studio Room is no longer in this "
                                       "class."})

    # -- warning gates (#365) ------------------------------------------------

    def test_gates_name_the_target_and_the_blast_radius(self):
        res = _eval_js("""
        const series = {id: 3, name: "French 3", start_time: "08:30",
                        end_time: "09:15", participants: ["Riverbend", "Hillcrest"]};
        const cls = {name: "French 3", legs: [
          {device_name: "Riverbend", leg_state: "connected"},
          {device_name: "Hillcrest", leg_state: "connected"},
          {device_name: "Orchardview", leg_state: "failed"}]};
        console.log(JSON.stringify({
          del: gate.gateMessage(gate.deleteSeriesGate(series)),
          resume: gate.gateMessage(gate.resumeSeriesGate(series)),
          end: gate.gateMessage(gate.endClassGate(cls)),
          drop: gate.gateMessage(gate.dropRoomGate(cls, cls.legs[0])),
          exc: gate.gateMessage(gate.addExceptionGate(
            "2026-12-14", "All", "Snow day", {cancelled: [
              {name: "French 3", start_time: "08:30"},
              {name: "Algebra 2", start_time: "10:00"}], trimmed: []})),
          district: gate.gateMessage(gate.addExceptionGate(
            "2026-12-14", "Westlake", "Snow day", {
              cancelled: [{name: "French 3", start_time: "08:30"}],
              trimmed: [{name: "Psychology", start_time: "10:00",
                         open_rooms: ["Hillcrest 1", "Riverbend 2"]}]})),
          excUnknown: gate.gateMessage(gate.addExceptionGate("2026-12-14", "All", "", null)),
          excNone: gate.gateMessage(gate.addExceptionGate(
            "2026-12-14", "All", "", {cancelled: [], trimmed: []})),
          unexc: gate.gateMessage(gate.deleteExceptionGate("2026-09-23", "Snow", true)),
          unclose: gate.gateMessage(gate.deleteExceptionGate(
            "2026-09-23", "Snow day", false, "Westlake")),
          disc: gate.gateMessage(gate.disconnectSessionGate(
            {id: 12, destination_label: "VMR 60010", legs: [{device_name: "Riverbend"}]})),
        }));
        """)
        self.assertIn('"French 3"', res["del"])
        self.assertIn("2 rooms: Riverbend, Hillcrest.", res["del"])
        self.assertNotIn("ON AIR", res["del"])
        self.assertIn("08:30–09:15", res["resume"])
        self.assertIn("paused on purpose", res["resume"])
        # Anything touching a live class leads with it.
        self.assertTrue(res["end"].startswith("⚠ ON AIR NOW"))
        self.assertIn("3 rooms: Riverbend, Hillcrest, Orchardview.", res["end"])
        self.assertTrue(res["drop"].startswith("⚠ ON AIR NOW"))
        self.assertIn("Drop Riverbend from", res["drop"])
        self.assertIn("other 1 connected room.", res["drop"])
        self.assertIn("Close every district on 2026-12-14 (Snow day)?", res["exc"])
        self.assertIn("2 classes cancelled: French 3 08:30; Algebra 2 10:00.", res["exc"])
        # #359: a district closure names what runs short and who still dials.
        self.assertIn("Close Westlake on 2026-12-14 (Snow day)?", res["district"])
        self.assertIn("1 class cancelled: French 3 08:30.", res["district"])
        self.assertIn("1 class run without Westlake: Psychology 10:00 — still "
                      "dials Hillcrest 1, Riverbend 2.", res["district"])
        self.assertIn("Could not check", res["excUnknown"])
        self.assertIn("No classes are scheduled", res["excNone"])
        self.assertIn("TODAY", res["unexc"])
        self.assertIn("for Westlake on 2026-09-23", res["unclose"])
        self.assertIn("Westlake's rooms go back", res["unclose"])
        self.assertIn("#12 (⇄ VMR 60010)", res["disc"])
        self.assertIn("1 room: Riverbend.", res["disc"])

    def test_calendar_rows_move_closed_rooms_aside(self):
        # #359: everything the calendar counts reads `participants`, so a
        # closed room is taken out of it once, on arrival.
        res = _eval_js("""
        console.log(JSON.stringify({
          trimmed: sched.withClosures({participants: ["A", "B", "C"], closed_rooms: ["B"]}),
          plain: sched.withClosures({participants: ["A", "B"]}),
          labels: sched.closureLabelsByDate([
            {date: "2026-12-14", district: "Westlake", reason: "Snow day"},
            {date: "2026-12-14", district: "NTC", reason: ""}]),
        }));
        """)
        self.assertEqual(res["trimmed"]["participants"], ["A", "C"])
        self.assertEqual(res["trimmed"]["closed_rooms"], ["B"])
        self.assertEqual(res["plain"], {"participants": ["A", "B"], "closed_rooms": []})
        self.assertEqual(res["labels"], {"2026-12-14": [
            "Westlake closed (Snow day)", "NTC closed"]})

    def test_calendar_rooms_link_to_their_codec_web_page(self):
        # The day view's room chips and the drawer open the room's codec;
        # a room with no usable address stays plain text.
        res = _eval_js("""
        console.log(JSON.stringify({
          https: sched.codecHref({ip: "198.51.100.103", port: 443}),
          noPort: sched.codecHref({ip: "198.51.100.103"}),
          http: sched.codecHref({ip: "198.51.100.115", port: 80}),
          other: sched.codecHref({ip: "10.1.2.3", port: 8443}),
          host: sched.codecHref({ip: "codec.example.org", port: 443}),
          padded: sched.codecHref({ip: " 10.1.2.3 ", port: 443}),
          empty: sched.codecHref({ip: "", port: 443}),
          zero: sched.codecHref({ip: "0.0.0.0", port: 443}),
          octet: sched.codecHref({ip: "10.1.2.300", port: 443}),
          junk: sched.codecHref({ip: "TBD - see TMS", port: 443}),
          missing: sched.codecHref(undefined),
          byName: sched.codecHrefsByName([
            {name: "Brookside DL Room", ip: "198.51.100.103", port: 443, type: "codec"},
            {name: "Eastwood DL Cart", ip: "198.51.100.115", port: 80, type: "codec"},
            {name: "Network Rack Demo", ip: "198.51.100.116", port: 443, type: "generic"},
            {name: "Orchardview Mini", ip: "", port: 443, type: "codec"}]),
        }));
        """)
        self.assertEqual(res["https"], "https://198.51.100.103")
        self.assertEqual(res["noPort"], "https://198.51.100.103")
        self.assertEqual(res["http"], "http://198.51.100.115")
        self.assertEqual(res["other"], "https://10.1.2.3:8443")
        self.assertEqual(res["host"], "https://codec.example.org")
        self.assertEqual(res["padded"], "https://10.1.2.3")
        for key in ("empty", "zero", "octet", "junk", "missing"):
            self.assertIsNone(res[key], key)
        self.assertEqual(res["byName"], {
            "Brookside DL Room": {"href": "https://198.51.100.103", "ip": "198.51.100.103"},
            "Eastwood DL Cart": {"href": "http://198.51.100.115", "ip": "198.51.100.115"},
        })

    def test_a_closed_room_on_the_board_has_nothing_to_press(self):
        res = _eval_js("""
        const mk = tag => { const n = {tagName: tag, children: [], classList: {
          list: [], add(c) { this.list.push(c); }, toggle() {} }, style: {},
          appendChild(c) { this.children.push(c); return c; },
          addEventListener() {}, setAttribute() {},
          querySelectorAll(sel) { const out = []; const walk = x => { (x.children || []).forEach(c => { if (c.tagName === "button") out.push(c); walk(c); }); }; walk(this); return out; } };
          return n; };
        globalThis.document = { createElement: mk, getElementById: () => null };
        const cls = {session_id: 4, name: "Psychology", legs: []};
        const tr = board.legRow(cls, {device_name: "Westlake DL Room 1",
          leg_state: "closed", closed: true, note: "Westlake closed (Snow day)",
          suggested_action: {}}, null);
        const buttons = tr.querySelectorAll("button");
        console.log(JSON.stringify({n: buttons.length,
          disabled: buttons.every(b => b.disabled),
          closed: tr.classList.list.includes("closed")}));
        """)
        self.assertGreater(res["n"], 0)
        self.assertTrue(res["disabled"])
        self.assertTrue(res["closed"])

    def test_board_actions_send_nothing_when_the_gate_is_declined(self):
        # The gate is inside the action (#365): whatever button reaches it,
        # "Cancel" on the warning is not a request.
        res = _eval_js("""
        let calls = 0;
        const asked = [];
        globalThis.document = { getElementById: () => null };
        globalThis.fetch = () => { calls += 1; return Promise.resolve({ok: true, json: () => Promise.resolve({})}); };
        const no = msg => { asked.push(msg); return false; };
        const cls = {occurrence_id: 7, session_id: 4, name: "Algebra 2",
                     legs: [{device_name: "Riverbend", leg_state: "connected"}]};
        const leg = cls.legs[0];
        await board.endClass(cls, null, no);
        await board.dropRoom(cls, leg, null, no);
        await board.redialRoom(cls, leg, null, undefined, no);
        await board.redialRoom(cls, leg, null, "codec", no);
        await board.pullInRoom(cls, leg, null, no);
        console.log(JSON.stringify({calls, asked: asked.length}));
        """)
        self.assertEqual(res, {"calls": 0, "asked": 5})

    def test_redial_of_a_room_that_is_off_air_is_not_gated(self):
        # Re-dial hangs up only a connected room; one that dropped has
        # nothing to interrupt, and a warning there is just a speed bump.
        res = _eval_js("""
        const sent = [];
        const asked = [];
        globalThis.document = {
          getElementById: () => null,
          querySelector: () => ({content: "csrf"}),
        };
        globalThis.fetch = (url, opts) => { sent.push([url, opts.body || null]); return Promise.resolve({ok: true}); };
        const cls = {session_id: 4, name: "Algebra 2", legs: []};
        const leg = {device_name: "Riverbend", leg_state: "retrying"};
        const ask = m => { asked.push(m); return true; };
        await board.redialRoom(cls, leg, null, "codec", ask);
        await board.pullInRoom(cls, leg, null, ask);
        console.log(JSON.stringify({sent, asked: asked.length}));
        """)
        self.assertEqual(res["asked"], 0)
        self.assertEqual(res["sent"], [
            ["/api/sessions/4/legs/Riverbend/redial", '{"direction":"codec"}'],
            ["/api/sessions/4/legs/Riverbend/dialout", None]])

    # -- extendClass (#132) ---------------------------------------------------

    def test_extend_class_prompt_and_payload(self):
        # The prompt has to say what the class ends at now and offer it as the
        # default — that is the whole difference between this and a fixed
        # "+10 min" button. The request carries an absolute end time.
        res = _eval_js("""
        const asked = [];
        const sent = {};
        globalThis.document = {
          getElementById: () => null,
          querySelector: () => ({content: "test-csrf"}),
        };
        globalThis.fetch = (url, opts) => {
          sent.url = url; sent.opts = opts;
          return Promise.resolve({ ok: true, json: () => Promise.resolve({end_time: "10:10"}) });
        };
        const promptFn = (message, dflt) => { asked.push([message, dflt]); return "10:10"; };
        await board.extendClass(
          {occurrence_id: 7, name: "Algebra 2", end_time: "10:00",
           scheduled_end_time: "10:00", extended_by_sec: 0,
           extension_cap_sec: 1800},
          null, promptFn);
        console.log(JSON.stringify({
          message: asked[0][0], dflt: asked[0][1],
          url: sent.url, body: sent.opts.body,
          csrf: sent.opts.headers.get("X-CSRF-Token"),
        }));
        """)
        self.assertIn("currently ends at 10:00", res["message"])
        self.assertIn("30 min past 10:00", res["message"])
        self.assertEqual(res["dflt"], "10:00")
        self.assertEqual(res["url"], "/api/board/occurrences/7/extend")
        self.assertEqual(json.loads(res["body"]), {"end_time": "10:10"})
        self.assertEqual(res["csrf"], "test-csrf")

    def test_extend_class_sends_nothing_when_the_prompt_is_dismissed(self):
        # Cancel must not become a request: prompt() returns null, and an
        # empty answer is the same non-decision.
        res = _eval_js("""
        let calls = 0;
        globalThis.document = { getElementById: () => null };
        globalThis.fetch = () => { calls += 1; return Promise.resolve({ok: true, json: () => Promise.resolve({})}); };
        const cls = {occurrence_id: 7, name: "Algebra 2", end_time: "10:00",
                     scheduled_end_time: "10:00", extension_cap_sec: 1800};
        await board.extendClass(cls, null, () => null);
        await board.extendClass(cls, null, () => "   ");
        console.log(JSON.stringify({calls}));
        """)
        self.assertEqual(res["calls"], 0)

    def test_extend_class_shows_an_already_extended_class_its_real_end(self):
        res = _eval_js("""
        const asked = [];
        globalThis.document = {
          getElementById: () => null,
          querySelector: () => ({content: "test-csrf"}),
        };
        globalThis.fetch = () => Promise.resolve({ok: true, json: () => Promise.resolve({end_time: "10:20"})});
        await board.extendClass(
          {occurrence_id: 7, name: "Algebra 2", end_time: "10:10",
           scheduled_end_time: "10:00", extended_by_sec: 600,
           extension_cap_sec: 1800},
          null, (m, d) => { asked.push([m, d]); return "10:20"; });
        console.log(JSON.stringify({message: asked[0][0], dflt: asked[0][1]}));
        """)
        self.assertIn("currently ends at 10:10", res["message"])
        self.assertIn("extended by 10 min", res["message"])
        # The cap is still quoted against the scheduled end, not the new one.
        self.assertIn("30 min past 10:00", res["message"])
        self.assertEqual(res["dflt"], "10:10")

    def test_past_end_is_reached_at_the_bell(self):
        # The server refuses an Extend from `ends_at` on (#402), so the
        # board's test has to flip at the same instant, not a tick later.
        res = _eval_js("""
        const cls = {ends_at: "2026-01-15T10:00:00-05:00"};
        const at = s => Date.parse("2026-01-15T" + s + "-05:00");
        console.log(JSON.stringify({
          before: board.pastEnd(cls, at("09:59:59")),
          bell: board.pastEnd(cls, at("10:00:00")),
          after: board.pastEnd(cls, at("10:00:05")),
          no_end: board.pastEnd({}, at("10:00:05")),
        }));
        """)
        self.assertEqual(res, {"before": False, "bell": True,
                               "after": True, "no_end": False})

    def test_extend_is_not_offered_once_a_class_is_past_its_end(self):
        res = _eval_js("""
        const mk = tag => { const n = {tagName: tag, textContent: "", children: [],
          classList: {add() {}, toggle() {}}, style: {},
          appendChild(c) { this.children.push(c); return c; },
          addEventListener() {}, setAttribute() {} };
          return n; };
        globalThis.document = { createElement: mk, getElementById: () => null };
        const cls = {occurrence_id: 7, name: "Algebra 2", status: "active",
                     vmr_alias: "60008", start_time: "09:00", end_time: "10:00",
                     ends_at: "2026-01-15T10:00:00-05:00", extended_by_sec: 0,
                     extension_cap_sec: 1800, legs: []};
        const extendAt = s => {
          const card = board.classCard(cls, ["active"], null,
                                       Date.parse("2026-01-15T" + s + "-05:00"));
          const b = card.children[0].children.find(c => c.textContent === "Extend…");
          return {disabled: b.disabled, title: b.title};
        };
        console.log(JSON.stringify({before: extendAt("09:59:59"),
                                    bell: extendAt("10:00:00")}));
        """)
        self.assertFalse(res["before"]["disabled"])
        self.assertTrue(res["bell"]["disabled"])
        self.assertIn("past its end", res["bell"]["title"])

    # -- external destinations, #291 spec §7 ---------------------------------

    def test_destination_info_leaves_a_vmr_class_exactly_as_it_was(self):
        # Back-compat is the whole risk of this change: an operator who
        # never registers an external room must see the alias, unprefixed
        # and untooltipped, in every view that shows one. A series written
        # before #291 reads back with destination_kind "vmr" and nulls.
        res = _eval_js("""
        const out = {
          vmr: sched.destinationInfo(
            {vmr_alias: "7001", destination_kind: "vmr",
             external_destination_id: null, external_mode: null}, {}),
          // A row from before the columns existed carries no kind at all.
          legacy: sched.destinationInfo({vmr_alias: "7001"}, {}),
        };
        console.log(JSON.stringify(out));
        """)
        for row in (res["vmr"], res["legacy"]):
            self.assertFalse(row["external"])
            self.assertEqual(row["text"], "7001")
            self.assertEqual(row["label"], "VMR 7001")
            self.assertEqual(row["title"], "")

    def test_destination_info_names_the_room_a_direct_class_dials(self):
        # The blank alias is the trap: a direct class stores '' (spec §2),
        # so every view that printed vmr_alias printed nothing at all.
        res = _eval_js("""
        const rooms = {2: {id: 2, name: "OAKMERE SOC 150A",
                           destination: "12345678901.4321..987654@zoomcrc.com",
                           destination_label: "Zoom meeting 12345678901.4321..987654"}};
        console.log(JSON.stringify(sched.destinationInfo(
          {vmr_alias: "", destination_kind: "external",
           external_destination_id: 2, external_mode: "direct"}, rooms)));
        """)
        self.assertTrue(res["external"])
        self.assertFalse(res["bridged"])
        self.assertEqual(res["text"], "OAKMERE SOC 150A")
        self.assertEqual(res["label"], "OAKMERE SOC 150A")
        # Spec §5: the page must not imply a direct class has Pexip-side
        # behaviours it does not, and must show the string in full (§3).
        self.assertIn("12345678901.4321..987654", res["title"])
        self.assertIn("no Pexip dial-out fallback", res["title"])
        self.assertIn("no participant verification", res["title"])
        self.assertIn("Quality figures come from each room's codec", res["title"])

    def test_destination_info_shows_a_bridged_class_both_ends(self):
        # A bridged class has a real conference of ours *and* a bridge, and
        # keeps every Pexip behaviour — so its label must not read like the
        # direct one's.
        res = _eval_js("""
        const rooms = {2: {id: 2, name: "OAKMERE SOC 150A",
                           destination_label: "Zoom meeting 12345678901"}};
        console.log(JSON.stringify(sched.destinationInfo(
          {vmr_alias: "7042", destination_kind: "external",
           external_destination_id: 2, external_mode: "bridged"}, rooms)));
        """)
        self.assertTrue(res["bridged"])
        self.assertEqual(res["text"], "OAKMERE SOC 150A · via VMR 7042")
        self.assertIn("Pexip dials the bridge into it", res["title"])
        self.assertNotIn("no Pexip dial-out fallback", res["title"])

    def test_destination_info_renders_a_room_the_registry_read_missed(self):
        # The registry fetch can simply have failed. "external room #2" is
        # a truer answer than the blank cell this exists to remove.
        res = _eval_js("""
        console.log(JSON.stringify(sched.destinationInfo(
          {vmr_alias: "", destination_kind: "external",
           external_destination_id: 2, external_mode: "direct"}, {})));
        """)
        self.assertEqual(res["text"], "external room #2")

    def test_external_room_label(self):
        res = _eval_js("""
        const out = {
          both: sched.externalRoomLabel(
            {name: "OAKMERE SOC 150A", destination_label: "Zoom meeting 123"}),
          raw_only: sched.externalRoomLabel(
            {name: "Partner bridge", destination: "room@bridge.example"}),
          nameless: sched.externalRoomLabel({destination: "a@b.example"}),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["both"], "OAKMERE SOC 150A — Zoom meeting 123")
        self.assertEqual(res["raw_only"], "Partner bridge — room@bridge.example")
        self.assertEqual(res["nameless"], "a@b.example")

    def test_external_room_body_submits_the_confirmed_parts(self):
        # The parts, not the paste: the boxes are editable precisely so a
        # passcode sitting in the host key box can be moved, and posting
        # the paste back would throw that correction away (spec §3).
        res = _eval_js("""
        console.log(JSON.stringify(sched.externalRoomBody("  OAKMERE SOC 150A ", {
          state: "confirmed",
          paste: "12345678901.9999@zoomcrc.com",
          parts: {meeting_id: "12345678901", passcode: "4321",
                  host_key: "987654", domain: "eu01.zoomcrc.com"},
        })));
        """)
        self.assertEqual(res["body"], {
            "name": "OAKMERE SOC 150A",
            "zoom": {"meeting_id": "12345678901", "passcode": "4321",
                     "host_key": "987654", "domain": "eu01.zoomcrc.com"}})

    def test_a_blanked_domain_box_keeps_the_host_that_was_pasted(self):
        """The bug this guards is silent and dialable, which is the worst
        pair: the server reads an absent domain as `zoomcrc.com`, so an
        emptied Domain box would save OAKMERE's regional address under the
        operator's own name for the room, at a bridge no class booked on it
        will ever reach. A *mistyped* domain is a clean 400; only a blanked
        one got through, and the panel invites editing these boxes.
        """
        res = _eval_js("""
        const parsed = {meeting_id: "12345678901", passcode: "4321",
                        host_key: "987654", domain: "eu01.zoomcrc.com"};
        const blanked = {state: "confirmed", parsed,
                         parts: {...parsed, domain: ""}};
        const spaces = {state: "confirmed", parsed,
                        parts: {...parsed, domain: "   "}};
        const out = {
          blanked: sched.externalRoomBody("OAKMERE SOC 150A", blanked).body.zoom.domain,
          spaces: sched.externalRoomBody("OAKMERE SOC 150A", spaces).body.zoom.domain,
          // An edited domain is still the operator's to change.
          edited: sched.externalRoomBody("OAKMERE SOC 150A", {
            state: "confirmed", parsed,
            parts: {...parsed, domain: "eu02.zoomcrc.com"}}).body.zoom.domain,
          // A plain address parses to the default host, so the fallback
          // says "the host you pasted" in every case.
          plain: sched.effectiveDomain({
            parts: {domain: ""}, parsed: {domain: "zoomcrc.com"}}),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["blanked"], "eu01.zoomcrc.com")
        self.assertEqual(res["spaces"], "eu01.zoomcrc.com")
        self.assertEqual(res["edited"], "eu02.zoomcrc.com")
        self.assertEqual(res["plain"], "zoomcrc.com")

    def test_external_room_body_posts_a_non_zoom_bridge_as_pasted(self):
        res = _eval_js("""
        console.log(JSON.stringify(sched.externalRoomBody("Partner bridge", {
          state: "raw", paste: "  room@bridge.example  ", parts: {}})));
        """)
        self.assertEqual(res["body"], {"name": "Partner bridge",
                                       "destination": "room@bridge.example"})

    def test_external_room_body_refuses_an_unconfirmed_or_unnamed_room(self):
        # The confirm step is the point of the panel; nothing is saved
        # before the operator has seen the split.
        res = _eval_js("""
        const out = {
          unchecked: sched.externalRoomBody("OAKMERE", {state: "unchecked"}),
          nothing: sched.externalRoomBody("OAKMERE", null),
          unnamed: sched.externalRoomBody("   ", {state: "confirmed", parts: {}}),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertIn("Check the address first", res["unchecked"]["error"])
        self.assertNotIn("body", res["unchecked"])
        self.assertIn("Check the address first", res["nothing"]["error"])
        self.assertIn("name", res["unnamed"]["error"])
        self.assertNotIn("body", res["unnamed"])

    # -- the series form's destination toggle --------------------------------
    #
    # The rule this PR exists for: the form sends exactly one destination.
    # These drive the same functions the template's DOM wiring does.

    def test_the_form_sends_exactly_one_destination_through_every_sequence(self):
        """Create, edit and copy of each kind, plus the switches between
        them — the sequences that used to be reachable only through a
        browser. Each payload must name exactly one destination, because
        the API refuses a body carrying both and a body carrying neither.
        """
        res = _eval_js("""
        const payload = s => sched.destinationPayload(s);
        const fromRow = r => sched.destinationFormState(r);
        // A series row (has destination_kind) and a copy body (does not).
        const vmrRow = {vmr_alias: "7001", destination_kind: "vmr",
                        external_destination_id: null, external_mode: null};
        const directRow = {vmr_alias: "", destination_kind: "external",
                           external_destination_id: 2, external_mode: "direct"};
        const bridgedRow = {vmr_alias: "60000", destination_kind: "external",
                            external_destination_id: 2,
                            external_mode: "bridged"};
        const copyOfDirect = {external_destination_id: 2,
                              external_mode: "direct"};
        const copyOfVmr = {vmr_alias: "7001"};

        // Create: the form's own defaults, before anything is loaded.
        const blank = {kind: "vmr", vmr_alias: "", external_destination_id: "",
                       bridged: false};
        const out = {
          create_vmr: payload({...blank, vmr_alias: "7001"}),
          create_direct: payload({kind: "external", vmr_alias: "",
                                  external_destination_id: "2",
                                  bridged: false}),
          create_bridged: payload({kind: "external", vmr_alias: "",
                                   external_destination_id: "2",
                                   bridged: true}),
          create_nothing_picked: payload(blank),
          create_no_room_picked: payload({...blank, kind: "external"}),

          edit_vmr: payload(fromRow(vmrRow)),
          edit_direct: payload(fromRow(directRow)),
          edit_bridged: payload(fromRow(bridgedRow)),
          copy_direct: payload(fromRow(copyOfDirect)),
          copy_vmr: payload(fromRow(copyOfVmr)),

          // bridged -> untick the box: the mode has to be stated, or the
          // server keeps the class bridged and the click did nothing.
          untick: payload({...fromRow(bridgedRow), bridged: false}),
          // external -> VMR: the alias the bridged class is held in is
          // carried across, so the switch has something to submit.
          to_vmr: payload({...fromRow(bridgedRow), kind: "vmr"}),
          // VMR -> external, having loaded a VMR class first.
          to_external: payload({...fromRow(vmrRow), kind: "external",
                                external_destination_id: "2"}),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["create_vmr"]["fields"], {"vmr_alias": "7001"})
        self.assertEqual(res["edit_vmr"]["fields"], {"vmr_alias": "7001"})
        self.assertEqual(res["copy_vmr"]["fields"], {"vmr_alias": "7001"})
        self.assertEqual(res["create_direct"]["fields"],
                         {"external_destination_id": 2,
                          "external_mode": "direct"})
        self.assertEqual(res["edit_direct"]["fields"],
                         {"external_destination_id": 2,
                          "external_mode": "direct"})
        self.assertEqual(res["copy_direct"]["fields"],
                         {"external_destination_id": 2,
                          "external_mode": "direct"})
        self.assertEqual(res["create_bridged"]["fields"],
                         {"external_destination_id": 2,
                          "external_mode": "bridged"})
        self.assertEqual(res["edit_bridged"]["fields"],
                         {"external_destination_id": 2,
                          "external_mode": "bridged"})
        # Unticking says "direct" out loud; an absent mode would be read by
        # the server as "keep the current one" and change nothing.
        self.assertEqual(res["untick"]["fields"],
                         {"external_destination_id": 2,
                          "external_mode": "direct"})
        # Switching a bridged class back to a VMR carries its conference.
        self.assertEqual(res["to_vmr"]["fields"], {"vmr_alias": "60000"})
        self.assertEqual(res["to_external"]["fields"],
                         {"external_destination_id": 2,
                          "external_mode": "direct"})

        # Neither destination is refused in the browser, not sent as an
        # empty body for the server to reject.
        self.assertIn("Pick a VMR", res["create_nothing_picked"]["error"])
        self.assertIn("Pick an external room",
                      res["create_no_room_picked"]["error"])

        # And the invariant itself, over every payload above.
        for key, result in res.items():
            if "fields" not in result:
                continue
            named = set(result["fields"]) & {"vmr_alias",
                                             "external_destination_id"}
            self.assertEqual(len(named), 1,
                             f"{key} named {sorted(named)} destinations")

    def test_the_form_state_reads_a_series_row_and_a_copy_body_alike(self):
        # A copy body carries no destination_kind — it is a create body,
        # and the registry id is what says which kind of class it makes.
        res = _eval_js("""
        const out = {
          direct_row: sched.destinationFormState(
            {vmr_alias: "", destination_kind: "external",
             external_destination_id: 2, external_mode: "direct"}),
          copy_of_bridged: sched.destinationFormState(
            {external_destination_id: 2, external_mode: "bridged"}),
          vmr_row: sched.destinationFormState(
            {vmr_alias: "7001", destination_kind: "vmr",
             external_destination_id: null, external_mode: null}),
          nothing: sched.destinationFormState(null),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["direct_row"], {
            "kind": "external", "vmr_alias": "",
            "external_destination_id": "2", "bridged": False})
        # No vmr_alias on a copy body: the API refuses one alongside a room.
        self.assertEqual(res["copy_of_bridged"], {
            "kind": "external", "vmr_alias": "",
            "external_destination_id": "2", "bridged": True})
        self.assertEqual(res["vmr_row"], {
            "kind": "vmr", "vmr_alias": "7001",
            "external_destination_id": "", "bridged": False})
        self.assertEqual(res["nothing"]["kind"], "vmr")

    def test_only_the_visible_half_of_the_form_is_ever_required(self):
        """A hidden required field makes the form silently unsubmittable.

        The last case is the one that made this worth extracting: saving or
        retiring a VMR repaints the alias picker under whatever the class
        form is showing. If that repaint could leave `requireAlias` on
        while the class is external, Save would do nothing and say nothing.
        Requirements are derived from the kind, so it cannot.
        """
        res = _eval_js("""
        const out = {
          vmr: sched.destinationPanels({kind: "vmr"}),
          vmr_custom: sched.destinationPanels({kind: "vmr", customAlias: true}),
          direct: sched.destinationPanels({kind: "external", bridged: false}),
          bridged: sched.destinationPanels({kind: "external", bridged: true}),
          external_after_a_vmr_repaint: sched.destinationPanels(
            {kind: "external", bridged: true, customAlias: true}),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["vmr"], {
            "showVmr": True, "showExternal": False, "showLayout": True,
            "requireAlias": False, "requireRoom": False})
        self.assertTrue(res["vmr_custom"]["requireAlias"])
        # A direct class provisions no VMR, so it is offered no layout.
        self.assertEqual(res["direct"], {
            "showVmr": False, "showExternal": True, "showLayout": False,
            "requireAlias": False, "requireRoom": True})
        self.assertTrue(res["bridged"]["showLayout"])
        self.assertFalse(
            res["external_after_a_vmr_repaint"]["requireAlias"],
            "a VMR-list repaint must not require a field nobody can see")
        self.assertFalse(res["external_after_a_vmr_repaint"]["showVmr"])

    def test_class_destination_on_the_board(self):
        # A direct class's card said "VMR " and stopped, because its alias
        # is ''. /api/board now resolves the destination and sends the
        # operator's own name for the bridge (#291, spec §7).
        res = _eval_js("""
        const out = {
          vmr: board.classDestination(
            {vmr_alias: "7001", destination: "7001", destination_kind: "vmr",
             destination_label: "VMR 7001", external_room: null}),
          // A payload from before the resolver landed, or any class whose
          // kind is not external: the alias still answers.
          legacy: board.classDestination({vmr_alias: "7001"}),
          direct: board.classDestination(
            {vmr_alias: "", destination: "12345678901.4321..987654@zoomcrc.com",
             destination_kind: "external",
             destination_label: "Zoom meeting 12345678901.4321..987654",
             external_room: "OAKMERE SOC 150A"}),
          // Bridged resolves to the VMR it really dials.
          bridged: board.classDestination(
            {vmr_alias: "60000", destination: "60000", destination_kind: "vmr",
             destination_label: "VMR 60000", external_room: "OAKMERE SOC 150A"}),
          // The registry row was deleted out from under the class.
          orphan: board.classDestination(
            {vmr_alias: "", destination: "", destination_kind: "external",
             destination_label: null, external_room: null}),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["vmr"], {"text": "VMR 7001", "title": ""})
        self.assertEqual(res["legacy"], {"text": "VMR 7001", "title": ""})
        self.assertEqual(res["bridged"], {"text": "VMR 60000", "title": ""})
        # The room the operator scheduled it on, not a dial string.
        self.assertEqual(res["direct"]["text"], "OAKMERE SOC 150A")
        # Spec §5: the card must not imply a direct class has Pexip-side
        # behaviours it does not, and spec §3 wants the string in full.
        self.assertIn("12345678901.4321..987654", res["direct"]["title"])
        self.assertIn("no VMR of ours is involved", res["direct"]["title"])
        self.assertIn("cannot pull a room in", res["direct"]["title"])
        self.assertEqual(res["orphan"]["text"], "external bridge")
        self.assertIn("no longer registered", res["orphan"]["title"])

    def test_room_preview_for_connect_now(self):
        res = _eval_js("""
        const out = {
          picked: dash.roomPreview({name: "OAKMERE SOC 150A",
                                    destination: "12345678901@zoomcrc.com"}),
          none: dash.roomPreview(undefined),
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["picked"], ["12345678901@zoomcrc.com", ""])
        self.assertEqual(res["none"][0], "")
        self.assertIn("Pick a saved room", res["none"][1])

    def test_connection_type_filter(self):
        res = _eval_js("""
        const builtIn = sched.allConnectionTypes();
        // The page passes the partner boxes the server rendered (#473);
        // "all" and a repeated built-in are not types.
        const types = sched.setConnectionTypes(["all", "local", "riverview", "oakmere"]);
        const all = sched.allConnectionTypes();
        const noRiverview = sched.toggleConnectionFilter(all, "riverview", false);
        const out = {
          builtIn, types, all, noRiverview,
          noRiverviewShowsAll: sched.connectionShowsAll(noRiverview),
          backOn: sched.connectionShowsAll(
            sched.toggleConnectionFilter(noRiverview, "riverview", true)),
          allOn: sched.toggleConnectionFilter(noRiverview, "all", true),
          allOff: sched.toggleConnectionFilter(all, "all", false),
          visible: [
            sched.connectionVisible({connection_type: "riverview"}, noRiverview),
            sched.connectionVisible({connection_type: "local"}, noRiverview),
            sched.connectionVisible({connection_type: "other"}, noRiverview),
            sched.connectionVisible({}, noRiverview),
          ],
        };
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(res["builtIn"], {"local": True, "zoom": True})
        self.assertEqual(res["types"], ["local", "zoom", "riverview", "oakmere"])
        everything = {"local": True, "zoom": True, "riverview": True, "oakmere": True}
        self.assertEqual(res["all"], everything)
        self.assertEqual(res["noRiverview"], {**everything, "riverview": False})
        # Unticking any box unticks "Show all"; ticking the last one back
        # restores it; "Show all" forces the rest.
        self.assertFalse(res["noRiverviewShowsAll"])
        self.assertTrue(res["backOn"])
        self.assertEqual(res["allOn"], everything)
        self.assertEqual(res["allOff"], dict.fromkeys(everything, False))
        # Unclassifiable rows are never hidden.
        self.assertEqual(res["visible"], [False, True, True, True])


if __name__ == "__main__":
    unittest.main()
