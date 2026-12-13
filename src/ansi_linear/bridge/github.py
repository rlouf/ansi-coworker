"""A read-only stdio MCP server for one operator-selected GitHub repository."""

import base64
import json
import os
import re
import sqlite3
import stat
import sys
from contextlib import closing
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import state

# Tools have no URL, repository, credential or HTTP method arguments.
NUMBER = {"type": "integer", "minimum": 1}
SHA = {"type": "string", "pattern": "^[a-fA-F0-9]{40}$"}
PATH = {"type": "string", "maxLength": 1024}
TOOLS = {
    "get_repository": ("Show the configured repository and default branch.", {}, []),
    "get_contents": (
        "List a directory or read a UTF-8 file. Omit path for root. Optionally select a commit SHA.",
        {"path": PATH, "sha": SHA},
        [],
    ),
    "get_commit": ("Read the message and summary of a commit.", {"sha": SHA}, ["sha"]),
    "get_issue": ("Read a GitHub issue by number.", {"number": NUMBER}, ["number"]),
    "list_pull_requests": (
        "List open pull requests, 20 per page.",
        {"page": NUMBER},
        [],
    ),
    "get_pull_request": (
        "Read a pull request including its base and head commit.",
        {"number": NUMBER},
        ["number"],
    ),
    "list_pull_request_files": (
        "List changed paths and line counts, 20 per page.",
        {"number": NUMBER, "page": NUMBER},
        ["number"],
    ),
}


class Unavailable(Exception):
    """Only these operator-safe messages can be sent to the agent."""


def authorize(root, meta):
    """Use caller metadata supplied by ansi, never model arguments."""
    caller = meta.get("ansi") if isinstance(meta, dict) else None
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


def headers(root):
    result = {"User-Agent": "ansi-linear", "Accept": "application/vnd.github+json"}
    path = root / "github.token"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return result
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise Unavailable("The host GitHub credential must be a private regular file.")
    token = path.read_text().strip()
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise Unavailable("Invalid host GitHub credential.")
    result["Authorization"] = "Bearer " + token
    return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


API = "https://api.github.com"


def get(root, repo, suffix):
    request = Request(f"{API}/repos/{repo}{suffix}", method="GET")
    for key, value in headers(root).items():
        request.add_unredirected_header(key, value)
    try:
        with build_opener(NoRedirect).open(request, timeout=8) as response:
            data = response.read(2_000_001)
    except HTTPError as error:
        error.close()
        raise Unavailable(
            f"GitHub returned HTTP {error.code} for the configured repository."
        ) from None
    if len(data) > 2_000_000:
        raise Unavailable("GitHub response exceeds the size limit.")
    return json.loads(data)


def endpoint(name, args):
    if not isinstance(name, str) or name not in TOOLS or not isinstance(args, dict):
        raise Unavailable("Unknown GitHub tool or invalid arguments.")
    _, properties, required = TOOLS[name]
    if set(args) - properties.keys() or not set(required).issubset(args):
        raise Unavailable("Supply only the arguments in this tool's schema.")
    for key in ("number", "page"):
        if key in args and (
            type(args[key]) is not int or not 1 <= args[key] <= 2**31 - 1
        ):
            raise Unavailable("Expected a positive number.")
    sha = args.get("sha")
    if "sha" in args and (
        not isinstance(sha, str) or not re.fullmatch(SHA["pattern"], sha)
    ):
        raise Unavailable("Expected a full Git commit SHA.")
    if name == "get_contents":
        path = args.get("path", "")
        if (
            not isinstance(path, str)
            or len(path) > 1024
            or not path.isprintable()
            or "\\" in path
            or (path and any(p in ("", ".", "..") for p in path.split("/")))
        ):
            raise Unavailable("Use a repository-relative path.")
        suffix = "/contents" + ("/" + quote(path, safe="/") if path else "")
        return suffix + ("?ref=" + sha if sha else "")
    number = args.get("number")
    paging = f"per_page=20&page={args.get('page', 1)}"
    return {
        "get_repository": "",
        "get_commit": f"/commits/{sha}",
        "get_issue": f"/issues/{number}",
        "list_pull_requests": f"/pulls?state=open&{paging}",
        "get_pull_request": f"/pulls/{number}",
        "list_pull_request_files": f"/pulls/{number}/files?{paging}",
    }[name]


