"""Resolve a team's workflow and authorize narrow board writes on the host."""

import json
import logging
import time
from datetime import datetime

from . import drafts, packing, state
from .linear import Failure, Uncertain

LOG = logging.getLogger(__name__)

TEAM = """query Workflow($team: String!, $after: String) {
  team(id: $team) {
    id
    states(first: 250) { nodes { id name type } pageInfo { hasNextPage } }
    labels(first: 250, after: $after) {
      nodes { id name isGroup } pageInfo { hasNextPage endCursor }
    }
  }
}"""

# The session's type is shared by mentions and delegations. Check the
# authenticated actor and the latest actual change of delegate instead.
CURRENT = """query Delegation($thread: String!, $after: String, $log: Boolean! = false, $children: [ID!]! = []) {
  agentSession(id: $thread) {
    id createdAt dismissedAt archivedAt sourceComment { id } sourceMetadata
    appUser { id } creator { id app } url @include(if: $log)
    comment { user { id } url @include(if: $log) }
    issue {
      id team { id } project { id } delegate { id } state { id type } labelIds
      description @include(if: $log)
      children(first: 250, filter: {id: {in: $children}}) @include(if: $log) {
        nodes { id identifier url state { name } team { id } }
        pageInfo { hasNextPage }
      }
      archivedAt completedAt canceledAt trashed
      history(first: 50, after: $after, orderBy: createdAt) {
        pageInfo { hasNextPage endCursor }
        nodes { id createdAt actorId fromDelegate { id } toDelegate { id } }
      }
    }
  }
}"""

UPDATE = """mutation BoardUpdate($id: String!, $input: IssueUpdateInput!) {
  issueUpdate(id: $id, input: $input) { success issue { id } }
}"""

PROJECT = """query SampleProject($id: String!) {
  project(id: $id) { id teams(first: 250) { nodes { id } } }
}"""


def retire_samples(db):
    for row in db.execute(
        "SELECT thread FROM sample_threads JOIN threads USING(thread) WHERE stopped=0"
    ).fetchall():
        state.retire(db, row["thread"])


def resolve(items, selector, option):
    matches = [it for it in items if selector in (it["id"], it["name"])]
    if len(matches) != 1:
        raise ValueError(
            f"{option} {selector!r} is missing or ambiguous. Supply the exact state or label ID."
        )
    return matches[0]


