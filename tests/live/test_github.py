"""Exercise the stdio tool handlers against a loopback GitHub stand-in."""

import asyncio
import base64
import json
import os
import secrets
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from fixture import Example, event

from ansi_linear.bridge import github

SESSION = "agent/liaison/linear-org-issue"
CALLER = {"agent": "liaison", "session_id": SESSION, "root_session_id": SESSION}
SHA = "a" * 40


class GitHubTest(Example):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.deliver(event())
        await self.activity("thought")
        self.db.execute("UPDATE inbox SET event='evt'")
        self.enterContext(
            patch.dict(
                os.environ,
                ANSI_LINEAR_GITHUB_REPO="sample/repo",
                ANSI_LINEAR_STATE_DIR=str(self.root),
                ANSI_LINEAR_WORKSPACE=str(self.root / "live"),
                no_proxy="127.0.0.1",
            )
        )
        self.credential = self.root / "github.token"
        self.requests = []
        api = web.Application()
        api.router.add_route("*", "/{tail:.*}", self.get)
        server = TestServer(api)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(
            patch.object(github, "API", str(server.make_url("")).rstrip("/"))
        )

    async def get(self, request):
        self.requests.append(
            (request.method, request.raw_path, request.headers.get("Authorization"))
        )
        match request.path.removeprefix("/repos/sample/repo"):
            case "":
                data = {"full_name": "sample/repo", "private": True, "unused": "hidden"}
            case "/contents":
                data = [{"name": "hello.py", "type": "file"}]
            case "/contents/hello world.py":
                data = {
                    "type": "file",
                    "encoding": "base64",
                    "content": base64.b64encode(b"print(1)").decode(),
                }
            case "/contents/binary":
                data = {"type": "file", "encoding": "base64", "content": "AA=="}
            case "/issues/3":
                data = {"number": 3, "title": "Bug", "body": "Details"}
            case "/pulls":
                data = [{"number": 7, "title": "A change"}]
            case "/pulls/7":
                data = {"number": 7, "head": {"sha": SHA}, "base": {"ref": "main"}}
            case "/pulls/7/files":
                data = [{"filename": "hello.py", "additions": 1, "patch": "hidden"}]
            case "/issues/8":
                raise web.HTTPFound("/repos/unapproved/other")
            case "/issues/9":
                raise web.HTTPForbidden(text="sensitive provider message")
            case "/issues/10":
                self.db.execute("UPDATE threads SET stopped=1")
                data = {"number": 10, "body": "stale response"}
            case path if path == "/commits/" + SHA:
                data = {"sha": SHA, "commit": {"message": "A change"}}
            case _:
                raise web.HTTPNotFound()
        return web.json_response(data)

    async def invoke(self, name, args=None, caller=CALLER, error=False):
        request = {
            "id": 1,
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": args or {},
                "_meta": {"ansi": caller},
            },
        }
        reply = await asyncio.to_thread(github.respond, request)
        result = reply["result"]
        self.assertEqual(result.get("isError", False), error, result)
        text = result["content"][0]["text"]
        return text if error else json.loads(text)

    async def test_repository_tools_use_only_fixed_get_endpoints(self):
        repo = await self.invoke("get_repository")
        self.assertEqual(repo, {"full_name": "sample/repo", "private": True})
        files = await self.invoke("get_contents")
        self.assertEqual(files["entries"][0]["name"], "hello.py")
        issue = await self.invoke("get_issue", {"number": 3})
        self.assertEqual(issue["title"], "Bug")
        pulls = await self.invoke("list_pull_requests", {"page": 2})
        pr = await self.invoke("get_pull_request", {"number": pulls[0]["number"]})
        self.assertEqual(pr["head"]["sha"], SHA)
        change = await self.invoke("list_pull_request_files", {"number": 7})
        self.assertEqual(change, [{"filename": "hello.py", "additions": 1}])
        commit = await self.invoke("get_commit", {"sha": SHA})
        self.assertEqual(commit["message"], "A change")
        source = await self.invoke(
            "get_contents", {"path": "hello world.py", "sha": SHA}
        )
        self.assertEqual(source["text"], "print(1)")
        self.assertEqual(
            self.requests[-1][1],
            "/repos/sample/repo/contents/hello%20world.py?ref=" + SHA,
        )
        for method, path, auth in self.requests:
            self.assertEqual(method, "GET")
            self.assertTrue(path.startswith("/repos/sample/repo"))
            self.assertIsNone(auth)

    async def test_repository_and_caller_cannot_be_chosen_by_input(self):
        for args in (
            {"repo": "another/repo"},
            {"url": "https://example.test"},
            {"path": "../other"},
            {"path": "/etc/passwd"},
            {"path": "../../pulls"},
            {"sha": "main?ref=elsewhere"},
            {"_meta": {"ansi": CALLER}},
        ):
            await self.invoke("get_contents", args, error=True)
        for number in (True, 0, "1/files", 1.5):
            await self.invoke("get_pull_request", {"number": number}, error=True)
        await self.invoke("create_pull_request", error=True)
        for caller in (
            None,
            {},
            dict(CALLER, agent="other"),
            dict(CALLER, root_session_id="other"),
            dict(CALLER, session_id="other", root_session_id="other"),
        ):
            await self.invoke("get_repository", caller=caller, error=True)
        for repo in ("", "https://example.test", "owner/..", "owner/repo?x=1"):
            os.environ["ANSI_LINEAR_GITHUB_REPO"] = repo
            await self.invoke("get_repository", error=True)
        self.assertFalse(self.requests)

    async def test_stop_finish_and_revocation_deny_access(self):
        self.db.execute("UPDATE inbox SET finished=1")
        await self.invoke("get_repository", error=True)
        self.db.execute("UPDATE inbox SET finished=0")
        stop = event(prompt="halt")
        stop["agentActivity"]["signal"] = "stop"
        await self.deliver(stop)
        await self.invoke("get_repository", error=True)
        self.db.execute("UPDATE threads SET stopped=0")
        self.db.execute("UPDATE installation SET access=NULL")
        await self.invoke("get_repository", error=True)
        self.assertFalse(self.requests)

    async def test_host_token_rotation_redirects_and_safe_errors(self):
        for _ in range(2):
            token = secrets.token_urlsafe(32)
            self.credential.write_text(token)
            self.credential.chmod(0o600)
            result = await self.invoke("get_repository")
            self.assertNotIn(token, json.dumps(result))
            self.assertEqual(self.requests[-1][2], "Bearer " + token)
        redirect = await self.invoke("get_issue", {"number": 8}, error=True)
        self.assertIn("302", redirect)
        self.assertEqual(len(self.requests), 3)
        message = await self.invoke("get_issue", {"number": 9}, error=True)
        self.assertNotIn("sensitive", message)
        self.assertNotIn(token, message)
        await self.invoke("get_contents", {"path": "binary"}, error=True)
        self.credential.chmod(0o644)
        await self.invoke("get_repository", error=True)
        self.credential.unlink()
        self.credential.symlink_to(self.root / "bridge.sqlite")
        await self.invoke("get_repository", error=True)
        self.assertEqual(len(self.requests), 5)

    async def test_stop_during_request_discards_result(self):
        error = await self.invoke("get_issue", {"number": 10}, error=True)
        self.assertNotIn("stale response", error)
        self.assertEqual(len(self.requests), 1)
