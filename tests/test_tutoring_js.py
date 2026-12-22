"""The Tutoring tab's pure JavaScript (#375), run under Node.

Same harness shape as test_js_pure_functions.py: import the ES module, run a
snippet, read JSON back. The calendar (#453) and the variance view (#454)
are tested here too; the variance fixtures are shaped exactly like #454's
API contract, and every helper is also run against sessions that carry none
of those fields — the UI ships before (or without) that backend.
"""

import json
import pathlib
import re
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _eval_js(script):
    runner = f"""
    import * as tutor from "./sentinel/static/js/tutoring.js";
    import * as tcal from "./sentinel/static/js/tutoring_calendar.js";
    import * as cal from "./sentinel/static/js/calendar.js";
    import * as dates from "./sentinel/static/js/dates.js";
    import * as gate from "./sentinel/static/js/gate.js";

    {script}
    """
    res = subprocess.run(
        [shutil.which("node"), "--input-type=module", "-e", runner],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        check=True)
    return json.loads(res.stdout)


@unittest.skipUnless(shutil.which("node"), "node not available")
class TutoringJSTest(unittest.TestCase):
    def test_every_state_has_a_label_and_a_colour(self):
        from sentinel.tutoring.states import STATES
        res = _eval_js("""
        console.log(JSON.stringify({
          states: tutor.TUTORING_STATES,
          badges: tutor.TUTORING_STATES.map(tutor.stateBadge),
          odd: tutor.stateBadge("sideways"),
        }));
        """)
        self.assertEqual(res["states"], list(STATES))
        for badge in res["badges"]:
            self.assertTrue(badge["label"])
            self.assertTrue(badge["color"].startswith("var(--"))
        self.assertEqual(len({b["label"] for b in res["badges"]}),
                         len(STATES))
        self.assertEqual(res["odd"]["label"], "sideways")

    def test_delay_text(self):
        res = _eval_js("""
        console.log(JSON.stringify([
          tutor.delayText({start_delay_min: null}),
          tutor.delayText({start_delay_min: 0, late: false}),
          tutor.delayText({start_delay_min: -95, late: false}),
          tutor.delayText({start_delay_min: 4, late: false}),
          tutor.delayText({start_delay_min: 12, late: true}),
          tutor.delayText(null),
        ]));
        """)
        self.assertEqual(res, ["—", "on time", "on time", "on time (+4 min)",
                               "12 min late", "—"])

    def test_participants_text(self):
        res = _eval_js("""
        console.log(JSON.stringify([
          tutor.participantsText({state: "live", participants_now: 2,
                                  peak_participants: 3,
                                  distinct_participants: 4}),
          tutor.participantsText({state: "completed", participants_now: 0,
                                  peak_participants: 3,
                                  distinct_participants: 4}),
          tutor.participantsText({state: "waiting", participants_now: 1,
                                  peak_participants: null}),
          tutor.participantsText({state: "scheduled"}),
        ]));
        """)
        self.assertEqual(res, ["2 in now · peak 3 · 4 joined",
                               "peak 3 · 4 joined", "1 in now", "—"])

    def test_actual_and_meeting_id_text(self):
        res = _eval_js("""
        console.log(JSON.stringify([
          tutor.actualText({actual_start: "18:07", actual_end: "19:16"}),
          tutor.actualText({actual_start: "18:07", state: "live"}),
          tutor.actualText({}),
          tutor.meetingIdText("2125550123"),
          tutor.meetingIdText("81234567890"),
          tutor.meetingIdText("912345678"),
        ]));
        """)
        self.assertEqual(res, ["18:07–19:16", "18:07–now", "—",
                               "212 555 0123", "812 3456 7890",
                               "912 345 678"])

    def test_the_zoom_banner(self):
        res = _eval_js("""
        console.log(JSON.stringify({
          none: tutor.zoomBanner(null),
          unconfigured: tutor.zoomBanner({zoom_configured: false}),
          off: tutor.zoomBanner({zoom_configured: true, enabled: false}),
          error: tutor.zoomBanner({zoom_configured: true, enabled: true,
                                   last_error: "HTTP 500"}),
          fine: tutor.zoomBanner({zoom_configured: true, enabled: true}),
        }));
        """)
        self.assertIsNone(res["none"])
        self.assertIn("Zoom API not configured", res["unconfigured"]["text"])
        # The credentials' home since #514; tutoring.zoom is deprecated.
        self.assertIn("top-level zoom block", res["unconfigured"]["text"])
        self.assertNotIn("tutoring.zoom", res["unconfigured"]["text"])
        self.assertIn("tutoring.enabled", res["off"]["text"])
        self.assertEqual(res["error"]["level"], "down")
        self.assertIsNone(res["fine"])

    def test_week_label_and_rule_notes(self):
        res = _eval_js("""
        console.log(JSON.stringify([
          tutor.weekLabel("2026-10-05"),
          tutor.ruleNote("pm_rule"), tutor.ruleNote("am_rule"),
          tutor.ruleNote("explicit"), tutor.ruleNote("24h"), tutor.ruleNote("x"),
        ]));
        """)
        self.assertEqual(res[0], "Week of Monday 5 October 2026")
        self.assertIn("PM", res[1])
        self.assertIn("AM", res[2])
        self.assertEqual(res[5], "")

    def test_preview_summary(self):
        res = _eval_js("""
        console.log(JSON.stringify({
          ok: tutor.previewSummary({valid: true, sessions: [{}, {}],
            weeks: [{week_start: "2026-10-05", added: 1, kept: 1, removed: 3}]}),
          bad: tutor.previewSummary({valid: false, errors: [{}, {}]}),
        }));
        """)
        self.assertEqual(res["ok"][0], "2 sessions in 1 week.")
        self.assertIn("1 new, 1 kept (observations preserved), 3 removed",
                      res["ok"][1])
        self.assertIn("2 errors", res["bad"][0])

    def test_gates_name_what_is_replaced_or_removed(self):
        res = _eval_js("""
        const commit = gate.gateMessage(tutor.commitImportGate({
          sessions: [{}, {}, {}],
          weeks: [{week_start: "2026-10-05", removed: 2},
                  {week_start: "2026-10-12", removed: 0}]}));
        const remove = gate.gateMessage(tutor.removeWeekGate(
          {week_start: "2026-10-05", sessions: 15}));
        let asked = null;
        const declined = gate.confirmAction(
          tutor.removeWeekGate({week_start: "2026-10-05", sessions: 15}),
          text => { asked = text; return false; });
        console.log(JSON.stringify({commit, remove, declined, asked}));
        """)
        self.assertIn("2026-10-05, 2026-10-12", res["commit"])
        self.assertIn("2 existing session(s)", res["commit"])
        self.assertIn("keep their observations", res["commit"])
        self.assertIn("week of 2026-10-05", res["remove"])
        self.assertIn("15 session(s)", res["remove"])
        self.assertFalse(res["declined"])
        self.assertEqual(res["asked"], res["remove"])


