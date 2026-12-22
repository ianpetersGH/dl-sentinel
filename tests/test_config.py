"""load_config validation and SentinelConfig school-hours logic."""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import sentinel.config as config_module
from sentinel.config import ConfigError, SentinelConfig, load_config

VALID = {
    "poll_interval_sec": 30,
    "school_hours": "08:00-14:00",
    "devices": [
        {"name": "Room A", "school": "Brookside", "ip": "10.0.0.1",
         "username": "admin", "password": "x", "sip_uri": "1@x.org"},
        {"name": "Room B", "ip": "10.0.0.2"},
    ],
}


class LoadConfigTests(unittest.TestCase):
    def _write(self, data):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False, encoding="utf-8") as f:
            if isinstance(data, str):
                f.write(data)
            else:
                json.dump(data, f)
        self.addCleanup(Path(f.name).unlink)
        return Path(f.name)

    def test_valid_config(self):
        cfg = load_config(self._write(VALID))
        self.assertEqual(cfg.poll_interval_sec, 30)
        self.assertEqual(len(cfg.devices), 2)
        self.assertEqual(cfg.devices[0].name, "Room A")
        # Defaults applied
        self.assertEqual(cfg.devices[1].school, "Unassigned")
        self.assertEqual(cfg.devices[1].port, 443)
        self.assertEqual(cfg.devices[1].protocol, "auto")
        self.assertTrue(cfg.devices[1].monitor)

    def test_missing_file(self):
        with self.assertRaises(ConfigError):
            load_config(Path(tempfile.gettempdir()) / "no-such-sentinel-config.json")

    def test_invalid_json(self):
        with self.assertRaises(ConfigError):
            load_config(self._write("{not json"))

    def test_zero_devices(self):
        with self.assertRaises(ConfigError):
            load_config(self._write({"devices": []}))

    def test_missing_required_field(self):
        with self.assertRaises(ConfigError):
            load_config(self._write({"devices": [{"name": "No IP Room"}]}))

    def test_defaults_no_pexip(self):
        cfg = load_config(self._write(VALID))
        self.assertIsNone(cfg.pexip)

    def test_legacy_api_token_is_ignored_and_warned(self):
        raw = dict(VALID)
        raw["api_token"] = "no-longer-a-credential"
        cfg = load_config(self._write(raw))
        self.assertFalse(hasattr(cfg, "api_token"))
        self.assertTrue(any("api_token" in warning for warning in cfg.warnings))

    def test_pexip_block(self):
        raw = dict(VALID)
        raw["pexip"] = {"address": "https://pexip.example/", "username": "svc",
                        "password": "pw", "verify_tls": False,
                        "system_location": "Main"}
        cfg = load_config(self._write(raw))
        self.assertEqual(cfg.pexip.address, "https://pexip.example")  # trailing / stripped
        self.assertEqual(cfg.pexip.username, "svc")
        self.assertFalse(cfg.pexip.verify_tls)
        self.assertEqual(cfg.pexip.system_location, "Main")

    def test_pexip_layout_defaults_are_optional_and_validated(self):
        raw = dict(VALID)
        raw["pexip"] = {"address": "https://pexip.example",
                        "default_host_view": "four_mains_zero_pips",
                        "default_guest_view": None}
        cfg = load_config(self._write(raw))
        self.assertEqual(cfg.pexip.default_host_view, "four_mains_zero_pips")
        # null stays unset: Pexip reads an absent guest_view as "inherit
        # the host view", which is what a class wants.
        self.assertEqual(cfg.pexip.default_guest_view, "")

    def test_pexip_layout_default_omitted_entirely(self):
        raw = dict(VALID)
        raw["pexip"] = {"address": "https://pexip.example"}
        cfg = load_config(self._write(raw))
        self.assertEqual(cfg.pexip.default_host_view, "")

    def test_pexip_layout_typo_is_a_config_error_not_a_runtime_4xx(self):
        raw = dict(VALID)
        raw["pexip"] = {"address": "https://pexip.example",
                        "default_host_view": "four_mains_zero_pip"}
        with self.assertRaises(ConfigError) as ctx:
            load_config(self._write(raw))
        self.assertIn("four_mains_zero_pip", str(ctx.exception))

    def test_pexip_sip_domain_derived_from_device_sip_uris(self):
        # Registered codecs dial bare VMR aliases as alias@<their domain>,
        # so sync_vmrs needs the domain even when the operator never set it.
        raw = dict(VALID)
        raw["pexip"] = {"address": "https://pexip.example"}
        raw["devices"] = [
            {"name": "Room A", "ip": "10.0.0.1", "sip_uri": "18114@example.org"},
            {"name": "Room B", "ip": "10.0.0.2", "sip_uri": "90020@example.org"},
            {"name": "Room C", "ip": "10.0.0.3", "sip_uri": "9@other.example"},
            {"name": "Room D", "ip": "10.0.0.4"},   # no sip_uri — ignored
        ]
        cfg = load_config(self._write(raw))
        self.assertEqual(cfg.pexip.sip_domain, "example.org")

    def test_pexip_sip_domain_explicit_value_wins_over_derivation(self):
        raw = dict(VALID)
        raw["pexip"] = {"address": "https://pexip.example",
                        "sip_domain": "vc.example.org"}
        cfg = load_config(self._write(raw))
        self.assertEqual(cfg.pexip.sip_domain, "vc.example.org")

    def test_pexip_sip_domain_empty_when_no_device_has_a_domain(self):
        raw = dict(VALID)
        raw["pexip"] = {"address": "https://pexip.example"}
        raw["devices"] = [{"name": "Room A", "ip": "10.0.0.1"}]
        cfg = load_config(self._write(raw))
        self.assertEqual(cfg.pexip.sip_domain, "")

    def test_pexip_block_without_address_is_error(self):
        raw = dict(VALID)
        raw["pexip"] = {"username": "svc"}
        with self.assertRaises(ConfigError):
            load_config(self._write(raw))

    def test_schedule_view_defaults_to_the_school_day(self):
        # 07:00-17:00 covers every school in the fleet, so the block exists
        # to be left out.
        cfg = load_config(self._write(VALID))
        self.assertEqual(cfg.schedule_day_start, "07:00")
        self.assertEqual(cfg.schedule_day_end, "17:00")

    def test_schedule_view_block_is_read(self):
        raw = dict(VALID)
        raw["schedule_view"] = {"day_start": "06:30", "day_end": "18:00"}
        cfg = load_config(self._write(raw))
        self.assertEqual(cfg.schedule_day_start, "06:30")
        self.assertEqual(cfg.schedule_day_end, "18:00")

    def test_a_partial_schedule_view_block_keeps_the_other_default(self):
        raw = dict(VALID)
        raw["schedule_view"] = {"day_start": "06:30"}
        cfg = load_config(self._write(raw))
        self.assertEqual(cfg.schedule_day_start, "06:30")
        self.assertEqual(cfg.schedule_day_end, "17:00")

    def test_unparseable_schedule_view_times_are_errors(self):
        # A bad window would render an unreadable grid rather than fail
        # loudly, so it is caught at load like the rest of the file.
        for block in ({"day_start": "7am"}, {"day_end": "25:00"},
                      {"day_start": "07:00:00"}):
            raw = dict(VALID)
            raw["schedule_view"] = block
            with self.assertRaises(ConfigError, msg=repr(block)):
                load_config(self._write(raw))

    def test_an_inverted_schedule_view_window_is_an_error(self):
        for block in ({"day_start": "17:00", "day_end": "07:00"},
                      {"day_start": "09:00", "day_end": "09:00"}):
            raw = dict(VALID)
            raw["schedule_view"] = block
            with self.assertRaises(ConfigError, msg=repr(block)):
                load_config(self._write(raw))

    def test_display_names_map_is_read(self):
        raw = dict(VALID)
        raw["display_names"] = {"Woodside-Cedarview-Northview": "W-C-N"}
        cfg = load_config(self._write(raw))
        self.assertEqual(cfg.display_names, {"Woodside-Cedarview-Northview": "W-C-N"})
        self.assertEqual(cfg.warnings, [])
        self.assertEqual(cfg.effective_dict()["display_names"],
                         {"Woodside-Cedarview-Northview": "W-C-N"})

    def test_display_names_defaults_to_empty(self):
        cfg = load_config(self._write(VALID))
        self.assertEqual(cfg.display_names, {})

    def test_display_names_must_be_an_object(self):
        raw = dict(VALID)
        raw["display_names"] = ["W-C-N"]
        with self.assertRaises(ConfigError):
            load_config(self._write(raw))

    def test_a_non_string_display_name_is_warned_and_ignored(self):
        raw = dict(VALID)
        raw["display_names"] = {"Brookside": 3, "Cedar Valley": "Cedar V."}
        cfg = load_config(self._write(raw))
        self.assertEqual(cfg.display_names, {"Cedar Valley": "Cedar V."})
        self.assertTrue(any("display_names" in w for w in cfg.warnings),
                        cfg.warnings)

    def test_poll_interval_validation(self):
        raw = dict(VALID)
        raw["poll_interval_sec"] = "sixty"
        with self.assertRaises(ConfigError):
            load_config(self._write(raw))
        raw["poll_interval_sec"] = 0
        with self.assertRaises(ConfigError):
            load_config(self._write(raw))

    def test_device_port_validation(self):
        raw = dict(VALID)
        raw["devices"] = [{"name": "Room A", "ip": "10.0.0.1", "port": "https"}]
        with self.assertRaises(ConfigError):
            load_config(self._write(raw))
        raw["devices"] = [{"name": "Room A", "ip": "10.0.0.1", "port": 70000}]
        with self.assertRaises(ConfigError):
            load_config(self._write(raw))

    def test_school_hours_validation(self):
        raw = dict(VALID)
        raw["school_hours"] = "nonsense"
        with self.assertRaises(ConfigError):
            load_config(self._write(raw))
        raw["school_hours"] = "15:00-09:00"
        with self.assertRaises(ConfigError):
            load_config(self._write(raw))

    def test_timezone_validation(self):
        raw = dict(VALID)
        raw["timezone"] = "Mars/Olympus"
        with self.assertRaises(ConfigError):
            load_config(self._write(raw))

    def test_duplicate_device_names(self):
        raw = dict(VALID)
        raw["devices"] = [{"name": "Room A", "ip": "10.0.0.1"}, {"name": "Room A", "ip": "10.0.0.2"}]
        with self.assertRaises(ConfigError):
            load_config(self._write(raw))

    def test_device_type_validation(self):
        raw = dict(VALID)
        raw["devices"] = [{"name": "Room A", "ip": "10.0.0.1", "type": "codecc"}]
        with self.assertRaises(ConfigError):
            load_config(self._write(raw))

    def test_boolean_settings_accept_only_json_booleans(self):
        cases = (
            ("scheduling_enabled", lambda raw, value:
             raw.update({"scheduling_enabled": value})),
            ("pexip.verify_tls", lambda raw, value:
             raw.update({"pexip": {"address": "https://pexip.example",
                                   "verify_tls": value}})),
            ("devices[0] (Room A).monitor", lambda raw, value:
             raw["devices"][0].update({"monitor": value})),
            ("devices[0] (Room A).auto_answer", lambda raw, value:
             raw["devices"][0].update({"auto_answer": value})),
        )
        invalid_values = ("false", 0, [], {}, None)
        for label, set_value in cases:
            for value in invalid_values:
                with self.subTest(setting=label, value=value):
                    raw = json.loads(json.dumps(VALID))
                    set_value(raw, value)
                    with self.assertRaises(ConfigError) as ctx:
                        load_config(self._write(raw))
                    self.assertIn(label, str(ctx.exception))
                    self.assertIn("JSON boolean", str(ctx.exception))

    def test_boolean_settings_accept_true_and_false(self):
        for value in (True, False):
            with self.subTest(value=value):
                raw = json.loads(json.dumps(VALID))
                raw["scheduling_enabled"] = value
                raw["pexip"] = {"address": "https://pexip.example",
                                "verify_tls": value,
                                "system_location": "Main"}
                raw["devices"][0]["monitor"] = value
                raw["devices"][0]["auto_answer"] = value
                cfg = load_config(self._write(raw))
                self.assertIs(cfg.scheduling_enabled, value)
                self.assertIs(cfg.pexip.verify_tls, value)
                self.assertIs(cfg.devices[0].monitor, value)
                self.assertIs(cfg.devices[0].auto_answer, value)

    def test_missing_boolean_settings_keep_their_defaults(self):
        cfg = load_config(self._write(VALID))
        self.assertTrue(cfg.scheduling_enabled)
        self.assertTrue(cfg.devices[0].monitor)
        self.assertFalse(cfg.devices[0].auto_answer)

        raw = json.loads(json.dumps(VALID))
        raw["pexip"] = {"address": "https://pexip.example"}
        self.assertTrue(load_config(self._write(raw)).pexip.verify_tls)

    def test_unrecognised_keys_produce_warnings(self):
        raw = dict(VALID)
        raw["monitior"] = False
        raw["devices"] = [{"name": "Room A", "ip": "10.0.0.1", "monitior": False}]
        cfg = load_config(self._write(raw))
        self.assertGreater(len(cfg.warnings), 0)
        self.assertTrue(any("monitior" in w for w in cfg.warnings))

    def test_annotation_keys_do_not_warn(self):
        raw = dict(VALID)
        raw["devices"] = [{"name": "Room A", "ip": "10.0.0.1",
                           "model": "Room Kit Plus", "asset_id": "DEMO-COD-01",
                           "auto_answer_source": "confirmed_2026-07-29"}]
        cfg = load_config(self._write(raw))
        self.assertEqual([w for w in cfg.warnings if "Room A" in w], [])

    def test_dialout_probe_annotations_do_not_warn(self):
        """Probe results may sit on a device as `dialout_probe` and
        `dialout_probe_at`. Two unrecognised keys on each of 17 rooms once
        brought back the 54-line reload noise the exemption set exists to
        prevent."""
        raw = dict(VALID)
        raw["devices"] = [{"name": "Room A", "ip": "10.0.0.1",
                           "dialout_probe": "connected",
                           "dialout_probe_at": "2026-01-05T10:00:00.000001"}]
        cfg = load_config(self._write(raw))
        self.assertEqual([w for w in cfg.warnings if "Room A" in w], [])

    def test_annotation_keys_do_not_mask_a_typo_beside_them(self):
        # The whole point of keeping the warning: a misspelled key silently
        # does nothing, and the real ones must not drown it out.
        raw = dict(VALID)
        raw["devices"] = [{"name": "Room A", "ip": "10.0.0.1",
                           "model": "SX80", "auto_anwser": True}]
        cfg = load_config(self._write(raw))
        self.assertTrue(any("auto_anwser" in w for w in cfg.warnings))
        self.assertFalse(any("model" in w for w in cfg.warnings))


