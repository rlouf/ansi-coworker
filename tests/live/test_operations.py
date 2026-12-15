"""The installation API must work without the terminal or a provider account."""

import io
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import test_setup
from test_setup import OWNER, SECRET, SIGNING

from ansi_coworker import (
    directory,
    github_connection,
    managed,
    operations,
    routing,
    settings,
    verification,
)
from ansi_coworker.github_app import App
from ansi_coworker.operations import (
    Action,
    GitHub,
    Linear,
    Probe,
    apply,
    inspect,
    plan,
    verify,
)


class Operations(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = test_setup.Setup()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.target = fixture.target
        self.answers = settings.unattended({}, settings.read_config(fixture.file))

    def test_import_needs_no_click_rich_or_terminal(self):
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
import sys
from ansi_coworker.operations import inspect, plan, apply, verify
assert not {'click', 'rich', 'ansi_coworker.ui', 'ansi_coworker.wizard'} & sys.modules.keys()
""",
            ],
            stdin=subprocess.DEVNULL,
            check=True,
        )

    def test_preview_decline_and_reapply_without_a_terminal(self):
        t = self.target
        path = os.environ["PATH"]
        with (
            redirect_stdout(io.StringIO()) as output,
            patch("builtins.input", side_effect=AssertionError),
        ):
            before = inspect(t)
            request = Linear("setup", self.answers)
            with (
                patch("pathlib.Path.exists", side_effect=AssertionError),
                patch("builtins.open", side_effect=AssertionError),
            ):
                proposed = plan(before, request)
            self.assertEqual(len(proposed.create), 3)
            self.assertEqual(dict(proposed.changes), self.answers)
            with self.assertRaisesRegex(ValueError, "approved"):
                apply(proposed, approved=False)
            self.assertFalse(t.state.exists())
            self.assertFalse(t.data.exists())
            self.assertEqual(self.fixture.calls, [])
            self.assertEqual(os.environ["PATH"], path)
            apply(proposed, approved=True)
            after = inspect(t)
            self.assertEqual(after.config, proposed.config)
            self.assertEqual(after.config.actors, {OWNER})
            unchanged = plan(after, request)
            self.assertTrue(unchanged.unchanged)
            inode = t.receiver.stat().st_ino
            apply(unchanged, approved=True)
            self.assertEqual(t.receiver.stat().st_ino, inode)
            self.assertEqual(self.fixture.calls, ["boot", "listener", "doctor"])
        self.assertEqual(output.getvalue(), "")
        for secret in SECRET, SIGNING:
            self.assertNotIn(secret, repr((before, after, proposed, request)))

    def test_concurrent_settings_change_invalidates_review_before_any_work(self):
        t = self.target
        proposed = plan(inspect(t), Linear("setup", self.answers))
        with settings.locked(t):
            settings.save(t.receiver, "# another writer\n")
        with self.assertRaisesRegex(ValueError, "receiver.env changed"):
            apply(proposed, approved=True)
        self.assertEqual(self.fixture.calls, [])
        self.assertEqual(t.receiver.read_text(), "# another writer\n")

    def test_github_plan_limits_restarts_and_does_not_build_on_decline(self):
        self.fixture.install_grant()
        gh = github_connection.Connection("owner/repo", "token")
        with (
            patch.object(managed.Services, "running", return_value=True),
            patch.object(managed.Services, "settings_current", return_value=True),
            patch.object(github_connection, "prepare") as prepare,
            patch.object(managed.Services, "replace") as replace,
        ):
            current = inspect(self.target)
            change = plan(current, GitHub(gh))
            self.assertEqual(change.restart, ("runtime",))
            self.assertEqual(change.create, ("GitHub host",))
            with self.assertRaises(ValueError):
                apply(change, approved=False)
            prepare.assert_not_called()
            replace.assert_not_called()
            signed = github_connection.Connection("owner/repo", "token", "signing")
            self.assertEqual(
                plan(current, GitHub(signed)).restart, ("receiver", "runtime")
            )

    def test_webhook_verification_returns_a_repair_and_never_issues_a_patch(self):
        self.fixture.install_grant()
        target = self.target
        gh = github_connection.Connection(
            "owner/*", "", "signing", App("11", "33", "unused"), "14"
        )
        settings.save(target.github, settings.render("", gh.values()))
        with (
            patch.object(managed.Services, "running", return_value=True),
            patch.object(managed.Services, "settings_current", return_value=True),
            patch.object(App, "jwt", return_value="jwt"),
            patch.object(verification, "api", return_value={"url": "old"}) as read,
            patch.object(operations, "api") as write,
            patch.object(routing, "github_ping") as ping,
        ):
            current = inspect(target)
            (result,) = verify(current, only=[Probe.FEEDBACK])
            self.assertFalse(result.ok)
            self.assertEqual(Action(result.repair), Action.UPDATE_HOOK)
            read.assert_called_once_with("jwt", "/app/hook/config")
            change = plan(current, Action(result.repair))
            self.assertTrue(change.webhook.endswith("/webhooks/github"))
            with self.assertRaises(ValueError):
                apply(change, approved=False)
            write.assert_not_called()
            ping.assert_not_called()
            self.assertFalse((target.state / "github-route.checked").exists())

    def test_doctor_checks_independent_connections_even_if_github_settings_are_broken(
        self,
    ):
        self.fixture.install_grant()
        settings.save(self.target.github, "malformed")
        with (
            patch.object(directory, "installed", return_value=None) as grant,
            patch.object(verification.host, "model", return_value="fixture"),
        ):
            output = self.fixture.cli("doctor", status=1)
        self.assertIn("GitHub settings", output)
        self.assertIn("Live model", output)
        self.assertIn("Linear grant", output)
        self.assertIn("Receiver and listener", output)
        grant.assert_awaited_once()

    def test_selective_checks_are_read_only_and_keep_all_failures(self):
        self.fixture.install_grant()
        current = inspect(self.target)
        with (
            patch.object(
                directory, "installed", side_effect=ValueError("Identity unavailable")
            ),
            patch.object(verification.host, "model", side_effect=OSError(SECRET)),
            patch.object(
                github_connection, "verify_account", side_effect=AssertionError
            ),
            redirect_stdout(io.StringIO()) as output,
        ):
            checks = verify(current, only=[Probe.MODEL, Probe.LINEAR])
        self.assertEqual(
            [c.name for c in checks if not c.ok], [Probe.MODEL, Probe.LINEAR]
        )
        self.assertNotIn(SECRET, repr(checks))
        self.assertEqual(output.getvalue(), "")

    def test_scoped_doctor_never_calls_unselected_providers(self):
        self.fixture.install_grant()
        with (
            patch.object(directory, "installed", return_value=None) as grant,
            patch.object(verification.host, "model", side_effect=AssertionError),
            patch.object(managed.health, "snapshot", side_effect=AssertionError),
            patch.object(routing, "probe", side_effect=AssertionError),
        ):
            output = self.fixture.cli("doctor", "--only", "linear")
            self.assertIn("Linear grant", output)
            self.assertNotIn("Live model", output)
            self.fixture.cli("doctor", "--only", "linear", "--only", "github", status=1)
            self.assertEqual(grant.await_count, 2)
            self.fixture.cli("doctor", "--only", "linear", "--workspace", status=2)

    def test_model_plan_does_not_replace_a_profile_added_during_review(self):
        t = self.target
        before = inspect(t, model=False)
        change = plan(
            before, operations.Model("OPENAI_API_KEY", SECRET, "example-model")
        )
        t.profile.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        settings.save(t.profile, "# changed during review")
        with (
            patch.object(operations.provision, "new_profile", return_value="new"),
            self.assertRaisesRegex(ValueError, "model settings changed"),
        ):
            apply(change, approved=True)
        self.assertEqual(t.profile.read_text(), "# changed during review")
        self.assertFalse(t.runtime.exists())