def pick(data, *fields):
    return {field: data[field] for field in fields if field in data}


def project(name, data):
    if name == "get_repository":
        return pick(
            data, "full_name", "html_url", "description", "default_branch", "private"
        )
    if name == "get_contents":
        if isinstance(data, list):
            return {
                "entries": [pick(item, "name", "type") for item in data[:200]],
                "truncated": len(data) > 200,
            }
        if data.get("type") != "file" or data.get("encoding") != "base64":
            raise Unavailable("Only small text files and directories are supported.")
        raw = base64.b64decode(data["content"])
        if len(raw) > 96_000 or b"\0" in raw:
            raise Unavailable("The file is binary or exceeds 96 KB.")
        return {**pick(data, "path", "html_url", "sha"), "text": raw.decode("utf-8")}
    if name == "get_commit":
        return {
            **pick(data, "sha", "html_url", "stats"),
            "message": data["commit"]["message"][:8000],
        }
    if name == "list_pull_requests":
        return [pick(item, "number", "title", "html_url", "draft") for item in data]
    if name == "list_pull_request_files":
        return [
            pick(item, "filename", "status", "additions", "deletions", "blob_url")
            for item in data
        ]
    result = pick(
        data, "number", "title", "state", "html_url", "draft", "merged", "changed_files"
    )
    result["body"] = (data.get("body") or "")[:12000]
    if name == "get_pull_request":
        for side in ("base", "head"):
            result[side] = pick(data[side], "ref", "sha")
    return result


def call(params):
    try:
        name = params.get("name")
        suffix = endpoint(name, params.get("arguments", {}))
        repo = os.environ.get("ANSI_LINEAR_GITHUB_REPO", "")
        if not re.fullmatch(r"[a-zA-Z0-9-]+/(?!\.{1,2}$)[a-zA-Z0-9_.-]+", repo):
            raise Unavailable(
                "The operator must configure one GitHub owner/repository."
            )
        root = state.directory()
        active = authorize(root, params.get("_meta"))
        data = get(root, repo, suffix)
        # A stop or a new turn on the same issue can race an in-flight GET.
        if authorize(root, params.get("_meta")) != active:
            raise Unavailable("The Linear request changed while reading GitHub.")
        text = json.dumps(project(name, data), ensure_ascii=False)
        return {"content": [{"type": "text", "text": text}]}
    except Unavailable as error:
        message = str(error)
    except (
        HTTPException,
        OSError,
        sqlite3.Error,
        ValueError,
        KeyError,
        AttributeError,
        TypeError,
    ):
        # Do not echo provider responses, local paths or credential material.
        message = "Could not read the configured GitHub resource."
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def respond(request):
    """The subset of MCP stdio used by the pinned ansi plugin client."""
    if "id" not in request:
        return None
    reply = {"jsonrpc": "2.0", "id": request["id"]}
    method = request.get("method")
    if method == "initialize":
        result = {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "linear-github", "version": "1"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {
            "tools": [
                {
                    "name": name,
                    "description": description,
                    "inputSchema": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                        "additionalProperties": False,
                    },
                }
                for name, (description, properties, required) in TOOLS.items()
            ]
        }
    elif method == "tools/call":
        result = call(request.get("params", {}))
    else:
        return {**reply, "error": {"code": -32601, "message": "Method not found"}}
    return {**reply, "result": result}


def main():
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise TypeError
            response = respond(request)
        except (TypeError, ValueError, RecursionError):
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Invalid JSON request"},
            }
        if response is not None:
            print(json.dumps(response), flush=True)
