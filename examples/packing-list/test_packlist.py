import subprocess
import sys
import unittest
from pathlib import Path


class PackingListTest(unittest.TestCase):
    def render(self, *items: str) -> str:
        result = subprocess.run(
            [sys.executable, Path(__file__).with_name("packlist.py"), *items],
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        self.assertEqual(result.stderr, "")
        return result.stdout

    def test_empty_list_produces_no_output(self):
        self.assertEqual(self.render(), "")

    def test_preserves_order_spaces_and_duplicates(self):
        self.assertEqual(
            self.render("jacket", "spare socks", "jacket"),
            "- jacket\n- spare socks\n- jacket\n",
        )

    def test_preserves_unicode(self):
        self.assertEqual(self.render("café", "帽子"), "- café\n- 帽子\n")
