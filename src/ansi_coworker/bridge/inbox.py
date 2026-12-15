"""Durable request admission, scheduling and withdrawal.

The receiver records and authorizes requests. The listener claims them under
BEGIN IMMEDIATE, then publishes outside the lock using a stable request ID.
Stop, revocation and unwatch all remove a request from the runnable view.
"""

import time

from . import specialist, state


def record(db, request, thread, actor, mode, body, activity=None):
    """Deduplicate by logical request and activity inside the webhook transaction."""
    return db.execute(
        """INSERT OR IGNORE INTO inbox(request,thread,actor,mode,body,activity,received)
        VALUES(?,?,?,?,?,?,?)""",
        (request, thread, actor, mode, body, activity, time.time()),
    ).rowcount


def child_changed(db, child_id, key):
    """A signed child state change refreshes only its saved, active parent."""
    inserted = db.execute(
        """INSERT OR IGNORE INTO inbox(request,thread,actor,mode,body,received,finished)
        SELECT ?,i.thread,i.actor,'log_refresh','',?,1
        FROM subissues c JOIN work_logs l USING(issue)
        JOIN work_items i ON i.request=l.request JOIN work_log_settings
        WHERE c.id=? AND i.stopped=0""",
        (key, time.time(), child_id),
    )
    if inserted.rowcount:
        state.enqueue(db, key, "work_log", "")


def child(db, origin, request, mode, body):
    """Internal events inherit their parent thread and actor solely from the inbox."""
    db.execute(
        """INSERT INTO inbox(request,thread,actor,mode,body,received)
        SELECT ?,thread,actor,?,?,? FROM inbox WHERE request=?""",
        (request, mode, body, time.time(), origin),
    )


def reserve(db, request):
    db.execute("INSERT OR IGNORE INTO executions(request) VALUES(?)", (request,))


def release(db, request, *, keep_wait=False):
    db.execute(
        "DELETE FROM executions WHERE request=? AND (waiting=0 OR NOT ?)",
        (request, keep_wait),
    )


def verified_body(db, request, body):
    """Replace prompt context with a verified source comment before publication."""
    db.execute(
        "UPDATE inbox SET body=? WHERE request=? AND event IS NULL", (body, request)
    )


def command(db, request, mode):
    """A signed command is consumed locally. It cannot start a model turn."""
    db.execute(
        "UPDATE inbox SET mode=?,finished=1 WHERE request=? AND event IS NULL",
        (mode, request),
    )


def checked(db, request):
    """Only a successful handoff check can route a turn to a delegated session."""
    db.execute(
        """UPDATE inbox SET mode='delegate' WHERE request IN (
            SELECT request FROM work_items WHERE request=? AND mode='advice'
            AND board_check='pending' AND stopped=0 AND event IS NULL)""",
        (request,),
    )


# Use the same admission checks for scheduling and diagnostics.
READY = """
access IS NOT NULL AND started=1 AND stopped=0 AND event IS NULL
AND i.mode IN ('advice','delegate','github','worker','result')
AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.request=i.request AND o.kind='git.source' AND o.remote IS NULL)
AND NOT EXISTS (SELECT 1 FROM blocked_threads b WHERE b.thread=i.thread)
-- A second delegated task cannot replace an unanswered wait in this
-- shared issue session. Mentions and feedback are still runnable.
AND NOT (i.mode='delegate' AND EXISTS (
    SELECT 1 FROM questions q JOIN work_items asker USING(request)
    WHERE q.reply IS NULL AND asker.stopped=0 AND asker.issue=i.issue
    AND asker.thread!=i.thread))
AND NOT EXISTS (
    SELECT 1 FROM work_items busy
    WHERE busy.issue=i.issue AND busy.finished=0 AND busy.mode!='worker'
    AND (busy.event IS NOT NULL OR (busy.board_check='pending' AND NOT busy.stopped)))
AND (activity IS NULL OR EXISTS (
    SELECT 1 FROM inbox original WHERE original.thread=i.thread
    AND original.mode IN ('advice','delegate') AND original.activity IS NULL AND original.event IS NOT NULL))
"""

