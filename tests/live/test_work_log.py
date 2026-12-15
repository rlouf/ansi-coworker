"""Signed Linear checkpoints through the installed listener and a loopback API."""

import asyncio
from uuid import UUID

from aiohttp import web
from fixture import Example, event, reply
from test_clarification import BRIEF, DECISION, QUESTION
from test_runtime import TURN, RuntimeExample
from test_stop import stop
from test_workflow import Board

from ansi_coworker.bridge import checkpoints, state, workflow

THREAD = "https://linear.app/example/issue/EX-1/packing#comment-thread"
CHILD = "Cover JSON output independently"
PLAN = {
    "plan": "Keep text output unchanged. Add optional JSON export.",
    "decisions": "Empty JSON results still need a decision.",
    "evidence": "Read TASK.md and the existing text tests.",
    "next": "Agree on empty output.",
}
AGREED = dict(
    PLAN,
    decisions="Empty JSON results use []. Preserve Unicode.",
    next="Check test coverage.",
)
REVIEW = dict(
    AGREED,
    evidence="test_preserves_unicode covers text. JSON tests remain to be written.",
    next="Review the regression cases.",
)
BRIEF_EDIT = "# Human brief\n\n- [x] Keep **text**  \n- [ ] See [scope](<https://example.org/a>)\n\n~~~\n  []\n~~~\n"


class LogBoard(Board):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.issue["description"] = "Original brief"
        self.session["comment"] = {"user": {"id": "app"}, "url": THREAD}
        self.session["url"] = "https://linear.app/example/agent-session/one"
        self.edits, self.creations, self.children = [], [], {}
        self.log_reads = 0
        self.drop_edit = self.drop_create = self.stop_on_read = False
        self.overwrite_after_edit = None

    async def graphql(self, request):
        body = await request.json()
        query, args = body["query"], body["variables"]
        if query == workflow.CURRENT and args.get("log"):
            self.log_reads += 1
            children = [
                self.children[k] for k in args["children"] if k in self.children
            ]
            issue = dict(
                self.issue,
                children={"nodes": children, "pageInfo": {"hasNextPage": False}},
            )
            response = {
                "agentSession": dict(self.session, id=args["thread"], issue=issue)
            }
            if self.stop_on_read:
                await self.deliver(stop())
        elif query == checkpoints.EDIT:
            self.assertEqual(args["id"], "issue")
            self.assertEqual(set(args["input"]), {"description"})
            text = args["input"]["description"]
            self.issue["description"] = text
            self.edits.append(text)
            if self.drop_edit:
                self.drop_edit = False
                if self.overwrite_after_edit:
                    self.issue["description"] = self.overwrite_after_edit
                raise web.HTTPServiceUnavailable()
            response = {
                "issueUpdate": {
                    "success": True,
                    "issue": {"id": "issue", "description": text},
                }
            }
        elif query == checkpoints.CREATE:
            item = args["input"]
            self.creations.append(item)
            uid = item["id"]
            self.assertEqual(UUID(uid).version, 4)
            self.assertNotIn(uid, self.children)
            self.children[uid] = {
                "id": uid,
                "team": {"id": "team"},
                "state": {"name": "Todo"},
                "identifier": "EX-2",
                "url": "https://linear.app/example/issue/EX-2/export",
            }
            if self.drop_create:
                self.drop_create = False
                raise web.HTTPServiceUnavailable()
            response = {
                "issueCreate": {
                    "success": True,
                    "issue": {
                        "id": uid,
                        "team": {"id": "team"},
                        "parent": {"id": item["parentId"]},
                    },
                }
            }
        else:
            return await super().graphql(request)
        self.assertEqual(
            request.headers["Authorization"], "Bearer " + self.tokens[-1][0]
        )
        return web.json_response({"data": response})


class Configuration(LogBoard, Example):
    async def test_creation_requires_an_explicit_policy_and_disable_clears_it(self):
        with self.assertRaises(ValueError):
            await self.setup_board(create_subissues=True)
        preview = await self.setup_board(work_log=True, apply=False)
        self.assertIn("propose only", preview)
        self.assertIsNone(checkpoints.settings(self.db))
        await self.setup_board(work_log=True, create_subissues=True)
        self.assertEqual(checkpoints.settings(self.db)[0], 1)
        await self.setup_board(work_log=True)
        self.assertEqual(checkpoints.settings(self.db)[0], 0)
        await self.setup_board(disable=True)
        self.assertIsNone(checkpoints.settings(self.db))


