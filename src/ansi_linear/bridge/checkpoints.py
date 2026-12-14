"""Publish a delegated milestone through the same ordered outbox as its reply."""

import json
import re
import time
from uuid import uuid4

from .. import worklog
from . import state, workflow
from .linear import Failure, Uncertain

EDIT = """mutation UpdateWorkLog($id: String!, $input: IssueUpdateInput!) {
  issueUpdate(id: $id, input: $input) { success issue { id description } }
}"""
CREATE = """mutation CreateSubissue($input: IssueCreateInput!) {
  issueCreate(input: $input) { success issue { id parent { id } team { id } } }
}"""


class Conflict(Exception):
    """The host cannot establish ownership or verify a previous write."""

    def __init__(self, section=None):
        self.section = section


def settings(db):
    return db.execute("SELECT create_subissues FROM work_log_settings").fetchone()


def queue(db, row, data):
    """Attach the log to a real handoff or question. Never emit a second comment."""
    body, log = data["body"], data.get("work_log")
    if row["mode"] not in ("delegate", "worker", "result") or not worklog.valid(log):
        return body
    if policy := settings(db):
        # Enabling creation later must not promote a queued proposal to a write.
        payload = {"snapshot": log, "create": bool(policy["create_subissues"])}
        state.enqueue(db, row["request"], "work_log", json.dumps(payload))
    elif titles := worklog.proposals(log):
        body += "\n\n**Proposed sub-issues**\n\n" + "\n".join(
            f"- {title}" for title in titles.values()
        )
    return body


def previous(db, thread):
    """Never borrow a summary from a different conversation on this issue."""
    row = db.execute(
        """SELECT o.body FROM work_logs w JOIN outbox o USING(request)
        JOIN inbox i USING(request) WHERE i.thread=? AND o.kind='work_log'""",
        (thread,),
    ).fetchone()
    return json.loads(row[0])["snapshot"] if row else None


def child_changed(db, child_id, key):
    """A signed child state change refreshes only its saved, active parent."""
    inserted = db.execute(
        """INSERT OR IGNORE INTO inbox(request,thread,actor,mode,body,received,finished)
        SELECT ?,i.thread,i.actor,'log_refresh','',?,1
        FROM subissues c JOIN work_logs l USING(issue)
        JOIN work_items i ON i.request=l.request JOIN work_log_settings
        WHERE c.id=? AND i.stopped=0""",
        (key, time.time(), child_id),
    )
    if inserted.rowcount:
        state.enqueue(db, key, "work_log", "")


def link(url):
    if not isinstance(url, str) or not re.fullmatch(
        r"https://linear\.app/[^\s<>()]+", url
    ):
        raise Conflict()
    return url


def outputs(db, job, board, children, proposed):
    """Use only the children Linear still shows on this parent, in our team."""
    if children["pageInfo"]["hasNextPage"]:
        raise Conflict()
    live = {item["id"]: item for item in children["nodes"]}
    items = []
    for child in db.execute(
        "SELECT * FROM subissues WHERE issue=? ORDER BY rowid", (board["issue"],)
    ).fetchall():
        item = live.get(child["id"])
        proposed.pop(child["title_key"], None)
        title, pending = child["title"], child["pending_creation"]
        if not item or item["team"] != {"id": board["team"]}:
            if pending == job["id"]:
                # The child may not be visible yet. Retry the read only.
                raise Failure()
            if pending:
                items.append("Unverified — " + title)
            # A removed or moved child cannot be silently recreated.
            continue
        if not worklog.line(item["identifier"], 100) or not worklog.line(
            item["state"]["name"], 100
        ):
            raise Conflict()
        if pending:
            with state.transaction(db):
                db.execute(
                    "UPDATE subissues SET pending_creation=NULL WHERE id=?",
                    (child["id"],),
                )
                state.finish_write(db, {"id": pending})
        items.append(
            f"[{item['identifier']}](<{link(item['url'])}>) {title} — {item['state']['name']}"
        )
    return items


async def mutate(linear, job, token, query, **variables):
    try:
        return await linear.graphql(token, query, **variables)
    except Failure as err:
        if err.rejected:
            with state.transaction(linear.db):
                linear.db.execute("DELETE FROM log_attempts WHERE id=?", (job["id"],))
                linear.db.execute(
                    "DELETE FROM subissues WHERE pending_creation=?", (job["id"],)
                )
                state.finish_write(linear.db, job)
        raise


async def create_child(linear, job, board, token, key, title, discussion):
    # Reserve one UUID per normalized title on a parent, across retries and
    # later turns. An ambiguous response is resolved by reading the parent.
    db, child = linear.db, str(uuid4())
    with state.transaction(db):
        db.execute(
            "INSERT INTO subissues(issue,title_key,title,id,pending_creation) VALUES(?,?,?,?,?)",
            (board["issue"], key, title, child, job["id"]),
        )
        state.begin_write(db, job, "sub-issue creation")
    result = await mutate(
        linear,
        job,
        token,
        CREATE,
        input={
            "id": child,
            "teamId": board["team"],
            "parentId": board["issue"],
            "title": title,
            "description": f"[Parent discussion](<{discussion}>)",
            "useDefaultTemplate": False,
        },
    )
    created = result["issueCreate"]
    if not created["success"] or created["issue"] != {
        "id": child,
        "parent": {"id": board["issue"]},
        "team": {"id": board["team"]},
    }:
        raise Conflict()


