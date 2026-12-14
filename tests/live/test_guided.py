"""Exercise wizard failures with disposable host profiles and loopback routes."""

import asyncio
import io
import json
import os
import secrets
import ssl
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from aiohttp import ClientSession, UnixConnector, web
from aiohttp.test_utils import TestServer
from test_setup import ANSWERS, ORIGIN, ROOT, SECRET, SIGNING

from ansi_coworker import bootstrap, guided, managed, prerequisites, routing, wizard
from ansi_coworker.bridge import state
from ansi_coworker.install import Installation

QUICK = "https://new-example.trycloudflare.com/oauth/callback"


class Routes(unittest.IsolatedAsyncioTestCase):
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
        self.enterContext(wizard.locked(self.target))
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
            patch("builtins.input", side_effect=["1", "", "y", "y", "y", "y"]),
            patch.object(wizard, "hidden", side_effect=[SECRET, SIGNING]),
            patch.object(
                prerequisites,
                "new_profile",
                return_value=(
                    "ANTHROPIC_API_KEY",
                    '[[models]]\ndefault = true\napi_key_env = "ANTHROPIC_API_KEY"\n',
                ),
            ) as init,
            patch.object(
                prerequisites.host,
                "model",
                side_effect=[None, ValueError("Invalid key"), None, None],
            ),
        ):
            prerequisites.verify_model(self.target)
        init.assert_called_once_with("anthropic", "claude-sonnet-4-6")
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

    def test_permanent_tls_failure_and_retry(self):
        with (
            patch.object(routing, "check_routes", side_effect=ssl.SSLError()),
            self.assertRaisesRegex(ValueError, "HTTPS verification failed"),
        ):
            routing.verify(self.target, ORIGIN + wizard.CALLBACK, active=True)
        with (
            patch("builtins.input", side_effect=["2", ORIGIN, "", "y"]),
            patch.object(
                routing, "verify", side_effect=[ValueError("Check callback"), None]
            ) as verify,
        ):
            self.assertEqual(
                routing.choose(self.services, None), ORIGIN + wizard.CALLBACK
            )
        self.assertEqual(verify.call_count, 2)
        self.assertIn("Check callback", self.output.getvalue())
        self.assertIn("127.0.0.1:8787", (self.target.state / "Caddyfile").read_text())

    def test_declined_tunnel_does_not_download_or_start(self):
        with (
            patch("builtins.input", side_effect=["1", "n"]),
            patch.object(bootstrap, "install") as install,
            self.assertRaisesRegex(ValueError, "No tunnel"),
        ):
            routing.choose(self.services, None)
        self.assertFalse(install.called)
        self.assertFalse(self.services.started)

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
            patch("builtins.input", side_effect=["1", "y"]),
            patch.object(bootstrap, "install", return_value=binary),
            patch.object(routing, "verify"),
        ):
            self.assertEqual(
                routing.choose(self.services, QUICK.replace("new", "old")), QUICK
            )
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

    def test_interrupted_setup_closes_its_tunnel(self):
        def cancel(services, previous):
            services.launch("tunnel", ["sleep", "100"], {}, self.home)
            raise KeyboardInterrupt

        with (
            patch.object(prerequisites, "verify_model"),
            patch.object(routing, "choose", side_effect=cancel),
            self.assertRaises(KeyboardInterrupt),
        ):
            guided.setup(self.target, guided.SimpleNamespace(command="setup"))
        self.assertFalse(self.services.running("tunnel"))

    def test_stale_pid_never_signals_another_process(self):
        wizard.save(
            self.services.record("runtime"),
            json.dumps({"pid": os.getpid(), "instance": "unrelated"}),
        )
        with patch("signal.pidfd_send_signal") as send:
            self.services.stop("runtime")
            send.assert_not_called()

    def test_status_checks_the_configured_tunnel_even_without_a_record(self):
        values = {
            wizard.key(k): wizard.validate(k, v) for k, v in zip(wizard.FIELDS, ANSWERS)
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
            wizard.save(self.target.receiver, wizard.render("", values))
            managed.status(self.target)  # Permanent ingress needs no tunnel.
            values["LINEAR_REDIRECT_URI"] = QUICK
            wizard.save(self.target.receiver, wizard.render("", values))
            for current in (None, QUICK.replace("new", "old")):
                with patch.object(routing, "current", return_value=current):
                    with self.assertRaises(SystemExit) as result:
                        managed.status(self.target)
                    self.assertEqual(result.exception.code, 1)
                    self.assertIn(routing.RENEW, self.output.getvalue())
            with patch.object(routing, "current", return_value=QUICK):
                managed.status(self.target)

    def test_private_socket_receiver_starts_once_and_stops_cleanly(self):
        settings = {
            wizard.key(k): wizard.validate(k, v) for k, v in zip(wizard.FIELDS, ANSWERS)
        }
        settings["LINEAR_REDIRECT_URI"] = QUICK
        wizard.save(self.target.receiver, wizard.render("", settings))
        self.services.receiver(tunnel=True)
        self.services.receiver(tunnel=True)
        self.assertEqual(self.services.started, ["receiver"])

        async def probe():
            connector = UnixConnector(path=str(self.target.state / "public.sock"))
            async with ClientSession(connector=connector) as http:
                await routing.check_routes(
                    http, "http://localhost", None, b"{}", "invalid"
                )

        asyncio.run(probe())
        self.services.stop("receiver")
        self.assertTrue(self.target.receiver.exists())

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

            self.assertIsNone(result()[1])
            db.execute("INSERT INTO deliveries VALUES('delivery')")
            db.execute("INSERT INTO delivery_requests VALUES('delivery','first')")
            self.assertIn("Webhook received", result()[0])
            db.execute("UPDATE inbox SET event='evt',attempt='attempt',finished=1")
            db.execute(
                "INSERT INTO outbox(id,request,kind,body,due,position) VALUES ('id','first','response','text',0,1)"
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
            with patch.object(wizard, "confirm", return_value=True):
                guided.conversation(self.target, timeout=0)
            self.assertIn("Live check pending", self.output.getvalue())
