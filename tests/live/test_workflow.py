"""Linear workflow fixtures. No API credentials, public endpoints or model required."""

import asyncio
import io
from contextlib import redirect_stdout
from types import SimpleNamespace

from aiohttp import web
from fixture import Example, event, reply
from test_runtime import TURN, RuntimeExample

from ansi_coworker.bridge import server, workflow

CREATED = "2026-03-01T10:00:00.000Z"
CHANGE = {
    "id": "handoff-1",
    "createdAt": CREATED,
    "actorId": "human",
    "fromDelegate": None,
    "toDelegate": {"id": "app"},
}


class Board:
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.states = [
            {"id": "verify", "type": "started", "name": "Ready to check"},
            {"id": "done", "type": "completed", "name": "Done"},
            {"id": "active", "type": "started", "name": "Building"},
        ]
        self.labels = [{"id": "input", "name": "Blocked", "isGroup": False}]
        self.issue = {
            "id": "issue",
            "team": {"id": "team"},
            "delegate": {"id": "app"},
            "state": {"id": "todo", "type": "unstarted"},
            "archivedAt": None,
            "completedAt": None,
            "canceledAt": None,
            "trashed": False,
            "history": {"nodes": [dict(CHANGE)], "pageInfo": {"hasNextPage": False}},
            "labelIds": ["existing"],
        }
        self.session = {
            "archivedAt": None,
            "dismissedAt": None,
            "createdAt": CREATED,
            "sourceComment": None,
            "sourceMetadata": None,
            "comment": None,
            "creator": {"id": "human", "app": False},
            "appUser": {"id": "app"},
        }
        self.reads, self.writes = [], []
        self.history_pages = {}
        self.after_read = None
        self.lose_response = False

    async def setup_board(self, **overrides):
        args = {
            "in_progress": "Building",
            "in_review": "Ready to check",
            "needs_input": "Blocked",
            "work_log": False,
            "create_subissues": False,
            "sample_project": None,
            "sample_repo": None,
            "sample_base": None,
            "draft_pr": False,
            "ci_check": None,
            "ci_app_id": None,
            "apply": True,
            "disable": False,
        }
        output = io.StringIO()
        with redirect_stdout(output):
            await server.configure_workflow(
                self.db, self.config, SimpleNamespace(**(args | overrides))
            )
        return output.getvalue()

    async def graphql(self, request):
        body = await request.json()
        query, args = body["query"], body["variables"]
        if query not in (workflow.TEAM, workflow.CURRENT, workflow.UPDATE):
            return await super().graphql(request)
        self.assertEqual(
            request.headers["Authorization"], "Bearer " + self.tokens[-1][0]
        )
        if query == workflow.TEAM:
            self.assertEqual(args["team"], "team")
            page = {"hasNextPage": False}
            data = {
                "team": {
                    "id": "team",
                    "states": {"nodes": self.states, "pageInfo": page},
                    "labels": {"nodes": self.labels, "pageInfo": page},
                }
            }
        elif query == workflow.CURRENT:
            self.reads.append(args["thread"])
            issue = self.issue
            if self.history_pages and (after := args.get("after")):
                issue = dict(issue, history=self.history_pages[after])
            data = {"agentSession": dict(self.session, id=args["thread"], issue=issue)}
            if self.after_read:
                await self.after_read()
        else:
            self.assertEqual(args["id"], "issue")
            changes = args["input"]
            self.writes.append(changes)
            self.assertLessEqual(
                changes.keys(), {"stateId", "addedLabelIds", "removedLabelIds"}
            )
            if "stateId" in changes:
                self.issue["state"] = next(
                    s for s in self.states if s["id"] == changes["stateId"]
                )
            self.issue["labelIds"].extend(changes.get("addedLabelIds", []))
            for label in changes.get("removedLabelIds", []):
                self.issue["labelIds"].remove(label)
            if self.lose_response:
                self.lose_response = False
                raise web.HTTPServiceUnavailable()
            data = {"issueUpdate": {"success": True, "issue": {"id": "issue"}}}
        return web.json_response({"data": data})


