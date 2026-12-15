"""Exercise the same Markdown renderer used by the demo and receiver."""

import unittest

from ansi_coworker import worklog
from coworker_packing.demo import FakeLinear, ScriptedWorker
from coworker_packing.sample import Settings, conversation


class WorkLogTest(unittest.TestCase):
    def setUp(self):
        self.data = {
            "plan": "Plan",
            "decisions": "Choose []",
            "evidence": "Test cases",
            "next": "Review",
        }
        self.section = worklog.render(self.data, "https://linear.app/example/thread")
        self.saved = {"section": self.section, "digest": worklog.digest(self.section)}

    def test_only_the_owned_bytes_change(self):
        prefix = "日本語  \r\n\r\n- [x] [Brief](<https://example.org>)\r\n\r\n"
        suffix = "\r\n\r\n## Notes\r\n\r\n  Spacing  \n"
        new = worklog.render(
            dict(self.data, next="Ship"), "https://linear.app/example/thread"
        )
        self.assertEqual(
            worklog.replace_section(prefix + self.section + suffix, self.saved, new),
            prefix + new + suffix,
        )
        self.assertEqual(worklog.replace_section("", None, self.section), self.section)

    def test_missing_duplicated_modified_or_unowned_sections_are_conflicts(self):
        for text in (
            "",
            self.section + "\n\n" + self.section,
            self.section + " changed",
            self.section.replace("[]", "{}"),
        ):
            with self.subTest(text=text):
                self.assertIsNone(worklog.replace_section(text, self.saved, "new"))
        for heading in ("## Work log", "### Work LOG", "**Work log**"):
            self.assertIsNone(
                worklog.replace_section("Brief\n\n" + heading, None, "new")
            )
        self.saved["digest"] = "wrong"
        self.assertIsNone(worklog.replace_section(self.section, self.saved, "new"))

    def test_host_rejects_malformed_or_routing_fields(self):
        self.assertTrue(worklog.valid(self.data))
        for bad in (
            {"plan": ""},
            {"issue": "different"},
            {"next": "A\n## Work log"},
            {"evidence": "a" * 401},
            {"subissues": [{"team": "elsewhere"}]},
            {"subissues": ["a"] * 4},
        ):
            self.assertFalse(worklog.valid(self.data | bad))

    def test_demo_keeps_one_section_and_one_link_through_replays(self):
        events = conversation(Settings("ansi", "DEMO"), "offline")
        linear = FakeLinear()
        worker = ScriptedWorker(linear)
        worker.receive(*linear.sign(events["question"]))
        self.assertFalse(linear.description)
        worker.receive(*linear.sign(events["delegate"]))
        self.assertIn("undecided", linear.description)
        for _ in range(2):
            worker.receive(*linear.sign(events["reply"]))
        self.assertTrue(
            linear.description.startswith(events["delegate"].payload["body"])
        )
        self.assertEqual(linear.description.count("## Work log"), 1)
        self.assertIn(events["reply"].payload["body"], linear.description)
        self.assertIn("test_preserves_unicode", linear.description)
        self.assertIn("**Next**", linear.description)
        self.assertIn(events["reply"].thread[2], linear.description)
        self.assertNotIn("undecided", linear.description)
