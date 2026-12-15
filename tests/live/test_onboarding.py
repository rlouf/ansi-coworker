"""Regression cases for pauses, partial connections and small terminals."""

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from click import unstyle
from test_guided import QUICK

from ansi_coworker import (
    directory,
    github_connection,
    github_setup,
    guided,
    routing,
    settings,
    ui,
    wizard,
)
from ansi_coworker.github_app import App


class Onboarding(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def test_setup_help_before_uv(self):
        launcher = Path(__file__).resolve().parents[2] / "ansi-coworker"
        result = subprocess.run(
            [launcher, "setup", "--help"],
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("--github", result.stdout)
        self.assertFalse((self.home / ".local").exists())

    def test_retry_only_transport_failures_during_handover(self):
        with (
            patch.object(routing, "RETRY_INTERVAL", 0),
            patch.object(
                routing,
                "check_routes",
                side_effect=[TimeoutError(), None, ValueError("Block GET /admin")],
            ) as check,
        ):
            target = type("Target", (), {"state": self.home})()
            routing.verify(target, QUICK, active=True, handover=True)
            self.assertEqual(check.await_count, 2)
            with self.assertRaisesRegex(ValueError, "Block GET /admin"):
                routing.verify(target, QUICK, active=True, handover=True)
            self.assertEqual(check.await_count, 3)

    def test_diagnose_once_then_retry(self):
        with (
            patch.object(guided, "conversation", side_effect=["pending", "verified"]),
            patch.object(ui, "ask", side_effect=["1", "2"]),
            patch.object(guided.operations, "inspect", return_value="current"),
            patch.object(guided.operations, "verify", return_value=[]) as verify,
        ):
            self.assertEqual(guided.test_reply(None), "verified")
            verify.assert_called_once_with(
                "current", only=[guided.operations.Probe.DELIVERY]
            )

    def test_resume_rejected_exchange_without_reusing_bad_secret(self):
        path = self.home / "draft"
        draft = settings.Draft(path, "setup", "")
        answers = {
            settings.key(k): v
            for k, v in (
                ("endpoint", QUICK),
                ("client_id", "client"),
                ("client_secret", "bad"),
                ("webhook_secret", "separate"),
            )
        }
        with (
            patch.object(
                directory,
                "discover",
                side_effect=[directory.ExchangeRejected("rejected"), "grant"],
            ) as discover,
            patch.object(ui, "ask", side_effect=["", "1"]),
            patch.object(ui, "hidden", return_value="replacement"),
            patch.object(ui, "confirm", return_value=True),
        ):
            self.assertIsNone(wizard.first_grant(None, draft, answers))
            resumed = settings.Draft(path, "setup", "")
            _, saved = resumed.resume({})
            self.assertTrue(resumed.repair)
            self.assertEqual(wizard.first_grant(None, resumed, saved), "grant")
            self.assertEqual(discover.await_count, 2)
            self.assertEqual(
                saved, answers | {settings.key("client_secret"): "replacement"}
            )
            self.assertNotIn("replacement", self.output.getvalue())

    def test_feedback_requires_route(self):
        app = github_connection.Connection(
            "owner/*", "", "signed", App("1", "2", "unused"), "3"
        )
        github_setup.instructions(app, QUICK)
        self.assertIn("feedback pending", self.output.getvalue())
        self.assertNotIn("watched automatically", self.output.getvalue())
        github_setup.instructions(app, QUICK, verified=True)
        self.assertIn("watched automatically", self.output.getvalue())

    def test_filter_keeps_stable_numbers_for_duplicate_names(self):
        people = {"first": "Sam", "other": "Jo", "last": "Sam"}
        with patch.object(ui, "ask", side_effect=["sam", "3"]):
            self.assertEqual(
                wizard.select_members(people, people=True), {"last": "Sam"}
            )
        self.assertEqual(self.output.getvalue().count("3  Sam"), 2)

    def test_narrow_summary_and_timer(self):
        url = "https://" + "a" * 50 + ".example.org"
        with (
            patch.object(self.output, "isatty", return_value=True),
            patch.dict(os.environ, TERM="xterm-256color", COLUMNS="56", NO_COLOR=""),
        ):
            ui.rows([("Origin", url), ("Team", "Example")])
            with ui.countdown() as tick:
                tick("Waiting for the tunnel to reach the running receiver", 120)
                tick("Waiting for the tunnel to reach the running receiver", 119)
        text = unstyle(self.output.getvalue())
        self.assertIn(url, text)
        self.assertRegex(text, r"Team +Example")
        self.assertIn("1:59 left", text)
        self.assertEqual(text.count("Waiting for"), 1)
