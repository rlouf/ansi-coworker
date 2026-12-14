"""Host-owned turn outcomes. Provider diagnostics never become activity text."""

import logging
import time

from . import state
from .packing_list import patches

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
        stage = "writing" if row["mode"] == "worker" else "result"
        return not db.execute(
            "SELECT 1 FROM patch_jobs WHERE id=? AND thread=? AND stage=?",
            (row["request"].split(":", 1)[1], row["thread"], stage),
        ).fetchone()
    return False


def finish(db, request):
    db.execute("UPDATE inbox SET finished=1 WHERE request=?", (request,))
    db.execute("DELETE FROM executions WHERE request=?", (request,))


def report(db, row, reason):
    """Called under the journal transaction or the deadline transaction."""
    key = row["request"]
    finish(db, key)
    if row["mode"] == "result":
        # The host can still deliver a verified artifact or its recorded
        # failure if the liaison never returns to write the introduction.
        patches.handoff(db, row, None)
        return
    if row["mode"] == "worker":
        message = (
            "I saved the brief and your decision, but the specialist stopped before "
            "I could verify a patch. Ask the operator to check ansi, then reply here "
            "to request a revision."
        )
        db.execute(
            "UPDATE patch_jobs SET stage='done',failure=? WHERE id=? AND stage='writing'",
            (message, key.removeprefix("worker:")),
        )
    else:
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
    if receipt := revision_receipt(db, key):
        message = f"{receipt} The final summary was interrupted."
    state.enqueue(db, key, "error", message)
    LOG.error("Turn ended without a reply (%s). Check ansi-coworker health.", reason)


def observe(db, row, event):
    """Follow a single authenticated input or its matched-wait continuation."""
    key, kind = row["request"], event["type"]
    payload = event.get("payload", {})
    agent = "packer" if row["mode"] == "worker" else "liaison"
    if payload.get("target_agent", agent) != agent:
        return False
    previous = db.execute("SELECT * FROM turns WHERE request=?", (key,)).fetchone()
    if (
        previous
        and previous["terminal"]
        and not (previous["phase"] == "settling" and kind.endswith(".cancelled"))
    ):
        return False
    queue = payload.get("queue_item_id")
    if previous and previous["queue_id"] and queue and previous["queue_id"] != queue:
        return False
    attempts = payload.get("attempt_count", payload.get("attempt_number", 0))
    retry_at = terminal = reason = deadline = None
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
                db.execute(
                    "UPDATE patch_jobs SET stage='cancelled' WHERE id=?",
                    (key.split(":", 1)[1],),
                )
        elif waiting(db, key):
            phase = "waiting"
        elif covered(db, row):
            phase = "completed"
        elif kind == "runtime.queue_item.dead_lettered":
            phase = "failed"
            reason = (
                "exhausted" if payload.get("reason") == "exhausted" else "permanent"
            )
            report(db, row, reason)
        else:
            phase = "settling"
            deadline = time.time() + GRACE_SECONDS
    db.execute(
        """INSERT INTO turns VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(request) DO UPDATE SET
          phase=excluded.phase, queue_id=coalesce(excluded.queue_id,turns.queue_id),
          attempts=max(turns.attempts,excluded.attempts), retry_at=excluded.retry_at,
          terminal=excluded.terminal, reason=excluded.reason, deadline=excluded.deadline""",
        (key, phase, queue, attempts, retry_at, terminal, reason, deadline),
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
            key = row["request"]
            if row["stopped"] or not row["enabled"]:
                phase = "cancelled"
            elif waiting(db, key):
                phase = "waiting"
            elif covered(db, row):
                phase = "completed"
            else:
                phase = "failed"
                report(db, row, "silent")
            db.execute(
                "UPDATE turns SET phase=?,reason=?,deadline=NULL WHERE request=?",
                (phase, "silent" if phase == "failed" else None, key),
            )
        return bool(rows)
