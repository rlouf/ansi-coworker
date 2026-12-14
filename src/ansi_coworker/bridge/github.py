"""PR feedback routes are set by a signed human reply in a Linear thread."""

import json
import logging
import os
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime

from aiohttp import ClientError, web

from . import state
from .github_policy import INSTALLATION, REPOSITORY, covers

USER_URL = "https://api.github.com/user"
COMMAND = re.compile(
    r"(watch|unwatch) PR (?:([a-z0-9-]+/[a-z0-9_.-]+))?#([1-9][0-9]{0,9})",
    re.IGNORECASE,
)
EVENTS = {
    "issue_comment": ("created", "comment", "issuecomment-"),
    "pull_request_review_comment": ("created", "comment", "discussion_r"),
    "pull_request_review": ("submitted", "review", "pullrequestreview-"),
}


def grant(db, key, installation, text):
    """A positive directive from an allowed human grants one destination, once."""
    if not isinstance(text, str) or len(json.dumps(text)) > 48000:
        return
    directive = re.match(
        r"^\s*(?:(?:@\S+|\[@[^\]]+\]\([^)]+\))\s+)?(?:/pr|(?:please\s+)?(?:open|create|prepare|submit|make)"
        r"\s+(?:a\s+)?(?:draft\s+)?(?:pr|pull request)\s+(?:in|for|on))"
        r"\s+(?:https://github\.com/)?([a-z0-9-]+/[a-z0-9_.-]+)(?=\s|[:,]|$)",
        text,
        re.IGNORECASE,
    )
    if directive and REPOSITORY.fullmatch(repo := directive[1].rstrip(".")):
        db.execute("INSERT INTO repo_grants VALUES(?,?,?)", (key, installation, repo))
        db.execute("UPDATE inbox SET body=? WHERE request=?", (text, key))


def draft_url(db, request):
    row = db.execute(
        "SELECT repo,number FROM repo_changes JOIN repo_grants USING(request) "
        "WHERE request=? AND number IS NOT NULL",
        (request,),
    ).fetchone()
    if row:
        return f"https://github.com/{row['repo']}/pull/{row['number']}"


def revision_receipt(db, request):
    row = db.execute(
        """SELECT g.repo,c.number,r.head,r.confirmed FROM repo_revisions r
           JOIN repo_changes c ON c.request=r.draft JOIN repo_grants g ON g.request=r.draft
           WHERE r.request=? AND r.head IS NOT NULL""",
        (request,),
    ).fetchone()
    if row:
        url = f"https://github.com/{row['repo']}/pull/{row['number']}"
        if row["confirmed"]:
            return f"Updated [PR #{row['number']}]({url}) in [{row['head'][:8]}]({url}/commits/{row['head']})."
        return f"I couldn’t confirm the push to [PR #{row['number']}]({url}). Check GitHub before retrying."


@dataclass(frozen=True, repr=False)
class GitHub:
    repo: str
    signing: str
    owner: int | None = None
    publish_token: str | None = None
    installation: str = ""

    @classmethod
    def load(cls, env=None):
        env = os.environ if env is None else env
        secret = env.get("GITHUB_WEBHOOK_SECRET", "").strip()
        if not secret:
            return None
        repo = env.get("ANSI_LINEAR_GITHUB_REPO", "").strip()
        if INSTALLATION.fullmatch(repo):
            user = env.get("ANSI_GITHUB_FEEDBACK_USER", "")
            install = env.get("GITHUB_APP_INSTALLATION_ID", "")
            if not (user.isdecimal() and int(user) > 0 and install.isdecimal()):
                raise ValueError(
                    "Check GitHub App settings and the connected reviewer's identity."
                )
            return cls(repo, secret, int(user), installation=install)
        if not REPOSITORY.fullmatch(repo):
            raise ValueError("set ANSI_LINEAR_GITHUB_REPO to the webhook repository")
        token = env.get("ANSI_LINEAR_PUBLISH_TOKEN", "").strip()
        if token and token == env.get("GITHUB_PERSONAL_ACCESS_TOKEN", "").strip():
            raise ValueError("use a separate publish token from the GitHub read token")
        return cls(repo, secret, publish_token=token or None)

    async def connected(self, http):
        """Resolve the connected user once per receiver start. Never infer it from a PR."""
        if self.installation:
            return self
        token = os.getenv("GITHUB_PERSONAL_ACCESS_TOKEN", "").strip()
        if not token and self.publish_token:
            return replace(self, owner=None)  # CI needs no personal read credential.
        if token:
            try:
                async with http.get(
                    USER_URL,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                    },
                    allow_redirects=False,
                ) as response:
                    if response.status == 200:
                        account = await response.json()
                        if isinstance(account, dict) and account.get("type") == "User":
                            owner = account.get("id")
                            if type(owner) is int and owner > 0:
                                return replace(self, owner=owner)
            except (ClientError, TimeoutError, ValueError):
                pass
        logging.getLogger(__name__).warning(
            "Owner feedback unavailable. Check GITHUB_PERSONAL_ACCESS_TOKEN to enable it."
        )
        return replace(self, owner=None)