class SchoolHoursTests(unittest.TestCase):
    def test_range_parse(self):
        cfg = SentinelConfig(school_hours="07:30-15:30")
        start, end = cfg.school_hours_range()
        self.assertEqual((start.hour, start.minute), (7, 30))
        self.assertEqual((end.hour, end.minute), (15, 30))

    def test_in_school_hours_boundaries(self):
        cfg = SentinelConfig(school_hours="07:30-15:30")
        day = datetime(2026, 3, 4)  # a Wednesday; date is irrelevant
        self.assertFalse(cfg.in_school_hours(day.replace(hour=7, minute=29)))
        self.assertTrue(cfg.in_school_hours(day.replace(hour=7, minute=30)))
        self.assertTrue(cfg.in_school_hours(day.replace(hour=12)))
        self.assertTrue(cfg.in_school_hours(day.replace(hour=15, minute=30)))
        self.assertFalse(cfg.in_school_hours(day.replace(hour=15, minute=31)))

    def test_default_when_uses_the_configured_timezone_not_the_host(self):
        # F12: in_school_hours used to localize the default "now" through
        # the bare host clock (datetime.now()) instead of the configured
        # timezone — harmless on a correctly-zoned host, wrong the moment
        # they disagree (e.g. a UTC-default VM). 12:00 UTC on 2026-03-04
        # (before that spring's DST change) is 07:00 in America/New_York —
        # before the 07:30 school-hours start in that zone — but 12:00 in
        # UTC itself, well inside 07:30-15:30.
        fixed = datetime(2026, 3, 4, 12, 0, tzinfo=timezone.utc)
        original = config_module.now_utc
        config_module.now_utc = lambda: fixed
        try:
            ny = SentinelConfig(school_hours="07:30-15:30",
                                timezone="America/New_York")
            self.assertFalse(ny.in_school_hours())

            utc = SentinelConfig(school_hours="07:30-15:30", timezone="UTC")
            self.assertTrue(utc.in_school_hours())
        finally:
            config_module.now_utc = original


