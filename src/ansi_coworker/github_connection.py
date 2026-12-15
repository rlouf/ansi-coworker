"""GitHub connection settings and provider checks. No terminal interaction."""

import re
from dataclasses import dataclass
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout

from . import github_host, host, settings
from .bridge.github_policy import INSTALLATION, REPOSITORY
from .bridge.linear import Config
from .github_app import APP_ID, INSTALL_ID, KEY, OWNER, App, GitHubError, api
from .host import require
from .install import private_file

REPO = "ANSI_LINEAR_GITHUB_REPO"
TOKEN = "GITHUB_PERSONAL_ACCESS_TOKEN"
SIGNING = "GITHUB_WEBHOOK_SECRET"
API = "https://api.github.com"


@dataclass(frozen=True, repr=False)
class Connection:
    repo: str
    token: str
    signing: str = ""
    app: App | None = None
    reviewer: str = ""

    def values(self):
        if self.app:
            return {
                REPO: self.repo,
                SIGNING: self.signing,
                OWNER: self.reviewer,
                **self.app.values(),
            }
        return {REPO: self.repo, TOKEN: self.token, SIGNING: self.signing}

    def receiver(self):
        if self.app:
            return {
                REPO: self.repo,
                SIGNING: self.signing,
                OWNER: self.reviewer,
                INSTALL_ID: self.app.installation,
            }
        return self.values() if self.signing else {}

    def runtime(self, target):
        if self.app:
            try:
                self.app.validate(target.workspace)
                self.app.validate(
                    github_host.home(target, coding=True)
                    / github_host.CODING_WORKSPACE
                    / "live"
                )
            except GitHubError as error:
                raise ValueError(str(error)) from None
        return github_host.runtime(target, target.runtime_env(), self)


def load(target):
    private_file(target.github)
    if not target.github.exists():
        return None
    return parse(target.github.read_text())


def parse(text):
    data = settings.existing(text)
    if data.keys() == {REPO, OWNER, SIGNING, APP_ID, INSTALL_ID, KEY}:
        require(
            INSTALLATION.fullmatch(data[REPO])
            and (not data[SIGNING] or data[OWNER].isdigit()),
            "Check the GitHub App configuration.",
        )
        return Connection(data[REPO], "", data[SIGNING], App.load(data), data[OWNER])
    require(
        data.keys() == {REPO, TOKEN, SIGNING}
        and REPOSITORY.fullmatch(data[REPO])
        and data[TOKEN],
        "Check the private github.env file and retry setup --github.",
    )
    return Connection(data[REPO], data[TOKEN], data[SIGNING])


def check_receiver(values):
    require(
        not any(
            values.get(k)
            for k in (
                REPO,
                TOKEN,
                SIGNING,
                APP_ID,
                INSTALL_ID,
                KEY,
                "ANSI_LINEAR_PUBLISH_TOKEN",
            )
        ),
        "GitHub is managed in receiver.env. Keep using the manual setup in docs/linear.md.",
    )


def distinct_credentials(config, *, token="", signing=""):
    require(config.secret != config.signing, "Use distinct client and webhook secrets.")
    require(
        not token or token not in (config.signing, config.secret),
        "Use separate GitHub and Linear credentials.",
    )
    require(
        not signing or signing not in (token, config.secret, config.signing),
        "Use a distinct GitHub webhook secret, separate from your Linear credentials and GitHub token.",
    )


def receiver_env(values, connection):
    """Build and validate exactly the credentials passed to the managed receiver."""
    env = {
        k: v
        for k, v in values.items()
        if k.startswith(("LINEAR_", "GITHUB_"))
        or k in (REPO, "ANSI_LINEAR_PUBLISH_TOKEN")
    }
    if connection:
        check_receiver(values)
        env.update(connection.receiver())
        if connection.signing:
            env["ANSI_LINEAR_GITHUB_WEBHOOK"] = "1"
    config = Config.load(env)
    distinct_credentials(
        config,
        token=connection.token.strip() if connection else "",
        signing=connection.signing.strip() if connection else "",
    )
    return env


async def verify_account(repo, token):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    async with ClientSession(timeout=ClientTimeout(total=12), headers=headers) as http:

        async def get(path):
            async with http.get(API + path, allow_redirects=False) as response:
                if response.status == 401:
                    raise ValueError(
                        "GitHub rejected the token. Check its expiration and owner."
                    )
                require(
                    response.status == 200,
                    "Check the repository name, organization approval and token permissions on GitHub.",
                )
                return await response.json()

        try:
            account = await get("/user")
            require(
                isinstance(account, dict)
                and account.get("type") == "User"
                and type(account.get("id")) is int
                and account["id"] > 0,
                "Use a personal token for the GitHub account that will review PRs.",
            )
            info = await get(f"/repos/{repo}")
            require(
                isinstance(info, dict)
                and info.get("full_name", "").casefold() == repo.casefold(),
                "GitHub returned a different repository.",
            )
            # A token can see repository metadata even when it cannot read code.
            for path in ("commits?per_page=1", "issues?per_page=1", "pulls?per_page=1"):
                await get(f"/repos/{repo}/{path}")
            return account["login"], info["full_name"]
        except (ClientError, TimeoutError, KeyError, AttributeError):
            raise ValueError(
                "Could not verify access with GitHub. Check connectivity and retry."
            ) from None


def prepare(target, connection):
    github_host.prepare(target, coding=bool(connection.app))
    env = connection.runtime(target)
    plugins = [github_host.PLUGIN]
    if connection.app:
        plugins.append(github_host.WORK)
    for plugin in plugins:
        host.command(
            "ansi",
            "plugins",
            "doctor",
            plugin,
            "--json",
            env=env,
            cwd=Path(env.get("ANSI_LINEAR_WORKSPACE", target.workspace)),
            error=f"{plugin} check failed. Review docs/runtime.md.",
        )


def verify_app(app, workspace):
    app.validate(workspace)
    account, count = app.verify()
    require(
        INSTALLATION.fullmatch(account["login"] + "/*"), "Check the installed account."
    )
    return account, count


def reviewer(app, account, login):
    if account["type"] != "User":
        require(re.fullmatch(r"[a-zA-Z0-9-]+", login), "Enter your GitHub username.")
        account = api(app.token(), f"/users/{login}")
    require(
        account["type"] == "User" and type(account["id"]) is int and account["id"] > 0,
        "Choose a personal account for PR feedback.",
    )
    return account
