"""Optional specialist for the packing-list walkthrough. No providers on import."""

import json

AGENT = "packer"
SESSION = "agent/packer/packing-"
OUTPUT = "packing.proposal"
EVENTS = {"worker": "packing.request", "result": "work.finished"}


def extend(schema):
    """The example adds an outcome and one decision to the common result."""
    from copy import deepcopy

    schema = deepcopy(schema)
    props = schema["properties"]
    props["outcome"]["enum"].append("implement")
    props["empty"] = {"type": "string", "enum": ["array", "silent"]}
    schema["dependentSchemas"]["empty"] = {
        "required": ["outcome"],
        "properties": {"outcome": {"const": "implement"}},
    }
    return schema


SCHEMA = """
CREATE TABLE IF NOT EXISTS sample_profile (
    singleton INTEGER PRIMARY KEY REFERENCES workflow ON DELETE CASCADE,
    project TEXT NOT NULL, repo TEXT NOT NULL, base TEXT NOT NULL,
    profile TEXT NOT NULL, files TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sample_threads (
    thread TEXT PRIMARY KEY REFERENCES threads, project TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS patch_jobs (
    id TEXT PRIMARY KEY REFERENCES outbox, thread TEXT NOT NULL REFERENCES threads,
    decision TEXT NOT NULL, stage TEXT NOT NULL,
    source TEXT, tests TEXT, patch TEXT, asset TEXT, failure TEXT
);
CREATE INDEX IF NOT EXISTS patch_by_thread ON patch_jobs(thread,stage);
CREATE TABLE IF NOT EXISTS draft_policy (
    singleton INTEGER PRIMARY KEY REFERENCES workflow ON DELETE CASCADE,
    repo TEXT NOT NULL, repo_id INTEGER NOT NULL, base_ref TEXT NOT NULL,
    check_name TEXT NOT NULL, app_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS drafts (
    work TEXT PRIMARY KEY REFERENCES patch_jobs, generation TEXT NOT NULL,
    repo TEXT NOT NULL, repo_id INTEGER NOT NULL,
    base_ref TEXT NOT NULL, base_sha TEXT NOT NULL, branch TEXT NOT NULL,
    parent TEXT NOT NULL, head TEXT, number INTEGER, url TEXT,
    run INTEGER, conclusion TEXT
);
CREATE INDEX IF NOT EXISTS draft_branch ON drafts(repo_id,branch);
-- A fast check can arrive before GitHub returns the new PR number or head.
CREATE TABLE IF NOT EXISTS check_events (
    repo_id INTEGER NOT NULL, run INTEGER NOT NULL, work TEXT NOT NULL REFERENCES drafts,
    number INTEGER NOT NULL, head TEXT NOT NULL, conclusion TEXT NOT NULL,
    PRIMARY KEY (repo_id,run)
);
"""

SCHEDULABLE = """
-- Serialize revisions behind their correlated result, even during a restart.
CREATE TEMP VIEW schedulable AS
SELECT i.* FROM work_items i WHERE i.mode IN ('worker','result') OR (
    NOT EXISTS (SELECT 1 FROM patch_jobs j WHERE j.thread=i.thread
                AND j.stage NOT IN ('done','ci','superseded','cancelled'))
    AND NOT EXISTS (SELECT 1 FROM outbox o JOIN inbox b USING(request)
        WHERE b.thread=i.thread AND o.kind='work.start' AND o.remote IS NULL))
"""


def event(row):
    """The host supplies the authenticated address after decoding the task."""
    return EVENTS[row["mode"]], json.loads(row["body"])


def cancel_thread(db, thread):
    db.execute(
        "UPDATE patch_jobs SET stage='cancelled' WHERE thread=? AND stage!='done'",
        (thread,),
    )


def cancel(db, key):
    db.execute(
        "UPDATE patch_jobs SET stage='cancelled' WHERE id=?", (key.split(":", 1)[1],)
    )


def covered(db, row):
    stage = "writing" if row["mode"] == "worker" else "result"
    return not db.execute(
        "SELECT 1 FROM patch_jobs WHERE id=? AND thread=? AND stage=?",
        (row["request"].split(":", 1)[1], row["thread"], stage),
    ).fetchone()


def fail(db, row):
    from ansi_coworker.bridge import state

    from . import patches

    key = row["request"]
    if row["mode"] == "result":
        # The host can still deliver a verified artifact or its recorded
        # failure if the liaison never returns to write the introduction.
        patches.handoff(db, row, None)
        return
    if row["mode"] == "worker":
        message = (
            "I saved the brief and your decision, but the specialist stopped before "
            "I could verify a patch. Ask the operator to check ansi, then reply here "
            "to request a revision."
        )
        db.execute(
            "UPDATE patch_jobs SET stage='done',failure=? WHERE id=? AND stage='writing'",
            (message, key.removeprefix("worker:")),
        )
        state.enqueue(db, key, "error", message)


