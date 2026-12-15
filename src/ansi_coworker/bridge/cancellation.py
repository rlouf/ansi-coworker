"""Cancel work on the trusted runtime connection, without publishing an agent event."""

import json
import struct

from . import specialist, state


async def cancel_session(namespace, session, command):
    """Address sessions/<id>/ctl, keeping the routed ID in one 9P walk element."""
    # The pinned SDK splits paths at every slash, including the ones in
    # agent/liaison/linear-... . Keep this workaround local to cancellation.
    # Check exact membership because the runtime also accepts ID prefixes.
    if session not in await namespace.list("sessions"):
        return  # The host stopped us before a publish could reach the runtime.
    async with namespace._connection() as conn:
        names = [b"sessions", session.encode(), b"ctl"]
        walk = struct.pack("<IIH", 0, 1, len(names))
        for name in names:
            walk += struct.pack("<H", len(name)) + name
        reply = await conn.exchange(110, 111, walk)  # Twalk from root to fid 1
        if reply[:2] != struct.pack("<H", len(names)):
            raise OSError("Incomplete walk to the session control")
        await conn.exchange(12, 13, struct.pack("<II", 1, 2))  # Tlopen, read/write
        await conn.write(1, json.dumps(command).encode() + b"\n", atomic=True)
        status = json.loads(await conn.read_all(1))
        if status.get("session_id") != session:
            raise OSError("Unexpected cancellation receipt")


async def drain(db, runtime, root):
    # Specialists have a dedicated session per job. They never share the
    # liaison's turn or its human wait.
    for request, finished in db.execute("""
        SELECT request, finished FROM executions JOIN work_items USING(request)
        WHERE mode='worker' AND stopped=1
    """).fetchall():
        # A finished turn can have a local sandbox still registered.
        # The listener has already drained that process before this call.
        if not finished:
            await cancel_session(
                runtime.namespace,
                specialist.SESSION + request.removeprefix("worker:"),
                {"op": "cancel", "cascade": True},
            )
        with state.transaction(db):
            db.execute("DELETE FROM executions WHERE request=?", (request,))
            db.execute("UPDATE inbox SET finished=1 WHERE request=?", (request,))
        state.wake(root, "writer")
    # One issue shares one ansi session. An unrelated running turn must
    # finish before we can retire a parked wait using subtree cancellation.
    rows = db.execute("""
        SELECT e.*, i.issue, 'agent/liaison/linear-' || org || '-' || issue AS session
        FROM executions e JOIN work_items i USING(request) JOIN installation
        LEFT JOIN questions q USING(request)
        WHERE (i.stopped=1 AND i.mode!='worker')
           OR (i.mode='delegate' AND e.waiting=1 AND q.handle IS NULL)
    """).fetchall()
    cleared = set()
    for row in rows:
        if row["issue"] in cleared:
            continue
        sibling = db.execute(
            """SELECT MIN(e.waiting) FROM executions e JOIN work_items i USING(request)
            WHERE i.issue=? AND i.stopped=0 AND i.mode!='worker' AND e.request!=?""",
            (row["issue"], row["request"]),
        ).fetchone()[0]
        if sibling == 0:
            continue
        command = {"op": "cancel", "cascade": sibling is None}
        if sibling and row["run"] and not row["waiting"]:
            # Run cancellation includes this run's children and preserves
            # the other thread's wait. A queued turn has no run ID yet.
            command["run"] = row["run"]
        await cancel_session(runtime.namespace, row["session"], command)
        with state.transaction(db):
            if sibling is None:
                # The listener serializes publishing with this drain. This
                # single subtree request covered every execution on the issue.
                cleared.add(row["issue"])
                targets = [r["request"] for r in rows if r["issue"] == row["issue"]]
            else:
                targets = [row["request"]]
            for key in targets:
                db.execute("DELETE FROM executions WHERE request=?", (key,))
                db.execute("UPDATE inbox SET finished=1 WHERE request=?", (key,))
        state.wake(root, "writer")
