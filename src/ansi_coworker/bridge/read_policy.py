"""Check the active Linear request on both sides of a mounted MCP read."""

import json
import sqlite3
import sys
from contextlib import closing
from typing import NamedTuple

from . import state


class Request(NamedTuple):
    id: str
    team: str
    issue: str
    watched_repo: str | None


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
            SELECT request, team, issue, watched_repo
            FROM work_items JOIN installation
            WHERE access IS NOT NULL AND started=1 AND stopped=0
            AND mode NOT IN ('worker','result')
            AND event IS NOT NULL AND finished=0
            AND 'agent/liaison/linear-' || org || '-' || issue = ?
            LIMIT 2
            """,
            (session,),
        ).fetchall()
    if len(active) != 1:
        raise Unavailable("Expected one active Linear request for this session.")
    return Request(*active[0])


def decide(event, plugin, allowed, accept_result):
    if event["plugin"] != plugin:
        return {"allow": False}

    request = authorize(state.directory(), event["caller"])
    if not allowed(event["tool"], event["arguments"], request):
        return {"allow": False}
    if event["phase"] == "before-call":
        return {"allow": True, "context": request.id}
    if event["phase"] != "after-call" or event["context"] != request.id:
        return {"allow": False}

    result = event["result"]
    return {
        "allow": not result.get("isError")
        and (accept_result is None or accept_result(result))
    }


def run(plugin, allowed, accept_result=None):
    try:
        decision = decide(json.load(sys.stdin), plugin, allowed, accept_result)
    except (Unavailable, KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        decision = {"allow": False}
    print(json.dumps(decision))
