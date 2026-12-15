"""Choose a Linear team and people before the first receiver can accept work."""

import asyncio
import json
import secrets
import time
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass

from aiohttp import ClientSession, ClientTimeout, web

from . import routing, settings
from .bootstrap import COMMAND
from .bridge import linear, state
from .host import private_file, require

TEAMS = """query SetupTeams($after: String) {
  teams(first: 50, after: $after) {
    nodes { id name key } pageInfo { hasNextPage endCursor }
  }
}"""
MEMBERS = """query SetupMembers($team: String!, $after: String) {
  team(id: $team) {
    id members(first: 50, after: $after) {
      nodes { id name displayName active app } pageInfo { hasNextPage endCursor }
    }
  }
}"""


@dataclass(frozen=True, repr=False)
class Credentials:
    client: str
    secret: str
    redirect: str


@dataclass(frozen=True, repr=False)
class Grant:
    client: str
    org: str
    app: str
    team: str
    tokens: tuple
    names: dict[str, str]

    def activate(self, target, config, write_settings):
        """Bind the approved selection once. Never supersede a prior installation."""
        require(
            self.client == config.client
            and self.team == config.team
            and config.actors == self.names.keys() - {self.team},
            "The approved selection changed. Retry setup.",
        )
        require(self.tokens[2] > time.time(), "Authorization expired. Repeat setup.")
        with (
            state.channel(target.state, "writer"),
            closing(state.connect(target.state)) as db,
            state.transaction(db),
        ):
            require(
                not db.execute("SELECT 1 FROM installation").fetchone(),
                f"An installation already exists. Check {COMMAND} status.",
            )
            db.execute(
                "INSERT INTO installation VALUES(1,?,?,?,?,?,?,?)",
                (self.client, self.org, self.team, self.app, *self.tokens),
            )
            write_settings()
        save_names(target, self.names)


def save_names(target, labels):
    settings.save(target.state / "linear-names.json", json.dumps(labels))


def names(target):
    """Labels are for display only. Authorization always uses verified IDs."""
    path = target.state / "linear-names.json"
    private_file(path)
    if path.exists():
        try:
            labels = json.loads(path.read_text())
            if isinstance(labels, dict):
                return {
                    k: v
                    for k, v in labels.items()
                    if isinstance(v, str) and v.isprintable()
                }
        except ValueError:
            pass
    return {}


def callback_app(nonce, result):
    async def accept(request):
        query = request.query
        supplied = query.getall("state", [])
        headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        if (
            result.done()
            or len(supplied) != 1
            or not supplied[0].isascii()
            or not secrets.compare_digest(supplied[0], nonce)
        ):
            return web.Response(status=400, headers=headers)
        codes = query.getall("code", [])
        if len(codes) != 1 or not codes[0] or "error" in query:
            result.set_result(None)
            return web.Response(
                status=400, text="Access declined. Return to setup.", headers=headers
            )
        result.set_result(codes[0])
        return web.Response(
            text="Return to the terminal to select your team and people.",
            headers=headers,
        )

    app = web.Application()
    app.router.add_get(settings.CALLBACK, accept, allow_head=False)
    return app


async def authorize(target, api, show_link):
    url, nonce, verifier = linear.authorization_request(api.config)
    result = asyncio.get_running_loop().create_future()
    path = routing.socket_path(target, api.config.redirect)
    async with routing.temporary_site(callback_app(nonce, result), path):
        show_link(url)
        try:
            code = await asyncio.wait_for(result, 600)
        except TimeoutError:
            raise ValueError(
                "The link expired. Run setup again for a new one."
            ) from None
        require(code, "Linear authorization declined. Repeat setup to try again.")
    try:
        return await api.exchange(code, verifier)
    except linear.Failure as exc:
        if exc.status in (400, 401):
            raise ExchangeRejected(
                "Linear rejected the OAuth exchange. Check the client ID, secret and redirect URI."
            ) from None
        raise ValueError(
            "Could not reach the Linear token service. Check connectivity and retry setup."
        ) from None


class ExchangeRejected(ValueError):
    """Offer credential correction before opening another approval link."""


