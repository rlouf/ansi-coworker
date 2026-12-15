"""Host-owned turn outcomes. Provider diagnostics never become activity text."""

import logging
import time

from . import inbox, questions, specialist, state

LOG = logging.getLogger(__name__)
GRACE_SECONDS = 5

LIFECYCLE = {
    "runtime.queue_item.available",
    "runtime.queue_item.claimed",
    "runtime.queue_item.completed",
    "runtime.queue_item.dead_lettered",
    "runtime.queue_item.cancelled",
    "runtime.attempt.started",
    "runtime.attempt.failed",
    "runtime.attempt.cancelled",
}


RUNTIME_EVENTS = LIFECYCLE | {
    "runtime.wait.created",
    "runtime.wait.matched",
    "runtime.wait.timed_out",
    "runtime.wait.cancelled",
    "runtime.attempt.completed",
}


# A terminal queue record can still leave a grace period or a human wait.
# Only their resolution can advance those states. Final outcomes are absorbing.
FINAL = {"completed", "failed", "cancelled"}
ACTIVE = {"published", "queued", "running", "retrying"}


def transition(
    db,
    request,
    phase,
    *,
    queue=None,
    attempts=0,
    retry_at=None,
    terminal=None,
    reason=None,
):
    """The sole writer of the turn phase and its timers, inside the caller's commit."""
    if phase not in ACTIVE | FINAL | {"settling", "waiting"}:
        raise ValueError("Unknown turn phase")
    if (reason is not None) != (phase == "failed") or (
        retry_at is not None and phase != "retrying"
    ):
        raise ValueError("Invalid turn disposition")
    now = time.time()
    deadline = now + GRACE_SECONDS if phase == "settling" else None
    db.execute(
        """INSERT INTO turns(request,phase,queue_id,attempts,retry_at,terminal,reason,deadline,updated)
           VALUES(?,?,?,?,?,?,?,?,?)
           ON CONFLICT(request) DO UPDATE SET
             phase=excluded.phase, queue_id=coalesce(excluded.queue_id,turns.queue_id),
             attempts=max(turns.attempts,excluded.attempts), retry_at=excluded.retry_at,
             terminal=coalesce(excluded.terminal,turns.terminal), reason=excluded.reason,
             deadline=excluded.deadline, updated=excluded.updated
           WHERE turns.phase NOT IN ('completed','failed','cancelled')
             AND excluded.phase!='published'
             AND (turns.phase NOT IN ('waiting','settling')
                  OR excluded.phase IN ('completed','failed','cancelled')
                  OR (turns.phase='settling' AND excluded.phase='waiting'))""",
        (request, phase, queue, attempts, retry_at, terminal, reason, deadline, now),
    )


def correlate(db, event):
    """Resolve the causal request, checking its exact session and producer."""
    kind = event["type"]
    proposal = bool(
        specialist
        and kind == specialist.OUTPUT
        and event["source"] == "agent:" + specialist.AGENT
    )
    update = proposal or (
        kind == "liaison.update" and event["source"] == "agent:liaison"
    )
    if not update and (event["source"] != "ansi" or kind not in RUNTIME_EVENTS):
        return None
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
        f"""SELECT i.*, org, access IS NOT NULL AS enabled, t.phase, t.queue_id, t.terminal
                    FROM work_items i JOIN installation LEFT JOIN turns t USING(request)
                    WHERE {parent}
                    AND CASE WHEN i.mode='worker' THEN ? || substr(request,8)
                        ELSE 'agent/liaison/linear-' || org || '-' || issue END = ?""",
        (
            cause,
            specialist.SESSION if specialist else None,
            event.get("session_id"),
        ),
    ).fetchone()
    if (
        not row
        or row["phase"] in FINAL
        or (update and proposal != (row["mode"] == "worker"))
    ):
        return None
    request = row["request"]
    if kind == "runtime.attempt.started":
        db.execute(
            "UPDATE executions SET run=? WHERE request=?",
            (event.get("run_id"), request),
        )
    if row["stopped"] or not row["enabled"]:
        # Only cancellation.drain retires stopped executions and wakes
        # their receipts, even if a late result wins the race to this lock.
        return None
    return row


