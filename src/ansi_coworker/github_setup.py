"""Optional GitHub integration for an existing guided installation."""

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout

from . import github_host, host, routing, ui, wizard
from .bridge.github_policy import INSTALLATION, REPOSITORY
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
    data = wizard.existing(target.github.read_text())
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


def interview(existing, config):
    default = f" [{existing.repo}]" if existing else ""
    repo = input(ui.prompt(f"GitHub repository (owner/name){default} > ")).strip()
    if not repo and existing:
        repo = existing.repo
    require(
        REPOSITORY.fullmatch(repo),
        "Use owner/repository, without a URL or .git suffix.",
    )
    ui.heading("Authorize read access")
    ui.value(
        "Create a fine-grained personal access token",
        "https://github.com/settings/personal-access-tokens/new",
    )
    ui.note(f"Select the owner of {repo} and only this repository.")
    ui.note(
        "Give Contents, Issues and Pull requests read-only access. Keep the token out of Linear."
    )
    same = existing and existing.repo.casefold() == repo.casefold()
    if same and wizard.confirm("Reuse your saved read token?"):
        token = existing.token
    else:
        token = wizard.hidden(ui.prompt("GitHub read token (hidden) > ")).strip()
    require(
        re.fullmatch(r"github_pat_[A-Za-z0-9_]+", token),
        "Use a fine-grained personal access token from GitHub.",
    )
    require(
        token not in (config.signing, config.secret),
        "Use separate GitHub and Linear credentials.",
    )
    login, repo = asyncio.run(verify_account(repo, token))
    ui.ok(f"Verified @{login} can read {repo}")
    return Connection(repo, token, feedback(existing if same else None, config, token))


def feedback(existing, config, token=""):
    ui.heading("PR comments and reviews")
    ui.note(
        "On PRs linked in Linear, your comments, inline comments and submitted reviews can wake ansi."
    )
    if not token:
        ui.note(
            "On drafts ansi opened, the connected reviewer can request changes directly on GitHub. "
            "The agent can push a follow-up commit to the same branch and report back in Linear. Pushes can trigger CI."
        )
    signing = ""
    if wizard.confirm("Enable a signed GitHub webhook for these events?"):
        ui.note(
            "Use the same new random secret in GitHub and here. Keep it separate from the Linear secret."
        )
        if (
            existing
            and existing.signing
            and wizard.confirm("Reuse the saved webhook secret?")
        ):
            signing = existing.signing
        else:
            signing = wizard.hidden(
                ui.prompt("GitHub webhook secret (hidden) > ")
            ).strip()
        require(
            signing.isprintable()
            and len(signing) >= 20
            and signing not in (token, config.secret, config.signing),
            "Use a distinct GitHub webhook secret of at least 20 characters.",
        )
    return signing


def connect_app(target, existing, config):
    ui.heading("Install a GitHub App")
    ui.value("Create a private app", "https://github.com/settings/apps/new")
    ui.note("Use your GitHub profile as the homepage. No OAuth callback is needed.")
    ui.note(
        "Give Contents and Pull requests read and write access, and Issues read access."
    )
    ui.value(
        "Optional webhook URL",
        config.redirect.removesuffix(wizard.CALLBACK) + "/webhooks/github",
    )
    ui.note(
        "For feedback, set a new random secret and subscribe to Issue comment, Pull request review comment and Pull request review. Otherwise disable the webhook."
    )
    ui.note(
        "Generate a private key and keep it outside the checkout. Run chmod 600 /path/to/your-app.pem."
    )
    ui.note(
        "Use Install App to choose all or selected repositories. The installation settings URL ends in the installation ID."
    )
    if (
        existing
        and existing.app
        and wizard.confirm("Reuse the saved App, installation and private key path?")
    ):
        app = existing.app
    else:
        app_id = input(ui.prompt("App ID (numeric, on General) > ")).strip()
        installation = input(
            ui.prompt("Installation ID (last number in the installation URL) > ")
        ).strip()
        key = Path(input(ui.prompt("Path to the .pem file > ")).strip()).expanduser()
        app = App(app_id, installation, str(key))
    try:
        app.validate(target.workspace)
        account, count = app.verify()
        repo = account["login"] + "/*"
        require(INSTALLATION.fullmatch(repo), "Check the installed account.")
        ui.ok(
            f"Verified GitHub App on @{account['login']} · {count} accessible "
            + ("repository" if count == 1 else "repositories")
        )
        same = existing and existing.app == app
        signing = feedback(existing if same else None, config)
        reviewer = ""
        if signing:
            if account["type"] != "User":
                login = input(
                    ui.prompt("GitHub username whose reviews wake ansi > ")
                ).strip()
                require(
                    re.fullmatch(r"[a-zA-Z0-9-]+", login), "Enter your GitHub username."
                )
                account = api(app.token(), f"/users/{login}")
            require(
                account["type"] == "User"
                and type(account["id"]) is int
                and account["id"] > 0,
                "Choose a personal account for PR feedback.",
            )
            reviewer = str(account["id"])
            ui.ok(f"Following feedback from @{account['login']}")
        return Connection(repo, "", signing, app, reviewer)
    except GitHubError as error:
        raise ValueError(str(error)) from None