async def directory(api, access, team=None):
    """Follow cursors only while the operator is configuring access."""
    cursor = None
    seen = set()
    entries = {}
    while True:
        if team:
            data = await api.graphql(access, MEMBERS, team=team, after=cursor)
            if data["team"]["id"] != team:
                raise linear.Failure()
            connection = data["team"]["members"]
        else:
            data = await api.graphql(access, TEAMS, after=cursor)
            connection = data["teams"]
        for node in connection["nodes"]:
            if team and (
                node.get("active") is not True or node.get("app") is not False
            ):
                continue
            uid = settings.validate("team_id" if not team else "actor_ids", node["id"])
            if "," in uid:
                raise linear.Failure()
            # Provider text is data, never terminal control sequences.
            name = clean(node["name"])
            alias = clean(node["displayName"] if team else node["key"])
            entries[uid] = f"{name} ({alias})" if name != alias else name
        page = connection["pageInfo"]
        if page["hasNextPage"] is False:
            break
        cursor = page["endCursor"]
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise linear.Failure()
        seen.add(cursor)
    return dict(sorted(entries.items(), key=lambda item: item[1].casefold()))


def clean(text):
    if not isinstance(text, str) or not text.strip():
        raise linear.Failure()
    return "".join(c if c.isprintable() else " " for c in text)[:100].strip()


async def discover(target, values, *, show_link, select):
    credentials = Credentials(
        *(
            values[settings.key(field)]
            for field in ("client_id", "client_secret", "endpoint")
        )
    )
    try:
        async with ClientSession(timeout=ClientTimeout(total=25)) as http:
            api = linear.Linear(None, credentials, http)
            tokens = await authorize(target, api, show_link)
            teams = await directory(api, tokens[0])
            selected = select(teams)
            require(
                len(selected) == 1 and selected.keys() <= teams.keys(),
                "Choose one available team.",
            )
            team = next(iter(selected))
            org, app, _ = await api.identity(tokens[0], team)
            members = await directory(api, tokens[0], team)
            people = select(members, people=True)
            require(
                people and people.keys() <= members.keys(),
                "Choose active team members.",
            )
            require(app not in people, "Select a human account.")
            return Grant(credentials.client, org, app, team, tokens, selected | people)
    except (linear.Failure, KeyError, TypeError, AttributeError) as exc:
        if isinstance(exc, linear.Failure) and exc.status in (401, 403):
            raise ValueError(
                "Linear denied directory access. Check the app’s workspace and team permissions."
            ) from None
        raise ValueError(
            "Could not verify the Linear app and team. Check connectivity and team access. Repeat setup or use --prepare-only to enter IDs."
        ) from None


@asynccontextmanager
async def verified_app(target, config, *, refresh=False):
    """Use a current grant. Only the receiver can rotate tokens while it's running."""
    from . import managed
    from .bridge import health

    with managed.database(target) as db:
        row = db.execute(
            "SELECT org,app,access,expires FROM installation WHERE access IS NOT NULL"
        ).fetchone()
    require(row, "Authorize Linear with setup first.")
    try:
        async with ClientSession(timeout=ClientTimeout(total=25)) as http:
            access = row["access"]
            if row["expires"] < time.time() + 30:
                require(
                    refresh,
                    "Grant needs refresh. The next Linear request refreshes it. Then check again.",
                )
                require(
                    not health.running(target.state, "writer"),
                    "The receiver owns the expiring grant. Stop services before refreshing access.",
                )
                with (
                    state.channel(target.state, "writer"),
                    closing(state.connect(target.state)) as db,
                ):
                    access = await linear.Linear(db, config, http).access()
            api = linear.Linear(None, config, http)
            org, app, _ = await api.identity(access, config.team)
            require(
                (org, app) == (row["org"], row["app"]),
                "Linear identity changed. Check the original installation.",
            )
            yield api, access, app
    except (linear.Failure, KeyError, TypeError, AttributeError):
        raise ValueError(
            "Check app access to your Linear team and try again."
        ) from None


async def installed(target, config, *, people=False):
    async with verified_app(target, config, refresh=people) as (api, access, app):
        if people:
            members = await directory(api, access, config.team)
            members.pop(app, None)
            return members
