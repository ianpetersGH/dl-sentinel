# Security

## Reporting a vulnerability

Report it privately through GitHub's private vulnerability reporting: the
**Security** tab of this repository, then **Report a vulnerability**. Please do
not disclose details in a public issue, pull request or discussion. If the button is unavailable, ask the maintainers for a private contact without including vulnerability details.

Include what you found, how to reproduce it, and which version you ran
(`__version__` in `sentinel/__init__.py`, or the release you installed).
Fixes ship in the next release; the GitHub release notes say what was fixed.

## Supported versions

Only the latest release is supported. There are no backported fixes.

## Deployment model

DL Sentinel is built to run on a private network, next to the codecs it
manages, and it relies on that.

- **Plain HTTP on the LAN.** The web UI and the API listen on plain HTTP.
  There is no built-in TLS. Run it on a management network that only operators
  can reach, or put a TLS-terminating reverse proxy in front of it. Do not
  expose it to the internet.
- **Browser sessions** use a username and password, with hashed passwords
  stored in the config and sessions signed with `web.secret_key`.
- **Bearer tokens for the API.** Automation and the MCP adapter use bearer
  tokens. `web.api_tokens` holds named tokens, each limited to the scopes it
  lists; a token with no scopes reads nothing. The legacy `web.api_token` is an
  operator credential. Every token must be at least 32 characters, and the
  service refuses to start or reload with a shorter one. Tokens travel in clear
  over plain HTTP, which is one more reason to keep it on a private network.
- **A separate deploy signing key.** Agent-driven upgrades use
  `web.deploy_token`, which is never sent: each upgrade request carries an HMAC
  of it. It must differ from every API token, so a leaked read token cannot
  install software. Without it the upgrade routes do not exist.
- **Secrets live in the config file.** `--check-config` masks them. Keep
  `sentinel_config.json` readable only by the service account and operators.
- **Outbound HTTP** to codecs, the call platform and Zoom goes through one
  helper (`sentinel/http.py`) with a bounded response size and same-origin
  redirects only.

`docs/configuration.md` describes every credential setting, and
`docs/api.md` describes the API scopes.
