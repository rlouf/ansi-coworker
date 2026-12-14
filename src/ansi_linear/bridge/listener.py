"""Trusted ansi listener. Only host state can choose a destination."""

import asyncio
import json
import logging
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from ansi import ProtocolError, Runtime

from . import cancellation, checkpoints, patches, projects, questions, state

logger = logging.getLogger(__name__)
CONSUMER = "ansi-linear"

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
                AND j.stage NOT IN ('done','ci','superseded'))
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
        kind = event["type"]
        proposal = kind == "packing.proposal" and event["source"] == "agent:packer"
        update = proposal or (
            kind == "liaison.update" and event["source"] == "agent:liaison"
        )
        if not update and (
            event["source"] != "ansi"
            or kind
            not in (
                "runtime.wait.matched",
                "runtime.attempt.started",
                "runtime.attempt.cancelled",
                "runtime.attempt.completed",
                "runtime.queue_item.dead_lettered",
            )
        ):
            return False
        # A matched wait wraps the reply in a new input event. Both paths
        # must lead back to the original authenticated request.
        parent = "attempt=?" if update else "(event=?1 OR matched=?1)"
        row = db.execute(
            f"""SELECT i.*, org, access IS NOT NULL AS enabled
                        FROM work_items i JOIN installation
                        WHERE {parent}
                        AND CASE WHEN i.mode='worker' THEN 'agent/packer/packing-' || substr(request,8)
                            ELSE 'agent/liaison/linear-' || org || '-' || issue END = ?""",
            (event.get("caused_by"), event.get("session_id")),
        ).fetchone()
        if not row or (update and proposal != (row["mode"] == "worker")):
            return False
        request = row["request"]
        if kind == "runtime.attempt.started":
            db.execute(
                "UPDATE executions SET run=? WHERE request=?",
                (event.get("run_id"), request),
            )
            return False
        if row["stopped"]:
            # Only cancellation.drain retires stopped executions and wakes
            # their receipts, even if a late result wins the race to this lock.
            return False
        if kind == "runtime.wait.matched":
            db.execute(
                """DELETE FROM executions WHERE waiting=1 AND request IN
                (SELECT request FROM questions WHERE handle=?)""",
                (event.get("payload", {}).get("handle"),),
            )
            if not questions.match_reply(db, row, event):
                db.execute("UPDATE inbox SET finished=1 WHERE request=?", (request,))
                db.execute("DELETE FROM executions WHERE request=?", (request,))
                return False
            db.execute(
                "UPDATE inbox SET matched=? WHERE request=?", (event["id"], request)
            )
            return False
        if kind == "runtime.attempt.completed":
            questions.record_turn(db, row, event)
            if row["mode"] in ("worker", "result"):
                if db.execute(
                    "SELECT finished FROM inbox WHERE request=?", (request,)
                ).fetchone()[0]:
                    db.execute("DELETE FROM executions WHERE request=?", (request,))
                    if row["mode"] == "worker":
                        patches.proposal(db, row, None)
                    else:
                        patches.handoff(db, row, None)
                    return True
                return False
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
        if not row["enabled"]:
            return False
        if row["mode"] == "worker":
            patches.proposal(db, row, event.get("payload") if proposal else None)
            return True
        if row["mode"] == "result":
            patches.handoff(db, row, event.get("payload") if update else None)
            return True
        if kind == "runtime.attempt.cancelled":
            return False
        if update:
            data = event["payload"]
            if (
                set(data)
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
        else:
            state.enqueue(
                db,
                request,
                "error",
                "I couldn’t finish this answer. Please ask the operator to check ansi.",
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


async def bridge(root, db, runtime, sock):
    # Recover an ambiguous publish before replaying its completion. Block the
    # stream during subsequent publishes until we know the durable event ID.
    lock = asyncio.Lock()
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

    async def tail():
        async for event in runtime.namespace.records("journal/stream", after=cursor):
            async with lock:
                if collect(db, event):
                    state.wake(root, "writer")
            # A disconnect here replays from ansi. The local high-water mark
            # and outbox were committed together, so replay only repeats ctl.
            await acknowledge(runtime.namespace, event["cursor"])
            if event["type"] in (
                "liaison.update",
                "packing.proposal",
                "runtime.wait.matched",
                "runtime.attempt.completed",
                "runtime.attempt.cancelled",
                "runtime.queue_item.dead_lettered",
            ):
                await drain()
        raise ConnectionError("ansi journal stream closed")

    async with asyncio.TaskGroup() as group:
        await drain()
        group.create_task(receive())
        group.create_task(tail())


async def listen():
    socket = os.getenv("ANSI_9P_SOCKET", "")
    if not Path(socket).is_absolute():
        raise ValueError("start the listener through ansi runtime serve")
    if os.getenv("ANSI_LINEAR_WORKSPACE") != str(Path.cwd().resolve()):
        return
    root = state.directory()
    with closing(state.connect(root)) as db, state.channel(root, "listener") as sock:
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
                logger.warning("Listener disconnected. Replaying from checkpoint.")
                await asyncio.sleep(2)
