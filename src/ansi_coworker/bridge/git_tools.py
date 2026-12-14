"""MCP tools for the offline guest. ansi supplies the authenticated caller."""

import fcntl
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from ..github_app import App, GitHubError, api, check
from . import github_policy, read_policy, repositories, state

TOOLS = {
    "repositories": ("List installed repositories, 100 per page.", ("page",)),
    "clone": ("Read a checkout chunk with github-work clone.", ("repo", "offset")),
    "upload": (
        "Stage a submission chunk with github-work pr.",
        ("repo", "offset", "data"),
    ),
    "publish": (
        "Create a draft from the staged files.",
        ("repo", "digest", "title", "description"),
    ),
}


def schema(name):
    description, fields = TOOLS[name]
    return {
        "name": name,
        "description": description,
        "annotations": {"readOnlyHint": name in ("clone", "repositories")},
        "inputSchema": {
            "type": "object",
            "properties": {
                k: {"type": "integer" if k in ("offset", "page") else "string"}
                for k in ("request", *fields)
            },
            "required": ["request", *fields],
            "additionalProperties": False,
        },
    }


def call(params):
    root = state.directory()
    name, args = params["name"], params["arguments"]
    caller = params["_meta"]["ansi"]
    app = App.load()
    app.validate(Path(os.environ["ANSI_LINEAR_WORKSPACE"]))
    scope = os.environ["ANSI_LINEAR_GITHUB_REPO"]
    request = args["request"]
    repo = args.get("repo", "")
    write = name in ("upload", "publish")
    check(github_policy.INSTALLATION.fullmatch(scope), "Connect the GitHub App.")
    check(set(args) == {"request", *TOOLS[name][1]}, "Check tool arguments.")
    if name != "repositories":
        check(
            github_policy.covers(scope, repo) and not repo.lower().endswith(".git"),
            "Choose an installed owner/repo.",
        )
    offset = args.get("offset", 0)
    check(type(offset) is int and 0 <= offset < 2**63, "Invalid offset.")

    def active():
        current = read_policy.authorize(root, caller)
        check(current.id == request, "This request is no longer active.")
        row = db.execute(
            """SELECT i.thread, i.actor, g.repo, g.installation
                FROM work_items i LEFT JOIN repo_grants g USING(request)
                WHERE i.request=? AND i.mode IN ('advice','delegate')
                AND i.finished=0 AND i.stopped=0""",
            (request,),
        ).fetchone()
        check(row, "Only an active Linear request can use Git.")
        if write:
            check(
                row["installation"] == app.installation
                and row["repo"].casefold() == repo.casefold(),
                "Ask the human to reply /pr owner/repo followed by the task.",
            )
        return row

    with closing(sqlite3.connect(root / "bridge.sqlite", isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        active()
        if name == "repositories":
            page = args["page"]
            check(type(page) is int and 1 <= page <= 100000, "Invalid page.")
            data = api(
                app.token(), f"/installation/repositories?per_page=100&page={page}"
            )
            result = [r["full_name"] for r in data["repositories"]]
        else:
            cache = root / "git" / hashlib.sha256(request.encode()).hexdigest()
            cache.mkdir(parents=True, mode=0o700, exist_ok=True)
            path = cache / hashlib.sha256(repo.casefold().encode()).hexdigest()
            with (cache / "lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                active()
                if name == "clone":
                    result = repositories.clone(app, repo, path, offset)
                elif name == "upload":
                    result = repositories.upload(path, offset, args["data"])
                else:
                    result = repositories.publish(
                        db, app, request, repo, path, args, active
                    )
        active()
        return result


def respond(message):
    method = message["method"]
    if method == "initialize":
        return {
            "protocolVersion": message["params"]["protocolVersion"],
            "serverInfo": {"name": "github-work", "version": "1"},
            "capabilities": {"tools": {}},
        }
    if method == "tools/list":
        return {"tools": [schema(name) for name in TOOLS]}
    if method == "ping":
        return {}
    try:
        if method != "tools/call":
            raise ValueError()
        result = call(message["params"])
        return {"content": [{"type": "text", "text": json.dumps(result)}]}
    except GitHubError as exc:
        error = str(exc)
    except (
        read_policy.Unavailable,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
        OverflowError,
    ):
        error = "Git unavailable. Check the active Linear task, checkout and GitHub App setup."
    return {"isError": True, "content": [{"type": "text", "text": error}]}


def main():
    os.umask(0o077)
    for line in sys.stdin:
        message = json.loads(line)
        if "id" in message:
            print(
                json.dumps(
                    {"jsonrpc": "2.0", "id": message["id"], "result": respond(message)}
                ),
                flush=True,
            )
