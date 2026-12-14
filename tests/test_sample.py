import json
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from ansi_coworker.__main__ import main, reset
from ansi_coworker.demo import FakeLinear, ScriptedWorker, demo
from ansi_coworker.sample import Settings, conversation

ROOT = Path(__file__).resolve().parents[1]


class ConversationTest(unittest.TestCase):
    def setUp(self):
        self.settings = Settings("ansi", "DEMO")
        self.events = conversation(self.settings, "one")
        self.linear = FakeLinear()
        self.worker = ScriptedWorker(self.linear)

    def send(self, step):
        self.worker.receive(*self.linear.sign(self.events[step]))

    def test_advice_and_delegation_use_distinct_threads_on_one_issue(self):
        self.send("question")
        self.assertIsNone(self.worker.waiting_for)
        self.send("delegate")
        task = self.events["delegate"].thread
        question = self.events["question"].thread
        self.assertEqual(question[:2], task[:2])
        self.assertNotEqual(question, task)
        self.assertEqual(self.worker.waiting_for, task)
        self.send("reply")
        self.assertIsNone(self.worker.waiting_for)
        self.assertEqual(
            [(a.thread, a.kind) for a in self.linear.activities],
            [(question[2], "response"), (task[2], "question"), (task[2], "progress")],
        )

    def test_unrelated_reply_does_not_resume_a_task(self):
        self.send("delegate")
        reply = self.events["reply"]
        for field in ("organization_id", "issue_id", "agent_session_id"):
            other = replace(reply, payload={**reply.payload, field: "another"})
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "thread"),
            ):
                self.worker.receive(*self.linear.sign(other))
        self.assertEqual(self.worker.waiting_for, reply.thread)
        self.send("reply")
        self.assertEqual(len(self.linear.activities), 2)

    def test_duplicate_delivery_cannot_reopen_a_finished_wait(self):
        for step in ("delegate", "delegate", "reply", "reply", "delegate"):
            self.send(step)
        self.assertIsNone(self.worker.waiting_for)
        self.assertEqual(len(self.linear.activities), 2)

    def test_signature_is_bound_to_exact_bytes_and_instance(self):
        raw, signature = self.linear.sign(self.events["delegate"])
        with self.assertRaisesRegex(ValueError, "signature"):
            self.worker.receive(raw + b" ", signature)
        with self.assertRaisesRegex(ValueError, "signature"):
            ScriptedWorker(FakeLinear()).receive(raw, signature)
        self.assertFalse(self.linear.activities)
        self.assertFalse(self.worker.seen)

    def test_ids_are_stable_across_commands_and_distinct_across_runs(self):
        self.assertEqual(self.events, conversation(self.settings, "one"))
        other = conversation(self.settings, "two")
        self.assertNotEqual(
            self.events["question"].thread[1], other["question"].thread[1]
        )
        self.assertEqual(len({event.key for event in self.events.values()}), 3)

    def test_sample_payloads_match_the_declared_fields_and_modes(self):
        def check(name, payload):
            path = ROOT / "workspace" / "events" / f"{name}.json"
            schema = json.loads(path.read_text())
            self.assertEqual(set(payload), set(schema["required"]))
            for field, value in payload.items():
                self.assertIsInstance(value, str)
                self.assertTrue(value)
                spec = schema["properties"][field]
                if "enum" in spec:
                    self.assertIn(value, spec["enum"])

        for step, event in self.events.items():
            check(event.type, event.payload)
            self.send(step)
        for activity in self.linear.activities:
            check("liaison.update", {"kind": activity.kind, "body": activity.body})

    def test_event_preview_needs_no_socket_or_sdk(self):
        with (
            patch("sys.argv", ["ansi-coworker", "event", "delegate", "--run", "one"]),
            redirect_stdout(StringIO()) as output,
        ):
            main()
        preview = json.loads(output.getvalue())
        self.assertEqual(preview["type"], "linear.request")
        self.assertEqual(preview["payload"]["mode"], "delegate")


class CheckoutTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "config").mkdir()
        (self.root / "workspace").mkdir()
        self.source = self.root / "examples/packing-list"
        self.source.mkdir(parents=True)
        (self.source / "packlist.py").write_text("baseline")

    def test_local_settings_override_example(self):
        (self.root / "config/local.toml").write_text('app_name = "Scout"\nteam = "QA"')
        with redirect_stdout(StringIO()) as out:
            demo(Settings.load(self.root))
        self.assertIn("QA-1", out.getvalue())
        self.assertIn("@Scout", out.getvalue())

    def test_bad_settings_fail_early(self):
        for config in (
            'team="QA"',
            'team="x"\napp_name="ansi"',
            'team="QA"\napp_name=4',
        ):
            (self.root / "config/local.toml").write_text(config)
            with self.subTest(config=config), self.assertRaises(ValueError):
                Settings.load(self.root)

    def test_reset_restores_the_sample_and_preserves_previous_work(self):
        target = self.root / "workspace/packing-list/packlist.py"
        with redirect_stdout(StringIO()):
            reset(self.root)
            target.write_text("work in progress")
            reset(self.root)
        self.assertEqual(target.read_text(), "baseline")
        (backup,) = (self.root / ".state").glob("previous-*/packing-list/packlist.py")
        self.assertEqual(backup.read_text(), "work in progress")

    def test_reset_refuses_a_link_to_another_checkout(self):
        (self.root / "workspace/packing-list").symlink_to(self.source)
        with self.assertRaisesRegex(ValueError, "symlink"):
            reset(self.root)
        self.assertEqual((self.source / "packlist.py").read_text(), "baseline")
