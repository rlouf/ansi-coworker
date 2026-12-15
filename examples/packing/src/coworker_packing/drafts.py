"""Host-only GitHub publishing for one pinned sample project."""

import base64
import hashlib
import re

from aiohttp import ClientError

from ansi_coworker.bridge import state
from ansi_coworker.bridge.linear import Failure
from . import worker

API = "https://api.github.com"
LOOKUP = """query SampleDraft($owner:String!, $name:String!, $branch:String!, $ref:String!, $work:Boolean!) {
  repository(owner:$owner, name:$name) {
    id databaseId nameWithOwner defaultBranchRef { name target { oid } }
    ref(qualifiedName:$ref) @include(if:$work) { id name target { oid } }
    pullRequests(first:2, headRefName:$branch, states:[OPEN,CLOSED,MERGED]) @include(if:$work) {
      nodes {
        number state isDraft headRefName headRefOid baseRefName baseRefOid
        headRepository { id }
      }
    }
  }
}"""
BRANCH = """mutation SampleBranch($input: CreateRefInput!) {
  createRef(input:$input) { ref { id } }
}"""
COMMIT = """mutation SampleCommit($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input:$input) { commit { oid } }
}"""
PULL = """mutation SamplePull($input: CreatePullRequestInput!) {
  createPullRequest(input:$input) { pullRequest { number } }
}"""


class Conflict(Exception):
    """The configured destination or expected head can no longer be established."""


async def request(linear, query=None, *, commit=None, **variables):
    gh = linear.config.github
    if not gh or not gh.publish_token:
        raise Conflict()
    headers = {
        "Authorization": f"Bearer {gh.publish_token}",
        "Accept": "application/vnd.github+json",
    }
    if commit:
        url = f"{API}/repos/{gh.repo}/commits/{commit}"
        call = linear.http.get(url, headers=headers, allow_redirects=False)
    else:
        call = linear.http.post(
            API + "/graphql",
            json={"query": query, "variables": variables},
            headers=headers,
            allow_redirects=False,
        )
    try:
        async with call as response:
            if response.status in (401, 403, 404):
                raise Conflict()
            if response.status != 200:
                raise Failure()
            data = await response.json()
            if commit:
                return data
            if data.get("errors") or not data.get("data"):
                raise Failure()
            return data["data"]
    except (ClientError, TimeoutError, ValueError):
        raise Failure() from None


async def lookup(linear, draft=None):
    gh = linear.config.github
    if not gh or (draft and gh.repo.casefold() != draft["repo"].casefold()):
        raise Conflict()
    owner, name = gh.repo.split("/")
    branch = draft["branch"] if draft else ""
    data = await request(
        linear,
        LOOKUP,
        owner=owner,
        name=name,
        branch=branch,
        ref="refs/heads/" + branch,
        work=bool(draft),
    )
    repo = data["repository"]
    if not repo or repo["nameWithOwner"].casefold() != gh.repo.casefold():
        raise Conflict()
    if draft:
        base = repo["defaultBranchRef"]
        if (
            repo["databaseId"] != draft["repo_id"]
            or base["name"] != draft["base_ref"]
            or base["target"]["oid"] != draft["base_sha"]
            or branch == base["name"]
        ):
            raise Conflict()
    return repo


async def configure(linear, base, check, app_id):
    if (
        not check
        or not check.strip()
        or len(check) > 100
        or not check.isprintable()
        or not app_id
        or not 0 < app_id < 2**63
    ):
        raise ValueError("Supply the required --ci-check and its numeric --ci-app-id")
    try:
        repo = await lookup(linear)
        ref = repo["defaultBranchRef"]
        if ref["target"]["oid"] != base or not repo["databaseId"]:
            raise ValueError(
                "Pin the current default branch commit of the configured GitHub repository"
            )
        print(
            f"Draft PRs in {repo['nameWithOwner']} ({repo['databaseId']}) against {ref['name']}"
        )
        print(f"Required check {check} from GitHub App {app_id}")
        return (
            1,
            repo["nameWithOwner"],
            repo["databaseId"],
            ref["name"],
            check,
            app_id,
        )
    except (Conflict, Failure, KeyError, TypeError, AttributeError):
        raise ValueError(
            "Verify ANSI_LINEAR_GITHUB_REPO, GITHUB_WEBHOOK_SECRET and the separate ANSI_LINEAR_PUBLISH_TOKEN"
        ) from None


