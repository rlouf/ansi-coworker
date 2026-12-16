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
import tomllib
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from aiohttp import web
from aiohttp.test_utils import TestServer
from click import unstyle
from fixture import APPLICATION_ID, event
from host_proxy import proxy
from installed import build, install, tool_env
from test_runtime import WORKSPACE, RuntimeExample

from ansi_coworker import guided, managed
from ansi_coworker.install import Installation


class FirstRun(unittest.IsolatedAsyncioTestCase):
    async def provider(self, request):
        if request.path == "/oauth/revoke":
            form = await request.post()
            self.assertTrue(form["token"] == self.refresh)
            self.revocations += 1
            return web.Response()
        if request.path == "/oauth/token":
            self.grants += 1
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
        self.assertTrue(request.headers.get("Authorization") == f"Bearer {self.model}")
        prompt = data["messages"][-1]["content"]
        if "ready" in prompt and "linear.request" not in prompt:
            return RuntimeExample.chunk(content="ready")
        return RuntimeExample.chunk(
            content=json.dumps({"body": "Five, doubled to ten."})
        )

    async def deliver(self, public, message, activity):
        payload = event(prompt=activity)
        payload["oauthClientId"] = APPLICATION_ID
        payload["agentSession"]["creatorId"] = self.actor
        payload["agentSession"]["issue"]["teamId"] = self.team
        if activity:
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

    async def command(self, *args, launcher=None):
        # The bare invocation gets a real terminal and Enter to leave the dashboard.
        cmd = (
            [launcher or self.launcher, *args]
            if args
            else [
                "script",
                "-qefc",
                'exec "$UV_TOOL_BIN_DIR/ansi-coworker"',
                "/dev/null",
            ]
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self.cwd,
            env=self.env,
            stdin=asyncio.subprocess.DEVNULL if args else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await asyncio.wait_for(
            proc.communicate(None if args else b"\n"), 120
        )
        self.assertEqual(proc.returncode, 0, args)
        for secret in (self.secret, self.signing, self.model, self.refresh):
            self.assertFalse(secret.encode() in output)
        return output

    async def upgrade(self, upstream, home, public):
        root = home.parent
        with patch.dict(os.environ, HOME=str(home)):
            target = Installation()
        store = target.state / "bridge.sqlite"
        inodes = [p.stat().st_ino for p in (target.journal, store)]
        secrets = (target.receiver, target.runtime, target.profile)
        original = [p.read_bytes() for p in secrets]
        instructions = target.workspace / "agents/liaison.md"
        instructions.write_text(instructions.read_text() + "\nLocal edit.\n")

        # Switch launchers while the old services are still running.
        wheel = await asyncio.to_thread(build, upstream, root / "dist", self.env)
        await asyncio.to_thread(install, wheel, self.env)
        previous = self.launcher
        self.launcher = root / "bin/ansi-coworker"
        self.assertIn(b"Operator (tester)", await self.command())
        self.assertIn(b"connected", await self.command("status"))

        # A receiver can be ahead of the listener at shutdown. Leave one signed
        # request waiting in the same conversation across the package upgrade.
        await asyncio.to_thread(managed.Services(target).stop, "runtime")
        question = "What did I ask you to double?"
        await self.deliver(public, question, "pending")
        await self.command("stop")
        with managed.database(target) as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM inbox WHERE activity='pending' AND event IS NULL"
                ).fetchone()[0],
                1,
            )

        # A second version exists only in this disposable copy.
        project = upstream / "pyproject.toml"
        version = tomllib.loads(project.read_text())["project"]["version"]
        upgraded = version + ".post1"
        project.write_text(
            project.read_text().replace(
                f'version = "{version}"', f'version = "{upgraded}"'
            )
        )
        new = await asyncio.to_thread(build, upstream, root / "upgrade", self.env)
        broken = root / new.name
        broken.write_bytes(b"truncated")
        failed = await asyncio.to_thread(install, broken, self.env, check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn(b"Operator (tester)", await self.command())
        await asyncio.to_thread(install, new, self.env)
        self.assertTrue(
            list(
                (root / "tools/ansi-coworker").glob(
                    f"lib/python*/site-packages/ansi_coworker-{upgraded}.dist-info"
                )
            )
        )
        self.assertEqual(
            await self.command("setup", "--check", launcher=previous),
            await self.command("setup", "--check"),
        )

        # Neither the source, the editable environment nor its scripts are
        # available from here. A lookalike listener on PATH must never run.
        previous.parent.rename(root / "retired")
        upstream.rename(root / "retired-upstream")
        self.cwd = root / "other repo"
        self.cwd.mkdir()
        fake = self.cwd / "ansi-coworker"
        fake.write_text("#!/bin/sh\nexit 42\n")
        fake.chmod(0o700)
        self.env["PATH"] = str(self.cwd) + os.pathsep + self.env["PATH"]
        self.assertIn(b"Operator (tester)", await self.command())
        (self.cwd / "setup.toml").write_text(f'team_id = "{self.team}"\n')
        self.assertIn(
            b"Nothing changed", await self.command("setup", "--config", "./setup.toml")
        )
        await self.command("start")
        await self.deliver(public, question, "pending")
        async with asyncio.timeout(90):
            while len(self.answers) < 3:
                await asyncio.sleep(0.1)
        await self.command("doctor", "--only", "services")
        self.assertIn(b"connected", await self.command("status"))
        self.assertEqual(self.answers, ["thread"] * 3)
        self.assertEqual(self.grants, 1)
        with managed.database(target) as db:
            grant = db.execute("SELECT team,refresh FROM installation").fetchone()
            self.assertEqual(grant["team"], self.team)
            self.assertTrue(grant["refresh"] == self.refresh)
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM inbox WHERE thread='thread' AND event IS NOT NULL"
                ).fetchone()[0],
                3,
            )
        self.assertEqual(inodes, [p.stat().st_ino for p in (target.journal, store)])
        self.assertEqual(store.stat().st_mode & 0o777, 0o600)
        self.assertTrue(instructions.read_text().endswith("Local edit.\n"))
        for path, before in zip(secrets, original):
            self.assertTrue(path.read_bytes() == before)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    async def test_terminal_to_upgrade_and_uninstall(self):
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
        # ansi's read-only doctor rejects older projection schemas.
        # Neither the wizard nor the real runtime should open this journal.
        personal = home / ".ansi/ansi.sqlite"
        personal.parent.mkdir(mode=0o700)
        with closing(sqlite3.connect(personal)) as db:
            db.executescript(
                "CREATE TABLE dispatch_schema(singleton, base_epoch, projection_epoch);"
                "INSERT INTO dispatch_schema VALUES(1, 2, 9);"
            )
        original = personal.read_bytes()
        self.launcher = home / "ansi-coworker/ansi-coworker"
        self.cwd = home
        self.team, self.actor = str(uuid4()), str(uuid4())
        self.secret, self.signing, self.model = (secrets.token_hex() for _ in range(3))
        self.answers = []
        self.grants = 0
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
        self.env.update(tool_env(root))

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

        # Start from the checkout launcher to exercise migration of an existing profile.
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
            'git clone -q . "$HOME/ansi-coworker" && exec "$HOME/ansi-coworker/ansi-coworker" setup',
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

        if Path("/run/systemd/system").is_dir():
            await expect("Startup [1] > ", "")
        await expect("Provider [1/2/4] > ", "4")
        await expect("Endpoint URL > ", local)
        await expect("Model ID > ", "scripted")
        await expect("OPENAI_COMPATIBLE_API_KEY (hidden) > ", self.model)
        await expect("private host profile? [y/N] ", "y")
        await expect("billable request? [y/N] ", "y")

        for prompt, answer in (
            ("Public endpoint [1/2/3] > ", "3"),
            ("Public HTTPS origin > ", "https://ansi.example.org"),
            ("HTTPS are ready > ", ""),
            ("Linear app [1/2] > ", "2"),
            ("OAuth client ID > ", "?"),
        ):
            await expect(prompt, answer)
        form = unstyle((await expect("OAuth client ID > ", "client")).decode())
        (url,) = [line.strip() for line in form.splitlines() if "?manifest=" in line]
        app = json.loads(parse_qs(urlsplit(url).query)["manifest"][0])
        self.assertEqual(
            app["webhook"]["url"], "https://ansi.example.org/webhooks/linear"
        )
        self.assertIn("AgentSessionEvent", app["webhook"]["resourceTypes"])
        await expect("OAuth client secret > ", self.secret)
        await expect("Webhook signing secret > ", self.signing)
        output = await expect("Waiting for browser approval")
        link = next(
            line
            for line in output.decode().splitlines()
            if line.startswith("https://linear.app/oauth/")
        )
        authorization = parse_qs(urlsplit(link).query)
        self.assertEqual(authorization["redirect_uri"], app["oauth"]["redirect_uris"])
        nonce = authorization["state"][0]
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
            await self.deliver(public, message, "followup" if followup else None)
        await expect("Two deliveries confirmed", timeout=130)
        await expect("Connect GitHub now? [y/N] ", "n")
        self.assertEqual(await asyncio.wait_for(process.wait(), 10), 0)
        self.assertEqual(self.answers, ["thread", "thread"])
        await self.command("start")
        self.assertIn(b"connected", await self.command("status"))
        await self.upgrade(upstream, home, public)
        self.assertIn(b"Linear access revoked", await self.command("uninstall"))
        await self.command("uninstall")
        self.assertEqual(self.revocations, 1)
        journal = home / ".local/state/ansi-coworker/journal/ansi.sqlite"
        self.assertGreater(journal.stat().st_size, 0)
        self.assertEqual(personal.read_bytes(), original)


if __name__ == "__main__":
    unittest.main(verbosity=2)
