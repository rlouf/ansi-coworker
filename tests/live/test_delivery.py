"""Interrupt host commits, journal checkpoints and Linear sends on loopback."""

import asyncio
import io
import json
import os
import shlex
import sqlite3
import sys
import time
from contextlib import closing, redirect_stdout
from email.utils import formatdate
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import receipts
from aiohttp import web
from ansi import Runtime
from evidence import observe
from fixture import Example, event
from test_runtime import RuntimeExample
from test_work_log import PLAN, LogBoard
from test_workflow import Board

from ansi_coworker.__main__ import main
from ansi_coworker.bridge import (
    health,
    inbox,
    journal,
    linear,
    listener,
    recovery,
    server,
    state,
    webhooks,
)


def paired(db):
    identity = db.execute(
        "UPDATE journal_binding SET confirmed=1 RETURNING identity"
    ).fetchone()[0]
    return AsyncMock(return_value=[journal.PAIR_PREFIX + identity])


async def wait_row(db, query):
    async with asyncio.timeout(5):
        while not (row := db.execute(query).fetchone()):
            await asyncio.sleep(0.01)
        return row


class Delivery(Example):
    fault = None

    async def graphql(self, request):
        body = await request.json()
        if body["query"] == linear.ACTIVITY and self.fault:
            fault, self.fault = self.fault, None
            if fault == "rate":
                self.calls.append(body["variables"]["input"])
                return web.json_response(
                    {
                        "errors": [
                            {
                                "message": "private error",
                                "extensions": {
                                    "code": "RATELIMITED",
                                    "retryAfterMs": 60000,
                                },
                            }
                        ]
                    },
                    headers={"Retry-After": "30"},
                )
            response = await super().graphql(request)
            if fault == "partial":
                return web.json_response(
                    {
                        **json.loads(response.body),
                        "errors": [{"extensions": {"code": "RATE_LIMITED"}}],
                    }
                )
            if fault == "lost":
                raise web.HTTPServiceUnavailable()
        return await super().graphql(request)

    def cli(self, *args):
        output = io.StringIO()
        with (
            patch.dict(os.environ, ANSI_LINEAR_STATE_DIR=str(self.root)),
            patch("sys.argv", ["ansi-coworker", "deliveries", *args]),
            redirect_stdout(output),
        ):
            main()
        return json.loads(output.getvalue())

    async def test_unconfirmed_reply_blocks_the_thread_and_recovers_by_id(self):
        await self.deliver(event())
        await self.activity("thought")
        self.db.execute("UPDATE inbox SET event='evt',finished=1")
        self.fault = "lost"
        state.enqueue(self.db, "session:thread", "response", "private result")
        state.wake(self.root, "writer")
        post, key, _ = await self.received.get()
        self.activities[key]["user"] = {"id": "another-app"}
        await self.deliver(event(prompt="another"))
        await wait_row(self.db, "SELECT 1 FROM outbox WHERE held")
        self.assertIsNone(self.db.execute(inbox.NEXT).fetchone())
        self.db.execute("UPDATE inbox SET mode='worker' WHERE activity='another'")
        self.assertIsNone(self.db.execute(inbox.NEXT).fetchone())
        held = self.cli()
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["status"], "held")
        self.assertEqual(held[0]["id"], key)
        snapshot = receipts.snapshot(self.root)
        self.assertEqual(snapshot["unresolved"], 1)
        self.assertEqual(snapshot["pending"], 1)
        first, later = snapshot["requests"]
        self.assertEqual([a["kind"] for a in first["activities"]], ["thought"])
        self.assertEqual(later["activities"], [])
        for value in (
            key,
            post["content"]["body"],
            *self.tokens[-1],
            self.config.signing,
        ):
            self.assertNotIn(value, json.dumps(snapshot))
        for value in (post["content"]["body"], *self.tokens[-1], self.config.signing):
            self.assertNotIn(value, json.dumps(held))
        with self.assertRaises(ValueError):
            recovery.recover(self.db, key, confirm_absent=True)
        await self.deliver(event("second", "other"))
        await self.activity("thought", "second")
        self.assertEqual(self.db.execute(inbox.NEXT).fetchone()["thread"], "second")
        self.activities[key]["user"] = {"id": "app"}
        self.cli(key, "--retry")
        await wait_row(
            self.db, "SELECT 1 FROM outbox WHERE kind='response' AND remote IS NOT NULL"
        )
        self.assertEqual(self.cli(key)[0]["activity"], key)
        snapshot = receipts.snapshot(self.root)
        self.assertEqual(snapshot["unresolved"], 0)
        first = snapshot["requests"][0]
        self.assertEqual(
            [a["kind"] for a in first["activities"]], ["thought", "response"]
        )
        self.assertEqual(self.activity_reads, [key, key])
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.db.execute(inbox.NEXT).fetchone()["activity"], "another")
        with self.assertRaises(ValueError):
            recovery.recover(self.db, key)

    async def test_interrupt_after_intent_before_send_requires_explicit_absence(self):
        await self.client.close()
        webhooks.accept(self.db, self.config, "initial", event())
        job = self.db.execute(server.PENDING, (time.time(),)).fetchone()
        state.begin_write(self.db, job, "Linear activity")
        await self.start_receiver()
        await wait_row(self.db, "SELECT 1 FROM outbox WHERE held")
        self.assertFalse(self.calls)
        self.assertIsNone(self.db.execute(inbox.NEXT).fetchone())
        self.cli(job["id"], "--confirm-absent")
        _, key, _ = await self.activity("thought")
        self.assertEqual(key, job["id"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.activity_reads, [key])

    async def test_rolling_back_send_intent_cannot_publish(self):
        await self.client.close()
        webhooks.accept(self.db, self.config, "initial", event())
        self.db.execute("""CREATE TRIGGER cut AFTER INSERT ON pending_writes
            BEGIN SELECT RAISE(ABORT,'disk full'); END""")
        with self.assertLogs(server.logger, level="ERROR") as errors:
            await self.start_receiver()
            async with asyncio.timeout(3):
                while not errors.records:
                    await asyncio.sleep(0.01)
            await self.client.close()
        self.assertFalse(self.calls)
        self.assertFalse(self.db.execute("SELECT 1 FROM pending_writes").fetchone())
        self.db.execute("DROP TRIGGER cut")
        await self.start_receiver()
        await self.activity("thought")
        self.assertEqual(len(self.calls), 1)

    async def test_partial_graphql_result_reconciles_even_on_http_200(self):
        self.fault = "partial"
        await self.deliver(event())
        _, key, _ = await self.activity("thought")
        self.assertEqual(self.activity_reads, [key])
        self.assertEqual(len(self.calls), 1)

    async def test_rate_limit_keeps_order_across_restart_without_stalling_another_issue(
        self,
    ):
        self.fault = "rate"
        start = time.time()
        await self.deliver(event())
        row = await wait_row(self.db, "SELECT * FROM outbox WHERE tries=1")
        self.assertGreaterEqual(row["due"], start + 60)
        self.assertEqual(row["problem"], "rate limited")
        self.assertFalse(state.pending(self.db, row))
        self.assertNotIn("private error", json.dumps(self.cli()))
        await self.client.close()
        state.enqueue(self.db, "session:thread", "response", "later")
        await self.start_receiver()
        await self.deliver(event("independent", "another"))
        await self.activity("thought", "independent")
        self.assertEqual(len(self.calls), 2)
        self.db.execute("UPDATE outbox SET due=0 WHERE id=?", (row["id"],))
        state.wake(self.root, "writer")
        self.assertEqual((await self.activity("thought"))[1], row["id"])
        self.assertEqual((await self.activity("response"))[0], "later")
        self.assertEqual(self.calls[0], self.calls[2])
        self.assertFalse(self.activity_reads)

    def test_rate_headers_and_graphql_hints(self):
        now = 1800000000
        with patch.object(time, "time", return_value=now):
            for headers, delay in [
                ({"Retry-After": formatdate(now + 8, usegmt=True)}, 8),
                (
                    {
                        "Retry-After": "3",
                        "X-RateLimit-Requests-Reset": str((now + 12) * 1000),
                    },
                    12,
                ),
                ({"X-RateLimit-Endpoint-Requests-Reset": str((now + 1) * 1000)}, 1),
                ({"Retry-After": "inf", "X-RateLimit-Complexity-Reset": "broken"}, 0),
            ]:
                self.assertEqual(linear.rejection(429, headers, {}).retry_after, delay)
            error = linear.rejection(
                400,
                {},
                {
                    "errors": [
                        {
                            "extensions": {
                                "code": "RATELIMITED",
                                "retryAfter": 2,
                                "resetAt": now + 9,
                            }
                        }
                    ]
                },
            )
            self.assertEqual((error.status, error.retry_after), (429, 9))

    async def test_identity_signal_and_content_must_all_match(self):
        await self.deliver(event())
        _, key, _ = await self.activity("thought")
        payload = dict(
            self.calls[0], signal="select", signalMetadata={"options": ["first"]}
        )
        remote = dict(
            self.activities[key],
            signal="select",
            signalMetadata=json.dumps(payload["signalMetadata"]),
        )
        self.assertTrue(linear.matches_activity(remote, payload, "app"))
        for change in (
            {"id": "other"},
            {"agentSession": {"id": "other"}},
            {"user": None},
            {"archivedAt": "yesterday"},
            {"content": {"type": "response", "body": "other"}},
            {"signal": "auth"},
            {"signalMetadata": {}},
            {"signalMetadata": "broken"},
        ):
            self.assertFalse(linear.matches_activity(remote | change, payload, "app"))

    async def test_shared_issue_order_and_stale_generation(self):
        await self.client.close()
        for thread in ("first", "second"):
            webhooks.accept(self.db, self.config, thread, event(thread))
        self.db.execute("UPDATE outbox SET remote=id")
        self.db.execute("INSERT INTO delegations VALUES('first','human','old',NULL)")
        state.enqueue(self.db, "session:first", "work_log", "private")
        state.enqueue(self.db, "session:second", "board.start", "")
        self.db.execute(
            "UPDATE outbox SET due=? WHERE kind='work_log'", (time.time() + 60,)
        )

        def next_job():
            return self.db.execute(server.PENDING, (time.time(),)).fetchone()

        self.assertEqual(next_job()["kind"], "work_log")
        self.db.execute("UPDATE outbox SET held=1 WHERE kind='work_log'")
        self.assertIsNone(next_job())
        webhooks.accept(self.db, self.config, "third", event("third", "other"))
        self.assertEqual(next_job()["thread"], "third")
        self.db.execute("UPDATE outbox SET remote=id WHERE kind='thought'")
        self.db.execute("UPDATE delegations SET generation='new'")
        self.assertEqual(next_job()["thread"], "second")
        key = self.db.execute("SELECT id FROM outbox WHERE kind='work_log'").fetchone()[
            0
        ]
        with self.assertRaises(ValueError):
            recovery.recover(self.db, key)
        self.assertEqual(self.cli(key)[0]["status"], "inactive")


class Checkpoint(Example):
    async def test_lost_pairing_receipt_reuses_the_original_identity(self):
        names = set()

        async def register(path, record):
            self.assertEqual(record, {"cursor": 0})
            names.add(path.split("/")[1])
            raise ConnectionError("committed, receipt lost")

        ns = SimpleNamespace(
            read=AsyncMock(return_value=b'{"consumer":"ansi-linear","cursor":0}'),
            list=AsyncMock(return_value=names),
            call=AsyncMock(side_effect=register),
        )
        with self.assertRaisesRegex(ConnectionError, "receipt lost"):
            await journal.resume(self.db, ns)
        with closing(state.connect(self.root)) as reopened:
            self.assertEqual(await journal.resume(reopened, ns), 0)
            ns.call.assert_awaited_once()
            names.clear()
            with self.assertRaises(journal.Mismatch):
                await journal.resume(reopened, ns)
            ns.call.assert_awaited_once()

    async def test_legacy_pairing_checks_existing_inputs_before_adoption(self):
        await self.deliver(event())
        await self.activity("thought")
        self.db.execute("UPDATE inbox SET event='evt'")
        self.db.execute("UPDATE checkpoint SET seq=4")
        names = set()

        async def register(path, payload):
            if path == "journal/query":
                return b'{"id":"output","cursor":4}'
            name = path.split("/")[1]
            names.add(name)
            return json.dumps({"consumer": name, "cursor": 0}).encode()

        cursor = b'{"consumer":"ansi-linear","cursor":3}'
        ns = SimpleNamespace(
            read=AsyncMock(
                side_effect=[
                    cursor,
                    FileNotFoundError(),
                    cursor,
                    b'{"id":"evt","cursor":1}',
                ]
            ),
            list=AsyncMock(return_value=names),
            call=register,
        )
        with self.assertRaises(journal.Mismatch):
            await journal.resume(self.db, ns)
        self.assertFalse(names)
        self.assertEqual(
            self.db.execute("SELECT seq FROM journal_binding").fetchone()[0], 0
        )
        self.assertEqual(await journal.resume(self.db, ns), 3)
        self.assertEqual(len(names), 1)

    async def test_same_installation_rejects_a_short_or_divergent_journal(self):
        self.db.execute("UPDATE checkpoint SET seq=4")
        # A published input can be ahead of both cursors when the process dies.
        journal.remember(self.db, 5, "published")
        ns = SimpleNamespace(
            read=AsyncMock(return_value=b'{"consumer":"ansi-linear","cursor":3}'),
            list=paired(self.db),
            call=AsyncMock(
                side_effect=[
                    b"",
                    b'{"id":"fork","cursor":5}',
                    b'{"id":"published","cursor":5}',
                ]
            ),
        )
        for _ in range(2):
            with self.assertRaises(journal.Mismatch):
                await journal.resume(self.db, ns)
        self.assertEqual(await journal.resume(self.db, ns), 3)
        self.assertEqual(self.db.execute("SELECT seq FROM checkpoint").fetchone()[0], 4)

    async def test_v4_preserves_a_held_check_wait_and_withdrawal(self):
        old = self.root / "version4"
        old.mkdir()
        with closing(sqlite3.connect(old / "bridge.sqlite")) as db:
            db.row_factory = sqlite3.Row
            db.executescript(state.SCHEMA)
            state.migrate_deliveries(db)
            db.executescript("""
                ALTER TABLE outbox ADD COLUMN queued REAL;
                PRAGMA user_version=4;
                INSERT INTO threads VALUES('t','issue',1,0);
                INSERT INTO delegations VALUES('t','human','grant',NULL);
                INSERT INTO inbox(request,thread,actor,mode,activity,body,received)
                VALUES ('ask','t','human','delegate',NULL,'',0),
                       ('answer','t','human','checking','a','',1),
                       ('other','t','other','withdrawn','b','',2);
                UPDATE inbox SET event='evt', finished=1 WHERE request='ask';
                INSERT INTO executions VALUES('ask','run',1);
                INSERT INTO questions VALUES('ask','handle',NULL);
                INSERT INTO outbox(id,request,kind,body,due,position,generation,held,tries)
                VALUES ('op','answer','board.start','',0,1,'grant',1,6);
            """)
        for _ in range(2):
            with closing(state.connect(old)) as db:
                self.assertEqual(
                    tuple(
                        db.execute(
                            "SELECT mode,board_check FROM work_items WHERE request='answer'"
                        ).fetchone()
                    ),
                    ("advice", "held"),
                )
                self.assertEqual(
                    db.execute("SELECT tries FROM delivery_queue").fetchone()[0], 6
                )
                self.assertEqual(
                    db.execute("SELECT waiting FROM executions").fetchone()[0], 1
                )
                self.assertEqual(
                    db.execute(
                        "SELECT stopped FROM work_items WHERE request='other'"
                    ).fetchone()[0],
                    1,
                )

    async def test_v1_unsent_replies_are_checked_even_without_a_marker(self):
        old = self.root / "previous"
        old.mkdir()
        with closing(sqlite3.connect(old / "bridge.sqlite")) as db:
            db.executescript(state.SCHEMA)
            db.executescript("""
                PRAGMA user_version=1;
                INSERT INTO threads(thread,issue) VALUES('session','issue');
                INSERT INTO delegations VALUES('session','human','grant',NULL);
                INSERT INTO inbox(request,thread,actor,mode,body,received)
                    VALUES('request','session','human','delegate','',1);
                INSERT INTO outbox VALUES('sent','request','thought','','external',0,1,1);
                INSERT INTO outbox VALUES('reply','request','response','text',NULL,0,2,NULL);
                UPDATE checkpoint SET seq=9;
            """)
        for _ in range(2):
            with closing(state.connect(old)) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
                self.assertEqual(
                    db.execute("SELECT seq FROM checkpoint").fetchone()[0], 9
                )
                self.assertEqual(
                    [
                        tuple(r)
                        for r in db.execute(
                            "SELECT id,position,generation,remote FROM outbox ORDER BY position"
                        )
                    ],
                    [("sent", 1, "grant", "external"), ("reply", 2, "grant", None)],
                )
                self.assertEqual(state.pending(db, {"id": "reply"}), "Linear activity")
                state.enqueue(db, "request", "response", "duplicate")
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_journal_commit_and_both_sides_of_consumer_checkpoint(self):
        await self.client.close()
        db = self.db
        webhooks.accept(db, self.config, "initial", event())
        db.execute("UPDATE inbox SET event='evt',attempt='turn'")
        update = {
            "id": "saved-output",
            "cursor": 1,
            "type": "liaison.update",
            "source": "agent:liaison",
            "caused_by": "turn",
            "session_id": "agent/liaison/linear-org-issue",
            "payload": {"body": "answer"},
        }
        saved, afters, observed = 0, [], []

        async def read(path):
            self.assertEqual(path, "consumers/ansi-linear/cursor")
            return json.dumps({"consumer": "ansi-linear", "cursor": saved}).encode()

        async def records(path, *, after):
            self.assertEqual(path, "journal/stream")
            afters.append(after)
            if after == 0:
                yield update

        async def call(path, record):
            nonlocal saved
            if path == "journal/query":
                return json.dumps(update).encode()
            self.assertEqual(
                (path, record), ("consumers/ansi-linear/ctl", {"cursor": 1})
            )
            # The transaction must already be visible through a second connection.
            with closing(state.connect(self.root)) as other:
                self.assertEqual(
                    other.execute("SELECT seq FROM checkpoint").fetchone()[0], 1
                )
                observed.append(
                    other.execute(
                        "SELECT id FROM outbox WHERE kind='response'"
                    ).fetchone()[0]
                )
            if len(observed) == 1:
                raise ConnectionError("before saving the checkpoint")
            saved = 1
            raise ConnectionError("after saving the checkpoint")

        ns = SimpleNamespace(read=read, records=records, call=call, list=paired(db))

        async def restart(error):
            with (
                state.channel(self.root, "listener") as sock,
                self.assertRaises(ExceptionGroup) as raised,
            ):
                await listener.bridge(
                    self.root, db, SimpleNamespace(namespace=ns), sock
                )
            self.assertIsInstance(raised.exception.exceptions[0], error)

        db.execute("""CREATE TRIGGER cut AFTER INSERT ON outbox
            BEGIN SELECT RAISE(ABORT,'before local commit'); END""")
        await restart(sqlite3.IntegrityError)
        self.assertEqual(db.execute("SELECT seq FROM checkpoint").fetchone()[0], 0)
        self.assertFalse(observed)
        db.execute("DROP TRIGGER cut")
        await restart(ConnectionError)
        await restart(ConnectionError)
        await restart(ConnectionError)
        self.assertEqual(afters, [0, 0, 0, 1])
        self.assertEqual(len(observed), 2)
        self.assertEqual(*observed)
        self.assertEqual(
            db.execute("SELECT count(*) FROM outbox WHERE kind='response'").fetchone()[
                0
            ],
            1,
        )
        saved = 2
        with self.assertRaises(ConnectionError):
            await listener.resume(db, ns)


class BoardRecovery(Board, Example):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.setup_board()
        await self.deliver(event())
        await self.activity("thought")
        self.db.execute("UPDATE delegations SET generation='handoff-1'")
        self.db.execute("UPDATE inbox SET mode='delegate'")
        self.issue["state"] = self.states[2]
        self.lose_response = True

    async def test_lost_label_acknowledgement_keeps_ownership_across_restart(self):
        state.enqueue(self.db, "session:thread", "board.needs_input", "")
        state.wake(self.root, "writer")
        await wait_row(self.db, "SELECT 1 FROM outbox WHERE tries=1")
        await self.client.close()
        self.assertEqual(self.writes, [{"addedLabelIds": ["input"]}])
        self.assertIsNone(
            self.db.execute("SELECT owned_label FROM delegations").fetchone()[0]
        )
        await self.start_receiver()
        await wait_row(self.db, "SELECT 1 FROM delegations WHERE owned_label='input'")
        self.assertIsNone(self.db.execute("SELECT 1 FROM pending_writes").fetchone())
        state.enqueue(self.db, "session:thread", "board.resumed", "")
        state.wake(self.root, "writer")
        await wait_row(
            self.db,
            "SELECT 1 FROM outbox WHERE kind='board.resumed' AND remote='applied'",
        )
        self.assertEqual(
            self.writes, [{"addedLabelIds": ["input"]}, {"removedLabelIds": ["input"]}]
        )
        self.assertEqual(self.issue["labelIds"], ["existing"])

    async def test_human_override_holds_board_and_later_reply_without_another_write(
        self,
    ):
        state.enqueue(self.db, "session:thread", "board.ready", "")
        state.enqueue(self.db, "session:thread", "response", "ready")
        state.wake(self.root, "writer")
        await wait_row(self.db, "SELECT 1 FROM outbox WHERE tries=1")
        self.issue["state"] = {"id": "manual", "type": "started"}
        job = await wait_row(self.db, "SELECT * FROM outbox WHERE held")
        self.assertEqual(job["kind"], "board.ready")
        self.assertFalse(self.db.execute(inbox.NEXT).fetchone())
        self.assertFalse(self.received.qsize())
        self.assertEqual(self.writes, [{"stateId": "verify"}])
        self.assertEqual(self.issue["state"]["id"], "manual")
        self.issue["state"] = self.states[0]
        recovery.recover(self.db, job["id"])
        state.wake(self.root, "writer")
        self.assertEqual((await self.activity("response"))[0], "ready")
        self.assertEqual(len(self.writes), 1)


class LogRecovery(LogBoard, Example):
    async def test_unconfirmed_description_does_not_repeat_a_full_issue_edit(self):
        await self.setup_board(work_log=True)
        await self.deliver(event())
        await self.activity("thought")
        self.db.execute("UPDATE delegations SET generation='handoff-1'")
        self.db.execute("UPDATE inbox SET mode='delegate'")
        self.drop_edit = True
        self.overwrite_after_edit = self.issue["description"]
        state.enqueue(
            self.db, "session:thread", "work_log", json.dumps({"snapshot": PLAN})
        )
        state.enqueue(self.db, "session:thread", "response", "result")
        state.wake(self.root, "writer")
        job = await wait_row(self.db, "SELECT * FROM outbox WHERE held")
        self.assertEqual(job["kind"], "work_log")
        self.assertIsNone(self.db.execute(inbox.NEXT).fetchone())
        self.assertEqual(len(self.edits), 1)
        self.issue["description"] = self.edits[0]
        recovery.recover(self.db, job["id"])
        state.wake(self.root, "writer")
        self.assertEqual((await self.activity("response"))[0], "result")
        self.assertEqual(len(self.edits), 1)


class RuntimeDelivery(RuntimeExample):
    async def test_recover_committed_reply_after_listener_exit_before_wake(self):
        # Keep the receiver alive throughout. A process exit after SQLite
        # commit prevents both the datagram and the consumer acknowledgement.
        tools = self.root / "tools"
        tools.mkdir()
        cut = tools / "cut.py"
        cut.write_text("""
import os
from ansi_coworker.__main__ import main
from ansi_coworker.bridge import listener

collect = listener.collect
def interrupt(db, event):
    notify = collect(db, event)
    if notify and event["type"] == "liaison.update":
        os._exit(73)
    return notify
listener.collect = interrupt
main()
""")
        wrapper = tools / "ansi-coworker"
        wrapper.write_text(
            "#!/bin/sh\nexec "
            + shlex.join([sys.executable, "-I", str(cut)])
            + ' "$@"\n'
        )
        wrapper.chmod(0o755)
        with patch.object(state, "RESCAN_SECONDS", 60):
            await self.deliver(event())
            await self.activity("thought")
            with patch.dict(self.env, PATH=str(tools) + os.pathsep + self.env["PATH"]):
                async with self.runtime():
                    await wait_row(
                        self.db, "SELECT 1 FROM outbox WHERE kind='response'"
                    )
            async with self.runtime():
                await self.activity("response")
        self.assertEqual(self.turns, ["session:thread"])
        self.assertEqual(
            [p["content"]["type"] for p in self.calls], ["thought", "response"]
        )

    async def test_swapped_journal_refuses_new_work_until_original_returns(self):
        self.env["ANSI_SESSION_STORE"] = str(self.root / "original.sqlite")
        async with self.runtime():
            await self.deliver(event())
            await self.activity("thought")
            await self.activity("response")
        checkpoint = self.db.execute("SELECT seq FROM checkpoint").fetchone()[0]
        self.assertGreater(checkpoint, 0)
        with patch.dict(self.env, ANSI_SESSION_STORE=str(self.root / "empty.sqlite")):
            async with self.runtime():
                await wait_row(
                    self.db,
                    "SELECT 1 FROM listener_state WHERE phase='journal_mismatch'",
                )
                await self.deliver(event("other", "different"))
                await self.activity("thought", "other")
                report = await health.snapshot(self.db, self.root)
                self.assertIn("journal_mismatch", report["alerts"])
                self.assertEqual(report["journal"]["local"], checkpoint)
                self.assertEqual(report["work"]["pending_inbox"], 1)
                self.assertEqual(self.turns, ["session:thread"])
        async with self.runtime():
            await self.activity("response", "other")
            self.assertEqual((await health.snapshot(self.db, self.root))["alerts"], [])
        self.assertEqual(self.turns, ["session:thread", "session:other"])

    async def cursor(self):
        status = json.loads(await self.ansi("runtime", "status", "--json"))
        async with Runtime.connect("unix://" + status["socket"]) as runtime:
            return await listener.resume(self.db, runtime.namespace)

    async def test_restart_both_processes_after_remote_acceptance_before_local_receipt(
        self,
    ):
        await self.deliver(event())
        await self.activity("thought")
        await self.client.close()
        # Interrupt the real writer between deleting the send marker and
        # saving the receipt. No context manager or cleanup handler can run.
        interrupt = """
import os
from ansi_coworker.__main__ import main
from ansi_coworker.bridge import linear, state

linear.API = os.environ["LOOPBACK_API"]
finish = state.finish_write

def cut(db, job):
    finish(db, job)
    if job["kind"] == "response":
        os._exit(73)

state.finish_write = cut
main()
"""
        async with self.runtime():
            writer = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                interrupt,
                "serve",
                "--port",
                "0",
                env={
                    **self.env,
                    "LOOPBACK_API": str(self.api.make_url("")).rstrip("/"),
                    "LINEAR_CLIENT_ID": self.config.client,
                    "LINEAR_CLIENT_SECRET": self.config.secret,
                    "LINEAR_WEBHOOK_SECRET": self.config.signing,
                    "LINEAR_REDIRECT_URI": self.config.redirect,
                    "LINEAR_TEAM_ID": self.config.team,
                    "LINEAR_ACTOR_IDS": "human",
                },
            )
            try:
                self.assertEqual(await asyncio.wait_for(writer.wait(), 10), 73)
            finally:
                if writer.returncode is None:
                    writer.kill()
                    await writer.wait()
            _, key, _ = self.received.get_nowait()
            cursor = await self.cursor()
            self.assertGreater(cursor, 0)
        self.assertEqual(recovery.inspect(self.db, key)[0]["status"], "unconfirmed")
        self.db.close()
        self.db = state.connect(self.root)
        self.addCleanup(self.db.close)
        async with self.runtime():
            await self.start_receiver()
            await wait_row(
                self.db,
                "SELECT 1 FROM outbox WHERE kind='response' AND remote IS NOT NULL",
            )
            self.assertGreaterEqual(await self.cursor(), cursor)
            await self.deliver(event())
            await self.deliver(event(prompt="answer"))
            self.assertIn("no newline", (await self.activity("response"))[0])
        self.assertEqual(self.activity_reads, [key])
        self.assertEqual(self.turns, ["session:thread", "prompt:answer"])
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(recovery.inspect(self.db), [])

    async def test_idle_traffic_and_local_timer(self):
        with (
            observe(self) as mark,
            self.assertLogs("ansi_coworker.bridge", level="INFO") as logs,
        ):
            async with self.runtime():
                self.db.execute("UPDATE installation SET expires=0")
                state.wake(self.root, "writer")
                await asyncio.sleep(1.1)
                mark("webhook")
                self.fail_once = True
                await self.deliver(event())
                await self.activity("thought")
                await self.activity("response")
                mark("idle")
                await asyncio.sleep(1.1)
            self.assertEqual(len(self.tokens), 2)
        self.assertTrue(any("Refreshing Linear token" in line for line in logs.output))
        self.assertTrue(any("Local retry timer" in line for line in logs.output))
