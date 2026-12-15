"""A model may propose a Linear project. Only a signed human decision can create it."""

import re
import secrets
import time
from uuid import uuid4

from jsonschema import Draft202012Validator

from ..contracts import PROJECT
from . import state
from .linear import Failure, Uncertain

PROJECT_VALIDATOR = Draft202012Validator(PROJECT)
CREATE = """mutation CreateProject($input: ProjectCreateInput!) {
  projectCreate(input: $input) { success project { id url } }
}"""
LOOKUP = """query ProjectById($id: String!) { project(id: $id) { id url } }"""
DECISION = re.compile(r"(create|cancel) project ([0-9a-f]{12})", re.IGNORECASE)


def receive(db, config, key, thread, actor, body, created):
    """Run inside the inbox transaction, after logical deduplication."""
    decision = None if created else DECISION.fullmatch(body.strip())
    if decision:
        # Never pass a decision through the model or reinterpret it as a new task.
        db.execute(
            "UPDATE inbox SET finished=1, mode='project_decision' WHERE request=?",
            (key,),
        )
        action, code = decision.groups()
        draft = db.execute(
            """
            SELECT d.* FROM project_drafts d JOIN inbox i USING(request)
            WHERE d.code=? AND i.thread=? AND i.actor=?
        """,
            (code.lower(), thread, actor),
        ).fetchone()
        if draft and draft["status"] == "created" and actor in config.project_creators:
            state.enqueue(
                db,
                key,
                "response",
                f"This project already exists. [Open project]({draft['url']})",
            )
            return
        if (
            not draft
            or actor not in config.project_creators
            or draft["status"] != "pending"
        ):
            state.enqueue(
                db,
                key,
                "response",
                "That project decision is unavailable. Ask for a new draft in the original thread.",
            )
            return
        create = action.lower() == "create"
        db.execute(
            "UPDATE project_drafts SET status=?,decision=? WHERE request=?",
            ("approved" if create else "cancelled", key, draft["request"]),
        )
        if create:
            state.enqueue(db, key, "project.create", draft["id"])
        else:
            state.enqueue(
                db, key, "response", "I’ve cancelled the draft. No project was created."
            )
        return

    # A revision from the requester invalidates the old decision, even if a
    # later webhook replays a selection from the original preview.
    if not created:
        db.execute(
            """UPDATE project_drafts SET status='superseded'
            WHERE status IN ('pending','eligible') AND request IN
            (SELECT request FROM inbox WHERE thread=? AND actor=? AND request!=?)""",
            (thread, actor, key),
        )
    if actor in config.project_creators:
        db.execute("INSERT INTO project_drafts(request) VALUES(?)", (key,))


def propose(db, request, project, body):
    """Store exactly the fields the requester will review. No target IDs in model output."""
    if not PROJECT_VALIDATOR.is_valid(project) or not all(
        value.strip() and value.isprintable() for value in project.values()
    ):
        return False
    name, summary = project["name"], project["summary"]
    code = secrets.token_hex(6)
    changed = db.execute(
        """UPDATE project_drafts SET id=?,code=?,name=?,summary=?,overview=?,status='pending'
        WHERE request=? AND status='eligible'""",
        (str(uuid4()), code, name, summary, body, request),
    )
    if not changed.rowcount:
        return False
    # Keep the draft literal, including code blocks and links taken from issues.
    content = f"{name}\n{summary}\n\n{body}"
    fence = "~" * (1 + max([2, *(len(m) for m in re.findall(r"~+", content))]))
    preview = (
        "Create this Linear project in the issue’s team with you as lead?\n\n"
        f"{fence}\n{content}\n{fence}\n\n"
        f"Choose an option, reply with `create project {code}` or `cancel project {code}`, "
        "or describe a revision."
    )
    state.enqueue(db, request, "elicitation", preview)
    return True


def selection(db, request):
    draft = db.execute(
        "SELECT code FROM project_drafts WHERE request=?", (request,)
    ).fetchone()
    if not draft or not draft[0]:
        return {}
    code = draft[0]
    return {
        "signal": "select",
        "signalMetadata": {
            "options": [
                {"label": "Create project", "value": f"create project {code}"},
                {"label": "Cancel", "value": f"cancel project {code}"},
            ]
        },
    }


def finish(db, row, url=None):
    """Replace the durable job with its thread reply in a single commit."""
    if url:
        kind, body = "response", f"Created the Linear project. [Open project]({url})"
    else:
        kind, body = (
            "error",
            "I couldn’t verify project creation. Check Linear before trying again.",
        )
    with state.transaction(db):
        if url:
            state.finish_write(db, row)
        db.execute(
            "UPDATE project_drafts SET status=?,url=? WHERE decision=?",
            ("created" if url else "failed", url, row["request"]),
        )
        db.execute(
            """UPDATE outbox SET kind=?,body=?,tries=0,due=?,problem=NULL WHERE id=?""",
            (kind, body, time.time(), row["id"]),
        )


def active(linear, row):
    draft = linear.db.execute(
        """
        SELECT d.*, i.actor, team FROM project_drafts d
        JOIN inbox i ON i.request=d.request
        JOIN inbox decision ON decision.request=d.decision
        JOIN threads t ON t.thread=i.thread JOIN installation
        WHERE d.decision=? AND d.id=? AND d.status IN ('approved','creating')
        AND decision.actor=i.actor AND decision.thread=i.thread
        AND t.stopped=0 AND access IS NOT NULL AND team=?
    """,
        (row["request"], row["body"], linear.config.team),
    ).fetchone()
    if not draft or draft["actor"] not in linear.config.project_creators:
        raise Failure(403)
    return draft


async def execute(linear, row):
    """Persist the UUID before sending. Reconcile an interrupted write by ID."""
    draft = active(linear, row)
    token = await linear.access()
    active(linear, row)
    if draft["status"] == "creating":
        result = await linear.graphql(token, LOOKUP, id=draft["id"])
        project = result.get("project")
        if not project:
            raise Uncertain("cannot confirm project creation")
    else:
        active(linear, row)
        with state.transaction(linear.db):
            linear.db.execute(
                "UPDATE project_drafts SET status='creating' WHERE id=?", (draft["id"],)
            )
            state.begin_write(linear.db, row, "project creation")
        try:
            data = await linear.graphql(
                token,
                CREATE,
                input={
                    "id": draft["id"],
                    "teamIds": [draft["team"]],
                    "leadId": draft["actor"],
                    "name": draft["name"],
                    "description": draft["summary"],
                    "content": draft["overview"],
                },
            )
        except Failure as err:
            if err.rejected:
                with state.transaction(linear.db):
                    state.finish_write(linear.db, row)
                    linear.db.execute(
                        "UPDATE project_drafts SET status='approved' WHERE id=? AND status='creating'",
                        (draft["id"],),
                    )
            raise
        result = data.get("projectCreate")
        if not isinstance(result, dict) or not result.get("success"):
            raise Failure()
        project = result.get("project")
    if not isinstance(project, dict) or project.get("id") != draft["id"]:
        raise Failure()
    url = project.get("url")
    if not isinstance(url, str) or not re.fullmatch(
        r"https://linear\.app/[^/\s()<>]+/project/[^\s()<>]+", url
    ):
        raise Failure()
    finish(linear.db, row, url)
