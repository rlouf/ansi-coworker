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
    funnel,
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

    def test_endpoint_changes_require_approval_and_recheck_the_route(self):
        target = self.target
        before = inspect(target)
        redirect = "https://coworker.example.ts.net/oauth/callback"
        route = funnel.Route(redirect, False)
        proxy = routing.Proxy("https://proxy.example.org/oauth/callback")
        with (
            patch.object(funnel, "sudo") as sudo,
            patch.object(routing, "tunnel") as tunnel,
            patch.object(
                funnel, "inspect", return_value=funnel.Route(redirect, True)
            ) as inspect_route,
        ):
            for action in (Action.LOGIN, route, Action.TUNNEL, proxy):
                with self.assertRaisesRegex(ValueError, "approved"):
                    apply(plan(before, action), approved=False)
            self.assertFalse(target.state.exists())
            inspect_route.assert_not_called()
            with self.assertRaisesRegex(ValueError, "reconnect"):
                apply(plan(before, route), approved=True)
            self.assertFalse((target.state / "funnel.url").exists())
            sudo.assert_not_called()
            tunnel.assert_not_called()
            path = apply(plan(before, proxy), approved=True)
            self.assertIn("proxy.example.org", path.read_text())

    def test_combined_receiver_settings_are_verified_in_both_directions(self):
        self.fixture.install_grant()
        gh = github_connection.Connection(
            "test/demo", "fixture-token", "fixture-signing-value-only"
        )
        settings.save(self.target.github, settings.render("", gh.values()))
        original = self.target.receiver.read_text()
        output = self.fixture.cli(
            "configure", "--only", "webhook_secret", answers=[gh.signing, "y"], status=2
        )
        self.assertIn("different webhook secrets", output)
        self.assertNotIn(gh.signing, output)
        self.assertEqual(self.target.receiver.read_text(), original)
        with self.assertRaisesRegex(ValueError, "different webhook secrets"):
            plan(
                inspect(self.target),
                GitHub(github_connection.Connection(gh.repo, gh.token, SIGNING)),
            )
        with self.assertRaisesRegex(ValueError, "separate GitHub"):
            plan(
                inspect(self.target),
                Linear("configure", {"LINEAR_CLIENT_SECRET": gh.token}),
            )
        # A conflicting pair already on disk must be diagnosed without starting the receiver.
        settings.save(
            self.target.receiver,
            settings.render(original, {"LINEAR_WEBHOOK_SECRET": gh.signing}),
        )
        output = self.fixture.cli("setup", "--check", status=1)
        self.assertIn("Receiver settings", output)
        self.assertNotIn(gh.signing, output)
        with self.assertRaisesRegex(ValueError, "different webhook secrets"):
            plan(inspect(self.target), Action.RECEIVER)
        # Keep each individual integration accessible to repair the pair.
        plan(inspect(self.target), GitHub(None))
        plan(
            inspect(self.target),
            Linear("configure", {"LINEAR_WEBHOOK_SECRET": SIGNING}),
        )

    def test_listener_edits_invalidate_an_upgrade_plan(self):
        self.fixture.install_grant()
        path = self.target.plugin / "plugin.yaml"
        previous = path.read_bytes().replace(b'"ansi-coworker"', b'"ansi-linear"')
        path.write_bytes(previous)
        current = inspect(self.target)
        change = plan(current, Linear("setup", self.answers))
        self.assertTrue(change.update_listener)
        with self.assertRaisesRegex(ValueError, "listener"):
            plan(current, Action.RUNTIME)
        custom = previous.replace(b'"listen"', b'"serve"')
        path.write_bytes(custom)
        with self.assertRaisesRegex(ValueError, "manifest differs"):
            apply(change, approved=True)
        self.assertEqual(path.read_bytes(), custom)

    def test_linear_review_is_invalidated_by_github_rotation(self):
        self.fixture.install_grant()
        original = self.target.receiver.read_text()
        change = plan(
            inspect(self.target),
            Linear("configure", {"LINEAR_WEBHOOK_SECRET": "future-signing"}),
        )
        gh = github_connection.Connection(
            "test/demo", "fixture-token", "future-signing"
        )
        settings.save(self.target.github, settings.render("", gh.values()))
        with self.assertRaisesRegex(ValueError, "GitHub settings changed"):
            apply(change, approved=True)
        self.assertEqual(self.target.receiver.read_text(), original)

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
                directory,
                "installed",
                side_effect=ValueError("Identity unavailable"),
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
