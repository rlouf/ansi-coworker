"""Real local Git and the guest helper. All GitHub requests use a fixture."""

import asyncio
import json
import os
import runpy
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fixture import Example, event, reply
from test_github import CALLER
from test_runtime import RuntimeExample
from test_setup import ROOT

from ansi_coworker.bridge import (
    git_tools,
    github,
    linear,
    repositories,
    state,
    webhooks,
)
from ansi_coworker.github_app import App, GitHubError

HELPER = runpy.run_path(str(ROOT / "live/skills/answer/bin/github-work"))
REQUEST = "session:thread"
TARGET = "sample/repo"
BRIEF = "Open a draft PR in sample/repo to update the greeting."


def command(root, *args):
    return (
        subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=fixture@example.org",
                *args,
            ],
            cwd=root,
            stderr=subprocess.PIPE,
        )
        .decode()
        .strip()
    )


class SourceCommentTest(Example):
    async def test_missing_source_resolves_once_using_verified_creator(self):
        await self.client.close()
        self.config = replace(self.config, git_installation="2")
        await self.start_receiver()
        graphql = linear.Linear.graphql
        lookups = []

        async def original(client, token, query, **variables):
            if query != linear.SOURCE:
                return await graphql(client, token, query, **variables)
            thread = variables["thread"]
            lookups.append(thread)
            return {
                "agentSession": {
                    "id": thread,
                    "creator": {"id": "human"},
                    "issue": {"id": "issue", "team": {"id": "team"}},
                    "sourceComment": {
                        "id": "src",
                        "user": {"id": thread},
                        "body": BRIEF,
                    },
                }
            }

        with patch.object(linear.Linear, "graphql", original):
            for thread in ("human", "other"):
                message = event(thread)
                message["agentSession"]["sourceCommentId"] = "src"
                message["promptContext"] = "/pr sample/other from a quote"
                await self.deliver(message)
                await self.activity("thought", thread)
                async with asyncio.timeout(3):
                    while self.db.execute(
                        "SELECT 1 FROM outbox WHERE kind='git.source' AND remote IS NULL"
                    ).fetchone():
                        await asyncio.sleep(0.01)
                await self.deliver(message)
        self.assertEqual(lookups, ["human", "other"])
        grants = self.db.execute(
            "SELECT request,repo,body FROM repo_grants JOIN inbox USING(request)"
        ).fetchall()
        self.assertEqual([tuple(r) for r in grants], [("session:human", TARGET, BRIEF)])


class RepositoryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.home / "state"
        self.root.mkdir(mode=0o700)
        key = self.home / "key"
        key.touch(mode=0o600)
        self.app = App("1", "2", str(key))
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "ANSI_LINEAR_STATE_DIR": str(self.root),
            "ANSI_LINEAR_WORKSPACE": str(self.home / "mount/live"),
            "ANSI_LINEAR_GITHUB_REPO": "sample/*",
            "ANSI_GITHUB_FEEDBACK_USER": "71",
            **self.app.values(),
        }
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.config = linear.Config(
            "client",
            "secret",
            "sign",
            "",
            "team",
            frozenset(["human"]),
            git_installation="2",
        )
        db = self.db = state.connect(self.root)
        self.addCleanup(db.close)
        db.execute(
            "INSERT INTO installation VALUES(1,'client','org','team','app','access','refresh',0)"
        )
        first = event()
        first["agentSession"]["comment"] = {"userId": "human", "body": "@ansi " + BRIEF}
        webhooks.accept(db, self.config, "start", first)
        db.execute("UPDATE inbox SET event='evt'")
        self.remotes = {}
        for repo in (TARGET, "sample/library"):
            where = self.home / repo
            where.mkdir(parents=True)
            command(where, "init", "-b", "main")
            (where / "hello.py").write_text("print('hello')\n")
            (where / "old").write_text("delete me")
            command(where, "add", ".")
            command(where, "commit", "-m", "original")
            self.remotes[repo] = where
        self.enterContext(
            patch.object(repositories, "remote", side_effect=self.remotes.get)
        )
        # Keep the production protocol check. Use file transport only in this test.
        run = subprocess.run

        def local(*args, **kwargs):
            env = kwargs.get("env", {})
            if "GIT_ALLOW_PROTOCOL" in env:
                self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
                self.assertNotIn("private-token", str(args))
                self.assertNotIn("GITHUB_APP_PRIVATE_KEY_PATH", env)
                env["GIT_ALLOW_PROTOCOL"] = "file"
            return run(*args, **kwargs)

        self.enterContext(patch("subprocess.run", side_effect=local))
        self.token = self.enterContext(
            patch.object(App, "token", return_value="private-token")
        )
        self.pulls = []
        self.lost = False
        self.enterContext(patch.object(repositories, "api", side_effect=self.api))
        self.enterContext(patch.dict(HELPER["submit"].__globals__, tool=self.tool))

    def api(self, token, endpoint, body=None):
        self.assertEqual(token, "private-token")
        if "/pulls" not in endpoint:
            repo = endpoint.removeprefix("/repos/")
            self.assertIn(repo, self.remotes)
            return {"full_name": repo, "id": 81, "default_branch": "main"}
        self.assertTrue(endpoint.startswith("/repos/sample/repo/pulls"))
        if body is None:
            return self.pulls
        self.assertEqual(body["base"], "main")
        self.assertTrue(body["draft"])
        self.assertRegex(body["head"], "^ansi/[0-9a-f]{32}$")
        sha = command(self.remotes[TARGET], "rev-parse", body["head"])
        pr = {
            "head": {"ref": body["head"], "sha": sha, "repo": {"id": 81}},
            "base": {"ref": "main", "repo": {"id": 81}},
            "number": 44,
            "draft": True,
            "state": "open",
        }
        self.pulls.append(pr)
        if self.lost:
            raise GitHubError("Lost PR response")
        return pr

    def tool(self, name, **args):
        return git_tools.call(
            {"_meta": {"ansi": CALLER}, "name": name, "arguments": args}
        )

    def checkout(self, repo=TARGET):
        root = self.home / "guest" / repo
        HELPER["checkout"](REQUEST, repo, root)
        return root

    def submit(self, root, repo=TARGET):
        HELPER["submit"](
            REQUEST, repo, root, "Greet", "Tested", ["hello.py", "test.py", "old"]
        )

    def test_multi_repo_clone_edit_test_push_draft_retry_and_watch(self):
        original = command(self.remotes[TARGET], "rev-parse", "HEAD")
        lib = self.checkout("sample/library")
        with self.assertRaisesRegex(GitHubError, "human"):
            self.submit(lib, "sample/library")
        root = self.checkout()
        self.assertFalse((root / ".git").exists())
        self.assertEqual((lib / "hello.py").read_text(), "print('hello')\n")
        (root / "hello.py").write_text("print('hi')\n")
        (root / "test.py").write_text(
            "#" * 55000 + "\nassert 'hi' in open('hello.py').read()\n"
        )
        (root / "local.env").write_text("omitted")
        (root / "old").unlink()
        subprocess.run(["python3", "-I", "test.py"], cwd=root, check=True)
        self.lost = True
        with self.assertRaisesRegex(GitHubError, "Lost"):
            self.submit(root)
        self.submit(root)
        self.submit(root)
        self.assertEqual(len(self.pulls), 1)
        remote = self.remotes[TARGET]
        self.assertEqual(command(remote, "rev-parse", "main"), original)
        self.assertEqual(
            command(self.remotes["sample/library"], "branch", "--list"), "* main"
        )
        head = self.pulls[0]["head"]["sha"]
        self.assertEqual(command(remote, "show", head + ":hello.py"), "print('hi')")
        self.assertEqual(
            command(remote, "ls-tree", "--name-only", head), "hello.py\ntest.py"
        )
        self.assertEqual(
            github.draft_url(self.db, REQUEST), "https://github.com/sample/repo/pull/44"
        )
        watch = self.db.execute(
            "SELECT repo,number,thread,actor FROM github_watches"
        ).fetchone()
        self.assertEqual(tuple(watch), (TARGET, 44, "thread", "human"))
        self.db.execute("UPDATE inbox SET finished=1")
        repositories.cleanup(self.root, self.db)
        self.assertFalse(list((self.root / "git").iterdir()))

    def test_no_write_from_context_or_unrelated_human(self):
        for i, comment in enumerate(({}, {"userId": "someone", "body": BRIEF})):
            start = event("other" + str(i))
            start["agentSession"]["comment"] = comment
            start["promptContext"] = BRIEF
            webhooks.accept(self.db, self.config, str(i), start)
        for i, body in enumerate(
            ("Do not " + BRIEF, "Review sample/repo", "Someone said /pr sample/repo")
        ):
            webhooks.accept(
                self.db,
                self.config,
                "negative" + str(i),
                reply(body, activity="question" + str(i)),
            )
        webhooks.accept(
            self.db,
            self.config,
            "ok",
            reply("/pr sample/library fix tests", activity="yes"),
        )
        rows = self.db.execute(
            "SELECT request,repo FROM repo_grants ORDER BY rowid"
        ).fetchall()
        self.assertEqual(
            [tuple(r) for r in rows],
            [(REQUEST, TARGET), ("prompt:yes", "sample/library")],
        )

    def test_denies_unsafe_location_stale_event_stop_and_feedback(self):
        for repo in (
            "someone/private",
            "../../outside",
            "sample/.git",
            "sample/../repo",
        ):
            with self.assertRaises(GitHubError):
                self.tool("clone", repo=repo, request=REQUEST, offset=0)
        with self.assertRaises(GitHubError):
            self.tool("clone", repo=TARGET, request="prompt:other", offset=0)
        for sql in ("UPDATE inbox SET mode='github'", "UPDATE threads SET stopped=1"):
            self.db.execute(sql)
            result = git_tools.respond(
                {
                    "method": "tools/call",
                    "params": {
                        "_meta": {"ansi": CALLER},
                        "name": "clone",
                        "arguments": {"request": REQUEST, "repo": TARGET, "offset": 0},
                    },
                }
            )
            self.assertTrue(result["isError"])
            self.assertNotIn("private-token", str(result))
        self.token.assert_not_called()

    def test_no_host_paths_or_workflow_publication(self):
        root = self.checkout()
        for name in (".git/config", ".github/workflows/test.yml"):
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("test")
            with self.assertRaises(GitHubError):
                HELPER["submit"](REQUEST, TARGET, root, "Forbidden", "", [name])
        self.assertFalse(self.pulls)
        self.assertFalse(self.db.execute("SELECT 1 FROM repo_changes").fetchall())


