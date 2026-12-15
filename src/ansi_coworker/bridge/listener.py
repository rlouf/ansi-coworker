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
from jsonschema import Draft202012Validator

from ..contracts import UPDATE
from . import (
    cancellation,
    checkpoints,
    github,
    inbox,
    journal,
    projects,
    questions,
    repositories,
    specialist,
    state,
    turns,
)
from .journal import acknowledge, journal_head, resume

logger = logging.getLogger(__name__)
UPDATE_VALIDATOR = Draft202012Validator(UPDATE)
SPECIALIST_VALIDATOR = (
    Draft202012Validator(specialist.extend(UPDATE)) if specialist else None
)


async def publish(db, runtime, row):
    if specialist and row["mode"] in specialist.EVENTS:
        kind, payload = specialist.event(row)
    else:
        kind, payload = conversation(db, row)
    # Apply the authenticated destination last for every event type.
    payload.update(
        organization_id=row["org"],
        issue_id=row["issue"],
        agent_session_id=row["thread"],
        request_id=row["request"],
    )
    receipt = await runtime.publish(
        kind,
        payload,
        idempotency_key=f"linear:{row['org']}:{row['request']}",
    )
    with state.transaction(db):
        inbox.published(db, row["request"], receipt["event_id"])
        journal.remember(db, receipt["cursor"], receipt["event_id"])
        turns.transition(db, row["request"], "published")


def conversation(db, row):
    payload = {
        "team_id": row["team"],
        "body": row["body"],
        "mode": row["mode"],
        "can_propose_project": bool(row["can_propose_project"]),
    }
    if row["mode"] == "github":
        payload.update(json.loads(row["feedback"]))
        return "github.feedback", payload

    kind = "linear.reply" if row["activity"] else "linear.request"
    payload["actor_id"] = row["actor"]
    if specialist:
        specialist.describe(db, row, payload)
    if repo := os.getenv("ANSI_LINEAR_GITHUB_REPO"):
        payload["github_repo"] = repo
        if repo.endswith("/*"):
            grant = db.execute(
                "SELECT repo FROM repo_grants WHERE request=?", (row["request"],)
            ).fetchone()
            if grant:
                payload["pr_target"] = grant["repo"]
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
    return kind, payload


def collect(db, event):
    """Checkpoint in the same commit as the mapping or pending activity."""
    with state.transaction(db):
        changed = db.execute(
            "UPDATE checkpoint SET seq=? WHERE seq<?",
            (event["cursor"], event["cursor"]),
        )
        if not changed.rowcount:
            return False
        journal.remember(db, event["cursor"], event["id"])
        db.execute("UPDATE listener_state SET last_event=?", (time.time(),))
        row = turns.correlate(db, event)
        if row is None:
            return False
        return turns.advance(db, row, event, respond)


def respond(db, row, event):
    """Translate a correlated agent result into ordered, authorized effects."""
    request = row["request"]
    if specialist and row["mode"] in specialist.EVENTS:
        specialist.complete(db, row, event.get("payload"))
        return True
    data = event.get("payload")
    if not UPDATE_VALIDATOR.is_valid(data) and not (
        SPECIALIST_VALIDATOR and SPECIALIST_VALIDATOR.is_valid(data)
    ):
        return False
    outcome = data.get("outcome")
    if (url := github.draft_url(db, request)) and url not in data["body"]:
        data["body"] = f"Draft PR {url}\n\n" + data["body"][:7700]
    if row["mode"] == "github" and (receipt := github.revision_receipt(db, request)):
        data["body"] = receipt + "\n\n" + data["body"][:7700]
    if row["mode"] == "delegate" and outcome == "question":
        if not db.execute(
            "SELECT 1 FROM questions WHERE request=?", (request,)
        ).fetchone():
            return questions.retry(db, request)
        body = checkpoints.queue(db, row, data)
        state.enqueue(db, request, "board.needs_input", "")
        if specialist:
            body = specialist.question(db, row, body)
        state.enqueue(db, request, "elicitation", body)
    elif specialist and specialist.handle_update(db, row, data):
        return True
    elif row["mode"] == "delegate" and (
        outcome == "ready" or (outcome == "resumed" and row["matched"])
    ):
        body = checkpoints.queue(db, row, data)
        state.enqueue(db, request, "board." + outcome, "")
        state.enqueue(db, request, "response", body)
    elif row["mode"] == "delegate" and outcome is None and "work_log" in data:
        # A progress report is not permission to move the issue to review.
        state.enqueue(db, request, "response", checkpoints.queue(db, row, data))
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


async def bridge(root, db, runtime, sock):
    # Recover an ambiguous publish before replaying its completion. Block the
    # stream during subsequent publishes until we know the durable event ID.
    lock = asyncio.Lock()
    changed = asyncio.Event()
    tests = {}
    cursor = await resume(db, runtime.namespace)
    # A previous listener can exit after committing and before notifying the
    # still-running writer. Replay skips that record, so signal it here too.
    if db.execute("SELECT 1 FROM delivery_queue LIMIT 1").fetchone():
        state.wake(root, "writer")

    async def drain():
        async with lock:
            if specialist:
                await specialist.schedule(db, root, group, tests)
            await cancellation.drain(db, runtime, root)
            repositories.cleanup(root, db)
            while row := inbox.claim(db):
                if row["check_board"]:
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
                specialist.OUTPUT if specialist else None,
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
            except journal.Mismatch:
                with state.transaction(db):
                    db.execute("UPDATE journal_binding SET blocked=1")
                    db.execute("UPDATE listener_state SET phase='journal_mismatch'")
                logger.error(journal.RESTORE)
                # Keep the diagnostic visible until the operator stops the
                # services. Never reset, acknowledge or publish on this pair.
                await asyncio.Event().wait()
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