def reconcile(db, config):
    """Retire disabled watches and pending feedback from a previous account."""
    gh = config.github
    for row in db.execute("SELECT id, repo, actor FROM github_watches").fetchall():
        if (
            not gh
            or not covers(gh.repo, row["repo"])
            or row["actor"] not in config.actors
        ):
            db.execute("DELETE FROM github_watches WHERE id=?", (row["id"],))
    if gh and gh.owner is not None:
        db.execute(
            """UPDATE github_feedback SET watch=NULL WHERE watch IS NOT NULL
               AND request IN (SELECT request FROM inbox WHERE mode='github'
               AND actor!=?)""",
            (f"github:{gh.owner}",),
        )


def command(db, config, key, thread, actor, body):
    """Only invoked for authenticated Linear follow-ups, inside the inbox transaction."""
    match = COMMAND.fullmatch(body.strip())
    if not match:
        return False
    db.execute(
        "UPDATE inbox SET mode='watch_command',finished=1 WHERE request=?", (key,)
    )
    action, repo, number = match.groups()
    if not config:
        message = "GitHub wakeups are disabled on this installation."
    elif config.owner is None and action.lower() == "watch":
        message = "I couldn’t verify the connected GitHub account. Ask the operator to reconnect it."
    elif not covers(config.repo, repo or config.repo):
        message = (
            f"Specify an accessible repository with `{action} PR owner/repo#{number}`."
        )
    elif not db.execute(
        "SELECT 1 FROM threads WHERE thread=? AND started=1 AND stopped=0", (thread,)
    ).fetchone():
        message = "Wait for the first reply, then try the watch command again."
    else:
        message = change_watch(
            db, repo or config.repo, int(number), thread, actor, action.lower()
        )
    state.enqueue(db, key, "response", message)
    return True


def change_watch(db, repo, number, thread, actor, action):
    link = f"[{repo}#{number}](https://github.com/{repo}/pull/{number})"
    if action == "unwatch":
        db.execute(
            "DELETE FROM github_watches WHERE repo=? AND number=? AND thread=?",
            (repo, number, thread),
        )
        return f"This thread is no longer watching {link}."

    # A stopped thread cannot reserve a PR forever. Never redirect a live watch.
    db.execute(
        """DELETE FROM github_watches WHERE repo=? AND number=?
                  AND thread IN (SELECT thread FROM threads WHERE stopped=1)""",
        (repo, number),
    )
    db.execute(
        """INSERT OR IGNORE INTO github_watches(repo,number,thread,actor,since)
                  VALUES(?,?,?,?,?)""",
        (repo, number, thread, actor, int(time.time())),
    )
    current = db.execute(
        "SELECT thread FROM github_watches WHERE repo=? AND number=?", (repo, number)
    ).fetchone()
    if current["thread"] != thread:
        return "Another Linear thread already watches this PR. Unwatch it there first."
    return (
        f"Watching {link} for comments and reviews by the connected GitHub user. "
        f"Reply with `unwatch PR {repo}#{number}` to stop."
    )


