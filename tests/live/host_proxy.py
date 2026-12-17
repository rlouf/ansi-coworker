"""Exercise the actual route allowlist with a disposable Caddy CA on loopback."""

import asyncio
import os
import ssl
import tempfile
import unittest
from pathlib import Path

from aiohttp import ClientSession, TCPConnector
from aiohttp.test_utils import unused_port
from fixture import Example, event


async def proxy(test, upstream, *, trust=None, github=False):
    home = Path(test.enterContext(tempfile.TemporaryDirectory()))
    port = unused_port()
    name = f"127.0.0.1:{port}"
    template = (Path(__file__).resolve().parents[2] / "deploy/Caddyfile").read_text()
    if github:
        from ansi_coworker import routing

        template = routing.github_routes(template, template, True)
    config = template.replace("admin off", "admin off\n\tskip_install_trust")
    config = config.replace(
        "ansi.example.org {", name + " {\n\tbind 127.0.0.1\n\ttls internal"
    )
    (home / "Caddyfile").write_text(config.replace("127.0.0.1:8787", upstream))
    caddy = await asyncio.create_subprocess_exec(
        "caddy",
        "run",
        "--config",
        "Caddyfile",
        cwd=home,
        env={"HOME": str(home), "PATH": os.environ["PATH"]},
    )

    async def stop():
        if caddy.returncode is None:
            caddy.terminate()
            await caddy.wait()

    test.addAsyncCleanup(stop)
    ca = home / ".local/share/caddy/pki/authorities/local/root.crt"
    async with asyncio.timeout(10):
        while not ca.is_file():
            test.assertIsNone(caddy.returncode)
            await asyncio.sleep(0.05)
        context = ssl.create_default_context(cafile=str(ca))
        if trust is not None:
            trust.write_bytes(ca.read_bytes())
        client = ClientSession(
            base_url="https://" + name, connector=TCPConnector(ssl=context)
        )
        test.addAsyncCleanup(client.close)
        while True:
            try:
                async with client.get("/health") as response:
                    test.assertEqual(response.status, 404)
                    return client
            except OSError:
                await asyncio.sleep(0.05)


class Routes(Example):
    async def test_only_signed_webhook_and_callback(self):
        self.client = await proxy(
            self, self.client.make_url("/").host_port_subcomponent
        )
        for method, path in (
            ("GET", "/"),
            ("GET", "/admin"),
            ("GET", "/health"),
            ("GET", "/deliveries"),
            ("POST", "/authorize"),
            ("GET", "/9p"),
            ("POST", "/webhooks/github"),
            ("POST", "/oauth/callback"),
            ("HEAD", "/oauth/callback"),
            ("GET", "/webhooks/linear"),
            ("POST", "/webhooks/linear/extra"),
        ):
            async with self.client.request(
                method, path, allow_redirects=False
            ) as response:
                self.assertEqual(response.status, 404, (method, path))
        await self.install()
        await self.deliver(event(), tamper=True, expected=401)
        question = event()
        question["agentSession"]["sourceCommentId"] = "mention"
        await self.deliver(question)
        await self.activity("thought")


class GithubRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_repaired_template_forwards_only_post(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        async def handler(request):
            return web.Response(status=401)

        receiver = web.Application()
        receiver.router.add_post("/webhooks/github", handler)
        receiver.router.add_post("/webhooks/linear", handler)
        async with TestServer(receiver) as local:
            client = await proxy(
                self, local.make_url("/").host_port_subcomponent, github=True
            )
            for method, path, expected in (
                ("POST", "/webhooks/github", 401),
                ("POST", "/webhooks/linear", 401),
                ("GET", "/webhooks/github", 404),
                ("POST", "/webhooks/github/extra", 404),
                ("GET", "/admin", 404),
            ):
                async with client.request(method, path) as response:
                    self.assertEqual(response.status, expected)
