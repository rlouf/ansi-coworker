"""Exercise wizard failures with disposable host profiles and loopback routes."""

import asyncio
import io
import json
import os
import secrets
import ssl
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import ANY, patch

from aiohttp import (
    ClientConnectorDNSError,
    ClientResponseError,
    ClientSession,
    UnixConnector,
    web,
)
from aiohttp.test_utils import TestServer
from click import unstyle
from test_setup import ANSWERS, ORIGIN, ROOT, SECRET, SIGNING

from ansi_coworker import (
    bootstrap,
    control,
    endpoints,
    funnel,
    github_setup,
    guided,
    managed,
    operations,
    prerequisites,
    provision,
    routing,
    settings,
    ui,
    wizard,
)
from ansi_coworker.bridge import state
from ansi_coworker.install import Installation

QUICK = "https://new-example.trycloudflare.com/oauth/callback"
NODE = "coworker.example-tail.ts.net"
FUNNEL = f"https://{NODE}/oauth/callback"


class Routes(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_starting_is_distinct_from_a_wrong_receipt(self):
        app = web.Application()

        async def starting(request):
            return web.Response(status=530)

        app.router.add_get(settings.CALLBACK, starting)
        async with TestServer(app) as local, ClientSession() as client:
            with self.assertRaises(ClientResponseError) as failed:
                await routing.check_routes(
                    client, str(local.make_url("/")).rstrip("/"), "nonce", b"", ""
                )
            self.assertEqual(failed.exception.status, 530)

    async def test_only_real_path_and_signed_bytes_reach_probe(self):
        app = routing.probe_app("nonce", b"raw", "digest")
        async with TestServer(app) as local, ClientSession() as client:
            origin = str(local.make_url("/")).rstrip("/")
            await routing.check_routes(client, origin, "nonce", b"raw", "digest")
            for body, signature in ((b"changed", "digest"), (b"raw", "edited")):
                with self.assertRaisesRegex(ValueError, "POST /webhooks/linear"):
                    await routing.check_routes(client, origin, "nonce", body, signature)
            with self.assertRaisesRegex(ValueError, "GET /oauth/callback"):
                await routing.check_routes(
                    client, origin + "/wrong", "nonce", b"raw", "digest"
                )

    async def test_admin_route_is_never_accepted(self):
        app = routing.probe_app("nonce", b"raw", "digest")

        async def exposed(request):
            return web.Response()

        app.router.add_get("/admin", exposed)
        async with TestServer(app) as local, ClientSession() as client:
            with self.assertRaisesRegex(ValueError, "Block GET /admin"):
                await routing.check_routes(
                    client,
                    str(local.make_url("/")).rstrip("/"),
                    "nonce",
                    b"raw",
                    "digest",
                )


class FirstUse(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                {"HOME": str(self.home), "PATH": os.environ["PATH"]},
                clear=True,
            )
        )
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.target = Installation(ROOT)
        self.enterContext(settings.locked(self.target))
        self.services = managed.Services(self.target)

    def tearDown(self):
        self.services.rollback()
        self.assertNotIn(SECRET, self.output.getvalue())
        self.assertNotIn(SIGNING, self.output.getvalue())

    def test_bad_checksum_leaves_no_executable(self):
        with (
            patch("urllib.request.urlopen", return_value=io.BytesIO(b"wrong")),
            self.assertRaisesRegex(ValueError, "checksum"),
        ):
            bootstrap.install("ansi")
        self.assertFalse(bootstrap.path("ansi").exists())

    def test_model_setup_and_private_environments(self):
        with (
            patch(
                "click.termui.visible_prompt_func",
                side_effect=["?", "1", "", "y", "y", "y", "y"],
            ),
            patch.object(ui, "hidden", side_effect=[SECRET, SIGNING]),
            patch.object(
                provision,
                "new_profile",
                return_value='[[models]]\ndefault = true\napi_key_env = "ANTHROPIC_API_KEY"\n',
            ) as init,
            patch.object(
                provision.host,
                "model",
                side_effect=[None, ValueError("Invalid key"), None, None],
            ),
        ):
            prerequisites.verify_model(self.target)
        init.assert_called_once_with(
            self.target, "ANTHROPIC_API_KEY", "claude-sonnet-4-6", endpoint=None
        )
        self.assertIn("Anthropic API key", self.output.getvalue())
        for file in (self.target.runtime, self.target.profile):
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        os.environ.update(
            LINEAR_CLIENT_SECRET=SECRET, GITHUB_TOKEN=SECRET, UNRELATED_KEY=SECRET
        )
        runtime = self.target.runtime_env()
        self.assertNotIn(SECRET, runtime.values())
        self.assertEqual(runtime["ANTHROPIC_API_KEY"], SIGNING)
        self.assertNotIn(SIGNING, self.target.profile.read_text())
        self.assertNotIn(SIGNING, managed.local_env(self.target).values())

    def codex_login(self, home):
        home.mkdir(mode=0o700)
        settings.save(
            home / "auth.json", json.dumps({"tokens": {"access_token": SECRET}})
        )

    def test_codex_is_recommended_only_for_a_chatgpt_login(self):
        home = self.home / ".codex"
        self.codex_login(home)
        with (
            patch.dict(os.environ, OPENAI_API_KEY=SIGNING),
            patch(
                "click.termui.visible_prompt_func", side_effect=["", "", "y", "n"]
            ) as prompt,
            patch.object(ui, "hidden", side_effect=AssertionError),
            patch.object(provision.host, "model", return_value="liaison"),
            patch.object(
                provision,
                "new_profile",
                return_value='[[models]]\ndefault=true\napi="codex-responses"\n',
            ) as init,
        ):
            prerequisites.verify_model(self.target, always_on=True)
            self.assertNotIn("OPENAI_API_KEY", self.target.runtime_env())
        self.assertIn("Provider [3]", prompt.call_args_list[0].args[0])
        init.assert_called_once_with(
            self.target, None, "gpt-5.3-codex", codex_home=home
        )
        output = unstyle(self.output.getvalue())
        labels = [
            "Anthropic (API Key)",
            "OpenAI (API Key)",
            "Codex Subscription",
            "OpenAI-compatible endpoint (API Key)",
        ]
        self.assertEqual(sorted(labels, key=output.index), labels)
        self.assertFalse(self.target.runtime.exists())
        self.assertNotIn(SECRET, self.target.profile.read_text())
        self.assertEqual(self.target.profile.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("CODEX_HOME", managed.local_env(self.target))

    def test_cli_alone_and_api_key_files_do_not_offer_subscription(self):
        home = self.home / ".codex"
        home.mkdir()
        for contents in (
            None,
            "bad",
            "[]",
            '{"tokens":null}',
            '{"OPENAI_API_KEY":"fixture"}',
        ):
            if contents is not None:
                settings.save(home / "auth.json", contents)
            with (
                self.subTest(contents=contents),
                patch("shutil.which", return_value="/usr/bin/codex"),
                patch("click.termui.visible_prompt_func", side_effect=["2", ""]),
                patch.object(ui, "hidden", return_value=SIGNING),
            ):
                action = prerequisites.choose_provider(self.target)
                self.assertEqual(action.variable, "OPENAI_API_KEY")
        self.assertNotIn("Codex Subscription", self.output.getvalue())
        self.assertIn("codex login --device-auth", self.output.getvalue())

    def test_codex_custom_home_survives_restart_without_copying_tokens(self):
        home = self.home / "other codex"
        self.codex_login(home)
        profile = '[[models]]\ndefault=true\napi="codex-responses"\n'
        with (
            patch.dict(os.environ, CODEX_HOME=str(home)),
            patch(
                "click.termui.visible_prompt_func", side_effect=["3", "my-model", "y"]
            ),
            patch.object(provision.host, "model", return_value="liaison"),
            patch.object(provision, "new_profile", return_value=profile),
        ):
            prerequisites.model(self.target)
        self.assertEqual(
            settings.existing(self.target.runtime.read_text()),
            {"CODEX_HOME": str(home)},
        )
        self.assertEqual(Installation().runtime_env()["CODEX_HOME"], str(home))
        self.assertNotIn("CODEX_HOME", managed.local_env(self.target))
        self.assertEqual(self.target.profile.read_text(), profile)
        with (
            patch.object(
                provision.host,
                "model",
                side_effect=["liaison", ValueError("provider unavailable")],
            ),
            patch.object(ui, "confirm", return_value=True) as confirm,
            self.assertRaisesRegex(ValueError, "codex login"),
        ):
            prerequisites.verify_model(self.target, always_on=True)
        confirm.assert_called_once()
        self.assertNotIn("Replace the model key", self.output.getvalue())

    def test_codex_consent_and_disappearing_login_leave_no_profile(self):
        home = self.home / ".codex"
        self.codex_login(home)
        with (
            patch("click.termui.visible_prompt_func", side_effect=["3", "", "n"]),
            self.assertRaisesRegex(ValueError, "No new model"),
        ):
            prerequisites.model(self.target)
        current = operations.inspect(self.target, model=False)
        plan = operations.plan(current, operations.Codex(home, "gpt-5.3-codex"))
        (home / "auth.json").unlink()
        with self.assertRaisesRegex(ValueError, "codex login"):
            operations.apply(plan, approved=True)
        self.assertFalse(self.target.runtime.exists())
        self.assertFalse(self.target.profile.exists())

    def test_compatible_endpoint_uses_its_own_key_and_model_id(self):
        endpoint = "http://127.0.0.1:8000/v1/chat/completions"
        with (
            patch.dict(os.environ, OPENAI_API_KEY=SECRET),
            patch(
                "click.termui.visible_prompt_func",
                side_effect=[
                    "4",
                    "http://remote.invalid",
                    "http://127.0.0.1:8000/v1/",
                    "org/name:latest",
                    "y",
                    "n",
                ],
            ),
            patch.object(ui, "hidden", return_value=SIGNING) as key,
            patch.object(provision.host, "model", return_value="liaison"),
            patch.object(
                provision,
                "new_profile",
                return_value='[[models]]\ndefault=true\napi_key_env="OPENAI_COMPATIBLE_API_KEY"\n',
            ) as init,
        ):
            prerequisites.verify_model(self.target, always_on=True)
            self.assertNotIn("OPENAI_API_KEY", self.target.runtime_env())
        key.assert_called_once_with("OPENAI_COMPATIBLE_API_KEY (hidden)")
        init.assert_called_once_with(
            self.target, provision.COMPAT_KEY, "org/name:latest", endpoint=endpoint
        )
        self.assertIn(endpoint, self.output.getvalue())
        self.assertEqual(
            settings.existing(self.target.runtime.read_text()),
            {provision.COMPAT_KEY: SIGNING},
        )
        self.assertEqual(Installation().runtime_env()[provision.COMPAT_KEY], SIGNING)
        self.assertNotIn(SIGNING, managed.local_env(self.target).values())

    def test_compatible_url_validation_and_normalization(self):
        full = "https://api.example.org/v1/chat/completions"
        for url in ("https://api.example.org", "https://api.example.org/v1/", full):
            self.assertEqual(provision.compatible_url(url), full)
        for url in (
            "http://[::1]:8000",
            "http://localhost:9000",
            "https://api.example.org/custom/v1",
        ):
            self.assertTrue(provision.compatible_url(url).endswith("/chat/completions"))
        for url in (
            "",
            "file:///tmp/x",
            "http://remote.example/v1",
            "https://user:pass@host",
            "https://host?key=test",
            "https://host/#key",
            "https://[bad",
            "https://host:99999",
            "https://host name",
            "https://host\\bad",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                provision.compatible_url(url)

    def test_permanent_tls_failure_and_retry(self):
        with (
            patch.object(routing, "check_routes", side_effect=ssl.SSLError()),
            self.assertRaisesRegex(ValueError, "HTTPS verification failed"),
        ):
            routing.verify(self.target, ORIGIN + settings.CALLBACK, active=True)
        with (
            patch(
                "click.termui.visible_prompt_func", side_effect=["3", ORIGIN, "", "y"]
            ),
            patch.object(
                routing, "verify", side_effect=[ValueError("Check callback"), None]
            ) as verify,
        ):
            self.assertEqual(
                endpoints.choose(self.services, None), ORIGIN + settings.CALLBACK
            )
        self.assertEqual(verify.call_count, 2)
        self.assertIn("Check callback", self.output.getvalue())
        self.assertIn("127.0.0.1:8787", (self.target.state / "Caddyfile").read_text())

    def test_declined_tunnel_does_not_download_or_start(self):
        with (
            patch("click.termui.visible_prompt_func", side_effect=["?", "2", "n"]),
            patch.object(bootstrap, "install") as install,
            self.assertRaisesRegex(ValueError, "No tunnel"),
        ):
            endpoints.choose(self.services, None)
        self.assertIn("open-source tailscaled", self.output.getvalue())
        self.assertFalse(install.called)
        self.assertFalse(self.services.children)

    def test_new_url_replaces_expired_tunnel_and_only_owned_process_stops(self):
        # Behave like the local Quick Tunnel metadata endpoint. Never contact Cloudflare.
        binary = self.home / "fixture"
        binary.write_text(f"""#!{sys.executable}
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        assert self.path == '/quicktunnel'
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{{"hostname":"new-example.trycloudflare.com"}}')
port = int(sys.argv[sys.argv.index('--metrics')+1].split(':')[1])
HTTPServer(('127.0.0.1',port),Handler).serve_forever()
""")
        binary.chmod(0o700)
        with (
            patch("click.termui.visible_prompt_func", side_effect=["2", "y"]),
            patch.object(bootstrap, "install", return_value=binary),
            patch.object(routing, "RETRY_INTERVAL", 0),
            patch.object(
                routing,
                "check_routes",
                side_effect=[
                    ClientConnectorDNSError(None, OSError()),
                    ClientResponseError(None, (), status=530),
                    None,
                ],
            ) as check,
        ):
            self.assertEqual(
                endpoints.choose(self.services, QUICK.replace("new", "old")), QUICK
            )
            self.assertEqual(check.await_count, 3)
            self.assertEqual(
                check.await_args_list[0].args[1:], check.await_args.args[1:]
            )
            self.assertIsNot(check.await_args_list[0].args[0], check.await_args.args[0])
            output = self.output.getvalue()
            self.assertIn("Cloudflare assigned", output)
            self.assertIn("retries automatically", output)
            self.assertIn("DNS lookup failed", output)
            self.assertIn("HTTP 530", output)
            self.assertNotIn("Retry the check", output)
            self.assertEqual(routing.current(self.services), QUICK)
            self.assertIn("Update BOTH URLs", self.output.getvalue())
            rules = (self.target.state / "quick.yml").read_text()
            self.assertIn("public.sock", rules)
            self.assertIn("http_status:404", rules)
            # Cancelling another run leaves the previous tunnel untouched.
            managed.Services(self.target).rollback()
            self.assertTrue(self.services.running("tunnel"))
            self.services.rollback()
            self.assertFalse(self.services.running("tunnel"))

    def test_tunnel_timeout_offers_another_check_without_reopening_the_tunnel(self):
        with (
            patch("click.termui.visible_prompt_func", side_effect=["2", "y", "y"]),
            patch.object(operations, "apply", return_value=QUICK) as launch,
            patch.object(routing, "TUNNEL_WAIT", 1),
            patch.object(routing, "check_routes", side_effect=[TimeoutError(), None]),
        ):
            self.assertEqual(endpoints.choose(self.services, None), QUICK)
        launch.assert_called_once()
        self.assertIn(
            "Automatic retries ended. HTTPS request timed out.", self.output.getvalue()
        )
        self.assertFalse((self.target.state / "public.sock").exists())

    def test_no_startup_retry_for_misrouted_requests_or_a_running_receiver(self):
        for active, error, message in (
            (False, ValueError("Block GET /admin"), "Block GET /admin"),
            (True, TimeoutError(), "HTTPS verification failed"),
        ):
            with (
                self.subTest(active=active),
                patch.object(
                    routing, "check_routes", side_effect=[error, None]
                ) as check,
                self.assertRaisesRegex(ValueError, message),
            ):
                routing.verify(self.target, QUICK, active=active)
            check.assert_awaited_once()

    def test_interrupted_setup_closes_its_tunnel(self):
        def cancel(services, previous, *, persistent):
            self.assertFalse(persistent)
            services.launch("tunnel", ["sleep", "100"], {}, self.home)
            raise KeyboardInterrupt

        with (
            patch.object(prerequisites, "verify_model"),
            patch.object(self.target, "check_workspace") as check,
            patch.object(endpoints, "choose", side_effect=cancel),
            self.assertRaises(KeyboardInterrupt),
        ):
            guided.setup(self.target)
        check.assert_called_once_with(ROOT / "live")
        self.assertFalse(self.services.running("tunnel"))

    @unittest.skipUnless(sys.platform == "linux", "Linux process ownership")
    def test_immediate_rollback_does_not_depend_on_proc_environ(self):
        self.services.launch("tunnel", ["sleep", "100"], {}, self.home)
        child = self.services.children["tunnel"]
        record = self.services.record("tunnel")
        original = record.read_text()
        other = managed.Services(self.target)
        with patch.object(Path, "read_bytes", return_value=b""):
            self.assertFalse(other.running("tunnel"))
            try:
                settings.save(
                    record, json.dumps({"pid": child.process.pid, "instance": "wrong"})
                )
                self.assertFalse(self.services.running("tunnel"))
            finally:
                settings.save(record, original)
            self.assertTrue(self.services.running("tunnel"))
            self.services.rollback()
        self.assertIsNotNone(child.process.poll())
        self.assertFalse(record.exists())

    def test_workspace_failure_preserves_answers_and_precedes_a_new_tunnel(self):
        target = self.target
        target.workspace.mkdir(parents=True)
        settings.save(target.draft, SECRET)
        report = {
            "ok": False,
            "checks": [
                {"name": "plugins", "status": "error", "detail": SECRET},
                {"name": "vm", "status": "warn"},
                {"name": SIGNING, "status": "error"},
            ],
        }
        failure = subprocess.CompletedProcess(
            [], 1, json.dumps(report).encode(), SIGNING.encode()
        )
        with (
            patch.object(prerequisites, "verify_model"),
            patch.object(endpoints, "choose") as choose,
            patch("subprocess.run", return_value=failure) as run,
            self.assertRaises(ValueError) as raised,
        ):
            guided.setup(target)
        message = str(raised.exception)
        self.assertIn("ansi doctor failed (plugins)", message)
        self.assertIn("./ansi-coworker doctor --workspace", message)
        self.assertNotIn(SECRET, message)
        self.assertNotIn(SIGNING, message)
        self.assertEqual(run.call_args.args[0], ("ansi", "doctor", "--json"))
        self.assertEqual(run.call_args.kwargs["cwd"], target.workspace)
        choose.assert_not_called()
        self.assertEqual(target.draft.read_text(), SECRET)
        self.assertFalse(target.receiver.exists())

    def test_unreadable_doctor_output_still_blocks_activation(self):
        for data in (SECRET.encode(), b'{"ok": true}', b'{"checks": null}'):
            failure = subprocess.CompletedProcess([], 1, data, SIGNING.encode())
            with (
                patch("subprocess.run", return_value=failure),
                self.assertRaisesRegex(ValueError, "doctor --workspace") as raised,
            ):
                self.target.check_workspace(self.target.workspace)
            self.assertNotIn(SECRET, str(raised.exception))
            self.assertNotIn(SIGNING, str(raised.exception))

    def test_stale_pid_never_signals_another_process(self):
        settings.save(
            self.services.record("runtime"),
            json.dumps({"pid": os.getpid(), "instance": "f" * 32}),
        )
        with patch("signal.pidfd_send_signal", create=True) as send:
            self.services.stop("runtime")
            send.assert_not_called()

    def test_status_checks_the_configured_tunnel_even_without_a_record(self):
        values = {
            settings.key(k): settings.validate(k, v)
            for k, v in zip(wizard.FIELDS, ANSWERS)
        }
        with (
            closing(state.connect(self.target.state)),
            patch.object(
                managed.health,
                "snapshot",
                return_value={
                    "access": "enabled",
                    "listener": {"status": "connected"},
                    "alerts": [],
                },
            ),
        ):
            settings.save(self.target.receiver, settings.render("", values))
            control.status(self.target)  # Permanent ingress needs no tunnel.
            values["LINEAR_REDIRECT_URI"] = QUICK
            settings.save(self.target.receiver, settings.render("", values))
            for current in (None, QUICK.replace("new", "old")):
                with patch.object(routing, "current", return_value=current):
                    with self.assertRaises(SystemExit) as result:
                        control.status(self.target)
                    self.assertEqual(result.exception.code, 1)
                    self.assertIn(routing.RENEW, self.output.getvalue())
            with patch.object(routing, "current", return_value=QUICK):
                control.status(self.target)

    def tailscale(self):
        # Exercise the real CLI arguments and JSON parsing without a tailnet.
        os.environ.update(
            PATH=f"{self.home}:{os.environ['PATH']}", LINEAR_CLIENT_SECRET=SECRET
        )
        tool = self.home / "tailscale"
        tool.write_text(f"""#!{sys.executable}
import os, sys
from pathlib import Path
assert 'LINEAR_CLIENT_SECRET' not in os.environ
files = {{
    'status --json --peers=false': 'node',
    'funnel status --json': 'serve',
    'funnel --help': 'help',
}}
name = files[' '.join(sys.argv[1:])]
print((Path.home()/name).read_text(), file=sys.stderr if name == 'help' else sys.stdout)
""")
        tool.chmod(0o700)
        self.node = self.home / "node"
        self.serve = self.home / "serve"
        self.running = json.dumps(
            {"BackendState": "Running", "Self": {"DNSName": NODE + "."}}
        )
        self.node.write_text(self.running)
        self.serve.write_text("{}")
        (self.home / "help").write_text("unix:/path")
        self.proxy = "unix:" + str(self.target.state / "funnel.sock")
        self.config = {
            "TCP": {"443": {"HTTPS": True}},
            "Web": {NODE + ":443": {"Handlers": {"/": {"Proxy": self.proxy}}}},
            "AllowFunnel": {NODE + ":443": True},
        }
        return self.enterContext(patch.object(funnel, "sudo"))

    def test_funnel_login_publication_reuse_and_missing_route(self):
        sudo = self.tailscale()
        self.node.write_text('{"BackendState":"NeedsLogin"}')

        def execute(*args):
            if args == ("up",):
                self.node.write_text(self.running)
            else:
                self.assertEqual(args, ("funnel", "--bg", "--https=443", self.proxy))
                self.serve.write_text(json.dumps(self.config))

        sudo.side_effect = execute
        with (
            patch("click.termui.visible_prompt_func", side_effect=["1", "y", "y", ""]),
            patch.object(routing, "probe") as probe,
            patch.object(bootstrap, "install") as download,
        ):
            self.assertEqual(endpoints.choose(self.services, None), FUNNEL)
            self.assertEqual(endpoints.choose(self.services, FUNNEL), FUNNEL)
            probe.assert_awaited_with(
                self.target, FUNNEL, False, feedback=False, progress=ANY
            )
            self.assertEqual(probe.await_count, 2)
            download.assert_not_called()
        self.assertEqual(sudo.call_count, 2)
        self.assertTrue(funnel.check(self.target, FUNNEL))
        self.node.write_text(self.running.replace("coworker", "renamed"))
        with self.assertRaisesRegex(ValueError, "reconnect"):
            funnel.check(self.target, FUNNEL)
        self.node.write_text(self.running)
        self.serve.write_text("{}")
        with self.assertRaisesRegex(ValueError, "reconnect"):
            routing.verify(self.target, FUNNEL, active=True)

    def test_funnel_requires_separate_login_and_publication_consent(self):
        sudo = self.tailscale()
        self.node.write_text('{"BackendState":"Stopped"}')
        with (
            patch("click.termui.visible_prompt_func", return_value=""),
            self.assertRaisesRegex(ValueError, "Sign in"),
        ):
            endpoints.setup_funnel(self.target)
        self.node.write_text(self.running)
        with (
            patch("click.termui.visible_prompt_func", return_value="n"),
            self.assertRaisesRegex(ValueError, "cancelled"),
        ):
            endpoints.setup_funnel(self.target)
        (self.home / "help").write_text("localhost:port")
        with self.assertRaisesRegex(ValueError, "Install or update"):
            endpoints.setup_funnel(self.target)
        sudo.assert_not_called()
        self.assertFalse(funnel.selected(self.target, FUNNEL))

    def test_funnel_never_converts_private_serve_or_replaces_other_handlers(self):
        sudo = self.tailscale()
        private = {k: v for k, v in self.config.items() if k != "AllowFunnel"}
        for config in (
            private,
            {"Foreground": {"session": private}},
            {"TCP": {"443": {"TCPForward": "localhost:1234"}}},
        ):
            self.serve.write_text(json.dumps(config))
            with self.assertRaisesRegex(ValueError, "already uses port 443"):
                endpoints.setup_funnel(self.target)
        self.serve.write_text('{"TCP":{"8443":{"HTTPS":true}}}')
        self.config["Web"][NODE + ":443"]["Handlers"]["/other"] = {
            "Proxy": "http://localhost:8123"
        }

        def changed(prompt):
            self.serve.write_text(json.dumps(self.config))
            return "y"

        with (
            patch("click.termui.visible_prompt_func", side_effect=changed),
            self.assertRaisesRegex(ValueError, "already uses port 443"),
        ):
            endpoints.setup_funnel(self.target)
        sudo.assert_not_called()
        self.assertFalse(funnel.selected(self.target, FUNNEL))

    def test_funnel_requires_verified_configuration_and_consent_after_interruption(
        self,
    ):
        sudo = self.tailscale()
        with (
            patch("click.termui.visible_prompt_func", return_value="y"),
            self.assertRaisesRegex(ValueError, "reconnect"),
        ):
            endpoints.setup_funnel(
                self.target
            )  # CLI returned success but the route is missing.
        self.assertFalse(funnel.selected(self.target, FUNNEL))
        self.serve.write_text(json.dumps(self.config))
        with (
            patch("click.termui.visible_prompt_func", return_value=""),
            self.assertRaisesRegex(ValueError, "cancelled"),
        ):
            endpoints.setup_funnel(self.target)
        self.assertFalse(funnel.selected(self.target, FUNNEL))
        with patch("click.termui.visible_prompt_func", return_value="y"):
            self.assertEqual(endpoints.setup_funnel(self.target), FUNNEL)
        sudo.assert_called_once()

    def test_missing_tailscale_allows_custom_endpoint_without_managing_it(self):
        with (
            patch.dict(os.environ, PATH=str(self.home)),
            patch(
                "click.termui.visible_prompt_func",
                side_effect=["1", "3", "https://" + NODE, ""],
            ),
            patch.object(routing, "probe"),
        ):
            self.assertEqual(endpoints.choose(self.services, None), FUNNEL)
        self.assertIn(funnel.INSTALL, self.output.getvalue())
        self.assertIsNone(routing.socket_path(self.target, FUNNEL))

    def test_private_socket_receiver_starts_once_and_stops_cleanly(self):
        self.check_socket_receiver(QUICK, "public.sock")

    def test_funnel_uses_a_separate_linear_only_socket(self):
        settings.save(self.target.state / "funnel.url", FUNNEL)
        self.check_socket_receiver(FUNNEL, "funnel.sock")

    def check_socket_receiver(self, redirect, name):
        values = {
            settings.key(k): settings.validate(k, v)
            for k, v in zip(wizard.FIELDS, ANSWERS)
        }
        values["LINEAR_REDIRECT_URI"] = redirect
        values["GITHUB_WEBHOOK_SECRET"] = "different-signing-secret"
        values["ANSI_LINEAR_GITHUB_REPO"] = "example/private"
        settings.save(self.target.receiver, settings.render("", values))
        self.services.receiver()
        self.services.receiver()
        self.assertEqual(list(self.services.children), ["receiver"])

        async def probe():
            connector = UnixConnector(path=str(self.target.state / name))
            async with ClientSession(connector=connector) as http:
                await routing.check_routes(
                    http, "http://localhost", None, b"{}", "invalid", linear_only=True
                )

        asyncio.run(probe())
        self.services.stop("receiver")
        self.assertTrue(self.target.receiver.exists())

    def test_conversation_shows_what_to_post_and_where_to_reply(self):
        state.connect(self.target.state).close()
        receipt = ("thread", "human")
        with (
            patch.object(ui, "confirm", return_value=True),
            patch.object(guided.secrets, "token_hex", side_effect=["first", "second"]),
            patch.object(
                guided, "delivery", return_value=("Delivered", receipt)
            ) as delivery,
        ):
            guided.conversation(self.target)
        output = self.output.getvalue()
        first = f"{guided.QUESTION} [first]"
        second = f"{guided.FOLLOWUP} [second]"
        self.assertIn("two minutes", output)
        self.assertIn("code in brackets", output)
        self.assertLess(output.index("select the agent"), output.index(first))
        self.assertNotIn("@ansi " + first, output)
        self.assertLess(output.index(first), output.index("Reply in the same thread"))
        self.assertLess(output.index("Reply in the same thread"), output.index(second))
        self.assertIn("Two deliveries confirmed", output)
        self.assertEqual(delivery.call_args.args[-1], receipt)

    def test_resuming_shows_both_current_addresses_without_prompting(self):
        current = {
            settings.key(k): settings.validate(k, v)
            for k, v in zip(wizard.FIELDS, ANSWERS)
        }
        with patch("click.termui.visible_prompt_func") as prompt:
            self.assertEqual(
                wizard.interview(
                    settings.Draft(self.target.draft, "setup", ""),
                    current,
                    select_endpoint=lambda old: old,
                ),
                {},
            )
        prompt.assert_not_called()
        output = self.output.getvalue()
        self.assertIn(ORIGIN + "/oauth/callback", output)
        self.assertIn(ORIGIN + "/webhooks/linear", output)
        self.assertIn("saved webhook signing secret", output)

    def test_signed_receipt_and_matching_followup_are_required(self):
        with closing(state.connect(self.target.state)) as db:
            marker = secrets.token_hex(4)
            db.execute("INSERT INTO threads(thread,issue) VALUES ('thread','issue')")
            db.execute(
                "INSERT INTO inbox(request,thread,actor,mode,body,received) VALUES ('first','thread','human','advice',?,1)",
                (guided.QUESTION + marker,),
            )

            def result():
                return guided.delivery(db, marker, guided.QUESTION)

            self.assertEqual(result(), ("Waiting for your new comment in Linear", None))
            db.execute("INSERT INTO deliveries VALUES('delivery')")
            db.execute("INSERT INTO delivery_requests VALUES('delivery','first')")
            self.assertIn("Webhook received", result()[0])
            state.enqueue(db, "first", "thought", "Checking")
            db.execute("UPDATE outbox SET tries=1")
            self.assertIn("retrying the acknowledgment", result()[0])
            db.execute("UPDATE outbox SET held=1")
            self.assertIn("acknowledgment held", result()[0])
            db.execute("UPDATE outbox SET held=0,remote=id,sent=1")
            db.execute("UPDATE inbox SET event='evt',attempt='attempt',finished=1")
            db.execute(
                "INSERT INTO outbox(id,request,kind,body,due,position) VALUES ('id','first','response','text',0,2)"
            )
            self.assertIsNone(result()[1])
            db.execute("UPDATE outbox SET sent=3,remote=id")
            self.assertEqual(result()[1], ("thread", "human"))
            for unrelated in (
                ("elsewhere", "human"),
                ("thread", "other"),
                ("thread", "human"),
            ):
                self.assertIsNone(
                    guided.delivery(db, marker, guided.QUESTION, unrelated)[1]
                )
            with patch.object(ui, "confirm", return_value=True):
                guided.conversation(self.target, timeout=0)
            output = self.output.getvalue()
            self.assertIn("Live check pending", output)
            self.assertIn("Agent session events", output)
            self.assertIn("fresh code", output)
            self.assertNotIn("Two deliveries confirmed", output)


class Terminal(unittest.TestCase):
    def test_menu_spacing_separates_groups_and_keeps_details_with_choices(self):
        def answer(prompt):
            print(prompt + "1")
            return "1"

        for tty, no_color in ((True, ""), (True, "1"), (False, "")):
            with (
                self.subTest(tty=tty, no_color=no_color),
                redirect_stdout(io.StringIO()) as stream,
                patch.object(stream, "isatty", return_value=tty),
                patch.dict(
                    os.environ, TERM="xterm-256color", NO_COLOR=no_color, COLUMNS="38"
                ),
                patch("click.termui.visible_prompt_func", side_effect=answer),
                patch("getpass.getpass", return_value="secret") as read,
            ):
                ui.note("Choose a route.")
                ui.menu("Route", [("Tunnel", "Temporary URL", "For testing")])
                ui.hidden("Key")
                gap = "\n\n" if tty else "\n"
                output = unstyle(stream.getvalue())
                self.assertEqual(
                    output,
                    gap.join(
                        [
                            "  Choose a route.",
                            "  1  Tunnel\n     Temporary URL",
                            "  ?  Help me choose",
                            "  Route [1] > 1\n",
                        ]
                    ),
                )
                self.assertEqual(
                    unstyle(read.call_args.args[0]), ("\n" if tty else "") + "  Key > "
                )

    def test_setup_keeps_copyable_values_literal_in_color_and_plain_text(self):
        sample = "[bold]demo[/bold] :rocket: [123abc]"
        for color in (True, False):
            with (
                self.subTest(color=color),
                redirect_stdout(io.StringIO()) as stream,
                patch.object(stream, "isatty", return_value=True),
                patch.dict(
                    os.environ,
                    TERM="xterm-256color",
                    NO_COLOR="" if color else "1",
                    COLUMNS="80",
                ),
            ):
                ui.banner("Setup", "Connect one Linear team.")
                ui.section("Linear settings", 2)
                ui.rows([("Account", sample)])
                ui.value("Post in Linear", sample)
                output = stream.getvalue()
                self.assertEqual("\033" in output, color)
                self.assertIn("2/5  Linear settings", unstyle(output))
                self.assertEqual(unstyle(output).count(sample), 2)

    def test_countdown_only_redraws_on_a_color_terminal(self):
        for tty, term, no_color, live in (
            (True, "xterm-256color", "", True),
            (True, "xterm-256color", "1", False),
            (True, "dumb", "", False),
            (False, "xterm-256color", "", False),
        ):
            with (
                self.subTest(tty=tty, term=term, no_color=no_color),
                redirect_stdout(io.StringIO()) as stream,
                patch.object(stream, "isatty", return_value=tty),
                patch.dict(os.environ, TERM=term, NO_COLOR=no_color, COLUMNS="80"),
            ):
                ui.section("Try a conversation", 5)
                with ui.countdown() as update:
                    update("Waiting", 120)
                    update("Waiting", 120)
                    update("Waiting", 119)
                    update("Sending", 30)
                output = stream.getvalue()
                self.assertIn("5/5", output)
                self.assertEqual(output.count("Sending"), 1)
                if live:
                    self.assertEqual(output.count("2:00 left"), 1)
                    self.assertIn("1:59 left", output)
                    self.assertTrue(output.endswith("\r\033[2K"))
                else:
                    self.assertEqual(output.count("Waiting"), 1)
                    self.assertNotIn("\033", output)

    def test_github_ssh_command_pastes_as_one_line_on_a_narrow_terminal(self):
        url = "http://127.0.0.1:41234/private-ticket"
        with (
            patch.dict(os.environ, COLUMNS="38", TERM="xterm-256color", NO_COLOR=""),
            redirect_stdout(io.StringIO()) as stream,
            patch.object(stream, "isatty", return_value=True),
            patch.object(ui, "private_link") as private,
        ):
            github_setup.registration_link(url, 41234)
        private.assert_called_once_with(url)
        output = unstyle(stream.getvalue())
        self.assertNotIn("private-ticket", output)
        (command,) = [line for line in output.splitlines() if "ssh -N" in line]
        # Capture the pasted command's arguments without contacting a server.
        result = subprocess.run(
            ["/bin/sh", "-c", 'ssh() { printf "\\n%s" "$@"; }\n' + command],
            input="my-alias\n",
            text=True,
            capture_output=True,
            check=True,
            env={"PATH": ""},
        )
        self.assertEqual(
            result.stdout.splitlines()[1:],
            [
                "-N",
                "-o",
                "ExitOnForwardFailure=yes",
                "-L",
                "127.0.0.1:41234:127.0.0.1:41234",
                "--",
                "my-alias",
            ],
        )

    def test_copyable_urls_on_a_narrow_terminal(self):
        with (
            patch.dict(os.environ, COLUMNS="38", TERM="xterm-256color", NO_COLOR=""),
            redirect_stdout(io.StringIO()) as stream,
            patch.object(stream, "isatty", return_value=True),
        ):
            wizard.endpoints(QUICK)
            ui.rows([("Long copyable value", QUICK), ("Team", "Example")])
        lines = [line.strip() for line in unstyle(stream.getvalue()).splitlines()]
        self.assertEqual(lines.count(QUICK), 2)
        self.assertEqual(lines[:4], ["Redirect URI", QUICK, "", "Webhook URL"])
        self.assertEqual(lines[4], QUICK.replace("/oauth/callback", "/webhooks/linear"))
        self.assertEqual(lines[-2], QUICK)
        self.assertEqual(lines[-1].split(), ["Team", "Example"])
