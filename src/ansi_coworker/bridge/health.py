"""Read-only, local operator checks. No request bodies or raw journal output."""

import asyncio
import fcntl
import json
import sqlite3
import time
from contextlib import closing

from . import inbox, recovery, specialist, state

# These are diagnostic thresholds. They never time out a model, retry an
# external write or cancel a human wait.
OVERDUE_SECONDS = 60
RUNNING_SECONDS = 15 * 60


def stalled_turns(db, now, legacy):
    updated = "NULL" if legacy else "t.updated"
    return [
        dict(row)
        for row in db.execute(
            f"""SELECT i.request, t.phase, coalesce({updated},i.received) AS last_progress
            FROM work_items i LEFT JOIN turns t USING(request)
            LEFT JOIN executions e USING(request)
            WHERE NOT i.stopped AND NOT coalesce(e.waiting,0)
              AND (NOT i.finished OR t.phase='settling')
              AND coalesce(t.phase,'') NOT IN ('waiting','completed','cancelled','failed')
              AND last_progress <= CASE WHEN t.phase='running' THEN ?1 ELSE ?2 END
              AND coalesce(t.retry_at,t.deadline,0) <= ?2
              AND (i.event IS NOT NULL OR i.started=0 OR i.request IN (
                  SELECT i.request FROM work_items i JOIN installation WHERE {inbox.READY}
              ))
            ORDER BY last_progress LIMIT 25""",
            (now - RUNNING_SECONDS, now - OVERDUE_SECONDS),
        )
    ]


