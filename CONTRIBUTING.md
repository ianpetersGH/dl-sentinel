# Contributing

## From source to a running sandbox

Follow the [source demo](README.md#try-the-demo-in-two-minutes) from a clone or extracted ZIP. It runs on loopback with a disposable database and disabled monitoring and scheduling. Add `--no-demo` to omit the sample sessions and configuration history or `--no-zoom` to simulate an unconfigured Zoom account. Run `--help` for all options.

The commands below use `python` in that virtual environment. On macOS or Linux run `. .venv/bin/activate` first. On Windows PowerShell use `.\.venv\Scripts\python.exe` in place of `python`.

`tests/test_pyproject.py` fails if the pins in `pyproject.toml` drift from
`requirements.in` and `requirements-dev.in`. To change a dependency, edit the
`.in` file, regenerate the matching `.lock` with hashes, and repeat the pin in
`pyproject.toml`.

## Why `dl_sentinel.py` refuses to start here

`python dl_sentinel.py` from a git checkout stops with:

```text
Refusing to start: .../.git marks a git checkout, and this would run the real fleet.
```

This is deliberate. A local `sentinel_config.json` may describe a real
deployment, and a running service acts on it within seconds: it polls codecs,
dials scheduled classes and reconciles meeting rooms on the call platform.
Both the portable package and an extracted source ZIP lack `.git`. The checkout guard only applies to Git checkouts.

For UI work use the sandbox. A deliberate live test against hardware you
control needs all three of:

```bash
python dl_sentinel.py --allow-source-checkout --config <your trimmed config> --db <a scratch database>
```

Even with the flag it refuses the checkout's own `sentinel_config.json` or
`sentinel_history.db`. `docs/developer_guide.md` ("Running it") has the
details. Please do not weaken this guard in a pull request.

## Running the tests

From the source root, use the same virtual environment as the demo. Install Node.js (CI uses 22) for the browser-code tests. The dependency install needs network access.

```bash
python -m pip install --require-hashes -r requirements-dev.lock
python -m pytest                 # the whole suite (testpaths = tests)
python -m pytest -n 4            # in parallel, as CI runs it
python -m pytest tests/test_config.py -k http_feedback
python -m ruff check --select F,E,W,B,SIM --ignore E501 --per-file-ignores "tests/**:SIM117" sentinel dl_sentinel.py tests tools
```

The tests are offline: HTTP to codecs, the call platform and Zoom goes
through fake transports. Some tests open loopback ports. No live credentials are needed.
The browser-code tests need `node` on the PATH and skip without it. CI runs
the suite on a Unix runner and on Windows with Python 3.11 (the interpreter
the Windows package ships), plus a coverage job with an 88% floor
(`[tool.coverage]` in `pyproject.toml`).

## Pull requests

- Keep a change to one concern, with tests that fail without it.
- Example configs, fixtures and docs use reserved names and addresses
  (`example.org`, `192.0.2.0/24`, `198.51.100.0/24`), never a real site.
  Run `python tools/dev/check_public_tree.py --public --strict` from the
  source root to reject tracked site files. In a private environment, add
  `--reference /path/to/private/site` to check content against fleet values.
  Keep reference data out of hosted CI. Review extra files and run a secret
  scanner over the full candidate before publishing. A path check alone
  cannot establish that content is safe.
- `docs/` is the reference: update `docs/configuration.md` for a new config
  key and `docs/runbook.md` for a new operator procedure.

## Changelog

There is no `CHANGELOG.md`. The release notes on each GitHub release are the
changelog.

## Reporting security issues

See [SECURITY.md](SECURITY.md). Please do not open a public issue for a
vulnerability.