class Milestones(LogBoard, RuntimeExample):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.setup_board(work_log=True)
        self.log = dict(PLAN, subissues=[CHILD])
        self.inputs = []

    async def answer(self, trigger):
        (payload,) = TURN["messages"](trigger)
        self.inputs.append(payload)
        if payload["body"] == BRIEF:
            await self.stage_wait(trigger)
            return {"body": QUESTION, "outcome": "question", "work_log": self.log}
        if payload["body"] == DECISION:
            # Simulate a change in Linear while the worker is preparing an answer.
            self.issue["description"] = (
                self.issue["description"].replace("Original brief", BRIEF_EDIT)
                + "\n\n---\n\nHuman footer  \n"
            )
            return {
                "body": "Recorded the decision.",
                "outcome": "resumed",
                "work_log": AGREED,
            }
        return {"body": "Ready for review.", "outcome": "ready", "work_log": self.log}

    async def start(self, question=False, mention=False):
        data = event()
        if question:
            data["promptContext"] = BRIEF
        if mention:
            data["agentSession"]["sourceCommentId"] = "mention"
        await self.deliver(data)
        await self.activity("thought")
        return (await self.activity("elicitation" if question else "response"))[0]

    async def test_progress_without_outcome_replies_without_moving_to_review(self):
        async def progress(trigger):
            self.assertEqual(trigger["payload"]["mode"], "delegate")
            return {"body": "Tests are running.", "work_log": PLAN}

        self.answer = progress
        async with self.runtime():
            await self.deliver(event())
            await self.activity("thought")
            body, _, _ = await self.activity("response")
        self.assertIn("Tests are running.", body)
        self.assertIn(PLAN["evidence"], self.issue["description"])
        self.assertEqual(self.issue["state"]["id"], "active")
        self.assertEqual(len(self.edits), 1)
        self.assertFalse(self.creations)

    async def test_plan_decision_evidence_survive_restart_and_outside_edits(self):
        self.log = PLAN
        async with self.runtime():
            self.assertEqual(await self.start(question=True), QUESTION)
        self.assertIn(PLAN["next"], self.edits[0])
        await self.client.close()
        self.db.close()
        self.db = state.connect(self.root)
        self.addCleanup(self.db.close)
        await self.start_receiver()
        async with self.runtime():
            await self.deliver(reply(DECISION))
            self.assertEqual(
                (await self.activity("response"))[0], "Recorded the decision."
            )
            self.assertEqual(self.inputs[-1]["previous_work_log"], PLAN)
            self.assertIn(AGREED["decisions"], self.edits[1])
            self.log = REVIEW
            milestone = reply("Check the regression cases", activity="tests")
            await self.deliver(milestone)
            await self.deliver(milestone)
            await self.activity("response")
            self.assertEqual(self.inputs[-1]["previous_work_log"], AGREED)
        self.assertEqual(len(self.edits), 3)
        for text in self.edits:
            self.assertEqual(text.count("## Work log"), 1)
            self.assertIn(THREAD, text)
        final = self.edits[-1]
        self.assertTrue(final.startswith(BRIEF_EDIT + "\n\n## Work log"))
        self.assertTrue(final.endswith("\n\n---\n\nHuman footer  \n"))
        for value in REVIEW.values():
            self.assertIn(value, final)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(
            self.turns, ["session:thread", "prompt:decision", "prompt:tests"]
        )
        self.assertEqual(self.writes.count({"addedLabelIds": ["input"]}), 1)

    async def test_inside_edit_preserves_the_human_version_and_uses_one_reply(self):
        async with self.runtime():
            await self.start()
            edited = self.edits[0].replace(PLAN["plan"], "Human replacement")
            self.issue["description"] = edited
            self.log = REVIEW
            prompt = reply("Next checkpoint")
            await self.deliver(prompt)
            await self.deliver(prompt)
            text = (await self.activity("response"))[0]
            self.assertIn("Ready for review.", text)
            self.assertIn("couldn’t safely update", text)
            self.assertIn(REVIEW["next"], text)
        self.assertEqual(self.issue["description"], edited)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(len(self.edits), 1)

    async def test_lost_edit_then_human_replacement_cannot_be_retried(self):
        self.drop_edit = True
        self.overwrite_after_edit = BRIEF_EDIT
        async with self.runtime():
            text = await self.start()
        self.assertIn("couldn’t safely update", text)
        self.assertIn(THREAD, text)
        self.assertEqual(len(self.edits), 1)
        self.assertEqual(self.issue["description"], BRIEF_EDIT)
        self.assertEqual(len(self.calls), 2)

    async def test_foreign_log_keeps_the_question_and_suppresses_child_creation(self):
        await self.setup_board(work_log=True, create_subissues=True)
        self.issue["description"] = BRIEF_EDIT + "\n## Work log\n\nOwned by a human"
        async with self.runtime():
            question = await self.start(question=True)
            self.assertTrue(question.startswith(QUESTION))
            self.assertIn("couldn’t safely update", question)
            self.assertIn(CHILD, question)
            await self.deliver(reply(DECISION))
            await self.activity("response")
        self.assertFalse(self.edits or self.creations)
        self.assertEqual(self.turns, ["session:thread", "prompt:decision"])
        self.assertEqual(len(self.calls), 3)

    async def test_policy_change_cannot_promote_a_saved_proposal(self):
        # Stop just the receiver once the work has been admitted.
        original_answer = self.answer

        async def offline(trigger):
            await self.client.close()
            return await original_answer(trigger)

        self.answer = offline
        async with self.runtime():
            await self.deliver(event())
            await self.activity("thought")
            async with asyncio.timeout(7):
                while not self.db.execute(
                    "SELECT id FROM outbox WHERE kind='work_log'"
                ).fetchone():
                    await asyncio.sleep(0.02)
            await self.setup_board(work_log=True, create_subissues=True)
            await self.start_receiver()
            await self.activity("response")
        self.assertFalse(self.creations)
        self.assertIn("Proposed — " + CHILD, self.edits[0])

    async def test_normal_create_rechecks_the_parent_and_uses_session_link(self):
        await self.setup_board(work_log=True, create_subissues=True)
        self.session["comment"] = None
        async with self.runtime():
            await self.start()
        self.assertEqual(self.log_reads, 2)
        self.assertEqual(len(self.creations), 1)
        self.assertIn(self.session["url"], self.edits[0])
        self.assertIn("EX-2", self.edits[0])

    async def test_default_proposes_and_repeated_snapshot_skips_description_write(self):
        async with self.runtime():
            self.assertEqual(await self.start(), "Ready for review.")
            await self.deliver(reply("Same evidence"))
            await self.activity("response")
        self.assertEqual(len(self.edits), 1)
        self.assertIn("Proposed — " + CHILD, self.edits[0])
        self.assertFalse(self.creations)

    async def test_existing_board_mapping_keeps_description_writes_off(self):
        await self.setup_board()
        async with self.runtime():
            self.assertIn(CHILD, await self.start())
        self.assertFalse(self.edits or self.creations or self.log_reads)

    async def test_mention_cannot_write_even_with_a_structured_result(self):
        await self.setup_board(work_log=True, create_subissues=True)
        async with self.runtime():
            self.assertEqual(await self.start(mention=True), "Ready for review.")
        self.assertFalse(self.edits or self.creations or self.writes or self.log_reads)

    async def test_stop_during_final_read_blocks_all_milestone_effects(self):
        await self.setup_board(work_log=True, create_subissues=True)
        self.stop_on_read = True
        async with self.runtime():
            self.assertIn("stopped", await self.start())
        self.assertEqual(self.writes, [{"stateId": "active"}])
        self.assertFalse(self.edits or self.creations)
        self.assertEqual(len(self.calls), 2)

    async def test_recover_lost_create_and_edit_then_mirror_child_state_without_a_turn(
        self,
    ):
        await self.setup_board(work_log=True, create_subissues=True)
        self.drop_edit = self.drop_create = True
        self.log["subissues"].append(CHILD.upper())
        async with self.runtime():
            self.assertEqual(await self.start(), "Ready for review.")
            await self.deliver(event())
            self.assertEqual(len(self.creations), 1)
            child = self.creations[0]["id"]
            self.assertEqual(
                self.creations[0],
                {
                    "id": child,
                    "teamId": "team",
                    "parentId": "issue",
                    "title": CHILD,
                    "description": f"[Parent discussion](<{THREAD}>)",
                    "useDefaultTemplate": False,
                },
            )
            self.assertEqual(len(self.edits), 1)
            self.assertIn(self.children[child]["url"], self.edits[0])
            self.assertIn("Todo", self.edits[0])
            self.issue["description"] += "\n\n- [x] Human note"
            self.children[child]["state"] = {"name": "Done"}
            update = dict(
                event(),
                type="Issue",
                action="update",
                updatedFrom={"stateId": "todo"},
                data={
                    "id": child,
                    "teamId": "team",
                    "parentId": "issue",
                    "updatedAt": "2026-03-01T10:01:00Z",
                    "stateId": "done",
                    "state": {"type": "completed", "name": "Done"},
                },
            )
            await self.deliver(update)
            await self.deliver(
                dict(
                    update,
                    webhookId="retry",
                    webhookTimestamp=event()["webhookTimestamp"],
                )
            )
            async with asyncio.timeout(5):
                while len(self.edits) < 2:
                    await asyncio.sleep(0.02)
            self.assertIn("Done", self.edits[1])
            self.assertTrue(self.edits[1].endswith("- [x] Human note"))
            self.assertEqual(self.turns, ["session:thread"])
            self.assertEqual(len(self.calls), 2)
            self.log["subissues"] = [CHILD]
            await self.deliver(reply("Update the handoff"))
            await self.activity("response")
        self.assertEqual(len(self.creations), 1)
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM inbox WHERE mode='log_refresh'"
            ).fetchone()[0],
            1,
        )
        self.assertFalse(self.db.execute("SELECT 1 FROM pending_writes").fetchone())
