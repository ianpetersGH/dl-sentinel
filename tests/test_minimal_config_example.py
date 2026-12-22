"""Exercise the minimal config users copy from the configuration guide."""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sentinel.app import main
from sentinel.config import ConfigError, load_config
from werkzeug.security import generate_password_hash
from sentinel.web import create_app


ROOT = Path(__file__).resolve().parent.parent


class MinimalConfigExampleTests(unittest.TestCase):
    def setUp(self):
        guide = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
        section = guide.split("## A minimal working config\n", 1)[1]
        example = section.split("```json\n", 1)[1].split("\n```", 1)[0]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config_path = Path(tmp.name) / "minimal.json"
        self.config_path.write_text(example, encoding="utf-8")

    def test_documented_example_passes_check_config_without_starting_service(self):
        output = io.StringIO()
        with mock.patch("sentinel.app._serve") as serve, redirect_stdout(output):
            result = main(["--check-config", "--config", str(self.config_path)])
        self.assertEqual(result, 0)
        serve.assert_not_called()
        self.assertIn("Config file OK", output.getvalue())

    def test_documented_example_requires_fresh_web_credentials(self):
        # No SentinelService, database, listener or polling threads are created.
        config = load_config(self.config_path)
        with self.assertRaises(ConfigError):
            create_app(SimpleNamespace(config=config))
        config.web.secret_key = "s" * 64
        config.web.api_token = "x" * 64
        config.web.users[0].password_hash = generate_password_hash("demo-only")
        app = create_app(SimpleNamespace(config=config))
        response = app.test_client().post("/login", json={
            "username": "operator", "password": "demo-only",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["role"], "admin")
