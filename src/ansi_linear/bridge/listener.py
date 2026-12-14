"""Trusted ansi listener. Only host state can choose a destination."""

import asyncio
import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from ansi import ProtocolError, Runtime

from . import cancellation, checkpoints, patches, projects, questions, state, turns

logger = logging.getLogger(__name__)
CONSUMER = "ansi-linear"
RUNTIME_EVENTS = turns.LIFECYCLE | {
    "runtime.wait.created",
    "runtime.wait.matched",
    "runtime.wait.timed_out",
    "runtime.wait.cancelled",
    "runtime.attempt.completed",
}

NEXT = """
SELECT i.*, org, team, EXISTS (
    SELECT 1 FROM project_drafts d WHERE d.request=i.request
) AS can_propose_project,
    i.mode='advice' AND EXISTS (
        SELECT 1 FROM delegations d JOIN workflow WHERE d.thread=i.thread AND d.actor=i.actor
        AND (i.activity IS NULL OR EXISTS (
            SELECT 1 FROM inbox first WHERE first.thread=i.thread
            AND first.activity IS NULL AND first.mode='delegate'))
    ) AND NOT EXISTS (
        SELECT 1 FROM outbox o WHERE o.request=i.request AND o.kind='board.start'
    ) AS check_board
FROM work_items i JOIN installation
WHERE access IS NOT NULL AND started=1 AND stopped=0 AND event IS NULL
AND i.mode IN ('advice','delegate','github','worker','result')
AND NOT EXISTS (SELECT 1 FROM blocked_threads b WHERE b.thread=i.thread)
-- Serialize revisions behind their correlated result, even during a restart.
AND (i.mode IN ('worker','result') OR (
    NOT EXISTS (SELECT 1 FROM patch_jobs j WHERE j.thread=i.thread
                AND j.stage NOT IN ('done','ci','superseded','cancelled'))
    AND NOT EXISTS (SELECT 1 FROM outbox o JOIN inbox b USING(request)
        WHERE b.thread=i.thread AND o.kind='work.start' AND o.remote IS NULL)))
-- A second delegated task cannot replace an unanswered wait in this
-- shared issue session. Mentions and feedback are still runnable.
AND NOT (i.mode='delegate' AND EXISTS (
    SELECT 1 FROM questions q JOIN work_items asker USING(request)
    WHERE q.reply IS NULL AND asker.stopped=0 AND asker.issue=i.issue
    AND asker.thread!=i.thread))
AND NOT EXISTS (
    SELECT 1 FROM inbox busy JOIN threads b USING(thread)
    WHERE b.issue=i.issue AND busy.finished=0 AND busy.mode!='worker'
    AND (busy.event IS NOT NULL OR (busy.mode='checking' AND b.stopped=0)))
AND (activity IS NULL OR EXISTS (
    SELECT 1 FROM inbox original WHERE original.thread=i.thread
    AND original.mode IN ('advice','delegate') AND original.activity IS NULL AND original.event IS NOT NULL))
ORDER BY i.sequence LIMIT 1
"""


async def publish(db, runtime, row):
    # Reserve the cancellation target before crossing the socket. A stop
    # can race the publish or arrive after a lost receipt and process crash.
    with state.transaction(db):
        if not db.execute(
            """SELECT 1 FROM work_items JOIN installation
            WHERE request=? AND stopped=0 AND access IS NOT NULL
            AND thread NOT IN (SELECT thread FROM blocked_threads)""",
            (row["request"],),
        ).fetchone():
            return
        db.execute(
            "INSERT OR IGNORE INTO executions(request) VALUES(?)", (row["request"],)
        )
    payload = {
        "organization_id": row["org"],
        "team_id": row["team"],
        "issue_id": row["issue"],
        "agent_session_id": row["thread"],
        "request_id": row["request"],
        "body": row["body"],
        "mode": row["mode"],
        "can_propose_project": bool(row["can_propose_project"]),
    }
    if row["mode"] in ("worker", "result"):
        kind = "packing.request" if row["mode"] == "worker" else "work.finished"
        payload = json.loads(row["body"])
        payload.update(
            organization_id=row["org"],
            issue_id=row["issue"],
            agent_session_id=row["thread"],
            request_id=row["request"],
        )
    elif row["mode"] == "github":
        kind = "github.feedback"
        payload.update(json.loads(row["feedback"]))
    else:
        kind = "linear.reply" if row["activity"] else "linear.request"
        payload["actor_id"] = row["actor"]
        if phase := patches.phase(db, row):
            payload["sample_patch"] = phase
        if repo := os.getenv("ANSI_LINEAR_GITHUB_REPO"):
            payload["github_repo"] = repo
        if row["activity"]:
            payload["activity_id"] = row["activity"]
            if row["mode"] == "delegate":
                summary = checkpoints.previous(db, row["thread"])
                if summary and len(json.dumps(summary)) < 7000:
                    payload["previous_work_log"] = summary
                payload.update(
                    questions.prior_context(
                        db, row, len(json.dumps(payload.get("previous_work_log")))
                    )
                )
    receipt = await runtime.publish(
        kind,
        payload,
        idempotency_key=f"linear:{row['org']}:{row['request']}",
    )
    db.execute(
        "UPDATE inbox SET event=? WHERE request=?",
        (receipt["event_id"], row["request"]),
    )


