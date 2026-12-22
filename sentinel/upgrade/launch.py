"""Launch using installed verification code outside the directories swapped."""

import os
import shutil
import sys
from pathlib import Path

from .journal import read_json, write_json


def scrub_request(path):
    request = read_json(path)
    if not isinstance(request, dict):
        Path(path).unlink(missing_ok=True)
        return
    if "config_values" in request:
        request.pop("config_values")
        write_json(path, request)


def prepare(install, upgrade_id):
    """Copy only installed executable/code files into a unique runtime.

    The caller holds the mutation lock. The bootstrap runs from preserved
    updater/ so Windows never has to replace its running interpreter.
    """
    source = Path(__file__).resolve().parents[2]
    runtime = Path(install) / "updater" / ("launch-" + upgrade_id)
    runtime.mkdir(parents=True, exist_ok=False)
    try:
        if os.name == "nt" and (source / "python_embed").is_dir():
            shutil.copytree(source / "python_embed", runtime / "python_embed")
            interpreter = runtime / "python_embed" / "python.exe"
        else:
            interpreter = Path(sys.executable)
            if interpreter.resolve().is_relative_to(Path(install).resolve()):
                raise ValueError("cannot preserve the installed updater interpreter")
        (runtime / "sentinel").mkdir()
        shutil.copy2(source / "sentinel" / "__init__.py", runtime / "sentinel" / "__init__.py")
        shutil.copytree(source / "sentinel" / "upgrade", runtime / "sentinel" / "upgrade",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        script = runtime / "upgrade_bootstrap.py"
        shutil.copy2(source / "tools" / "upgrade_bootstrap.py", script)
    except BaseException:
        shutil.rmtree(runtime, ignore_errors=True)
        raise
    return interpreter, script
