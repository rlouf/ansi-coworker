"""One-shot read-back of a real mention and follow-up. Never starts an agent."""

import asyncio
import os
import sqlite3
import sys
import time
from contextlib import closing

from aiohttp import ClientSession, ClientTimeout

from ansi_coworker.bridge import linear, state


async def verify(root, first, followup):
    uri = (root / "bridge.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """SELECT i.thread, i.activity, i.actor, o.id, o.remote, o.body
            FROM delivery_requests d JOIN work_items i USING(request) JOIN outbox o USING(request)
            WHERE d.delivery IN (?,?) AND i.mode='advice' AND i.stopped=0
            AND i.event IS NOT NULL AND i.attempt IS NOT NULL AND i.finished=1
            AND o.kind='response' AND o.remote=o.id AND o.sent IS NOT NULL
            ORDER BY d.delivery=? DESC""",
            (first, followup, first),
        ).fetchall()
        app = db.execute(
            "SELECT app, access FROM installation WHERE expires>?", (time.time(),)
        ).fetchone()
    if not (
        app
        and app["access"]
        and len(rows) == 2
        and rows[0]["activity"] is None
        and rows[1]["activity"]
        and rows[0]["actor"] == rows[1]["actor"]
        and rows[0]["thread"] == rows[1]["thread"]
    ):
        return False

    async with ClientSession(timeout=ClientTimeout(total=10)) as http:
        api = linear.Linear(None, None, http)
        for row in rows:
            expected = {
                "id": row["id"],
                "agentSessionId": row["thread"],
                "content": {"type": "response", "body": row["body"]},
            }
            data = await api.graphql(app["access"], linear.LOOKUP, id=row["id"])
            if not linear.matches_activity(
                data.get("agentActivity"), expected, app["app"]
            ):
                return False
    return True


def main():
    if (
        os.getenv("CI")
        or os.getenv("GITHUB_ACTIONS")
        or os.getenv("LIVE_READBACK") != "yes"
    ):
        sys.exit("Run manually on a trusted deployment with LIVE_READBACK=yes.")
    try:
        ok = asyncio.run(
            verify(
                state.directory(),
                os.environ["MENTION_DELIVERY"],
                os.environ["REPLY_DELIVERY"],
            )
        )
    except (linear.Failure, OSError, sqlite3.Error, KeyError, ValueError):
        ok = False
    if not ok:
        sys.exit(
            "Read-back failed. Check the two deliveries, active installation and receipts locally."
        )
    print(
        "Linear confirmed both replies in the original session. No writes made by this check."
    )


if __name__ == "__main__":
    main()
