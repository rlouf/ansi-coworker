"""Exercise terminal outcomes with a real ansi journal and local HTTP faults."""

import asyncio
import json
import shutil
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import receipts
from aiohttp import web
from evidence import measurements
from fixture import Example, event
from test_delivery import paired, wait_row
from test_runtime import WORKSPACE, RuntimeExample

from ansi_coworker.bridge import (
    health,
    inbox,
    listener,
    recovery,
    server,
    state,
    turns,
    webhooks,
)

PRIVATE = "secret-token synthetic model reasoning /private/shell.log"


class RuntimeFailures(RuntimeExample):
    crash = False
    offline = False

    async def model(self, request):
        content = (await request.json())["messages"][-1]["content"]
        if self.crash and content != "Reply with ready.":
            raise web.HTTPServiceUnavailable(text=PRIVATE)
        return await super().model(request)

    async def token(self, request):
        if self.offline:
            raise web.HTTPServiceUnavailable(text=PRIVATE)
        return await super().token(request)

    async def check(self, *args, status=0):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "ansi_coworker",
            "health",
            *args,
            env=self.env,
            stdout=asyncio.subprocess.PIPE,
        )
        output, _ = await asyncio.wait_for(proc.communicate(), 6)
        self.assertEqual(proc.returncode, status, output)
        self.assertNotIn(PRIVATE, output.decode())
        self.assertNotIn(self.tokens[-1][0], output.decode())
        return json.loads(output)

    async def test_real_model_outage_exhausts_retries_then_delivers_once_after_restart(
        self,
    ):
        self.crash = True
        async with self.runtime():
            await self.deliver(event(), "original")
            await self.activity("thought")
            async with asyncio.timeout(70):
                while not self.db.execute(
                    "SELECT 1 FROM turns WHERE retry_at IS NOT NULL"
                ).fetchone():
                    await asyncio.sleep(0.05)
                self.assertEqual(len(self.calls), 1)
                during = await self.check("--delivery", "original")
                self.assertEqual(during["listener"]["status"], "connected")
                self.assertEqual(during["work"]["retrying"], 1)
                self.assertGreater(during["trace"][0]["retry_at"], 0)
                self.offline = True
                self.db.execute("UPDATE installation SET expires=0")
                while not self.db.execute(
                    "SELECT 1 FROM outbox WHERE kind='error' AND tries>0"
                ).fetchone():
                    await asyncio.sleep(0.1)
            await self.deliver(event(), "redelivery")
            outage = await self.check("--delivery", "redelivery", status=1)
            self.assertIn("delivery_retrying", outage["alerts"])
            (task,) = outage["trace"]
            self.assertEqual((task["attempts"], task["reason"]), (3, "exhausted"))
            self.assertTrue(task["event"] and task["terminal"])
            self.assertEqual(task["effects"][-1]["problem"], "provider unavailable")
            self.assertEqual(len(outage["terminal_failures"]), 1)
            self.assertEqual(outage["deliveries"]["pending"], 1)
            self.assertEqual(
                outage["deliveries"]["oldest"]["id"], task["effects"][-1]["id"]
            )
            await self.client.close()
        self.offline = False
        await self.start_receiver()
        body, key, _ = await self.activity("error")
        self.assertNotIn(PRIVATE, body)
        self.assertIn("all attempts", body)
        self.assertIn("reply in this thread", body)
        self.assertEqual(key, task["effects"][-1]["id"])
        restart = time.time()
        async with self.runtime():
            await self.deliver(event(), "again")
            async with asyncio.timeout(6):
                while not self.db.execute(
                    "SELECT 1 FROM listener_state WHERE phase='connected' AND connected>?",
                    (restart,),
                ).fetchone():
                    await asyncio.sleep(0.02)
            final = await self.check("--delivery", "original")
            self.assertEqual(final["journal"]["lag"], 0)
            self.assertEqual(final["deliveries"]["pending"], 0)
            self.assertEqual(final["trace"][0]["effects"][-1]["activity"], key)
        self.assertEqual(len(self.calls), 2)
        report = receipts.snapshot(self.root)
        (request,) = report["requests"]
        self.assertEqual(request["deliveries"], 3)
        self.assertEqual(
            [a["kind"] for a in request["activities"]], ["thought", "error"]
        )
        self.assertEqual(report["unresolved"], 0)
        measurements["model_outage"] = report

    async def test_real_retry_succeeds_without_a_public_warning(self):
        self.crash = True
        async with self.runtime():
            await self.deliver(event(), "first")
            await self.activity("thought")
            async with asyncio.timeout(35):
                while not self.db.execute(
                    "SELECT 1 FROM turns WHERE retry_at IS NOT NULL"
                ).fetchone():
                    await asyncio.sleep(0.05)
                self.crash = False
                await self.activity("response")
            await wait_row(self.db, "SELECT 1 FROM turns WHERE phase='completed'")
            report = await self.check("--delivery", "first")
            self.assertEqual(report["trace"][0]["attempts"], 2)
            self.assertFalse(report["terminal_failures"])
        self.assertEqual(len(self.calls), 2)

    async def test_real_silent_root_persists_deadline_and_reports_without_a_model(self):
        # Remove the output contract in a disposable copy so a real turn can
        # complete without publishing liaison.update.
        workspace = self.root / "silent"
        shutil.copytree(WORKSPACE, workspace)
        agent = workspace / "agents/liaison.md"
        text = agent.read_text()
        agent.write_text(
            text[: text.index("output:\n")] + text[text.index("\n---\n", 4) :]
        )
        self.env["ANSI_LINEAR_WORKSPACE"] = str(workspace)
        with patch("test_runtime.WORKSPACE", workspace):
            async with self.runtime():
                await self.deliver(event("quiet"), "quiet-id")
                await self.activity("thought", "quiet")
                await wait_row(self.db, "SELECT 1 FROM turns WHERE phase='settling'")
                self.assertEqual(len(self.calls), 1)
            self.assertTrue(self.db.execute("SELECT deadline FROM turns").fetchone()[0])
            self.crash = True
            async with self.runtime():
                body, _, _ = await self.activity("error", "quiet")
                self.assertIn("without a usable reply", body)
                info = await self.check("--delivery", "quiet-id")
                self.assertEqual(info["trace"][0]["reason"], "silent")
        self.assertEqual(self.turns, ["session:quiet"])
        self.assertEqual(len(self.calls), 2)


