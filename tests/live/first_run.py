"""Drive the real launcher in a terminal on the KVM runner. Local providers only."""

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import ssl
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from aiohttp import web
from aiohttp.test_utils import TestServer
from fixture import APPLICATION_ID, event
from host_proxy import proxy
from test_runtime import WORKSPACE, RuntimeExample

from ansi_coworker import guided


class FirstRun(unittest.IsolatedAsyncioTestCase):
    async def provider(self, request):
        if request.path == "/oauth/revoke":
            form = await request.post()
            self.assertTrue(form["token"] == self.refresh)
            self.revocations += 1
            return web.Response()
        if request.path == "/oauth/token":
            form = await request.post()
            self.assertTrue(form["client_secret"] == self.secret)
            return web.json_response(
                {
                    "access_token": secrets.token_hex(),
                    "refresh_token": self.refresh,
                    "expires_in": 86400,
                }
            )
        data = await request.json()
        if request.path == "/graphql":
            page = {"hasNextPage": False, "endCursor": None}
            if data["query"].startswith("query SetupTeams"):
                return web.json_response(
                    {
                        "data": {
                            "teams": {
                                "nodes": [
                                    {"id": self.team, "name": "Test", "key": "TST"}
                                ],
                                "pageInfo": page,
                            }
                        }
                    }
                )
            if data["query"].startswith("query SetupMembers"):
                return web.json_response(
                    {
                        "data": {
                            "team": {
                                "id": self.team,
                                "members": {
                                    "nodes": [
                                        {
                                            "id": self.actor,
                                            "name": "Operator",
                                            "displayName": "tester",
                                            "active": True,
                                            "app": False,
                                        }
                                    ],
                                    "pageInfo": page,
                                },
                            }
                        }
                    }
                )
            if data["query"].startswith("query Installation"):
                return web.json_response(
                    {
                        "data": {
                            "viewer": {"id": "app", "organization": {"id": "org"}},
                            "team": {"id": self.team},
                        }
                    }
                )
            if data["query"].startswith("query WebhookApplication"):
                self.assertEqual(data["variables"], {"client": "client"})
                return web.json_response(
                    {
                        "data": {
                            "applicationInfo": {
                                "id": APPLICATION_ID,
                                "clientId": "client",
                            }
                        }
                    }
                )
            self.assertTrue(data["query"].startswith("mutation Send"))
            post = data["variables"]["input"]
            if post["content"]["type"] == "response":
                self.answers.append(post["agentSessionId"])
            return web.json_response(
                {
                    "data": {
                        "agentActivityCreate": {
                            "success": True,
                            "agentActivity": {"id": post["id"]},
                        }
                    }
                }
            )
        prompt = data["messages"][-1]["content"]
        if "ready" in prompt and "linear.request" not in prompt:
            return RuntimeExample.chunk(content="ready")
        return RuntimeExample.chunk(
            content=json.dumps({"body": "Five, doubled to ten."})
        )

    async def command(self, name):
        proc = await asyncio.create_subprocess_exec(
            "./ansi-coworker",
            name,
            cwd=self.checkout,
            env=self.env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await asyncio.wait_for(proc.communicate(), 65)
        self.assertEqual(proc.returncode, 0, name)
        return output

    async def test_terminal_to_two_responses(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        upstream = root / "upstream"
        upstream.mkdir()
        await asyncio.to_thread(
            subprocess.run,
            ["git", "checkout-index", "-a", f"--prefix={upstream}/"],
            cwd=WORKSPACE.parent,
            check=True,
        )
        home = root / "home"
        home.mkdir(mode=0o700)
        # ansi 0.10.0's read-only doctor rejects older projection schemas.
        # Neither the wizard nor the real runtime should open this journal.
        personal = home / ".ansi/ansi.sqlite"
        personal.parent.mkdir(mode=0o700)
        with closing(sqlite3.connect(personal)) as db:
            db.executescript(
                "CREATE TABLE dispatch_schema(singleton, base_epoch, projection_epoch);"
                "INSERT INTO dispatch_schema VALUES(1, 2, 9);"
            )
        original = personal.read_bytes()
        self.checkout = home / "ansi-coworker"
        self.team, self.actor = str(uuid4()), str(uuid4())
        self.secret, self.signing, self.model = (secrets.token_hex() for _ in range(3))
        self.answers = []
        self.refresh, self.revocations = secrets.token_hex(), 0
        app = web.Application()
        for path in (
            "/oauth/token",
            "/oauth/revoke",
            "/graphql",
            "/v1/chat/completions",
        ):
            app.router.add_post(path, self.provider)
        api = TestServer(app)
        await api.start_server()
        self.addAsyncCleanup(api.close)
        ca = root / "ca.crt"
        public = await proxy(self, "127.0.0.1:8787", trust=ca)
        ca.write_bytes(
            Path(ssl.get_default_verify_paths().cafile).read_bytes()
            + b"\n"
            + ca.read_bytes()
        )
        self.env = {
            k: v
            for k, v in os.environ.items()
            if k
            in (
                "PATH",
                "UV_CACHE_DIR",
                "UV_PYTHON",
                "UV_PYTHON_INSTALL_DIR",
                "HTTPS_PROXY",
                "HTTP_PROXY",
                "NO_PROXY",
            )
        }
        self.env.update(HOME=str(home), SSL_CERT_FILE=str(ca), UV_OFFLINE="1")
        self.env.setdefault("UV_CACHE_DIR", str(Path.home() / ".cache/uv"))

        # Keep production URLs fixed. Redirect only this disposable checkout.
        def substitute(file, old, new):
            content = file.read_text()
            self.assertEqual(content.count(old), 1)
            file.write_text(content.replace(old, new))

        local = str(api.make_url("/")).rstrip("/")
        source = upstream / "src/ansi_coworker"
        substitute(source / "bridge/linear.py", "https://api.linear.app", local)
        substitute(
            source / "routing.py",
            "origin = redirect.removesuffix(CALLBACK)",
            f'origin = "{public._base_url.origin()}"',
        )

        # Exercise curl | sh, a real clone and the terminal handoff offline.
        substitute(
            upstream / "install.sh",
            "https://github.com/rlouf/ansi-coworker.git",
            upstream.as_uri(),
        )
        for args in (
            ["init", "-q", "-b", "main"],
            ["add", "."],
            [
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "Local setup fixture",
            ],
        ):
            await asyncio.to_thread(
                subprocess.run, ["git", *args], cwd=upstream, env=self.env, check=True
            )
        process = await asyncio.create_subprocess_exec(
            "script",
            "-qefc",
            'curl -fsSL "file://$PWD/install.sh" | sh',
            "/dev/null",
            cwd=upstream,
            env=self.env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

        async def cleanup():
            if process.returncode is None:
                process.stdin.close()
                await asyncio.wait_for(process.wait(), 30)
            if (home / ".local/state/ansi-coworker").exists():
                await self.command("stop")

        self.addAsyncCleanup(cleanup)

        async def expect(prompt, answer=None, timeout=90):
            try:
                output = await asyncio.wait_for(
                    process.stdout.readuntil(prompt.encode()), timeout
                )
            except (asyncio.IncompleteReadError, TimeoutError):
                self.fail(f"Wizard did not reach {prompt}")
            self.assertFalse(
                any(
                    value.encode() in output
                    for value in (self.secret, self.model, self.signing)
                )
            )
            if answer is not None:
                process.stdin.write((answer + "\n").encode())
                await process.stdin.drain()
            return output

        await expect("Provider [1/2] > ", "2")
        await expect("Model ID [gpt-4.1] > ", "scripted")
        await expect("OPENAI_API_KEY (hidden) > ", self.model)
        await expect("private host profile? [y/N] ", "y")
        # ansi init supplies the endpoint. Redirect its generated profile
        # while the wizard is parked at the explicit model probe prompt.
        await expect("billable request? [y/N] ")
        substitute(home / ".ansi/models.toml", "https://api.openai.com", local)
        process.stdin.write(b"y\n")

        for prompt, answer in (
            ("Public endpoint [1/2/3] > ", "3"),
            ("Public HTTPS origin > ", "https://ansi.example.org"),
            ("HTTPS are ready > ", ""),
            ("OAuth client ID > ", "client"),
            ("OAuth client secret > ", self.secret),
            ("Webhook signing secret > ", self.signing),
        ):
            await expect(prompt, answer)
        output = await expect("Waiting for browser approval")
        link = next(
            line
            for line in output.decode().splitlines()
            if line.startswith("https://linear.app/oauth/")
        )
        nonce = parse_qs(urlsplit(link).query)["state"][0]
        async with public.get(
            "/oauth/callback", params={"state": nonce, "code": secrets.token_hex()}
        ) as response:
            self.assertEqual(response.status, 200)
        await expect("Team [1] > ", "")
        await expect("People > ", "1")
        await expect("Apply these changes? [y/N] ", "y")
        await expect("Start and connect the agent now? [y/N] ", "y")
        await expect("This uses your model. [y/N] ", "y", timeout=600)
        for followup, question in enumerate((guided.QUESTION, guided.FOLLOWUP)):
            directions = await expect(question + " [")
            self.assertIn(
                b"Reply in the same thread" if followup else b"Post a new comment",
                directions,
            )
            marker = (await expect("]")).decode()
            self.assertRegex(marker, re.compile(r"^[0-9a-f]{10}\]$"))
            message = question + " [" + marker
            payload = event(prompt="followup" if followup else None)
            payload["oauthClientId"] = APPLICATION_ID
            payload["agentSession"]["creatorId"] = self.actor
            payload["agentSession"]["issue"]["teamId"] = self.team
            if followup:
                payload["agentActivity"]["userId"] = self.actor
                payload["agentActivity"]["content"]["body"] = message
            else:
                payload["promptContext"] = message
            body = json.dumps(payload).encode()
            headers = {
                "Linear-Signature": hmac.digest(
                    self.signing.encode(), body, hashlib.sha256
                ).hex(),
                "Linear-Delivery": str(uuid4()),
            }
            for _ in range(2):
                async with public.post(
                    "/webhooks/linear", data=body, headers=headers
                ) as response:
                    self.assertEqual(response.status, 200)
        await expect("Two deliveries confirmed", timeout=130)
        await expect("Connect GitHub now? [y/N] ", "n")
        self.assertEqual(await asyncio.wait_for(process.wait(), 10), 0)
        self.assertEqual(self.answers, ["thread", "thread"])
        await self.command("start")
        self.assertIn(b"connected", await self.command("status"))
        self.assertIn(b"Linear access revoked", await self.command("uninstall"))
        await self.command("uninstall")
        self.assertEqual(self.revocations, 1)
        journal = home / ".local/state/ansi-coworker/journal/ansi.sqlite"
        self.assertGreater(journal.stat().st_size, 0)
        self.assertEqual(personal.read_bytes(), original)


if __name__ == "__main__":
    unittest.main(verbosity=2)
