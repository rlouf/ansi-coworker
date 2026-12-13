#!/usr/bin/env python3
"""A stdio fixture for the official GitHub MCP command. No network or real tokens."""

import hashlib
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path


def install(root):
    binary = root / "github-mcp-server"
    shutil.copyfile(__file__, binary)
    binary.chmod(0o700)
    return {
        "PATH": f"{root}:{os.environ['PATH']}",
        "ANSI_LINEAR_STATE_DIR": str(root),
        "ANSI_LINEAR_GITHUB_REPO": "sample/repo",
        "GITHUB_PERSONAL_ACCESS_TOKEN": "fixture-only",
    }


def respond(message):
    method = message["method"]
    if method == "initialize":
        return {
            "protocolVersion": message["params"]["protocolVersion"],
            "serverInfo": {"name": "fixture", "version": "1"},
            "capabilities": {"tools": {}},
        }
    if method == "tools/list":
        fields = {
            k: {"type": "string"}
            for k in ("owner", "repo", "sha", "ref", "method", "path")
        }
        return {
            "tools": [
                {
                    "name": name,
                    "description": "Fixture description",
                    "inputSchema": {
                        "type": "object",
                        "properties": fields,
                        "required": ["owner", "repo"],
                    },
                    "annotations": {"readOnlyHint": name != "push_files"},
                }
                for name in [*sys.argv[4].split(","), "push_files", "search_code"]
            ]
        }
    assert method == "tools/call"
    root = Path(__file__).parent
    params = message["params"]
    assert params["_meta"]["ansi"]["agent"] == "liaison"
    assert "ANSI_LINEAR_STATE_DIR" not in os.environ
    digest = hashlib.sha256(
        os.environ["GITHUB_PERSONAL_ACCESS_TOKEN"].encode()
    ).hexdigest()
    with (root / "calls").open("a") as log:
        print(json.dumps([params["name"], params["arguments"], digest]), file=log)
    path = params["arguments"].get("path")
    if path in ("stop", "next-turn"):
        db = sqlite3.connect(root / "bridge.sqlite", isolation_level=None)
        if path == "stop":
            db.execute("UPDATE threads SET stopped=1")
        else:
            db.execute("UPDATE inbox SET finished=1")
            db.execute("""INSERT INTO inbox(request, thread, actor, mode, body, event, received)
                        SELECT 'next', thread, actor, mode, body, 'evt2', received + 1 FROM inbox LIMIT 1""")
        db.close()
    if path == "fail":
        return {
            "isError": True,
            "content": [{"type": "text", "text": "private provider diagnostic"}],
        }
    resource = {"uri": "repo://sample/repo/hello.py", "text": "print('hello')"}
    if path == "binary":
        resource = {"uri": "repo://sample/repo/blob", "blob": "AA=="}
    if path == "large-file":
        resource["text"] = "oversized" + "é" * 48_000
    if path == "large-result":
        return {"content": [{"type": "text", "text": "oversized" + "x" * 256_000}]}
    return {
        "content": [
            {"type": "text", "text": "file downloaded"},
            {"type": "resource", "resource": resource},
        ]
    }


if __name__ == "__main__":
    assert sys.argv[1:4] == ["stdio", "--read-only", "--tools"]
    for raw in sys.stdin:
        req = json.loads(raw)
        if "id" in req:
            print(
                json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": respond(req)}),
                flush=True,
            )