def matches(description, section):
    owned = {"section": section, "digest": worklog.digest(section)}
    return worklog.replace_section(description, owned, section) == description


async def publish(linear, job, data, create):
    db = linear.db
    row = workflow.active(linear, job["request"])
    if not row or not row["generation"]:
        return None
    issue = row["issue"]
    saved = db.execute("SELECT * FROM work_logs WHERE issue=?", (issue,)).fetchone()
    attempt = db.execute(
        "SELECT section,original FROM log_attempts WHERE id=?", (job["id"],)
    ).fetchone()
    # Each iteration either returns or reserves a different proposed title.
    while True:
        ids = [
            r[0] for r in db.execute("SELECT id FROM subissues WHERE issue=?", (issue,))
        ]
        checked = await workflow.current(linear, job["request"], log=True, children=ids)
        if not checked:
            return None
        board, token, session, _ = checked
        description = session["issue"]["description"]
        if description is None:
            description = ""
        if attempt:
            if matches(description, attempt["section"]):
                return attempt["section"]
            if (
                not attempt["original"]
                or worklog.digest(description) == attempt["original"]
            ):
                raise Uncertain("cannot confirm description update")
            # A different replacement is authoritative. Preserve it and use
            # the thread for the handoff instead of writing the description.
            raise Conflict(attempt["section"])
        discussion = link((session["comment"] or {}).get("url") or session["url"])
        proposed = worklog.proposals(data)
        items = outputs(db, job, board, session["issue"]["children"], proposed)
        items.extend("Proposed — " + title for title in proposed.values())
        section = worklog.render(data, discussion, items)
        updated = worklog.replace_section(description, saved, section)
        if updated is None:
            raise Conflict(section)
        if proposed and create:
            key, title = next(iter(proposed.items()))
            await create_child(linear, job, board, token, key, title, discussion)
            continue
        if updated != description:
            with state.transaction(db):
                db.execute(
                    "INSERT INTO log_attempts VALUES(?,?,?)",
                    (job["id"], section, worklog.digest(description)),
                )
                state.begin_write(db, job, "description update")
            result = await mutate(
                linear, job, token, EDIT, id=issue, input={"description": updated}
            )
            changed = result["issueUpdate"]
            if (
                not changed["success"]
                or changed["issue"]["id"] != issue
                or not matches(changed["issue"]["description"], section)
            ):
                raise Failure()
        return section


def fallback(db, job, data, section):
    # Preserve the question or handoff. A separate response could close a wait.
    titles = ["Proposed — " + title for title in worklog.proposals(data).values()]
    note = "I couldn’t safely update the Work log. Check Linear before retrying any changes."
    note += "\n\n" + (section or worklog.render(data, None, titles))
    if job["mode"] == "log_refresh":
        state.enqueue(db, job["request"], "thought", "A sub-issue changed. " + note)
    else:
        db.execute(
            """UPDATE outbox SET body=body || ? WHERE request=?
            AND kind IN ('response','elicitation','error','thought') AND remote IS NULL""",
            ("\n\n" + note, job["request"]),
        )


async def dispatch(linear, job):
    db = linear.db
    refresh = job["mode"] == "log_refresh"
    payload = {} if refresh else json.loads(job["body"])
    data = previous(db, job["thread"]) if refresh else payload["snapshot"]
    policy = settings(db)
    section, failure = None, None
    if policy and data:
        try:
            create = (
                policy["create_subissues"]
                and payload.get("create")
                and job["mode"] == "delegate"
            )
            section = await publish(linear, job, data, create)
        except Failure as err:
            if (
                state.pending(db, job)
                or err.status == 429
                or (err.status not in (400, 403, 404) and job["tries"] < 3)
            ):
                raise
            failure = Conflict()
        except Conflict as err:
            failure = err
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            failure = Conflict()
    with state.transaction(db):
        row = workflow.active(linear, job["request"])
        if row and section:
            request = job["request"]
            if refresh:
                request = db.execute(
                    "SELECT request FROM work_logs WHERE issue=?", (row["issue"],)
                ).fetchone()[0]
            db.execute(
                "INSERT OR REPLACE INTO work_logs VALUES(?,?,?,?)",
                (row["issue"], request, section, worklog.digest(section)),
            )
            state.finish_write(db, job)
        elif row and failure:
            if state.pending(db, job) and not failure.section:
                raise Uncertain("cannot verify work log")
            state.finish_write(db, job)
            fallback(db, job, data, failure.section)
        elif state.pending(db, job):
            raise Uncertain("cannot verify work log")
        db.execute("DELETE FROM log_attempts WHERE id=?", (job["id"],))
        db.execute(
            "UPDATE outbox SET remote=?,sent=?,problem=NULL WHERE id=?",
            (
                "applied" if section else "thread" if failure else "skipped",
                time.time(),
                job["id"],
            ),
        )
