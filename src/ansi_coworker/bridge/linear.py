"""The receiver owns the Linear app credentials. MCP reads authenticate separately."""

import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit

from aiohttp import ClientError

from .github import GitHub
from .inbox import disable
from .state import begin_write, finish_write, pending, transaction, wake

LOG = logging.getLogger(__name__)
API = "https://api.linear.app"
SCOPES = "read,write,app:assignable,app:mentionable"
IDENTITY = """query Installation($team: String!) {
    viewer { id organization { id } }
    team(id: $team) { id }
}"""
APPLICATION = """query WebhookApplication($client: String!) {
    applicationInfo(clientId: $client) { id clientId }
}"""
SOURCE = """query GitSource($thread: String!) {
  agentSession(id: $thread) {
    id creator { id } issue { id team { id } }
    sourceComment { id body user { id } }
  }
}"""
ACTIVITY = """mutation Send($input: AgentActivityCreateInput!) {
    agentActivityCreate(input: $input) { success agentActivity { id } }
}"""
LOOKUP = """query ActivityById($id: String!) {
  agentActivity(id: $id) {
    id archivedAt agentSession { id } user { id } signal signalMetadata
    content {
      ... on AgentActivityThoughtContent { type body }
      ... on AgentActivityResponseContent { type body }
      ... on AgentActivityElicitationContent { type body }
      ... on AgentActivityErrorContent { type body }
    }
  }
}"""


@dataclass(frozen=True, repr=False)
class Config:
    client: str
    secret: str
    signing: str
    redirect: str
    team: str
    actors: frozenset[str]
    project_creators: frozenset[str] = frozenset()
    github: GitHub | None = None
    git_installation: str = ""

    @classmethod
    def load(cls, env=None):
        env = os.environ if env is None else env

        def setting(key):
            value = env.get("LINEAR_" + key, "").strip()
            if not value:
                raise ValueError(f"set LINEAR_{key}")
            return value

        redirect = setting("REDIRECT_URI")
        parts = urlsplit(redirect)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.path != "/oauth/callback"
            or parts.query
            or parts.fragment
            or parts.username is not None
        ):
            raise ValueError(
                "use https://your-host/oauth/callback for LINEAR_REDIRECT_URI"
            )
        actors = frozenset(item.strip() for item in setting("ACTOR_IDS").split(","))
        if "" in actors:
            raise ValueError("list the allowed Linear user IDs in LINEAR_ACTOR_IDS")
        creators = frozenset(
            item.strip()
            for item in env.get("LINEAR_PROJECT_CREATOR_IDS", "").split(",")
            if item.strip()
        )
        if not creators <= actors:
            raise ValueError(
                "LINEAR_PROJECT_CREATOR_IDS must be a subset of LINEAR_ACTOR_IDS"
            )
        github = GitHub.load(env)
        if github and github.signing == setting("WEBHOOK_SECRET"):
            raise ValueError("use different webhook secrets for Linear and GitHub")
        return cls(
            setting("CLIENT_ID"),
            setting("CLIENT_SECRET"),
            setting("WEBHOOK_SECRET"),
            redirect,
            setting("TEAM_ID"),
            actors,
            creators,
            github,
            env.get("GITHUB_APP_INSTALLATION_ID", ""),
        )


