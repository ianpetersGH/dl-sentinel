"""Tests for static ES modules integrity and template script references."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TEMPLATES = ["board.html", "configs.html", "dashboard.html", "reports.html",
             "schedule.html", "tutoring.html"]


STATIC = ROOT / "sentinel" / "static"
IMPORT = re.compile(r'^import\s*\{([^}]*)\}\s*from\s*"([^"]+)"', re.M)


def _template(template_name):
    return (ROOT / "sentinel" / "templates" / template_name).read_text(
        encoding="utf-8")


def _resolve(spec, importer):
    """The file an import names: `/static/...` from a template, or a path
    relative to the importing module."""
    if spec.startswith("/static/"):
        return STATIC / spec[len("/static/"):]
    return (importer.parent / spec).resolve()


def page_sources(template_name):
    """[(label, path or None, source)] for every script a page runs that is
    its own: the inline module script, and each page module under
    `static/js/pages/` reached from a `<script src>` or an import. The
    shared modules (`api.js`, `dates.js`, …) are not the page's."""
    content = _template(template_name)
    out, seen, todo = [], set(), []
    for m in re.finditer(r'<script type="module"( src="([^"]+)")?>(.*?)</script>',
                         content, re.S):
        if m.group(2):
            todo.append(_resolve(m.group(2), None))
        elif m.group(3).strip():
            out.append((template_name, None, m.group(3)))
            todo += [_resolve(spec, None) for _, spec in IMPORT.findall(m.group(3))]
    pages = (STATIC / "js" / "pages").resolve()
    while todo:
        path = todo.pop(0).resolve()
        if path in seen or pages not in path.parents:
            continue
        seen.add(path)
        src = path.read_text(encoding="utf-8")
        out.append((str(path.relative_to(STATIC)), path, src))
        todo += [_resolve(spec, path) for _, spec in IMPORT.findall(src)]
    return out


def module_script(template_name):
    """Everything the page's own scripts say, as one text, for the checks
    that look for what the page does rather than where it is written."""
    return "\n".join(src for _, _, src in page_sources(template_name))


def page_markup(template_name):
    """The page's markup: its template, without scripts, and the base
    template it extends."""
    content = re.sub(r"<script.*?</script>", "", _template(template_name),
                     flags=re.S)
    if content.startswith('{% extends "base.html" %}'):
        content += _template("base.html")
    return content


def imported_names(script):
    names = set()
    for imp in re.finditer(r'^import\s*\{([^}]*)\}', script, re.M):
        for name in imp.group(1).split(","):
            name = name.strip().split(" as ")[-1].strip()
            if name:
                names.add(name)
    return names


def toplevel_declarations(script):
    """Names declared at module top level (column 0 — the modules are not
    indented at top level, so column is scope here)."""
    return {m.group(1) for m in re.finditer(
        r'^(?:export\s+)?(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z_$][\w$]*)',
        script, re.M)}


def exported_names(path):
    return toplevel_declarations("\n".join(
        line for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("export ")))

