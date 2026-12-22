"""Pexip smoke check (2.17.0): can this Management Node still do everything
DL Sentinel asks of it?

Run before and after a Pexip upgrade. The read-only pass checks the node's
versions, the published schema of every resource Sentinel reads or writes
(against the committed 30.1 baseline and against what the code sends),
forced multi-page listings, the managed VMRs, registrations, the configured
system location, routing rules and history. It writes nothing.

`write=True` adds a temporary VMR: create (the id must come back), find it by
alias, set and clear a PIN, delete it, and confirm it is gone. With
`dial_destination` it also dials that endpoint into the temporary VMR and
hangs up, which proves the dial command end to end. The dial rings a real
endpoint, so the destination is always the operator's choice.

Every check is one row: pass, warn, fail or skip. The verdict is the worst
row. `schema_snapshot` is the live node's schemas in the baseline's form,
for committing a new baseline once an upgrade is accepted.
"""

import secrets
import time
from datetime import datetime

from .pexip import (CONFERENCE_CONFIG_PATH, PexipError, PexipUnreachable,
                    dial_body, find_participant_by_identity)
from .pexip_schema_baseline import PEXIP_VERSION as BASELINE_VERSION
from .pexip_schema_baseline import SCHEMAS as BASELINE

PASS, WARN, FAIL, SKIP = "pass", "warn", "fail", "skip"
_RANK = {PASS: 0, SKIP: 0, WARN: 1, FAIL: 2}

# Fields whose loss changes what Sentinel does. Most are read silently (a
# missing connect_time would leave every Pexip leg unverified), which is why
# they are checked by name rather than trusted to fail loudly.
RELIED_FIELDS = {
    "status/v1/participant": ("id", "connect_time", "conference",
                              "source_alias", "destination_alias",
                              "participant_alias", "remote_address",
                              "display_name"),
    "status/v1/conference": ("id", "name"),
    "status/v1/registration_alias": ("alias", "node"),
    "status/v1/management_vm": ("name", "version"),
    "status/v1/worker_vm": ("name", "version"),
    "configuration/v1/conference": ("id", "name", "aliases", "pin", "tag",
                                    "host_view", "guest_view",
                                    "service_type"),
    "configuration/v1/worker_vm": ("address",),
    "configuration/v1/system_location": ("id", "name"),
    "configuration/v1/gateway_routing_rule": ("priority", "name", "enable"),
    "configuration/v1/sip_proxy": ("name", "address"),
    "configuration/v1/device": ("alias",),
    "history/v1/participant": ("start_time", "call_direction"),
    "history/v1/conference": ("start_time",),
    "command/v1/participant/disconnect": ("participant_id",),
    "command/v1/conference/disconnect": ("conference_id",),
}

# Filters Sentinel sends. Tastypie refuses a filter a resource does not
# declare (HTTP 400), so a dropped one breaks the call, not just the result.
FILTERS = {
    "status/v1/participant": ("conference",),
    "status/v1/conference": ("name",),
    "configuration/v1/conference": ("name",),
}

# Conference fields Sentinel creates with, and how it clears them.
CONFERENCE_CREATE_FIELDS = ("name", "service_type", "aliases", "pin",
                            "host_view", "guest_view", "tag")
CLEARED_WITH_BLANK = ("pin", "tag")         # sent as ""
CLEARED_WITH_NULL = ("host_view", "guest_view")   # sent as null

# Attributes compared against the baseline.
_ATTRS = ("type", "nullable", "blank", "default", "valid_choices")

SMOKE_TAG = "dl-sentinel-smoke"   # never VMR_TAG or "dl-sentinel:<id>"
DIAL_CONNECT_WAIT_SEC = 30
DIAL_POLL_SEC = 2


def _bare_alias(value):
    """A SIP URI or alias lowercased without scheme, port or parameters."""
    text = str(value or "").strip().lower()
    for scheme in ("sip:", "sips:"):
        if text.startswith(scheme):
            text = text[len(scheme):]
    return text.split(";", 1)[0]


