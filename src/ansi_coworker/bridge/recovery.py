"""Local delivery diagnostics. No OAuth, payloads, private URLs or model calls."""

import json
from contextlib import closing

from . import state


def recover(db, operation, *, confirm_absent=False):
    with state.transaction(db):
        job = db.execute(
            """SELECT id,problem FROM delivery_queue JOIN installation
            WHERE id=? AND held AND access IS NOT NULL""",
            (operation,),
        ).fetchone()
        if not job:
            raise ValueError("specify one held operation ID with an active destination")
        if confirm_absent:
            if (
                job["problem"] != "activity not found"
                or state.pending(db, job) != "Linear activity"
            ):
                raise ValueError("only a missing activity can be confirmed absent")
            state.finish_write(db, job)
        db.execute(
            "UPDATE outbox SET held=0,problem=NULL,due=0 WHERE id=?", (operation,)
        )


def inspect(db, operation=None):
    rows = db.execute(
        """SELECT o.id, o.kind, i.issue, i.thread, o.generation, o.tries, o.due,
            p.effect, p.started, o.problem, o.sent,
            CASE WHEN o.kind IN ('thought','response','elicitation','error')
                 THEN o.remote END AS activity,
            CASE WHEN o.remote IS NOT NULL THEN 'finished'
                 WHEN q.id IS NULL THEN 'inactive'
                 WHEN o.held THEN 'held'
                 WHEN p.id IS NOT NULL THEN 'unconfirmed'
                 ELSE 'queued' END AS status
        FROM outbox o JOIN work_items i USING(request)
        LEFT JOIN pending_writes p USING(id) LEFT JOIN delivery_queue q USING(id)
        WHERE o.id=?1 OR (?1 IS NULL AND (q.id IS NOT NULL OR p.id IS NOT NULL))
        ORDER BY o.position""",
        (operation,),
    )
    result = [dict(row) for row in rows]
    if operation is not None and not result:
        raise ValueError("unknown delivery ID")
    return result


def run(operation=None, *, retry=False, confirm_absent=False):
    root = state.directory()
    if not (root / "bridge.sqlite").is_file():
        raise ValueError("no delivery store in ANSI_LINEAR_STATE_DIR")
    with closing(state.connect(root)) as db:
        if retry or confirm_absent:
            recover(db, operation, confirm_absent=confirm_absent)
            state.wake(root, "writer")
            state.wake(root, "listener")
        print(json.dumps(inspect(db, operation), indent=2))
