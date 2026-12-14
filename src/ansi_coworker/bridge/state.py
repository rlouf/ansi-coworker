"""Private, single-installation state shared by the receiver and ansi listener."""

import asyncio
import fcntl
import os
import socket
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

SCHEMA = """
CREATE TABLE IF NOT EXISTS authorization (
    state TEXT PRIMARY KEY, verifier TEXT NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS installation (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), client TEXT NOT NULL,
    org TEXT NOT NULL, team TEXT NOT NULL, app TEXT NOT NULL,
    access TEXT, refresh TEXT, expires REAL
);
CREATE TABLE IF NOT EXISTS deliveries (delivery TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS threads (
    thread TEXT PRIMARY KEY, issue TEXT NOT NULL,
    started INTEGER DEFAULT 0, stopped INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS workflow (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), progress TEXT NOT NULL,
    review TEXT NOT NULL, needs_input TEXT
);
CREATE TABLE IF NOT EXISTS work_log_settings (
    singleton INTEGER PRIMARY KEY REFERENCES workflow ON DELETE CASCADE,
    create_subissues INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sample_profile (
    singleton INTEGER PRIMARY KEY REFERENCES workflow ON DELETE CASCADE,
    project TEXT NOT NULL, repo TEXT NOT NULL, base TEXT NOT NULL,
    profile TEXT NOT NULL, files TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sample_threads (
    thread TEXT PRIMARY KEY REFERENCES threads, project TEXT NOT NULL
);
-- An eligible thread has no authority until the writer binds a unique
-- Linear history record. A second thread cannot claim the same delegation.
CREATE TABLE IF NOT EXISTS delegations (
    thread TEXT PRIMARY KEY REFERENCES threads, actor TEXT NOT NULL,
    generation TEXT UNIQUE, owned_label TEXT
);
CREATE TABLE IF NOT EXISTS inbox (
    request TEXT PRIMARY KEY, thread TEXT NOT NULL REFERENCES threads,
    actor TEXT NOT NULL, mode TEXT NOT NULL, body TEXT NOT NULL, activity TEXT UNIQUE,
    event TEXT UNIQUE, matched TEXT UNIQUE, finished INTEGER DEFAULT 0,
    attempt TEXT UNIQUE, received REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS questions (
    request TEXT PRIMARY KEY REFERENCES inbox, handle TEXT NOT NULL UNIQUE,
    reply TEXT UNIQUE REFERENCES inbox
);
-- A turn can still own a native wait after its model attempt has finished.
CREATE TABLE IF NOT EXISTS executions (
    request TEXT PRIMARY KEY REFERENCES inbox, run TEXT, waiting INTEGER DEFAULT 0
);
-- Retain only causal IDs and host-defined dispositions, never model or provider errors.
CREATE TABLE IF NOT EXISTS delivery_requests (
    delivery TEXT PRIMARY KEY REFERENCES deliveries, request TEXT NOT NULL REFERENCES inbox
);
CREATE TABLE IF NOT EXISTS native_waits (
    event TEXT PRIMARY KEY, request TEXT NOT NULL REFERENCES executions ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS turns (
    request TEXT PRIMARY KEY REFERENCES inbox, phase TEXT NOT NULL,
    queue_id TEXT, attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL,
    terminal TEXT, reason TEXT, deadline REAL
);
CREATE INDEX IF NOT EXISTS silent_deadlines ON turns(deadline) WHERE deadline IS NOT NULL;
CREATE TABLE IF NOT EXISTS listener_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), phase TEXT NOT NULL,
    socket TEXT NOT NULL, connected REAL, last_event REAL
);
CREATE TABLE IF NOT EXISTS thread_origins (
    thread TEXT PRIMARY KEY REFERENCES threads, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS github_watches (
    id INTEGER PRIMARY KEY, repo TEXT NOT NULL COLLATE NOCASE, number INTEGER NOT NULL,
    thread TEXT NOT NULL REFERENCES threads, actor TEXT NOT NULL, since INTEGER NOT NULL,
    UNIQUE(repo, number)
);
CREATE TABLE IF NOT EXISTS github_feedback (
    request TEXT PRIMARY KEY REFERENCES inbox,
    watch INTEGER REFERENCES github_watches ON DELETE SET NULL, metadata TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS feedback_by_watch ON github_feedback(watch);
CREATE TABLE IF NOT EXISTS repo_grants (
    request TEXT PRIMARY KEY REFERENCES inbox, installation TEXT NOT NULL,
    repo TEXT NOT NULL COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS repo_changes (
    request TEXT PRIMARY KEY REFERENCES repo_grants, repo_id INTEGER NOT NULL,
    base TEXT NOT NULL, parent TEXT NOT NULL, branch TEXT NOT NULL UNIQUE,
    head TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL, number INTEGER
);
-- Only signed feedback on a draft we opened can reserve a follow-up commit.
CREATE TABLE IF NOT EXISTS repo_revisions (
    request TEXT PRIMARY KEY REFERENCES github_feedback,
    draft TEXT NOT NULL REFERENCES repo_changes, parent TEXT, head TEXT,
    confirmed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS revisions_by_draft ON repo_revisions(draft,confirmed);
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY, request TEXT NOT NULL REFERENCES inbox,
    kind TEXT NOT NULL, body TEXT NOT NULL, remote TEXT,
    tries INTEGER DEFAULT 0, due REAL NOT NULL, sent REAL,
    UNIQUE(request, kind)
);
CREATE TABLE IF NOT EXISTS pending_writes (
    id TEXT PRIMARY KEY REFERENCES outbox, effect TEXT NOT NULL, started REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS board_attempts (
    id TEXT PRIMARY KEY REFERENCES pending_writes ON DELETE CASCADE, patch TEXT NOT NULL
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
-- Keep only the owned section. The rest of the description belongs to the team.
CREATE TABLE IF NOT EXISTS work_logs (
    issue TEXT PRIMARY KEY, request TEXT NOT NULL REFERENCES inbox,
    section TEXT NOT NULL, digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS log_attempts (
    id TEXT PRIMARY KEY REFERENCES outbox, section TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subissues (
    issue TEXT NOT NULL, title_key TEXT NOT NULL, title TEXT NOT NULL,
    id TEXT PRIMARY KEY, pending_creation TEXT REFERENCES outbox, UNIQUE(issue,title_key)
);
-- The only permitted post to a stopped thread is its one host-authored
-- receipt. Wait for the listener to finish the cancellation first.
CREATE VIEW IF NOT EXISTS deliverable AS
SELECT i.* FROM work_items i WHERE i.stopped=0 OR (
    i.mode='stop' AND NOT EXISTS (
        SELECT 1 FROM executions e JOIN inbox b USING(request)
        WHERE b.thread=i.thread
    )
);
CREATE TABLE IF NOT EXISTS project_drafts (
    request TEXT PRIMARY KEY REFERENCES inbox,
    status TEXT NOT NULL DEFAULT 'eligible',
    id TEXT UNIQUE, code TEXT UNIQUE, name TEXT, summary TEXT, overview TEXT,
    decision TEXT UNIQUE REFERENCES inbox, url TEXT
);
CREATE TABLE IF NOT EXISTS checkpoint (singleton INTEGER PRIMARY KEY CHECK(singleton=1), seq INTEGER NOT NULL);
INSERT OR IGNORE INTO checkpoint VALUES(1,0);
CREATE INDEX IF NOT EXISTS pending_requests ON inbox(event) WHERE event IS NULL;
CREATE INDEX IF NOT EXISTS pending_posts ON outbox(due) WHERE remote IS NULL;
"""


