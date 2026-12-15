"""Real local Git and the guest helper. All GitHub requests use a fixture."""

import asyncio
import json
import os
import runpy
import subprocess
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner
from fixture import Example, event, reply
from test_github import CALLER
from test_github_feedback import COMMENT, INLINE, REVIEW, GitHubDeliveries, feedback
from test_runtime import RuntimeExample
from test_setup import ROOT

from ansi_coworker.__main__ import cli
from ansi_coworker.bridge import (
    git_tools,
    github,
    health,
    linear,
    read_policy,
    repositories,
    state,
    turns,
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
            patch.object(
                repositories,
                "remote",
                side_effect=lambda repo: self.remotes[repo].as_uri(),
            )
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
        if endpoint.endswith("/pulls/44"):
            self.assertIsNone(body)
            pr = self.pulls[0]
            pr["head"]["sha"] = command(
                self.remotes[TARGET], "rev-parse", pr["head"]["ref"]
            )
            return pr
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

    def open_draft(self):
        root = self.checkout()
        (root / "hello.py").write_text("print('hi')\n")
        self.submit(root)
        self.config = replace(
            self.config,
            github=github.GitHub("sample/*", "secret", 71, installation="2"),
        )
        return self.pulls[0]["head"]["ref"]

    def review(self, kind=COMMENT, number=44, item=1, repo_id=81, **fields):
        self.db.execute("UPDATE inbox SET finished=1")
        data = feedback(kind, number=number, item_id=item)
        data["installation"] = {"id": 2}
        data["repository"]["id"] = repo_id
        data["review" if kind == REVIEW else "comment"].update(fields)
        delivery = f"{kind}-{item}"
        self.assertTrue(github.accept(self.db, self.config, kind, delivery, data))
        self.assertFalse(
            github.accept(self.db, self.config, kind, delivery + "-retry", data)
        )
        self.db.execute("UPDATE inbox SET event=request WHERE finished=0")
        return self.db.execute(
            "SELECT request FROM work_items WHERE finished=0"
        ).fetchone()[0]

    def edit(self, request, before="hi", after="welcome"):
        root = self.home / "guest" / request
        HELPER["checkout"](request, TARGET, root)
        self.assertEqual((root / "hello.py").read_text(), f"print('{before}')\n")
        (root / "hello.py").write_text(f"print('{after}')\n")
        return lambda: HELPER["submit"](
            request, TARGET, root, "Revise", "Tested", ["hello.py"]
        )

    def check_replay(self, path, publish):
        original = path.read_bytes()
        with (
            patch.object(repositories, "push", side_effect=GitHubError("offline")),
            self.assertRaisesRegex(GitHubError, "offline"),
        ):
            publish()
        # Each tool call opens a new connection. Check both an interrupted
        # reservation and an already confirmed receipt.
        for stage in ("reserved", "confirmed"):
            with self.subTest(stage=stage):
                path.write_text("print('different upload')\n")
                self.token.reset_mock()
                with self.assertRaisesRegex(GitHubError, "upload changed"):
                    publish()
                self.token.assert_not_called()
                path.write_bytes(original)
                publish()
                self.assertEqual(len(self.pulls), 1)
                branch = self.pulls[0]["head"]["ref"]
                self.assertEqual(
                    command(self.remotes[TARGET], "show", branch + ":hello.py"),
                    original.decode().strip(),
                )

    def test_draft_replay_checks_original_upload(self):
        root = self.checkout()
        path = root / "hello.py"
        path.write_text("print('first upload')\n")
        self.check_replay(path, lambda: self.submit(root))

    def test_revision_replay_checks_original_upload(self):
        self.open_draft()
        request = self.review()
        self.check_replay(
            self.home / "guest" / request / "hello.py", self.edit(request)
        )

    def test_legacy_receipt_cannot_be_rebound_to_an_upload(self):
        self.open_draft()
        self.db.execute("DELETE FROM repo_submissions")
        self.token.reset_mock()
        with self.assertRaisesRegex(GitHubError, "No saved upload digest"):
            self.submit(self.home / "guest" / TARGET)
        self.token.assert_not_called()
        self.assertTrue(github.draft_url(self.db, REQUEST))

    def lose_draft_receipt(self):
        root = self.checkout()
        (root / "hello.py").write_text("print('recover me')\n")
        self.lost = True
        with self.assertRaisesRegex(GitHubError, "Lost PR response"):
            self.submit(root)
        return root

    def test_terminal_failure_leaves_a_recoverable_draft(self):
        self.lose_draft_receipt()
        with state.transaction(self.db):
            row = self.db.execute("SELECT * FROM work_items").fetchone()
            with self.assertLogs(turns.LOG):
                turns.report(self.db, row, "silent")
        repositories.cleanup(self.root, self.db)
        self.assertFalse(list((self.root / "git").iterdir()))
        with closing(state.connect(self.root)) as db:
            report = asyncio.run(health.snapshot(db, self.root))
            self.assertIn("draft_unconfirmed", report["alerts"])
            self.assertEqual(report["unresolved_writes"][0]["request"], REQUEST)
            url = repositories.recover_draft(
                db, REQUEST, self.app, "sample/*", reviewer="71", actors={"human"}
            )
            self.assertEqual(url, "https://github.com/sample/repo/pull/44")
            self.assertEqual(github.draft_url(db, REQUEST), url)
            self.assertEqual(
                db.execute("SELECT number FROM github_watches").fetchone()[0], 44
            )
            self.assertFalse(
                asyncio.run(health.snapshot(db, self.root))["unresolved_writes"]
            )
        self.token.assert_called_with(TARGET, review=True)
        self.assertEqual(len(self.pulls), 1)

    def test_no_second_post_or_receipt_for_missing_or_ambiguous_draft(self):
        root = self.lose_draft_receipt()
        pr = self.pulls.pop()
        with self.assertRaisesRegex(GitHubError, "unconfirmed"):
            self.submit(root)
        self.assertFalse(self.pulls)
        self.db.execute("UPDATE inbox SET finished=1")
        for matches in ([], [pr, pr], [dict(pr, head=dict(pr["head"], sha="other"))]):
            self.pulls = matches
            with self.assertRaises(GitHubError):
                repositories.recover_draft(self.db, REQUEST, self.app, "sample/*")
            self.assertIsNone(github.draft_url(self.db, REQUEST))
            self.assertTrue(self.db.execute("SELECT 1 FROM pending_drafts").fetchone())

    def test_recovery_after_stop_never_restores_a_watch(self):
        self.lose_draft_receipt()
        self.db.execute("UPDATE threads SET stopped=1")
        self.db.execute("UPDATE inbox SET finished=1")
        repositories.recover_draft(
            self.db, REQUEST, self.app, "sample/*", reviewer="71", actors={"human"}
        )
        self.assertIsNone(self.db.execute("SELECT 1 FROM github_watches").fetchone())

    def test_lost_receipt_retry_honors_a_newer_unwatch(self):
        root = self.lose_draft_receipt()
        self.db.execute(
            """INSERT INTO inbox(request,thread,actor,mode,body,received,finished)
            SELECT 'unwatch','thread','human','watch_command','unwatch PR #44',started+1,1
            FROM pending_drafts"""
        )
        self.submit(root)
        self.assertTrue(github.draft_url(self.db, REQUEST))
        self.assertIsNone(self.db.execute("SELECT 1 FROM github_watches").fetchone())

    def test_draft_recovery_requires_the_original_installation_and_scope(self):
        self.lose_draft_receipt()
        self.db.execute("UPDATE inbox SET finished=1")
        self.token.reset_mock()
        for app, scope in (
            (replace(self.app, installation="3"), "sample/*"),
            (self.app, "other/*"),
        ):
            with self.assertRaisesRegex(GitHubError, "original GitHub App"):
                repositories.recover_draft(self.db, REQUEST, app, scope)
        self.token.assert_not_called()
        self.assertIsNone(github.draft_url(self.db, REQUEST))

    def test_manual_draft_recovery_is_read_only_on_github(self):
        self.lose_draft_receipt()
        self.db.execute("UPDATE inbox SET finished=1")
        result = CliRunner().invoke(cli, ["recover-draft", REQUEST])
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(result.output.strip(), github.draft_url(self.db, REQUEST))
        self.assertEqual(len(self.pulls), 1)
        self.assertIsNone(self.db.execute("SELECT 1 FROM github_watches").fetchone())

    def test_owner_feedback_builds_on_latest_draft_and_recovers_lost_push(self):
        branch = self.open_draft()
        remote = self.remotes[TARGET]
        original = parent = command(remote, "rev-parse", branch)
        before = "hi"
        for kind in (COMMENT, INLINE, REVIEW):
            key = self.review(
                kind,
                state="changes_requested",
                body=f"Say {kind}",
                commit_id=original,
                path="hello.py",
                side="RIGHT",
                diff_hunk="+print('hi')",
            )
            meta = json.loads(
                self.db.execute(
                    "SELECT metadata FROM github_feedback WHERE request=?", (key,)
                ).fetchone()[0]
            )
            self.assertTrue(meta["can_revise"])
            if kind == INLINE:
                self.assertEqual(
                    (meta["reviewed_sha"], meta["side"], meta["diff_hunk"]),
                    (original, "RIGHT", "+print('hi')"),
                )
            publish = self.edit(key, before, kind)
            publish()
            head = command(remote, "rev-parse", branch)
            self.assertEqual(command(remote, "rev-parse", branch + "^"), parent)
            self.assertEqual(
                command(remote, "show", branch + ":hello.py"), f"print('{kind}')"
            )
            # Restart between the successful push and SQLite confirmation.
            self.db.execute(
                "UPDATE repo_revisions SET confirmed=0 WHERE request=?", (key,)
            )
            publish()
            publish()
            self.assertEqual(command(remote, "rev-parse", branch), head)
            self.assertIn(
                f"/pull/44/commits/{head}", github.revision_receipt(self.db, key)
            )
            before, parent = kind, head
        self.assertEqual(len(self.pulls), 1)
        self.assertEqual(command(remote, "show", "main:hello.py"), "print('hello')")
        self.assertEqual(command(remote, "rev-list", "--count", branch), "5")

    def test_review_never_grants_broad_git_or_authorizes_other_watches(self):
        self.open_draft()
        github.change_watch(self.db, TARGET, 45, "thread", "human", "watch")
        for fields in (
            {"kind": REVIEW, "body": "approved"},
            {"kind": REVIEW, "item": 2, "state": "changes_requested", "body": None},
            {"number": 45},
            {"item": 2, "repo_id": 82},
        ):
            with self.assertRaisesRegex(GitHubError, "read-only"):
                self.tool("clone", repo=TARGET, request=self.review(**fields), offset=0)
        key = self.review(INLINE)
        self.token.reset_mock()
        with self.assertRaises(GitHubError):
            self.tool("repositories", request=key, page=1)
        with self.assertRaises(GitHubError):
            self.tool("clone", repo="sample/library", request=key, offset=0)
        for env in (
            {"ANSI_GITHUB_FEEDBACK_USER": "72"},
            {"GITHUB_APP_INSTALLATION_ID": "3"},
        ):
            with patch.dict(os.environ, env), self.assertRaises(GitHubError):
                self.tool("clone", repo=TARGET, request=key, offset=0)
        self.token.assert_not_called()

    def test_next_comment_recovers_only_a_recorded_push_after_restart(self):
        branch = self.open_draft()
        key = self.review()
        self.edit(key)()
        head = command(self.remotes[TARGET], "rev-parse", branch)
        row = self.db.execute(
            "SELECT * FROM work_items WHERE request=?", (key,)
        ).fetchone()
        with self.assertLogs(turns.LOG):
            turns.report(self.db, row, "silent")
        self.assertIn(
            head,
            self.db.execute(
                "SELECT body FROM outbox WHERE request=?", (key,)
            ).fetchone()[0],
        )
        self.db.execute("UPDATE repo_revisions SET confirmed=0 WHERE request=?", (key,))
        self.edit(self.review(item=2), before="welcome", after="again")()
        self.assertIn(head, github.revision_receipt(self.db, key))
        self.assertEqual(command(self.remotes[TARGET], "rev-parse", branch + "^"), head)

    def test_recheck_draft_fork_stop_and_unwatch_before_push(self):
        branch = self.open_draft()
        key = self.review()
        publish = self.edit(key)
        pr = self.pulls[0]
        for obj, change in (
            (pr, {"draft": False}),
            (pr, {"state": "closed"}),
            (pr, {"number": 45}),
            (pr["base"], {"ref": "other"}),
            (pr["head"], {"repo": {"id": 82}}),
            (pr["head"], {"ref": "main"}),
        ):
            with patch.dict(obj, change), self.assertRaises(GitHubError):
                publish()
        self.db.execute("UPDATE threads SET stopped=1")
        with self.assertRaises(read_policy.Unavailable):
            publish()
        self.db.execute("UPDATE threads SET stopped=0")
        github.change_watch(self.db, TARGET, 44, "thread", "human", "unwatch")
        github.change_watch(self.db, TARGET, 44, "thread", "human", "watch")
        with self.assertRaises(read_policy.Unavailable):
            publish()
        self.assertEqual(
            command(self.remotes[TARGET], "rev-list", "--count", branch), "2"
        )

    def test_human_push_after_preflight_wins(self):
        branch = self.open_draft()
        remote = self.remotes[TARGET]
        publish = self.edit(self.review())
        git = repositories.git

        def race(path, action, *args, **kwargs):
            if action == "push":
                command(remote, "switch", branch)
                command(remote, "commit", "--allow-empty", "-m", "human")
                command(remote, "switch", "main")
            return git(path, action, *args, **kwargs)

        with patch.object(repositories, "git", race), self.assertRaises(GitHubError):
            publish()
        self.assertEqual(command(remote, "log", "-1", "--format=%s", branch), "human")
        with self.assertRaisesRegex(GitHubError, "Someone else"):
            self.tool("clone", repo=TARGET, request=self.review(item=2), offset=0)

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


async def run_git_review(test):
    """Run the same signed round trip via mounted actions and in the VM."""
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
        ANSI_GITHUB_FEEDBACK_USER="71",
        **App("1", "2", str(key)).values(),
    )
    await test.ansi("plugins", "install", ROOT / "plugins/github-work", "--no-connect")
    await test.client.close()
    test.config = replace(
        test.config,
        git_installation="2",
        github=github.GitHub("sample/*", "fixture", 71, installation="2"),
    )
    await test.start_receiver()
    data = event()
    data["agentSession"]["comment"] = {
        "userId": "human",
        "body": "/pr sample/example hello",
    }
    async with test.runtime():
        await test.deliver(data)
        await test.activity("thought")
        body, _, _ = await test.activity("response")
        url = "https://github.com/sample/example/pull/44"
        test.assertIn(url, body)
        head = test.db.execute("SELECT head FROM repo_changes").fetchone()[0]
        test.assertEqual(command(remote, "show", head + ":greeting"), "hi")

        review = feedback(INLINE, number=44)
        review.update(
            installation={"id": 2}, repository={"full_name": "sample/example", "id": 81}
        )
        review["comment"].update(
            path="greeting", line=1, body="Say welcome instead.", commit_id=head
        )
        await GitHubDeliveries.post(test, INLINE, review)
        await GitHubDeliveries.post(test, INLINE, review)
        body, _, _ = await test.activity("response")
        branch = (test.root / "draft-branch").read_text()
        updated = command(remote, "rev-parse", branch)
        test.assertIn(f"{url}/commits/{updated}", body)
        test.assertEqual(command(remote, "rev-parse", branch + "^"), head)
        test.assertEqual(command(remote, "show", branch + ":greeting"), "welcome")
        test.assertEqual(len(test.turns), 2)