def reserve(db, job):
    """Fix the destination and parent before any network call. Revisions share a PR."""
    policy = db.execute("SELECT * FROM draft_policy").fetchone()
    if not policy:
        return False
    grant = db.execute(
        """SELECT generation,base FROM delegations JOIN sample_threads USING(thread)
        JOIN sample_profile USING(project) WHERE thread=?""",
        (job["thread"],),
    ).fetchone()
    prior = db.execute(
        "SELECT * FROM drafts WHERE generation=? AND url IS NOT NULL ORDER BY rowid DESC LIMIT 1",
        (grant["generation"],),
    ).fetchone()
    db.execute(
        """INSERT INTO drafts(work,generation,repo,repo_id,base_ref,base_sha,branch,parent,number)
        VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            job["id"],
            grant["generation"],
            policy["repo"],
            policy["repo_id"],
            policy["base_ref"],
            grant["base"],
            prior["branch"] if prior else "ansi/packing-" + job["id"],
            prior["head"] if prior else grant["base"],
            prior["number"] if prior else None,
        ),
    )
    return True


def get(db, work):
    return db.execute("SELECT * FROM drafts WHERE work=?", (work,)).fetchone()


def inspect(repo, draft):
    """Only an open, same-repository draft at the pinned base can be updated."""
    ref, pulls = repo["ref"], repo["pullRequests"]["nodes"]
    if not ref:
        if pulls or draft["number"] or draft["head"]:
            raise Conflict()
        return None, None
    head = ref["target"]["oid"]
    if ref["name"] != draft["branch"] or not re.fullmatch("[0-9a-f]{40}", head):
        raise Conflict()
    if not pulls and not draft["number"]:
        return head, None
    if len(pulls) != 1:
        raise Conflict()
    pr = pulls[0]
    if (
        pr["state"] != "OPEN"
        or pr["isDraft"] is not True
        or pr["headRepository"]["id"] != repo["id"]
        or pr["headRefName"] != draft["branch"]
        or pr["baseRefName"] != draft["base_ref"]
        or pr["baseRefOid"] != draft["base_sha"]
        or type(pr["number"]) is not int
        or not 0 < pr["number"] < 2**63
        or (draft["number"] and pr["number"] != draft["number"])
    ):
        raise Conflict()
    if pr["headRefOid"] != head:
        raise Failure()  # GitHub can still be updating the PR after a push.
    return head, pr["number"]


def contents(job):
    return {
        f"{worker.DIRECTORY}/{name}": worker.normalized(job[field]).encode()
        for field, name in (("source", "packlist.py"), ("tests", "test_json.py"))
    }


async def recover_commit(linear, draft, head, files, message):
    """A lost mutation response never grants ownership of a foreign commit."""
    result = await request(linear, commit=head)
    prior = linear.db.execute(
        """SELECT j.* FROM drafts d JOIN patch_jobs j ON j.id=d.work
        WHERE d.generation=? AND d.head=?""",
        (draft["generation"], draft["parent"]),
    ).fetchone()
    old = contents(prior) if prior else {}
    expected = {
        path: hashlib.sha1(
            b"blob " + str(len(data)).encode() + b"\0" + data
        ).hexdigest()
        for path, data in files.items()
        if old.get(path) != data
    }
    if (
        result["sha"] != head
        or result["commit"]["message"].strip() != message
        or [p["sha"] for p in result["parents"]] != [draft["parent"]]
        or {f["filename"]: f["sha"] for f in result["files"]} != expected
    ):
        raise Conflict()


async def publish(linear, job, change, authorized):
    """Reconcile before every mutation. GitHub compares the expected head atomically."""
    db = linear.db
    work = change["id"]
    files = contents(change)
    message = f"Update packing-list JSON export ({work})"
    for _ in range(4):  # At most createRef, createCommitOnBranch, createPullRequest.
        draft = get(db, work)
        if not draft or not await authorized():
            raise Conflict()
        repo = await lookup(linear, draft)
        head, number = inspect(repo, draft)
        pending = db.execute(
            "SELECT effect FROM pending_writes WHERE id=?", (job["id"],)
        ).fetchone()
        sent = pending[0] if pending else None
        if not head:
            query, effect = BRANCH, "GitHub branch"
            values = {
                "name": "refs/heads/" + draft["branch"],
                "repositoryId": repo["id"],
                "oid": draft["base_sha"],
            }
        elif head == draft["parent"]:
            if draft["head"] or (not draft["number"] and (number or not sent)):
                raise Conflict()
            query, effect = COMMIT, "GitHub commit"
            values = {
                "branch": {"id": repo["ref"]["id"]},
                "expectedHeadOid": head,
                "message": {"headline": message},
                "fileChanges": {
                    "additions": [
                        {"path": path, "contents": base64.b64encode(data).decode()}
                        for path, data in files.items()
                    ]
                },
            }
        else:
            if not draft["head"] and sent == "GitHub commit" and await authorized():
                await recover_commit(linear, draft, head, files, message)
                db.execute("UPDATE drafts SET head=? WHERE work=?", (head, work))
            elif head != draft["head"]:
                raise Conflict()
            if number:
                if not draft["number"] and sent != "GitHub draft PR":
                    raise Conflict()
                return number, f"https://github.com/{draft['repo']}/pull/{number}"
            query, effect = PULL, "GitHub draft PR"
            values = {
                "repositoryId": repo["id"],
                "headRefName": draft["branch"],
                "baseRefName": draft["base_ref"],
                "draft": True,
                "maintainerCanModify": False,
                "title": "Add JSON export to the packing list",
                "body": "Review the CLI and JSON tests. Local sandbox checks passed. A human decides whether to merge.",
            }

        if not await authorized(refresh=True):
            raise Conflict()
        with state.transaction(db):
            state.finish_write(db, job)
            state.begin_write(db, job, effect)
        data = await request(linear, query, input=values)
        if query == COMMIT:
            db.execute(
                "UPDATE drafts SET head=? WHERE work=?",
                (data["createCommitOnBranch"]["commit"]["oid"], work),
            )
    raise Failure()


async def current(linear, draft):
    try:
        head, number = inspect(await lookup(linear, draft), draft)
        return bool(
            draft["number"] and number == draft["number"] and head == draft["head"]
        )
    except (Conflict, KeyError, TypeError, AttributeError):
        return False


def match_check(db, work):
    """Match both arrival orders, including a check that beat the PR receipt."""
    matched = db.execute(
        """SELECT e.run,e.conclusion FROM check_events e JOIN drafts d USING(work)
        JOIN patch_jobs j ON j.id=d.work
        WHERE work=? AND j.stage='ci' AND d.run IS NULL
        AND d.head=e.head AND d.number=e.number ORDER BY e.rowid LIMIT 1""",
        (work,),
    ).fetchone()
    if matched:
        db.execute(
            "UPDATE drafts SET run=?,conclusion=? WHERE work=?", (*matched, work)
        )
        state.enqueue(db, "worker:" + work, "work.ci", "")
        return True
    return False


def accept(db, config, delivery, event):
    """Accept only a signed terminal run for our exact app, check, branch, PR and head."""
    if event.get("action") != "completed":
        return False
    try:
        repo = event["repository"]
        run = event["check_run"]
        head = run["head_sha"]
        if (
            repo["full_name"].casefold() != config.github.repo.casefold()
            or run["status"] != "completed"
            or not isinstance(run["name"], str)
            or not re.fullmatch("[0-9a-f]{40}", head)
            or not re.fullmatch("[a-z_]{1,32}", run["conclusion"])
        ):
            return False
        repo_id, app_id, run_id = repo["id"], run["app"]["id"], run["id"]
        if not all(type(v) is int and 0 < v < 2**63 for v in (repo_id, app_id, run_id)):
            return False
        with state.transaction(db):
            for pull in run["pull_requests"]:
                number = pull["number"]
                if (
                    type(number) is not int
                    or not 0 < number < 2**63
                    or pull["head"]["sha"] != head
                    or pull["head"]["repo"]["id"] != repo_id
                    or pull["base"]["repo"]["id"] != repo_id
                    or not isinstance(pull["head"]["ref"], str)
                    or not isinstance(pull["base"]["ref"], str)
                    or not isinstance(pull["base"]["sha"], str)
                ):
                    continue
                row = db.execute(
                    """SELECT d.work,g.actor FROM drafts d JOIN patch_jobs j ON j.id=d.work
                    JOIN delegations g ON g.thread=j.thread AND g.generation=d.generation
                    JOIN threads t ON t.thread=g.thread JOIN draft_policy p ON p.repo_id=d.repo_id
                    JOIN installation i
                    WHERE d.repo_id=? AND d.repo=? COLLATE NOCASE AND d.branch=? AND d.base_ref=?
                    AND d.base_sha=? AND p.app_id=? AND p.check_name=? AND j.stage IN ('publishing','ci')
                    AND t.stopped=0 AND i.access IS NOT NULL AND i.team=?
                    AND d.run IS NULL AND d.parent!=?
                    AND (d.number IS NULL OR d.number=?) AND (d.head IS NULL OR d.head=?)""",
                    (
                        repo_id,
                        repo["full_name"],
                        pull["head"]["ref"],
                        pull["base"]["ref"],
                        pull["base"]["sha"],
                        app_id,
                        run["name"],
                        config.team,
                        head,
                        number,
                        head,
                    ),
                ).fetchone()
                if not row or row["actor"] not in config.actors:
                    continue
                if not db.execute(
                    "INSERT OR IGNORE INTO deliveries VALUES(?)",
                    ("github:" + delivery,),
                ).rowcount:
                    return False
                db.execute(
                    "INSERT INTO delivery_requests SELECT ?,request FROM outbox WHERE id=?",
                    ("github:" + delivery, row["work"]),
                )
                if db.execute(
                    "INSERT OR IGNORE INTO check_events VALUES(?,?,?,?,?,?)",
                    (repo_id, run_id, row["work"], number, head, run["conclusion"]),
                ).rowcount:
                    return match_check(db, row["work"])
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return False
    return False
