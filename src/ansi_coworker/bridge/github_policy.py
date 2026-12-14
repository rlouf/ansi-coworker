"""Allow GitHub reads only for the current Linear request. ansi runs both hooks."""

import json
import os
import re

from .read_policy import Unavailable, run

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


REPOSITORY = re.compile(r"[a-zA-Z0-9-]+/(?!\.{1,2}$)[a-zA-Z0-9_.-]+")
INSTALLATION = re.compile(r"[a-zA-Z0-9-]+/\*")


def covers(scope, repo):
    return bool(
        isinstance(repo, str)
        and REPOSITORY.fullmatch(repo)
        and scope.casefold() in (repo.casefold(), repo.split("/")[0].casefold() + "/*")
    )


def check_target(name, args):
    target = os.environ.get("ANSI_LINEAR_GITHUB_REPO", "")
    repo = f"{args.get('owner')}/{args.get('repo')}"
    if (
        name not in FIELDS
        or not all(isinstance(args.get(k), str) and args[k] for k in ("owner", "repo"))
        or not covers(target, repo)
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


def allowed(name, args, request):
    target = os.getenv("ANSI_LINEAR_GITHUB_REPO", "")
    repo = f"{args.get('owner')}/{args.get('repo')}"
    if request.watched_repo and request.watched_repo.casefold() != repo.casefold():
        return False
    # The server also supports interactive OAuth. Never start a read under
    # a different identity when the unattended operator token is absent.
    if INSTALLATION.fullmatch(target):
        if not os.getenv("GITHUB_APP_INSTALLATION_ID"):
            return False
    elif not os.getenv("GITHUB_PERSONAL_ACCESS_TOKEN", "").strip():
        return False
    check_target(name, args)
    return True


def accept_result(result):
    if (
        len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
        > 256_000
    ):
        return False
    for block in result["content"]:
        if block["type"] == "text":
            continue
        if block["type"] != "resource":
            return False
        resource = block["resource"]
        if "blob" in resource or len(resource["text"].encode()) > 96_000:
            return False
    return True


def main():
    run("github-reads", allowed, accept_result)
