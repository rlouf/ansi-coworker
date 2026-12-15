"""Host Git operations. Only bare Git data and explicitly submitted blobs live here."""

import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

from ..github_app import GitHubError, api, check
from . import github, github_policy, state

BLOCK = 192 * 1024
MAX_EDIT = 24 * 1024 * 1024


def git(root, *args, data=b"", token=None, output=subprocess.PIPE):
    # No inherited credentials, shell, local/global filters, submodules or hooks.
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_AUTHOR_NAME": "ansi-coworker",
        "GIT_AUTHOR_EMAIL": "ansi-coworker@users.noreply.github.com",
        "GIT_COMMITTER_NAME": "ansi-coworker",
        "GIT_COMMITTER_EMAIL": "ansi-coworker@users.noreply.github.com",
    }
    if token:
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader",
            GIT_CONFIG_VALUE_0="Authorization: Basic " + auth,
        )
    result = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "http.followRedirects=false",
            *args,
        ],
        cwd=root,
        env=env,
        input=data,
        stderr=subprocess.DEVNULL,
        stdout=output,
        timeout=120,
        check=False,
    )
    check(
        result.returncode == 0,
        "Git failed. Check access, branch rules and the selected changes.",
    )
    return (result.stdout or b"").strip().decode()


def remote(repo):
    return f"https://github.com/{repo}.git"


def identity(token, repo):
    info = api(token, f"/repos/{repo}")
    check(
        info["full_name"].casefold() == repo.casefold()
        and type(info["id"]) is int
        and info["id"] > 0,
        "The repository moved. Check the destination in GitHub.",
    )
    return info["id"], info["default_branch"]


def clone(db, app, repo, path, offset, revision=None):
    """One immutable snapshot per request and repo, outside every guest mount."""
    if not path.exists():
        check(offset == 0, "Restart the checkout.")
        token = app.token(repo, review=bool(revision))
        repo_id, base = identity(token, repo)
        branch = base
        if revision:
            expected = draft_head(token, repo, revision, repo_id, base)
            if expected != revision["expected"]:
                # The last turn may have died after GitHub accepted the push.
                # Only recover an exact child recorded before that push.
                recovered = db.execute(
                    """UPDATE repo_revisions SET confirmed=1
                       WHERE draft=? AND parent=? AND head=? AND confirmed=0 AND request!=?""",
                    (
                        revision["draft"],
                        revision["expected"],
                        expected,
                        revision["request"],
                    ),
                )
                check(
                    recovered.rowcount,
                    "Someone else updated the draft. Check GitHub before continuing.",
                )
            branch = revision["branch"]
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            stage = Path(tmp)
            git(
                stage,
                "clone",
                "--bare",
                "--no-tags",
                "--depth=1",
                "--single-branch",
                "--branch",
                branch,
                "--",
                remote(repo),
                "objects.git",
                token=token,
            )
            bare = stage / "objects.git"
            check(
                git(bare, "symbolic-ref", "HEAD") == "refs/heads/" + branch,
                "The branch changed. Retry the checkout.",
            )
            parent = git(bare, "rev-parse", "--verify", "HEAD^{commit}")
            if revision:
                check(parent == expected, "The draft changed. Check GitHub.")
            with (stage / "source").open("wb") as stream:
                git(bare, "archive", "--format=tar.gz", parent, output=stream)
            (stage / "metadata").write_text(json.dumps([repo_id, branch, parent]))
            stage.rename(path)
    repo_id, base, parent = json.loads((path / "metadata").read_text())
    with (path / "source").open("rb") as stream:
        stream.seek(offset)
        chunk = stream.read(BLOCK)
        return {
            "sha": parent,
            "base": base,
            "data": base64.b64encode(chunk).decode(),
            "more": bool(stream.read(1)),
        }