def collect(db, event):
    """Checkpoint in the same commit as the mapping or pending activity."""
    with state.transaction(db):
        changed = db.execute(
            "UPDATE checkpoint SET seq=? WHERE seq<?",
            (event["cursor"], event["cursor"]),
        )
        if not changed.rowcount:
            return False
        db.execute("UPDATE listener_state SET last_event=?", (time.time(),))
        kind = event["type"]
        proposal = kind == "packing.proposal" and event["source"] == "agent:packer"
        update = proposal or (
            kind == "liaison.update" and event["source"] == "agent:liaison"
        )
        if not update and (event["source"] != "ansi" or kind not in RUNTIME_EVENTS):
            return False
        # Outputs and waits belong to the completed attempt. Queue events
        # reference the input, possibly wrapped by a matched native wait.
        cause = event.get("caused_by")
        if update or kind == "runtime.wait.created":
            parent = "attempt=?"
        elif kind in ("runtime.wait.cancelled", "runtime.wait.timed_out"):
            parent = "request IN (SELECT request FROM native_waits WHERE event=?)"
        else:
            parent = "(event=?1 OR matched=?1)"
            if kind == "runtime.queue_item.cancelled":
                # A queued cancellation can be caused by a cancel request.
                cause = event.get("payload", {}).get("event_id", cause)
        row = db.execute(
            f"""SELECT i.*, org, access IS NOT NULL AS enabled
                        FROM work_items i JOIN installation
                        WHERE {parent}
                        AND CASE WHEN i.mode='worker' THEN 'agent/packer/packing-' || substr(request,8)
                            ELSE 'agent/liaison/linear-' || org || '-' || issue END = ?""",
            (cause, event.get("session_id")),
        ).fetchone()
        if not row or (update and proposal != (row["mode"] == "worker")):
            return False
        request = row["request"]
        if kind == "runtime.attempt.started":
            db.execute(
                "UPDATE executions SET run=? WHERE request=?",
                (event.get("run_id"), request),
            )
        if row["stopped"] or not row["enabled"]:
            # Only cancellation.drain retires stopped executions and wakes
            # their receipts, even if a late result wins the race to this lock.
            return False
        if kind in turns.LIFECYCLE:
            return turns.observe(db, row, event)
        if kind in ("runtime.wait.cancelled", "runtime.wait.timed_out"):
            db.execute(
                "DELETE FROM executions WHERE waiting=1 AND request=?", (request,)
            )
            db.execute(
                "DELETE FROM questions WHERE request=? AND reply IS NULL", (request,)
            )
            db.execute(
                "UPDATE turns SET phase='cancelled',deadline=NULL WHERE request=?",
                (request,),
            )
            return False
        if db.execute(
            "SELECT 1 FROM turns WHERE request=? AND phase IN ('failed','cancelled')",
            (request,),
        ).fetchone():
            return False
        if kind == "runtime.wait.created":
            db.execute("UPDATE executions SET waiting=1 WHERE request=?", (request,))
            db.execute(
                """INSERT INTO native_waits SELECT ?,request FROM executions
                WHERE request=? AND waiting=1""",
                (event["id"], request),
            )
            return False
        if kind == "runtime.wait.matched":
            if not questions.match_reply(db, row, event):
                turns.finish(db, request)
                return False
            db.execute(
                """DELETE FROM executions WHERE waiting=1 AND request IN
                (SELECT request FROM questions WHERE reply=?)""",
                (request,),
            )
            db.execute(
                """UPDATE turns SET phase='completed',deadline=NULL WHERE request IN
                (SELECT request FROM questions WHERE reply=?)""",
                (request,),
            )
            db.execute(
                "UPDATE inbox SET matched=? WHERE request=?", (event["id"], request)
            )
            return False
        if kind == "runtime.attempt.completed":
            questions.record_turn(db, row, event)
            if event.get("payload", {}).get("result", {}).get("wait_requests"):
                db.execute(
                    "UPDATE executions SET waiting=1 WHERE request=?", (request,)
                )
            else:
                db.execute(
                    """DELETE FROM executions WHERE request=? AND request IN
                    (SELECT request FROM inbox WHERE finished=1)""",
                    (request,),
                )
            return False
        db.execute("DELETE FROM executions WHERE request=? AND waiting=0", (request,))
        db.execute("UPDATE inbox SET finished=1 WHERE request=?", (request,))
        if row["mode"] == "worker":
            patches.proposal(db, row, event.get("payload"))
            return True
        if row["mode"] == "result":
            patches.handoff(db, row, event.get("payload"))
            return True
        data = event["payload"]
        if (
            not isinstance(data, dict)
            or set(data)
            not in (
                {"body"},
                {"body", "project"},
                {"body", "outcome"},
                {"body", "outcome", "work_log"},
                {"body", "outcome", "empty"},
                {"body", "outcome", "empty", "work_log"},
            )
            or not isinstance(data["body"], str)
            or not data["body"].strip()
            or len(data["body"]) > 8000
        ):
            return False
        outcome = data.get("outcome")
        if row["mode"] == "delegate" and outcome == "question":
            if db.execute(
                "SELECT 1 FROM questions WHERE request=?", (request,)
            ).fetchone():
                body = checkpoints.queue(db, row, data)
                if patches.phase(db, row):
                    policy = db.execute("SELECT repo FROM draft_policy").fetchone()
                    if policy:
                        body += f"\n\nAfter you confirm, this project publishes the tested files to `{policy['repo']}` as a draft PR."
                state.enqueue(db, request, "board.needs_input", "")
                state.enqueue(db, request, "elicitation", body)
            else:
                state.enqueue(
                    db,
                    request,
                    "error",
                    "I couldn’t save my question. Please ask me to retry in this thread.",
                )
        elif outcome == "implement":
            patches.request_change(db, row, data)
        elif patches.phase(db, row) and outcome == "ready":
            state.enqueue(
                db,
                request,
                "error",
                "A tested patch is required for review in this project. Reply to continue the sample task.",
            )
        elif row["mode"] == "delegate" and (
            outcome == "ready" or (outcome == "resumed" and row["matched"])
        ):
            body = checkpoints.queue(db, row, data)
            state.enqueue(db, request, "board." + outcome, "")
            state.enqueue(db, request, "response", body)
        elif "project" not in data:
            state.enqueue(db, request, "response", data["body"])
        elif not projects.propose(db, request, data["project"], data["body"]):
            state.enqueue(
                db,
                request,
                "error",
                "I couldn’t prepare this draft. Check project access or ask for a new draft.",
            )
        return True


