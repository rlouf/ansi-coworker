"""Correlate a delegated sample change, its isolated checks and its handoff."""

import asyncio
import hashlib
import json
import time

from . import artifacts, checkpoints, packing, state, workflow
from .linear import Failure


def target(db, thread):
    return db.execute(
        """SELECT p.* FROM sample_profile p JOIN sample_threads s USING(project)
        JOIN threads t USING(thread) JOIN delegations d USING(thread)
        WHERE thread=? AND t.stopped=0 AND d.generation IS NOT NULL AND p.profile=?""",
        (thread, packing.PROFILE),
    ).fetchone()


def latest(db, thread):
    return db.execute(
        "SELECT * FROM patch_jobs WHERE thread=? ORDER BY rowid DESC LIMIT 1", (thread,)
    ).fetchone()


def phase(db, row):
    if row["mode"] != "delegate" or not target(db, row["thread"]):
        return None
    # At publication the runtime has yet to match the pending wait. Only
    # the subsequent correlated match authorizes the first change.
    if row["matched"] or (
        row["activity"]
        and not row["event"]
        and db.execute(
            """SELECT 1 FROM questions JOIN inbox USING(request)
            WHERE thread=? AND actor=? AND reply IS NULL""",
            (row["thread"], row["actor"]),
        ).fetchone()
    ):
        return "decision"
    return "revision" if latest(db, row["thread"]) else "ask"


def request_change(db, row, data):
    """Only the human who answered the stored question can start the first job."""
    stage = phase(db, row)
    previous = latest(db, row["thread"])
    decision = data.get("empty")
    if stage == "revision" and previous:
        decision = decision or previous["decision"]
        if decision != previous["decision"]:
            decision = None  # Changing the contract requires a new question.
    if (
        stage != "revision" and not (stage == "decision" and row["matched"])
    ) or decision not in ("array", "silent"):
        state.enqueue(
            db,
            row["request"],
            "error",
            "I need a verified delegation and a decision about empty JSON output before changing the sample.",
        )
        return
    if row["matched"]:
        state.enqueue(db, row["request"], "board.resumed", "")
    checkpoints.queue(db, row, data)
    state.enqueue(db, row["request"], "work.start", decision)


def internal(db, origin, mode, work_id, body):
    """Internal events inherit their parent thread and actor solely from the inbox."""
    db.execute(
        """INSERT INTO inbox(request,thread,actor,mode,body,received)
        SELECT ?,thread,actor,?,?,? FROM inbox WHERE request=?""",
        (mode + ":" + work_id, mode, json.dumps(body), time.time(), origin),
    )


def start(db, job, profile):
    work_id, thread = job["id"], job["thread"]
    previous = latest(db, thread)
    files = json.loads(profile["files"])
    brief = db.execute(
        "SELECT body FROM inbox WHERE thread=? AND mode='delegate' AND activity IS NULL",
        (thread,),
    ).fetchone()[0]
    reply = db.execute(
        "SELECT body FROM inbox WHERE request=?", (job["request"],)
    ).fetchone()[0]
    task = {
        "work_id": work_id,
        "empty": job["body"],
        "brief": brief,
        "reply": reply,
        "source": files["packlist.py"],
        "regression": files["test_packlist.py"],
        "task": files["TASK.md"],
        "tests": "",
    }
    if previous and previous["source"]:
        task.update(source=previous["source"], tests=previous["tests"])
    if len(json.dumps(task)) > 56000:
        state.enqueue(
            db,
            job["request"],
            "error",
            "The change request is too large. Send a concise brief and revision.",
        )
        return
    db.execute(
        "INSERT INTO patch_jobs(id,thread,decision,stage) VALUES(?,?,?,'writing')",
        (work_id, thread, job["body"]),
    )
    internal(db, job["request"], "worker", work_id, task)
    state.enqueue(
        db,
        job["request"],
        "thought",
        "I’ll prepare the packing-list patch and check JSON and existing text output in isolation.",
    )


def result(db, work_id, failure=None, asset=None):
    """Commit a single host result before waking the liaison again."""
    db.execute(
        "UPDATE patch_jobs SET stage='result',failure=?,asset=? WHERE id=?",
        (failure, asset, work_id),
    )
    internal(
        db,
        "worker:" + work_id,
        "result",
        work_id,
        {
            "work_id": work_id,
            "passed": bool(asset),
            "body": failure
            or "The regression suite and CLI checks passed. The host uploaded the private patch to Linear.",
        },
    )


def proposal(db, row, data):
    work_id = row["request"].removeprefix("worker:")
    if not db.execute(
        "SELECT 1 FROM patch_jobs WHERE id=? AND stage='writing'", (work_id,)
    ).fetchone():
        return
    if (
        not isinstance(data, dict)
        or set(data) != {"source", "tests"}
        or any(
            not isinstance(value, str) or not 0 < len(value) <= 10000
            for value in data.values()
        )
    ):
        result(db, work_id, "The specialist did not return a usable change.")
        return
    db.execute(
        "UPDATE patch_jobs SET source=?,tests=?,stage='checking' WHERE id=?",
        (data["source"], data["tests"], work_id),
    )
    state.enqueue(db, row["request"], "work.check", "")