class SystemLocationTests(unittest.TestCase):
    """pexip.system_location, which every dial-out needs (#30)."""

    def _write(self, data):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(data, f)
        self.addCleanup(Path(f.name).unlink)
        return Path(f.name)

    @staticmethod
    def _with_pexip(pexip_block, devices=None):
        data = dict(VALID)
        data["pexip"] = dict({"address": "https://pexip.example/"}, **pexip_block)
        if devices is not None:
            data["devices"] = devices
        return data

    def test_missing_location_is_fatal_when_a_room_can_be_dialled(self):
        devices = [{"name": "Room A", "ip": "10.0.0.1",
                    "sip_uri": "1@x.org", "auto_answer": True}]
        with self.assertRaises(ConfigError) as ctx:
            load_config(self._write(self._with_pexip({}, devices)))
        message = str(ctx.exception)
        self.assertIn("system_location", message)
        self.assertIn("Room A", message)

    def test_missing_location_only_warns_when_no_room_is_eligible(self):
        # Verification and quality sampling need no location, so a
        # monitoring-only install must still start.
        devices = [{"name": "Room A", "ip": "10.0.0.1", "sip_uri": "1@x.org"}]
        cfg = load_config(self._write(self._with_pexip({}, devices)))
        self.assertEqual(cfg.pexip.system_location, "")
        self.assertTrue(any("system_location" in w for w in cfg.warnings))

    def test_location_is_stripped(self):
        cfg = load_config(self._write(
            self._with_pexip({"system_location": "  Central  "})))
        self.assertEqual(cfg.pexip.system_location, "Central")

    def test_no_pexip_block_needs_no_location(self):
        data = dict(VALID)
        data["devices"] = [{"name": "Room A", "ip": "10.0.0.1",
                            "sip_uri": "1@x.org", "auto_answer": True}]
        cfg = load_config(self._write(data))
        self.assertIsNone(cfg.pexip)