async def install_git_fixture(test):
    import shutil

    remote = test.root / "example"
    remote.mkdir()
    command(remote, "init", "-b", "main")
    (remote / "greeting").write_text("hello\n")
    (remote / "data").write_bytes(os.urandom(220000))
    command(remote, "add", ".")
    command(remote, "commit", "-m", "original")
    key = test.root / "fixture.key"
    key.touch(mode=0o600)
    shutil.copy(
        Path(__file__).with_name("git_fixture.py"), test.root / "ansi-coworker-git"
    )
    test.env.update(
        PATH=str(test.root) + ":" + test.env["PATH"],
        ANSI_LINEAR_GITHUB_REPO="sample/*",
        ANSI_GITHUB_FEEDBACK_USER="0",
        **App("1", "2", str(key)).values(),
    )
    await test.ansi("plugins", "install", ROOT / "plugins/github-work", "--no-connect")


class GitMounted(RuntimeExample):
    async def test_real_ansi_plugin_and_guest_helper(self):
        await install_git_fixture(self)
        async with self.mounted_calls("github-work", set(git_tools.TOOLS)) as call:
            request = "session:paused"
            github.grant(self.db, request, "2", "/pr sample/example hello")
            loop = asyncio.get_running_loop()

            def tool(name, **args):
                result = asyncio.run_coroutine_threadsafe(
                    call(name, args), loop
                ).result(12)
                return json.loads(result["content"][0]["text"])

            with patch.dict(HELPER["submit"].__globals__, tool=tool):
                repo = "sample/example"
                root = self.root / "guest"
                await asyncio.to_thread(HELPER["checkout"], request, repo, root)
                self.assertEqual(
                    (root / "data").read_bytes(),
                    (self.root / "example/data").read_bytes(),
                )
                (root / "greeting").write_text("hi\n")
                await asyncio.to_thread(
                    HELPER["submit"],
                    request,
                    repo,
                    root,
                    "Greet",
                    "Tested",
                    ["greeting"],
                )
                self.assertEqual(
                    github.draft_url(self.db, request),
                    "https://github.com/sample/example/pull/44",
                )
