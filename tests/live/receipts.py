"""One local snapshot for a disposable installation. Never print provider data."""

import json
import sqlite3
import sys
from contextlib import closing

from ansi_coworker.bridge import health, state

ACTIVITIES = ("thought", "elicitation", "response", "error")


def snapshot(root):
    uri = (root / "bridge.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")  # Keep the queue and all traces at the same instant.
        counts = db.execute("""
            SELECT (SELECT count(*) FROM delivery_queue) AS pending,
                   (SELECT count(*) FROM outbox o LEFT JOIN pending_writes p USING(id)
                    WHERE o.held OR p.id IS NOT NULL) AS unresolved
        """).fetchone()
        threads, requests = {}, []
        for delivery, copies in db.execute("""
            SELECT min(d.delivery), count(*) FROM delivery_requests d
            JOIN inbox i USING(request) GROUP BY i.rowid ORDER BY i.rowid
        """):
            # Include a patch worker's final answer under the human reply that
            # started the work. Never count unrelated turns on the same issue.
            turns = health.trace(db, delivery)
            source = turns[0]
            posted = []
            for turn in turns:
                for effect in turn["effects"]:
                    if (
                        effect["kind"] in ACTIVITIES
                        and effect["activity"] == effect["id"]
                        and effect["sent"] is not None
                    ):
                        posted.append(
                            {
                                "kind": effect["kind"],
                                "ms": round(
                                    1000 * (effect["sent"] - source["received"])
                                ),
                            }
                        )
            requests.append(
                {
                    "thread": threads.setdefault(source["thread"], len(threads) + 1),
                    "deliveries": copies,
                    "resumed": source["matched"] is not None,
                    "activities": posted,
                }
            )
        return {**counts, "requests": requests}


def main():
    try:
        report = snapshot(state.directory())
    except (OSError, sqlite3.Error, ValueError):
        sys.exit(
            "Cannot read the local installation. Check the state directory and schema."
        )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
