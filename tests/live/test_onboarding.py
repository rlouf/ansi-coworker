"""Regression cases for pauses, partial connections and small terminals."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from click import unstyle
from test_guided import FUNNEL, QUICK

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

    def test_linear_creation_link_is_copyable_and_tracks_the_selected_route(self):
        for redirect, color in [(FUNNEL, True), (QUICK, False)]:
            path = self.home / "draft"
            with (
                self.subTest(redirect=redirect),
                redirect_stdout(io.StringIO()) as out,
                patch.object(out, "isatty", return_value=True),
                patch.dict(
                    os.environ,
                    TERM="xterm-256color",
                    COLUMNS="38",
                    NO_COLOR="" if color else "1",
                ),
                patch(
                    "click.termui.visible_prompt_func",
                    side_effect=["2", *(["?"] if color else []), "test-client"],
                ),
                patch.object(
                    ui, "hidden", side_effect=["oauth-secret", "signing-secret"]
                ),
            ):
                draft = settings.Draft(path, "setup", "")
                answers = wizard.interview(
                    draft, {}, select_endpoint=lambda _, url=redirect: url
                )
                draft.clear()
            text = out.getvalue()
            link = wizard.app_url(redirect)
            self.assertEqual(
                [line.strip() for line in unstyle(text).splitlines()].count(link), 1
            )
            self.assertEqual("\x1b]8;" in text, color)
            if color:
                self.assertIn(";" + link + "\x1b\\", text)
            self.assertNotIn("oauth-secret", text)
            self.assertNotIn("signing-secret", text)
            self.assertEqual(answers["LINEAR_CLIENT_ID"], "test-client")
            form = urlsplit(link)
            self.assertEqual(
                (form.scheme, form.netloc, form.path),
                ("https", "linear.app", "/settings/api/applications/new"),
            )
            query = parse_qs(form.query, strict_parsing=True)
            self.assertEqual(list(query), ["manifest"])
            (encoded,) = query["manifest"]
            app = json.loads(encoded)
            self.assertEqual(app["schemaVersion"], "1.0.0")
            self.assertEqual(app["distribution"], "private")
            self.assertTrue(app["developer"]["name"])
            self.assertTrue(app["display"]["iconUrl"].endswith("/assets/ansi.png"))
            self.assertEqual(
                app["oauth"],
                {
                    "client_name": "ansi",
                    "client_uri": "https://github.com/rlouf/ansi-coworker",
                    "redirect_uris": [answers["LINEAR_REDIRECT_URI"]],
                    "grant_types": ["authorization_code"],
                },
            )
            self.assertEqual(
                app["webhook"],
                {
                    "enabled": True,
                    "url": redirect.replace("/oauth/callback", "/webhooks/linear"),
                    "resourceTypes": [
                        "AgentSessionEvent",
                        "Issue",
                        "PermissionChange",
                        "OAuthAuthorization",
                    ],
                },
            )

    def test_new_app_after_a_failed_exchange_keeps_only_the_current_route(self):
        path = self.home / "draft"
        draft = settings.Draft(path, "setup", "")
        fields = ["endpoint", "client_id", "client_secret", "webhook_secret"]
        draft.repair = True
        draft.checkpoint(
            fields,
            {
                "LINEAR_REDIRECT_URI": QUICK,
                "LINEAR_CLIENT_ID": "old-client",
                "LINEAR_CLIENT_SECRET": "old-secret",
                "LINEAR_WEBHOOK_SECRET": "old-signing",
            },
        )
        with (
            patch.object(ui, "ask", side_effect=["2", KeyboardInterrupt]),
            self.assertRaises(KeyboardInterrupt),
        ):
            wizard.interview(draft, {}, select_endpoint=lambda _: FUNNEL)
        resumed = settings.Draft(path, "setup", "")
        self.assertEqual(resumed.resume({}), (fields, {"LINEAR_REDIRECT_URI": FUNNEL}))
        self.assertFalse(resumed.repair)
        text = self.output.getvalue()
        self.assertIn(wizard.app_url(FUNNEL), text)
        self.assertNotIn("trycloudflare", text)
        self.assertNotIn("old-secret", text)
        self.assertNotIn("old-signing", text)

    def test_linear_manifest_rejects_noncanonical_saved_urls(self):
        for url in (
            QUICK + "?code=secret",
            QUICK + "/",
            "https://user:pass@example.org/oauth/callback",
        ):
            with self.assertRaises(ValueError):
                wizard.app_url(url)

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
