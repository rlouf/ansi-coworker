"""Signed Linear controls, the actual ansi cancellation path and late model output."""

import asyncio
import json
from contextlib import closing

import receipts
from evidence import measurements
from fixture import Example, event, reply
from test_runtime import TURN, RuntimeExample
from test_workflow import CHANGE, CREATED, Board

from ansi_coworker.bridge import inbox, listener, read_policy, state, webhooks


def stop(thread="thread", actor="human", activity="halt"):
    data = reply("", activity=activity, thread=thread, actor=actor)
    data["agentActivity"]["signal"] = "stop"
    data["agentActivity"]["content"] = {"type": "prompt"}
    return data


def change(**updates):
    return dict(
        event(),
        type="Issue",
        action="update",
        data={"teamId": "team", "id": "issue", **updates},
    )


class Controls(Example):
    async def test_close_before_creation_survives_restart_and_reordered_controls(self):
        await self.client.close()
        close = change(state={"type": "completed"}, updatedAt=CREATED)
        older = change(state={"type": "canceled"}, updatedAt="2026-03-01T09:00:00Z")
        webhooks.accept(self.db, self.config, "close", close)
        with closing(state.connect(self.root)) as db:
            webhooks.accept(db, self.config, "older", older)
            for name, when in (
                ("earlier", "2026-03-01T09:59:59Z"),
                ("equal", CREATED),
                ("unknown", None),
            ):
                with self.subTest(name=name):
                    request = event(name)
                    request["agentSession"]["createdAt"] = when
                    webhooks.accept(db, self.config, name, request)
                    webhooks.accept(db, self.config, "again", close)
                    self.assertIsNone(inbox.claim(db))
                    self.assertIsNone(db.execute("SELECT 1 FROM outbox").fetchone())
            fresh = event("reopened")
            fresh["agentSession"]["createdAt"] = "2026-03-01T10:00:01Z"
            webhooks.accept(db, self.config, "new", fresh)
            webhooks.accept(
                db, self.config, "late", change(archivedAt=CREATED, updatedAt=CREATED)
            )
            self.assertEqual(inbox.claim(db)["thread"], "reopened")

    async def test_undated_close_uses_signed_delivery_time(self):
        await self.client.close()
        close = change(trashed=True)
        webhooks.accept(self.db, self.config, "close", close)
        webhooks.accept(self.db, self.config, "old", event())
        self.assertIsNone(inbox.claim(self.db))
        webhooks.accept(self.db, self.config, "new", event("elsewhere", "other"))
        self.assertEqual(inbox.claim(self.db)["thread"], "elsewhere")

    async def token(self, request):
        result = await super().token(request)
        if getattr(self, "revoke_during_exchange", False):
            await self.deliver(dict(event(), type="OAuthApp", action="revoked"))
        return result

    async def test_revocation_invalidates_an_inflight_oauth_callback(self):
        self.revoke_during_exchange = True
        params = await self.install(status=400)
        self.revoke_during_exchange = False
        result = await self.client.get("/oauth/callback", params=params)
        self.assertEqual(result.status, 400)
        await self.deliver(event(), expected=403)
        self.assertIsNone(
            self.db.execute("SELECT access FROM installation").fetchone()[0]
        )
        await self.install()
        await self.deliver(event("fresh"))
        await self.activity("thought", "fresh")

    async def test_team_access_loss_denies_reads_and_queued_writes(self):
        await self.deliver(event())
        await self.activity("thought")
        self.db.execute("UPDATE inbox SET event='started'")
        session = "agent/liaison/linear-org-issue"
        caller = {"agent": "liaison", "session_id": session, "root_session_id": session}
        loss = dict(event(), type="PermissionChange", action="teamAccessChanged")
        await self.deliver(dict(loss, removedTeamIds=["different"]))
        self.assertEqual(read_policy.authorize(self.root, caller).id, "session:thread")
        await self.client.close()
        state.enqueue(self.db, "session:thread", "response", "Stale result")
        webhooks.accept(
            self.db, self.config, "loss", dict(loss, removedTeamIds=["team"])
        )
        with self.assertRaises(read_policy.Unavailable):
            read_policy.authorize(self.root, caller)
        await self.start_receiver()
        await self.install()
        await self.deliver(event("new"))
        await self.activity("thought", "new")
        self.assertEqual(len(self.calls), 2)

    async def test_stop_while_queued_only_confirms_once_after_restart(self):
        await self.client.close()
        data = stop()
        # A stop needs an authenticated sender and signal, even without text.
        del data["agentActivity"]["content"]
        for key, payload in (
            ("new", event()),
            ("first", data),
            ("repeat", data),
            ("again", stop(activity="halt-again")),
            ("late", reply("Proceed")),
        ):
            webhooks.accept(self.db, self.config, key, payload)
        self.assertIsNone(self.db.execute(inbox.NEXT).fetchone())
        await self.start_receiver()
        self.assertIn("stopped", (await self.activity("response"))[0])
        await self.deliver(event("independent"))
        await self.activity("thought", "independent")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(
            self.db.execute(inbox.NEXT).fetchone()["thread"], "independent"
        )

    async def test_untrusted_control_and_ordinary_text_do_not_stop_work(self):
        await self.deliver(event())
        await self.activity("thought")
        await self.deliver(stop(), tamper=True, expected=401)
        await self.deliver(stop(actor="other"), expected=403)
        bad = stop()
        bad["agentActivity"]["agentSessionId"] = "different"
        await self.deliver(bad, expected=403)
        await self.deliver(stop(actor="app"))
        await self.deliver(reply("stop"))
        self.assertEqual(
            self.db.execute("SELECT stopped FROM threads").fetchone()[0], 0
        )
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0], 2)

    async def test_late_update_cannot_release_receipt_before_runtime_cancellation(self):
        await self.client.close()
        webhooks.accept(self.db, self.config, "initial", event())
        self.db.execute("UPDATE inbox SET event='evt',attempt='turn'")
        self.db.execute("INSERT INTO executions(request) VALUES('session:thread')")
        webhooks.accept(self.db, self.config, "halt", stop())
        result = {
            "id": "stopped-output",
            "type": "liaison.update",
            "source": "agent:liaison",
            "session_id": "agent/liaison/linear-org-issue",
            "caused_by": "turn",
            "cursor": 42,
            "payload": {"body": "Withheld"},
        }
        self.assertFalse(listener.collect(self.db, result))
        self.assertIsNone(self.db.execute("SELECT 1 FROM deliverable").fetchone())
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM executions").fetchone())

    async def test_permission_loss_withdraws_queued_confirmation_even_after_reinstall(
        self,
    ):
        revoke = dict(
            event(),
            type="PermissionChange",
            action="teamAccessChanged",
            removedTeamIds=["team"],
            createdAt=CREATED,
        )
        await self.client.close()
        for key, data in (("initial", event()), ("halt", stop()), ("lost", revoke)):
            webhooks.accept(self.db, self.config, key, data)
        await self.start_receiver()
        await self.deliver(revoke)
        await self.deliver(event("denied"), expected=403)
        await self.install()
        await self.deliver(dict(revoke, webhookTimestamp=event()["webhookTimestamp"]))
        await self.deliver(event())
        await self.deliver(event("fresh"))
        await self.activity("thought", "fresh")
        self.assertEqual(len(self.calls), 1)

    async def test_closed_issue_disables_all_of_its_threads_only(self):
        for name in ("thread", "mention"):
            await self.deliver(event(name))
            await self.activity("thought", name)
        await self.deliver(change(teamId="unrelated", canceledAt=CREATED))
        self.assertIsNotNone(self.db.execute(inbox.NEXT).fetchone())
        closed = change(state={"type": "canceled"}, updatedAt=CREATED)
        await self.deliver(closed)
        await self.deliver(reply("continue"))
        self.assertIsNone(self.db.execute(inbox.NEXT).fetchone())
        await self.deliver(event("other", "different"))
        await self.activity("thought", "other")
        await self.deliver(closed)
        self.assertEqual(self.db.execute(inbox.NEXT).fetchone()["thread"], "other")
        self.assertEqual(len(self.calls), 3)