class WebConfigTests(unittest.TestCase):
    """The optional "web" block (#472)."""

    def _write(self, data):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(data, f)
        self.addCleanup(Path(f.name).unlink)
        return Path(f.name)

    @staticmethod
    def _with_web(web_block):
        return dict(VALID, web=web_block)

    def test_absent_or_null_web_block_loads_empty(self):
        cfg = load_config(self._write(VALID))
        self.assertEqual((cfg.web.secret_key, cfg.web.api_token, cfg.web.users),
                         ("", "", []))
        cfg_null = load_config(self._write(self._with_web(None)))
        self.assertEqual(cfg_null.web.users, [])

    def test_valid_web_block_loads_and_masks_effective_dict(self):
        cfg = load_config(self._write(self._with_web({
            "secret_key": "  secret-hex-value  ",
            "api_token": "  bearer-tok-value  ",
            "users": [
                {"username": "alice", "password_hash": "pbkdf2:sha256:1$s$h",
                 "role": "admin"},
                {"username": "bob", "password_hash": "pbkdf2:sha256:1$s$h2",
                 "role": "tutoring"},
            ],
        })))
        self.assertEqual(cfg.web.secret_key, "secret-hex-value")
        self.assertEqual(cfg.web.api_token, "bearer-tok-value")
        self.assertEqual([(u.username, u.role) for u in cfg.web.users],
                         [("alice", "admin"), ("bob", "tutoring")])
        eff = cfg.effective_dict()["web"]
        self.assertEqual(eff["secret_key"], "***")
        self.assertEqual(eff["api_token"], "***")
        self.assertTrue(all(u["password_hash"] == "***" for u in eff["users"]))

    def test_invalid_web_blocks_raise_config_error(self):
        user = {"username": "alice", "password_hash": "h", "role": "admin"}
        bad_cases = (
            "not-a-dict",
            {"secret_key": 123},
            {"api_token": ["bad"]},
            {"users": "not-a-list"},
            {"users": ["not-a-dict"]},
            {"users": [{"password_hash": "h", "role": "admin"}]},
            {"users": [{**user, "username": "  "}]},
            {"users": [user, user]},
            {"users": [{**user, "password_hash": ""}]},
            {"users": [{**user, "role": "superuser"}]},
        )
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    load_config(self._write(self._with_web(bad)))

    def test_unknown_keys_in_web_block_warn(self):
        cfg = load_config(self._write(self._with_web({
            "secret_key": "k",
            "api_token": "t",
            "extra_key": 1,
            "users": [{"username": "alice", "password_hash": "h",
                       "role": "admin", "note": "extra"}],
        })))
        self.assertTrue(any("web block" in w for w in cfg.warnings))
        self.assertTrue(any("web.users[0]" in w for w in cfg.warnings))

    def test_short_api_tokens_warn_without_refusal_or_disclosure(self):
        for token in ("short-test-token", "a" * 31, "é" * 31):
            with self.subTest(length=len(token)):
                cfg = load_config(self._write(self._with_web({
                    "api_token": token})))
                self.assertEqual(cfg.web.api_token, token)
                self.assertEqual(len(cfg.warnings), 1)
                self.assertIn("web.api_token is shorter than 32 characters",
                              cfg.warnings[0])
                self.assertIn("2.16.0", cfg.warnings[0])
                self.assertNotIn(token, cfg.warnings[0])

    def test_api_tokens_at_the_minimum_or_longer_do_not_warn(self):
        for token in ("a" * 32, "a" * 64, "é" * 32):
            with self.subTest(length=len(token)):
                cfg = load_config(self._write(self._with_web({
                    "api_token": token})))
                self.assertEqual(cfg.warnings, [])