def advance(db, row, event, respond):
    """Apply one fact inside the listener's checkpoint transaction.

    The return value tells the listener whether the receiver has work to do.
    A published question finishes the turn but retains its cancellation handle.
    """
    request = row["request"]
    kind = event["type"]
    if kind in LIFECYCLE:
        return observe_queue(db, row, event)
    if kind in ("runtime.wait.cancelled", "runtime.wait.timed_out"):
        db.execute("DELETE FROM executions WHERE waiting=1 AND request=?", (request,))
        db.execute(
            "DELETE FROM questions WHERE request=? AND reply IS NULL", (request,)
        )
        transition(db, request, "cancelled")
        return False
    if kind == "runtime.wait.created":
        db.execute(
            """INSERT INTO native_waits SELECT ?,request FROM executions
            WHERE request=? AND waiting=1""",
            (event["id"], request),
        )
        return False
    if kind == "runtime.wait.matched":
        if not match_reply(db, row, event):
            finish(db, request)
            if row["mode"] == "delegate" and row["activity"]:
                return questions.retry(db, request)
            return False
        prior = db.execute(
            "SELECT request FROM questions WHERE reply=?", (request,)
        ).fetchone()[0]
        inbox.release(db, prior)
        transition(db, prior, "completed")
        db.execute("UPDATE inbox SET matched=? WHERE request=?", (event["id"], request))
        return False
    if kind == "runtime.attempt.completed":
        return record_turn(db, row, event)
    finish(db, request, keep_wait=True)
    return respond(db, row, event)


def record_turn(db, row, event):
    """The completed attempt commits the wait and its structured output together."""
    result = event.get("payload", {}).get("result", {})
    output = specialist.OUTPUT if row["mode"] == "worker" else "liaison.update"
    updates = [
        p["payload"]
        for p in result.get("publish_event_requests", [])
        if p["event_type"] == output and p["at"] is None
    ]
    request = row["request"]
    waits = result.get("wait_requests", [])
    if waits:
        # Keep the native cancellation target until the runtime consumes or
        # cancels it. Only a paired question can authorize a continuation.
        db.execute("UPDATE executions SET waiting=1 WHERE request=?", (request,))
        if row["mode"] == "delegate":
            handle = questions.question_handle(row, updates, waits)
            if not handle:
                # Do not bind any output of this attempt. Drain the unpaired
                # native wait before publishing the next input on the issue.
                finish(db, request, keep_wait=True)
                return questions.retry(db, request)
            db.execute("INSERT INTO questions VALUES(?,?,NULL)", (request, handle))
    elif not updates:
        inbox.release(db, request)

    # Hold queued replies until the associated activity is in the outbox.
    db.execute(
        "UPDATE inbox SET attempt=?,finished=? WHERE request=?",
        (event["id"], not updates, request),
    )
    return False


def match_reply(db, row, event):
    # NEXT releases one reply at a time, even if several arrived during
    # the previous turn. Each has its own authenticated inbox record.
    data = event.get("payload", {})
    if (
        row["mode"] != "delegate"
        or not row["activity"]
        or data.get("event_type") != "linear.reply"
        or data.get("matched_event_id") != row["event"]
        or data.get("messages_omitted")
        or [m["event_id"] for m in data.get("messages", [])] != [row["event"]]
    ):
        return False
    return db.execute(
        """UPDATE questions SET reply=? WHERE handle=? AND reply IS NULL
        AND request IN (SELECT request FROM inbox WHERE thread=? AND actor=?)""",
        (row["request"], data["handle"], row["thread"], row["actor"]),
    ).rowcount


def waiting(db, request):
    return db.execute(
        "SELECT 1 FROM executions WHERE request=? AND waiting=1", (request,)
    ).fetchone()


def covered(db, row):
    """The initial thought and a board.start check alone do not answer a request."""
    if row["mode"] not in ("advice", "delegate", "github", "worker", "result"):
        return True
    if db.execute(
        """SELECT 1 FROM outbox WHERE request=? AND kind IN
        ('response','error','elicitation','project.create','work.start','work.check')""",
        (row["request"],),
    ).fetchone():
        return True
    # A worker may already have handed off to the sandbox, CI or liaison.
    if row["mode"] in ("worker", "result"):
        return specialist.covered(db, row)
    return False