def _session(**fields):
    """One /api/tutoring/sessions entry as routes.session_view writes it
    today (#375): 15:00-15:30 local on Wednesday 2026-10-14, EDT."""
    base = {
        "id": 1, "week_start": "2026-10-12", "date": "2026-10-14",
        "day": "Wednesday", "start_time": "15:00", "end_time": "15:30",
        "starts_at_utc": "2026-10-14T19:00:00+00:00",
        "ends_at_utc": "2026-10-14T19:30:00+00:00",
        "course": "Math", "tutor_name": "A. Tutor",
        "tutor_email": "atutor@example.org", "meeting_id": "2125550123",
        "state": "completed", "state_detail": None, "final": True,
        "actual_start": None, "actual_end": None,
        "actual_start_utc": None, "actual_end_utc": None,
        "start_delay_min": None, "late": False, "participants_now": 0,
        "peak_participants": None, "distinct_participants": None,
        "last_polled_at": None, "finalized_at": None,
    }
    base.update(fields)
    return base


# #454's contract, verbatim in shape: scheduled_min, end_early_min,
# together_sec/min/pct and the variances list ({code, label, minutes, text},
# plus pct on short_together).
LATE_AND_SHORT = _session(
    id=7, state="late_start", start_delay_min=7, late=True,
    actual_start="15:07", actual_end="15:30",
    actual_start_utc="2026-10-14T19:07:00+00:00",
    actual_end_utc="2026-10-14T19:30:00+00:00",
    scheduled_min=30, end_early_min=0, together_sec=720, together_min=12,
    together_pct=40,
    variances=[
        {"code": "late_start", "label": "Late start", "minutes": 7,
         "text": "Started 7 min late"},
        {"code": "short_together", "label": "Limited time together",
         "minutes": 12, "pct": 40,
         "text": "2+ people together 12 of 30 min (40%)"},
    ])
EARLY_END = _session(
    id=8, date="2026-10-13", day="Tuesday", start_time="16:00",
    end_time="17:00", starts_at_utc="2026-10-13T20:00:00+00:00",
    ends_at_utc="2026-10-13T21:00:00+00:00", course="Spanish",
    tutor_name="B. Tutor", tutor_email="BTutor@example.org",
    actual_start="16:00", actual_end="16:51",
    actual_start_utc="2026-10-13T20:00:00+00:00",
    actual_end_utc="2026-10-13T20:51:00+00:00", start_delay_min=0,
    scheduled_min=60, end_early_min=9, together_sec=3060, together_min=51,
    together_pct=85,
    variances=[{"code": "early_end", "label": "Ended early", "minutes": 9,
                "text": "Ended 9 min early"}])
NO_MEETING = _session(
    id=9, state="not_started", course="Ecology", tutor_name="A. Tutor",
    tutor_email="ATUTOR@example.org", start_time="16:00", end_time="16:25",
    starts_at_utc="2026-10-14T20:00:00+00:00",
    scheduled_min=25, end_early_min=None, together_sec=None,
    together_min=None, together_pct=None,
    variances=[{"code": "no_meeting", "label": "No meeting", "minutes": None,
                "text": "No Zoom meeting during the session"}])
CLEAN = _session(
    id=10, date="2026-10-12", day="Monday", course="Chemistry",
    tutor_name="C. Tutor", tutor_email="", actual_start="15:00",
    actual_end="15:30", actual_start_utc="2026-10-12T19:00:00+00:00",
    actual_end_utc="2026-10-12T19:30:00+00:00", start_delay_min=0,
    starts_at_utc="2026-10-12T19:00:00+00:00",
    scheduled_min=30, end_early_min=0, together_sec=1800, together_min=30,
    together_pct=100, variances=[])
UNKNOWN = _session(id=11, date="2026-10-15", day="Thursday",
                   state="unknown", course="Art", tutor_name="",
                   tutor_email="", scheduled_min=30, end_early_min=None,
                   together_sec=None, together_min=None, together_pct=None,
                   variances=[])
CONTRACT_WEEK = [LATE_AND_SHORT, EARLY_END, NO_MEETING, CLEAN, UNKNOWN]


def _js(value):
    return json.dumps(value)


