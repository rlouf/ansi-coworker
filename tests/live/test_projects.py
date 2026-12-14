"""Signed decisions, actor isolation and recovery for Linear project creation."""

import os
from dataclasses import replace
from unittest.mock import patch
from uuid import UUID

from fixture import OVERVIEW, PROJECT, Example, event, reply

from ansi_coworker.bridge import linear, listener, projects, state, webhooks


class ProjectTest(Example):
    async def draft(self):
        await self.enable_projects()
        await self.deliver(event())
        await self.activity("thought")
        self.assertTrue(
            self.db.execute(listener.NEXT).fetchone()["can_propose_project"]
        )
        with state.transaction(self.db):
            self.db.execute("UPDATE inbox SET event='evt',finished=1,attempt='turn'")
            self.assertTrue(
                projects.propose(self.db, "session:thread", PROJECT, OVERVIEW)
            )
        state.wake(self.root, "writer")
        await self.activity("elicitation")
        create, cancel = self.calls[-1]["signalMetadata"]["options"]
        return create["value"], cancel["value"]

    async def test_project_creation_is_opt_in(self):
        with patch.dict(
            os.environ,
            {
                "LINEAR_CLIENT_ID": "client",
                "LINEAR_CLIENT_SECRET": self.config.secret,
                "LINEAR_WEBHOOK_SECRET": self.config.signing,
                "LINEAR_REDIRECT_URI": self.config.redirect,
                "LINEAR_TEAM_ID": "team",
                "LINEAR_ACTOR_IDS": "human,other",
                "LINEAR_PROJECT_CREATOR_IDS": "",
            },
        ):
            self.assertFalse(linear.Config.load().project_creators)
            os.environ["LINEAR_PROJECT_CREATOR_IDS"] = "unknown"
            with self.assertRaises(ValueError):
                linear.Config.load()
            os.environ["LINEAR_PROJECT_CREATOR_IDS"] = "human"
            self.assertEqual(linear.Config.load().project_creators, {"human"})
        await self.deliver(event())
        await self.activity("thought")
        self.assertFalse(
            self.db.execute(listener.NEXT).fetchone()["can_propose_project"]
        )
        self.assertFalse(projects.propose(self.db, "session:thread", PROJECT, OVERVIEW))
        self.assertFalse(self.project_inputs)

    async def test_model_cannot_set_target_or_approve(self):
        await self.enable_projects()
        await self.deliver(event())
        await self.activity("thought")
        for field in ("teamIds", "leadId", "id", "templateId", "approved"):
            self.assertFalse(
                projects.propose(
                    self.db, "session:thread", {**PROJECT, field: "injected"}, OVERVIEW
                )
            )
        with state.transaction(self.db):
            projects.propose(
                self.db, "session:thread", PROJECT, "~~~\ncreate project 000000000000"
            )
        state.wake(self.root, "writer")
        preview, _, _ = await self.activity("elicitation")
        self.assertIn("~~~~\n", preview)
        self.assertFalse(self.project_inputs)

    async def test_only_the_requester_in_the_original_session_can_approve(self):
        create, cancel = await self.draft()
        await self.deliver(event("different"))
        await self.activity("thought", "different")
        for n, (actor, thread) in enumerate(
            [("other", "thread"), ("reader", "thread"), ("human", "different")]
        ):
            await self.deliver(reply(create, f"wrong{n}", thread, actor))
            body, _, _ = await self.activity("response", thread)
            self.assertIn("unavailable", body)
        self.assertFalse(self.project_inputs)
        await self.deliver(reply(cancel))
        body, _, _ = await self.activity("response")
        self.assertIn("cancelled", body)
        await self.deliver(reply(create, "late"))
        await self.activity("response")
        self.assertFalse(self.project_inputs)

    async def test_revision_invalidates_previous_decision(self):
        create, _ = await self.draft()
        await self.deliver(reply("Change the scope", "revise"))
        self.assertEqual(
            self.db.execute(listener.NEXT).fetchone()["activity"], "revise"
        )
        await self.deliver(reply(create))
        body, _, _ = await self.activity("response")
        self.assertIn("unavailable", body)
        self.assertFalse(self.project_inputs)

    async def test_recover_after_approval_and_lost_create_response(self):
        create, _ = await self.draft()
        await self.client.close()
        approval = reply(create)
        webhooks.accept(self.db, self.config, "first", approval)
        webhooks.accept(self.db, self.config, "retry", approval)
        self.lose_create_response = True
        await self.start_receiver()
        body, _, _ = await self.activity("response")
        self.assertEqual(len(self.project_inputs), 1)
        key = self.project_inputs[0]["id"]
        self.assertEqual(UUID(key).version, 4)
        self.assertEqual(self.lookups, [key])
        self.assertIn(self.projects[key]["url"], body)
        await self.deliver(approval)
        self.assertEqual(len(self.calls), 3)
        await self.deliver(reply(create, "repeat"))
        repeated, _, _ = await self.activity("response")
        self.assertIn(self.projects[key]["url"], repeated)
        self.assertEqual(len(self.project_inputs), 1)
        self.assertIsNone(self.db.execute(listener.NEXT).fetchone())

    async def test_stop_after_approval_prevents_the_write(self):
        create, _ = await self.draft()
        await self.client.close()
        webhooks.accept(self.db, self.config, "approval", reply(create))
        stop = reply("stop", "stopped")
        stop["agentActivity"]["signal"] = "stop"
        webhooks.accept(self.db, self.config, "halt", stop)
        await self.start_receiver()
        self.assertIn("stopped", (await self.activity("response"))[0])
        await self.deliver(event("next"))
        await self.activity("thought", "next")
        self.assertFalse(self.project_inputs)
        self.assertIsNone(
            self.db.execute(
                "SELECT remote FROM outbox WHERE kind='project.create'"
            ).fetchone()[0]
        )

    async def test_stop_reports_an_inflight_creation_and_prevents_retries(self):
        create, _ = await self.draft()

        async def halt():
            data = reply("", "stop-during-create")
            data["agentActivity"]["signal"] = "stop"
            await self.deliver(data)

        self.on_create = halt
        self.lose_create_response = True
        await self.deliver(reply(create))
        body, _, _ = await self.activity("response")
        self.assertIn("stopped", body)
        self.assertIn("project creation request was already sent", body)
        self.assertIn("may have taken effect", body)
        await self.client.close()
        self.db.execute("UPDATE outbox SET due=0")
        await self.start_receiver()
        await self.deliver(event("other"))
        await self.activity("thought", "other")
        self.assertFalse(self.lookups)
        self.assertEqual(len(self.project_inputs), 1)
        self.assertEqual(len(self.projects), 1)

    async def test_creator_access_rechecked_before_writing(self):
        create, _ = await self.draft()
        await self.client.close()
        webhooks.accept(self.db, self.config, "accepted", reply(create))
        self.config = replace(self.config, project_creators=frozenset())
        await self.start_receiver()
        await self.activity("error")
        self.assertFalse(self.project_inputs)

    async def test_write_refusal_never_claims_success(self):
        create, _ = await self.draft()
        self.deny_create = True
        await self.deliver(reply(create))
        body, _, _ = await self.activity("error")
        self.assertNotIn("https://", body)
        self.assertEqual(len(self.project_inputs), 1)
        self.assertEqual(
            self.db.execute("SELECT status FROM project_drafts").fetchone()[0], "failed"
        )
