"""Exercise the GitHub policy using the standard MCP client and a stdio fixture."""

import hashlib
import json
import os
import secrets
from unittest.mock import patch

import mcp_fixture
from fixture import Example, event
from mcp.shared.memory import create_connected_server_and_client_session

from ansi_linear.bridge import github_guard as guard

SESSION = "agent/liaison/linear-org-issue"
CALLER = {"agent": "liaison", "session_id": SESSION, "root_session_id": SESSION}
TARGET = {"owner": "sample", "repo": "repo"}


class GitHubTest(Example):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.deliver(event())
        await self.activity("thought")
        self.db.execute("UPDATE inbox SET event='evt'")
        self.enterContext(patch.dict(os.environ, mcp_fixture.install(self.root)))
        self.log = self.root / "calls"
        self.credential = self.root / "github.token"

    async def invoke(
        self, name="get_file_contents", args=None, caller=CALLER, error=True
    ):
        async with create_connected_server_and_client_session(guard.server) as client:
            response = await client.call_tool(
                name,
                {**TARGET, **(args or {})},
                meta={"ansi": caller} if caller else None,
            )
            self.assertEqual(response.isError, error, response)
            return response

    async def test_only_selected_official_tools_and_schemas_are_exposed(self):
        async with create_connected_server_and_client_session(guard.server) as client:
            tools = (await client.list_tools()).tools
        self.assertEqual([t.name for t in tools], list(guard.TOOLS))
        for tool in tools:
            self.assertIn("Fixture description", tool.description)
            self.assertIn("owner=sample and repo=repo", tool.description)
            self.assertTrue(tool.annotations.readOnlyHint)
        self.assertFalse(self.log.exists())

    async def test_official_arguments_rotation_and_embedded_file_text(self):
        args = {"path": "hello.py", "sha": "a" * 40}
        for _ in range(2):
            token = secrets.token_urlsafe(32)
            self.credential.write_text(token)
            result = await self.invoke(args=args, error=False)
            self.assertNotIn(token, result.model_dump_json())
            self.assertEqual(result.content[1].type, "resource")
            self.assertEqual(result.content[1].resource.text, "print('hello')")
            self.assertEqual(
                json.loads(self.log.read_text().splitlines()[-1]),
                [
                    "get_file_contents",
                    {**TARGET, **args},
                    hashlib.sha256(token.encode()).hexdigest(),
                ],
            )

    async def test_repository_and_caller_cannot_be_chosen_by_input(self):
        for args in (
            {"owner": "other"},
            {"repo": "other"},
            {"Repo": "other"},
            {"url": "https://example.test"},
            {"path": "../other"},
            {"path": "/etc/passwd"},
            {"path": "%2e%2e/other"},
            {"ref": "main"},
            {"sha": "main?ref=elsewhere"},
            {"_meta": {"ansi": CALLER}},
        ):
            await self.invoke(args=args)
        await self.invoke("push_files")
        await self.invoke("pull_request_read", {"method": "get_comments"})
        await self.invoke("issue_read", {"method": "get_parent"})
        for caller in (
            None,
            {},
            dict(CALLER, agent="other"),
            dict(CALLER, root_session_id="other"),
            dict(CALLER, session_id="other", root_session_id="other"),
        ):
            await self.invoke(caller=caller)
        for repo in ("", "https://example.test", "owner/..", "owner/repo?x=1"):
            os.environ["ANSI_LINEAR_GITHUB_REPO"] = repo
            await self.invoke()
        self.assertFalse(self.log.exists())

    async def test_stop_finish_and_revocation_deny_access(self):
        self.db.execute("UPDATE inbox SET finished=1")
        await self.invoke()
        self.db.execute("UPDATE inbox SET finished=0")
        stop = event(prompt="halt")
        stop["agentActivity"]["signal"] = "stop"
        await self.deliver(stop)
        await self.invoke()
        self.db.execute("UPDATE threads SET stopped=0")
        self.db.execute("UPDATE installation SET access=NULL")
        await self.invoke()
        self.assertFalse(self.log.exists())

    async def test_private_token_required_before_starting_the_server(self):
        self.credential.chmod(0o644)
        await self.invoke()
        self.credential.unlink()
        await self.invoke()
        self.credential.symlink_to(self.root / "bridge.sqlite")
        await self.invoke()
        self.assertFalse(self.log.exists())

    async def test_provider_errors_and_binary_content_are_not_forwarded(self):
        error = await self.invoke(args={"path": "fail"})
        self.assertNotIn("private provider", error.model_dump_json())
        error = await self.invoke(args={"path": "binary"})
        self.assertNotIn("AA==", error.model_dump_json())

    async def test_next_turn_on_same_issue_cannot_inherit_result(self):
        response = await self.invoke(args={"path": "next-turn"})
        self.assertNotIn("print('hello')", response.model_dump_json())
        self.assertEqual(guard.authorize(self.root, CALLER), "next")

    async def test_stop_during_request_discards_result(self):
        response = await self.invoke(args={"path": "stop"})
        self.assertNotIn("print('hello')", response.model_dump_json())
        self.assertEqual(len(self.log.read_text().splitlines()), 1)
