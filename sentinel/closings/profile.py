"""Read one complete site profile at startup. Default hosts are fictional."""
import json
import os
from pathlib import Path

EXAMPLE = Path(__file__).with_name("profile.example.json")
PATH = Path(os.environ.get("DL_SENTINEL_CLOSINGS_PROFILE") or EXAMPLE)
PROFILE = json.loads(PATH.read_text(encoding="utf-8"))
