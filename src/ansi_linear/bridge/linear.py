"""The receiver owns the Linear app credentials. MCP reads authenticate separately."""

import asyncio
import base64
import hashlib
import os
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

from aiohttp import ClientError

from .github import GitHub
from .state import begin_write, disable, finish_write, transaction, wake

API = "https://api.linear.app"
SCOPES = "read,write,app:assignable,app:mentionable"
IDENTITY = """query Installation($team: String!) {
    viewer { id organization { id } }
    team(id: $team) { id }
}"""
ACTIVITY = """mutation Send($input: AgentActivityCreateInput!) {
    agentActivityCreate(input: $input) { success agentActivity { id } }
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

    @classmethod
    def load(cls):
        def setting(key):
            value = os.getenv("LINEAR_" + key, "").strip()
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
            for item in os.getenv("LINEAR_PROJECT_CREATOR_IDS", "").split(",")
            if item.strip()
        )
        if not creators <= actors:
            raise ValueError(
                "LINEAR_PROJECT_CREATOR_IDS must be a subset of LINEAR_ACTOR_IDS"
            )
        github = GitHub.load()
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
        )


def authorize(db, config):
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    with transaction(db):
        db.execute("DELETE FROM authorization")
        db.execute(
            "INSERT INTO authorization VALUES(?,?,?)",
            (state, verifier, time.time() + 600),
        )
    return "https://linear.app/oauth/authorize?" + urlencode(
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


class Failure(Exception):
    """Never include credentials, request URLs or provider response text."""

    def __init__(self, status=0):
        self.status = status
        super().__init__("Linear request failed")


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
                if response.status != 200:
                    raise Failure(response.status)
                if path == "/oauth/revoke":
                    return
                result = await response.json()
                if not isinstance(result, dict):
                    raise Failure()
                errors = result.get("errors")
                if errors:
                    if not isinstance(errors, list):
                        raise Failure()
                    for error in errors:
                        extension = (
                            error.get("extensions") if isinstance(error, dict) else None
                        )
                        if not isinstance(extension, dict):
                            continue
                        code = extension.get("code")
                        if code in ("UNAUTHENTICATED", "AUTHENTICATION_ERROR"):
                            raise Failure(401)
                        if code in ("ENTITY_NOT_FOUND", "NOT_FOUND"):
                            raise Failure(404)
                        if code == "FORBIDDEN":
                            raise Failure(403)
                        if code == "BAD_USER_INPUT":
                            raise Failure(400)
                    raise Failure()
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
            tokens = await self.tokens(
                grant_type="authorization_code",
                code=code,
                redirect_uri=self.config.redirect,
                code_verifier=row[0],
            )
            # A revocation or a newer authorization can invalidate the callback
            # during either network round trip. The consumed nonce is single use.
            if not self.db.execute(
                "SELECT 1 FROM authorization WHERE state=?", (state,)
            ).fetchone():
                raise Failure()
            result = await self.graphql(tokens[0], IDENTITY, team=self.config.team)
            viewer = result.get("viewer") or {}
            org = (viewer.get("organization") or {}).get("id")
            app = viewer.get("id")
            team = (result.get("team") or {}).get("id")
            if not org or not app or team != self.config.team:
                raise Failure()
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
            """SELECT i.actor,i.mode FROM deliverable i JOIN installation
            WHERE i.request=? AND i.thread=? AND access=?""",
            (row["request"], row["thread"], access),
        ).fetchone()
        if not target:
            raise Failure()
        if target["mode"] == "stop" and target["actor"] not in self.config.actors:
            raise Failure(403)
        if target["mode"] != "stop":
            begin_write(self.db, row, "Linear activity")
        try:
            data = await self.graphql(
                access,
                ACTIVITY,
                input={
                    "id": row["id"],
                    "agentSessionId": row["thread"],
                    "content": {"type": row["kind"], "body": row["body"]},
                    **signal,
                },
            )
        except Failure as err:
            if err.status == 401:
                self.db.execute(
                    "UPDATE installation SET expires=0 WHERE access=?", (access,)
                )
            raise
        result = data.get("agentActivityCreate")
        if (
            not isinstance(result, dict)
            or not result.get("success")
            or not isinstance(result.get("agentActivity"), dict)
        ):
            raise Failure()
        activity = result["agentActivity"].get("id")
        if not isinstance(activity, str) or not activity:
            raise Failure()
        finish_write(self.db, row)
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