def apply(services, connection):
    """Restart only the two services that use GitHub. Preserve the tunnel URL."""
    target = services.target
    original = target.github.read_text() if target.github.exists() else None
    previous = load(target)
    roles = ["runtime"]
    if any(c and (c.signing or c.app) for c in (previous, connection)):
        roles.insert(0, "receiver")
    running = [role for role in roles if services.running(role)]
    try:
        for role in running:
            services.stop(role)
        if connection:
            wizard.save(target.github, wizard.render("", connection.values()))
        else:
            target.github.unlink()
        for role in running:
            getattr(services, role)()
    except BaseException:
        services.rollback()
        if original is None:
            target.github.unlink(missing_ok=True)
        else:
            wizard.save(target.github, original)
        for role in running:
            getattr(services, role)()
        raise


def instructions(connection, redirect):
    ui.heading("Try it in Linear")
    ui.note("Start a new comment and choose @ansi from the mention menu.")
    if connection.app:
        ui.value("Ask", "Which repositories can you work on?")
        ui.value("Request a draft", "Open a PR in owner/repo to fix the failing test.")
        ui.note(
            "Replace owner/repo and describe the task. You can also reply /pr owner/repo followed by your instructions."
        )
        if connection.signing:
            ui.value(
                "GitHub App webhook",
                redirect.removesuffix(wizard.CALLBACK) + "/webhooks/github",
            )
            ui.note(
                "New drafts are watched automatically. Leave a comment on the draft asking for a change. Check the same PR for a commit and Linear for the test results."
            )
            ui.note(
                "For updates on another PR, reply watch PR owner/repo#42 in its Linear thread. Use unwatch PR owner/repo#42 to stop."
            )
        return
    ui.value(
        "Ask about the connected repository",
        f"Read the README in {connection.repo}. What does it do? Link to the file.",
    )
    if connection.signing:
        ui.heading("Add the webhook in GitHub")
        ui.value(
            "Repository settings",
            f"https://github.com/{connection.repo}/settings/hooks/new",
        )
        ui.value(
            "Payload URL", redirect.removesuffix(wizard.CALLBACK) + "/webhooks/github"
        )
        ui.note(
            "Use application/json, your GitHub webhook secret and SSL verification."
        )
        ui.note(
            "Select Issue comments, Pull request review comments and Pull request reviews. Check for a successful ping."
        )
        ui.note(
            "After ansi answers, reply in that Linear thread with watch PR #42, using your PR number."
        )


def setup(target):
    from . import managed

    services = managed.Services(target)
    ui.section("Connect GitHub")
    require(
        target.receiver.exists(), "Run ./ansi-coworker setup to connect Linear first."
    )
    with managed.database(target) as db:
        require(
            managed.authorized(db), "Connect Linear with ./ansi-coworker setup first."
        )
    values, config = managed.settings(target)
    check_receiver(values)
    existing = load(target)
    if existing:
        ui.rows(
            [
                ("Repository", existing.repo),
                ("PR events", "On" if existing.signing else "Off"),
            ]
        )
        ui.choice(1, "Change access, credentials or PR events")
        ui.choice(2, "Disconnect GitHub")
        choice = input(ui.prompt("Number, or Enter to keep these settings > ")).strip()
        if not choice:
            if existing.signing and services.running("receiver"):
                routing.check_github(config.redirect, existing.signing)
            instructions(existing, config.redirect)
            return
        if choice == "2":
            if wizard.confirm(
                "Remove saved GitHub credentials and restart active services?"
            ):
                apply(services, None)
                ui.ok(
                    "Disconnected GitHub. Uninstall the App or revoke the token and webhook on GitHub."
                )
            return
        require(choice == "1", "Choose 1 or 2.")
    ui.note(
        "The agent can read code, issues and PRs. Your model and readers of the Linear thread may see repository content."
    )
    ui.choice(
        1, "GitHub App · clone, edit and open draft PRs in installed repositories"
    )
    ui.choice(2, "Read-only access to one repository with a personal token")
    choice = input(ui.prompt("Number [1] > ")).strip() or "1"
    require(choice in ("1", "2"), "Choose 1 or 2.")
    if choice == "1":
        connection = connect_app(target, existing, config)
        ui.note(
            "Allowed Linear users can request branches and draft PRs. Pushes can trigger CI. Coworker uses the bundled coding workspace and keeps your original workspace on disk."
        )
    else:
        connection = interview(
            existing if existing and not existing.app else None, config
        )
    ui.heading("Review GitHub access")
    permissions = "Read only"
    if connection.app:
        permissions = (
            "Clone, open and revise drafts"
            if connection.signing
            else "Clone and open drafts"
        )
    ui.rows(
        [
            (
                "Repository access",
                connection.repo
                + (" (installed repositories)" if connection.app else ""),
            ),
            ("Permissions", permissions),
            ("PR events", "Your comments and reviews" if connection.signing else "Off"),
            ("Private settings", str(target.github)),
        ]
    )
    ui.note(
        "This restarts active Coworker services and keeps the tunnel running. Finish pending turns first."
    )
    if not wizard.confirm("Apply GitHub settings?"):
        ui.note("Cancelled. Existing settings are unchanged.")
        return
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
    apply(services, connection)
    ui.ok("GitHub settings saved")
    if not services.running("runtime"):
        ui.note("Run ./ansi-coworker setup to start the agent.")
    if connection.signing and services.running("receiver"):
        routing.check_github(config.redirect, connection.signing)
    instructions(connection, config.redirect)
