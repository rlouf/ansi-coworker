"""Cold backup and offline inspection of one Linear store and its ansi journal."""

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from contextlib import ExitStack, closing
from pathlib import Path

MARKER = "state/RESTORE_PENDING"
JOURNAL = "profile/.ansi/ansi.sqlite"
STORE = "state/bridge.sqlite"


def private(path):
    if (
        path.resolve() != path
        or not path.is_dir()
        or path.stat().st_uid != os.getuid()
        or path.stat().st_mode & 0o077
    ):
        raise ValueError("use an absolute, private directory owned by the service user")


def checksums(root):
    hashes = {}
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("unexpected link or special file in snapshot")
        if path.is_file() and path != root / "manifest.json":
            with path.open("rb") as file:
                hashes[str(path.relative_to(root))] = hashlib.file_digest(
                    file, "sha256"
                ).hexdigest()
    return hashes


def database(path, *, immutable=False):
    uri = path.as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
    return closing(sqlite3.connect(uri, uri=True, timeout=1))


def inspect(root):
    private(root)
    manifest = root / "manifest.json"
    if (
        not (root / MARKER).is_file()
        or manifest.is_symlink()
        or not manifest.is_file()
        or checksums(root) != json.loads(manifest.read_text())
    ):
        raise ValueError("incomplete or modified snapshot")
    with (
        database(root / STORE, immutable=True) as db,
        database(root / JOURNAL, immutable=True) as journal,
    ):
        for connection in (db, journal):
            if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("snapshot database failed integrity check")
        return {
            "delivery": "disabled",
            "checkpoint": db.execute("SELECT seq FROM checkpoint").fetchone()[0],
            "pending_inbox": db.execute(
                "SELECT count(*) FROM work_items WHERE NOT stopped AND NOT finished AND event IS NULL"
            ).fetchone()[0],
            "parked": db.execute(
                "SELECT count(*) FROM executions WHERE waiting"
            ).fetchone()[0],
            "pending_outbox": db.execute(
                "SELECT count(*) FROM delivery_queue"
            ).fetchone()[0],
            "held": db.execute(
                "SELECT count(*) FROM delivery_queue WHERE held"
            ).fetchone()[0],
            "uncertain": db.execute("SELECT count(*) FROM pending_writes").fetchone()[
                0
            ],
        }


def destination(root, *sources):
    if root.resolve() != root or any(root.is_relative_to(path) for path in sources):
        raise ValueError("choose a fresh absolute destination outside the source")
    root.mkdir(mode=0o700)
    (root / "state").mkdir(mode=0o700)
    (root / MARKER).touch(mode=0o600)
    (root / "profile").mkdir(mode=0o700)


def backup(state, profile, target):
    private(state)
    private(profile)
    if (state / "RESTORE_PENDING").exists():
        raise ValueError("source is already offline for restore")
    with ExitStack() as locks:
        for path in (
            state / "services.lock",
            state / "writer.lock",
            state / "listener.lock",
            profile / ".ansi/runtime.lock",
        ):
            lock = locks.enter_context(path.open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("stop both services before backup") from None
        destination(target, state, profile)
        # Rebuild caches on restart. Never preserve process identities or Unix sockets.
        shutil.copytree(
            profile / ".ansi",
            target / "profile/.ansi",
            symlinks=True,
            ignore=shutil.ignore_patterns(
                "ansi.sqlite*", "runtime.lock", "runtime.json", "runtime.log"
            ),
        )
        for name, source in (
            (STORE, state / "bridge.sqlite"),
            (JOURNAL, profile / ".ansi/ansi.sqlite"),
        ):
            if source.is_symlink():
                raise ValueError("unexpected database link")
            with (
                database(source) as src,
                closing(sqlite3.connect(target / name)) as dst,
            ):
                src.backup(dst)  # Fold any committed WAL pages into a standalone file.
        (target / "manifest.json").write_text(
            json.dumps(checksums(target), sort_keys=True)
        )
    return inspect(target)


def restore(source, target):
    inspect(source)
    destination(target, source)
    shutil.copytree(source, target, dirs_exist_ok=True, symlinks=True)
    return inspect(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("backup").add_argument("target", type=Path)
    commands.add_parser("inspect").add_argument("source", type=Path)
    copy = commands.add_parser("restore")
    copy.add_argument("source", type=Path)
    copy.add_argument("target", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "backup":
        result = backup(
            Path(os.environ["ANSI_LINEAR_STATE_DIR"]), Path.home(), args.target
        )
    elif args.command == "inspect":
        result = inspect(args.source)
    else:
        result = restore(args.source, args.target)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, sqlite3.Error, KeyError, json.JSONDecodeError):
        sys.exit(
            "Snapshot failed. Check paths, permissions, free space and database integrity."
        )
    except ValueError as exc:
        sys.exit(str(exc))