def trace(db, request, query, rows):
    job = db.execute(
        """SELECT j.id, j.stage FROM outbox o JOIN patch_jobs j ON j.id=o.id
        WHERE o.request=? AND o.kind='work.start'""",
        (request,),
    ).fetchone()
    if not job:
        return rows
    for mode in ("worker", "result"):
        rows.extend(db.execute(query, (mode + ":" + job["id"],)))
    return [dict(row, patch_stage=job["stage"]) for row in rows]


def health(db):
    return {
        "waiting_ci": db.execute(
            "SELECT count(*) FROM patch_jobs WHERE stage='ci'"
        ).fetchone()[0]
    }


def describe(db, row, payload):
    from . import patches

    if phase := patches.phase(db, row):
        payload["sample_patch"] = phase


def complete(db, row, data):
    from . import patches

    handler = patches.proposal if row["mode"] == "worker" else patches.handoff
    handler(db, row, data)


def question(db, row, body):
    from . import patches

    return patches.question(db, row, body)


def handle_update(db, row, data):
    from . import patches

    if data.get("outcome") == "implement" and not patches.target(db, row["thread"]):
        from ansi_coworker.bridge import state

        state.enqueue(
            db,
            row["request"],
            "error",
            "This thread has no authorized implementation task.",
        )
        return True
    return patches.handle_update(db, row, data)


async def schedule(db, root, group, tests):
    from . import patches

    await patches.schedule(db, root, group, tests)


async def dispatch(linear, row):
    from . import patches

    await patches.dispatch(linear, row)


def accept(db, config, delivery, event):
    from . import drafts

    return drafts.accept(db, config, delivery, event)


PROJECT = """query SampleProject($id: String!) {
  project(id: $id) { id teams(first: 250) { nodes { id } } }
}"""


def retire(db):
    from ansi_coworker.bridge import inbox

    for row in db.execute(
        "SELECT thread FROM sample_threads JOIN threads USING(thread) WHERE stopped=0"
    ).fetchall():
        inbox.retire(db, row["thread"])


async def prepare(
    linear,
    token,
    *,
    draft_pr=False,
    sample_project=None,
    sample_repo=None,
    sample_base=None,
    ci_check=None,
    ci_app_id=None,
):
    from . import drafts, worker

    if draft_pr and not sample_project:
        raise ValueError("--draft-pr requires --sample-project")
    if not draft_pr and (ci_check is not None or ci_app_id is not None):
        raise ValueError("CI settings require --draft-pr")
    profile = policy = None
    if sample_project:
        project = (await linear.graphql(token, PROJECT, id=sample_project))["project"]
        if (
            not project
            or project["id"] != sample_project
            or {"id": linear.config.team} not in project["teams"]["nodes"]
        ):
            raise ValueError("Choose a project ID in the installed Linear team")
        repo, base, files = worker.snapshot(sample_repo or ".", sample_base or "HEAD")
        await worker.probe()
        profile = (1, project["id"], repo, base, worker.PROFILE, json.dumps(files))
        print(f"Sample project {project['id']} in team {linear.config.team}")
        print(f"Worker {worker.PROFILE} using {repo} at {base}")
        if draft_pr:
            policy = await drafts.configure(linear, base, ci_check, ci_app_id)
        else:
            print(
                "Applying this profile permits private Linear patch uploads for verified delegations in this project."
            )
    elif sample_repo or sample_base:
        raise ValueError("Set --sample-project to enable the sample worker")
    return profile, policy


def retire_changed(db, profile, policy):
    old = db.execute("SELECT * FROM sample_profile").fetchone()
    previous = db.execute("SELECT * FROM draft_policy").fetchone()
    if old and (
        tuple(old) != profile or (tuple(previous) if previous else None) != policy
    ):
        retire(db)


async def ready(linear, job):
    """Require a delivered, tested patch and current CI for a published draft."""
    from . import drafts

    db = linear.db
    if not db.execute(
        "SELECT 1 FROM sample_threads WHERE thread=?", (job["thread"],)
    ).fetchone():
        return True
    key = job["request"]
    if not db.execute(
        """SELECT 1 FROM patch_jobs j JOIN outbox o ON o.request='result:' || j.id
        WHERE o.request=? AND o.kind='response' AND o.remote IS NOT NULL
        AND j.thread=? AND j.stage='done' AND j.failure IS NULL
        AND j.asset IS NOT NULL AND j.patch IS NOT NULL""",
        (key, job["thread"]),
    ).fetchone():
        return False
    draft = drafts.get(db, key.removeprefix("result:"))
    return not draft or (
        draft["conclusion"] == "success" and await drafts.current(linear, draft)
    )


def project(db, thread):
    row = db.execute(
        "SELECT project FROM sample_threads WHERE thread=?", (thread,)
    ).fetchone()
    return row and row[0]


def save(db, profile, policy):
    if profile:
        db.execute("INSERT INTO sample_profile VALUES(?,?,?,?,?,?)", profile)
    if policy:
        db.execute("INSERT INTO draft_policy VALUES(?,?,?,?,?,?)", policy)


def bind(db, thread, issue):
    db.execute(
        "INSERT INTO sample_threads SELECT ?, project FROM sample_profile WHERE project=?",
        (thread, (issue.get("project") or {}).get("id")),
    )