WORK_ITEMS = """
-- Removing a watch stops its queued and active feedback, including pending
-- answers. A later watch on the same PR cannot revive the old requests.
CREATE VIEW work_items AS
SELECT i.rowid AS sequence, i.*, t.issue, t.started, f.metadata AS feedback,
       w.repo AS watched_repo,
       (t.stopped OR i.mode='withdrawn' OR (i.mode='github' AND w.id IS NULL)) AS stopped
FROM inbox i JOIN threads t USING(thread)
LEFT JOIN github_feedback f USING(request)
LEFT JOIN github_watches w ON w.id=f.watch AND w.thread=i.thread;
"""


def directory(env=None):
    env = os.environ if env is None else env
    root = Path(env.get("ANSI_LINEAR_STATE_DIR", ""))
    workspace = env.get("ANSI_LINEAR_WORKSPACE")
    if (
        not root.is_absolute()
        or root.is_symlink()
        or root.resolve() == Path("/")
        or (workspace and root.resolve().is_relative_to(Path(workspace).resolve()))
    ):
        raise ValueError(
            "set ANSI_LINEAR_STATE_DIR to a private absolute directory outside the workspace"
        )
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError(
            "the state directory must be owned by this user with mode 0700"
        )
    if (root / "RESTORE_PENDING").exists():
        raise ValueError(
            "restored store is offline. Inspect it with deploy/snapshot.py"
        )
    return root


