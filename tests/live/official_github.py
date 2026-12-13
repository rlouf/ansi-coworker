"""Optional contract test for the official server. Run with make test-github."""

import base64
import hashlib
import os
import shlex
import shutil
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer
from fixture import Example, event
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SHA = "a" * 40
TEXT = "print(42)\n"
SESSION = "agent/liaison/linear-org-issue"


class OfficialGitHubTest(Example):
    async def github(self, request):
        path = request.match_info["path"]
        if path == "contents/answer.py":
            data = TEXT.encode()
            return web.json_response(
                {
                    "type": "file",
                    "name": "answer.py",
                    "path": "answer.py",
                    "encoding": "base64",
                    "size": len(data),
                    "content": base64.b64encode(data).decode(),
                    "sha": hashlib.sha1(
                        f"blob {len(data)}\0".encode() + data
                    ).hexdigest(),
                }
            )
        pull = {
            "number": 42,
            "title": "Example",
            "state": "open",
            "head": {"sha": SHA},
            "base": {"ref": "main"},
        }
        records = {
            "pulls": [pull],
            "pulls/42": pull,
            "pulls/42/files": [{"filename": "answer.py", "additions": 1}],
            "issues/42": {"number": 42, "title": "Example issue", "state": "open"},
            "commits/" + SHA: {"sha": SHA, "commit": {"message": "Example commit"}},
        }
        if path not in records:
            raise web.HTTPNotFound()
        return web.json_response(records[path])

    async def test_real_server_on_loopback(self):
        await self.deliver(event())
        await self.activity("thought")
        self.db.execute("UPDATE inbox SET event='evt'")
        app = web.Application()
        app.router.add_get("/api/v3/repos/sample/repo/{path:.*}", self.github)
        api = TestServer(app)
        await api.start_server()
        self.addAsyncCleanup(api.close)

        # Direct only the test child to the fixture. The production guard
        # never accepts a host or credentials from the calling agent.
        binary = shlex.quote(shutil.which("github-mcp-server"))
        launcher = self.root / "github-mcp-server"
        launcher.write_text(
            f'#!/bin/sh\nexec {binary} "$@" --gh-host {api.make_url("/")}\n'
        )
        launcher.chmod(0o700)
        token = self.root / "github.token"
        token.write_text("test-only")
        token.chmod(0o600)
        params = StdioServerParameters(
            command="ansi-linear-github-guard",
            env={
                "HOME": str(self.root),
                "PATH": f"{self.root}:{os.environ['PATH']}",
                "ANSI_LINEAR_STATE_DIR": str(self.root),
                "ANSI_LINEAR_GITHUB_REPO": "sample/repo",
            },
        )
        cases = [
            ("get_file_contents", {"path": "answer.py", "sha": SHA}, "print(42)"),
            ("get_commit", {"sha": SHA}, "Example commit"),
            ("issue_read", {"method": "get", "issue_number": 42}, "Example issue"),
            ("list_pull_requests", {}, "Example"),
            ("pull_request_read", {"method": "get", "pullNumber": 42}, SHA),
            (
                "pull_request_read",
                {"method": "get_files", "pullNumber": 42},
                "answer.py",
            ),
        ]
        async with stdio_client(params) as io, ClientSession(*io) as client:
            await client.initialize()
            tools = (await client.list_tools()).tools
            self.assertEqual({t.name for t in tools}, {name for name, _, _ in cases})
            for name, args, expected in cases:
                result = await client.call_tool(
                    name,
                    {"owner": "sample", "repo": "repo", **args},
                    meta={
                        "ansi": {
                            "agent": "liaison",
                            "session_id": SESSION,
                            "root_session_id": SESSION,
                        }
                    },
                )
                self.assertFalse(result.isError, result)
                self.assertIn(expected, result.model_dump_json())


if __name__ == "__main__":
    unittest.main()
