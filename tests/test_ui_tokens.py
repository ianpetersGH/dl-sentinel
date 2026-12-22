"""Objective accessibility checks on the colour tokens the pages ship.

Reads the `:root` block out of the stylesheet every page links
(`static/css/sentinel.css`, through `templates/base.html`) rather than
`constants.PALETTE`, because the stylesheet is what a user actually sees.
"""
import pathlib
import re
import unittest

from sentinel.constants import (
    STATUS_DOT,
    STATUS_DOWN,
    STATUS_IN_CALL,
    STATUS_OK,
    STATUS_PAUSED,
    STATUS_WARN,
)

TEMPLATE_DIR = pathlib.Path(__file__).resolve().parent.parent / "sentinel" / "templates"
TEMPLATES = sorted(TEMPLATE_DIR.glob("*.html"))
STYLESHEET = TEMPLATE_DIR.parent / "static" / "css" / "sentinel.css"

# Every token that is ever used as text. --hairline is deliberately excluded:
# it is for borders and grid rules, which WCAG does not hold to 4.5 : 1.
TEXT_TOKENS = ("text", "ok", "warn", "down", "in-call", "paused")
AA_NORMAL_TEXT = 4.5


def _root_tokens(path):
    """Return {name: '#rrggbb'} for the file's `:root` custom properties."""
    css = path.read_text(encoding="utf-8")
    block = re.search(r":root\s*\{(.*?)\}", css, re.S)
    assert block, f"no :root block in {path.name}"
    return dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", block.group(1)))


def _luminance(hex_colour):
    """WCAG 2.x relative luminance."""
    channels = []
    for i in (1, 3, 5):
        c = int(hex_colour[i:i + 2], 16) / 255
        channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
    r, g, b = channels
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b):
    la, lb = _luminance(a), _luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


class PaletteContrastTest(unittest.TestCase):
    def test_stylesheet_found(self):
        self.assertTrue(STYLESHEET.is_file(), STYLESHEET)

    def test_every_text_token_passes_aa_on_both_surfaces(self):
        tokens = _root_tokens(STYLESHEET)
        for surface in ("bg", "panel"):
            for name in TEXT_TOKENS:
                with self.subTest(token=name, on=surface):
                    ratio = _contrast(tokens[name], tokens[surface])
                    self.assertGreaterEqual(
                        round(ratio, 2), AA_NORMAL_TEXT,
                        f"--{name} is {ratio:.2f}:1 on --{surface}",
                    )

    def test_every_page_takes_the_palette_from_the_stylesheet(self):
        """One palette: base.html links the stylesheet, every other template
        extends base.html, and none defines a `:root` of its own to drift."""
        base = (TEMPLATE_DIR / "base.html").read_text(encoding="utf-8")
        self.assertIn('href="/static/css/sentinel.css"', base)
        for path in TEMPLATES:
            src = path.read_text(encoding="utf-8")
            with self.subTest(template=path.name):
                self.assertNotRegex(src, r":root\s*\{")
                if path.name != "base.html":
                    self.assertTrue(src.startswith('{% extends "base.html" %}'))


class StatusGlyphTest(unittest.TestCase):
    STATUSES = (STATUS_OK, STATUS_IN_CALL, STATUS_WARN, STATUS_DOWN, STATUS_PAUSED)

    def test_every_status_has_its_own_shape(self):
        """Colour alone must never be the only channel carrying state."""
        glyphs = [STATUS_DOT[s] for s in self.STATUSES]
        self.assertEqual(len(set(glyphs)), len(glyphs), f"duplicate glyph in {glyphs}")

    def test_dashboard_dots_mirror_the_server_side_map(self):
        js = (TEMPLATE_DIR.parent / "static" / "js" / "api.js").read_text(encoding="utf-8")
        line = re.search(r"STATUS_DOT = \{(.*?)\};", js, re.S).group(1)
        dots = dict(re.findall(r"(\w+):\s*\"(.)\"", line))
        for status in self.STATUSES:
            self.assertEqual(dots[status], STATUS_DOT[status], status)


if __name__ == "__main__":
    unittest.main()
