"""pyproject.toml against the files it repeats.

The hash-locked requirements files are what CI and the Windows package
install. The `[project]` table exists for `pip install -e ".[dev]"`; these
tests keep its pins equal to requirements.in / requirements-dev.in, so the
convenience install cannot drift from the reviewed versions.
"""

import re
import tomllib
import unittest
from pathlib import Path

import sentinel

ROOT = Path(__file__).resolve().parent.parent


def _pyproject():
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _canonical(requirement):
    name, version = requirement.split("==")
    return re.sub(r"[-_.]+", "-", name.strip()).lower(), version.strip()


def _pins(path):
    """The `name==version` lines of a requirements input file."""
    lines = (line.split("#", 1)[0].strip()
             for line in path.read_text(encoding="utf-8").splitlines())
    return {_canonical(line) for line in lines
            if line and not line.startswith("-")}


class PyprojectTests(unittest.TestCase):
    def test_runtime_pins_repeat_requirements_in(self):
        declared = {_canonical(r) for r in _pyproject()["project"]["dependencies"]}
        self.assertEqual(declared, _pins(ROOT / "requirements.in"))

    def test_dev_extra_repeats_requirements_dev_in(self):
        extra = _pyproject()["project"]["optional-dependencies"]["dev"]
        self.assertEqual({_canonical(r) for r in extra},
                         _pins(ROOT / "requirements-dev.in"))

    def test_requirements_txt_repeats_the_runtime_lock(self):
        # requirements.txt carries the lock itself, not `-r requirements.lock`:
        # GitHub's dependency scan only follows includes of *.txt/*.in files.
        def locked(name):
            lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
            return [line for line in lines
                    if line.strip() and not line.startswith(("#", "--"))]

        text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertFalse([line for line in text.splitlines()
                          if line.startswith(("-r", "--requirement"))])
        self.assertIn("--require-hashes", text.splitlines())
        self.assertEqual(locked("requirements.txt"), locked("requirements.lock"))

    def test_dev_input_still_includes_the_runtime_input(self):
        # _pins skips option lines; this is the one the dev extra relies on.
        text = (ROOT / "requirements-dev.in").read_text(encoding="utf-8")
        self.assertIn("-r requirements.in", text.splitlines())

    def test_version_is_read_from_the_package(self):
        data = _pyproject()
        self.assertEqual(data["project"]["dynamic"], ["version"])
        self.assertNotIn("version", data["project"])
        self.assertEqual(data["tool"]["setuptools"]["dynamic"]["version"],
                         {"attr": "sentinel.__version__"})
        # setuptools reads the attribute without importing the package only
        # while it stays a plain string literal.
        source = (ROOT / "sentinel" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn(f'__version__ = "{sentinel.__version__}"', source)

    def test_only_the_service_package_is_declared(self):
        setuptools = _pyproject()["tool"]["setuptools"]
        self.assertEqual(setuptools["packages"]["find"]["include"],
                         ["sentinel", "sentinel.*"])
        self.assertNotIn("py-modules", setuptools)

    def test_every_package_directory_is_importable(self):
        # packages.find skips a directory without __init__.py, so a new
        # subpackage that forgot one would be missing from an install.
        for path in (ROOT / "sentinel").rglob("*.py"):
            parent = path.parent
            if "__pycache__" in parent.parts:
                continue
            self.assertTrue((parent / "__init__.py").is_file(),
                            f"{parent.relative_to(ROOT)} has no __init__.py")

    def test_package_data_covers_every_non_python_file(self):
        patterns = _pyproject()["tool"]["setuptools"]["package-data"]["sentinel"]
        self.assertEqual(sorted(patterns), ["closings/profile.example.json", "static/**", "templates/**"])
        package = ROOT / "sentinel"
        for path in package.rglob("*"):
            relative = path.relative_to(package)
            if (not path.is_file() or path.suffix in (".py", ".pyc")
                    or "__pycache__" in relative.parts
                    or path.name in (".DS_Store", "build_info.json")):
                continue
            if relative.as_posix() in patterns:
                continue
            self.assertIn(relative.parts[0], ("static", "templates"),
                          f"sentinel/{relative.as_posix()} is not package data")

    def test_pytest_runs_the_tests_directory_by_default(self):
        options = _pyproject()["tool"]["pytest"]["ini_options"]
        self.assertEqual(options["testpaths"], ["tests"])
        self.assertEqual(options["pythonpath"], ["."])


if __name__ == "__main__":
    unittest.main()
