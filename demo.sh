#!/bin/sh
# Start the DL Sentinel demo: invented rooms and classes, on this computer only.
#
#     ./demo.sh [port]        default port 8088
#
# The first run makes a virtual environment in .venv and installs the pinned
# dependencies from requirements.lock. Nothing is dialed and no device is
# contacted: see tools/sandbox_server.py. Press Ctrl+C to stop.
set -eu
cd "$(dirname "$0")"
PORT="${1:-8088}"

PY=""
for candidate in python3.12 python3.11 python3; do
    if command -v "$candidate" >/dev/null 2>&1 &&
        "$candidate" -c 'import sys; sys.exit(sys.version_info[:2] not in ((3, 11), (3, 12)))'; then
        PY="$candidate"
        break
    fi
done
if [ -z "$PY" ] && [ ! -x .venv/bin/python ]; then
    echo "The demo needs Python 3.11 or 3.12: https://www.python.org/downloads/" >&2
    exit 1
fi

if [ ! -x .venv/bin/python ]; then
    echo "Setting up the demo (first run only)..."
    "$PY" -m venv .venv
fi
.venv/bin/python -m pip install --quiet --disable-pip-version-check \
    --require-hashes -r requirements.lock

echo "Open http://127.0.0.1:$PORT in a browser on this computer. You are signed in already."
exec .venv/bin/python tools/sandbox_server.py --port "$PORT" --auto-login
