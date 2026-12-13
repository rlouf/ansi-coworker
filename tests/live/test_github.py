"""Call the official tool names through ansi's host hooks and an isolated fixture."""

import hashlib
import json

import mcp_fixture
from test_runtime import RuntimeExample

from ansi_linear.bridge import github_policy

SESSION = "agent/liaison/linear-org-issue"
CALLER = {"agent": "liaison", "session_id": SESSION, "root_session_id": SESSION}
TARGET = {"owner": "sample", "repo": "repo"}


class GitHubTest(RuntimeExample):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.env.update(mcp_fixture.install(self.root))
        self.log = self.root / "calls"

    async def test_only_active_root_liaison_can_read(self):
        async with self.github_calls({}):
            self.assertEqual(
                github_policy.authorize(self.root, CALLER), "session:paused"
            )
            for caller in (
                None,
                {},
                dict(CALLER, agent="other"),
                dict(CALLER, root_session_id="other"),
                dict(CALLER, session_id="other", root_session_id="other"),
            ):
                with self.assertRaises(github_policy.Unavailable):
                    github_policy.authorize(self.root, caller)
        self.assertFalse(self.log.exists())

    async def test_official_arguments_and_embedded_file_text(self):
        args = {**TARGET, "path": "hello.py", "sha": "a" * 40}
        async with self.github_calls({}) as call:
            result = await call("get_file_contents", args)
            self.assertEqual(result["content"][1]["resource"]["text"], "print('hello')")
            self.assertNotIn("fixture-only", json.dumps(result))
            self.assertEqual(
                json.loads(self.log.read_text()),
                [
                    "get_file_contents",
                    args,
                    hashlib.sha256(b"fixture-only").hexdigest(),
                ],
            )

    async def test_reject_other_repositories_and_unsafe_parameters_before_dispatch(
        self,
    ):
        async with self.github_calls({}) as call:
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
            ):
                result = await call("get_file_contents", {**TARGET, **args})
                self.assertEqual(result["error"]["code"], "permission_denied")
            for name, method in (
                ("issue_read", "get_parent"),
                ("pull_request_read", "get_comments"),
            ):
                result = await call(name, {**TARGET, "method": method})
                self.assertEqual(result["error"]["code"], "permission_denied")
        self.assertFalse(self.log.exists())

    async def test_missing_repository_denies_access(self):
        async with self.github_calls({"ANSI_LINEAR_GITHUB_REPO": ""}) as call:
            result = await call("get_file_contents", TARGET)
            self.assertEqual(result["error"]["code"], "permission_denied")
        self.assertFalse(self.log.exists())

    async def test_missing_token_denies_access_before_interactive_oauth(self):
        del self.env["GITHUB_PERSONAL_ACCESS_TOKEN"]
        async with self.github_calls({}) as call:
            result = await call("get_file_contents", TARGET)
            self.assertIn("before-call", result["error"]["message"])
        self.assertFalse(self.log.exists())

    async def test_stop_finish_and_revocation_deny_access(self):
        async with self.github_calls({}) as call:
            for query in (
                "UPDATE inbox SET finished=1",
                "UPDATE inbox SET finished=0; UPDATE threads SET stopped=1",
                "UPDATE threads SET stopped=0; UPDATE installation SET access=NULL",
            ):
                self.db.executescript(query)
                result = await call("get_file_contents", TARGET)
                self.assertEqual(result["error"]["code"], "permission_denied")
        self.assertFalse(self.log.exists())

    async def test_provider_errors_and_binary_content_are_not_forwarded(self):
        async with self.github_calls({}) as call:
            for path in ("fail", "binary", "large-file", "large-result"):
                result = await call("get_file_contents", {**TARGET, "path": path})
                self.assertIn("after-call", result["error"]["message"])
                self.assertNotIn("private provider", str(result))
                self.assertNotIn("AA==", str(result))
                self.assertNotIn("oversized", str(result))

    async def test_next_turn_on_same_issue_cannot_inherit_result(self):
        async with self.github_calls({}) as call:
            result = await call("get_file_contents", {**TARGET, "path": "next-turn"})
            self.assertIn("after-call", result["error"]["message"])
            self.assertNotIn("print('hello')", str(result))
            self.assertEqual(github_policy.authorize(self.root, CALLER), "next")

    async def test_stop_during_request_discards_result(self):
        async with self.github_calls({}) as call:
            result = await call("get_file_contents", {**TARGET, "path": "stop"})
            self.assertIn("after-call", result["error"]["message"])
            self.assertNotIn("print('hello')", str(result))
            self.assertEqual(len(self.log.read_text().splitlines()), 1)