async def configure(linear, args):
    if args.create_subissues and not args.work_log:
        raise ValueError("--create-subissues requires --work-log")
    if args.draft_pr and not args.sample_project:
        raise ValueError("--draft-pr requires --sample-project")
    if not args.draft_pr and (args.ci_check is not None or args.ci_app_id is not None):
        raise ValueError("CI settings require --draft-pr")
    if args.disable:
        with state.transaction(linear.db):
            retire_samples(linear.db)
            linear.db.execute("DELETE FROM workflow")
        print("Delegated board updates disabled.")
        return
    token = await linear.access()
    profile = policy = None
    if args.sample_project:
        project = (await linear.graphql(token, PROJECT, id=args.sample_project))[
            "project"
        ]
        if (
            not project
            or project["id"] != args.sample_project
            or {"id": linear.config.team} not in project["teams"]["nodes"]
        ):
            raise ValueError("Choose a project ID in the installed Linear team")
        repo, base, files = packing.snapshot(
            args.sample_repo or ".", args.sample_base or "HEAD"
        )
        await packing.probe()
        profile = (1, project["id"], repo, base, packing.PROFILE, json.dumps(files))
        print(f"Sample project {project['id']} in team {linear.config.team}")
        print(f"Worker {packing.PROFILE} using {repo} at {base}")
        if args.draft_pr:
            policy = await drafts.configure(linear, base, args.ci_check, args.ci_app_id)
        else:
            print(
                "Applying this profile permits private Linear patch uploads for verified delegations in this project."
            )
    elif args.sample_repo or args.sample_base:
        raise ValueError("Set --sample-project to enable the sample worker")
    labels, after = [], None
    while True:
        team = (
            await linear.graphql(token, TEAM, team=linear.config.team, after=after)
        )["team"]
        if not team or team["id"] != linear.config.team:
            raise ValueError("Check LINEAR_TEAM_ID and app permissions.")
        if team["states"]["pageInfo"]["hasNextPage"]:
            raise ValueError("Incomplete state catalog. Check the team's workflow.")
        labels.extend(team["labels"]["nodes"])
        page = team["labels"]["pageInfo"]
        if not args.needs_input or not page["hasNextPage"]:
            break
        if not page["endCursor"] or page["endCursor"] == after:
            raise ValueError("Incomplete label catalog. Check the team's labels.")
        after = page["endCursor"]
    states = team["states"]["nodes"]
    progress = resolve(states, args.in_progress, "--in-progress")
    review = resolve(states, args.in_review, "--in-review")
    if progress == review or any(s["type"] != "started" for s in (progress, review)):
        raise ValueError("Choose two distinct states of type started.")
    label = (
        resolve(labels, args.needs_input, "--needs-input") if args.needs_input else None
    )
    if label and label["isGroup"]:
        raise ValueError("Choose a label instead of a label group.")
    print("Team", team["id"])
    for role, item in (
        ("In progress", progress),
        ("In review", review),
        ("Needs input", label),
    ):
        print(role, f"{item['name']} ({item['id']})" if item else "disabled")
    print("Work log", "enabled" if args.work_log else "disabled")
    print(
        "Sub-issues", "create in this team" if args.create_subissues else "propose only"
    )
    if args.apply:
        with state.transaction(linear.db):
            old = linear.db.execute("SELECT * FROM sample_profile").fetchone()
            previous = linear.db.execute("SELECT * FROM draft_policy").fetchone()
            if old and (
                tuple(old) != profile
                or (tuple(previous) if previous else None) != policy
            ):
                retire_samples(linear.db)
            linear.db.execute(
                "INSERT OR REPLACE INTO workflow VALUES (1,?,?,?)",
                (progress["id"], review["id"], label and label["id"]),
            )
            if profile:
                linear.db.execute(
                    "INSERT INTO sample_profile VALUES(?,?,?,?,?,?)", profile
                )
            if policy:
                linear.db.execute(
                    "INSERT INTO draft_policy VALUES(?,?,?,?,?,?)", policy
                )
            if args.work_log:
                linear.db.execute(
                    "INSERT INTO work_log_settings VALUES (1,?)",
                    (args.create_subissues,),
                )
        print("Delegated board updates enabled.")
    else:
        print("Dry run. No workflow settings or issues changed.")


def candidate(db, event, thread, actor, app):
    """Only queue verification. No webhook field is sufficient to grant a write."""
    session = event["agentSession"]
    comment = session.get("comment")
    if (
        session.get("sourceCommentId")
        or session.get("sourceMetadata")
        or event.get("previousComments") is not None
        or (
            comment is not None
            and (not isinstance(comment, dict) or comment.get("userId") != app)
        )
    ):
        return
    db.execute(
        """INSERT INTO delegations(thread,actor)
                   SELECT ?,? FROM workflow""",
        (thread, actor),
    )


def eligible(session, row):
    """Check the session and its issue on every page of the handoff lookup."""
    if (
        not session
        or session["id"] != row["thread"]
        or session["dismissedAt"]
        or session["archivedAt"]
        or session["sourceComment"]
        or session["sourceMetadata"]
        or session["appUser"]["id"] != row["app"]
        or session["creator"] != {"id": row["actor"], "app": False}
        or (session["comment"] and session["comment"]["user"] != {"id": row["app"]})
    ):
        return False
    issue = session["issue"]
    if (
        not issue
        or (row["project"] and issue.get("project") != {"id": row["project"]})
        or issue["id"] != row["issue"]
        or issue["team"]["id"] != row["team"]
        or issue["delegate"] != {"id": row["app"]}
        or issue["archivedAt"]
        or issue["completedAt"]
        or issue["canceledAt"]
        or issue["trashed"]
        or issue["state"]["type"] in ("canceled", "completed", "duplicate")
    ):
        return False
    return True