async def dispatch(linear, job):
    """The receiver freshly verifies the pinned handoff before every work effect."""
    db, key = linear.db, job["request"]
    profile = target(db, job["thread"])
    if not profile or not workflow.active(linear, key):
        raise Failure(403)
    asset, failure = None, None
    work_id = key.removeprefix("worker:")
    if job["kind"] == "work.upload":
        patch = db.execute(
            "SELECT patch FROM patch_jobs WHERE id=? AND stage='uploading'", (work_id,)
        ).fetchone()
        try:
            asset = await artifacts.upload(linear, job, patch["patch"])
        except (Failure, KeyError, ValueError, TypeError, AttributeError):
            failure = "The checks passed but I couldn’t verify the private patch upload. Check Linear before retrying."
    with state.transaction(db):
        if workflow.active(linear, key):
            if job["kind"] == "work.start":
                start(db, job, profile)
            elif job["kind"] == "work.check":
                db.execute(
                    "UPDATE patch_jobs SET stage='testing' WHERE id=?", (work_id,)
                )
                db.execute(
                    "INSERT OR IGNORE INTO executions(request) VALUES(?)", (key,)
                )
            else:
                if asset:
                    state.finish_write(db, job)
                result(db, work_id, failure, asset)
        db.execute(
            "UPDATE outbox SET remote=?,sent=? WHERE id=?",
            (asset or ("failed" if failure else "accepted"), time.time(), job["id"]),
        )


async def test_job(db, root, job):
    work_id = job["id"]
    key = "worker:" + work_id
    try:
        patch = await packing.verify(
            json.loads(job["files"]),
            job["source"],
            job["tests"],
            job["decision"],
            parent=root,
        )
        failure = None
    except packing.Rejected as exc:
        failure = str(exc)
    except (TimeoutError, OSError, ValueError):
        failure = "The isolated checks timed out or the sandbox was unavailable."
    with state.transaction(db):
        if not target(db, job["thread"]):
            return
        db.execute("DELETE FROM executions WHERE request=?", (key,))
        if failure:
            result(db, work_id, failure)
        else:
            db.execute(
                "UPDATE patch_jobs SET stage='uploading',patch=? WHERE id=?",
                (patch, work_id),
            )
            state.enqueue(db, key, "work.upload", "")
    state.wake(root, "writer")
    state.wake(root, "listener")


async def schedule(db, root, group, tasks):
    """Bound concurrent checks. Stop and shutdown reap the process before acknowledgement."""
    pending = db.execute(
        """SELECT j.*, p.files FROM patch_jobs j JOIN threads t USING(thread)
        JOIN sample_threads s USING(thread) JOIN sample_profile p USING(project)
        WHERE j.stage='testing' AND t.stopped=0 ORDER BY j.rowid"""
    ).fetchall()
    active = {j["id"] for j in pending}
    for key, task in list(tasks.items()):
        if key not in active or task.done():
            tasks.pop(key)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    for job in pending:
        if len(tasks) == 2:
            break
        if job["id"] not in tasks:
            tasks[job["id"]] = group.create_task(test_job(db, root, job))


def handoff(db, row, data):
    """Never let an agent select the patch, manufacture test evidence or mark a failure ready."""
    work_id = row["request"].removeprefix("result:")
    job = db.execute(
        "SELECT * FROM patch_jobs WHERE id=? AND thread=? AND stage='result'",
        (work_id, row["thread"]),
    ).fetchone()
    profile = target(db, row["thread"])
    if not job or not profile:
        return
    db.execute("UPDATE patch_jobs SET stage='done' WHERE id=?", (work_id,))
    if job["failure"] or not job["asset"] or not job["patch"]:
        state.enqueue(
            db,
            row["request"],
            "error",
            (job["failure"] or "No verified patch was produced.")
            + " I kept the issue in progress. Reply here to request a revision.",
        )
        return
    decision = "[]" if job["decision"] == "array" else "no output"
    digest = hashlib.sha256(job["patch"].encode()).hexdigest()
    link = f"[Download the patch](<{job['asset']}>)"
    report = (
        f"{link} for the packing-list CLI. Empty JSON lists produce {decision}.\n\n"
        f"Base commit {profile['base']}. Apply from the repository root with "
        "`git apply --check packing-list.patch` and `git apply packing-list.patch`.\n\n"
        "Changed packlist.py and added test_json.py in examples/packing-list. "
        "The original text tests are unchanged.\n\n"
        "Passed in that directory\n\n"
        f"~~~sh\npython3 -m unittest -v test_packlist\n{packing.COMMAND}\n"
        "python3 packlist.py\npython3 packlist.py --json\n"
        "python3 packlist.py café 帽子 'spare socks' café\n"
        "python3 packlist.py --json café 帽子 'spare socks' café\n~~~\n\n"
        "Verified empty output, Unicode, spaces, duplicates and item order. "
        "The leading --json argument is now reserved. Review the code before running it outside the sandbox.\n\n"
        f"Patch SHA-256 {digest}\n\n"
    )
    if (
        isinstance(data, dict)
        and isinstance(data.get("body"), str)
        and 0 < len(data["body"]) <= 800
    ):
        report += data["body"] + "\n\n"
    report += "Accept the patch or reply in this thread with a revision. Nothing was pushed or merged."
    checkpoints.queue(
        db,
        row,
        {
            "body": report,
            "work_log": {
                "plan": "Add opt-in JSON export while preserving the original text output.",
                "decisions": f"Empty JSON lists produce {decision}. Preserve Unicode and order.",
                "evidence": f"{link} passed the regression suite and independent CLI checks.",
                "next": "Review the patch or request a revision in this thread.",
            },
        },
    )
    state.enqueue(db, row["request"], "response", report)
    state.enqueue(db, row["request"], "board.ready", "")
