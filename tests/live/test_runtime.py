"""Exercise the actual listener, SDK and journal with a local model stand-in."""

import asyncio
import json
import os
import signal
from contextlib import asynccontextmanager
from pathlib import Path

import mcp_fixture
from aiohttp import web
from aiohttp.test_utils import TestServer
from fixture import (
    FOLLOWUP,
    OVERVIEW,
    PROJECT,
    PROJECT_REQUEST,
    QUESTION,
    Example,
    event,
    reply,
)

from ansi_linear.bridge.listener import NEXT

WORKSPACE = Path(__file__).resolve().parents[2] / "live"


class RuntimeExample(Example):
    async def model(self, request):
        data = await request.json()
        content = data["messages"][-1]["content"]
        if content == "Reply with ready.":
            text = "ready"
        else:
            trigger = json.loads(content[content.index('{"id":') :])
            payload = trigger["payload"]
            self.assertEqual(payload["mode"], "advice")
            self.turns.append(payload["request_id"])
            if payload["agent_session_id"] == "plugins":
                self.assertEqual(payload["team_id"], "team")
                self.assertEqual(payload["github_repo"], "sample/repo")
                self.mounted = json.dumps(data["messages"])
            if payload["agent_session_id"] == "paused":
                self.running.set()
                await asyncio.wait_for(self.release.wait(), 25)
            body = {
                QUESTION: "No output. The loop in main runs zero times.",
                FOLLOWUP: "No, there is no newline.",
                "What if I ask in another thread?": "This is the second thread.",
                PROJECT_REQUEST: OVERVIEW,
            }[payload["body"]]
            answer = {"body": body}
            if payload["body"] == PROJECT_REQUEST:
                self.assertTrue(payload["can_propose_project"])
                answer["project"] = PROJECT
            text = json.dumps(answer)
        chunk = {
            "id": "local",
            "object": "chat.completion.chunk",
            "created": 1733333333,
            "model": "scripted",
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
        }
        return web.Response(
            content_type="text/event-stream",
            text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
        )

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.turns = []
        model = web.Application()
        model.router.add_post("/v1/chat/completions", self.model)
        api = TestServer(model)
        await api.start_server()
        self.addAsyncCleanup(api.close)
        home = self.root / "home"
        (home / ".ansi").mkdir(parents=True)
        (home / ".ansi/models.toml").write_text(
            '[[models]]\nname="scripted"\nmodel="scripted"\ndefault=true\n'
            f'url="{api.make_url("/v1/chat/completions")}"\n'
        )
        self.env = {
            "HOME": str(home),
            "PATH": os.environ["PATH"],
            "ANSI_SHELL_CONTROLLER": "/bin/false",
            "ANSI_LINEAR_STATE_DIR": str(self.root),
            "ANSI_LINEAR_WORKSPACE": str(WORKSPACE),
        }
        await self.ansi(
            "plugins", "install", "../plugins/linear-bridge", "--no-connect"
        )
        await self.ansi("doctor")
        self.assertIn(b"event:liaison.update", await self.ansi("agents", "graph"))

    async def command(self, *args):
        return await asyncio.create_subprocess_exec(
            "ansi",
            *args,
            env=self.env,
            cwd=WORKSPACE,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
        )

    async def ansi(self, *args):
        process = await self.command(*args)
        stdout, _ = await asyncio.wait_for(process.communicate(), 10)
        self.assertEqual(process.returncode, 0, stdout)
        return stdout

    @asynccontextmanager
    async def runtime(self):
        process = await self.command("runtime", "serve")
        try:
            self.assertIn(
                b"Runtime is running",
                await asyncio.wait_for(process.stdout.readline(), 10),
            )
            yield
        finally:
            if process.returncode is None:
                process.send_signal(signal.SIGINT)
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except TimeoutError:
                    process.kill()
                    await process.wait()
                    raise

    @asynccontextmanager
    async def github_calls(self, env):
        """Hold one scripted turn open and use its real mounted tool actions."""
        from ansi import Runtime

        self.env.update(env)
        await self.ansi(
            "plugins", "install", "../plugins/linear-github", "--no-connect"
        )
        self.running, self.release = asyncio.Event(), asyncio.Event()
        await self.deliver(event("paused"))
        await self.activity("thought", "paused")
        async with self.runtime():
            try:
                await asyncio.wait_for(self.running.wait(), 10)
                status = json.loads(await self.ansi("runtime", "status", "--json"))
                async with Runtime.connect("unix://" + status["socket"]) as runtime:
                    ns = runtime.namespace
                    # This isolated runtime has exactly one actor. Use the same
                    # 9P actions as the guest while shell execution is disabled.
                    (actor,) = [
                        name for name in await ns.list("") if name.startswith("p-")
                    ]
                    base = f"{actor}/.actions/linear-github"
                    self.assertEqual(
                        set(await ns.list(base)),
                        {
                            "get_file_contents",
                            "get_commit",
                            "issue_read",
                            "list_pull_requests",
                            "pull_request_read",
                        },
                    )

                    async def call(name, arguments):
                        async with asyncio.timeout(10):
                            receipt = json.loads(
                                await ns.call(
                                    f"{base}/{name}/call", {"input": arguments}
                                )
                            )
                            self.assertTrue(receipt["ok"], receipt)
                            return json.loads(
                                await ns.read(
                                    actor + receipt["resource_path"] + "/result"
                                )
                            )

                    yield call
            finally:
                self.release.set()


