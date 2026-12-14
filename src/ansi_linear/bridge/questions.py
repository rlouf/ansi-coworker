"""Bind delegated questions to native waits and preserve the decision trail."""

import json


def prior_context(db, row, reserved=0):
    """Rebuild the human brief and decision trail from the authenticated thread."""
    # The runtime can restore assistant text without earlier event bodies.
    # Leave space for the envelope in the SDK's single 64 KiB publish.
    remaining = 56000 - len(json.dumps(row["body"])) - reserved
    prior = []
    for item in db.execute(
        """SELECT i.body, o.body AS question FROM inbox i
        LEFT JOIN questions q USING(request)
        LEFT JOIN outbox o ON o.request=q.request AND o.kind='elicitation'
        WHERE i.thread=? AND i.actor=? AND i.mode='delegate'
        AND i.finished=1 AND i.attempt IS NOT NULL AND i.request!=?
        ORDER BY i.activity IS NULL, i.rowid DESC""",
        (row["thread"], row["actor"], row["request"]),
    ):
        for kind in ("question", "body"):
            if item[kind] is None:
                continue
            entry = {
                "from": "ansi" if kind == "question" else "human",
                "body": item[kind],
            }
            remaining -= len(json.dumps(entry)) + 2
            if remaining < 0:
                return {"prior": prior[::-1], "prior_incomplete": True}
            prior.append(entry)
    return {"prior": prior[::-1]}


def record_turn(db, row, event):
    """The completed attempt commits the wait and its structured output together."""
    result = event.get("payload", {}).get("result", {})
    output = "packing.proposal" if row["mode"] == "worker" else "liaison.update"
    updates = [
        p["payload"]
        for p in result.get("publish_event_requests", [])
        if p["event_type"] == output and p["at"] is None
    ]
    # Hold queued replies until the associated activity is in the outbox.
    db.execute(
        "UPDATE inbox SET attempt=?,finished=? WHERE request=?",
        (event["id"], not updates, row["request"]),
    )
    waits = result.get("wait_requests", [])
    if (
        len(waits) != 1
        or len(updates) != 1
        or updates[0].get("outcome") != "question"
        or row["mode"] != "delegate"
        or row["stopped"]
        or not row["enabled"]
    ):
        return
    wait = waits[0]
    scope = {
        "organization_id": row["org"],
        "issue_id": row["issue"],
        "agent_session_id": row["thread"],
        "actor_id": row["actor"],
        "mode": "delegate",
    }
    arm = {"event_type": "linear.reply", "fields": {}, "where": scope}
    if (
        wait.get("mode") == "all"
        and wait.get("arms") == [arm]
        and not wait.get("deadline")
    ):
        db.execute(
            "INSERT INTO questions(request,handle) VALUES(?,?)",
            (row["request"], wait["handle"]),
        )


def match_reply(db, row, event):
    # NEXT releases one reply at a time, even if several arrived during
    # the previous turn. Each has its own authenticated inbox record.
    data = event.get("payload", {})
    if (
        row["stopped"]
        or not row["enabled"]
        or row["mode"] != "delegate"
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