@unittest.skipUnless(shutil.which("node"), "node not available")
class TutoringCalendarJSTest(unittest.TestCase):
    """#453: geometry, grouping, week columns, the hash."""

    def test_lanes_takes_a_key_and_keeps_its_default(self):
        res = _eval_js("""
        const occs = [
          {occurrence_id: 1, start_min: 500, end_min: 560},
          {occurrence_id: 2, start_min: 530, end_min: 590},
          {occurrence_id: 3, start_min: 560, end_min: 600},
        ];
        const byOcc = cal.lanes(occs);
        // Tutoring rows have no occurrence_id: keyed on it they all share
        // one key, which is why lanes() takes a key function.
        const rows = [{id: 1, start_min: 900, end_min: 930},
                      {id: 2, start_min: 900, end_min: 960},
                      {id: 3, start_min: 930, end_min: 945}];
        const byId = cal.lanes(rows, o => o.id);
        const byDefault = cal.lanes(rows);
        console.log(JSON.stringify({
          occ: occs.map(byOcc), ids: rows.map(byId),
          wrong: rows.map(byDefault).map(l => l.index),
        }));
        """)
        self.assertEqual([lane["index"] for lane in res["occ"]], [0, 1, 0])
        self.assertEqual(res["occ"][0]["count"], 2)
        self.assertEqual([lane["index"] for lane in res["ids"]], [0, 1, 0])
        self.assertEqual(res["ids"][0]["width"], 50)
        self.assertEqual(len(set(res["wrong"])), 1)

    def test_minutes_from_the_payload_clock(self):
        res = _eval_js("""
        console.log(JSON.stringify([
          tcal.hhmmToMin("15:05"), tcal.hhmmToMin(" 9:05 "),
          tcal.hhmmToMin("00:00"), tcal.hhmmToMin("23:59"),
          tcal.hhmmToMin("24:00"), tcal.hhmmToMin("15:60"),
          tcal.hhmmToMin(""), tcal.hhmmToMin(null), tcal.hhmmToMin("3pm"),
          tcal.minToHHMM(905), tcal.minToHHMM(-30), tcal.minToHHMM(1450),
        ]));
        """)
        self.assertEqual(res, [905, 545, 0, 1439, None, None, None, None,
                               None, "15:05", "23:30", "00:10"])

    def test_calendar_rows_and_placeable(self):
        res = _eval_js(f"""
        const rows = tcal.calendarRows([{_js(LATE_AND_SHORT)},
          {{id: 2, start_time: "16:00", end_time: "15:00"}},
          {{id: 3, start_time: "x", end_time: "15:00"}}]);
        console.log(JSON.stringify({{
          mins: rows.map(r => [r.start_min, r.end_min]),
          placeable: rows.map(cal.placeable),
          kept: rows[0].course,
        }}));
        """)
        self.assertEqual(res["mins"], [[900, 930], [960, 900], [None, 900]])
        self.assertEqual(res["placeable"], [True, False, False])
        self.assertEqual(res["kept"], "Math")

    def test_the_window_is_the_dl_day_widened_to_fit(self):
        res = _eval_js("""
        const r = (s, e) => ({start_min: s, end_min: e});
        console.log(JSON.stringify({
          inside: tcal.fitWindow([r(905, 930), r(960, 1015)]),
          evening: tcal.fitWindow([r(1080, 1155)]),
          endsOnTheHour: tcal.fitWindow([r(990, 1020)]),
          early: tcal.fitWindow([r(405, 450)]),
          lateEvening: tcal.fitWindow([r(1380, 1410)]),
          morningAndEvening: tcal.fitWindow([r(375, 420), r(1080, 1155)]),
          empty: tcal.fitWindow([]),
          missing: tcal.fitWindow(null),
          unplaceable: tcal.fitWindow([r(null, 1300)]),
        }));
        """)
        self.assertEqual(res["inside"], [420, 1020])
        self.assertEqual(res["evening"], [420, 1200])
        self.assertEqual(res["endsOnTheHour"], [420, 1020])
        self.assertEqual(res["early"], [360, 1020])
        self.assertEqual(res["lateEvening"], [420, 1440])
        self.assertEqual(res["morningAndEvening"], [360, 1200])
        self.assertEqual(res["empty"], [420, 1020])
        self.assertEqual(res["missing"], [420, 1020])
        self.assertEqual(res["unplaceable"], [420, 1020])

    def test_day_sessions_sort_by_start_then_course(self):
        res = _eval_js("""
        const rows = tcal.calendarRows([
          {id: 1, date: "2026-10-14", start_time: "16:00", end_time: "16:30", course: "Art"},
          {id: 2, date: "2026-10-14", start_time: "15:00", end_time: "15:30", course: "Math"},
          {id: 3, date: "2026-10-14", start_time: "15:00", end_time: "16:00", course: "Ecology"},
          {id: 4, date: "2026-10-13", start_time: "14:00", end_time: "14:30", course: "Art"},
          {id: 5, date: "2026-10-14", start_time: "bad", end_time: "14:30", course: "Art"},
        ]);
        console.log(JSON.stringify(tcal.daySessions(rows, "2026-10-14").map(r => r.id)));
        """)
        self.assertEqual(res, [3, 2, 1])

    def test_week_columns_add_the_weekend_only_when_needed(self):
        res = _eval_js("""
        const on = d => ({date: d});
        console.log(JSON.stringify({
          weekdays: tcal.weekDays("2026-10-14", [on("2026-10-12")]),
          saturday: tcal.weekDays("2026-10-12", [on("2026-10-17")]),
          sundayOnly: tcal.weekDays("2026-10-18", [on("2026-10-18")]),
          both: tcal.weekDays("2026-10-12", [on("2026-10-18"), on("2026-10-17")]),
          otherWeek: tcal.weekDays("2026-10-12", [on("2026-10-24")]),
        }));
        """)
        mon_fri = ["2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15",
                   "2026-10-16"]
        self.assertEqual(res["weekdays"], mon_fri)
        self.assertEqual(res["saturday"], mon_fri + ["2026-10-17"])
        self.assertEqual(res["sundayOnly"], mon_fri + ["2026-10-18"])
        self.assertEqual(res["both"], mon_fri + ["2026-10-17", "2026-10-18"])
        self.assertEqual(res["otherWeek"], mon_fri)

    def test_tutor_identity_and_columns(self):
        res = _eval_js("""
        const rows = tcal.calendarRows([
          {id: 1, start_time: "16:00", end_time: "16:30", course: "A",
           tutor_name: "", tutor_email: "zed@example.org"},
          {id: 2, start_time: "15:00", end_time: "15:30", course: "B",
           tutor_name: "Zed Tutor", tutor_email: " ZED@example.org "},
          {id: 3, start_time: "15:00", end_time: "15:30", course: "C",
           tutor_name: "amy Tutor", tutor_email: ""},
          {id: 4, start_time: "15:00", end_time: "15:30", course: "D",
           tutor_name: "", tutor_email: ""},
          {id: 5, start_time: "14:00", end_time: "14:30", course: "E",
           tutor_name: "Bob Tutor", tutor_email: null},
          {id: 6, start_time: "17:00", end_time: "17:30", course: "F",
           tutor_name: "Amy Other", tutor_email: "amy@example.org"},
        ]);
        console.log(JSON.stringify({
          ids: rows.map(r => tutor.tutorIdentity(r)),
          cols: tcal.tutorColumns(rows).map(c => ({
            key: c.key, name: c.name, email: c.email,
            ids: c.sessions.map(s => s.id)})),
        }));
        """)
        self.assertEqual(res["ids"][0], {"key": "e:zed@example.org",
                                         "name": "zed@example.org",
                                         "email": "zed@example.org"})
        self.assertEqual(res["ids"][1]["key"], "e:zed@example.org")
        self.assertEqual(res["ids"][2], {"key": "n:amy Tutor",
                                         "name": "amy Tutor", "email": ""})
        self.assertEqual(res["ids"][3], {"key": "", "name": "No tutor named",
                                         "email": ""})
        cols = res["cols"]
        self.assertEqual([c["name"] for c in cols],
                         ["Amy Other", "amy Tutor", "Bob Tutor", "Zed Tutor",
                          "No tutor named"])
        # One column per email whatever its case, its sessions by start,
        # named by the first session that names the tutor.
        self.assertEqual(cols[3]["ids"], [2, 1])
        self.assertEqual(cols[3]["email"], "zed@example.org")

    def test_session_title_names_the_district(self):
        res = _eval_js("""
        console.log(JSON.stringify([
          tutor.sessionTitle({course: "Math", district: "Westlake"}),
          tutor.sessionTitle({course: "Science", district: " Creekside Valley "}),
          tutor.sessionTitle({course: "Art", district: ""}),
          tutor.sessionTitle({course: "Art"}),
          tutor.sessionTitle({course: "", district: "Brookside"}),
          tutor.sessionTitle(null),
        ]));
        """)
        self.assertEqual(res, ["Math - Westlake", "Science - Creekside Valley",
                               "Art", "Art", "— - Brookside", "—"])

    def test_district_identity_and_columns(self):
        res = _eval_js("""
        const rows = tcal.calendarRows([
          {id: 1, start_time: "16:00", end_time: "16:30", course: "A",
           district: "Westlake", tutor_email: "one@example.org"},
          {id: 2, start_time: "15:00", end_time: "15:30", course: "B",
           district: " westlake ", tutor_email: "two@example.org"},
          {id: 3, start_time: "15:00", end_time: "15:30", course: "C",
           district: "Creekside Valley", tutor_email: "one@example.org"},
          {id: 4, start_time: "15:00", end_time: "15:30", course: "D",
           district: "", tutor_email: "one@example.org"},
          {id: 5, start_time: "14:00", end_time: "14:30", course: "E",
           district: "brookside", tutor_email: "one@example.org"},
          {id: 6, start_time: "17:00", end_time: "17:30", course: "F",
           tutor_email: "two@example.org"},
        ]);
        console.log(JSON.stringify({
          ids: rows.map(r => tutor.districtIdentity(r)),
          cols: tcal.districtColumns(rows).map(c => ({
            key: c.key, name: c.name, tutors: c.tutors,
            ids: c.sessions.map(s => s.id)})),
        }));
        """)
        self.assertEqual(res["ids"][0], {"key": "d:westlake", "name": "Westlake"})
        self.assertEqual(res["ids"][1], {"key": "d:westlake", "name": "westlake"})
        self.assertEqual(res["ids"][3], {"key": "", "name": "No district"})
        self.assertEqual(res["ids"][5], {"key": "", "name": "No district"})
        cols = res["cols"]
        self.assertEqual([c["name"] for c in cols],
                         ["brookside", "Creekside Valley", "westlake",
                          "No district"])
        # One column per district whatever its case, its sessions by start,
        # named by the first one written; tutors counted per column.
        self.assertEqual(cols[2]["ids"], [2, 1])
        self.assertEqual(cols[2]["tutors"], 2)
        self.assertEqual(cols[3]["ids"], [4, 6])

    def test_stepping_and_labels(self):
        res = _eval_js("""
        console.log(JSON.stringify([
          tcal.stepDate("day", "2026-10-12", -1),
          tcal.stepDate("tutors", "2026-10-16", 1),
          tcal.stepDate("week", "2026-10-14", 1),
          tcal.stepDate("week", "2026-10-14", -1),
          tcal.stepDate("districts", "2026-10-16", 1),
          tcal.whenLabel("districts", "2026-10-14", []),
          tcal.whenLabel("day", "2026-10-14", []),
          tcal.whenLabel("week", "2026-10-14", ["2026-10-12", "2026-10-16"]),
          tcal.whenLabel("week", "2026-10-14"),
          tcal.whenLabel("week", "2026-10-14",
                         tcal.weekDays("2026-10-14", [{date: "2026-10-18"}])),
          tcal.sessionCount(1), tcal.sessionCount(0), tcal.sessionCount(3),
        ]));
        """)
        self.assertEqual(res[:4], ["2026-10-11", "2026-10-17", "2026-10-21",
                                   "2026-10-07"])
        # Districts steps a day, like Tutors, and is labelled by its date.
        self.assertEqual(res[4:6], ["2026-10-17", "Wednesday 14 October 2026"])
        self.assertEqual(res[6], "Wednesday 14 October 2026")
        self.assertEqual(res[7], "Week of 2026-10-12 → 2026-10-16")
        self.assertEqual(res[8], "Week of 2026-10-12 → 2026-10-16")
        self.assertEqual(res[9], "Week of 2026-10-12 → 2026-10-18")
        self.assertEqual(res[10:], ["1 session", "0 sessions", "3 sessions"])

    def test_blocks_shrink_but_keep_the_state_word(self):
        res = _eval_js("""
        console.log(JSON.stringify([80, 56, 55, 34, 33, 16].map(cal.shrinkClass)));
        """)
        self.assertEqual(res, ["", "", "tight", "tight", "tight short",
                               "tight short"])
        css = (ROOT / "sentinel" / "templates" / "tutoring.html").read_text(
            encoding="utf-8")
        # Neither shrink class may hide the state word.
        rules = re.findall(r'\.cal-blk\.(?:tight|short)[^{]*\{[^}]*\}', css)
        self.assertTrue(rules)
        for rule in rules:
            if "display: none" in rule:
                self.assertNotIn("cal-blk-state", rule)

    def test_block_text(self):
        res = _eval_js(f"""
        const plain = {_js(_session(state="live", state_detail="2 in the meeting"))};
        console.log(JSON.stringify({{
          flagged: tcal.blockText({_js(LATE_AND_SHORT)}),
          plain: tcal.blockText(plain),
          clean: tcal.blockText({_js(CLEAN)}),
          noTutor: tcal.blockText({_js(UNKNOWN)}),
        }}));
        """)
        f = res["flagged"]
        self.assertEqual(f["name"], "⚠ Math")
        self.assertEqual(f["course"], "Math")
        self.assertTrue(f["flagged"])
        self.assertEqual(f["time"], "15:00–15:30")
        self.assertEqual(f["state"], "Late start")
        self.assertEqual(f["color"], "var(--warn)")
        self.assertEqual(f["flags"], "LATE 7m · 2+ 40%")
        self.assertEqual(f["title"].split("\n"), [
            "Math", "A. Tutor", "15:00–15:30", "Late start",
            "Started 7 min late", "2+ people together 12 of 30 min (40%)"])
        self.assertIn("Started 7 min late", f["aria"])
        p = res["plain"]       # no #454 fields at all
        self.assertEqual((p["name"], p["flags"], p["flagged"]),
                         ("Math", "", False))
        self.assertIn("Live — 2 in the meeting", p["title"])
        self.assertEqual(res["clean"]["flags"], "")
        self.assertIn("No tutor named", res["noTutor"]["title"])
        self.assertEqual(res["noTutor"]["state"], "Unknown")

    def test_block_text_names_the_district_unless_the_column_does(self):
        res = _eval_js(f"""
        const s = {{...{_js(LATE_AND_SHORT)}, district: "Westlake"}};
        console.log(JSON.stringify({{
          full: tcal.blockText(s),
          column: tcal.blockText(s, {{withDistrict: false}}),
        }}));
        """)
        self.assertEqual(res["full"]["name"], "⚠ Math - Westlake")
        self.assertEqual(res["full"]["course"], "Math - Westlake")
        self.assertEqual(res["column"]["name"], "⚠ Math")
        # The tooltip and the spoken label always carry the whole title.
        for text in (res["full"], res["column"]):
            self.assertEqual(text["title"].split("\n")[0], "Math - Westlake")
            self.assertTrue(text["aria"].startswith("Math - Westlake, "))

    def test_the_ran_bar(self):
        # 15:00-15:30 scheduled; fractions of that window.
        ran = dict(state="completed", actual_start="15:00",
                   actual_start_utc="2026-10-14T19:00:00+00:00")
        cases = {
            "late": _session(**{**ran, "actual_start": "15:06",
                                "actual_start_utc": "2026-10-14T19:06:00+00:00",
                                "actual_end": "15:30",
                                "actual_end_utc": "2026-10-14T19:30:00+00:00"}),
            "early": _session(**{**ran, "actual_end": "15:21",
                                 "actual_end_utc": "2026-10-14T19:21:00+00:00"}),
            "noEndRecorded": _session(**ran),
            "liveNow": _session(**{**ran, "state": "live"}),
            "liveWithoutClock": _session(**{**ran, "state": "live"}),
            "sharedLinkOpenEarly": _session(**{
                **ran, "actual_start": "14:10",
                "actual_start_utc": "2026-10-14T18:10:00+00:00",
                "actual_end": "16:00",
                "actual_end_utc": "2026-10-14T20:00:00+00:00"}),
            # Opened at 23:50 the night before on a shared link: by its
            # local clock alone it would read as starting at 23:50 *today*.
            "fromYesterday": _session(**{
                **ran, "actual_start": "23:50",
                "actual_start_utc": "2026-10-14T03:50:00+00:00"}),
            "hhmmOnly": _session(state="completed", actual_start="15:03",
                                 actual_end="15:27"),
            "noMeeting": _session(state="not_started"),
            "afterTheEnd": _session(**{
                **ran, "actual_start": "15:40",
                "actual_start_utc": "2026-10-14T19:40:00+00:00"}),
            "liveBeforeTheWindow": _session(**{
                **ran, "state": "live", "actual_start": "14:00",
                "actual_start_utc": "2026-10-14T18:00:00+00:00"}),
        }
        res = _eval_js(f"""
        const c = {_js(cases)};
        const now = Date.parse("2026-10-14T19:12:00Z");
        console.log(JSON.stringify({{
          late: tcal.ranSpan(c.late, now),
          early: tcal.ranSpan(c.early, now),
          noEndRecorded: tcal.ranSpan(c.noEndRecorded, now),
          liveNow: tcal.ranSpan(c.liveNow, now),
          liveWithoutClock: tcal.ranSpan(c.liveWithoutClock, null),
          sharedLinkOpenEarly: tcal.ranSpan(c.sharedLinkOpenEarly, now),
          fromYesterday: tcal.ranSpan(c.fromYesterday, now),
          hhmmOnly: tcal.ranSpan(c.hhmmOnly, now),
          noMeeting: tcal.ranSpan(c.noMeeting, now),
          afterTheEnd: tcal.ranSpan(c.afterTheEnd, now),
          liveBeforeTheWindow: tcal.ranSpan(c.liveBeforeTheWindow,
                                            Date.parse("2026-10-14T18:30:00Z")),
          badTimes: tcal.ranSpan({{start_time: "15:30", end_time: "15:00",
                                   actual_start: "15:00"}}, now),
        }}));
        """)
        self.assertEqual(res["late"], {"from": 906, "to": 930, "top": 0.2,
                                       "height": 0.8})
        self.assertEqual(res["early"], {"from": 900, "to": 921, "top": 0,
                                        "height": 0.7})
        self.assertEqual(res["noEndRecorded"], {"from": 900, "to": 930,
                                                "top": 0, "height": 1})
        self.assertEqual(res["liveNow"], {"from": 900, "to": 912, "top": 0,
                                          "height": 0.4})
        self.assertEqual(res["liveWithoutClock"]["to"], 930)
        self.assertEqual(res["sharedLinkOpenEarly"], {"from": 900, "to": 930,
                                                      "top": 0, "height": 1})
        self.assertEqual(res["fromYesterday"]["height"], 1)
        self.assertEqual(res["hhmmOnly"], {"from": 903, "to": 927,
                                           "top": 0.1, "height": 0.8})
        self.assertIsNone(res["noMeeting"])
        self.assertIsNone(res["afterTheEnd"])
        self.assertIsNone(res["liveBeforeTheWindow"])
        self.assertIsNone(res["badTimes"])

    def test_the_segment_timeline(self):
        live = _session(state="live", start_time="15:00", end_time="16:00",
                        starts_at_utc="2026-10-14T19:00:00+00:00",
                        actual_start="14:50",
                        actual_start_utc="2026-10-14T18:50:00+00:00")
        done = _session(state="completed", start_time="15:00",
                        end_time="16:00",
                        starts_at_utc="2026-10-14T19:00:00+00:00",
                        actual_start="15:00", actual_end="15:45",
                        actual_start_utc="2026-10-14T19:00:00+00:00",
                        actual_end_utc="2026-10-14T19:45:00+00:00")
        segs = [
            {"joined": "15:10", "left": None,
             "joined_at_utc": "2026-10-14T19:10:00+00:00",
             "left_at_utc": None},
            {"joined": "13:00", "left": "15:30",
             "joined_at_utc": "2026-10-14T17:00:00+00:00",
             "left_at_utc": "2026-10-14T19:30:00+00:00"},
        ]
        res = _eval_js(f"""
        const now = Date.parse("2026-10-14T19:30:00Z");
        console.log(JSON.stringify({{
          live: tcal.segmentTimeline({_js(live)}, {_js(segs)}, now),
          done: tcal.segmentTimeline({_js(done)}, {_js(segs[:1])}, now),
          none: tcal.segmentTimeline({_js(done)}, [], now),
          bad: tcal.segmentTimeline({{start_time: "x", end_time: "16:00"}}, [], now),
        }}));
        """)
        live = res["live"]
        # The 13:00 join pulls the axis back, but at most an hour.
        self.assertEqual((live["from"], live["to"]), (840, 960))
        self.assertEqual(live["scheduled"], {"left": 50, "width": 50})
        self.assertEqual(live["ran"], {"left": 50, "width": 25})
        self.assertEqual(len(live["bars"]), 2)
        self.assertEqual(live["bars"][0], {"left": 0, "width": 75,
                                           "open": False,
                                           "label": "13:00–15:30"})
        self.assertEqual(live["bars"][1]["label"], "15:10–still in")
        self.assertTrue(live["bars"][1]["open"])
        self.assertAlmostEqual(live["bars"][1]["left"], 100 * 70 / 120)
        self.assertAlmostEqual(live["bars"][1]["width"], 100 * 20 / 120)
        done = res["done"]
        self.assertEqual((done["from"], done["to"]), (900, 960))
        # Not live: an open segment runs to the scheduled end and says so.
        self.assertEqual(done["bars"][0]["label"], "15:10–?")
        self.assertAlmostEqual(done["bars"][0]["width"], 100 * 50 / 60)
        self.assertEqual(done["ran"], {"left": 0, "width": 75})
        self.assertEqual(res["none"]["bars"], [])
        self.assertIsNone(res["bad"])

    def test_the_configured_zone_from_the_sessions(self):
        res = _eval_js("""
        const edt = {date: "2026-10-14", start_time: "15:00",
                     starts_at_utc: "2026-10-14T19:00:00+00:00"};
        const est = {date: "2026-11-02", start_time: "15:00",
                     starts_at_utc: "2026-11-02T20:00:00+00:00"};
        const sunday = {date: "2026-11-01", start_time: "15:00",
                        starts_at_utc: "2026-11-01T20:00:00+00:00"};
        console.log(JSON.stringify({
          edt: tcal.zoneOffsetMin([edt], "2026-10-14"),
          prefersToday: tcal.zoneOffsetMin([edt, sunday], "2026-11-01"),
          anyWhenNoneToday: tcal.zoneOffsetMin([est], "2026-11-04"),
          none: tcal.zoneOffsetMin([], "2026-10-14"),
          unusable: tcal.zoneOffsetMin([{date: "2026-10-14"}], "2026-10-14"),
          kolkata: tcal.zoneOffsetMin([{date: "2026-10-14", start_time: "15:00",
                     starts_at_utc: "2026-10-14T09:30:00+00:00"}], "x"),
          now: dates.nowInZone(-240, Date.parse("2026-10-14T22:30:00Z")),
          afterMidnightUtc: dates.nowInZone(-240, Date.parse("2026-10-15T02:15:00Z")),
          labels: [tcal.offsetLabel(-240), tcal.offsetLabel(330),
                   tcal.offsetLabel(0), tcal.offsetLabel(-570)],
          tz: [tcal.tzLabel(-240, -240, "EDT"), tcal.tzLabel(-240, 60, "CET"),
               tcal.tzLabel(null, -240, "EDT"), tcal.tzLabel(-240, -240, "")],
        }));
        """)
        self.assertEqual(res["edt"], -240)
        self.assertEqual(res["prefersToday"], -300)
        self.assertEqual(res["anyWhenNoneToday"], -300)
        self.assertIsNone(res["none"])
        self.assertIsNone(res["unusable"])
        self.assertEqual(res["kolkata"], 330)
        self.assertEqual(res["now"], {"date": "2026-10-14", "min": 1110})
        # 02:15 UTC on the 15th is still the 14th in New York.
        self.assertEqual(res["afterMidnightUtc"],
                         {"date": "2026-10-14", "min": 1335})
        self.assertEqual(res["labels"], ["UTC-4", "UTC+5:30", "UTC",
                                         "UTC-9:30"])
        self.assertEqual(res["tz"], ["EDT", "UTC-4", "EDT", "UTC-4"])

    def test_the_hash_round_trips(self):
        res = _eval_js("""
        const state = {view: "tutors", date: "2026-10-14", flagged: true,
                       variance: ["short_together", "late_start"]};
        const h = tcal.formatHash(state);
        console.log(JSON.stringify({
          h, back: tcal.parseHash(h),
          plain: tcal.formatHash({view: "day", date: "2026-10-14",
                                  flagged: false, variance: []}),
          plainBack: tcal.parseHash("#view=day&date=2026-10-14"),
          junk: tcal.parseHash("#view=rooms&date=2026-02-30&flagged=yes&variance=bogus,early_end,early_end"),
          empty: tcal.parseHash(""),
          noHashMark: tcal.parseHash("view=week&date=2026-10-12"),
          districts: tcal.parseHash("#view=districts&date=2026-10-12"),
          dates: ["2026-10-14", "2028-02-29", "2026-02-29", "2026-13-01",
                  "26-10-14", null].map(tcal.isIsoDate),
        }));
        """)
        self.assertEqual(
            res["h"],
            "#view=tutors&date=2026-10-14&flagged=1&variance=late_start,short_together")
        self.assertEqual(res["back"], {"view": "tutors", "date": "2026-10-14",
                                       "flagged": True,
                                       "variance": ["late_start",
                                                    "short_together"]})
        self.assertEqual(res["plain"], "#view=day&date=2026-10-14")
        self.assertEqual(res["plainBack"], {"view": "day",
                                            "date": "2026-10-14",
                                            "flagged": False, "variance": []})
        self.assertEqual(res["junk"], {"flagged": False,
                                       "variance": ["early_end"]})
        self.assertEqual(res["empty"], {"flagged": False, "variance": []})
        self.assertEqual(res["noHashMark"]["view"], "week")
        self.assertEqual(res["districts"]["view"], "districts")
        self.assertEqual(res["dates"], [True, True, False, False, False,
                                        False])

    def test_every_state_has_a_block_colour(self):
        """The block tints are CSS (tutoring.html); a state added to the
        palette without one would render as the fallback grey."""
        res = _eval_js("console.log(JSON.stringify(tutor.TUTORING_STATES));")
        css = (ROOT / "sentinel" / "templates" / "tutoring.html").read_text(
            encoding="utf-8")
        for state in res:
            self.assertRegex(css, rf'\.s-{state}\s*\{{[^}}]*--st:')