def cursor_value(receipt):
    try:
        result = json.loads(receipt)
        value = result["cursor"]
        if result["consumer"] == CONSUMER and type(value) is int and value >= 0:
            return value
    except (ValueError, KeyError, TypeError):
        pass
    raise ConnectionError("Invalid ansi consumer checkpoint")


async def resume(db, namespace):
    cursor = cursor_value(await namespace.read(f"consumers/{CONSUMER}/cursor"))
    if cursor > db.execute("SELECT seq FROM checkpoint").fetchone()[0]:
        logger.error("ansi consumer is ahead of local state. Check the paired backups.")
        raise ConnectionError("Missing local journal history")
    return cursor


async def acknowledge(namespace, cursor):
    receipt = await namespace.call(f"consumers/{CONSUMER}/ctl", {"cursor": cursor})
    if cursor_value(receipt) != cursor:
        raise ConnectionError("Unexpected ansi consumer checkpoint")


async def journal_head(namespace):
    """A local snapshot for an operator check or an expired silence deadline."""
    data = await namespace.call("journal/query", {"newest_first": True, "limit": 1})
    if not data.strip():
        return 0
    try:
        cursor = json.loads(data)["cursor"]
        if type(cursor) is int and cursor >= 0:
            return cursor
    except (ValueError, KeyError, TypeError):
        pass
    raise ConnectionError("Invalid ansi journal head")


