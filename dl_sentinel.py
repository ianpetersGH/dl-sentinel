#!/usr/bin/env python3
"""DL Sentinel launcher; keeps config and DB anchored next to this file."""

import sys

# Older installed servers invoke candidate validation without -B. Keep that
# read-only command from adding caches to the staged release before handoff.
if "--check-config" in sys.argv:
    sys.dont_write_bytecode = True

from sentinel.app import main

if __name__ == "__main__":
    sys.exit(main())
