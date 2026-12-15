"""Accept only signed events for the one configured installation."""

import hashlib
import hmac
import json
import re
import time
from datetime import datetime

from aiohttp import web

from . import github, inbox, projects, specialist, workflow
from .state import enqueue, transaction


class SessionDenied(web.HTTPForbidden):
    """Keep the local diagnostic out of the public HTTP response."""

    def __init__(self, problem):
        super().__init__()
        self.problem = problem


def signed_json(raw, signature, secret, prefix=""):
    expected = prefix + hmac.digest(secret.encode(), raw, hashlib.sha256).hex()
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise web.HTTPUnauthorized()
    try:
        event = json.loads(raw)
    except (ValueError, RecursionError):
        raise web.HTTPBadRequest() from None
    if not isinstance(event, dict):
        raise web.HTTPBadRequest()
    return event


def verify(raw, signature, secret):
    event = signed_json(raw, signature, secret)
    timestamp = event.get("webhookTimestamp")
    if type(timestamp) != int or abs(int(time.time() * 1000) - timestamp) > 60_000:
        raise web.HTTPUnauthorized()
    return event


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
        raise web.HTTPBadRequest()
    return value


def obj(value):
    if not isinstance(value, dict):
        raise web.HTTPBadRequest()
    return value


def timestamp(value):
    if not value:
        return None
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo:
            return date.timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    raise web.HTTPBadRequest()


def control_key(event):
    # Linear can retry with a new delivery header and webhook timestamp.
    # Keep a fingerprint of the signed control, never a copy of the issue.
    body = dict(event)
    if body.get("createdAt") or obj(body.get("data") or {}).get("updatedAt"):
        body.pop("webhookTimestamp", None)
        body.pop("webhookId", None)
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def new_control(db, event):
    return db.execute(
        "INSERT OR IGNORE INTO deliveries VALUES(?)", ("control:" + control_key(event),)
    ).rowcount


def issue_control(db, app, event):
    action = event.get("action")
    issue = obj(event.get("data"))
    old = obj(event.get("updatedFrom") or {})
    moved = issue.get("teamId") != app["team"]
    if moved and old.get("teamId") != app["team"]:
        return
    if action == "remove" or (
        action == "update"
        and {"stateId", "parentId", "teamId", "archivedAt", "trashed"}.intersection(old)
    ):
        inbox.child_changed(
            db, identifier(issue.get("id")), "child:" + control_key(event)
        )
    closed = (
        moved
        or action == "remove"
        or issue.get("trashed")
        or issue.get("completedAt")
        or issue.get("canceledAt")
        or issue.get("archivedAt")
        or obj(issue.get("state") or {}).get("type")
        in ("completed", "canceled", "duplicate")
    )
    removed = (
        action == "update"
        and old.get("delegateId") == app["app"]
        and issue.get("delegateId") != app["app"]
    )
    project_move = "projectId" in old and old["projectId"] != issue.get("projectId")
    if not (closed or removed or project_move) or not new_control(db, event):
        return
    issue_id = identifier(issue.get("id"))
    cutoff = timestamp(issue.get("updatedAt") or event.get("createdAt"))
    if closed:
        # A close may arrive before the first session for this issue. Retain
        # only the latest cutoff, even when controls arrive in reverse order.
        if cutoff is None:
            cutoff = event["webhookTimestamp"] / 1000
        db.execute(
            """INSERT INTO issue_closures VALUES(?,?,?,?)
            ON CONFLICT(org,team,issue) DO UPDATE SET cutoff=max(cutoff,excluded.cutoff)""",
            (app["org"], app["team"], issue_id, cutoff),
        )
    # A delayed control for an old handoff must not stop a newer session.
    rows = db.execute(
        """SELECT t.thread,d.actor,d.generation FROM threads t
        LEFT JOIN thread_origins o USING(thread) LEFT JOIN delegations d USING(thread)
        WHERE t.issue=? AND (? IS NULL OR o.created IS NULL OR o.created<=?)""",
        (issue_id, cutoff, cutoff),
    ).fetchall()
    for row in rows:
        if (
            closed
            or (removed and row["generation"])
            or (
                project_move
                and specialist
                and old["projectId"]
                and specialist.project(db, row["thread"]) == old["projectId"]
            )
        ):
            inbox.retire(db, row["thread"])
        elif removed and row["actor"]:
            # A pending lookup can no longer bind the stale delegation.
            db.execute("DELETE FROM delegations WHERE thread=?", (row["thread"],))