async def handoff(linear, token, row, **options):
    """Find one unambiguous grant in the five seconds before session creation."""
    after = grant = None
    seen = set()
    while True:
        result = await linear.graphql(
            token, CURRENT, thread=row["thread"], after=after, **options
        )
        session = result["agentSession"]
        if not eligible(session, row):
            return None, None
        created = datetime.fromisoformat(session["createdAt"])
        history = session["issue"]["history"]
        for entry in history["nodes"]:
            when = datetime.fromisoformat(entry["createdAt"])
            if created.tzinfo is None or when.tzinfo is None:
                raise Failure()
            age = (created - when).total_seconds()
            if age > 5:  # Newest first. Older changes cannot authorize this session.
                return session, grant
            if entry["fromDelegate"] or entry["toDelegate"]:
                if (
                    grant
                    or age < 0
                    or entry["actorId"] != row["actor"]
                    or entry["toDelegate"] != {"id": row["app"]}
                ):
                    return None, None
                grant = entry["id"]

        # An initial grant must be recent. A pinned one may have moved down
        # through many pages of unrelated edits. Check for ambiguity across pages.
        page = history["pageInfo"]
        if not page["hasNextPage"] or (not grant and not row["generation"]):
            return session, grant
        after = page["endCursor"]
        if not after or after in seen:
            raise Failure()
        seen.add(after)


def changes(board, issue, action):
    """None denies a transition. An empty patch means the desired state already holds."""
    current = issue["state"]
    progress, review, label = board["progress"], board["review"], board["needs_input"]
    patch = {}
    if current["type"] in ("backlog", "unstarted") and action == "board.start":
        patch["stateId"] = progress
    elif current["type"] != "started":
        return None
    elif action == "board.start" and current["id"] == review and board["activity"]:
        patch["stateId"] = progress
    elif current["id"] == progress:
        if action == "board.ready":
            patch["stateId"] = review
    elif current["id"] != review or action != "board.ready":
        return None
    if action == "board.needs_input" and label and label not in issue["labelIds"]:
        patch["addedLabelIds"] = [label]
    elif (
        action in ("board.ready", "board.resumed")
        and board["owned_label"] in issue["labelIds"]
    ):
        patch["removedLabelIds"] = [board["owned_label"]]
    return patch


def active(linear, request, *, delivery=False):
    # A reply on a bound thread must still verify the original delegator,
    # even for GitHub feedback or after board editing has been disabled.
    row = linear.db.execute(
        """
        SELECT i.issue, i.thread, i.activity, d.actor, d.generation, d.owned_label,
               org, team, app, w.progress, w.review, w.needs_input, s.project
        FROM work_items i JOIN delegations d USING(thread)
        LEFT JOIN sample_threads s USING(thread)
        JOIN installation LEFT JOIN workflow w ON w.singleton=1
        WHERE request=? AND i.stopped=0 AND access IS NOT NULL AND team=?
        AND (? OR (w.singleton=1 AND i.actor=d.actor
                   AND i.mode IN ('checking','delegate','log_refresh','worker','result')))
    """,
        (request, linear.config.team, delivery),
    ).fetchone()
    if row and row["actor"] in linear.config.actors:
        return row


async def current(linear, key, *, delivery=False, **options):
    """Revalidate the same local authority before and after the provider read."""
    row = active(linear, key, delivery=delivery)
    if not row:
        return None
    token = await linear.access()
    if not active(linear, key, delivery=delivery):
        return None
    try:
        session, grant = await handoff(linear, token, row, **options)
    except Failure as err:
        if err.status not in (403, 404):
            raise
        session = grant = None
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        LOG.warning("Incomplete delegation data. Withholding delivery.")
        raise Failure() from None
    latest = active(linear, key, delivery=delivery)
    if not latest or latest["generation"] != row["generation"]:
        return None
    if row["generation"] and grant != row["generation"]:
        with state.transaction(linear.db):
            state.retire(linear.db, row["thread"])
        return None
    if grant:
        return latest, token, session, grant


async def require_delivery(linear, job):
    # The delivery queue already excludes stale generations.
    if job["generation"] is None or job["mode"] == "stop":
        return
    checked = await current(linear, job["request"], delivery=True)
    if not checked or checked[3] != job["generation"]:
        raise Failure(403)


def matches_patch(issue, patch):
    return (
        ("stateId" not in patch or patch["stateId"] == issue["state"]["id"])
        and all(label in issue["labelIds"] for label in patch.get("addedLabelIds", []))
        and all(
            label not in issue["labelIds"] for label in patch.get("removedLabelIds", [])
        )
    )


