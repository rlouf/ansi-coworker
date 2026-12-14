"""Install the local read plugin and drive its mounted HTTP tools through ansi."""

import json
import time
from pathlib import Path

import mcp_fixture
from aiohttp import web
from aiohttp.test_utils import TestServer
from fixture import event
from test_runtime import RuntimeExample

TOOLS = {
    "get_issue": {"id": "issue"},
    "list_comments": {"issueId": "issue"},
    "list_issues": {"team": "team", "project": "Exports"},
    "list_projects": {"team": "team"},
    "get_project": {"query": "Exports"},
    "list_teams": {},
    "list_documents": {"teamId": "team"},
    "get_document": {"id": "doc"},
}


class LinearReadTest(RuntimeExample):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.ansi("plugins", "install", "../plugins/linear-reads", "--no-connect")
        spec = json.loads(await self.ansi("plugins", "show", "linear-reads", "--json"))
        self.assertEqual(spec["scope"], "global")
        self.assertEqual(spec["mcp"], "https://mcp.linear.app/mcp")
        self.assertEqual(spec["auth"], "oauth2")
        self.assertEqual(spec["scopes"], ["read"])
        self.assertEqual(
            {t["tool"]: t["permission"] for t in spec["tools"]},
            dict.fromkeys(TOOLS, "read"),
        )
        self.assertIn("payload.issue_id", Path(spec["help"]).read_text())
        self.reads = []
        self.on_read = None
        self.fail_read = False
        app = web.Application()
        app.router.add_post("/mcp", self.mcp)
        app.router.add_get("/.well-known/oauth-protected-resource", self.resource)
        app.router.add_get("/.well-known/oauth-authorization-server", self.metadata)
        api = TestServer(app)
        await api.start_server()
        self.addAsyncCleanup(api.close)
        self.base = str(api.make_url("/")).rstrip("/")
        # Change only the endpoint in the installed copy. Seed a disposable
        # read-only account in this runtime's isolated ansi credential store.
        profile = self.root / "home/.ansi"
        manifest = profile / "plugins/linear-reads/plugin.yaml"
        source = manifest.read_text().replace(spec["mcp"], self.base + "/mcp")
        self.assertNotIn("mcp.linear.app", source)
        manifest.write_text(source)
        account = profile / "credentials" / api.make_url("/").authority / "reader.json"
        account.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "account": "reader",
            "provider": "mcp",
            "server": self.base + "/mcp",
            "registration": {"client_id": "test-client", "client_secret": None},
            "credentials": {
                "client_id": "test-client",
                "issuer": self.base,
                "token_response": {
                    "access_token": "fixture-reader",
                    "token_type": "bearer",
                    "expires_in": 3600,
                    "scope": "read",
                },
                "granted_scopes": ["read"],
                "token_received_at": int(time.time()),
            },
        }
        account.write_text(json.dumps(record))
        account.chmod(0o600)

    async def resource(self, request):
        return web.json_response(
            {"resource": self.base + "/mcp", "authorization_servers": [self.base]}
        )

    async def metadata(self, request):
        return web.json_response(
            {
                "issuer": self.base,
                "authorization_endpoint": self.base + "/authorize",
                "token_endpoint": self.base + "/token",
                "response_types_supported": ["code"],
                "scopes_supported": ["read"],
            }
        )

    async def mcp(self, request):
        if request.headers.get("Authorization") != "Bearer fixture-reader":
            raise web.HTTPUnauthorized()
        msg = await request.json()
        if "id" not in msg:
            return web.Response(status=202)
        match msg["method"]:
            case "initialize":
                result = {
                    "protocolVersion": msg["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "local", "version": "1"},
                }
            case "tools/list":
                result = {
                    "tools": [
                        {
                            "name": name,
                            "inputSchema": {"type": "object", "properties": {}},
                        }
                        for name in sorted(
                            TOOLS.keys() | {"save_issue", "save_project"}
                        )
                    ]
                }
            case "tools/call":
                self.reads.append(msg["params"])
                if self.on_read:
                    self.on_read()
                result = {
                    "isError": self.fail_read,
                    "content": [{"type": "text", "text": "private fixture result"}],
                }
            case _:
                self.fail(msg["method"])
        return web.json_response({"jsonrpc": "2.0", "id": msg["id"], "result": result})

    async def test_standard_mcp_read_grants(self):
        listener = json.loads(
            await self.ansi("plugins", "show", "liaison-listener", "--json")
        )
        self.assertEqual(listener["scope"], "global")
        self.assertEqual(listener["listener"]["command"], ["ansi-coworker", "listen"])
        # A personal plugin may coexist in the same profile. Make it usable
        # against the fixture so a stray grant would appear in the model's tools.
        plugins = self.root / "home/.ansi/plugins"
        personal = plugins / "linear"
        personal.mkdir()
        (personal / "plugin.yaml").write_text(
            f"name: linear\nversion: 1\ndescription: Personal account\nmcp: {self.base}/mcp\n"
            "auth:\n  scopes: [read]\ntools:\n  get_issue: read\n"
        )
        self.env.update(mcp_fixture.install(self.root))
        await self.ansi("plugins", "install", "../plugins/github-reads", "--no-connect")
        for plugin, count in (("linear-reads", len(TOOLS)), ("github-reads", 5)):
            status = json.loads(await self.ansi("plugins", "doctor", plugin, "--json"))
            self.assertTrue(status["ok"], status)
            self.assertEqual(status["plugins"][0]["enabled_tools"], count)
        await self.deliver(event("plugins"))
        await self.activity("thought", "plugins")
        async with self.runtime():
            await self.activity("response", "plugins")
        self.assertIn("(/tools/linear-reads/help)", self.mounted)
        self.assertIn("(/tools/github-reads/help)", self.mounted)
        self.assertNotIn("(/tools/linear/help)", self.mounted)
        self.assertNotIn("save_issue", self.mounted)
        self.assertNotIn("fixture-reader", self.mounted)
        self.assertEqual(self.reads, [])

    async def test_only_the_local_read_tools_reach_linear(self):
        async with self.mounted_calls("linear-reads", set(TOOLS)) as call:
            for name, args in TOOLS.items():
                result = await call(name, args)
                self.assertIn("private fixture result", str(result))
                params = self.reads[-1]
                self.assertEqual((params["name"], params["arguments"]), (name, args))
                self.assertEqual(params["_meta"]["ansi"]["agent"], "liaison")
                self.assertNotIn("session:paused", str(params))
        self.assertEqual(len(self.reads), len(TOOLS))

    async def test_bad_scope_never_reaches_linear(self):
        async with self.mounted_calls("linear-reads", set(TOOLS)) as call:
            for name, args in [
                ("get_issue", {"id": "other"}),
                ("list_comments", {"issueId": "other"}),
                ("list_comments", {"issueId": "issue", "projectId": "project"}),
                ("list_projects", {}),
                ("list_projects", {"team": "team", "includeSubTeams": True}),
                ("list_issues", {"team": "wrong"}),
                ("list_documents", {"teamId": "wrong"}),
            ]:
                result = await call(name, args)
                self.assertIn("before-call", result["error"]["message"])
            self.db.execute("UPDATE installation SET access=NULL")
            result = await call("get_issue", TOOLS["get_issue"])
            self.assertIn("before-call", result["error"]["message"])
        self.assertEqual(self.reads, [])

    async def test_provider_error_and_stop_withhold_results(self):
        async with self.mounted_calls("linear-reads", set(TOOLS)) as call:
            self.fail_read = True
            result = await call("get_issue", TOOLS["get_issue"])
            self.assertIn("after-call", result["error"]["message"])
            self.assertNotIn("private fixture result", str(result))
            self.fail_read = False
            self.on_read = lambda: self.db.execute("UPDATE threads SET stopped=1")
            result = await call("list_projects", TOOLS["list_projects"])
            self.assertIn("after-call", result["error"]["message"])
            self.assertNotIn("private fixture result", str(result))
        self.assertEqual(len(self.reads), 2)
