"""Bind delegated questions to native waits and preserve the decision trail."""

import json

from . import state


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


def retry(db, request):
    state.enqueue(
        db,
        request,
        "error",
        "I couldn’t save my question. Please ask me to retry in this thread.",
    )
    return True


def question_handle(row, updates, waits):
    if len(waits) != 1 or len(updates) != 1 or updates[0].get("outcome") != "question":
        return None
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
        return wait["handle"]
