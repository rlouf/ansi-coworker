"""Exercise the public Click command line without contacting providers."""

import getpass
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from ansi_coworker import control, ui, wizard
from ansi_coworker.__main__ import cli


class Commands(unittest.TestCase):
    def invoke(self, *args, status=0, answers=None):
        result = CliRunner().invoke(cli, args, input=answers, prog_name="ansi-coworker")
        self.assertEqual(result.exit_code, status, result.output or result.exception)
        return result.output

    def test_setup_help_needs_no_host_or_credentials(self):
        with patch.object(control, "run") as run:
            self.assertIn("ansi-coworker setup", self.invoke("-h"))
            help_text = self.invoke("setup", "--help")
            self.assertIn("Ctrl-C", help_text)
            self.assertIn("--github", help_text)
            self.assertIn("--config FILE", help_text)
            self.assertIn("--only", self.invoke("configure", "-h"))
            run.assert_not_called()

    def test_event_preview_needs_no_socket_or_sdk(self):
        preview = json.loads(self.invoke("event", "delegate", "--run", "one"))
        self.assertEqual(preview["type"], "linear.request")
        self.assertEqual(preview["payload"]["mode"], "delegate")

    def test_reject_conflicting_modes_before_dispatch(self):
        for args in (
            ("setup", "--check", "--prepare-only"),
            ("setup", "--github", "--config", "example.toml"),
            ("configure", "--only", "team_id", "--discard-draft"),
            ("deliveries", "--retry", "--confirm-absent"),
            ("workflow",),
            ("workflow", "--disable", "--apply"),
        ):
            with self.subTest(args=args):
                self.assertIn("Choose", self.invoke(*args, status=2))
        self.assertIn("--config", self.invoke("setup", "--apply", status=2))

    def test_forward_typed_arguments_and_defaults(self):
        with patch.object(control, "run") as run:
            self.invoke("configure", "--config", "settings.toml", "--apply")
            command, root = run.call_args.args
            args = run.call_args.kwargs
            self.assertEqual(root, Path.cwd())
            self.assertEqual(command, "configure")
            self.assertEqual(args["config"], Path("settings.toml"))
            self.assertTrue(args["apply"])
        with patch("ansi_coworker.bridge.server.run") as run:
            self.invoke("serve", "--port", "0")
            self.assertEqual(run.call_args.kwargs["port"], 0)
            self.invoke("workflow", "--dry-run", "--ci-app-id", "123")
            args = run.call_args.kwargs
            self.assertEqual(
                (args["in_progress"], args["in_review"]), ("In Progress", "In Review")
            )
            self.assertEqual(args["ci_app_id"], 123)
            self.assertEqual(run.call_args.args, ("workflow",))
            self.assertFalse(args["apply"])

    def test_visible_prompts_retry_invalid_answers_and_default_to_no(self):
        def interview(*_, **kwargs):
            self.assertEqual(ui.ask("Number", default="1", choices=["1", "2"]), "1")
            self.assertTrue(ui.confirm("Continue?"))
            self.assertFalse(ui.confirm("Apply?"))

        with patch.object(control, "run", side_effect=interview):
            output = self.invoke("setup", answers="9\n\nmaybe\ny\n\n")
        self.assertEqual(output.count("Number [1] > "), 2)
        self.assertEqual(output.count("Continue? [y/N] "), 2)
        self.assertNotIn("\033", output)

    def test_eof_pauses_setup(self):
        with patch.object(
            control, "run", side_effect=lambda *_, **kwargs: ui.ask("Name")
        ):
            self.assertIn("Paused", self.invoke("setup", answers="", status=130))

    def test_no_visible_fallback_when_secret_input_is_unavailable(self):
        with (
            patch("getpass.getpass", side_effect=getpass.GetPassWarning),
            patch("click.prompt") as visible,
            self.assertRaisesRegex(ValueError, "hidden input"),
        ):
            wizard.read_answer("webhook_secret")
        visible.assert_not_called()
