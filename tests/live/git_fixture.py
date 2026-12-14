#!/usr/bin/env python3
"""The actual Git MCP with a disposable local remote and offline GitHub replies."""

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from ansi_coworker.bridge import git_tools, repositories

root = Path(os.environ["ANSI_LINEAR_STATE_DIR"])
remote = root / "example"
run = subprocess.run


def local(*args, **kwargs):
    env = kwargs["env"]
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    env["GIT_ALLOW_PROTOCOL"] = "file"
    return run(*args, **kwargs)


def api(token, endpoint, body=None):
    if endpoint == "/repos/sample/example":
        return {"full_name": "sample/example", "id": 81, "default_branch": "main"}
    if endpoint.startswith("/repos/sample/example/pulls?"):
        return []
    assert endpoint == "/repos/sample/example/pulls" and body["draft"]
    branch = body["head"]
    sha = (
        run(["git", "rev-parse", branch], cwd=remote, capture_output=True, check=True)
        .stdout.strip()
        .decode()
    )
    return {
        "head": {"ref": branch, "sha": sha, "repo": {"id": 81}},
        "base": {"ref": "main", "repo": {"id": 81}},
        "number": 44,
        "draft": True,
        "state": "open",
    }


with (
    patch.object(repositories, "remote", return_value=remote),
    patch.object(repositories, "api", side_effect=api),
    patch.object(git_tools.App, "token", return_value="offline"),
    patch("subprocess.run", side_effect=local),
):
    git_tools.main()