class MappingTests(Board, Example):
    async def test_preview_override_and_disable(self):
        output = await self.setup_board(apply=False)
        self.assertIn("Building (active)", output)
        self.assertIn("Ready to check (verify)", output)
        self.assertIn("Blocked (input)", output)
        self.assertIsNone(self.db.execute("SELECT * FROM workflow").fetchone())
        await self.setup_board(in_review="verify", needs_input=None)
        self.assertEqual(
            tuple(self.db.execute("SELECT * FROM workflow").fetchone()),
            (1, "active", "verify", None),
        )
        await self.setup_board(disable=True)
        self.assertIsNone(self.db.execute("SELECT * FROM workflow").fetchone())
        self.assertFalse(self.writes)

    async def test_ambiguous_missing_and_closed_choices_leave_mapping_intact(self):
        await self.setup_board()
        self.states.append(dict(self.states[0], id="duplicate"))
        for options in (
            {},
            {"in_review": "unknown"},
            {"in_review": "done"},
            {"in_review": "active"},
            {"in_review": "verify", "needs_input": "unknown"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                await self.setup_board(**options)
        self.assertEqual(
            tuple(self.db.execute("SELECT * FROM workflow").fetchone()),
            (1, "active", "verify", "input"),
        )
        self.assertFalse(self.writes)
        await self.setup_board(in_review="verify")

    async def test_unrelated_issue_update_or_comment_never_start_work(self):
        await self.setup_board()
        await self.deliver(
            dict(
                event(),
                type="Issue",
                action="update",
                data={"teamId": "team", "id": "issue", "delegateId": "app"},
                updatedFrom={"stateId": "todo"},
            )
        )
        await self.deliver(dict(event(), type="Comment", action="create"))
        await self.deliver(reply("prompt from the app", actor="app"))
        self.assertIsNone(self.db.execute("SELECT 1 FROM inbox").fetchone())
        self.assertFalse(self.writes)

        # Linear supplies previousComments only for a mention in an existing thread.
        await self.deliver(dict(event(), previousComments=[]))
        await self.activity("thought")
        self.assertIsNone(self.db.execute("SELECT 1 FROM delegations").fetchone())


class WorkflowTests(Board, RuntimeExample):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.setup_board()
        self.modes = []
        self.outcome = "ready"
        self.on_answer = None

    async def answer(self, trigger):
        p = TURN["messages"](trigger)[0]
        self.modes.append((p["agent_session_id"], p["mode"]))
        if self.on_answer:
            self.on_answer()
        # Even a misleading "ready" from an advice turn cannot move the board.
        result = {"body": "Checked the sample."}
        if self.outcome:
            result["outcome"] = self.outcome
        if self.outcome == "question":
            await self.stage_wait(trigger)
        return result

    async def ask(self, thread="thread", kind="response", **session):
        data = event(thread)
        data["agentSession"].update(session)
        await self.deliver(data)
        await self.activity("thought", thread)
        await self.activity(kind, thread)

    async def test_question_revision_and_mention_with_restart(self):
        await self.deliver(event())
        await self.activity("thought")
        self.assertFalse(self.reads)
        self.assertFalse(self.writes)
        async with self.runtime():
            await self.activity("response")
            self.assertEqual(
                self.writes, [{"stateId": "active"}, {"stateId": "verify"}]
            )
            await self.ask("mention", sourceCommentId="comment")
            self.assertEqual(self.reads, ["thread"] * 3)
            await self.deliver(event())
        async with self.runtime():
            await self.deliver(reply("Please check Unicode as well."))
            await self.activity("response")
        self.assertEqual(
            self.modes,
            [("thread", "delegate"), ("mention", "advice"), ("thread", "delegate")],
        )
        self.assertEqual(
            self.writes, [{"stateId": "active"}, {"stateId": "verify"}] * 2
        )

    async def test_needs_input_and_independent_thread(self):
        self.outcome = "question"
        async with self.runtime():
            await self.ask(kind="elicitation")
            self.assertEqual(self.issue["labelIds"], ["existing", "input"])
            self.outcome = "ready"
            await self.ask("mention", comment={"userId": "human"})
            self.assertEqual(self.issue["labelIds"], ["existing", "input"])
            await self.deliver(reply("Please use the empty list."))
            await self.activity("response")
        self.assertEqual(
            self.writes,
            [
                {"stateId": "active"},
                {"addedLabelIds": ["input"]},
                {"stateId": "verify", "removedLabelIds": ["input"]},
            ],
        )
        self.assertEqual(self.issue["labelIds"], ["existing"])

    async def test_preserve_manual_label_and_retry_lost_response(self):
        self.issue["labelIds"].append("input")
        self.outcome = "question"
        self.lose_response = True
        async with self.runtime():
            await self.ask(kind="elicitation")
            self.outcome = "ready"
            await self.deliver(reply("Proceed"))
            await self.activity("response")
        self.assertEqual(self.writes, [{"stateId": "active"}, {"stateId": "verify"}])
        self.assertEqual(self.issue["labelIds"], ["existing", "input"])

    async def test_missing_evidence_and_terminal_states_are_advice(self):
        async with self.runtime():
            for kind in ("completed", "canceled", "duplicate", "triage"):
                self.issue["state"] = {"type": kind, "id": "closed"}
                await self.ask(kind)
            self.issue["state"] = {"type": "backlog", "id": "backlog"}
            self.session["sourceComment"] = {"id": "original"}
            await self.ask("on-delegated-issue")
            self.session["sourceComment"] = None
            self.issue["delegate"] = None
            await self.ask("unassigned")
            self.issue["delegate"] = {"id": "app"}
            for i, changes in enumerate(
                [
                    [],
                    [dict(CHANGE, actorId="other")],
                    [dict(CHANGE, createdAt="2026-02-01T10:00:00Z")],
                    [dict(CHANGE, createdAt="2026-03-01T10:00:01Z")],
                    [dict(CHANGE, id="handoff-2"), CHANGE],
                ]
            ):
                self.issue["history"]["nodes"] = changes
                await self.ask(f"ambiguous-{i}")
        self.assertTrue(all(mode == "advice" for _, mode in self.modes))
        self.assertFalse(self.writes)

    async def test_pinned_handoff_survives_unrelated_history_pages(self):
        def edit_issue():
            self.history_pages["older"] = self.issue["history"]
            self.issue["history"] = {
                "nodes": [
                    dict(
                        CHANGE,
                        id=str(i),
                        toDelegate=None,
                        createdAt="2026-03-01T11:00:00Z",
                    )
                    for i in range(50)
                ],
                "pageInfo": {"hasNextPage": True, "endCursor": "older"},
            }

        self.on_answer = edit_issue
        async with self.runtime():
            await self.ask()
        self.assertEqual(self.writes, [{"stateId": "active"}, {"stateId": "verify"}])
        self.assertEqual(self.reads, ["thread"] * 5)

    async def test_ambiguous_handoff_across_pages_stays_advice(self):
        self.issue["history"]["pageInfo"] = {"hasNextPage": True, "endCursor": "older"}
        self.history_pages["older"] = {
            "nodes": [dict(CHANGE, id="second")],
            "pageInfo": {"hasNextPage": False},
        }
        async with self.runtime():
            await self.ask()
        self.assertEqual(self.modes, [("thread", "advice")])
        self.assertFalse(self.writes)

    async def test_a_replacement_generation_cannot_publish_the_old_result(self):
        def replace_grant():
            self.issue["history"]["nodes"] = [dict(CHANGE, id="new-grant")]

        self.on_answer = replace_grant
        async with self.runtime():
            await self.deliver(event())
            await self.activity("thought")
            async with asyncio.timeout(5):
                while not self.db.execute("SELECT stopped FROM threads").fetchone()[0]:
                    await asyncio.sleep(0.01)
            await self.deliver(reply("Another question"))
            await self.ask("independent", sourceCommentId="comment")
        self.assertEqual(
            self.modes, [("thread", "delegate"), ("independent", "advice")]
        )
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.writes, [{"stateId": "active"}])

    async def test_stop_during_check_cannot_start_execution(self):
        checked = asyncio.Event()

        async def stop():
            self.db.execute("UPDATE threads SET stopped=1")
            checked.set()

        self.after_read = stop
        async with self.runtime():
            await self.deliver(event())
            await self.activity("thought")
            await asyncio.wait_for(checked.wait(), 5)
            async with asyncio.timeout(3):
                while not self.db.execute(
                    "SELECT remote FROM outbox WHERE kind='board.start'"
                ).fetchone()[0]:
                    await asyncio.sleep(0.01)
        self.assertFalse(self.writes)
        self.assertFalse(self.modes)

    async def test_unavailable_action_does_not_claim_review(self):
        self.outcome = None
        async with self.runtime():
            await self.ask()
        self.assertEqual(self.writes, [{"stateId": "active"}])

    async def test_one_history_entry_cannot_authorize_two_threads(self):
        self.outcome = None
        self.issue["state"] = {"type": "backlog", "id": "backlog"}
        async with self.runtime():
            await self.ask()
            self.outcome = "ready"
            await self.ask("second")
        self.assertEqual(self.modes, [("thread", "delegate"), ("second", "advice")])
        self.assertEqual(self.writes, [{"stateId": "active"}])

    async def test_only_the_delegating_human_can_request_a_revision(self):
        await self.enable_projects()
        async with self.runtime():
            await self.ask()
            await self.deliver(reply("Please revise", actor="other"))
            await self.activity("response")
        self.assertEqual(self.modes, [("thread", "delegate"), ("thread", "advice")])
        self.assertEqual(self.writes, [{"stateId": "active"}, {"stateId": "verify"}])

    async def remove_delegate(self):
        await self.deliver(
            dict(
                event(),
                type="Issue",
                action="update",
                data={"teamId": "team", "id": "issue", "delegateId": None},
                updatedFrom={"delegateId": "app"},
            )
        )

    async def test_removal_during_first_check_prevents_a_stale_grant(self):
        self.after_read = self.remove_delegate
        async with self.runtime():
            await self.ask()
        self.assertEqual(self.modes, [("thread", "advice")])
        self.assertFalse(self.writes)

    async def test_removing_delegation_stops_only_its_thread(self):
        async with self.runtime():
            await self.ask()
            await self.ask("independent", sourceCommentId="comment")
            await self.remove_delegate()
            await self.deliver(reply("Please revise", activity="old"))
            await self.deliver(reply("Another question", thread="independent"))
            await self.activity("response", "independent")
        self.assertEqual(
            self.modes,
            [
                ("thread", "delegate"),
                ("independent", "advice"),
                ("independent", "advice"),
            ],
        )
        self.assertEqual(self.writes, [{"stateId": "active"}, {"stateId": "verify"}])