def compact_schema(schema):
    """A published schema in the baseline's form."""
    fields = {}
    for name, f in sorted(((schema or {}).get("fields") or {}).items()):
        if not isinstance(f, dict):
            continue
        entry = {"type": f.get("type"), "nullable": f.get("nullable"),
                 "blank": f.get("blank")}
        if "default" in f and f.get("default") != "No default provided.":
            # A datetime default is the time of the read (creation_time):
            # kept as "now", so it still counts as a default but does not
            # differ on every run.
            entry["default"] = ("now" if f.get("type") == "datetime"
                                and f.get("default") else f.get("default"))
        if f.get("valid_choices"):
            entry["valid_choices"] = list(f["valid_choices"])
        if f.get("readonly"):
            entry["readonly"] = True
        fields[name] = entry
    return {"fields": fields,
            "filtering": sorted(((schema or {}).get("filtering") or {}))}


def required_fields(compact):
    """Writable fields a request must carry: not nullable, not blank, no
    default. `streaming` is non-nullable but defaults to False, so it is not
    one of these on 30.1; a release that drops the default makes it one."""
    out = []
    for name, f in compact["fields"].items():
        if f.get("readonly"):
            continue
        if (f.get("nullable") is False and f.get("blank") is False
                and f.get("default") in (None, "")):
            out.append(name)
    return sorted(out)


def diff_schema(old, new):
    """{"removed": [...], "added": [...], "changed": {field: {attr: [old,
    new]}}, "filters_removed": [...], "filters_added": [...]}."""
    of, nf = old.get("fields", {}), new.get("fields", {})
    changed = {}
    for name in sorted(set(of) & set(nf)):
        delta = {a: [of[name].get(a), nf[name].get(a)] for a in _ATTRS
                 if of[name].get(a) != nf[name].get(a)}
        if delta:
            changed[name] = delta
    ofl, nfl = set(old.get("filtering", ())), set(new.get("filtering", ()))
    return {"removed": sorted(set(of) - set(nf)),
            "added": sorted(set(nf) - set(of)),
            "changed": changed,
            "filters_removed": sorted(ofl - nfl),
            "filters_added": sorted(nfl - ofl)}