def running(root, name):
    """A socket path can survive a crash. Only a live process holds the lock."""
    if not (root / f"{name}.sock").is_socket():
        return False
    try:
        with (root / f"{name}.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False


async def journal(socket):
    from ansi import ProtocolError, Runtime

    from .journal import CONSUMER, cursor_value, journal_head

    try:
        async with asyncio.timeout(3), Runtime.connect("unix://" + socket) as runtime:
            namespace = runtime.namespace
            cursor = cursor_value(await namespace.read(f"consumers/{CONSUMER}/cursor"))
            return cursor, await journal_head(namespace)
    except (
        OSError,
        EOFError,
        ProtocolError,
        RuntimeError,
        asyncio.IncompleteReadError,
    ):
        return None, None


def trace(db, delivery):
    source = db.execute(
        "SELECT request FROM delivery_requests WHERE delivery=?", (delivery,)
    ).fetchone()
    if not source:
        raise ValueError("no request recorded for this delivery ID")
    query = """SELECT i.request,i.thread,i.issue,i.mode,i.received,i.event,i.matched,i.attempt,
          i.finished,i.stopped,t.queue_id,t.attempts,t.phase,t.retry_at,t.terminal,t.reason
          FROM work_items i LEFT JOIN turns t USING(request) WHERE i.request=?"""
    rows = db.execute(query, (source["request"],)).fetchall()
    if specialist:
        rows = specialist.trace(db, source["request"], query, rows)
    result = []
    for row in rows:
        turn = dict(row)
        turn["effects"] = [
            recovery.inspect(db, op["id"])[0]
            for op in db.execute(
                "SELECT id FROM outbox WHERE request=? ORDER BY position",
                (row["request"],),
            )
        ]
        result.append(turn)
    return result


async def snapshot(db, root, delivery=None):
    # Compare against a checkpoint taken *before* querying the runtime. The
    # listener can legitimately advance while we await the journal head.
    before = db.execute("SELECT seq FROM checkpoint").fetchone()[0]
    info = db.execute("SELECT * FROM listener_state").fetchone()
    phase = "never_started"
    cursor = head = None
    if info:
        phase = info["phase"] if running(root, "listener") else "stopped"
        if phase == "connected":
            cursor, head = await journal(info["socket"])
            if cursor is None:
                phase = "unreachable"
    writer = running(root, "writer")
    access = db.execute("SELECT access IS NOT NULL FROM installation").fetchone()
    installed = "missing" if not access else "enabled" if access[0] else "revoked"
    local = db.execute("SELECT seq FROM checkpoint").fetchone()[0]
    queue = db.execute("""SELECT count(*) AS pending, count(*) FILTER(WHERE held) AS held,
        count(*) FILTER(WHERE tries>0 AND NOT held) AS retrying FROM delivery_queue""").fetchone()
    oldest = db.execute(
        "SELECT id,queued FROM delivery_queue ORDER BY position LIMIT 1"
    ).fetchone()
    alerts = []
    if info and info["phase"] == "journal_mismatch":
        alerts.append("journal_mismatch")
    elif phase != "connected":
        alerts.append("listener_" + phase)
    if not writer:
        alerts.append("receiver_stopped")
    if installed != "enabled":
        alerts.append("access_" + installed)
    if cursor is not None and (cursor > local or cursor > head or before > head):
        alerts.append("cursor_mismatch")
    # Read-only health checks also work before the first post-upgrade start.
    legacy = db.execute("PRAGMA user_version").fetchone()[0] < 6
    runnable = state.DELIVERY_HEADS if legacy else state.RUNNABLE_DELIVERIES
    now = time.time()
    overdue = db.execute(
        runnable + " AND q.due<=? ORDER BY q.due LIMIT 1",
        (now - OVERDUE_SECONDS,),
    ).fetchone()
    if overdue:
        alerts.append("delivery_stalled")
    stalled = [] if "journal_mismatch" in alerts else stalled_turns(db, now, legacy)
    if stalled:
        alerts.append("turn_stalled")
    if queue["held"]:
        alerts.append("delivery_held")
    if queue["retrying"]:
        alerts.append("delivery_retrying")
    if db.execute("SELECT 1 FROM pending_drafts LIMIT 1").fetchone():
        alerts.append("draft_unconfirmed")
    counts = db.execute("""SELECT
        count(*) FILTER(WHERE i.finished=0 AND i.event IS NULL) AS pending_inbox,
        count(*) FILTER(WHERE e.waiting=1) AS parked,
        count(*) FILTER(WHERE t.phase='retrying') AS retrying,
        count(*) FILTER(WHERE t.phase='settling') AS settling,
        count(*) FILTER(WHERE t.phase='running') AS running
        FROM work_items i LEFT JOIN executions e USING(request) LEFT JOIN turns t USING(request)
        WHERE NOT i.stopped""").fetchone()
    report = {
        "alerts": alerts,
        "listener": {
            "status": phase,
            "connected_at": info and info["connected"],
            "last_event": info and info["last_event"],
        },
        "receiver": "running" if writer else "stopped",
        "access": installed,
        "journal": {
            "local": local,
            "consumer": cursor,
            "head": head,
            "lag": head - cursor if cursor is not None else None,
        },
        "work": dict(counts) | (specialist.health(db) if specialist else {}),
        "stalled": stalled,
        "deliveries": dict(queue)
        | {
            "overdue": overdue and overdue["id"],
            "oldest": oldest
            and {
                "id": oldest["id"],
                "age_seconds": max(0, int(time.time() - oldest["queued"])),
            },
        },
        "incomplete": [
            dict(row)
            for row in db.execute("""
            SELECT i.request,i.issue,i.thread,t.phase,t.retry_at,t.attempts
            FROM work_items i LEFT JOIN turns t USING(request)
            WHERE NOT i.stopped AND (NOT i.finished OR t.phase IN ('waiting','settling'))
            ORDER BY i.sequence LIMIT 25""")
        ],
        "terminal_failures": [
            dict(row)
            for row in db.execute("""
            SELECT o.request,o.id,t.terminal,t.reason,o.sent FROM outbox o
            LEFT JOIN turns t USING(request) WHERE o.kind='error'
            ORDER BY o.position DESC LIMIT 25""")
        ],
        "unresolved_writes": [
            dict(row)
            for row in db.execute("""
            SELECT o.id,o.request,o.kind,o.held,o.problem,p.effect,p.started
            FROM outbox o LEFT JOIN pending_writes p USING(id)
            WHERE p.id IS NOT NULL OR o.held
            UNION ALL
            SELECT 'draft:' || request,request,'github.draft',1,'check GitHub',
                   'GitHub draft creation',started FROM pending_drafts
            ORDER BY started LIMIT 25""")
        ],
    }
    if delivery:
        report["trace"] = trace(db, delivery)
    return report


def run(delivery=None):
    root = state.directory()
    path = root / "bridge.sqlite"
    if not path.is_file():
        report = {"alerts": ["store_missing", "listener_not_started"]}
    else:
        try:
            with closing(
                sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
            ) as db:
                db.row_factory = sqlite3.Row
                report = asyncio.run(snapshot(db, root, delivery))
        except sqlite3.Error:
            report = {"alerts": ["store_unavailable"]}
    print(json.dumps(report, indent=2))
    if report["alerts"]:
        raise SystemExit(1)
