"""Accept only signed events for the one configured installation."""

import hashlib
import hmac
import json
import re
import time

from aiohttp import web

from . import github, projects, workflow
from .state import disable, enqueue, transaction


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


def accept(db, config, delivery, event):
    with transaction(db):
        app = db.execute(
            "SELECT * FROM installation WHERE access IS NOT NULL"
        ).fetchone()
        if not app or event.get("organizationId") != app["org"]:
            raise web.HTTPForbidden()
        kind, action = event.get("type"), event.get("action")
        if kind == "Issue":
            issue = obj(event.get("data"))
            if issue.get("teamId") == app["team"] and (
                action == "remove"
                or issue.get("completedAt")
                or issue.get("canceledAt")
                or issue.get("archivedAt")
                or obj(issue.get("state") or {}).get("type")
                in ("completed", "canceled", "duplicate")
            ):
                db.execute(
                    "UPDATE threads SET stopped=1 WHERE issue=?",
                    (identifier(issue.get("id")),),
                )
            elif (
                issue.get("teamId") == app["team"]
                and action == "update"
                and obj(event.get("updatedFrom") or {}).get("delegateId") == app["app"]
                and "delegateId" in issue
                and issue["delegateId"] != app["app"]
            ):
                workflow.revoke(db, identifier(issue.get("id")))
            return
        if kind not in ("OAuthApp", "PermissionChange", "AgentSessionEvent"):
            return
        if event.get("oauthClientId") != app["client"]:
            raise web.HTTPForbidden()
        if kind == "OAuthApp":
            if action == "revoked":
                disable(db)
            return
        if event.get("appUserId") != app["app"]:
            raise web.HTTPForbidden()
        if kind == "PermissionChange":
            removed = event.get("removedTeamIds")
            if isinstance(removed, list) and app["team"] in removed:
                disable(db)
            return
        if action not in ("created", "prompted"):
            return
        if not db.execute(
            "INSERT OR IGNORE INTO deliveries VALUES(?)", (identifier(delivery),)
        ).rowcount:
            return
        record(db, config, app, event)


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
        raise web.HTTPForbidden()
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
        content = obj(prompt.get("content"))
        if content.get("type") != "prompt":
            return
        if prompt.get("agentSessionId") != thread:
            raise web.HTTPForbidden()
        actor = prompt.get("userId")
        activity = identifier(prompt.get("id"))
        body = content.get("body") or prompt.get("body")
        stop = prompt.get("signal") == "stop"
    if actor == app["app"]:
        return
    if not isinstance(actor, str) or actor not in config.actors:
        raise web.HTTPForbidden()
    db.execute(
        "INSERT OR IGNORE INTO threads(thread,issue) VALUES(?,?)", (thread, issue_id)
    )
    row = db.execute("SELECT * FROM threads WHERE thread=?", (thread,)).fetchone()
    if row["issue"] != issue_id:
        raise web.HTTPForbidden()
    if row["stopped"]:
        return
    if stop:
        db.execute("UPDATE threads SET stopped=1 WHERE thread=?", (thread,))
        return
    if not isinstance(body, str) or not body.strip():
        raise web.HTTPBadRequest()
    # Leave space for the envelope in the pinned SDK's 9P write.
    if len(json.dumps(body)) > 48000:
        raise web.HTTPRequestEntityTooLarge(
            max_size=48000, actual_size=len(json.dumps(body))
        )
    key = "session:" + thread if created else "prompt:" + activity
    inserted = db.execute(
        """INSERT OR IGNORE INTO inbox(request,thread,actor,mode,body,activity,received)
                        VALUES (?,?,?,'advice',?,?,?)""",
        (key, thread, actor, body, activity, time.time()),
    ).rowcount
    if not inserted:
        return
    if not created and github.command(db, config.github, key, thread, actor, body):
        return
    projects.receive(db, config, key, thread, actor, body, created)
    if created:
        workflow.candidate(db, event, thread, actor, app["app"])
        db.execute("UPDATE threads SET started=1 WHERE thread=?", (thread,))
        enqueue(db, key, "thought", "I’ll review the request and reply here.")