def authorization_request(config):
    """Build a PKCE challenge without granting access to the receiver."""
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    url = "https://linear.app/oauth/authorize?" + urlencode(
        {
            "client_id": config.client,
            "redirect_uri": config.redirect,
            "response_type": "code",
            "actor": "app",
            "scope": SCOPES,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return url, state, verifier


def authorize(db, config):
    url, state, verifier = authorization_request(config)
    with transaction(db):
        db.execute("DELETE FROM authorization")
        db.execute(
            "INSERT INTO authorization VALUES(?,?,?)",
            (state, verifier, time.time() + 600),
        )
    return url


class Uncertain(Exception):
    """Only fixed, non-sensitive reasons may be stored for an operator."""


class Failure(Exception):
    """Never include credentials, request URLs or provider response text."""

    def __init__(self, status=0, retry_after=0, *, partial=False):
        self.status = status
        self.retry_after = retry_after
        self.rejected = not partial and status in (400, 401, 403, 404, 429)
        super().__init__("Linear request failed")

    def retry_edit(self, db, job):
        """Keep uncertain writes and rate limits on the receiver's retry path."""
        return (
            pending(db, job)
            or self.status == 429
            or (self.status not in (400, 403, 404) and job["tries"] < 3)
        )


def seconds(value, *, reset=False):
    """Linear reset timestamps are Unix milliseconds. Retry-After also permits HTTP dates."""
    try:
        number = float(value)
        if not math.isfinite(number):
            return 0
        if reset:
            return (number / 1000 if number >= 1e12 else number) - time.time()
        return number
    except (TypeError, ValueError, OverflowError):
        if not isinstance(value, str):
            return 0
    try:
        date = datetime.fromisoformat(value) if reset else parsedate_to_datetime(value)
        return date.timestamp() - time.time() if date.tzinfo else 0
    except (ValueError, TypeError, OSError, OverflowError):
        return 0


def rejection(status, headers, result):
    """Normalize HTTP and GraphQL failures without retaining provider messages."""
    errors = result.get("errors")
    extensions = (
        [
            e["extensions"]
            for e in errors
            if isinstance(e, dict) and isinstance(e.get("extensions"), dict)
        ]
        if isinstance(errors, list)
        else []
    )
    codes = [ext.get("code") for ext in extensions]
    delay = max(0, seconds(headers.get("Retry-After")))
    if status == 429 or any(code in ("RATELIMITED", "RATE_LIMITED") for code in codes):
        status = 429
        for key, value in headers.items():
            if key.lower().startswith("x-ratelimit-") and key.lower().endswith(
                "-reset"
            ):
                delay = max(delay, seconds(value, reset=True))
        for ext in extensions:
            delay = max(
                delay,
                seconds(ext.get("retryAfter")),
                seconds(ext.get("retryAfterMs")) / 1000,
                seconds(ext.get("resetAt"), reset=True),
            )
    elif status in (200, 400) and errors:
        status = 0
        for code in codes:
            if code in ("UNAUTHENTICATED", "AUTHENTICATION_ERROR"):
                status = 401
            elif code in ("ENTITY_NOT_FOUND", "NOT_FOUND"):
                status = 404
            elif code == "FORBIDDEN":
                status = 403
            elif code in ("BAD_USER_INPUT", "GRAPHQL_VALIDATION_FAILED"):
                status = 400
    data = result.get("data")
    partial = (
        any(value is not None for value in data.values())
        if isinstance(data, dict)
        else data is not None
    )
    return Failure(status, delay, partial=partial)


def matches_activity(activity, expected, app):
    if not isinstance(activity, dict):
        return False
    metadata = activity.get("signalMetadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return False
    return (
        activity.get("id") == expected["id"]
        and activity.get("archivedAt", True) is None
        and activity.get("user") == {"id": app}
        and activity.get("agentSession") == {"id": expected["agentSessionId"]}
        and activity.get("content") == expected["content"]
        and activity.get("signal") == expected.get("signal")
        and metadata == expected.get("signalMetadata")
    )


class Linear:
    def __init__(self, db, config, http, root=None):
        self.db = db
        self.config = config
        self.http = http
        self.root = root
        self.lock = asyncio.Lock()

    async def post(self, path, **options):
        try:
            async with self.http.post(
                API + path, allow_redirects=False, **options
            ) as response:
                if path == "/oauth/revoke" and response.status == 200:
                    return
                try:
                    result = await response.json()
                except (ClientError, ValueError):
                    if response.status == 200:
                        raise Failure() from None
                    result = {}
                if response.status != 200:
                    raise rejection(
                        response.status,
                        response.headers,
                        result if isinstance(result, dict) else {},
                    )
                if not isinstance(result, dict):
                    raise Failure()
                if result.get("errors"):
                    raise rejection(response.status, response.headers, result)
                return result
        except (ClientError, TimeoutError, ValueError):
            raise Failure() from None

    async def tokens(self, **form):
        result = await self.post(
            "/oauth/token",
            data=dict(
                client_id=self.config.client, client_secret=self.config.secret, **form
            ),
        )
        access, refresh, expires = (
            result.get(key) for key in ("access_token", "refresh_token", "expires_in")
        )
        if not (
            isinstance(access, str)
            and access
            and isinstance(refresh, str)
            and refresh
            and isinstance(expires, int)
            and expires > 0
        ):
            raise Failure()
        return access, refresh, time.time() + expires

    async def graphql(self, access, query, **variables):
        result = await self.post(
            "/graphql",
            headers={"Authorization": "Bearer " + access},
            json={"query": query, "variables": variables},
        )
        if not isinstance(result.get("data"), dict):
            raise Failure()
        return result["data"]

    async def exchange(self, code, verifier):
        return await self.tokens(
            grant_type="authorization_code",
            code=code,
            redirect_uri=self.config.redirect,
            code_verifier=verifier,
        )

    async def identity(self, access, team_id):
        result = await self.graphql(access, IDENTITY, team=team_id)
        viewer = result.get("viewer") or {}
        org = (viewer.get("organization") or {}).get("id")
        app = viewer.get("id")
        team = (result.get("team") or {}).get("id")
        if not org or not app or team != team_id:
            raise Failure()
        return org, app, team

    async def bind_application(self):
        """Resolve Linear's application UUID once, outside the webhook handler."""
        client = self.config.client
        if not self.db.execute(
            """SELECT 1 FROM installation WHERE client=? AND access IS NOT NULL
               AND client NOT IN (SELECT client FROM linear_application)""",
            (client,),
        ).fetchone():
            return
        try:
            data = await self.graphql(await self.access(), APPLICATION, client=client)
        except Failure:
            # Keep accepting exact client-ID matches during a provider outage.
            LOG.warning("Could not verify the Linear application ID. Restart to retry.")
            return
        app = data.get("applicationInfo")
        if (
            not isinstance(app, dict)
            or app.get("clientId") != client
            or not isinstance(app.get("id"), str)
            or not app["id"]
        ):
            LOG.warning("Linear returned an inconsistent application identity.")
            return
        self.db.execute(
            "INSERT OR REPLACE INTO linear_application VALUES(?,?)",
            (client, app["id"]),
        )

    async def install(self, state, code):
        async with self.lock:
            with transaction(self.db):
                row = self.db.execute(
                    """UPDATE authorization SET expires=0
                    WHERE state=? AND expires>? RETURNING verifier""",
                    (state, time.time()),
                ).fetchone()
            if not row or not code:
                raise Failure()
            tokens = await self.exchange(code, row[0])
            # A revocation or a newer authorization can invalidate the callback
            # during either network round trip. The consumed nonce is single use.
            if not self.db.execute(
                "SELECT 1 FROM authorization WHERE state=?", (state,)
            ).fetchone():
                raise Failure()
            org, app, team = await self.identity(tokens[0], self.config.team)
            with transaction(self.db):
                if not self.db.execute(
                    "DELETE FROM authorization WHERE state=?", (state,)
                ).rowcount:
                    raise Failure()
                previous = self.db.execute(
                    "SELECT org,app FROM installation"
                ).fetchone()
                if previous and tuple(previous) != (org, app):
                    raise Failure()
                self.db.execute(
                    """INSERT OR REPLACE INTO installation
                    VALUES (1,?,?,?,?,?,?,?)""",
                    (self.config.client, org, team, app, *tokens),
                )

    async def access(self):
        async with self.lock:
            row = self.db.execute(
                "SELECT * FROM installation WHERE access IS NOT NULL"
            ).fetchone()
            if not row:
                raise Failure()
            if row["expires"] > time.time() + 90:
                return row["access"]
            LOG.info("Refreshing Linear token for pending work")
            try:
                pair = await self.tokens(
                    grant_type="refresh_token", refresh_token=row["refresh"]
                )
            except Failure as err:
                if err.status in (400, 401):
                    with transaction(self.db):
                        disable(self.db)
                    if self.root is not None:
                        wake(self.root, "listener")
                raise
            # A revocation webhook can arrive while awaiting the token endpoint.
            updated = self.db.execute(
                """UPDATE installation SET access=?,refresh=?,expires=?
                            WHERE refresh=?""",
                (*pair, row["refresh"]),
            )
            if not updated.rowcount:
                raise Failure()
            return pair[0]

    async def send(self, row, **signal):
        access = await self.access()
        target = self.db.execute(
            """SELECT i.actor,i.mode,app FROM delivery_queue q JOIN inbox i USING(request)
            JOIN installation WHERE q.id=? AND q.thread=? AND access=?""",
            (row["id"], row["thread"], access),
        ).fetchone()
        if not target:
            raise Failure()
        if target["mode"] == "stop" and target["actor"] not in self.config.actors:
            raise Failure(403)
        payload = {
            "id": row["id"],
            "agentSessionId": row["thread"],
            "content": {"type": row["kind"], "body": row["body"]},
            **signal,
        }
        if pending(self.db, row):
            LOG.info("Reconciling Linear activity %s", row["id"])
            try:
                data = await self.graphql(access, LOOKUP, id=row["id"])
            except Failure as err:
                if err.status == 404 and err.rejected:
                    raise Uncertain("activity not found") from None
                raise
            if not matches_activity(data.get("agentActivity"), payload, target["app"]):
                raise Uncertain("activity missing or different")
            return row["id"]
        begin_write(self.db, row, "Linear activity")
        try:
            data = await self.graphql(access, ACTIVITY, input=payload)
        except Failure as err:
            if err.rejected:
                finish_write(self.db, row)
            raise
        result = data.get("agentActivityCreate")
        if (
            not isinstance(result, dict)
            or not result.get("success")
            or not isinstance(result.get("agentActivity"), dict)
        ):
            raise Failure()
        activity = result["agentActivity"].get("id")
        if activity != row["id"]:
            raise Uncertain("unexpected activity ID")
        return activity

    async def uninstall(self):
        row = self.db.execute("SELECT refresh FROM installation").fetchone()
        if row and row[0]:
            await self.post(
                "/oauth/revoke",
                data={"token": row[0], "token_type_hint": "refresh_token"},
            )
        with transaction(self.db):
            disable(self.db)