class SmokeCheck:
    def __init__(self, client, config, db=None, sleep_fn=time.sleep,
                 clock=time.monotonic):
        self.client = client
        self.config = config
        self.db = db
        self.sleep = sleep_fn
        self.clock = clock
        self.rows = []
        self.live = {}      # resource -> compact live schema

    # -- bookkeeping ----------------------------------------------------

    def _row(self, name, status, detail, **data):
        row = {"check": name, "status": status, "detail": detail}
        if data:
            row["data"] = data
        self.rows.append(row)
        return row

    def _guard(self, name, fn):
        """Run one check; an unexpected exception is that check's failure,
        never the end of the pass."""
        try:
            fn()
        except Exception as e:
            self._row(name, FAIL, f"{type(e).__name__}: {e}")

    # -- the pass -------------------------------------------------------

    def run(self, write=False, dial_destination=None):
        started = datetime.now().isoformat(timespec="seconds")
        versions = {}
        self._guard("versions", lambda: versions.update(self._versions()))
        stop = self._fatal(self.rows[-1]) if self.rows else None
        if stop:
            # Nothing else can work; say so once instead of a dozen times
            # (each unreachable call costs three timed-out attempts).
            return self._result(started, versions, write, dial_destination,
                                stopped=stop)
        self._guard("schemas", self._schemas)
        self._guard("dial_request", self._dial_request)
        self._guard("conference_writes", self._conference_writes)
        self._guard("filters", self._filters)
        self._guard("conference_listing", self._conference_listing)
        self._guard("participant_listing", self._participant_listing)
        self._guard("managed_vmrs", self._managed_vmrs)
        self._guard("registrations", self._registrations)
        self._guard("system_location", self._system_location)
        self._guard("routing_rules", self._routing_rules)
        self._guard("history", self._history)
        if write:
            self._guard("write_test", lambda: self._write_test(dial_destination))
        else:
            self._row("write_test", SKIP,
                      "Not requested (write=false). Nothing was written.")
        return self._result(started, versions, write, dial_destination)

    def _result(self, started, versions, write, dial_destination,
                stopped=None):
        worst = max((_RANK[r["status"]] for r in self.rows), default=0)
        verdict = {0: PASS, 1: WARN, 2: FAIL}[worst]
        result = {
            "verdict": verdict,
            "started": started,
            "finished": datetime.now().isoformat(timespec="seconds"),
            "pexip_address": self.config.pexip.address,
            "versions": versions,
            "baseline_version": BASELINE_VERSION,
            "write": bool(write),
            "dial_destination": dial_destination or None,
            "counts": {s: sum(1 for r in self.rows if r["status"] == s)
                       for s in (PASS, WARN, FAIL, SKIP)},
            "checks": self.rows,
            "schema_snapshot": self.live,
        }
        if stopped:
            result["stopped"] = stopped
        return result

    @staticmethod
    def _fatal(row):
        """Why the first check's failure ends the pass, or None. A refused
        login or an unreachable node; an HTTP error from one resource (a
        release that moved it) or a list shape the client refuses is not,
        and the other checks still run."""
        if row["status"] != FAIL:
            return None
        detail = row["detail"]
        if "HTTP 401" in detail or "HTTP 403" in detail:
            return "authentication refused"
        # _guard's "<type>: <message>"; only a transport failure is this type.
        if detail.startswith(f"{PexipUnreachable.__name__}: "):
            return "Management Node unreachable"
        return None

    # -- read-only checks -----------------------------------------------

    def _versions(self):
        versions = self.client.node_versions()
        nodes = versions.get("management", []) + versions.get("workers", [])
        found = sorted({str(n.get("version")) for n in nodes
                        if n.get("version")})
        if not nodes:
            self._row("versions", FAIL, "The status API listed no nodes.",
                      **versions)
        elif len(found) > 1:
            self._row("versions", WARN,
                      f"Nodes report different versions: {', '.join(found)}. "
                      f"An upgrade is still rolling out to some nodes.",
                      **versions)
        else:
            self._row("versions", PASS,
                      f"{len(nodes)} node(s) on {found[0] if found else '?'} "
                      f"(baseline {BASELINE_VERSION}).", **versions)
        return versions

    def _schemas(self):
        problems, notes, diffs = [], [], {}
        for resource in sorted(BASELINE):
            try:
                live = compact_schema(self.client.get_schema(resource))
            except Exception as e:
                problems.append(f"{resource}: schema unreadable ({e})")
                continue
            self.live[resource] = live
            missing = [f for f in RELIED_FIELDS.get(resource, ())
                       if f not in live["fields"]]
            if missing:
                problems.append(f"{resource}: missing {', '.join(missing)}")
            delta = diff_schema(BASELINE[resource], live)
            if any(delta.values()):
                diffs[resource] = delta
                relied = set(RELIED_FIELDS.get(resource, ()))
                touched = sorted(relied & set(delta["changed"]))
                if touched:
                    notes.append(f"{resource}: relied-on field(s) changed: "
                                 f"{', '.join(touched)}")
        if problems:
            self._row("schemas", FAIL, "; ".join(problems), diffs=diffs)
        elif notes:
            self._row("schemas", WARN, "; ".join(notes) +
                      ". Review `diffs` against what Sentinel sends.",
                      diffs=diffs)
        else:
            changed = sorted(diffs)
            self._row("schemas", PASS,
                      f"All {len(self.live)} resources carry every field "
                      f"Sentinel relies on. "
                      + (f"Differences from {BASELINE_VERSION} outside them: "
                         f"{', '.join(changed)}." if changed else
                         f"Identical to {BASELINE_VERSION} for these resources."),
                      diffs=diffs)

    def _schema(self, resource):
        if resource not in self.live:
            self.live[resource] = compact_schema(
                self.client.get_schema(resource))
        return self.live[resource]

    def _dial_request(self):
        """The body dial_out sends against the dial command's schema."""
        schema = self._schema("command/v1/participant/dial")
        fields = schema["fields"]
        body = dial_body("60000", "room@example.org", role="chair",
                         remote_display_name="x",
                         system_location=self.config.pexip.system_location
                         or "x")
        problems = []
        unknown = sorted(k for k in body if k not in fields)
        if unknown:
            problems.append(f"sent but not in the schema: {', '.join(unknown)}")
        unmet = sorted(f for f in required_fields(schema) if f not in body)
        if unmet:
            problems.append(f"required but never sent: {', '.join(unmet)}")
        for key, values in (("role", ("chair", "guest")),
                            ("routing", ("routing_rule",))):
            choices = (fields.get(key) or {}).get("valid_choices")
            bad = [v for v in values if choices and v not in choices]
            if bad:
                problems.append(f"{key} {', '.join(bad)} not in {choices}")
        streaming = fields.get("streaming")
        if streaming and streaming.get("type") not in (None, "boolean"):
            problems.append(f"streaming is {streaming.get('type')}, not "
                            f"boolean")
        if problems:
            self._row("dial_request", FAIL, "participant/dial: " +
                      "; ".join(problems), sent=sorted(body),
                      required=required_fields(schema))
        else:
            self._row("dial_request", PASS,
                      "The dial body Sentinel sends satisfies the node's "
                      "participant/dial schema (streaming is sent "
                      "explicitly).", sent=sorted(body),
                      required=required_fields(schema))

    def _layouts_in_use(self):
        cfg = self.config.pexip
        used = {v for v in (cfg.default_host_view, cfg.default_guest_view)
                if v}
        if self.db is not None:
            try:
                for row in self.db.schedule.list_vmrs():
                    used.update(v for v in (row.get("host_view"),
                                            row.get("guest_view")) if v)
                for row in self.db.schedule.list_series():
                    if row.get("host_view"):
                        used.add(row["host_view"])
            except Exception:                       # pragma: no cover
                pass
        return sorted(used)

    def _conference_writes(self):
        schema = self._schema("configuration/v1/conference")
        fields = schema["fields"]
        problems = []
        unknown = [f for f in CONFERENCE_CREATE_FIELDS if f not in fields]
        if unknown:
            problems.append(f"written but not in the schema: "
                            f"{', '.join(unknown)}")
        unmet = [f for f in required_fields(schema)
                 if f not in CONFERENCE_CREATE_FIELDS]
        if unmet:
            problems.append(f"required for a create but never sent: "
                            f"{', '.join(unmet)}")
        for f in CLEARED_WITH_BLANK:
            if f in fields and fields[f].get("blank") is False:
                problems.append(f"{f} no longer accepts \"\" (how Sentinel "
                                f"clears it)")
        warnings = [f"{f} is no longer nullable (Sentinel clears it with "
                    f"null)" for f in CLEARED_WITH_NULL
                    if f in fields and fields[f].get("nullable") is False]
        choices = (fields.get("host_view") or {}).get("valid_choices") or []
        layouts = self._layouts_in_use()
        bad = [v for v in layouts if choices and v not in choices]
        if bad:
            problems.append(f"layout(s) in use not offered by the node: "
                            f"{', '.join(bad)}")
        data = {"layouts_in_use": layouts, "layouts_offered": choices}
        if problems:
            self._row("conference_writes", FAIL, "; ".join(problems
                                                           + warnings), **data)
        elif warnings:
            self._row("conference_writes", WARN, "; ".join(warnings), **data)
        else:
            self._row("conference_writes", PASS,
                      "VMR create/edit fields, PIN/tag clearing and the "
                      f"{len(layouts)} layout(s) in use all fit the schema.",
                      **data)

    def _filters(self):
        missing = []
        for resource, keys in FILTERS.items():
            have = set(self._schema(resource)["filtering"])
            missing += [f"{resource}?{k}" for k in keys if k not in have]
        if missing:
            self._row("filters", FAIL,
                      f"Filters Sentinel sends are no longer declared (the "
                      f"node refuses undeclared filters): {', '.join(missing)}")
        else:
            self._row("filters", PASS,
                      "Every filter Sentinel sends is declared.")

    def _conference_listing(self):
        """The same listing two ways: the default page size, and five per
        page so pagination is exercised on this node whatever its size."""
        whole = self.client.get_conferences()
        paged = self.client._list(CONFERENCE_CONFIG_PATH, params={"limit": 5})
        ids_whole = sorted(str(c.get("id")) for c in whole)
        ids_paged = sorted(str(c.get("id")) for c in paged)
        if ids_whole != ids_paged:
            self._row("conference_listing", FAIL,
                      f"Paged listing disagrees: {len(ids_whole)} by default "
                      f"vs {len(ids_paged)} at five per page.")
        else:
            pages = (len(paged) + 4) // 5
            self._row("conference_listing", PASS,
                      f"{len(whole)} conference(s); five-per-page listing "
                      f"matched over {pages} page(s).",
                      conferences=len(whole))

    def _participant_listing(self):
        live = self.client.participants_all(limit=5)
        relied = RELIED_FIELDS["status/v1/participant"]
        absent = sorted({f for p in live for f in relied if f not in p})
        if absent:
            self._row("participant_listing", FAIL,
                      f"Live participant objects lack {', '.join(absent)}.",
                      participants=len(live))
        elif live:
            self._row("participant_listing", PASS,
                      f"{len(live)} live participant(s), each carrying every "
                      f"relied-on field.", participants=len(live))
        else:
            self._row("participant_listing", PASS,
                      "Listing works; no live participants to inspect (field "
                      "presence is covered by the schema check).",
                      participants=0)

    def _managed_vmrs(self):
        if self.db is None:
            self._row("managed_vmrs", SKIP, "No database in this context.")
            return
        rows = [r for r in self.db.schedule.list_vmrs()
                if (r.get("alias") or "").strip()
                and r.get("provision_state") == "created"]
        by_alias = {}
        for conf in self.client.get_conferences():
            for item in conf.get("aliases") or []:
                value = item.get("alias") if isinstance(item, dict) else item
                if value:
                    by_alias[str(value)] = conf
        missing, no_id, wrong_id = [], [], []
        for row in rows:
            alias = row["alias"].strip()
            conf = by_alias.get(alias)
            if conf is None:
                missing.append(alias)
                continue
            stored = row.get("pexip_conference_id")
            if not stored:
                no_id.append(alias)
            elif str(stored) != str(conf.get("id")):
                wrong_id.append(alias)
        data = {"created": len(rows), "missing": missing,
                "without_id": no_id, "id_mismatch": wrong_id}
        if missing:
            self._row("managed_vmrs", FAIL,
                      f"{len(missing)} of {len(rows)} managed VMR(s) are not "
                      f"on the node: {', '.join(missing)}.", **data)
        elif no_id or wrong_id:
            self._row("managed_vmrs", WARN,
                      f"All {len(rows)} managed VMRs are on the node; "
                      f"{len(no_id) + len(wrong_id)} stored id(s) are blank "
                      f"or stale (the next VMR sync rewrites them).", **data)
        else:
            self._row("managed_vmrs", PASS,
                      f"All {len(rows)} managed VMRs are on the node with "
                      f"matching ids.", **data)

    def _registrations(self):
        """How many of Sentinel's rooms are registered on a configured node:
        the set readiness uses. Registrations elsewhere are reported, not
        judged; on 30.1 a third of them name a node address outside
        configuration/v1/worker_vm, which predates any upgrade."""
        live = {a.lower() for a in self.client.live_registered_aliases()}
        every = {str(r.get("alias") or "").strip().lower()
                 for r in self.client.get_registrations()}
        rooms = {_bare_alias(d.sip_uri) for d in self.config.devices
                 if getattr(d, "sip_uri", None)}
        rooms.discard("")
        on_configured = sorted(r for r in rooms
                               if any(_bare_alias(a) == r for a in live))
        elsewhere = sorted(r for r in rooms if r not in on_configured
                           and any(_bare_alias(a) == r for a in every))
        data = {"rooms_with_sip_uri": len(rooms),
                "rooms_registered_on_configured_nodes": len(on_configured),
                "rooms_registered_only_elsewhere": elsewhere,
                "registrations_total": len(every),
                "registrations_on_configured_nodes": len(live)}
        if rooms and not on_configured:
            self._row("registrations", FAIL,
                      f"None of the {len(rooms)} rooms is registered on a "
                      f"configured node ({len(every)} registration(s) in "
                      f"all). Readiness would treat every room as "
                      f"undialable by registration.", **data)
        else:
            self._row("registrations", PASS,
                      f"{len(on_configured)} of {len(rooms)} rooms registered "
                      f"on configured nodes"
                      + (f"; {len(elsewhere)} only on another node address"
                         if elsewhere else "")
                      + ". Compare with the pre-upgrade run.", **data)

    def _system_location(self):
        want = self.config.pexip.system_location
        names = sorted(str(loc.get("name")) for loc
                       in self.client.get_system_locations())
        if not want:
            self._row("system_location", WARN,
                      "pexip.system_location is not configured.",
                      locations=names)
        elif want not in names:
            self._row("system_location", FAIL,
                      f"Configured system_location {want!r} is not on the "
                      f"node; every dial-out would be refused.",
                      locations=names)
        else:
            self._row("system_location", PASS,
                      f"System location {want!r} exists.", locations=names)

    def _routing_rules(self):
        rules = self.client.get_routing_rules()
        outgoing = [r for r in rules
                    if r.get("enable") and r.get("match_outgoing_calls")]
        if not outgoing:
            self._row("routing_rules", WARN,
                      f"No enabled rule matches outgoing calls ({len(rules)} "
                      f"rule(s)); routing_rule dial-outs may have no route.")
        else:
            self._row("routing_rules", PASS,
                      f"{len(outgoing)} enabled outgoing rule(s) of "
                      f"{len(rules)}.")

    def _history(self):
        rows = self.client.participant_history(limit=5)
        self._row("history", PASS,
                  f"Participant history readable ({len(rows)} recent row(s)).")

    # -- write test -----------------------------------------------------

    def _write_test(self, dial_destination):
        token = secrets.token_hex(4)
        alias = f"dl-sentinel-smoke-{token}"
        name = f"DL Sentinel smoke check {token}"
        conf_id = None
        deleted = False
        steps = []
        try:
            payload = self.client.create_conference(name, [alias],
                                                    tag=SMOKE_TAG)
            conf_id = (payload or {}).get("id")
            found = self.client.conference_for_alias(alias)
            if found is None:
                raise PexipError(f"created {alias!r} but cannot list it")
            if conf_id is None:
                conf_id = found.get("id")
                steps.append("create: no id came back (VMR-id fix not "
                             "effective on this node)")
                status = FAIL
            elif str(conf_id) != str(found.get("id")):
                steps.append(f"create: returned id {conf_id} but the listing "
                             f"says {found.get('id')}")
                status = FAIL
            else:
                steps.append(f"create: id {conf_id} returned and listed")
                status = PASS

            self.client.update_conference(conf_id, pin="4826")
            self.client.update_conference(conf_id, pin=None)
            after = self.client.conference_for_alias(alias) or {}
            if after.get("pin"):
                steps.append("PIN: set, but clearing it did not take")
                status = FAIL
            else:
                steps.append("PIN: set and cleared")

            if dial_destination:
                dial_status, note = self._dial_test(alias, dial_destination)
                steps.append(note)
                status = max(status, dial_status, key=_RANK.get)

            self.client.delete_conference(conf_id)
            deleted = True
            if self.client.conference_for_alias(alias) is not None:
                steps.append("delete: the VMR is still listed")
                status = FAIL
            else:
                steps.append("delete: gone")
            self._row("write_test", status, "; ".join(steps), alias=alias)
        finally:
            if conf_id is not None and not deleted:
                try:
                    self.client.delete_conference(conf_id)
                except Exception as e:
                    self._row("write_test_cleanup", FAIL,
                              f"Could not delete temporary VMR {alias!r} "
                              f"(id {conf_id}): {e}. Remove it in the "
                              f"Management Node.")

    def _dial_test(self, alias, destination):
        """Dial `destination` into the temporary VMR; the command being
        accepted is the pass. Whether the far end answers is reported, not
        judged: an endpoint may be busy or set not to auto-answer."""
        pid = self.client.dial_out(alias, destination, role="guest",
                                   remote_display_name="DL Sentinel smoke "
                                                       "check")
        connected = False
        deadline = self.clock() + DIAL_CONNECT_WAIT_SEC
        leg = None
        while self.clock() < deadline:
            leg = self.client.get_participant(pid)
            if leg is None:
                leg = find_participant_by_identity(
                    self.client.participants(alias), [destination])
            if leg and leg.get("connect_time"):
                connected = True
                break
            self.sleep(DIAL_POLL_SEC)
        hung_up = self.client.disconnect_participant(pid)
        if connected:
            return PASS, (f"dial: accepted (participant {pid}), connected, "
                          f"hung up")
        return WARN, (f"dial: accepted (participant {pid}) but not answered "
                      f"within {DIAL_CONNECT_WAIT_SEC}s; "
                      f"{'hung up' if hung_up else 'already gone'}")


def run_smoke_check(client, config, db=None, write=False,
                    dial_destination=None, sleep_fn=time.sleep):
    return SmokeCheck(client, config, db=db, sleep_fn=sleep_fn).run(
        write=write, dial_destination=dial_destination)