class UpgradeConfigTests(LoadConfigTests):
    """Agent-driven upgrades (#551): web.deploy_token, web.deploy_from and
    the upgrade block."""

    def test_defaults_and_values(self):
        cfg = load_config(self._write(VALID))
        self.assertEqual(cfg.web.deploy_token, "")
        self.assertEqual(cfg.upgrade.window_morning_cutoff, "07:00")
        self.assertEqual(cfg.upgrade.keep_versions, 2)
        raw = {**VALID, "web": {"deploy_token": "x" * 40,
                                "deploy_from": ["10.1.2.3"]},
               "upgrade": {"no_class_within_min": 45, "keep_versions": 3}}
        cfg = load_config(self._write(raw))
        self.assertEqual(cfg.web.deploy_token, "x" * 40)
        self.assertEqual(cfg.web.deploy_from, ["10.1.2.3"])
        self.assertEqual(cfg.upgrade.no_class_within_min, 45)
        self.assertEqual(cfg.upgrade.keep_versions, 3)
        self.assertNotEqual(cfg.effective_dict()["web"]["deploy_token"],
                            "x" * 40)
        self.assertNotIn("x" * 40, cfg.format_effective())

    def test_bad_values_are_refused(self):
        for raw in ({"web": {"deploy_token": "short"}},
                    {"web": {"deploy_from": "10.1.2.3"}},
                    {"upgrade": {"keep_versions": 0}},
                    {"upgrade": {"window_morning_cutoff": "7am"}},
                    {"upgrade": []}):
            with self.subTest(raw=raw), self.assertRaises(ConfigError):
                load_config(self._write({**VALID, **raw}))