class LocalFailures(Example):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.deliver(event(), "original")
        await self.activity("thought")
        await self.client.close()
        self.db.execute("UPDATE inbox SET event='evt'")
        self.db.execute("INSERT INTO executions(request) VALUES('session:thread')")
        self.cursor = 0

    def send(self, kind, payload=None, **changes):
        self.cursor += 1
        return listener.collect(
            self.db,
            {
                "id": f"fact-{self.cursor}",
                "type": kind,
                "cursor": self.cursor,
                "session_id": "agent/liaison/linear-org-issue",
                "caused_by": "evt",
                "source": "ansi",
                "payload": payload or {},
            }
            | changes,
        )

    def errors(self):
        return [
            r[0] for r in self.db.execute("SELECT body FROM outbox WHERE kind='error'")
        ]

    async def test_stalled_work_uses_per_turn_progress_and_ignores_waits(self):
        db = self.db
        db.execute("UPDATE inbox SET received=1")
        for event_id in (None, "evt"):
            db.execute("UPDATE inbox SET event=?", (event_id,))
            report = await health.snapshot(db, self.root)
            self.assertIn("turn_stalled", report["alerts"])
            self.assertEqual(report["stalled"][0]["request"], "session:thread")
        self.send("runtime.attempt.started")
        self.assertFalse((await health.snapshot(db, self.root))["stalled"])
        db.execute("UPDATE turns SET updated=1")
        self.assertIn("turn_stalled", (await health.snapshot(db, self.root))["alerts"])
        self.send(
            "runtime.queue_item.available",
            {"not_before": int((time.time() + 300) * 1000)},
        )
        db.execute("UPDATE turns SET updated=1")
        self.assertFalse((await health.snapshot(db, self.root))["stalled"])
        db.execute("UPDATE turns SET retry_at=1")
        self.assertTrue((await health.snapshot(db, self.root))["stalled"])
        self.send(
            "runtime.attempt.completed",
            {"result": {"wait_requests": [{"handle": "h"}]}},
        )
        self.send("runtime.queue_item.completed")
        db.execute("UPDATE turns SET updated=1")
        self.assertFalse((await health.snapshot(db, self.root))["stalled"])

    async def test_only_overdue_runnable_delivery_alerts(self):
        db = self.db
        state.enqueue(db, "session:thread", "response", PRIVATE)
        state.enqueue(db, "session:thread", "error", PRIVATE)
        db.execute("UPDATE outbox SET due=1,queued=1 WHERE remote IS NULL")
        key = db.execute("SELECT id FROM outbox WHERE kind='response'").fetchone()[0]
        report = await health.snapshot(db, self.root)
        self.assertIn("delivery_stalled", report["alerts"])
        self.assertEqual(report["deliveries"]["overdue"], key)
        self.assertNotIn(PRIVATE, json.dumps(report))
        db.execute("UPDATE outbox SET due=? WHERE id=?", (time.time() + 60, key))
        self.assertNotIn(
            "delivery_stalled", (await health.snapshot(db, self.root))["alerts"]
        )
        db.execute("UPDATE outbox SET due=1,held=1 WHERE id=?", (key,))
        held = await health.snapshot(db, self.root)
        self.assertNotIn("delivery_stalled", held["alerts"])
        self.assertIn("delivery_held", held["alerts"])

    async def test_mismatch_pauses_delivery_without_firing_stall_alerts(self):
        db = self.db
        state.enqueue(db, "session:thread", "response", PRIVATE)
        db.execute("UPDATE outbox SET due=1 WHERE remote IS NULL")
        db.execute("UPDATE inbox SET received=1")
        db.execute("UPDATE journal_binding SET blocked=1")
        db.execute(
            "INSERT INTO listener_state VALUES(1,'journal_mismatch','socket',1,1)"
        )
        self.assertIsNone(db.execute(server.PENDING, (time.time(),)).fetchone())
        report = await health.snapshot(db, self.root)
        self.assertIn("journal_mismatch", report["alerts"])
        self.assertNotIn("delivery_stalled", report["alerts"])
        self.assertNotIn("turn_stalled", report["alerts"])
        self.assertEqual(report["deliveries"]["pending"], 1)

    async def test_health_detects_local_ahead_of_head_but_accepts_lost_ack(self):
        self.db.execute("UPDATE checkpoint SET seq=4")
        self.db.execute("INSERT INTO listener_state VALUES(1,'connected','socket',1,1)")
        with (
            state.channel(self.root, "listener"),
            patch.object(health, "journal") as live,
        ):
            live.return_value = (3, 4)
            self.assertNotIn(
                "cursor_mismatch", (await health.snapshot(self.db, self.root))["alerts"]
            )
            live.return_value = (1, 2)
            self.assertIn(
                "cursor_mismatch", (await health.snapshot(self.db, self.root))["alerts"]
            )

    async def test_final_turn_cannot_regress_or_rearm_its_deadline(self):
        self.send("runtime.queue_item.completed")
        turns.settle(self.db, time.time() + 10)
        self.send("runtime.queue_item.available")
        self.send("runtime.attempt.started")
        self.send("runtime.attempt.completed")
        self.send("runtime.queue_item.cancelled")
        self.assertEqual(
            tuple(
                self.db.execute(
                    "SELECT phase,reason,deadline,retry_at FROM turns"
                ).fetchone()
            ),
            ("failed", "silent", None, None),
        )
        self.assertEqual(len(self.errors()), 1)

    async def test_ordinary_thread_never_enters_example_workflow(self):
        self.send("runtime.attempt.completed")
        self.send(
            "liaison.update",
            {"body": "I will work on it.", "outcome": "implement"},
            source="agent:liaison",
            caused_by="fact-1",
        )
        self.assertFalse(any("empty JSON" in body for body in self.errors()))
        self.assertFalse(
            self.db.execute("SELECT 1 FROM outbox WHERE kind LIKE 'work.%'").fetchone()
        )

    async def test_only_the_terminal_fact_for_the_correct_root_can_speak(self):
        failure = {"reason": PRIVATE, "last_error": {"message": PRIVATE}}
        dead = "runtime.queue_item.dead_lettered"
        for changes in (
            {"source": "agent:liaison"},
            {"session_id": "agent/liaison/other"},
            {"caused_by": "wrong"},
        ):
            self.assertFalse(self.send(dead, failure, **changes))
        self.send("runtime.attempt.failed", {"error": PRIVATE})
        self.assertFalse(self.errors())
        self.assertTrue(self.send(dead, failure))
        self.assertFalse(self.send(dead, failure))
        (trace,) = health.trace(self.db, "original")
        self.assertEqual(trace["reason"], "permanent")
        self.assertNotIn(PRIVATE, json.dumps(trace))
        self.assertNotIn(PRIVATE, "".join(self.errors()))
        self.assertEqual(len(self.errors()), 1)
        self.assertFalse(self.db.execute("SELECT 1 FROM executions").fetchone())
        await self.start_receiver()
        self.assertIn("cannot retry automatically", (await self.activity("error"))[0])

    async def test_grace_period_checks_delayed_output_and_does_not_repeat_a_pending_reply(
        self,
    ):
        self.send("runtime.attempt.completed", {"result": {"final_answer": PRIVATE}})
        self.send("runtime.queue_item.completed")
        self.assertFalse(turns.settle(self.db, time.time()))
        self.send(
            "liaison.update",
            {"body": "committed"},
            source="agent:liaison",
            caused_by="fact-1",
        )
        self.send("runtime.queue_item.unhandled", caused_by="fact-3")
        turns.settle(self.db, time.time() + 10)
        self.assertFalse(self.errors())
        self.assertEqual(health.trace(self.db, "original")[0]["phase"], "completed")
        await self.start_receiver()
        self.assertEqual((await self.activity("response"))[0], "committed")
        self.assertEqual(len(self.calls), 2)

    async def test_active_native_wait_stays_quiet_even_without_an_activity(self):
        self.send(
            "runtime.attempt.completed",
            {"result": {"wait_requests": [{"handle": "h"}]}},
        )
        self.send("runtime.wait.created", {"handle": "h"}, caused_by="fact-1")
        self.send("runtime.queue_item.completed")
        turns.settle(self.db, time.time() + 10)
        snapshot = await health.snapshot(self.db, self.root)
        self.assertEqual(snapshot["work"]["parked"], 1)
        self.assertEqual(snapshot["incomplete"][0]["phase"], "waiting")
        self.assertFalse(self.errors())
        self.send("runtime.wait.cancelled", {"handle": "h"}, caused_by="fact-2")
        status = await health.snapshot(self.db, self.root)
        self.assertEqual(status["work"]["parked"], 0)
        self.assertFalse(self.errors())

    async def test_cancelled_turn_and_revocation_suppress_an_error(self):
        self.send("runtime.attempt.cancelled")
        self.send("runtime.queue_item.completed")
        self.send("runtime.queue_item.dead_lettered")
        self.assertFalse(self.errors())
        self.assertEqual(health.trace(self.db, "original")[0]["phase"], "cancelled")
        state.enqueue(self.db, "session:thread", "error", "already queued")
        with state.transaction(self.db):
            inbox.disable(self.db)
        await self.start_receiver()
        info = await health.snapshot(self.db, self.root)
        self.assertIn("access_revoked", info["alerts"])
        self.assertEqual(info["deliveries"]["pending"], 0)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.db.execute("SELECT 1 FROM delivery_queue").fetchone())

    async def test_expired_deadline_catches_up_to_committed_output_before_alerting(
        self,
    ):
        self.send("runtime.attempt.completed")
        self.send("runtime.queue_item.completed")
        self.db.execute("UPDATE turns SET deadline=0")
        snapshot, release = asyncio.Event(), asyncio.Event()

        async def read(path):
            return b'{"consumer":"ansi-linear","cursor":2}'

        async def call(path, record):
            if path == "journal/query":
                if "after_cursor" in record:
                    return b'{"cursor":2,"id":"fact-2"}'
                snapshot.set()
                return b'{"cursor":3,"id":"output"}'
            return b'{"consumer":"ansi-linear","cursor":3}'

        async def records(path, *, after):
            await release.wait()
            yield {
                "cursor": 3,
                "id": "output",
                "type": "liaison.update",
                "source": "agent:liaison",
                "session_id": "agent/liaison/linear-org-issue",
                "caused_by": "fact-1",
                "payload": {"body": "saved"},
            }
            await asyncio.Event().wait()

        ns = SimpleNamespace(
            read=read, call=call, records=records, list=paired(self.db)
        )
        with state.channel(self.root, "listener") as sock:
            worker = asyncio.create_task(
                listener.bridge(self.root, self.db, SimpleNamespace(namespace=ns), sock)
            )
            try:
                await asyncio.wait_for(snapshot.wait(), 3)
                self.assertFalse(self.errors())
                release.set()
                await wait_row(self.db, "SELECT 1 FROM turns WHERE phase='completed'")
            finally:
                worker.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await worker
        self.assertFalse(self.errors())
        self.assertEqual(
            self.db.execute("SELECT body FROM outbox WHERE kind='response'").fetchone()[
                0
            ],
            "saved",
        )

    async def test_trace_recovers_only_the_uncertain_error_without_rerunning_the_turn(
        self,
    ):
        self.send("runtime.queue_item.dead_lettered", {"reason": "exhausted"})
        (turn,) = health.trace(self.db, "original")
        thought, error = turn["effects"]
        state.begin_write(self.db, error, "Linear activity")
        await self.start_receiver()
        await wait_row(self.db, "SELECT 1 FROM outbox WHERE held")
        report = await health.snapshot(self.db, self.root, "original")
        self.assertIn("delivery_held", report["alerts"])
        self.assertEqual(report["unresolved_writes"][0]["id"], error["id"])
        with self.assertRaises(ValueError):
            recovery.recover(self.db, thought["id"])
        self.activities[error["id"]] = {
            "id": error["id"],
            "agentSession": {"id": "thread"},
            "user": {"id": "app"},
            "archivedAt": None,
            "content": {"type": "error", "body": self.errors()[0]},
        }
        recovery.recover(self.db, error["id"])
        state.wake(self.root, "writer")
        await wait_row(
            self.db, "SELECT 1 FROM outbox WHERE kind='error' AND remote IS NOT NULL"
        )
        self.assertEqual(self.activity_reads, [error["id"], error["id"]])
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.db.execute(inbox.NEXT).fetchone())

    async def test_stop_during_grace_withdraws_the_deadline(self):
        self.send("runtime.queue_item.completed")
        with state.transaction(self.db):
            inbox.retire(self.db, "thread")
        turns.settle(self.db, time.time() + 10)
        self.assertFalse(self.errors())
        self.assertEqual(health.trace(self.db, "original")[0]["phase"], "cancelled")

    async def test_child_continuation_is_traced_and_specialist_failure_needs_no_liaison(
        self,
    ):
        state.enqueue(self.db, "session:thread", "work.start", "array")
        work = self.db.execute(
            "SELECT id FROM outbox WHERE kind='work.start'"
        ).fetchone()[0]
        self.db.execute(
            "INSERT INTO patch_jobs(id,thread,stage,decision) VALUES(?,'thread','writing','array')",
            (work,),
        )
        self.db.execute(
            """INSERT INTO inbox(request,thread,actor,mode,body,received,event)
             VALUES(?,'thread','human','worker',?,0,'child')""",
            ("worker:" + work, PRIVATE),
        )
        self.send("runtime.attempt.completed")
        self.send("runtime.queue_item.completed")
        turns.settle(self.db, time.time() + 10)
        self.assertFalse(self.errors())
        self.send(
            "runtime.queue_item.dead_lettered",
            {"reason": "exhausted"},
            session_id="agent/packer/packing-" + work,
            caused_by="child",
        )
        root, child = health.trace(self.db, "original")
        self.assertEqual((root["phase"], child["phase"]), ("completed", "failed"))
        self.assertEqual(child["patch_stage"], "done")
        self.assertEqual(len(self.errors()), 1)
        self.assertIn("specialist", self.errors()[0])
        self.assertNotIn(PRIVATE, json.dumps(child))
        self.assertIsNone(
            self.db.execute("SELECT * FROM inbox WHERE mode='result'").fetchone()
        )

    async def test_status_distinguishes_startup_failure_stale_socket_and_an_outage(
        self,
    ):
        report = await health.snapshot(self.db, self.root)
        self.assertIn("listener_never_started", report["alerts"])
        self.assertIn("receiver_stopped", report["alerts"])
        self.db.execute(
            "INSERT INTO listener_state VALUES(1,'connected',?,1,1)",
            (str(self.root / "missing.sock"),),
        )
        with state.channel(self.root, "listener"):
            report = await health.snapshot(self.db, self.root)
            self.assertIn("listener_unreachable", report["alerts"])
        self.assertIn(
            "listener_stopped", (await health.snapshot(self.db, self.root))["alerts"]
        )
        with self.assertRaises(ValueError):
            health.trace(self.db, "unknown")
        job = self.db.execute("SELECT id FROM outbox").fetchone()
        with self.assertRaises(ValueError):
            recovery.recover(self.db, job["id"])

    async def test_matched_wait_retry_exhaustion_routes_to_the_answering_thread(self):
        self.db.execute("UPDATE inbox SET mode='delegate',finished=1")
        self.db.execute("UPDATE executions SET waiting=1")
        self.db.execute("INSERT INTO questions VALUES('session:thread','wait',NULL)")
        webhooks.accept(self.db, self.config, "follow-up", event(prompt="answer"))
        self.db.execute(
            "UPDATE inbox SET mode='delegate',event='reply' WHERE activity='answer'"
        )
        self.send(
            "runtime.wait.matched",
            {
                "event_type": "linear.reply",
                "matched_event_id": "reply",
                "messages": [{"event_id": "reply"}],
                "handle": "wait",
            },
            caused_by="reply",
        )
        self.send(
            "runtime.queue_item.dead_lettered",
            {"reason": "exhausted"},
            caused_by="fact-1",
        )
        (task,) = health.trace(self.db, "follow-up")
        self.assertEqual(task["matched"], "fact-1")
        self.assertEqual(task["effects"][0]["kind"], "error")
        self.assertEqual(len(health.trace(self.db, "original")[0]["effects"]), 1)
        await self.start_receiver()
        await self.activity("error")