def accept(db, config, delivery, event):
    with transaction(db):
        app = db.execute("SELECT * FROM installation").fetchone()
        if not app or event.get("organizationId") != app["org"]:
            raise SessionDenied("Check the authorized Linear workspace.")
        kind, action = event.get("type"), event.get("action")
        if not app["access"] and kind not in ("OAuthApp", "PermissionChange"):
            raise SessionDenied("Authorize the Linear app again.")
        if kind == "Issue":
            issue_control(db, app, event)
            return
        if kind not in ("OAuthApp", "PermissionChange", "AgentSessionEvent"):
            return
        # OAuth uses the public client ID. A webhook can name the app by its
        # record UUID. Only Linear's authenticated applicationInfo can bind it.
        client = event.get("oauthClientId")
        if not isinstance(client, str) or (
            client != app["client"]
            and not db.execute(
                "SELECT 1 FROM linear_application WHERE client=? AND application=?",
                (app["client"], client),
            ).fetchone()
        ):
            raise SessionDenied(
                "Check the Linear OAuth app and restart the receiver to verify its ID."
            )
        if kind == "OAuthApp":
            if action == "revoked" and new_control(db, event):
                inbox.disable(db)
            return
        if event.get("appUserId") != app["app"]:
            raise SessionDenied("Check the installed Linear app user.")
        if kind == "PermissionChange":
            removed = event.get("removedTeamIds")
            if (
                isinstance(removed, list)
                and app["team"] in removed
                and new_control(db, event)
            ):
                inbox.disable(db)
            return
        if action not in ("created", "prompted"):
            return
        if not db.execute(
            "INSERT OR IGNORE INTO deliveries VALUES(?)", (identifier(delivery),)
        ).rowcount:
            return
        if key := record(db, config, app, event):
            db.execute("INSERT INTO delivery_requests VALUES(?,?)", (delivery, key))
            db.execute("DELETE FROM rejected_session")


def record(db, config, app, event):
    session = obj(event.get("agentSession"))
    thread = identifier(session.get("id"))
    issue = obj(session.get("issue"))
    issue_id = identifier(issue.get("id"))
    if (
        session.get("appUserId") != app["app"]
        or session.get("organizationId") != app["org"]
        or session.get("issueId") != issue_id
        or issue.get("teamId") != app["team"]
    ):
        raise SessionDenied("Check the app, workspace and selected team.")
    created = event["action"] == "created"
    if created:
        actor = session.get("creatorId")
        activity = None
        body = (
            event.get("promptContext")
            or obj(session.get("comment") or {}).get("body")
            or issue.get("title")
        )
        stop = False
    else:
        prompt = obj(event.get("agentActivity"))
        if prompt.get("agentSessionId") != thread:
            raise web.HTTPForbidden()
        stop = prompt.get("signal") == "stop"
        content = obj(prompt.get("content") or {})
        if content.get("type") != "prompt" and not (stop and not content):
            return
        actor = prompt.get("userId")
        activity = identifier(prompt.get("id"))
        body = content.get("body") or prompt.get("body")
    if actor == app["app"]:
        return
    if not isinstance(actor, str) or actor not in config.actors:
        raise SessionDenied("Check who is allowed to use ansi on this team.")
    db.execute(
        "INSERT OR IGNORE INTO threads(thread,issue) VALUES(?,?)", (thread, issue_id)
    )
    row = db.execute("SELECT * FROM threads WHERE thread=?", (thread,)).fetchone()
    if row["issue"] != issue_id:
        raise web.HTTPForbidden()
    if row["stopped"]:
        return
    when = (
        timestamp(session.get("createdAt")) if created or not row["started"] else None
    )
    if not row["started"]:
        closed = db.execute(
            "SELECT cutoff FROM issue_closures WHERE org=? AND team=? AND issue=?",
            (app["org"], app["team"], issue_id),
        ).fetchone()
        if closed and (when is None or when <= closed["cutoff"]):
            if created:
                inbox.retire(db, thread)
            return
    if stop:
        inbox.retire(db, thread, actor=actor, activity=activity)
        return "stop:" + thread
    if not isinstance(body, str) or not body.strip():
        raise web.HTTPBadRequest()
    # Leave space for the envelope in the pinned SDK's 9P write.
    if len(json.dumps(body)) > 48000:
        raise web.HTTPRequestEntityTooLarge(
            max_size=48000, actual_size=len(json.dumps(body))
        )
    key = "session:" + thread if created else "prompt:" + activity
    inserted = inbox.record(db, key, thread, actor, "advice", body, activity)
    if not inserted:
        if db.execute(
            "SELECT 1 FROM inbox WHERE request=? AND thread=? AND actor=?",
            (key, thread, actor),
        ).fetchone():
            return key
        return None
    if not created and github.command(db, config.github, key, thread, actor, body):
        return key
    source_id = None
    if config.git_installation:
        # promptContext can include other people's issue text and comments.
        # Only the initiating human's own message can authorize a draft.
        text = body
        if created:
            comment = obj(session.get("sourceComment") or session.get("comment") or {})
            text = ""
            if comment.get("userId") == actor and (
                not session.get("sourceCommentId")
                or comment.get("id") == session["sourceCommentId"]
            ):
                text = comment.get("body")
            elif session.get("sourceCommentId"):
                # The created event can carry just an ID. Verify the source
                # once on the writer, keeping the webhook acknowledgement local.
                source_id = identifier(session["sourceCommentId"])
            elif not comment and issue.get("creatorId") == actor:
                text = issue.get("title")
        github.grant(db, key, config.git_installation, text)
    projects.receive(db, config, key, thread, actor, body, created)
    if created:
        if when is not None:
            db.execute("INSERT INTO thread_origins VALUES(?,?)", (thread, when))
        workflow.candidate(db, event, thread, actor, app["app"])
        db.execute("UPDATE threads SET started=1 WHERE thread=?", (thread,))
        enqueue(db, key, "thought", "I’ll review the request and reply here.")
        if source_id:
            enqueue(
                db, key, "git.source", json.dumps([config.git_installation, source_id])
            )
    return key
