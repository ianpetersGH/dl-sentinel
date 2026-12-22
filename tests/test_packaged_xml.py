"""Adversarial XML fixtures also run with the packaged Windows interpreter."""

import tempfile
import unittest
from pathlib import Path
from xml.etree.ElementTree import ParseError

from sentinel.codec import CodecClient


class PackagedParserTests(unittest.TestCase):
    def test_external_entity_does_not_read_local_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "private.txt"
            path.write_text("synthetic-do-not-disclose", encoding="utf-8")
            xml = ('<!DOCTYPE Status [<!ENTITY secret SYSTEM "' + path.as_uri()
                   + '">]><Status><SystemUnit><Name>&secret;</Name></SystemUnit></Status>')
            with self.assertRaises(ParseError):
                CodecClient.parse_status(xml.encode())

    def test_recursive_entity_is_refused(self):
        xml = b'<!DOCTYPE Status [<!ENTITY loop "&loop;">]><Status>&loop;</Status>'
        with self.assertRaises(ParseError):
            CodecClient.parse_status(xml)

    def test_entity_amplification_is_bounded_by_shipped_expat(self):
        declarations = ['<!ENTITY e0 "1234567890">']
        for level in range(1, 8):
            declarations.append(f'<!ENTITY e{level} "' + f'&e{level - 1};' * 10 + '">')
        xml = '<!DOCTYPE Status [' + ''.join(declarations) + ']><Status>&e7;</Status>'
        with self.assertRaises(ParseError):
            CodecClient.parse_status(xml.encode())
