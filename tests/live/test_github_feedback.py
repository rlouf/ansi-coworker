"""Signed GitHub feedback, explicit watches and a real ansi wakeup."""

import asyncio
import hmac
import json
import os
import secrets
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

from aiohttp import web
from aiohttp.test_utils import TestServer
from fixture import Example, event, reply
from test_runtime import RuntimeExample

from ansi_coworker.bridge import github, health, linear_policy, read_policy

COMMENT = "issue_comment"
INLINE = "pull_request_review_comment"
REVIEW = "pull_request_review"


def feedback(kind=COMMENT, number=42, uid=71, item_id=913):
    author = {"type": "User", "login": "dev", "id": uid}
    record = {"id": item_id, "body": "Please cover the empty list.", "user": author}
    stamp = datetime.now(UTC).isoformat()
    payload = {
        "action": "created",
        "repository": {"full_name": "sample/repo"},
        "sender": dict(author),
    }
    if kind == REVIEW:
        record.update(submitted_at=stamp, state="approved", body=None)
        payload.update(action="submitted", review=record)
    else:
        record["created_at"] = stamp
        payload["comment"] = record
    if kind == COMMENT:
        payload["issue"] = {"number": number, "pull_request": {"url": "ignored"}}
    else:
        payload["pull_request"] = {"number": number}
    if kind == INLINE:
        record.update(path="packlist.py", line=3)
    return payload


class GitHubDeliveries:
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.client.close()
        self.owner = 71
        self.owner_lookups = 0

        async def user(request):
            self.owner_lookups += 1
            self.assertEqual(request.headers["Authorization"], "Bearer connected-user")
            if self.owner is None:
                raise web.HTTPUnauthorized()
            return web.json_response({"id": self.owner, "login": "dev", "type": "User"})

        app = web.Application()
        app.router.add_get("/user", user)
        api = TestServer(app)
        await api.start_server()
        self.addAsyncCleanup(api.close)
        self.enterContext(patch.object(github, "USER_URL", str(api.make_url("/user"))))
        self.enterContext(
            patch.dict(os.environ, GITHUB_PERSONAL_ACCESS_TOKEN="connected-user")
        )
        self.config = replace(
            self.config, github=github.GitHub("sample/repo", secrets.token_hex())
        )
        await self.start_receiver()
        self.assertEqual(self.owner_lookups, 1)

    async def post(
        self, kind=COMMENT, data=None, delivery=None, *, status=200, tamper=False
    ):
        raw = json.dumps(feedback(kind) if data is None else data).encode()
        digest = hmac.digest(self.config.github.signing.encode(), raw, "sha256").hex()
        result = await self.client.post(
            "/webhooks/github",
            data=raw + b" " if tamper else raw,
            headers={
                "X-Hub-Signature-256": "sha256=" + digest,
                "X-GitHub-Event": kind,
                "X-GitHub-Delivery": delivery or str(uuid4()),
            },
        )
        self.assertEqual(result.status, status)

    async def watch(self):
        await self.deliver(event())
        await self.activity("thought")
        await self.deliver(reply("watch PR #42", activity="watch"))
        text, _, _ = await self.activity("response")
        self.assertIn("Watching [sample/repo#42]", text)

    def queued(self):
        return self.db.execute(
            "SELECT * FROM work_items WHERE mode='github' AND stopped=0"
        ).fetchall()