def connect(root):
    db = sqlite3.connect(root / "bridge.sqlite", timeout=1, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    # Adopt active turns and parked waits once. Repeating this on startup
    # would resurrect old waits after their cancellation had been confirmed.
    with transaction(db):
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version < 4:
            db.execute("DROP VIEW IF EXISTS work_items")
            db.execute(WORK_ITEMS)
            db.execute("PRAGMA user_version=4")
        if version == 0:
            db.execute("""INSERT OR IGNORE INTO executions(request,waiting)
                SELECT i.request, i.finished FROM inbox i LEFT JOIN questions q USING(request)
                WHERE i.event IS NOT NULL AND (i.finished=0 OR
                    (q.handle IS NOT NULL AND q.reply IS NULL))""")
        if version < 2:
            migrate_deliveries(db)
        if version < 3 and "queued" not in {
            r["name"] for r in db.execute("PRAGMA table_info(outbox)")
        }:
            db.execute("ALTER TABLE outbox ADD COLUMN queued REAL")
            db.execute("""UPDATE outbox SET queued=CASE WHEN tries=0 THEN due ELSE
                (SELECT received FROM inbox i WHERE i.request=outbox.request) END""")
    return db


def migrate_deliveries(db):
    if "original" not in {
        r["name"] for r in db.execute("PRAGMA table_info(log_attempts)")
    }:
        db.execute("ALTER TABLE log_attempts ADD COLUMN original TEXT")
    if "position" not in {r["name"] for r in db.execute("PRAGMA table_info(outbox)")}:
        db.execute("ALTER TABLE outbox ADD COLUMN position INTEGER")
        db.execute("ALTER TABLE outbox ADD COLUMN generation TEXT")
        db.execute("ALTER TABLE outbox ADD COLUMN problem TEXT")
        db.execute("ALTER TABLE outbox ADD COLUMN held INTEGER NOT NULL DEFAULT 0")
        db.execute("""UPDATE outbox SET position=rowid, generation=(
            SELECT d.generation FROM inbox i JOIN delegations d USING(thread)
            WHERE i.request=outbox.request)""")
        # Older receivers removed the intent before recording the receipt.
        # Even a row with zero retries can already be public.
        db.execute("""INSERT OR IGNORE INTO pending_writes
            SELECT id,'Linear activity',due FROM outbox WHERE remote IS NULL
            AND kind IN ('thought','response','elicitation','error')""")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS delivery_order ON outbox(position)")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS external_activity ON outbox(remote)
        WHERE kind IN ('thought','response','elicitation','error') AND remote IS NOT NULL""")
    db.execute("""CREATE VIEW IF NOT EXISTS delivery_queue AS
        SELECT o.*, i.thread, i.mode, i.issue,
            (o.kind LIKE 'board.%' OR o.kind='work_log') AS edits_issue
        FROM outbox o JOIN deliverable i USING(request)
        LEFT JOIN delegations d USING(thread)
        WHERE o.remote IS NULL AND (i.mode='stop' OR o.generation IS d.generation)""")
    db.execute("""CREATE VIEW IF NOT EXISTS blocked_threads AS
        SELECT q.thread FROM delivery_queue q LEFT JOIN pending_writes p USING(id)
        WHERE q.held OR p.id IS NOT NULL""")


@contextmanager
def transaction(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield


def withdraw(db, actors):
    """Apply the receiver's current access list to outstanding Linear work."""
    allowed = ",".join("?" for _ in actors)
    # A conversation belongs to its creator. A removed participant in someone
    # else's conversation loses only their own requests.
    for row in db.execute(
        f"""SELECT thread FROM work_items WHERE stopped=0 AND activity IS NULL
            AND mode IN ('advice','checking','delegate') AND actor NOT IN ({allowed})""",
        tuple(actors),
    ).fetchall():
        retire(db, row["thread"])
    db.execute(
        f"""UPDATE inbox SET mode='withdrawn' WHERE activity IS NOT NULL
            AND actor NOT IN ({allowed}) AND mode NOT IN ('github','withdrawn')
            AND (finished=0 OR request IN (SELECT request FROM delivery_queue))""",
        tuple(actors),
    )
    db.execute(
        f"""UPDATE project_drafts SET status='cancelled'
            WHERE status IN ('eligible','pending','approved')
            AND request IN (SELECT request FROM inbox WHERE actor NOT IN ({allowed}))""",
        tuple(actors),
    )


def disable(db):
    db.execute("DELETE FROM workflow")
    db.execute("UPDATE installation SET access=NULL, refresh=NULL, expires=NULL")
    for row in db.execute(
        """SELECT thread FROM threads WHERE stopped=0
        UNION SELECT thread FROM inbox WHERE mode='stop'"""
    ).fetchall():
        retire(db, row["thread"])
    db.execute("DELETE FROM authorization")


def retire(db, thread, *, actor=None, activity=None):
    """Revoke this thread permanently, in the same transaction as the control."""
    if actor is None:
        # A later closure, removal or revocation also withdraws an unsent receipt.
        db.execute(
            "UPDATE inbox SET mode='withdrawn' WHERE thread=? AND mode='stop'",
            (thread,),
        )
    if not db.execute(
        "UPDATE threads SET stopped=1 WHERE thread=? AND stopped=0", (thread,)
    ).rowcount:
        return
    db.execute("DELETE FROM github_watches WHERE thread=?", (thread,))
    db.execute(
        "UPDATE patch_jobs SET stage='cancelled' WHERE thread=? AND stage!='done'",
        (thread,),
    )
    db.execute(
        """UPDATE project_drafts SET status='cancelled'
        WHERE status IN ('eligible','pending','approved')
        AND request IN (SELECT request FROM inbox WHERE thread=?)""",
        (thread,),
    )
    if actor is None:
        return
    request = "stop:" + thread
    db.execute(
        """INSERT INTO inbox(request,thread,actor,mode,body,activity,received,finished)
        VALUES(?,?,?,'stop','',?,?,1)""",
        (request, thread, actor, activity, time.time()),
    )
    body = (
        "I’ve stopped work in this thread. Pending replies and changes were canceled."
    )
    if db.execute(
        """SELECT 1 FROM repo_changes JOIN inbox USING(request) WHERE thread=?1 AND number IS NULL
           UNION ALL SELECT 1 FROM repo_revisions JOIN inbox USING(request)
           WHERE thread=?1 AND head IS NOT NULL AND confirmed=0""",
        (thread,),
    ).fetchone():
        body += " A branch, commit or draft PR may already have reached GitHub. Check before retrying."
    for (effect,) in db.execute(
        """SELECT DISTINCT effect FROM pending_writes JOIN outbox USING(id)
        JOIN inbox USING(request) WHERE thread=?""",
        (thread,),
    ):
        service = "GitHub" if effect.startswith("GitHub") else "Linear"
        body += f" A {effect} request was already sent and may have taken effect. Check {service} for its outcome."
    enqueue(db, request, "response", body)


def begin_write(db, job, effect):
    """Keep evidence across timeouts and crashes until the remote outcome is known."""
    db.execute(
        "INSERT OR IGNORE INTO pending_writes VALUES(?,?,?)",
        (job["id"], effect, time.time()),
    )


def finish_write(db, job):
    db.execute("DELETE FROM pending_writes WHERE id=?", (job["id"],))


def pending(db, job):
    row = db.execute(
        "SELECT effect FROM pending_writes WHERE id=?", (job["id"],)
    ).fetchone()
    return row and row["effect"]


def enqueue(db, request, kind, body):
    db.execute(
        """INSERT INTO outbox(id,request,kind,body,due,queued,position,generation)
           VALUES(?,?,?,?,?,?5,(SELECT COALESCE(MAX(position),0)+1 FROM outbox),
               (SELECT d.generation FROM inbox i JOIN delegations d USING(thread) WHERE i.request=?2))
           ON CONFLICT(request,kind) DO NOTHING""",
        (str(uuid4()), request, kind, body, time.time()),
    )


@contextmanager
def channel(root, name):
    """Bind before draining so a commit cannot get lost between drain and wait."""
    path = root / (name + ".sock")
    with (
        (root / (name + ".lock")).open("a") as lock,
        socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock,
    ):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"{name} already running") from None
        sock.setblocking(False)
        path.unlink(missing_ok=True)
        sock.bind(str(path))
        try:
            yield sock
        finally:
            path.unlink(missing_ok=True)


def wake(root, name):
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        try:
            sock.sendto(b"!", str(root / (name + ".sock")))
        except (FileNotFoundError, ConnectionRefusedError, BlockingIOError):
            # Receiver down (startup drains SQLite) or a wakeup already pending.
            pass


async def wait(sock, delay=None):
    try:
        async with asyncio.timeout(delay):
            await asyncio.get_running_loop().sock_recv(sock, 1)
    except TimeoutError:
        pass
