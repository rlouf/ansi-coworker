"""Allow GitHub reads only for the current Linear request. ansi runs both hooks."""

import json
import os
import re
import sqlite3
import sys
from contextlib import closing

from . import state

# Restrict parameter names as well as values. For example, an extra "Repo"
# could override "repo" on a server with case-insensitive field matching.
FIELDS = {
    "get_file_contents": {"path", "sha", "fields"},
    "get_commit": {"sha", "page", "perPage", "detail"},
    "issue_read": {"method", "issue_number", "page", "perPage"},
    "list_pull_requests": {
        "page",
        "perPage",
        "base",
        "head",
        "sort",
        "direction",
        "state",
        "fields",
    },
    "pull_request_read": {"method", "pullNumber", "page", "perPage", "after"},
}


class Unavailable(Exception):
    """Reject a call without forwarding the reason or the provider response."""


def authorize(root, caller):
    """Use caller metadata supplied by ansi, never model arguments."""
    if not isinstance(caller, dict) or caller.get("agent") != "liaison":
        raise Unavailable("This tool requires a Linear liaison.")
    session = caller.get("session_id")
    if not isinstance(session, str) or session != caller.get("root_session_id"):
        raise Unavailable("This tool requires a root Linear session.")
    uri = (root / "bridge.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        active = db.execute(
            """
            SELECT request FROM inbox JOIN threads USING(thread) JOIN installation
            WHERE access IS NOT NULL AND started=1 AND stopped=0
            AND event IS NOT NULL AND finished=0
            AND 'agent/liaison/linear-' || org || '-' || issue = ?
            LIMIT 1
        """,
            (session,),
        ).fetchone()
    if not active:
        raise Unavailable("No active Linear request for this session.")
    return active[0]


def repository():
    target = os.environ.get("ANSI_LINEAR_GITHUB_REPO", "")
    if not re.fullmatch(r"[a-zA-Z0-9-]+/(?!\.{1,2}$)[a-zA-Z0-9_.-]+", target):
        raise Unavailable("Set ANSI_LINEAR_GITHUB_REPO to one owner/repository.")
    return target.split("/")


def check_target(name, args):
    owner, repo = repository()
    if (
        name not in FIELDS
        or (args.get("owner"), args.get("repo")) != (owner, repo)
        or args.keys() - {"owner", "repo"} - FIELDS[name]
    ):
        raise Unavailable(
            "Only the configured GitHub repository and read tools are available."
        )
    if name == "issue_read" and args.get("method") != "get":
        raise Unavailable("Use issue_read with method get.")
    if name == "pull_request_read" and args.get("method") not in ("get", "get_files"):
        raise Unavailable("Use pull_request_read with method get or get_files.")
    path = args.get("path", "")
    if (
        path
        and path != "/"
        and (
            len(path) > 1024
            or not path.isprintable()
            or re.search(r"[\\%?#]", path)
            or any(part in ("", ".", "..") for part in path.split("/"))
        )
    ):
        raise Unavailable("Use a relative repository path.")
    if "sha" in args and not re.fullmatch("[a-fA-F0-9]{40}", args["sha"]):
        raise Unavailable("Omit ref and use a full commit SHA.")


def decide(event):
    # The server also supports interactive OAuth. Never start a read under
    # a different identity when the unattended operator token is absent.
    if (
        event["plugin"] != "linear-github"
        or not os.getenv("GITHUB_PERSONAL_ACCESS_TOKEN", "").strip()
    ):
        return {"allow": False}
    check_target(event["tool"], event["arguments"])
    request = authorize(state.directory(), event["caller"])
    if event["phase"] == "before-call":
        return {"allow": True, "context": request}
    if event["phase"] != "after-call" or event["context"] != request:
        return {"allow": False}

    result = event["result"]
    if (
        result.get("isError")
        or len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
        > 256_000
    ):
        return {"allow": False}
    for block in result["content"]:
        if block["type"] == "text":
            continue
        if block["type"] != "resource":
            return {"allow": False}
        resource = block["resource"]
        if "blob" in resource or len(resource["text"].encode()) > 96_000:
            return {"allow": False}
    return {"allow": True}


def main():
    try:
        decision = decide(json.load(sys.stdin))
    except (Unavailable, KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        decision = {"allow": False}
    print(json.dumps(decision))
