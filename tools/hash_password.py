#!/usr/bin/env python3
"""Generate a password hash for sentinel_config.json's web.users list."""

import argparse
import getpass
import sys

from werkzeug.security import generate_password_hash


def build_parser():
    return argparse.ArgumentParser(
        description=(
            "Hash a web login password for sentinel_config.json. "
            "Prompts interactively so passwords never appear in shell history."
        )
    )


def main(argv=None, prompt_fn=getpass.getpass):
    build_parser().parse_args(argv)
    password = prompt_fn("Password: ")
    if not password:
        print("Error: password must not be empty.", file=sys.stderr)
        return 1
    confirm = prompt_fn("Confirm password: ")
    if password != confirm:
        print("Error: passwords do not match.", file=sys.stderr)
        return 1
    print(generate_password_hash(password))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