async def bridge(root, db, runtime, sock):
    # Recover an ambiguous publish before replaying its completion. Block the
    # stream during subsequent publishes until we know the durable event ID.
    lock = asyncio.Lock()
    changed = asyncio.Event()
    tests = {}
    cursor = await resume(db, runtime.namespace)

    async def drain():
        async with lock:
            await patches.schedule(db, root, group, tests)
            await cancellation.drain(db, runtime, root)
            while row := db.execute(NEXT).fetchone():
                # Only request a transition when this turn is runnable. The
                # receiver verifies delegation and holds the app credentials.
                if row["check_board"]:
                    with state.transaction(db):
                        db.execute(
                            "UPDATE inbox SET mode='checking' WHERE request=?",
                            (row["request"],),
                        )
                        state.enqueue(db, row["request"], "board.start", "")
                    state.wake(root, "writer")
                    continue
                await publish(db, runtime, row)

    async def receive():
        while True:
            await state.wait(sock)
            await drain()

    async def deadlines():
        while True:
            changed.clear()
            due = db.execute("SELECT min(deadline) FROM turns").fetchone()[0]
            if due is None:
                await changed.wait()
                continue
            if due > time.time():
                try:
                    async with asyncio.timeout(due - time.time()):
                        await changed.wait()
                except TimeoutError:
                    pass
                continue
            # An expired timer can be restored before its committed output has
            # replayed. Catch up to one fixed snapshot, even on a busy runtime.
            cutoff = time.time()
            head = await journal_head(runtime.namespace)
            while db.execute("SELECT seq FROM checkpoint").fetchone()[0] < head:
                changed.clear()
                await changed.wait()
            async with lock:
                if turns.settle(db, cutoff):
                    state.wake(root, "writer")
            await drain()

    async def tail():
        async for event in runtime.namespace.records("journal/stream", after=cursor):
            async with lock:
                if collect(db, event):
                    state.wake(root, "writer")
                changed.set()
            # A disconnect here replays from ansi. The local high-water mark
            # and outbox were committed together, so replay only repeats ctl.
            await acknowledge(runtime.namespace, event["cursor"])
            if event["type"] in (
                "liaison.update",
                "packing.proposal",
                "runtime.wait.matched",
                "runtime.wait.cancelled",
                "runtime.wait.timed_out",
                "runtime.attempt.completed",
                "runtime.attempt.cancelled",
                "runtime.queue_item.cancelled",
                "runtime.queue_item.dead_lettered",
            ):
                await drain()
        raise ConnectionError("ansi journal stream closed")

    async with asyncio.TaskGroup() as group:
        await drain()
        db.execute(
            "UPDATE listener_state SET phase='connected',connected=?", (time.time(),)
        )
        group.create_task(receive())
        group.create_task(tail())
        group.create_task(deadlines())


async def listen():
    socket = os.getenv("ANSI_9P_SOCKET", "")
    if not Path(socket).is_absolute():
        raise ValueError("start the listener through ansi runtime serve")
    if os.getenv("ANSI_LINEAR_WORKSPACE") != str(Path.cwd().resolve()):
        return
    root = state.directory()
    with closing(state.connect(root)) as db, state.channel(root, "listener") as sock:
        db.execute(
            """INSERT INTO listener_state(singleton,phase,socket) VALUES(1,'starting',?)
            ON CONFLICT(singleton) DO UPDATE SET phase='starting',socket=excluded.socket""",
            (socket,),
        )
        while True:
            try:
                async with Runtime.connect("unix://" + socket) as runtime:
                    await bridge(root, db, runtime, sock)
            except (
                OSError,
                ProtocolError,
                RuntimeError,
                sqlite3.Error,
                ExceptionGroup,
                asyncio.IncompleteReadError,
            ):
                db.execute("UPDATE listener_state SET phase='disconnected'")
                logger.warning("Listener disconnected. Replaying from checkpoint.")
                await asyncio.sleep(2)
