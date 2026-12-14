"""Choose a Linear team and people before the first receiver can accept work."""

import asyncio
import json
import secrets
import time
from contextlib import closing
from dataclasses import dataclass

from aiohttp import ClientSession, ClientTimeout, web

from . import routing, ui, wizard
from .bridge import linear, state
from .host import require
from .install import private_file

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
                "An installation already exists. Check ./ansi-coworker status.",
            )
            db.execute(
                "INSERT INTO installation VALUES(1,?,?,?,?,?,?,?)",
                (self.client, self.org, self.team, self.app, *self.tokens),
            )
            write_settings()
        save_names(target, self.names)


def save_names(target, labels):
    wizard.save(target.state / "linear-names.json", json.dumps(labels))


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
    app.router.add_get(wizard.CALLBACK, accept, allow_head=False)
    return app


async def authorize(target, api):
    url, nonce, verifier = linear.authorization_request(api.config)
    result = asyncio.get_running_loop().create_future()
    path = routing.socket_path(target, api.config.redirect)
    async with routing.temporary_site(callback_app(nonce, result), path):
        ui.heading("Authorize Linear to find your team")
        ui.note(
            "Open this private link as a workspace admin. Grant access only to the team you want. The link expires in ten minutes."
        )
        ui.note("You’ll choose who can use ansi before it accepts any issues.")
        ui.rows([("Permissions", linear.SCOPES)])
        ui.private_link(url)
        ui.busy("Waiting for browser approval…")
        try:
            code = await asyncio.wait_for(result, 600)
        except TimeoutError:
            raise ValueError(
                "The link expired. Run setup again for a new one."
            ) from None
        require(code, "Linear authorization declined. Repeat setup to try again.")
    return await api.exchange(code, verifier)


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
            uid = wizard.validate("team_id" if not team else "actor_ids", node["id"])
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


def select(entries, *, people=False):
    require(
        entries,
        "No active people in this team. Check Linear membership."
        if people
        else "No visible teams. Check the Linear app’s team access and retry setup.",
    )
    ui.heading("Who may ask ansi to work?" if people else "Choose the Linear team")
    if people:
        ui.note(
            "Include yourself to test. Only selected people can start work. Separate numbers with commas."
        )
    indexed = {str(n): uid for n, uid in enumerate(entries, 1)}
    for number, uid in indexed.items():
        ui.choice(number, entries[uid] + (f" · …{uid[-6:]}" if people else ""))
    while True:
        raw = ui.ask(
            "People" if people else "Team",
            default="1" if not people and len(entries) == 1 else "",
        )
        keys = [v.strip() for v in raw.split(",")]
        if (people or len(keys) == 1) and all(k in indexed for k in keys):
            return {indexed[k]: entries[indexed[k]] for k in keys}
        ui.warn(
            "Choose numbers from the list." if people else "Choose one team number."
        )


async def discover(target, values):
    credentials = Credentials(
        *(
            values[wizard.key(field)]
            for field in ("client_id", "client_secret", "endpoint")
        )
    )
    try:
        async with ClientSession(timeout=ClientTimeout(total=25)) as http:
            api = linear.Linear(None, credentials, http)
            tokens = await authorize(target, api)
            teams = await directory(api, tokens[0])
            selected = select(teams)
            team = next(iter(selected))
            org, app, _ = await api.identity(tokens[0], team)
            people = select(await directory(api, tokens[0], team), people=True)
            require(app not in people, "Select a human account.")
            return Grant(credentials.client, org, app, team, tokens, selected | people)
    except (linear.Failure, KeyError, TypeError, AttributeError):
        raise ValueError(
            "Could not verify the Linear app and team. Check the client credentials and team access. Repeat setup or use --prepare-only to enter IDs."
        ) from None


async def installed(target, config, *, people=False):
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
                    people,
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
            if people:
                members = await directory(api, access, config.team)
                members.pop(app, None)
                return members
    except (linear.Failure, KeyError, TypeError, AttributeError):
        raise ValueError(
            "Check app access to your Linear team and try again."
        ) from None


def permissions(services, config):
    target = services.target
    original = target.receiver.read_text()
    members = asyncio.run(installed(target, config, people=True))
    current = ", ".join(
        members.get(uid, "…" + uid[-6:]) for uid in sorted(config.actors)
    )
    ui.value("Currently allowed", current)
    people = select(members, people=True)
    require(
        config.project_creators <= people.keys(),
        "Remove project creation privileges before removing those users.",
    )
    selected = {wizard.key("actor_ids"): ",".join(people)}
    if config.actors == people.keys():
        ui.ok("Access unchanged.")
        return
    ui.value("Only these people will be allowed", ", ".join(people.values()))
    if not wizard.confirm("Update Linear access and restart active services?"):
        return
    require(
        target.receiver.read_text() == original,
        "Settings changed. Review access again.",
    )
    services.replace(
        target.receiver, wizard.render(original, selected), ["receiver", "runtime"]
    )
    labels = names(target)
    save_names(
        target, {config.team: labels.get(config.team, "…" + config.team[-6:]), **people}
    )
    ui.ok("Linear access updated.")