@unittest.skipUnless(shutil.which("node"), "node not available")
class TutoringVarianceJSTest(unittest.TestCase):
    """#454's UI against its API contract — and without it."""

    def test_codes_match_the_server_when_it_has_them(self):
        res = _eval_js("""
        console.log(JSON.stringify({codes: tutor.VARIANCE_CODES,
          labels: tutor.VARIANCE_CODES.map(tutor.varianceLabel),
          odd: tutor.varianceLabel("sideways")}));
        """)
        self.assertEqual(res["labels"], ["No meeting", "Late start",
                                         "Ended early",
                                         "Limited time together"])
        self.assertEqual(res["odd"], "sideways")
        from sentinel.tutoring import states
        server = getattr(states, "VARIANCES", None)
        if server is None:
            self.skipTest("#454's backend (states.VARIANCES) not merged yet")
        self.assertEqual(res["codes"], list(server))

    def test_flags_read_off_the_contract(self):
        res = _eval_js(f"""
        const s = {_js(LATE_AND_SHORT)};
        const bare = {_js(_session())};
        console.log(JSON.stringify({{
          words: tutor.flagWords(s),
          each: [{{code: "no_meeting"}}, {{code: "late_start", minutes: 7}},
                 {{code: "early_end", minutes: 9}},
                 {{code: "short_together", minutes: 12, pct: 40}},
                 {{code: "short_together", minutes: 0, pct: 0}},
                 {{code: "short_together", minutes: 5}},
                 {{code: "late_start"}}, {{code: "new_thing", label: "x"}}]
                .map(tutor.flagWord),
          texts: tutor.varianceTexts(s),
          noText: tutor.varianceTexts({{variances: [{{code: "early_end"}}]}}),
          bare: [tutor.flagWords(bare), tutor.variancesOf(bare),
                 tutor.isFlagged(bare)],
          malformed: tutor.variancesOf({{variances: [null, {{}}, {{code: "late_start"}}]}}),
          notAList: tutor.variancesOf({{variances: "late_start"}}),
          anyFlag: tutor.isFlagged(s),
          wanted: [tutor.isFlagged(s, ["late_start"]),
                   tutor.isFlagged(s, ["early_end", "no_meeting"]),
                   tutor.isFlagged(s, [])],
        }}));
        """)
        self.assertEqual(res["words"], "LATE 7m · 2+ 40%")
        self.assertEqual(res["each"], ["NO MEETING", "LATE 7m", "EARLY 9m",
                                       "2+ 40%", "2+ 0%", "2+ 5m", "LATE",
                                       "NEW_THING"])
        self.assertEqual(res["texts"], [
            "Started 7 min late", "2+ people together 12 of 30 min (40%)"])
        self.assertEqual(res["noText"], ["Ended early"])
        self.assertEqual(res["bare"], ["", [], False])
        self.assertEqual(res["malformed"], [{"code": "late_start"}])
        self.assertEqual(res["notAList"], [])
        self.assertTrue(res["anyFlag"])
        self.assertEqual(res["wanted"], [True, False, True])

    def test_checked_states_and_no_flags_wording(self):
        res = _eval_js(f"""
        const bare = {_js(_session())};
        console.log(JSON.stringify({{
          checked: tutor.TUTORING_STATES.filter(st => tutor.isChecked({{state: st}})),
          none: tutor.noFlagsText({_js(CLEAN)}),
          unknown: tutor.noFlagsText({_js(UNKNOWN)}),
          scheduled: tutor.noFlagsText({{state: "scheduled"}}),
          waiting: tutor.noFlagsText({{state: "waiting"}}),
          oldServer: tutor.noFlagsText(bare),
          nothing: tutor.noFlagsText(null),
        }}));
        """)
        self.assertEqual(res["checked"], ["live", "completed", "late_start",
                                          "not_started"])
        self.assertEqual(res["none"], "none")
        self.assertEqual(res["unknown"], "no Zoom data")
        self.assertEqual(res["scheduled"], "not checked yet")
        self.assertEqual(res["waiting"], "not checked yet")
        self.assertEqual(res["oldServer"], "not reported by this server")
        self.assertEqual(res["nothing"], "—")

    def test_end_and_together_text(self):
        res = _eval_js(f"""
        console.log(JSON.stringify({{
          early: tutor.endDeltaText({_js(EARLY_END)}),
          withinGrace: tutor.endDeltaText({{end_early_min: 3, variances: []}}),
          over: tutor.endDeltaText({{end_early_min: -6, variances: []}}),
          onTime: tutor.endDeltaText({_js(CLEAN)}),
          unknownEnd: tutor.endDeltaText({_js(NO_MEETING)}),
          absent: tutor.endDeltaText({_js(_session())}),
          together: tutor.togetherText({_js(LATE_AND_SHORT)}),
          full: tutor.togetherText({_js(CLEAN)}),
          noScheduled: tutor.togetherText({{together_min: 4, together_pct: null}}),
          togetherUnknown: tutor.togetherText({_js(NO_MEETING)}),
          togetherAbsent: tutor.togetherText({_js(_session())}),
        }}));
        """)
        self.assertEqual(res["early"], "9 min early")
        self.assertEqual(res["withinGrace"], "on time (−3 min)")
        self.assertEqual(res["over"], "ran 6 min over")
        self.assertEqual(res["onTime"], "on time")
        self.assertEqual(res["unknownEnd"], "—")
        self.assertEqual(res["absent"], "—")
        self.assertEqual(res["together"], "12 of 30 min (40%)")
        self.assertEqual(res["full"], "30 of 30 min (100%)")
        self.assertEqual(res["noScheduled"], "4 min")
        self.assertEqual(res["togetherUnknown"], "—")
        self.assertEqual(res["togetherAbsent"], "—")

    def test_threshold_text(self):
        res = _eval_js("""
        console.log(JSON.stringify([
          tutor.thresholdText({late_start_grace_min: 5, early_end_grace_min: 5,
                               min_together_pct: 75}),
          tutor.thresholdText({late_start_grace_min: 0, early_end_grace_min: 10,
                               min_together_pct: 0}),
          tutor.thresholdText({late_start_grace_min: 5}),
          tutor.thresholdText(null),
        ]));
        """)
        self.assertEqual(res, [
            "late > 5 min · early > 5 min · together < 75%",
            "late > 0 min · early > 10 min · time-together check off",
            "late > 5 min", ""])

    def test_summary_and_coverage(self):
        upcoming = _session(id=20, state="scheduled", variances=[])
        res = _eval_js(f"""
        const week = {_js(CONTRACT_WEEK)};
        const allUnknown = {_js([UNKNOWN, dict(UNKNOWN, id=12)])};
        const oldServer = {_js([_session(), _session(id=2, state="unknown")])};
        const clean = {_js([CLEAN, upcoming])};
        const future = {_js([upcoming])};
        const s = tutor.varianceSummary(week);
        console.log(JSON.stringify({{
          s, text: tutor.coverageText(s),
          unknown: tutor.coverageText(tutor.varianceSummary(allUnknown)),
          unknownSummary: tutor.varianceSummary(allUnknown),
          oldServer: tutor.coverageText(tutor.varianceSummary(oldServer)),
          oldServerSummary: tutor.varianceSummary(oldServer),
          clean: tutor.coverageText(tutor.varianceSummary(clean)),
          future: tutor.coverageText(tutor.varianceSummary(future)),
          empty: tutor.coverageText(tutor.varianceSummary([])),
          nothing: tutor.coverageText(null),
        }}));
        """)
        s = res["s"]
        self.assertEqual(s["counts"], {"no_meeting": 1, "late_start": 1,
                                       "early_end": 1, "short_together": 1})
        self.assertEqual((s["total"], s["checked"], s["flagged"],
                          s["noData"], s["upcoming"], s["reported"]),
                         (5, 4, 3, 1, 0, True))
        self.assertEqual(res["text"], "Checked 4 of 5 sessions — 1 with no "
                                      "Zoom data. 3 sessions flagged.")
        # Nothing checked: say so, and never "no variances".
        self.assertTrue(res["unknown"].startswith("No Zoom data yet"))
        self.assertIn("not the same as no variances", res["unknown"])
        self.assertEqual(res["unknownSummary"]["checked"], 0)
        # A server without #454's backend: checked sessions, no verdicts.
        self.assertFalse(res["oldServerSummary"]["reported"])
        self.assertEqual(res["oldServerSummary"]["flagged"], 0)
        self.assertIn("does not report variances", res["oldServer"])
        self.assertNotIn("No variances", res["oldServer"])
        self.assertEqual(res["clean"], "Checked 1 of 2 sessions — 1 not "
                                       "started yet. No variances in the 1 "
                                       "checked session.")
        self.assertTrue(res["future"].startswith("Nothing to check yet"))
        self.assertEqual(res["empty"],
                         "No tutoring sessions imported for this week.")
        self.assertEqual(res["nothing"], res["empty"])

    def test_the_payload_says_whether_variances_are_reported(self):
        """The list payload carries the server's `variances` codes beside
        `states` (#454); that is the signal, even in an empty week."""
        codes = ["no_meeting", "late_start", "early_end", "short_together"]
        res = _eval_js(f"""
        console.log(JSON.stringify({{
          emptyWeek: tutor.varianceSummary([], {_js(codes)}).reported,
          emptyOld: tutor.varianceSummary([]).reported,
          oldServer: tutor.varianceSummary({_js([_session()])}, undefined).reported,
          newServer: tutor.varianceSummary({_js([_session()])}, {_js(codes)}).reported,
        }}));
        """)
        self.assertEqual(res, {"emptyWeek": True, "emptyOld": False,
                               "oldServer": False, "newServer": True})

    def test_the_server_wording_is_shown_as_sent(self):
        """The server owns the sentences: "No meeting yet" while the window
        is open, "Never two people..." at zero, and an end at or past the
        scheduled end is never "early" (#455)."""
        provisional = _session(state="not_started", final=False, variances=[
            {"code": "no_meeting", "label": "No meeting", "minutes": None,
             "text": "No meeting yet"}])
        never = _session(state="completed", together_sec=0, together_min=0,
                         together_pct=0, scheduled_min=30, end_early_min=-2,
                         variances=[{"code": "short_together",
                                     "label": "Limited time together",
                                     "minutes": 0, "pct": 0,
                                     "text": "Never two people in the "
                                             "meeting at once"}])
        # Seen gone mid-session: early_end while the window is still open.
        gone = _session(state="completed", final=False, end_early_min=12,
                        variances=[{"code": "early_end",
                                    "label": "Ended early", "minutes": 12,
                                    "text": "Ended 12 min early"}])
        res = _eval_js(f"""
        const p = {_js(provisional)}, n = {_js(never)}, g = {_js(gone)};
        console.log(JSON.stringify({{
          provisional: [tutor.flagWords(p), tutor.varianceTexts(p)],
          never: [tutor.flagWords(n), tutor.varianceTexts(n),
                  tutor.togetherText(n), tutor.endDeltaText(n)],
          gone: [tutor.flagWords(g), tutor.endDeltaText(g)],
          ranToEnd: tutor.endDeltaText({{end_early_min: 0, variances: []}}),
        }}));
        """)
        self.assertEqual(res["provisional"], ["NO MEETING", ["No meeting yet"]])
        self.assertEqual(res["never"], [
            "2+ 0%", ["Never two people in the meeting at once"],
            "0 of 30 min (0%)", "ran 2 min over"])
        self.assertEqual(res["gone"], ["EARLY 12m", "12 min early"])
        self.assertEqual(res["ranToEnd"], "on time")

    def test_flagged_sessions_filter_and_order(self):
        res = _eval_js(f"""
        const week = {_js(CONTRACT_WEEK)};
        const ids = l => l.map(s => s.id);
        console.log(JSON.stringify({{
          any: ids(tutor.flaggedSessions(week)),
          anyEmpty: ids(tutor.flaggedSessions(week, [])),
          late: ids(tutor.flaggedSessions(week, ["late_start"])),
          either: ids(tutor.flaggedSessions(week, ["no_meeting", "early_end"])),
          none: ids(tutor.flaggedSessions(week, ["short_together", "x"])),
          bare: ids(tutor.flaggedSessions({_js([_session()])})),
          flaggedCount: tcal.flaggedCount(week),
        }}));
        """)
        # Schedule order: Tue 16:00, Wed 15:00, Wed 16:00.
        self.assertEqual(res["any"], [8, 7, 9])
        self.assertEqual(res["anyEmpty"], [8, 7, 9])
        self.assertEqual(res["late"], [7])
        self.assertEqual(res["either"], [8, 9])
        self.assertEqual(res["none"], [7])
        self.assertEqual(res["bare"], [])
        self.assertEqual(res["flaggedCount"], 3)

    def test_the_by_tutor_rollup(self):
        res = _eval_js(f"""
        console.log(JSON.stringify(tutor.tutorRollup({_js(CONTRACT_WEEK)})));
        """)
        by = {r["name"]: r for r in res}
        # Most-flagged first, then by name; no tutor last among equals.
        self.assertEqual([r["name"] for r in res],
                         ["A. Tutor", "B. Tutor", "C. Tutor",
                          "No tutor named"])
        a = by["A. Tutor"]
        # Two sessions under one email in two cases are one tutor.
        self.assertEqual(a["key"], "e:atutor@example.org")
        self.assertEqual((a["sessions"], a["checked"], a["flagged"]),
                         (2, 2, 2))
        self.assertEqual(a["counts"], {"no_meeting": 1, "late_start": 1,
                                       "early_end": 0, "short_together": 1})
        self.assertEqual(a["first"], {"id": 7, "date": "2026-10-14"})
        b = by["B. Tutor"]
        self.assertEqual((b["checked"], b["flagged"], b["email"]),
                         (1, 1, "btutor@example.org"))
        c = by["C. Tutor"]
        self.assertEqual((c["key"], c["checked"], c["flagged"]),
                         ("n:C. Tutor", 1, 0))
        # Nothing flagged: a click lands on their first session.
        self.assertEqual(c["first"], {"id": 10, "date": "2026-10-12"})
        nobody = by["No tutor named"]
        self.assertEqual((nobody["key"], nobody["checked"]), ("", 0))

    def test_the_rollup_without_the_backend(self):
        res = _eval_js(f"""
        console.log(JSON.stringify(tutor.tutorRollup({_js([
            _session(id=1, date="2026-10-13"),
            _session(id=2, tutor_name="", date="2026-10-12")])})));
        """)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["name"], "A. Tutor")
        self.assertEqual((res[0]["sessions"], res[0]["checked"],
                          res[0]["flagged"]), (2, 2, 0))
        self.assertEqual(res[0]["first"], {"id": 2, "date": "2026-10-12"})