class FeedbackTest(GitHubDeliveries, Example):
    async def test_app_matches_both_installation_and_qualified_watch(self):
        await self.client.close()
        self.config = replace(
            self.config,
            github=github.GitHub(
                "sample/*", secrets.token_hex(), 71, installation="817"
            ),
        )
        await self.start_receiver()
        for thread, repo in (("first", "repo"), ("second", "other")):
            await self.deliver(event(thread))
            await self.activity("thought", thread)
            await self.deliver(
                reply(f"watch PR sample/{repo}#42", activity=thread, thread=thread)
            )
            self.assertIn("Watching", (await self.activity("response", thread))[0])
        await self.post(data=dict(feedback(), installation={"id": 818}))
        await self.post(data=dict(feedback(uid=77), installation={"id": 817}))
        self.assertFalse(self.queued())
        for repo in ("repo", "other"):
            data = feedback()
            data["installation"] = {"id": 817}
            data["repository"]["full_name"] = "sample/" + repo
            await self.post(data=data)
        self.assertEqual(
            {(r["thread"], r["watched_repo"]) for r in self.queued()},
            {("first", "sample/repo"), ("second", "sample/other")},
        )

    async def test_no_verified_owner_blocks_github_but_keeps_linear_online(self):
        await self.client.close()
        self.owner = None
        await self.start_receiver()
        await self.post(status=503)
        await self.deliver(event())
        await self.activity("thought")
        await self.deliver(reply("watch PR #42"))
        self.assertIn("verify", (await self.activity("response"))[0])
        self.assertFalse(self.queued())

    async def test_only_the_token_owner_wakes_all_three_event_types(self):
        await self.watch()
        for kind in (COMMENT, INLINE, REVIEW):
            # Neither a matching login nor ownership of the repository is enough.
            other = feedback(kind, uid=72)
            other["repository"]["owner"] = other["sender"]
            await self.post(kind, other)
        self.assertFalse(self.queued())
        for kind in (COMMENT, INLINE, REVIEW):
            data = feedback(kind)
            if kind == INLINE:
                data["comment"].update(
                    commit_id="a" * 40, side="RIGHT", diff_hunk="+private"
                )
            data["sender"]["login"] = "renamed"
            data["review" if kind == REVIEW else "comment"]["user"]["login"] = "renamed"
            await self.post(kind, data)
        self.assertEqual(len(self.queued()), 3)
        for row in self.queued():
            self.assertTrue(
                {"can_revise", "reviewed_sha", "side", "diff_hunk"}.isdisjoint(
                    json.loads(row["feedback"])
                )
            )
        self.assertEqual(self.owner_lookups, 1)

    async def test_only_a_signed_followup_can_watch(self):
        await self.deliver(dict(event(), promptContext="watch PR #42"))
        await self.activity("thought")
        await self.deliver(reply("watch PR #42", actor="stranger"), expected=403)
        await self.deliver(reply("watch PR #42"), tamper=True, expected=401)
        await self.deliver(reply("Someone said watch PR #42"))
        await self.post()
        self.assertFalse(self.db.execute("SELECT 1 FROM github_watches").fetchone())
        self.assertFalse(self.queued())

    async def test_signed_human_pr_events_only(self):
        await self.post("ping", {})
        await self.post()  # No watch yet.
        self.assertFalse(self.queued())
        await self.watch()
        await self.post(tamper=True, status=401)
        await self.post(data={"action": "created"}, status=400)
        await self.post(data=feedback(number=9))
        await self.post(data=feedback(uid=72))
        await self.post(data=dict(feedback(), action="edited"))
        await self.post(data=dict(feedback(), issue={"number": 42}))
        await self.post(data=dict(feedback(), repository={"full_name": "other/repo"}))
        await self.post(data=dict(feedback(), sender={"type": "User", "id": 72}))
        for kind in (COMMENT, INLINE, REVIEW):
            bot = feedback(kind)
            bot["sender"]["type"] = "Bot"
            bot["review" if kind == REVIEW else "comment"]["user"]["type"] = "Bot"
            await self.post(kind, bot)
        old = feedback()
        old["comment"]["created_at"] = "2020-01-01T10:00:00Z"
        await self.post(data=old)
        await self.post(REVIEW, dict(feedback(REVIEW), action="dismissed"))
        self.assertFalse(self.queued())

    async def test_logical_replay_does_not_repeat_or_approve_a_project(self):
        await self.enable_projects()
        await self.watch()
        data = feedback()
        data["comment"]["body"] = "create project abcdef123456"
        data["comment"]["html_url"] = "https://not-github.example"
        await self.post(data=data, delivery="first")
        await self.post(data=data, delivery="first")
        await self.post(data=data, delivery="different")
        (row,) = self.queued()
        for delivery in ("github:first", "github:different"):
            (trace,) = health.trace(self.db, delivery)
            self.assertEqual(trace["request"], row["request"])
            self.assertNotIn(data["comment"]["body"], str(trace))
        self.assertEqual(row["actor"], "github:71")
        self.assertEqual(row["thread"], "thread")
        self.assertIn(
            "https://github.com/sample/repo/pull/42#issuecomment-913", row["feedback"]
        )
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM project_drafts WHERE request=?", (row["request"],)
            ).fetchone()
        )
        self.assertFalse(self.project_inputs)
        await self.post(data=feedback(item_id=1000), delivery="first")
        self.assertEqual(len(self.queued()), 1)

    async def test_no_rerouting_and_unwatch_is_final_for_old_feedback(self):
        await self.watch()
        await self.deliver(event("second"))
        await self.activity("thought", "second")
        await self.deliver(reply("watch PR #42", activity="other", thread="second"))
        ack, _, _ = await self.activity("response", "second")
        self.assertIn("already watches", ack)
        await self.post(INLINE)
        (row,) = self.queued()
        self.assertEqual(row["thread"], "thread")
        self.db.execute(
            "UPDATE inbox SET event='evt' WHERE request=?", (row["request"],)
        )
        caller = {
            "session_id": "agent/liaison/linear-org-issue",
            "root_session_id": "agent/liaison/linear-org-issue",
            "agent": "liaison",
        }
        current = read_policy.authorize(self.root, caller)
        self.assertFalse(linear_policy.allowed("get_issue", {"id": "issue"}, current))
        await self.deliver(reply("unwatch PR #42", activity="end"))
        await self.activity("response")
        with self.assertRaises(read_policy.Unavailable):
            read_policy.authorize(self.root, caller)
        await self.post(REVIEW)
        self.assertFalse(self.queued())
        await self.deliver(reply("watch PR #42", activity="new", thread="second"))
        await self.activity("response", "second")
        await self.post(INLINE)
        self.assertFalse(self.queued())
        await self.post(INLINE, feedback(INLINE, item_id=999))
        self.assertEqual([r["thread"] for r in self.queued()], ["second"])

    async def test_reconfiguration_retires_queued_feedback(self):
        await self.watch()
        data = feedback(REVIEW)
        data["review"].update(state="changes_requested", body="Please revise.")
        await self.post(REVIEW, data)
        self.assertEqual(
            json.loads(self.queued()[0]["feedback"])["review_state"],
            "changes_requested",
        )
        await self.client.close()
        self.owner = 72
        await self.start_receiver()
        self.assertFalse(self.queued())
        await self.post(data=feedback(uid=72))
        self.assertEqual(len(self.queued()), 1)
        await self.client.close()
        self.config = replace(self.config, github=None)
        await self.start_receiver()
        self.assertFalse(self.queued())
        self.assertFalse(self.db.execute("SELECT 1 FROM github_watches").fetchone())

    async def test_closed_thread_stops_feedback(self):
        await self.watch()
        await self.post()
        await self.deliver(
            {
                "type": "Issue",
                "organizationId": "org",
                "action": "update",
                "webhookTimestamp": int(datetime.now().timestamp() * 1000),
                "data": {"id": "issue", "teamId": "team", "completedAt": "now"},
            }
        )
        await self.post(REVIEW)
        self.assertFalse(self.queued())
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM github_feedback").fetchone()[0], 1
        )

    async def test_disabled_by_default_and_incomplete_settings_fail_closed(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(github.GitHub.load())
            os.environ["GITHUB_WEBHOOK_SECRET"] = "test"
            with self.assertRaises(ValueError):
                github.GitHub.load()
            os.environ["ANSI_LINEAR_GITHUB_REPO"] = "sample/repo"
            self.assertEqual(github.GitHub.load().repo, "sample/repo")
        await self.client.close()
        self.config = replace(self.config, github=None)
        await self.start_receiver()
        self.assertEqual((await self.client.post("/webhooks/github")).status, 404)
        await self.deliver(event())
        await self.activity("thought")
        await self.deliver(reply("watch PR #42"))
        self.assertIn("disabled", (await self.activity("response"))[0])


class FeedbackRuntimeTest(GitHubDeliveries, RuntimeExample):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.feedback = []
        self.pending = asyncio.Event()
        self.release = asyncio.Event()

    async def answer(self, trigger):
        payload = trigger["payload"]
        if payload["mode"] != "github":
            return await super().answer(trigger)
        self.assertEqual(trigger["type"], "github.feedback")
        self.assertEqual(payload["agent_session_id"], "thread")
        self.assertEqual(payload["github_repo"], "sample/repo")
        self.assertEqual(payload["issue_id"], "issue")
        self.assertFalse(payload["can_propose_project"])
        self.feedback.append(payload)
        if payload["body"] == "pause":
            self.pending.set()
            await asyncio.wait_for(self.release.wait(), 20)
        return {
            "body": f"{payload['author']} on PR #{payload['pull_number']} {payload['url']}"
        }

    async def test_awake_and_offline_delivery_share_the_linear_thread(self):
        await self.watch()
        async with self.runtime():
            await self.activity("response")  # Original question.
            await self.post()
            self.assertIn("#issuecomment-913", (await self.activity("response"))[0])
        await self.post(INLINE)
        await self.post(REVIEW)
        await self.post(REVIEW)
        async with self.runtime():
            self.assertIn("#discussion_r913", (await self.activity("response"))[0])
            self.assertIn(
                "#pullrequestreview-913", (await self.activity("response"))[0]
            )
        self.assertEqual([p["kind"] for p in self.feedback], [COMMENT, INLINE, REVIEW])
        self.assertEqual(
            (self.feedback[1]["path"], self.feedback[1]["line"]), ("packlist.py", 3)
        )
        self.assertEqual(self.feedback[2]["review_state"], "approved")
        self.assertEqual(self.feedback[2]["body"], "")
        self.assertEqual(len(self.turns), 4)
        self.assertFalse(self.received.qsize())

    async def test_unwatch_stops_inflight_feedback_and_allows_linear_reply(self):
        await self.watch()
        async with self.runtime():
            await self.activity("response")
            data = feedback()
            data["comment"]["body"] = "pause"
            await self.post(data=data)
            try:
                await asyncio.wait_for(self.pending.wait(), 8)
                await self.deliver(reply("unwatch PR #42", activity="stop"))
                self.assertIn(
                    "no longer watching", (await self.activity("response"))[0]
                )
                await self.deliver(event(prompt="follow-up"))
                self.assertIn("newline", (await self.activity("response"))[0])
            finally:
                self.release.set()
        self.assertFalse(self.queued())
        self.assertFalse(self.received.qsize())
