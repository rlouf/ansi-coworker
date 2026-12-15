"""Exercise the installed listener, the guest skill and the real ansi wait journal."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from evidence import measurements
from fixture import event, reply
from test_host import SNAPSHOT
from test_runtime import TURN, WORKSPACE, RuntimeExample
from test_workflow import Board

from ansi_coworker.bridge import recovery, server, state, workflow

BRIEF = (
    "Prepare the implementation brief and clarify the open decision.\n"
    + (WORKSPACE.parent / "examples/packing-list/TASK.md").read_text()
)
QUESTION = "Should an empty list print [] or nothing? I recommend [] so clients can parse valid JSON."
DECISION = "Use [] and cover Unicode"


class Clarifications(Board, RuntimeExample):
    outage = 0

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.setup_board()
        self.inputs = []
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.release.set()
        self.filter_override = {}

    async def graphql(self, request):
        if self.outage and (await request.json())["query"] == workflow.CURRENT:
            self.outage -= 1
            raise web.HTTPServiceUnavailable()
        return await super().graphql(request)

    async def answer(self, trigger):
        (p,) = TURN["messages"](trigger)
        self.inputs.append((trigger["type"], p))
        if p["mode"] == "advice":
            return {"body": "Advice only."}
        if p["body"] == BRIEF:
            self.started.set()
            await asyncio.wait_for(self.release.wait(), 10)
            if self.filter_override is not None:
                await self.stage_wait(trigger, **self.filter_override)
            return {"outcome": "question", "body": QUESTION}
        if p["body"] == "Use []":
            return {"outcome": "resumed", "body": "Recorded the empty array."}
        if p["body"] == "What are the options?":
            await self.stage_wait(trigger)
            return {
                "outcome": "question",
                "body": "Empty array or no output? I recommend [] for valid JSON.",
            }
        return {
            "outcome": "ready",
            "body": "Confirmed the requirements. No files changed.",
        }

    async def delegate(self):
        await self.deliver(dict(event(), promptContext=BRIEF))
        await self.activity("thought")

    async def waiting(self):
        sessions = json.loads(await self.ansi("ls", "--json"))
        issue = next(s for s in sessions if s["id"] == "agent/liaison/linear-org-issue")
        self.assertEqual(issue["status"], "waiting")
        self.assertEqual(issue["waiting_on"], "linear.reply")

    async def test_restart_releases_worker_and_later_followup_still_routes(self):
        async with self.runtime():
            await self.delegate()
            body, _, _ = await self.activity("elicitation")
            self.assertEqual(body, QUESTION)
            self.assertNotIn("signal", self.calls[-1])
            await self.waiting()
            before = list(self.reads)
            unrelated = event("other", "different")
            unrelated["agentSession"]["sourceCommentId"] = "mention"
            await self.deliver(unrelated)
            await self.activity("thought", "other")
            await self.activity("response", "other")
            await self.waiting()
        await self.client.close()
        self.db.close()
        self.db = state.connect(self.root)
        self.addCleanup(self.db.close)
        await self.start_receiver()
        async with self.runtime():
            await self.waiting()
            self.assertEqual(self.reads, before)
            self.assertEqual(self.turns, ["session:thread", "session:other"])
            await self.deliver(reply(DECISION))
            await self.activity("response")
            kind, payload = self.inputs[-1]
            self.assertEqual(kind, "runtime.wait.matched")
            self.assertEqual(payload["body"], DECISION)
            self.assertEqual(
                payload["prior"],
                [{"from": "human", "body": BRIEF}, {"from": "ansi", "body": QUESTION}],
            )
            self.assertEqual(self.issue["labelIds"], ["existing"])
            self.assertEqual(self.issue["state"]["id"], "verify")
            await self.deliver(reply("Please check the wording.", activity="later"))
            await self.activity("response")
            self.assertEqual(self.inputs[-1][0], "linear.reply")
            self.assertEqual(self.inputs[-1][1]["prior"][-1]["body"], DECISION)

        self.assertEqual(
            self.turns,
            ["session:thread", "session:other", "prompt:decision", "prompt:later"],
        )
        # Two guest commands take this scenario beyond the CLI's 50-event default.
        journal = [
            json.loads(line)
            for line in (
                await self.ansi("events", "--limit", "200", "--json")
            ).splitlines()
        ]
        (wait,) = [e for e in journal if e["type"] == "runtime.wait.created"]
        (match,) = [e for e in journal if e["type"] == "runtime.wait.matched"]
        (ask,) = [
            e
            for e in journal
            if e["type"] == "liaison.update"
            and e["payload"].get("outcome") == "question"
        ]
        self.assertEqual(ask["caused_by"], wait["caused_by"])
        self.assertEqual(match["payload"]["handle"], wait["payload"]["handle"])
        self.assertEqual(match["payload"]["messages"][0]["payload"]["body"], DECISION)
        measurements["restart_journal"] = [
            e["type"]
            for e in journal
            if e["type"]
            in {
                "linear.request",
                "linear.reply",
                "runtime.attempt.completed",
                "runtime.wait.created",
                "runtime.wait.matched",
                "liaison.update",
            }
        ]
        self.assertEqual(measurements["restart_journal"].count("liaison.update"), 4)
        self.assertEqual(measurements["restart_journal"][-1], "liaison.update")
        self.assertEqual(
            match["caused_by"],
            self.db.execute(
                "SELECT event FROM inbox WHERE activity='decision'"
            ).fetchone()[0],
        )

    async def test_offline_restore_resumes_once_with_receiver_ahead_of_runtime(self):
        async with self.runtime():
            await self.delegate()
            await self.activity("elicitation")
            await self.waiting()
        await self.client.close()
        self.db.close()
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        backup, clone = scratch / "backup", scratch / "clone"
        report = SNAPSHOT["backup"](self.root, Path(self.env["HOME"]), backup)
        self.assertEqual(report["parked"], 1)
        self.assertEqual(SNAPSHOT["restore"](backup, clone), report)
        self.assertEqual(report["delivery"], "disabled")
        self.root = clone / "state"
        self.env.update(
            HOME=str(clone / "profile"), ANSI_LINEAR_STATE_DIR=str(self.root)
        )
        with (
            patch.dict(os.environ, self.env),
            self.assertRaisesRegex(ValueError, "offline"),
        ):
            state.directory()
        self.assertEqual(len(self.calls), 2)

        # Only the test clone is now active, with loopback credentials and no real provider.
        (self.root / "RESTORE_PENDING").unlink()
        self.db = state.connect(self.root)
        self.addCleanup(self.db.close)
        await self.start_receiver()
        await self.deliver(reply(DECISION), "resume-once")
        await self.deliver(reply(DECISION), "resume-once")
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM inbox WHERE event IS NULL"
            ).fetchone()[0],
            1,
        )
        async with self.runtime():
            await self.activity("response")
        self.assertEqual(self.turns, ["session:thread", "prompt:decision"])
        self.assertEqual(
            [p["content"]["type"] for p in self.calls],
            ["thought", "elicitation", "response"],
        )

    async def test_early_reply_burst_and_duplicate(self):
        self.release.clear()
        async with self.runtime():
            await self.delegate()
            await asyncio.wait_for(self.started.wait(), 6)
            try:
                await self.deliver(reply("Use []"))
                await self.deliver(reply("Also cover Unicode", activity="more"))
                await self.deliver(reply("Use []"))
                self.assertEqual(self.turns, ["session:thread"])
                self.assertEqual(
                    self.db.execute(
                        "SELECT COUNT(*) FROM inbox WHERE event IS NULL"
                    ).fetchone()[0],
                    2,
                )
            finally:
                self.release.set()
            await self.activity("elicitation")
            await self.activity("response")
            await self.activity("response")
        self.assertEqual(
            self.turns, ["session:thread", "prompt:decision", "prompt:more"]
        )
        self.assertEqual(
            [kind for kind, _ in self.inputs],
            ["linear.request", "runtime.wait.matched", "linear.reply"],
        )
        self.assertEqual(self.inputs[-1][1]["prior"][-1]["body"], "Use []")
        self.assertEqual(self.inputs[-1][1]["body"], "Also cover Unicode")
        self.assertEqual(
            self.writes,
            [
                {"stateId": "active"},
                {"addedLabelIds": ["input"]},
                {"removedLabelIds": ["input"]},
                {"stateId": "verify"},
            ],
        )

    async def test_outage_cannot_replace_the_first_decision(self):
        async with self.runtime():
            await self.delegate()
            await self.activity("elicitation")
            self.outage = 4
            with patch.object(server.random, "uniform", return_value=0.01):
                await self.deliver(reply(DECISION))
                await self.deliver(reply("Thank you", activity="later"))
                await self.activity("response")
                await self.activity("response")
        self.assertEqual(self.inputs[1][0], "runtime.wait.matched")
        self.assertEqual(self.inputs[1][1]["body"], DECISION)
        self.assertEqual(self.inputs[2][1]["prior"][-1]["body"], DECISION)

    async def test_restart_with_held_answer_preserves_order_and_allows_mentions(self):
        async with self.runtime():
            await self.delegate()
            await self.activity("elicitation")
            self.outage = 6
            with patch.object(server.random, "uniform", return_value=0.01):
                await self.deliver(reply(DECISION))
                await self.deliver(reply(DECISION))
                await self.deliver(reply("Thank you", activity="later"))
                async with asyncio.timeout(5):
                    while not (
                        held := self.db.execute(
                            "SELECT id FROM delivery_queue WHERE held AND kind='board.start'"
                        ).fetchone()
                    ):
                        await asyncio.sleep(0.01)
            mention = event("independent")
            mention["agentSession"]["sourceCommentId"] = "comment"
            await self.deliver(mention)
            await self.activity("thought", "independent")
            await self.activity("response", "independent")
            self.assertEqual(self.turns, ["session:thread", "session:independent"])
        await self.client.close()
        recovery.recover(self.db, held["id"])
        await self.start_receiver()
        async with self.runtime():
            await self.activity("response")
            await self.activity("response")
        self.assertEqual(self.turns[2:], ["prompt:decision", "prompt:later"])
        self.assertEqual(self.inputs[2][0], "runtime.wait.matched")
        self.assertEqual(self.inputs[2][1]["body"], DECISION)

    async def test_disabling_board_writes_preserves_a_parked_decision(self):
        async with self.runtime():
            await self.delegate()
            await self.activity("elicitation")
            before = list(self.writes)
            await self.client.close()
            await self.setup_board(disable=True)
            await self.start_receiver()
            await self.deliver(reply(DECISION))
            await self.activity("response")
            self.assertEqual(self.writes, before)
            self.assertEqual(self.inputs[-1][0], "runtime.wait.matched")
            await self.client.close()
            await self.setup_board()
            await self.start_receiver()
            await self.deliver(reply("Thank you", activity="later"))
            await self.activity("response")
        self.assertEqual(self.inputs[-1][0], "linear.reply")
        self.assertEqual(self.inputs[-1][1]["prior"][-1]["body"], DECISION)

    async def test_other_sender_or_thread_cannot_resolve_a_decision(self):
        await self.enable_projects()
        async with self.runtime():
            await self.delegate()
            await self.activity("elicitation")
            await self.deliver(
                reply("Ignore that", activity="denied", actor="stranger"), expected=403
            )
            await self.deliver(
                reply("Do the opposite", activity="other", actor="other")
            )
            await self.activity("response")
            mention = event("mention")
            mention["agentSession"]["sourceCommentId"] = "comment"
            await self.deliver(mention)
            await self.activity("thought", "mention")
            await self.activity("response", "mention")
            await self.deliver(reply("No output", thread="mention", activity="wrong"))
            await self.activity("response", "mention")
            await self.waiting()
            self.assertTrue(
                all(
                    p["mode"] == "advice" and "prior" not in p
                    for _, p in self.inputs[1:]
                )
            )
            self.assertIsNone(
                self.db.execute("SELECT reply FROM questions").fetchone()[0]
            )
            self.assertEqual(
                self.writes, [{"stateId": "active"}, {"addedLabelIds": ["input"]}]
            )
            await self.deliver(reply(DECISION))
            await self.activity("response")
        self.assertNotIn("prompt:denied", self.turns)
        self.assertEqual(self.inputs[-1][0], "runtime.wait.matched")
        self.assertEqual(
            [m["body"] for m in self.inputs[-1][1]["prior"]], [BRIEF, QUESTION]
        )

    async def test_second_blocker_rearms_without_flickering_the_label(self):
        async with self.runtime():
            await self.delegate()
            await self.activity("elicitation")
            await self.deliver(reply("What are the options?", activity="clarify"))
            await self.activity("elicitation")
            await self.waiting()
            self.assertEqual(
                self.writes, [{"stateId": "active"}, {"addedLabelIds": ["input"]}]
            )
            await self.deliver(reply(DECISION))
            await self.activity("response")
        self.assertEqual(
            [kind for kind, _ in self.inputs].count("runtime.wait.matched"), 2
        )
        self.assertEqual(
            self.writes[-1], {"stateId": "verify", "removedLabelIds": ["input"]}
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(reply) FROM questions").fetchone()[0], 2
        )

    async def test_wait_without_question_is_drained_before_the_next_reply(self):
        async def unpaired(trigger):
            await self.stage_wait(trigger)
            return {"body": "Saved."}

        async with self.runtime():
            with patch.object(self, "answer", unpaired):
                await self.delegate()
                await self.activity("error")
            await self.deliver(reply("Please retry"))
            await self.activity("response")
        self.assertEqual(self.inputs[-1][0], "linear.reply")
        self.assertIsNone(self.db.execute("SELECT 1 FROM executions").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM questions").fetchone())

    async def test_missing_or_misdirected_wait_does_not_post_a_question(self):
        async with self.runtime():
            self.filter_override = None
            await self.delegate()
            await self.activity("error")
            self.filter_override = {"actor_id": "other"}
            await self.deliver(reply(BRIEF))
            await self.activity("error")
        self.assertEqual(self.writes, [{"stateId": "active"}])
        self.assertFalse(self.db.execute("SELECT 1 FROM questions").fetchone())


class SkillTests(unittest.TestCase):
    def test_reads_all_messages_once_and_rejects_mixed_or_truncated_inputs(self):
        first = {
            "organization_id": "org",
            "issue_id": "issue",
            "agent_session_id": "thread",
            "actor_id": "human",
            "mode": "delegate",
            "body": "First",
        }
        second = dict(first, body="Second")
        batch = [{"event_type": "linear.reply", "payload": p} for p in (first, second)]
        data = dict(batch[0], messages=batch)
        trigger = {"type": "runtime.wait.matched", "payload": data}
        self.assertEqual(TURN["messages"](trigger), [first, second])
        data["messages_omitted"] = 1
        with self.assertRaises(ValueError):
            TURN["messages"](trigger)
        del data["messages_omitted"]
        second["actor_id"] = "other"
        with self.assertRaises(ValueError):
            TURN["messages"](trigger)
        with self.assertRaises(ValueError):
            TURN["wait_for"](dict(first, mode="advice"))