async def execute(linear, job):
    """Only the receiver holds a token. Recheck the grant on every attempt."""
    key, action = job["request"], job["kind"]
    if action == "board.ready":
        draft = drafts.get(linear.db, key.removeprefix("result:"))
        if draft and (
            draft["conclusion"] != "success" or not await drafts.current(linear, draft)
        ):
            return None
    checked = await current(linear, key)
    if not checked:
        return None
    row, token, session, grant = checked
    if job["generation"] != row["generation"]:
        return None
    if state.pending(linear.db, job):
        attempt = linear.db.execute(
            "SELECT patch FROM board_attempts WHERE id=?", (job["id"],)
        ).fetchone()
        if not attempt or not matches_patch(
            session["issue"], patch := json.loads(attempt[0])
        ):
            raise Uncertain("cannot confirm board update")
        return patch
    # A model's ready outcome alone can never put a sample into review.
    if (
        row["project"]
        and action == "board.ready"
        and not linear.db.execute(
            """SELECT 1 FROM patch_jobs j JOIN outbox o ON o.request='result:' || j.id
            WHERE o.request=? AND o.kind='response' AND o.remote IS NOT NULL
            AND j.thread=? AND j.stage='done' AND j.failure IS NULL
            AND j.asset IS NOT NULL AND j.patch IS NOT NULL""",
            (key, row["thread"]),
        ).fetchone()
    ):
        return None
    patch = changes(row, session["issue"], action)
    if patch is None or not active(linear, key):
        return None
    if not row["generation"]:
        if row["activity"] or action != "board.start":
            return None
        with state.transaction(linear.db):
            bound = linear.db.execute(
                """UPDATE OR IGNORE delegations SET generation=?
                WHERE thread=? AND generation IS NULL""",
                (grant, row["thread"]),
            )
            if not bound.rowcount:
                return None
            linear.db.execute(
                """UPDATE outbox SET generation=? WHERE generation IS NULL AND remote IS NULL
                AND request IN (SELECT request FROM inbox WHERE thread=?)""",
                (grant, row["thread"]),
            )
            linear.db.execute(
                """INSERT INTO sample_threads SELECT ?, project FROM sample_profile WHERE project=?""",
                (row["thread"], (session["issue"].get("project") or {}).get("id")),
            )
    if patch:
        with state.transaction(linear.db):
            state.begin_write(linear.db, job, "board update")
            linear.db.execute(
                "INSERT INTO board_attempts VALUES(?,?)", (job["id"], json.dumps(patch))
            )
        try:
            result = await linear.graphql(token, UPDATE, id=row["issue"], input=patch)
        except Failure as err:
            if err.rejected:
                state.finish_write(linear.db, job)
            raise
        update = result.get("issueUpdate") or {}
        if (
            not update.get("success")
            or (update.get("issue") or {}).get("id") != row["issue"]
        ):
            raise Failure()
    return patch


async def dispatch(linear, job):
    """Commit label ownership, the board receipt and any runnable turn together."""
    db = linear.db
    try:
        patch = await execute(linear, job)
    except Failure as err:
        if err.retry_edit(db, job):
            raise
        LOG.warning(
            "Could not verify or update the Linear workflow. Check the installed app."
        )
        patch = None
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        LOG.warning("Unexpected Linear workflow data. Withholding board access.")
        patch = None
    with state.transaction(db):
        allowed = patch is not None
        if allowed:
            state.finish_write(db, job)
            if "addedLabelIds" in patch or job["kind"] in (
                "board.ready",
                "board.resumed",
            ):
                owned = patch["addedLabelIds"][0] if "addedLabelIds" in patch else None
                db.execute(
                    "UPDATE delegations SET owned_label=? WHERE thread=? AND generation=?",
                    (owned, job["thread"], job["generation"]),
                )
        elif state.pending(db, job):
            raise Uncertain("cannot verify board update")
        if job["kind"] == "board.start":
            db.execute(
                """UPDATE inbox SET mode=? WHERE request=? AND mode='checking'""",
                ("delegate" if allowed else "advice", job["request"]),
            )
        db.execute(
            "UPDATE outbox SET remote=?,sent=?,problem=NULL WHERE id=?",
            ("applied" if allowed else "skipped", time.time(), job["id"]),
        )