class TutoringTemplateTest(unittest.TestCase):
    """Wiring a Node run cannot see."""

    def _script(self):
        """The template's script and the page module it starts."""
        content = (ROOT / "sentinel" / "templates" / "tutoring.html").read_text(
            encoding="utf-8")
        page = (ROOT / "sentinel" / "static" / "js" / "pages" / "tutoring.js").read_text(
            encoding="utf-8")
        return content[content.index('<script type="module">'):] + page

    def test_the_page_only_calls_the_tutoring_api(self):
        """#446: the tutoring-only role reaches nothing outside the
        tutoring blueprint, so the page must not ask for anything else
        (#453: no /api/schedule/*)."""
        script = self._script()
        urls = re.findall(r'authFetch\(\s*["`]([^"`]+)', script)
        self.assertTrue(urls)
        for url in urls:
            self.assertTrue(url.startswith("/api/tutoring/"), url)
        self.assertNotIn("/api/schedule", script)

    def test_session_text_never_goes_through_innerHTML(self):
        self.assertNotIn("innerHTML", self._script())

    def test_one_request_per_calendar_load(self):
        """The calendar asks for the week and filters Day/Tutors itself;
        the old per-day request is gone."""
        script = self._script()
        self.assertIn(
            '"/api/tutoring/sessions" + (cal.date ? "?week=" + cal.date : "")',
            script)
        self.assertNotIn("sessions?date=", script)


if __name__ == "__main__":
    unittest.main()