class StaticJSTests(unittest.TestCase):
    def test_static_js_directory_and_files(self):
        js_dir = ROOT / "sentinel" / "static" / "js"
        self.assertTrue(js_dir.is_dir(), f"Directory missing: {js_dir}")
        expected = ["alerts.js", "api.js", "board.js", "calendar.js", "dashboard.js", "dates.js", "dom.js", "gate.js", "nav.js", "schedule.js", "tutoring.js", "tutoring_calendar.js"]
        for name in expected:
            f = js_dir / name
            self.assertTrue(f.is_file(), f"Static JS file missing: {f}")
            content = f.read_text(encoding="utf-8")
            self.assertGreater(len(content.strip()), 0, f"File empty: {name}")

    def test_templates_reference_static_js(self):
        tmpl_dir = ROOT / "sentinel" / "templates"
        templates = TEMPLATES
        for t in templates:
            content = (tmpl_dir / t).read_text(encoding="utf-8")
            self.assertIn('<script type="module"', content, f"{t} missing <script type=\"module\"> tag")
            self.assertIn('/static/js/', content, f"{t} missing /static/js/ module reference")

    def test_es_module_exports(self):
        js_dir = ROOT / "sentinel" / "static" / "js"
        dates_content = (js_dir / "dates.js").read_text(encoding="utf-8")
        self.assertIn("export function fmtDate", dates_content)
        self.assertIn("export function mondayOf", dates_content)

        api_content = (js_dir / "api.js").read_text(encoding="utf-8")
        self.assertIn("export class FreshnessTracker", api_content)
        self.assertIn("export function csrfToken", api_content)
        self.assertIn("export async function authFetch", api_content)
        self.assertNotIn("sentinelToken", api_content)

    def test_no_import_shadowed_by_toplevel_declaration(self):
        """An imported name redeclared at module top level is a SyntaxError
        that kills the whole module script before it runs a line — the page
        loads, renders its static shell, and then sits on "loading…" forever.

        The ES-module split (#65/#89) extracted functions into static modules
        and added the imports, but left the original inline declarations in
        three of the four templates, so /, /schedule and /reports all shipped
        with dead scripts. The Python-side JS tests exercise the .js files,
        not the templates, which is exactly the gap this test closes.
        """
        for t in TEMPLATES:
            sources = page_sources(t)
            self.assertTrue(sources, f"{t} has no module script")
            for label, _, script in sources:
                clashes = imported_names(script) & toplevel_declarations(script)
                self.assertFalse(
                    clashes,
                    f"{label}: imported name(s) redeclared at top level "
                    f"(module-killing SyntaxError): {sorted(clashes)}")

    def test_every_element_the_scripts_reach_for_is_in_the_markup(self):
        """`getElementById("typo")` is null, and the next line reading a
        property off it throws — killing the rest of the page's script,
        which is the same class of silent breakage the two tests above
        exist for. The external-rooms panel and the destination toggle
        (#291) add a dozen new ids and every one of them is wired up by
        hand, so the wiring is checked against the markup it names.
        """
        for t in TEMPLATES:
            present = set(re.findall(r'\sid="([^"]+)"', page_markup(t)))
            wanted = set(re.findall(r'getElementById\("([^"]+)"\)',
                                    module_script(t)))
            self.assertFalse(
                wanted - present,
                f"{t}: script reaches for element(s) the markup does not "
                f"define: {sorted(wanted - present)}")

    def test_the_tab_bar_script_finds_its_elements_in_the_base_template(self):
        """nav.js runs on every page from base.html, so the ids it reaches
        for must be in base.html itself, not in any one page."""
        base = re.sub(r"<script.*?</script>", "", _template("base.html"),
                      flags=re.S)
        present = set(re.findall(r'\sid="([^"]+)"', base))
        nav = (STATIC / "js" / "nav.js").read_text(encoding="utf-8")
        wanted = set(re.findall(r'getElementById\("([^"]+)"\)', nav))
        self.assertTrue(wanted)
        self.assertFalse(wanted - present,
                         f"nav.js reaches for {sorted(wanted - present)}")

    def test_schedule_series_form_sends_exactly_one_destination(self):
        """A class points at a VMR alias **or** a registered external room,
        never both and never neither — the exclusive-or POST
        /api/schedule/series enforces (#291, spec §7).

        This form sent `vmr_alias` unconditionally, from a literal in the
        payload object, which once the API landed meant an ordinary edit of
        an external class converted it back to a plain VMR class or was
        refused outright. Both destinations are now set conditionally, so
        neither may reappear in that literal.

        The destination itself is now chosen by `destinationPayload`, which
        is tested properly under Node; what a regex can still usefully pin
        is that no destination is reintroduced into the always-sent literal
        beside it, which is where the bug lived.
        """
        script = module_script("schedule.html")
        payload = re.search(r'const payload = \{(.*?)\n  \};', script, re.S)
        self.assertIsNotNone(payload, "series payload literal not found")
        for field in ("vmr_alias", "external_destination_id", "external_mode"):
            self.assertNotIn(field, payload.group(1))
        # The one place the fields are merged in, from the tested function.
        self.assertIn("Object.assign(payload, destination.fields)", script)

    def test_the_destination_toggle_decides_nothing_in_the_template(self):
        """The exclusive-or is the reason this form exists, so it lives in
        `schedule.js` where Node can run it — not inline, where the only
        possible test is a regex like this one.

        What is pinned here is that the template *delegates*: it may read
        controls and set styles, but the three decisions (which kind this
        row is, which half is shown and required, which destination is
        sent) come from the module. An inline reimplementation of any of
        them would pass every other test in this suite.
        """
        script = module_script("schedule.html")
        for name in ("destinationFormState", "destinationPanels",
                     "destinationPayload"):
            self.assertIn(f"{name}(", script,
                          f"the series form no longer calls {name}")
        # The old inline branch, and the shape of any replacement for it.
        self.assertNotIn('document.getElementById("s-ext-bridged").checked ?',
                         script)
        self.assertNotIn('.value === "external"', script)

    def test_only_one_writer_sets_the_destination_fields_required(self):
        """`required` on a hidden field makes Save do nothing, silently.

        `paintVmrPicker` runs on every VMR-list reload — including while
        the form is showing an external class — so if it decided
        requirements, saving a VMR in the panel above would quietly break
        the class form. Exactly one place assigns these, and it derives
        them from the destination kind.
        """
        script = module_script("schedule.html")
        writers = re.findall(r'getElementById\("(s-vmr|s-ext-pick)"\)\.required',
                             script)
        self.assertEqual(len(writers), 2, f"expected one writer each: {writers}")
        # Both inside applyDestKind, which is the function that knows the kind.
        body = re.search(r'function applyDestKind\(\) \{(.*?)\n\}', script, re.S)
        self.assertIsNotNone(body, "applyDestKind not found")
        self.assertEqual(
            len(re.findall(r'\.required', body.group(1))), 2,
            "the required flags moved out of applyDestKind")
        self.assertIn("applyDestKind();",
                      re.search(r'async function reloadVmrs\(\)(.*?)\n\}',
                                script, re.S).group(1),
                      "a VMR-list reload must re-derive the form's panels")

    def test_schedule_external_room_panel_is_add_and_delete_only(self):
        """There is deliberately no edit endpoint for a registered room
        (#291, spec §7): repointing one would change what next Tuesday's
        class dials with nothing on that class changing, so a moved meeting
        is a new row and the old one is deleted. A client-side edit — or a
        delete-and-recreate wearing one — would put that back.
        """
        script = module_script("schedule.html")
        self.assertIn('authFetch("/api/external-destinations/parse"', script)
        self.assertIn('authFetch("/api/external-destinations"', script)
        self.assertIn('authFetch("/api/external-destinations/" + room.id', script)
        self.assertNotIn("editExternalRoom", script)

    def test_every_imported_name_is_exported_by_a_static_module(self):
        """A template or page module importing a name the module it names
        does not export is the same class of module-killing load error, one
        typo away."""
        for t in TEMPLATES:
            for label, path, script in page_sources(t):
                for names, spec in IMPORT.findall(script):
                    target = _resolve(spec, path)
                    self.assertTrue(target.is_file(), f"{label}: {spec} not found")
                    missing = imported_names(f"import {{{names}}}") - exported_names(target)
                    self.assertFalse(
                        missing,
                        f"{label} imports name(s) {spec} does not export: "
                        f"{sorted(missing)}")

    def test_day_view_scales_without_max_content_overflow(self):
        """Day view columns must scale down rather than growing grid min-width
        to max-content and falling back to horizontal scroll (#327)."""
        # The calendar's grid rules are shared through the stylesheet.
        content = (ROOT / "sentinel" / "templates" / "schedule.html").read_text(
            encoding="utf-8") + (ROOT / "sentinel" / "static" / "css" / "sentinel.css").read_text(
            encoding="utf-8")
        self.assertIn(".cal-grid { display: grid; grid-template-rows: 96px auto; min-width: 100%; }", content)
        self.assertNotIn("min-width: max-content", content)

        script = module_script("schedule.html")
        self.assertIn("minmax(100px, 1fr)", script)
        self.assertNotIn("repeat(${list.length}, minmax(190px, 1fr))", script)
        self.assertIn("b.title = tipParts.join", script)

    def test_every_destructive_request_is_gated_inside_its_action(self):
        """#365: a request that deletes, drops, ends, restores or resumes
        must sit in a function that asks first. The gate lives in the
        action, not at the button, so a second caller cannot ship ungated —
        and a new request to one of these endpoints lands here too."""
        js = ROOT / "sentinel" / "static" / "js"

        sources = {
            "schedule.html": module_script("schedule.html"),
            "dashboard.html": module_script("dashboard.html"),
            "board.js": (js / "board.js").read_text(encoding="utf-8"),
            "tutoring.html": module_script("tutoring.html"),
        }
        destructive = {
            "schedule.html": [
                r'"/api/schedule/series/" \+ s\.id',           # delete series
                r'authFetch\("/api/schedule/series", \{',       # save (may resume)
                r'/pause`',                                     # pause/resume
                r'authFetch\("/api/schedule/exceptions", \{',   # add no-school day
                r'"/api/schedule/exceptions/" \+',              # remove one
                r'/cancel`',                                    # cancel/restore
                r'/end`',                                       # end class
                r'"/api/vmrs/" \+',                             # retire VMR
                r'"/api/external-destinations/" \+',            # delete ext room
                r'"/api/schedule/import/commit"',
                r'"/api/schedule/import/junction/commit"',
            ],
            "dashboard.html": [
                r'"/disconnect"',                               # whole session
                r'authFetch\("/api/connect"',                   # into a busy room
                r'"/monitor"',                                  # pause monitoring
            ],
            "board.js": [r'/disconnect`', r'/redial`', r'/dialout`', r'/end`'],
            # The Tutoring tab (#375): removing a week, and the commit that
            # replaces whole weeks.
            "tutoring.html": [r'"/api/tutoring/weeks/" \+',
                              r'"/api/tutoring/import/commit"'],
        }
        fn_start = re.compile(
            r'(?:^|\s)(?:async\s+)?function\s+\w+\s*\(|\.onsubmit\s*=', re.M)
        gate = re.compile(r'confirmAction\(|confirm\(|prompt\(|\bask\(')
        for name, patterns in destructive.items():
            src = sources[name]
            for pat in patterns:
                hits = list(re.finditer(pat, src))
                self.assertTrue(hits, f"{name}: {pat} no longer matches — "
                                      "update this inventory")
                for m in hits:
                    starts = [s.start() for s in fn_start.finditer(src, 0, m.start())]
                    self.assertTrue(starts, f"{name}: {pat} outside a function")
                    body = src[starts[-1]:m.start()]
                    self.assertRegex(
                        body, gate,
                        f"{name}: request {pat!r} is not gated inside its "
                        f"action (#365)")

    def test_hints_never_pull_up_outside_a_grid(self):
        """#360: a negative top margin on .hint is only safe where a grid
        gap absorbs it; anywhere else it lands on the control above."""
        content = (ROOT / "sentinel" / "templates" / "schedule.html").read_text(
            encoding="utf-8")
        base = re.search(r'^\s*\.hint \{([^}]*)\}', content, re.M).group(1)
        self.assertNotRegex(base, r'margin-top:\s*-')
        for wrapper in ("s-dest-vmr", "s-dest-external", "s-layout-wrap", "x-parts"):
            self.assertRegex(content, rf'<div id="{wrapper}" class="field-group"')