def upload(path, offset, data):
    chunk = base64.b64decode(data, validate=True)
    check(
        0 < len(chunk) <= 32768 and offset + len(chunk) <= MAX_EDIT,
        "The selected files exceed the upload limit.",
    )
    with (path / "submission").open("wb" if offset == 0 else "r+b") as stream:
        check(stream.seek(0, 2) == offset, "Restart the submission.")
        stream.write(chunk)
    return {"received": offset + len(chunk)}


def submission(db, request, path, digest, head):
    """A retry must present the exact bytes that produced the reserved commit."""
    raw = (path / "submission").read_bytes()
    check(hashlib.sha256(raw).hexdigest() == digest, "Incomplete submission. Retry.")
    if head:
        saved = db.execute(
            "SELECT digest FROM repo_submissions WHERE request=?", (request,)
        ).fetchone()
        # A pre-upgrade reservation cannot prove which upload was accepted.
        check(
            saved, "No saved upload digest. Check GitHub before starting a new request."
        )
        check(
            saved["digest"] == digest,
            "The upload changed. Retry with the original files or start a new request.",
        )
    return raw


@contextmanager
def reserve(db, request, digest):
    with state.transaction(db):
        db.execute("INSERT INTO repo_submissions VALUES(?,?)", (request, digest))
        yield


def commit(path, parent, raw, title, description):
    changes = json.loads(raw)
    check(isinstance(changes, list) and changes, "Select the files to publish.")
    bare = path / "objects.git"
    git(bare, "read-tree", parent)
    index = bytearray()
    for name, mode, content in changes:
        check(
            isinstance(name, str)
            and name.isprintable()
            and len(name) <= 4096
            and "\\" not in name
            and not any(
                part.casefold() in ("", ".", "..", ".git") for part in name.split("/")
            )
            and not name.casefold().startswith(".github/workflows/")
            and mode in ("100644", "100755", "0"),
            "Only regular files outside .git and Actions workflows can be changed.",
        )
        oid = (
            "0" * 40
            if mode == "0"
            else git(
                bare,
                "hash-object",
                "-w",
                "--stdin",
                data=base64.b64decode(content, validate=True),
            )
        )
        index.extend(f"{mode} {oid}\t{name}\0".encode())
    git(bare, "update-index", "-z", "--index-info", data=index)
    tree = git(bare, "write-tree")
    check(tree != git(bare, "rev-parse", parent + "^{tree}"), "No changes to publish.")
    return git(
        bare,
        "commit-tree",
        tree,
        "-p",
        parent,
        data=f"{title}\n\n{description}\n".encode(),
    )


def push(bare, token, repo, ref, expected, head):
    """An empty expectation allows creation only. A revision requires its exact parent."""
    git(
        bare,
        "push",
        f"--force-with-lease={ref}:{expected}",
        remote(repo),
        f"{head}:{ref}",
        token=token,
    )


def find_draft(token, repo, job):
    """Only an exact match can resolve a lost creation receipt."""
    owner = repo.split("/")[0]
    branch = job["branch"]
    endpoint = f"/repos/{repo}/pulls"
    query = urlencode({"head": f"{owner}:{branch}", "state": "all"})
    matches = api(token, endpoint + "?" + query)
    check(isinstance(matches, list) and len(matches) <= 1, "Ambiguous pull request.")
    if not matches:
        return None
    return draft_number(matches[0], job)


def draft_number(pr, job):
    verify_draft(pr, job)
    check(pr["head"]["sha"] == job["head"], "The draft changed. Check GitHub.")
    return pr["number"]


def create_draft(db, token, repo, job, reviewer):
    # A missing search result after an interrupted POST is inconclusive.
    # Record the attempt before sending, even if the model never returns.
    db.execute(
        "INSERT INTO pending_drafts VALUES(?,?,?)",
        (job["request"], time.time(), reviewer),
    )
    pr = api(
        token,
        f"/repos/{repo}/pulls",
        {
            "title": job["title"],
            "body": job["description"],
            "head": job["branch"],
            "base": job["base"],
            "draft": True,
        },
    )
    return draft_number(pr, job)