if __name__ == "__main__":
    unittest.main()


class DialDirectionWithoutPexipTests(unittest.TestCase):
    """#569: with no pexip block nothing can dial a room, so the rooms do."""

    def _load(self, **extra):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump({**VALID, **extra}, f)
        self.addCleanup(Path(f.name).unlink)
        return load_config(Path(f.name))

    def test_no_pexip_block_defaults_to_codec_quietly(self):
        cfg = self._load()
        self.assertEqual(cfg.dial_direction, "codec")
        self.assertFalse([w for w in cfg.warnings if "dial_direction" in w])

    def test_an_explicit_pexip_direction_without_the_block_is_codec_and_warned(self):
        cfg = self._load(dial_direction="pexip")
        self.assertEqual(cfg.dial_direction, "codec")
        self.assertTrue([w for w in cfg.warnings
                         if 'dial_direction "pexip"' in w], cfg.warnings)

    def test_with_the_block_the_default_is_still_pexip(self):
        cfg = self._load(pexip={"address": "https://pexip.example.org"})
        self.assertEqual(cfg.dial_direction, "pexip")

    def test_codec_without_the_block_is_left_alone(self):
        cfg = self._load(dial_direction="codec")
        self.assertEqual(cfg.dial_direction, "codec")
        self.assertFalse([w for w in cfg.warnings if "dial_direction" in w])