class RuntimeStop(Board, RuntimeExample):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.setup_board()
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.addCleanup(self.release.set)

    async def answer(self, trigger):
        p = TURN["messages"](trigger)[0]
        if p["body"] == "Wait for input":
            await self.stage_wait(trigger)
            return {
                "body": "Empty array or no output? I recommend [] for valid JSON.",
                "outcome": "question",
            }
        if p["body"] == "Slow worker":
            self.started.set()
            await asyncio.wait_for(self.release.wait(), 20)
            return {"body": "Stale result", "outcome": "ready"}
        if p["body"] == "Lost handoff":
            self.issue["delegate"] = None
            return {"body": "Stale result with no board action"}
        return {"body": "Fresh result", "outcome": "ready"}

    async def submit(self, body, thread="thread", **fields):
        data = dict(event(thread), promptContext=body)
        data["agentSession"].update(fields)
        await self.deliver(data)
        await self.activity("thought", thread)

    async def park(self):
        await self.submit("Wait for input")
        await self.activity("elicitation")
        self.assertEqual((await self.session_status())["waiting_on"], "linear.reply")

    async def session_status(self):
        return next(
            s
            for s in json.loads(await self.ansi("ls", "--json"))
            if s["id"] == "agent/liaison/linear-org-issue"
        )

    async def test_stop_parked_while_offline_cancels_the_wait_on_restart(self):
        async with self.runtime():
            await self.park()
        # Model an existing installation with a question and no execution ledger.
        self.db.executescript("DELETE FROM executions; PRAGMA user_version=0")
        with closing(state.connect(self.root)) as migrated:
            self.assertEqual(
                migrated.execute("SELECT waiting FROM executions").fetchone()[0], 1
            )
        await self.deliver(stop())
        await self.deliver(stop())
        await self.deliver(reply("Too late"))
        self.assertTrue(self.received.empty())
        async with self.runtime():
            self.assertIn("stopped", (await self.activity("response"))[0])
            self.assertIsNone((await self.session_status())["waiting_on"])
            self.assertIsNone(self.db.execute("SELECT 1 FROM executions").fetchone())
            journal = [
                json.loads(line)
                for line in (await self.ansi("events", "--json")).splitlines()
            ]
            self.assertEqual(
                sum(e["type"] == "runtime.wait.cancelled" for e in journal), 1
            )
            self.assertTrue(
                any(
                    e["type"] == "ansi.job.cancelled" and e["payload"]["tree"]
                    for e in journal
                )
            )
        with closing(state.connect(self.root)) as reopened:
            self.assertIsNone(reopened.execute("SELECT 1 FROM executions").fetchone())
        self.assertEqual(self.turns, ["session:thread"])
        self.assertEqual(
            self.writes, [{"stateId": "active"}, {"addedLabelIds": ["input"]}]
        )
        report = receipts.snapshot(self.root)
        question, stopped = report["requests"]
        self.assertEqual(question["thread"], stopped["thread"])
        self.assertEqual([a["kind"] for a in stopped["activities"]], ["response"])
        self.assertEqual(report["unresolved"], 0)
        measurements["stopped_wait"] = report

    async def test_stop_running_mention_preserves_another_threads_wait(self):
        async with self.runtime():
            await self.park()
            await self.submit("Slow worker", "mention", sourceCommentId="comment")
            await asyncio.wait_for(self.started.wait(), 6)
            try:
                await self.deliver(stop("mention"))
                self.assertIn(
                    "stopped", (await self.activity("response", "mention"))[0]
                )
            finally:
                self.release.set()
            self.assertEqual(
                (await self.session_status())["waiting_on"], "linear.reply"
            )
            await self.deliver(reply("Use []"))
            self.assertEqual((await self.activity("response"))[0], "Fresh result")
        self.assertEqual(
            self.turns, ["session:thread", "session:mention", "prompt:decision"]
        )

    async def test_stop_parked_wait_lets_an_independent_mention_finish(self):
        async with self.runtime():
            await self.park()
            await self.submit("Slow worker", "mention", sourceCommentId="comment")
            await asyncio.wait_for(self.started.wait(), 6)
            try:
                await self.deliver(stop())
                await self.deliver(reply("Too late"))
                self.assertTrue(self.received.empty())
            finally:
                self.release.set()
            responses = {}
            for _ in range(2):
                post, _, _ = await asyncio.wait_for(self.received.get(), 8)
                responses[post["agentSessionId"]] = post["content"]["body"]
            self.assertIn("stopped", responses["thread"])
            self.assertEqual(responses["mention"], "Stale result")
            self.assertIsNone((await self.session_status())["waiting_on"])
        self.assertEqual(self.turns, ["session:thread", "session:mention"])

    async def test_stop_during_authority_lookup_prevents_writes_and_model_calls(self):
        async def halt():
            await self.deliver(stop())

        self.after_read = halt
        async with self.runtime():
            await self.submit("Slow worker")
            self.assertIn("stopped", (await self.activity("response"))[0])
        self.assertFalse(self.writes)
        self.assertFalse(self.turns)

    async def test_reply_without_board_action_rechecks_before_a_late_webhook(self):
        async with self.runtime():
            await self.submit("Lost handoff")
            async with asyncio.timeout(6):
                while not self.db.execute("SELECT stopped FROM threads").fetchone()[0]:
                    await asyncio.sleep(0.02)
            await self.submit("New question", "independent", sourceCommentId="comment")
            self.assertEqual(
                (await self.activity("response", "independent"))[0], "Fresh result"
            )
        self.assertEqual(self.reads, ["thread", "thread"])
        self.assertEqual(self.writes, [{"stateId": "active"}])
        self.assertEqual(len(self.calls), 3)

    async def test_redelegation_cannot_inherit_the_withheld_result_or_old_control(self):
        removed = dict(
            change(delegateId=None, updatedAt="2026-03-01T10:01:00Z"),
            updatedFrom={"delegateId": "app"},
        )
        async with self.runtime():
            await self.submit("Slow worker", createdAt=CREATED)
            await asyncio.wait_for(self.started.wait(), 6)
            await self.deliver(removed)
            new_time = "2026-03-01T10:02:00Z"
            self.session["createdAt"] = new_time
            self.issue["history"]["nodes"] = [
                dict(CHANGE, id="new-grant", createdAt=new_time),
                CHANGE,
            ]
            await self.submit("New request", "replacement", createdAt=new_time)
            await self.deliver(removed)
            # A distinct delivery for the earlier handoff also predates the new one.
            await self.deliver(dict(removed, createdAt="2026-03-01T10:01:01Z"))
            self.release.set()
            self.assertEqual(
                (await self.activity("response", "replacement"))[0], "Fresh result"
            )
            await self.deliver(reply("Old thread cannot take this back"))
        self.assertEqual(self.turns, ["session:thread", "session:replacement"])
        self.assertEqual(self.writes, [{"stateId": "active"}, {"stateId": "verify"}])
        self.assertEqual(len(self.calls), 3)
        self.assertFalse(self.project_inputs)
        self.assertEqual(
            dict(self.db.execute("SELECT thread,generation FROM delegations")),
            {"thread": "handoff-1", "replacement": "new-grant"},
        )

    async def test_app_revocation_cancels_parked_work_without_acknowledgement(self):
        async with self.runtime():
            await self.park()
            revoke = dict(event(), type="OAuthApp", action="revoked", createdAt=CREATED)
            await self.deliver(revoke)
            await self.deliver(revoke)
            async with asyncio.timeout(6):
                while self.db.execute("SELECT 1 FROM executions").fetchone():
                    await asyncio.sleep(0.02)
            self.assertIsNone((await self.session_status())["waiting_on"])
            await self.deliver(reply("Too late"), expected=403)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.turns, ["session:thread"])
        self.assertEqual(
            tuple(
                self.db.execute("SELECT access,refresh FROM installation").fetchone()
            ),
            (None, None),
        )