def positive(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise web.HTTPBadRequest()
    return value


def normalize(gh, kind, event):
    """Keep one human response and the context needed to locate the reviewed code."""
    spec = EVENTS.get(kind)
    if not spec:
        return None
    action, field, anchor = spec
    if event.get("action") != action:
        return None
    try:
        repo = event["repository"]["full_name"]
        if not covers(gh.repo, repo):
            return None
        if (
            gh.installation
            and str(event.get("installation", {}).get("id")) != gh.installation
        ):
            return None
        if kind == "issue_comment":
            pull = event["issue"]
            if not isinstance(pull.get("pull_request"), dict):
                return None
        else:
            pull = event["pull_request"]
        number = positive(pull["number"])
        item = event[field]
        author, sender = item["user"], event["sender"]
        user_id = positive(author["id"])
        if (
            author["type"] != "User"
            or sender["type"] != "User"
            or positive(sender["id"]) != user_id
            or user_id != gh.owner
            or item.get("performed_via_github_app")
        ):
            return None
        login = author["login"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", login):
            raise web.HTTPBadRequest()
        feedback_id = positive(item["id"])
        review = kind == "pull_request_review"
        timestamp = datetime.fromisoformat(
            item["submitted_at" if review else "created_at"]
        )
        if timestamp.tzinfo is None:
            raise web.HTTPBadRequest()
        body = item.get("body")
        if review and body is None:
            body = ""
        if not isinstance(body, str) or (not review and not body.strip()):
            raise web.HTTPBadRequest()
        data = {
            "github_repo": repo,
            "pull_number": number,
            "github_actor_id": str(user_id),
            "author": login,
            "kind": kind,
            "url": f"https://github.com/{repo}/pull/{number}#{anchor}{feedback_id}",
        }
        if review:
            status = item["state"].lower()
            if status not in ("approved", "changes_requested", "commented"):
                return None
            data["review_state"] = status
        if kind == "pull_request_review_comment":
            path = item["path"]
            if not isinstance(path, str) or not path or len(path) > 1024:
                raise web.HTTPBadRequest()
            data["path"] = path
            if (line := item.get("line")) is not None:
                data["line"] = positive(line)
        return timestamp.timestamp(), feedback_id, data, body
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise web.HTTPBadRequest() from None


def revision_target(db, gh, watch, event, data, body):
    """Bind the delivery to a draft we opened for this same Linear thread."""
    repo_id = event["repository"].get("id")
    if not (
        gh.installation
        and type(repo_id) is int
        and 0 < repo_id < 2**63
        and body.strip()
        and data.get("review_state") != "approved"
    ):
        return None
    return db.execute(
        """SELECT c.request FROM repo_changes c JOIN repo_grants g USING(request)
           JOIN inbox i USING(request)
           WHERE g.installation=? AND g.repo=? AND c.repo_id=? AND c.number=?
           AND i.thread=? AND i.actor=? AND i.mode IN ('advice','delegate')""",
        (
            gh.installation,
            watch["repo"],
            repo_id,
            watch["number"],
            watch["thread"],
            watch["actor"],
        ),
    ).fetchone()


def accept(db, config, kind, delivery, event):
    """Handle a signature-verified GitHub delivery. The payload cannot select a thread."""
    gh = config.github
    feedback = normalize(gh, kind, event)
    if feedback is None:
        return False
    timestamp, feedback_id, data, body = feedback
    with state.transaction(db):
        watch = db.execute(
            """
            SELECT w.* FROM github_watches w JOIN threads USING(thread) JOIN installation
            WHERE repo=? AND number=? AND started=1 AND stopped=0 AND access IS NOT NULL
            AND since<=?
            """,
            (data["github_repo"], data["pull_number"], timestamp),
        ).fetchone()
        if not watch or watch["actor"] not in config.actors:
            return False
        # Keep the original event schema for read-only installations.
        draft = revision_target(db, gh, watch, event, data, body)
        if draft:
            data["can_revise"] = True
            item = event[EVENTS[kind][1]]
            sha = item.get("commit_id")
            if isinstance(sha, str) and re.fullmatch("[a-f0-9]{40}", sha):
                data["reviewed_sha"] = sha
            if kind == "pull_request_review_comment":
                if item.get("side") in ("LEFT", "RIGHT"):
                    data["side"] = item["side"]
                hunk = item.get("diff_hunk")
                if isinstance(hunk, str) and hunk:
                    data["diff_hunk"] = hunk[-2000:]
        size = len(json.dumps([data, body]))
        if size > 48000 and data.pop("diff_hunk", None):
            size = len(json.dumps([data, body]))
        if size > 48000:
            raise web.HTTPRequestEntityTooLarge(max_size=48000, actual_size=size)
        if not db.execute(
            "INSERT OR IGNORE INTO deliveries VALUES(?)", ("github:" + delivery,)
        ).rowcount:
            return False
        # The delivery header is outside the HMAC. Also deduplicate the signed
        # feedback identity, including across unwatch and a later re-watch.
        key = f"github:{data['github_repo'].lower()}:{kind}:{feedback_id}"
        inserted = db.execute(
            """INSERT OR IGNORE INTO inbox(request,thread,actor,mode,body,received)
               VALUES (?,?,?,'github',?,?)""",
            (
                key,
                watch["thread"],
                "github:" + data["github_actor_id"],
                body,
                time.time(),
            ),
        ).rowcount
        db.execute(
            "INSERT INTO delivery_requests VALUES(?,?)", ("github:" + delivery, key)
        )
        if not inserted:
            return False
        db.execute(
            "INSERT INTO github_feedback(request,watch,metadata) VALUES(?,?,?)",
            (key, watch["id"], json.dumps(data)),
        )
        if draft:
            db.execute(
                "INSERT INTO repo_revisions(request,draft) VALUES(?,?)",
                (key, draft["request"]),
            )
    return True