class RuntimeTest(RuntimeExample):
    async def test_create_project_from_an_approved_draft(self):
        await self.enable_projects()
        await self.deliver(dict(event(), promptContext=PROJECT_REQUEST))
        await self.activity("thought")
        async with self.runtime():
            draft, _, _ = await self.activity("elicitation")
            self.assertIn(PROJECT["name"], draft)
            self.assertIn(PROJECT["summary"], draft)
            self.assertIn(OVERVIEW, draft)
            self.assertFalse(self.project_inputs)
            preview = self.calls[-1]
            self.assertEqual(preview["signal"], "select")
            create, cancel = preview["signalMetadata"]["options"]
            self.assertEqual(
                (create["label"], cancel["label"]), ("Create project", "Cancel")
            )
            self.assertIn(create["value"], draft)
            await self.deliver(reply(create["value"]))
            body, _, _ = await self.activity("response")
            self.assertEqual(len(self.project_inputs), 1)
            project = self.project_inputs[0]
            self.assertEqual(
                project,
                {
                    "name": PROJECT["name"],
                    "description": PROJECT["summary"],
                    "content": OVERVIEW,
                    "teamIds": ["team"],
                    "leadId": "human",
                    "id": project["id"],
                },
            )
            self.assertIn(self.projects[project["id"]]["url"], body)
            self.assertEqual(self.turns, ["session:thread"])
            self.assertIsNone(self.db.execute(NEXT).fetchone())

    async def test_real_listener_restart_followup_and_destination(self):
        await self.deliver(event())
        await self.activity("thought")
        async with self.runtime():
            body, _, _ = await self.activity("response")
            self.assertIn("No output", body)
        first = self.db.execute("SELECT event FROM inbox").fetchone()[0]
        # Simulate the gap after a successful publish but before saving its ID.
        self.db.execute("UPDATE inbox SET event=NULL")
        await self.deliver(event(prompt="answer"))
        async with self.runtime():
            body, _, _ = await self.activity("response")
            self.assertIn("no newline", body)
            self.assertEqual(
                self.db.execute(
                    "SELECT event FROM inbox WHERE activity IS NULL"
                ).fetchone()[0],
                first,
            )
            await self.deliver(
                dict(event("second"), promptContext="What if I ask in another thread?")
            )
            await self.activity("thought", "second")
            body, _, _ = await self.activity("response", "second")
            self.assertIn("second thread", body)
            await self.deliver(event("third", "other"))
            await self.activity("thought", "third")
            await self.activity("response", "third")
            sessions = json.loads(await self.ansi("ls", "--json"))
            self.assertEqual(
                {s["id"] for s in sessions},
                {"agent/liaison/linear-org-issue", "agent/liaison/linear-org-other"},
            )
        self.assertEqual(
            self.turns,
            ["session:thread", "prompt:answer", "session:second", "session:third"],
        )
        journal = [
            json.loads(line)
            for line in (await self.ansi("events", "--json")).splitlines()
        ]
        by_id = {e["id"]: e for e in journal}
        updates = {e["caused_by"]: e for e in journal if e["type"] == "liaison.update"}
        for row in self.db.execute(
            "SELECT inbox.event, inbox.attempt, inbox.thread, outbox.body, outbox.remote FROM inbox JOIN outbox USING(request) WHERE kind='response'"
        ):
            request = by_id[row["event"]]
            attempt = by_id[row["attempt"]]
            update = updates[attempt["id"]]
            self.assertEqual(attempt["caused_by"], request["id"])
            self.assertEqual(update["payload"]["body"], row["body"])
            self.assertTrue(row["remote"])
            print(
                f"\n{request['type']} #{request['cursor']} -> {attempt['type']} #{attempt['cursor']} -> liaison.update #{update['cursor']} -> response ({row['thread']})"
            )

    async def test_standard_mcp_read_grants(self):
        # Use the actual bundled Linear manifest, substituting only a local
        # transport for OAuth and the hosted MCP endpoint in this test profile.
        await self.ansi("plugins", "install", "linear", "--no-connect")
        spec = json.loads(await self.ansi("plugins", "show", "linear", "--json"))
        self.assertEqual(spec["mcp"], "https://mcp.linear.app/mcp")
        self.assertEqual(spec["scopes"], ["read"])
        self.assertEqual({tool["permission"] for tool in spec["tools"]}, {"read"})
        names = {tool["tool"] for tool in spec["tools"]}
        self.assertTrue(
            {"get_issue", "list_comments", "list_projects", "get_project"} <= names
        )

        async def linear_mcp(request):
            msg = await request.json()
            if "id" not in msg:
                return web.Response(status=202)
            if msg["method"] == "initialize":
                result = {
                    "protocolVersion": msg["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "local", "version": "1"},
                }
            else:
                self.assertEqual(msg["method"], "tools/list")
                result = {
                    "tools": [
                        {
                            "name": name,
                            "inputSchema": {"type": "object", "properties": {}},
                        }
                        for name in sorted(names | {"save_issue"})
                    ]
                }
            return web.json_response(
                {"jsonrpc": "2.0", "id": msg["id"], "result": result}
            )

        app = web.Application()
        app.router.add_post("/mcp", linear_mcp)
        api = TestServer(app)
        await api.start_server()
        self.addAsyncCleanup(api.close)
        manifest = self.root / "home/.ansi/plugins/linear/plugin.yaml"
        manifest.write_text(
            manifest.read_text().replace(
                "mcp: https://mcp.linear.app/mcp\nauth:\n  scopes: [read]",
                f"mcp: {api.make_url('/mcp')}\nauth: none",
            )
        )
        self.assertNotIn("https://", manifest.read_text())
        self.env.update(mcp_fixture.install(self.root))
        await self.ansi(
            "plugins", "install", "../plugins/linear-github", "--no-connect"
        )
        for plugin, count in (("linear", len(names)), ("linear-github", 5)):
            status = json.loads(await self.ansi("plugins", "doctor", plugin, "--json"))
            self.assertTrue(status["ok"], status)
            self.assertEqual(status["plugins"][0]["enabled_tools"], count)
        await self.deliver(event("plugins"))
        await self.activity("thought", "plugins")
        async with self.runtime():
            await self.activity("response", "plugins")
        self.assertIn("(/tools/linear/help)", self.mounted)
        self.assertIn("(/tools/linear-github/help)", self.mounted)
        self.assertNotIn("save_issue", self.mounted)

    async def test_early_prompt_waits_for_create(self):
        await self.deliver(event(prompt="early"))
        self.assertIsNone(self.db.execute(NEXT).fetchone())
        await self.deliver(event())
        await self.activity("thought")
        async with self.runtime():
            await self.activity("response")
            await self.activity("response")
        self.assertEqual(self.turns, ["session:thread", "prompt:early"])

    async def test_stop_cancels_the_active_run_only(self):
        self.running, self.release = asyncio.Event(), asyncio.Event()
        async with self.runtime():
            await self.deliver(event("paused"))
            await self.activity("thought", "paused")
            await asyncio.wait_for(self.running.wait(), 5)
            await self.deliver(event("other"))
            await self.activity("thought", "other")
            self.assertIsNone(self.db.execute(NEXT).fetchone())
            stop = event("paused", prompt="stop")
            stop["agentActivity"]["signal"] = "stop"
            await self.deliver(stop)
            try:
                async with asyncio.timeout(4):
                    while b"runtime.attempt.cancelled" not in await self.ansi(
                        "events", "--json"
                    ):
                        await asyncio.sleep(0.05)
            finally:
                self.release.set()
            await self.activity("response", "other")
            self.assertEqual(self.turns, ["session:paused", "session:other"])
            self.assertEqual(len(self.calls), 3)

    async def test_same_issue_in_another_organization_is_isolated(self):
        from ansi import Runtime

        await self.deliver(event())
        await self.activity("thought")
        async with self.runtime():
            await self.activity("response")
            status = json.loads(await self.ansi("runtime", "status", "--json"))
            async with Runtime.connect("unix://" + status["socket"]) as runtime:
                await runtime.publish(
                    "linear.request",
                    {
                        "organization_id": "other",
                        "issue_id": "issue",
                        "agent_session_id": "thread",
                        "actor_id": "human",
                        "request_id": "unsolicited",
                        "mode": "advice",
                        "body": QUESTION,
                    },
                    idempotency_key="separate-installation",
                )
                async with asyncio.timeout(5):
                    async for record in runtime.namespace.records("journal/stream"):
                        if (
                            record["type"] == "liaison.update"
                            and record["session_id"]
                            == "agent/liaison/linear-other-issue"
                        ):
                            break
            sessions = json.loads(await self.ansi("ls", "--json"))
            self.assertEqual(
                {s["id"] for s in sessions},
                {"agent/liaison/linear-org-issue", "agent/liaison/linear-other-issue"},
            )
        self.assertEqual(len(self.calls), 2)
