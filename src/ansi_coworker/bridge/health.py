"""Read-only, local operator checks. No request bodies or raw journal output."""

import asyncio
import fcntl
import json
import sqlite3
import time
from contextlib import closing

from . import recovery, state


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

    from .listener import CONSUMER, cursor_value, journal_head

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
    # Follow the host-owned work ID. Another request on this issue or in
    # the same conversation must never be treated as this one's child.
    rows = db.execute(
        """SELECT i.request,i.thread,i.issue,i.mode,i.received,i.event,i.matched,i.attempt,
          i.finished,i.stopped,t.queue_id,t.attempts,t.phase,t.retry_at,t.terminal,t.reason,
          j.stage AS patch_stage FROM work_items i LEFT JOIN turns t USING(request)
          LEFT JOIN outbox o ON o.request=?1 AND o.kind='work.start'
          LEFT JOIN patch_jobs j ON j.id=o.id
          WHERE i.request=?1 OR i.request IN ('worker:'||o.id,'result:'||o.id)
          ORDER BY i.sequence""",
        (source["request"],),
    ).fetchall()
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
    if phase != "connected":
        alerts.append("listener_" + phase)
    if not writer:
        alerts.append("receiver_stopped")
    if installed != "enabled":
        alerts.append("access_" + installed)
    if cursor is not None and (cursor > local or cursor > head):
        alerts.append("cursor_mismatch")
    if queue["held"]:
        alerts.append("delivery_held")
    if queue["retrying"]:
        alerts.append("delivery_retrying")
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
        "work": dict(counts)
        | {
            "waiting_ci": db.execute(
                "SELECT count(*) FROM patch_jobs WHERE stage='ci'"
            ).fetchone()[0]
        },
        "deliveries": dict(queue)
        | {
            "oldest": oldest
            and {
                "id": oldest["id"],
                "age_seconds": max(0, int(time.time() - oldest["queued"])),
            }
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
            WHERE p.id IS NOT NULL OR o.held ORDER BY o.position LIMIT 25""")
        ],
    }
    if delivery:
        report["trace"] = trace(db, delivery)
    return report


def run(args):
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
                report = asyncio.run(snapshot(db, root, args.delivery))
        except sqlite3.Error:
            report = {"alerts": ["store_unavailable"]}
    print(json.dumps(report, indent=2))
    if report["alerts"]:
        raise SystemExit(1)