NEXT = (
    """
SELECT i.*, org, team, EXISTS (
    SELECT 1 FROM project_drafts d WHERE d.request=i.request
) AS can_propose_project,
    i.mode='advice' AND i.board_check IS NULL AND EXISTS (
        SELECT 1 FROM delegations d WHERE d.thread=i.thread AND d.actor=i.actor
        AND (EXISTS (SELECT 1 FROM workflow) OR EXISTS (
            SELECT 1 FROM questions q JOIN inbox asker USING(request)
            WHERE asker.thread=i.thread AND asker.actor=i.actor AND q.reply IS NULL))
        AND (i.activity IS NULL OR (d.generation IS NOT NULL AND EXISTS (
            SELECT 1 FROM inbox first WHERE first.thread=i.thread
            AND first.activity IS NULL AND first.mode='delegate')))
    ) AS check_board
FROM schedulable i JOIN installation
WHERE """
    + READY
    + """
ORDER BY i.sequence LIMIT 1
"""
)


def claim(db):
    """Select and reserve in one transaction. A lost publish retries the same ID."""
    with state.transaction(db):
        row = db.execute(NEXT).fetchone()
        if row is None:
            return None
        request = row["request"]
        if row["check_board"]:
            state.enqueue(db, request, "board.start", "")
        else:
            reserve(db, request)
        return row


def published(db, request, event):
    db.execute("UPDATE inbox SET event=? WHERE request=?", (event, request))


def withdraw(db, actors):
    """Apply the receiver's current access list to outstanding Linear work."""
    allowed = ",".join("?" for _ in actors)
    # A conversation belongs to its creator. A removed participant in someone
    # else's conversation loses only their own requests.
    for row in db.execute(
        f"""SELECT thread FROM work_items WHERE stopped=0 AND activity IS NULL
            AND mode IN ('advice','delegate') AND actor NOT IN ({allowed})""",
        tuple(actors),
    ).fetchall():
        retire(db, row["thread"])
    db.execute(
        f"""UPDATE inbox SET withdrawn=1 WHERE activity IS NOT NULL
            AND actor NOT IN ({allowed}) AND mode!='github' AND NOT withdrawn
            AND (finished=0 OR request IN (SELECT request FROM delivery_queue))""",
        tuple(actors),
    )
    db.execute(
        f"""UPDATE project_drafts SET status='cancelled'
            WHERE status IN ('eligible','pending','approved')
            AND request IN (SELECT request FROM inbox WHERE actor NOT IN ({allowed}))""",
        tuple(actors),
    )


def disable(db):
    db.execute("DELETE FROM workflow")
    db.execute("UPDATE installation SET access=NULL, refresh=NULL, expires=NULL")
    for row in db.execute(
        """SELECT thread FROM threads WHERE stopped=0
        UNION SELECT thread FROM inbox WHERE mode='stop'"""
    ).fetchall():
        retire(db, row["thread"])
    db.execute("DELETE FROM authorization")


def retire(db, thread, *, actor=None, activity=None):
    """Revoke this thread permanently, in the same transaction as the control."""
    if actor is None:
        # A later closure, removal or revocation also withdraws an unsent receipt.
        db.execute(
            "UPDATE inbox SET withdrawn=1 WHERE thread=? AND mode='stop'",
            (thread,),
        )
    if not db.execute(
        "UPDATE threads SET stopped=1 WHERE thread=? AND stopped=0", (thread,)
    ).rowcount:
        return
    db.execute("DELETE FROM github_watches WHERE thread=?", (thread,))
    if specialist:
        specialist.cancel_thread(db, thread)
    db.execute(
        """UPDATE project_drafts SET status='cancelled'
        WHERE status IN ('eligible','pending','approved')
        AND request IN (SELECT request FROM inbox WHERE thread=?)""",
        (thread,),
    )
    if actor is None:
        return
    request = "stop:" + thread
    db.execute(
        """INSERT INTO inbox(request,thread,actor,mode,body,activity,received,finished)
        VALUES(?,?,?,'stop','',?,?,1)""",
        (request, thread, actor, activity, time.time()),
    )
    body = (
        "I’ve stopped work in this thread. Pending replies and changes were canceled."
    )
    if db.execute(
        """SELECT 1 FROM repo_changes JOIN inbox USING(request) WHERE thread=?1 AND number IS NULL
           UNION ALL SELECT 1 FROM repo_revisions JOIN inbox USING(request)
           WHERE thread=?1 AND head IS NOT NULL AND confirmed=0""",
        (thread,),
    ).fetchone():
        body += " A branch, commit or draft PR may already have reached GitHub. Check before retrying."
    for (effect,) in db.execute(
        """SELECT DISTINCT effect FROM pending_writes JOIN outbox USING(id)
        JOIN inbox USING(request) WHERE thread=?""",
        (thread,),
    ):
        service = "GitHub" if effect.startswith("GitHub") else "Linear"
        body += f" A {effect} request was already sent and may have taken effect. Check {service} for its outcome."
    state.enqueue(db, request, "response", body)
