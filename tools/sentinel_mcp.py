#!/usr/bin/env python3
"""Run the laptop-side DL Sentinel MCP adapter over stdio."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sentinel.mcp_adapter import (BASE_URL_ENV, DEFAULT_BASE_URL,  # noqa: E402
                                  REPO_CONFIG, TOKEN_ENV, MCPServer, SentinelAPI,
                                  resolve_base_url, resolve_token)
from sentinel.upgrade.client import (DEPLOY_TOKEN_ENV,  # noqa: E402
                                     DeployClient, resolve_deploy_token)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url", default=None,
        help=(f"DL Sentinel base URL. Defaults to ${BASE_URL_ENV} if set, "
              f"otherwise --default-base-url, otherwise {DEFAULT_BASE_URL}."))
    parser.add_argument(
        "--default-base-url", default=None,
        help=(f"Base URL used only when neither --base-url nor "
              f"${BASE_URL_ENV} is set; the example client configuration uses "
              f"loopback here."))
    parser.add_argument(
        "--token", default=None,
        help=(f"DL Sentinel API bearer token. Defaults to ${TOKEN_ENV}, then "
              f"web.api_token in the repository's sentinel_config.json."))
    parser.add_argument(
        "--deploy-token", default=None,
        help=(f"Signing key for the upgrade tools. Defaults to "
              f"${DEPLOY_TOKEN_ENV}, then web.deploy_token in the "
              f"repository's sentinel_config.json. Optional: without it the "
              f"upgrade tools refuse and the rest work."))
    args = parser.parse_args(argv)
    try:
        token = resolve_token(args.token, config_path=REPO_CONFIG)
    except ValueError as e:
        # Start anyway: exiting here shows up in the client only as
        # "connection closed". Every tool call returns this reason instead.
        print(f"Warning: {e}", file=sys.stderr)
        token = None
    base_url = resolve_base_url(args.base_url, fallback=args.default_base_url)
    deploy = DeployClient(base_url, resolve_deploy_token(args.deploy_token))
    MCPServer(SentinelAPI(base_url, token), deploy=deploy).run(sys.stdin,
                                                               sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