class GitMounted(RuntimeExample):
    async def answer(self, trigger):
        payload = trigger["payload"]
        request = payload["request_id"]
        review = payload["mode"] == "github"
        if review:
            self.assertTrue(payload["can_revise"])
            self.assertEqual(payload["body"], "Say welcome instead.")
            self.assertEqual(payload["path"], "greeting")
        async with self.mounted_actions("github-work", set(git_tools.TOOLS)) as call:
            loop = asyncio.get_running_loop()

            def tool(name, **args):
                result = asyncio.run_coroutine_threadsafe(
                    call(name, args), loop
                ).result(12)
                return json.loads(result["content"][0]["text"])

            with patch.dict(HELPER["submit"].__globals__, tool=tool):
                repo = "sample/example"
                root = self.root / ("revision" if review else "guest")
                await asyncio.to_thread(HELPER["checkout"], request, repo, root)
                self.assertEqual(
                    (root / "data").read_bytes(),
                    (self.root / "example/data").read_bytes(),
                )
                (root / "greeting").write_text("welcome\n" if review else "hi\n")
                await asyncio.to_thread(
                    HELPER["submit"],
                    request,
                    repo,
                    root,
                    "Greet",
                    "Tested",
                    ["greeting"],
                )
        return {"body": "Updated the greeting."}

    async def test_real_ansi_plugin_and_guest_helper(self):
        await run_git_review(self)
