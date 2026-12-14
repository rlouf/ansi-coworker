"""Optional project settings and review requirements for the packing-list example."""

import json

from .. import state
from . import drafts, worker

PROJECT = """query SampleProject($id: String!) {
  project(id: $id) { id teams(first: 250) { nodes { id } } }
}"""


def retire(db):
    for row in db.execute(
        "SELECT thread FROM sample_threads JOIN threads USING(thread) WHERE stopped=0"
    ).fetchall():
        state.retire(db, row["thread"])


async def prepare(linear, token, args):
    if args.draft_pr and not args.sample_project:
        raise ValueError("--draft-pr requires --sample-project")
    if not args.draft_pr and (args.ci_check is not None or args.ci_app_id is not None):
        raise ValueError("CI settings require --draft-pr")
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
        repo, base, files = worker.snapshot(
            args.sample_repo or ".", args.sample_base or "HEAD"
        )
        await worker.probe()
        profile = (1, project["id"], repo, base, worker.PROFILE, json.dumps(files))
        print(f"Sample project {project['id']} in team {linear.config.team}")
        print(f"Worker {worker.PROFILE} using {repo} at {base}")
        if args.draft_pr:
            policy = await drafts.configure(linear, base, args.ci_check, args.ci_app_id)
        else:
            print(
                "Applying this profile permits private Linear patch uploads for verified delegations in this project."
            )
    elif args.sample_repo or args.sample_base:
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
