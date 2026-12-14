"""Publish against a disposable Git clone behind a loopback GitHub API."""

import asyncio
import base64
import os
import secrets
import subprocess
from dataclasses import replace
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from fixture import event, reply
from test_github_feedback import GitHubDeliveries
from test_patch import DECISION, SOURCE, TESTS, PatchExample
from test_stop import stop

from ansi_coworker.bridge import github, health, state
from ansi_coworker.bridge.packing_list import drafts
from ansi_coworker.bridge.packing_list import worker as packing

REPO = "example/sandbox"
URL = f"https://github.com/{REPO}/pull/42"
TOKEN = "publisher-only"
CHECK = "packing-list"
APP = 123456


class Drafts(PatchExample):
    post = GitHubDeliveries.post

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.client.close()
        self.remote = self.root / "remote"
        self.git("clone", "-q", str(self.repo), str(self.remote))
        self.base_ref = self.remote_git("branch", "--show-current")
        self.branch = self.head = self.pull = None
        self.lookups = self.recoveries = 0
        self.writes_gh = []
        self.lose = set()
        self.interrupt = None
        self.early = False
        self.gh = github.GitHub(REPO, secrets.token_hex(), publish_token=TOKEN)
        self.config = replace(self.config, github=self.gh)
        self.profile.update(draft_pr=True, ci_check=CHECK, ci_app_id=APP)
        api = web.Application()
        api.router.add_post("/graphql", self.graph)
        api.router.add_get("/repos/" + REPO + "/commits/{sha}", self.recover)
        api.router.add_get("/user", self.user)
        server = TestServer(api)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(
            patch.object(drafts, "API", str(server.make_url("")).rstrip("/"))
        )
        self.enterContext(
            patch.object(github, "USER_URL", str(server.make_url("/user")))
        )
        self.enterContext(patch.dict(os.environ, GITHUB_PERSONAL_ACCESS_TOKEN="reader"))
        await self.setup_board(**self.profile)
        await self.start_receiver()

    def remote_git(self, *args):
        return (
            subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(self.remote),
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.test",
                    *args,
                ]
            )
            .decode()
            .strip()
        )

    async def user(self, request):
        self.assertEqual(request.headers["Authorization"], "Bearer reader")
        return web.json_response({"id": 71, "type": "User"})

    async def recover(self, request):
        self.assertEqual(request.headers["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(request.match_info["sha"], self.head)
        self.recoveries += 1
        names = self.remote_git("diff", "--name-only", "HEAD^", "HEAD").splitlines()
        return web.json_response(
            {
                "sha": self.head,
                "commit": {"message": self.remote_git("log", "-1", "--format=%B")},
                "parents": [{"sha": self.remote_git("rev-parse", "HEAD^")}],
                "files": [
                    {"filename": f, "sha": self.remote_git("rev-parse", "HEAD:" + f)}
                    for f in names
                ],
            }
        )

    async def graph(self, request):
        self.assertEqual(request.headers["Authorization"], "Bearer " + TOKEN)
        body = await request.json()
        self.assertNotIn(TOKEN, str(body))
        query, params = body["query"], body["variables"]
        if query == drafts.LOOKUP:
            self.lookups += 1
            self.assertEqual(params["owner"] + "/" + params["name"], REPO)
            repo = {
                "id": "repo-id",
                "databaseId": 85,
                "nameWithOwner": REPO,
                "defaultBranchRef": {
                    "name": self.base_ref,
                    "target": {"oid": self.base},
                },
            }
            if params["work"]:
                self.assertEqual(params["ref"], "refs/heads/" + params["branch"])
                self.assertRegex(params["branch"], r"^ansi/packing-[0-9a-f-]{36}$")
                repo["ref"] = (
                    None
                    if not self.head
                    else {
                        "id": "branch-id",
                        "name": self.branch,
                        "target": {"oid": self.head},
                    }
                )
                repo["pullRequests"] = {
                    "nodes": [dict(self.pull, headRefOid=self.head)]
                    if self.pull
                    else []
                }
            return web.json_response({"data": {"repository": repo}})
        self.writes_gh.append(query)
        values = params["input"]
        if query == drafts.BRANCH:
            self.assertIsNone(self.branch)
            self.assertEqual(values["oid"], self.base)
            self.assertEqual(values["repositoryId"], "repo-id")
            self.branch = values["name"].removeprefix("refs/heads/")
            self.remote_git("switch", "-qc", self.branch, self.base)
            self.head = self.base
            result = {"createRef": {"ref": {"id": "branch-id"}}}
        elif query == drafts.COMMIT:
            self.assertEqual(values["branch"], {"id": "branch-id"})
            self.assertEqual(values["expectedHeadOid"], self.head)
            files = values["fileChanges"]["additions"]
            self.assertEqual(
                [f["path"] for f in files],
                [packing.DIRECTORY + "/" + f for f in ("packlist.py", "test_json.py")],
            )
            for item in files:
                (self.remote / item["path"]).write_bytes(
                    base64.b64decode(item["contents"])
                )
            self.remote_git("add", "examples")
            self.remote_git("commit", "-qm", values["message"]["headline"])
            self.head = self.remote_git("rev-parse", "HEAD")
            result = {"createCommitOnBranch": {"commit": {"oid": self.head}}}
        else:
            self.assertEqual(query, drafts.PULL)
            self.assertIsNone(self.pull)
            self.assertIs(values["draft"], True)
            self.assertFalse(values["maintainerCanModify"])
            self.assertEqual(values["headRefName"], self.branch)
            self.assertEqual(values["baseRefName"], self.base_ref)
            self.assertEqual(values["repositoryId"], "repo-id")
            self.pull = {
                "number": 42,
                "state": "OPEN",
                "isDraft": True,
                "headRefName": self.branch,
                "headRepository": {"id": "repo-id"},
                "baseRefName": self.base_ref,
                "baseRefOid": self.base,
            }
            result = {"createPullRequest": {"pullRequest": {"number": 42}}}
            if self.early:
                await self.post("check_run", self.run_event())
        if self.interrupt == query:
            await self.deliver(stop())
        if query in self.lose:
            self.lose.remove(query)
            raise web.HTTPServiceUnavailable()
        return web.json_response({"data": result})

    def run_event(self, run_id=900, conclusion="success"):
        return {
            "action": "completed",
            "repository": {"full_name": REPO, "id": 85},
            "check_run": {
                "name": CHECK,
                "app": {"id": APP},
                "id": run_id,
                "head_sha": self.head,
                "status": "completed",
                "conclusion": conclusion,
                "html_url": "https://untrusted.example",
                "pull_requests": [
                    {
                        "number": 42,
                        "head": {
                            "ref": self.branch,
                            "sha": self.head,
                            "repo": {"id": 85},
                        },
                        "base": {
                            "ref": self.base_ref,
                            "sha": self.base,
                            "repo": {"id": 85},
                        },
                    }
                ],
            },
        }

    async def wait_for_ci(self):
        body, _, _ = await self.activity("thought")
        self.assertIn(URL, body)
        self.assertIn(self.head, body)
        self.assertEqual(self.issue["state"]["id"], "active")
        async with asyncio.timeout(5):
            while self.head not in self.issue["description"]:
                await asyncio.sleep(0.025)
        self.assertIn(URL, self.issue["description"])
        self.assertFalse(self.puts)

    async def ready(self):
        body, _, _ = await self.activity("response")
        self.assertIn(URL, body)
        self.assertIn(self.head, body)
        self.assertIn("check_run_id=", body)
        self.assertNotIn("untrusted", body)
        self.assertNotIn("Nothing was pushed", body)
        async with asyncio.timeout(5):
            while self.issue["state"]["id"] != "verify":
                await asyncio.sleep(0.025)

    async def test_verified_publication_and_ci_after_restart(self):
        async with self.runtime():
            await self.ask()
            await self.decide()
            await self.wait_for_ci()
            status = await health.snapshot(self.db, self.root)
            self.assertEqual(status["work"]["waiting_ci"], 1)
            self.assertFalse(status["terminal_failures"])
            self.assertEqual(
                self.writes_gh, [drafts.BRANCH, drafts.COMMIT, drafts.PULL]
            )
            self.assertFalse(self.finished)
            self.assertEqual(self.remote_git("rev-parse", self.base_ref), self.base)
            self.assertEqual(
                (self.remote / packing.DIRECTORY / "packlist.py").read_text(), SOURCE
            )
            self.assertEqual(
                (self.remote / packing.DIRECTORY / "test_json.py").read_text(), TESTS
            )
            record = self.db.execute("SELECT * FROM drafts").fetchone()
            self.assertEqual(record["work"], self.work[0]["work_id"])
            self.assertEqual(record["generation"], "handoff-1")
            self.assertEqual(record["head"], self.head)
            self.assertEqual(record["url"], URL)
            self.assertEqual(
                self.db.execute(
                    "SELECT thread FROM github_watches WHERE number=42"
                ).fetchone()[0],
                "thread",
            )
            self.assertNotIn(TOKEN, str(self.work))
            self.assertNotIn(TOKEN, str(list(self.db.iterdump())))
        await self.client.close()
        self.db.close()
        self.db = state.connect(self.root)
        self.addCleanup(self.db.close)
        await self.start_receiver()
        count = self.lookups
        await asyncio.sleep(0.1)
        self.assertEqual(self.lookups, count)
        check = self.run_event()
        await self.post("check_run", check, delivery="first")
        await self.post("check_run", check, delivery="first")
        await self.post("check_run", check)
        async with self.runtime():
            await self.ready()
            trace = health.trace(self.db, "github:first")
            self.assertEqual(
                [item["mode"] for item in trace], ["delegate", "worker", "result"]
            )
            self.assertIn("response", [op["kind"] for op in trace[-1]["effects"]])
            self.assertNotIn(TOKEN, str(trace))
            self.assertEqual(len(self.finished), 1)
            self.assertTrue(self.finished[0]["passed"])
            self.assertIn("check_run_id=900", self.issue["description"])
            self.assertEqual(len(self.writes_gh), 3)

    async def test_reconcile_lost_branch_commit_and_pull_responses_and_early_ci(self):
        self.lose = {drafts.BRANCH, drafts.COMMIT, drafts.PULL}
        self.early = True
        async with self.runtime():
            await self.ask()
            await self.decide()
            await self.deliver(reply(DECISION))
            async with asyncio.timeout(22):
                while not self.pull or self.lose:
                    await asyncio.sleep(0.025)
            body, _, _ = await self.activity("thought")
            self.assertIn(URL, body)
            await self.ready()
            self.assertEqual(
                self.writes_gh, [drafts.BRANCH, drafts.COMMIT, drafts.PULL]
            )
            self.assertEqual(self.recoveries, 1)
            self.assertEqual(
                self.remote_git("rev-list", "--count", self.base + "..HEAD"), "1"
            )
            self.assertEqual(len(self.finished), 1)

    async def test_wrong_identity_or_signature_cannot_unblock_a_failed_run(self):
        async with self.runtime():
            await self.ask()
            await self.decide()
            await self.wait_for_ci()
            before = self.lookups
            await self.post("check_run", self.run_event(), tamper=True, status=401)
            for path, value in (
                (("repository", "id"), 987),
                (("repository", "full_name"), "other/repo"),
                (("check_run", "name"), "other"),
                (("check_run", "app", "id"), 2),
                (("check_run", "pull_requests", 0, "number"), 41),
                (("check_run", "pull_requests", 0, "head", "repo", "id"), 9),
                (("check_run", "head_sha"), "a" * 40),
                (("check_run", "status"), "in_progress"),
                (("action",), "created"),
            ):
                check = self.run_event()
                cursor = check
                for item in path[:-1]:
                    cursor = cursor[item]
                cursor[path[-1]] = value
                await self.post("check_run", check)
            self.assertEqual(self.lookups, before)
            self.assertFalse(self.db.execute("SELECT * FROM check_events").fetchall())
            self.assertFalse(self.finished)
            await self.post("check_run", self.run_event(conclusion="failure"))
            body, _, _ = await self.activity("error")
            self.assertIn("failure", body)
            self.assertIn(URL, body)
            self.assertIn("check_run_id=900", body)
            self.assertIn("failure", self.issue["description"])
            self.assertFalse(self.finished[-1]["passed"])
            await self.post("check_run", self.run_event(901))
            self.assertEqual(self.issue["state"]["id"], "active")
            self.assertNotIn({"stateId": "verify"}, self.writes)
            self.assertEqual(len(self.finished), 1)

    async def test_revision_before_check_reuses_branch_and_rejects_old_sha(self):
        async with self.runtime():
            await self.ask()
            await self.decide()
            await self.wait_for_ci()
            old = self.run_event()
            first = self.head
            self.source += "\n# Revised documentation\n"
            await self.deliver(reply("Document the flag.", activity="revision"))
            await self.activity("thought")
            await self.wait_for_ci()
            self.assertNotEqual(self.head, first)
            self.assertEqual(self.remote_git("rev-parse", "HEAD^"), first)
            await self.post("check_run", old)
            self.assertFalse(self.db.execute("SELECT * FROM check_events").fetchall())
            self.assertFalse(self.finished)
            await self.post("check_run", self.run_event(901))
            await self.ready()
            self.assertEqual(
                [x["work_id"] for x in self.finished], [self.work[-1]["work_id"]]
            )
            self.assertEqual(
                self.writes_gh,
                [drafts.BRANCH, drafts.COMMIT, drafts.PULL, drafts.COMMIT],
            )
            self.assertEqual(
                self.db.execute(
                    "SELECT COUNT(*) FROM drafts WHERE number=42"
                ).fetchone()[0],
                2,
            )

    async def test_recheck_remote_head_on_webhook(self):
        async with self.runtime():
            await self.ask()
            await self.decide()
            await self.wait_for_ci()
            old = self.run_event()
            self.head = "a" * 40
            await self.post("check_run", old)
            body, _, _ = await self.activity("error")
            self.assertIn("head changed", body)
            self.assertFalse(self.finished[0]["passed"])
            self.assertEqual(self.issue["state"]["id"], "active")

    async def test_stop_after_branch_prevents_commit_and_pr(self):
        self.interrupt = drafts.BRANCH
        async with self.runtime():
            await self.ask()
            await self.decide()
            body, _, _ = await self.activity("response")
            self.assertIn("stopped", body)
            self.assertIn("GitHub", body)
            self.assertEqual(self.writes_gh, [drafts.BRANCH])
            self.assertEqual(self.head, self.base)
            self.assertFalse(self.finished)

    async def test_stop_during_ci_ignores_checks_without_a_lookup(self):
        async with self.runtime():
            await self.ask()
            await self.decide()
            await self.wait_for_ci()
            await self.deliver(stop())
            await self.activity("response")
            before = self.lookups
            await self.post("check_run", self.run_event())
            self.assertFalse(self.finished)
            self.assertEqual(self.lookups, before)
            self.assertFalse(self.db.execute("SELECT * FROM check_events").fetchall())
            self.assertFalse(self.db.execute("SELECT * FROM github_watches").fetchall())

    async def test_no_write_from_a_mention_or_after_undelegation(self):
        async with self.runtime():
            mention = event("mention")
            mention["agentSession"]["sourceCommentId"] = "comment"
            await self.deliver(mention)
            await self.activity("thought", "mention")
            await self.activity("error", "mention")
            self.assertFalse(self.work)
            self.assertFalse(self.writes_gh)
            self.release.clear()
            await self.ask()
            await self.decide()
            await asyncio.wait_for(self.pending.wait(), 8)
            self.issue["delegate"] = None
            self.release.set()
            async with asyncio.timeout(8):
                while not self.db.execute(
                    "SELECT stopped FROM threads WHERE thread='thread'"
                ).fetchone()[0]:
                    await asyncio.sleep(0.025)
            self.assertFalse(self.writes_gh)

    async def test_publishing_requires_explicit_pinned_profile_and_a_separate_token(
        self,
    ):
        with (
            patch.dict(
                os.environ,
                ANSI_LINEAR_GITHUB_REPO=REPO,
                GITHUB_WEBHOOK_SECRET="secret",
                ANSI_LINEAR_PUBLISH_TOKEN="reader",
            ),
            self.assertRaisesRegex(ValueError, "separate"),
        ):
            github.GitHub.load()
        with self.assertRaisesRegex(ValueError, "sample-project"):
            await self.setup_board(draft_pr=True)
        with self.assertRaisesRegex(ValueError, "ci-check"):
            await self.setup_board(**dict(self.profile, ci_check=None))
        with self.assertRaisesRegex(ValueError, "require"):
            await self.setup_board(**dict(self.profile, draft_pr=False))
        self.base = "a" * 40
        with self.assertRaisesRegex(ValueError, "commit"):
            await self.setup_board(**self.profile)
        self.base = self.git("rev-parse", "HEAD").decode().strip()
        self.config = replace(self.config, github=replace(self.gh, publish_token=None))
        with self.assertRaisesRegex(ValueError, "PUBLISH_TOKEN"):
            await self.setup_board(**self.profile)
        self.assertFalse(self.writes_gh)

    async def test_ci_without_owner_reads_reconciles_a_lost_pr_across_restart(self):
        await self.client.close()
        self.enterContext(patch.dict(os.environ, GITHUB_PERSONAL_ACCESS_TOKEN=""))
        await self.start_receiver()
        await self.post("ping", {})
        self.lose = {drafts.PULL}
        async with self.runtime():
            await self.ask()
            await self.decide()
            async with asyncio.timeout(10):
                while not self.db.execute(
                    "SELECT 1 FROM outbox WHERE kind='work.publish' AND tries=1"
                ).fetchone():
                    await asyncio.sleep(0.025)
            await self.client.close()
            await self.start_receiver()
            await self.wait_for_ci()
            self.assertEqual(
                self.writes_gh, [drafts.BRANCH, drafts.COMMIT, drafts.PULL]
            )
            self.assertFalse(self.db.execute("SELECT * FROM github_watches").fetchall())
            await self.post("check_run", self.run_event())
            await self.ready()

    async def test_never_overwrite_a_human_push_during_a_revision(self):
        async with self.runtime():
            await self.ask()
            await self.decide()
            await self.wait_for_ci()
            self.remote_git("commit", "--allow-empty", "-qm", "Human edit")
            self.head = self.remote_git("rev-parse", "HEAD")
            self.source += "\n# Revised documentation\n"
            await self.deliver(reply("Document the flag.", activity="revision"))
            await self.activity("thought")
            error, _, _ = await self.activity("error")
            self.assertIn("branch", error)
            self.assertEqual(self.head, self.remote_git("rev-parse", "HEAD"))
            self.assertEqual(
                self.writes_gh, [drafts.BRANCH, drafts.COMMIT, drafts.PULL]
            )
            self.assertEqual(self.issue["state"]["id"], "active")