def receipt(db, request, repo, number, reviewer, *, actors=None):
    """Record the receipt without undoing a later unwatch or access change."""
    changed = db.execute(
        "UPDATE repo_changes SET number=? WHERE request=? AND number IS NULL",
        (number, request),
    )
    check(changed.rowcount, "This draft has already been resolved.")
    if reviewer and reviewer != "0":
        row = db.execute(
            """SELECT i.actor,i.thread FROM pending_drafts p
               JOIN work_items i USING(request) JOIN installation
               WHERE p.request=? AND p.reviewer=? AND NOT i.stopped
               AND access IS NOT NULL AND NOT EXISTS (
                   SELECT 1 FROM inbox b WHERE b.thread=i.thread
                   AND b.mode='watch_command' AND b.received>=p.started)""",
            (request, reviewer),
        ).fetchone()
        if row and (actors is None or row["actor"] in actors):
            github.change_watch(db, repo, number, row["thread"], row["actor"], "watch")
    db.execute("DELETE FROM pending_drafts WHERE request=?", (request,))


def recover_draft(db, request, app, scope, *, reviewer="", actors=()):
    """Operator recovery after a failed turn. GitHub access is read-only."""
    job = db.execute(
        """SELECT c.*,g.repo,g.installation
           FROM pending_drafts p JOIN repo_changes c USING(request)
           JOIN repo_grants g USING(request) JOIN work_items i USING(request)
           WHERE request=? AND i.finished=1 AND c.number IS NULL""",
        (request,),
    ).fetchone()
    check(job, "Choose an unresolved draft from a finished turn.")
    repo = job["repo"]
    check(
        app.installation == job["installation"] and github_policy.covers(scope, repo),
        "Check the original GitHub App installation and repository.",
    )
    token = app.token(repo, review=True)
    check(
        identity(token, repo) == (job["repo_id"], job["base"]),
        "The repository changed.",
    )
    number = find_draft(token, repo, job)
    check(number, "No matching draft found. Check GitHub before retrying.")
    with state.transaction(db):
        receipt(db, request, repo, number, reviewer, actors=actors)
    return github.draft_url(db, request)


def verify_draft(pr, job):
    check(
        pr["head"]["ref"] == job["branch"]
        and pr["head"]["repo"]["id"] == pr["base"]["repo"]["id"] == job["repo_id"]
        and pr["base"]["ref"] == job["base"]
        and pr["state"] == "open"
        and pr["draft"] is True
        and type(pr["number"]) is int
        and pr["number"] > 0,
        "The pull request changed. Inspect it in GitHub.",
    )


def message(args):
    title, description = args["title"], args["description"]
    check(
        isinstance(title, str)
        and title.isprintable()
        and title.strip()
        and len(title) <= 200
        and isinstance(description, str)
        and len(description) <= 8000,
        "Check the title and description.",
    )
    return title, description


def publish(db, app, request, repo, path, args, active):
    title, description = message(args)
    job = db.execute(
        "SELECT * FROM repo_changes WHERE request=?", (request,)
    ).fetchone()
    raw = submission(db, request, path, args["digest"], job and job["head"])
    if job and job["number"]:
        return {"url": github.draft_url(db, request), "sha": job["head"]}
    repo_id, base, parent = json.loads((path / "metadata").read_text())
    if not job:
        head = commit(path, parent, raw, title, description)
        branch = "ansi/" + uuid4().hex
        # Freeze the exact bytes and destination before crossing the network.
        with reserve(db, request, args["digest"]):
            db.execute(
                "INSERT INTO repo_changes VALUES(?,?,?,?,?,?,?,?,NULL)",
                (request, repo_id, base, parent, branch, head, title, description),
            )
        job = db.execute(
            "SELECT * FROM repo_changes WHERE request=?", (request,)
        ).fetchone()
    active()
    pending = db.execute(
        "SELECT 1 FROM pending_drafts WHERE request=?", (request,)
    ).fetchone()
    token = app.token(repo, review=True) if pending else app.token(repo, write=True)
    check(
        identity(token, repo) == (job["repo_id"], job["base"]) == (repo_id, base)
        and parent == job["parent"],
        "The repository or branch changed. Start a fresh request.",
    )
    bare = path / "objects.git"
    ref = "refs/heads/" + job["branch"]
    existing = git(bare, "ls-remote", "--refs", remote(repo), ref, token=token)
    if existing:
        check(existing == f"{job['head']}\t{ref}", "The branch changed. Check GitHub.")
    else:
        check(not pending, "The draft branch disappeared. Check GitHub.")
        active()
        push(bare, token, repo, ref, "", job["head"])
    reviewer = os.getenv("ANSI_GITHUB_FEEDBACK_USER", "0")
    number = find_draft(token, repo, job)
    if not number:
        check(
            not pending, "Draft creation is unconfirmed. Check GitHub before retrying."
        )
        active()
        number = create_draft(db, token, repo, job, reviewer)
    with state.transaction(db):
        active()
        receipt(db, request, repo, number, reviewer)
    return {"url": github.draft_url(db, request), "sha": job["head"]}


