"""GitHub route diagnostics and the legacy user service, without host changes."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from ansi_coworker import github_setup, proxy, routing, ui, verification
from ansi_coworker.install import Probe

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = (ROOT / "deploy/Caddyfile").read_text()


class LegacyProxy(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = home / ".local/opt/coworker-proxy"
        directory.mkdir(parents=True)
        self.path = directory / "Caddyfile"
        self.path.write_text(TEMPLATE)
        (directory / "caddy").touch()
        process = home / "proc/42"
        process.mkdir(parents=True)
        (process / "cwd").symlink_to(directory)
        (process / "exe").symlink_to(directory / "caddy")
        self.cmd = process / "cmdline"
        self.cmd.write_bytes(b"caddy\0run\0--config\0Caddyfile\0")
        self.current = SimpleNamespace(
            target=SimpleNamespace(home=home, bundle=ROOT, state=home),
            config=SimpleNamespace(
                redirect="https://spark.example.ts.net/oauth/callback"
            ),
            storage=SimpleNamespace(ok=True),
            receiver=True,
            stale=False,
            expired=False,
            github=SimpleNamespace(signing="test"),
        )
        self.enterContext(patch.object(proxy, "PROC", home / "proc"))
        self.run_cmd = self.enterContext(
            patch.object(proxy, "_run", return_value=b"42")
        )
        self.confirm = self.enterContext(patch.object(ui, "confirm", return_value=True))
        self.verify = self.enterContext(patch.object(routing, "verify"))
        self.ping = self.enterContext(
            patch.object(routing, "github_ping", return_value=True)
        )

    def test_doctor_only_reports_then_setup_repairs_and_closes(self):
        missing = routing.MissingGithubRoute("HTTP 404 (Caddy)")
        self.ping.side_effect = [missing, missing, True, True]
        (result,) = verification.verify(self.current, only=[Probe.SIGNATURE])
        self.assertIn(proxy.UNIT, result.detail)
        self.assertIn(str(self.path), result.detail)
        self.confirm.assert_not_called()
        self.assertEqual(self.path.read_text(), TEMPLATE)
        self.assertTrue(github_setup.signed_route(self.current, repair=True))
        enabled = self.path.read_text()
        self.assertIn("# For a configured", enabled)
        self.assertIn("\n\t@github {", enabled)
        self.assertIn("\n\thandle @github {", enabled)
        self.assertEqual(
            next(self.path.parent.glob("Caddyfile.*")).read_text(), TEMPLATE
        )
        self.assertTrue(proxy.offer(self.current, enable=False))
        self.assertEqual(self.path.read_text(), TEMPLATE)
        self.assertTrue(self.ping.await_args.kwargs["closed"])
        self.assertEqual(self.verify.call_count, 2)

    def test_generated_template_tracks_feedback(self):
        endpoint = routing.Proxy(self.current.config.redirect)
        generated = endpoint.write(self.current.target, feedback=True)
        self.assertIn("\n\t@github {", generated.read_text())
        self.assertIn("spark.example.ts.net", generated.read_text())
        endpoint.write(self.current.target, feedback=False)
        self.assertIn("# @github {", generated.read_text())

    def test_declined_custom_or_unrelated_proxy(self):
        self.confirm.return_value = False
        self.assertFalse(proxy.offer(self.current, enable=True))
        self.assertEqual(self.path.read_text(), TEMPLATE)
        self.confirm.reset_mock()
        self.path.write_text(TEMPLATE.replace("8787", "8888"))
        self.assertFalse(proxy.offer(self.current, enable=True))
        self.cmd.write_bytes(b"caddy\0run\0--config\0other\0")
        self.assertIsNone(proxy.discover(self.current))
        self.confirm.assert_not_called()

    def test_validation_failure_never_restarts(self):
        self.run_cmd.side_effect = [b"42", ValueError("invalid config")]
        self.assertFalse(proxy.offer(self.current, enable=True))
        self.assertEqual(self.path.read_text(), TEMPLATE)
        self.assertEqual(self.run_cmd.call_count, 2)
        self.verify.assert_not_called()

    def test_rollback_on_restart_or_public_failure(self):
        for failure in ("restart", "linear", "signature"):
            error = ValueError("failed")
            self.verify.side_effect = error if failure == "linear" else None
            self.ping.side_effect = error if failure == "signature" else None
            with patch.object(
                proxy,
                "_restart",
                side_effect=[error if failure == "restart" else None, None],
            ) as restart:
                self.assertFalse(proxy.offer(self.current, enable=True))
                self.assertEqual(restart.call_count, 2)
                self.assertEqual(self.path.read_text(), TEMPLATE)


class Diagnostics(unittest.IsolatedAsyncioTestCase):
    async def test_unexpected_status_never_leaks_response(self):
        async def handler(request):
            return web.Response(
                status=status, headers={"Server": server}, text="private"
            )

        app = web.Application()
        app.router.add_post("/webhooks/github", handler)
        async with TestServer(app) as local:
            for status, server, message in (
                (404, "Caddy", "HTTP 404 (Caddy)"),
                (200, "private", "accepted an altered request"),
                (302, "private", "without redirects"),
                (502, "private", "proxy connection"),
            ):
                with self.assertRaises(ValueError) as caught:
                    await routing.github_ping(
                        str(local.make_url("/oauth/callback")), "private"
                    )
                self.assertIn(message, str(caught.exception))
                self.assertNotIn("private", str(caught.exception))