def finish(db, request, *, keep_wait=False):
    db.execute("UPDATE inbox SET finished=1 WHERE request=?", (request,))
    inbox.release(db, request, keep_wait=keep_wait)


def report(db, row, reason):
    """Called under the journal transaction or the deadline transaction."""
    key = row["request"]
    finish(db, key)
    if row["mode"] in ("result", "worker"):
        specialist.fail(db, row)
        return
    saved = "your PR feedback" if row["mode"] == "github" else "your request"
    detail = {
        "silent": "the turn ended without a usable reply",
        "exhausted": "all attempts to produce a reply failed",
        "permanent": "the turn failed and cannot retry automatically",
    }[reason]
    message = (
        f"I saved {saved}, but {detail}. Ask the operator to check ansi. "
        "Once it’s fixed, reply in this thread to continue. Check any existing "
        "changes before repeating a request."
    )
    from .github import draft_url, revision_receipt

    if url := draft_url(db, key):
        message = f"I opened a draft PR at {url}. The final summary was interrupted."
    elif db.execute("SELECT 1 FROM pending_drafts WHERE request=?", (key,)).fetchone():
        message = (
            "I couldn’t confirm whether GitHub created the draft PR. "
            "Ask the operator to recover the draft before retrying."
        )
    if receipt := revision_receipt(db, key):
        message = f"{receipt} The final summary was interrupted."
    state.enqueue(db, key, "error", message)
    LOG.error("Turn ended without a reply (%s). Check ansi-coworker health.", reason)


def outcome(db, row, failure=None):
    """Resolve queue completion and an expired grace period by the same rules."""
    if row["stopped"] or not row["enabled"]:
        return "cancelled"
    if waiting(db, row["request"]):
        return "waiting"
    if covered(db, row):
        return "completed"
    if failure:
        report(db, row, failure)
        return "failed"
    return "settling"


def observe_queue(db, row, event):
    """Follow a single authenticated input or its matched-wait continuation."""
    key, kind = row["request"], event["type"]
    payload = event.get("payload", {})
    agent = specialist.AGENT if row["mode"] == "worker" else "liaison"
    if payload.get("target_agent", agent) != agent:
        return False
    if row["terminal"] and not (
        row["phase"] == "settling" and kind.endswith(".cancelled")
    ):
        return False
    queue = payload.get("queue_item_id")
    if row["queue_id"] and queue and row["queue_id"] != queue:
        return False
    attempts = payload.get("attempt_count", payload.get("attempt_number", 0))
    retry_at = terminal = reason = None
    if kind == "runtime.queue_item.available":
        phase = "queued"
        if isinstance(payload.get("not_before"), int):
            phase, retry_at = "retrying", payload["not_before"] / 1000
    elif kind == "runtime.attempt.failed":
        # Only the queue disposition tells us whether ansi will retry.
        phase = "retrying"
    elif kind in ("runtime.queue_item.claimed", "runtime.attempt.started"):
        phase = "running"
    else:
        terminal = event["id"]
        if kind.endswith(".cancelled"):
            phase = "cancelled"
            finish(db, key)
            if row["mode"] in ("worker", "result"):
                specialist.cancel(db, key)
        else:
            failure = None
            if kind == "runtime.queue_item.dead_lettered":
                failure = (
                    "exhausted" if payload.get("reason") == "exhausted" else "permanent"
                )
            phase = outcome(db, row, failure)
            if phase == "failed":
                reason = failure
    transition(
        db,
        key,
        phase,
        queue=queue,
        attempts=attempts,
        retry_at=retry_at,
        terminal=terminal,
        reason=reason,
    )
    return phase == "failed"


def settle(db, cutoff):
    """Recheck committed effects and authorization after catching up to the journal."""
    with state.transaction(db):
        rows = db.execute(
            """SELECT i.*, access IS NOT NULL AS enabled FROM work_items i
            JOIN installation JOIN turns USING(request) WHERE deadline<=?""",
            (cutoff,),
        ).fetchall()
        for row in rows:
            phase = outcome(db, row, "silent")
            transition(
                db,
                row["request"],
                phase,
                reason="silent" if phase == "failed" else None,
            )
        return bool(rows)