def draft_head(token, repo, revision, repo_id, base):
    check(
        (repo_id, base) == (revision["repo_id"], revision["base"])
        and revision["branch"] != base,
        "The repository or base branch changed. Check GitHub.",
    )
    pr = api(token, f"/repos/{repo}/pulls/{revision['number']}")
    verify_draft(pr, revision)
    check(pr["number"] == revision["number"], "The draft changed. Check GitHub.")
    return pr["head"]["sha"]


def revise(db, app, repo, path, args, active, revision):
    """Append one direct child to our draft. Never create or retarget a PR here."""
    request = revision["request"]
    url = github.draft_url(db, revision["draft"])
    raw = submission(db, request, path, args["digest"], revision["head"])
    if revision["confirmed"]:
        return {"url": url, "sha": revision["head"]}
    repo_id, branch, parent = json.loads((path / "metadata").read_text())
    check(
        (repo_id, branch, parent)
        == (revision["repo_id"], revision["branch"], revision["expected"]),
        "The draft changed since checkout. Check GitHub.",
    )
    head = revision["head"] or commit(path, parent, raw, *message(args))
    token = app.token(repo, write=True)
    current = draft_head(token, repo, revision, *identity(token, repo))
    check(
        current in (parent, head),
        "Someone else updated the draft. Check GitHub before continuing.",
    )
    if not revision["head"]:
        # A retry must reuse this exact commit, including after a lost push reply.
        with reserve(db, request, args["digest"]):
            db.execute(
                "UPDATE repo_revisions SET parent=?,head=? WHERE request=?",
                (parent, head, request),
            )
    if current != head:
        bare = path / "objects.git"
        ref = "refs/heads/" + branch
        latest = active()
        check(
            latest["parent"] == latest["expected"] == parent,
            "The draft changed. Check GitHub.",
        )
        try:
            # Compare the exact ref again on the server. Even deleting the
            # branch after the API check must not let us recreate it.
            push(bare, token, repo, ref, parent, head)
        except (GitHubError, subprocess.TimeoutExpired):
            if (
                git(bare, "ls-remote", "--refs", remote(repo), ref, token=token)
                != f"{head}\t{ref}"
            ):
                raise
    db.execute("UPDATE repo_revisions SET confirmed=1 WHERE request=?", (request,))
    return {"url": url, "sha": head}


def cleanup(root, db):
    """Retain unfinished clones across restarts. Completed receipts live in SQLite."""
    cache = root / "git"
    if not cache.is_dir():
        return
    active = {
        hashlib.sha256(row[0].encode()).hexdigest()
        for row in db.execute(
            "SELECT request FROM work_items WHERE finished=0 AND stopped=0 AND event IS NOT NULL"
        )
    }
    for path in cache.iterdir():
        if path.name not in active and re.fullmatch("[0-9a-f]{64}", path.name):
            try:
                with (path / "lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    shutil.rmtree(path)
            except OSError:
                continue
