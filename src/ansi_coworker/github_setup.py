"""Optional GitHub integration for an existing guided installation."""

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout

from . import github_host, host, manifest, routing, ui, wizard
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
    repo = ui.ask(
        "GitHub repository (owner/name)", default=existing.repo if existing else ""
    )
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
            "Use the same random secret in GitHub and here. It must be at least 20 characters and separate from your Linear credentials."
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


def app_webhook(config):
    ui.value(
        "Webhook URL",
        config.redirect.removesuffix(wizard.CALLBACK) + "/webhooks/github",
    )
    ui.note(
        "Keep SSL verification on. For a new webhook, set a random secret of at least 20 characters. You’ll paste it here later."
    )
    ui.note(
        "Subscribe to Issue comment, Pull request review comment and Pull request review."
    )


def read_app(config):
    ui.heading("1  Create or edit a GitHub App")
    ui.value("Create a private app", "https://github.com/settings/apps/new")
    ui.note(
        "Pick a unique name, use your GitHub profile as the homepage and leave the OAuth callback blank."
    )
    ui.heading("Repository permissions")
    ui.rows(
        [
            ("Contents", "Read and write"),
            ("Pull requests", "Read and write"),
            ("Issues", "Read-only"),
        ]
    )
    ui.heading("2  PR feedback · optional")
    ui.note(
        "Enable the webhook to request changes from a PR. Otherwise turn it off and continue to step 3."
    )
    app_webhook(config)
    ui.heading("3  Save and install")
    ui.note(
        "Save the app. Under General, generate a private key and keep the .pem file outside this checkout and the agent workspace."
    )
    ui.value(
        "Restrict the key in another terminal, using your file’s path",
        "chmod 600 /path/to/your-app.pem",
    )
    ui.note(
        "Choose Install App, select your account and grant access to all or selected repositories. You can change this in GitHub later."
    )
    ui.heading("4  Connect this installation")
    ui.note(
        "Find the numeric App ID under General. Open the installed app’s settings for the installation ID, e.g. 12345 in /settings/installations/12345."
    )
    app_id = ui.ask("App ID (numeric, on General)")
    installation = ui.ask("Installation ID (last number in the installation URL)")
    ui.note("Enter only the file path. Keep the key file in place for future restarts.")
    key = Path(ui.ask("Path to the .pem file")).expanduser()
    return App(app_id, installation, str(key))


def connect_app(target, existing, config, *, register=False):
    signing = None
    if register:
        try:
            app, signing = manifest.create(target, config)
        except GitHubError as error:
            raise ValueError(str(error)) from None
    elif (
        existing
        and existing.app
        and wizard.confirm("Reuse the saved App, installation and private key path?")
    ):
        ui.heading("Check the webhook on your existing app")
        ui.note(
            "To enable PR feedback, check this URL and the selected events in GitHub."
        )
        app_webhook(config)
        app = existing.app
    else:
        app = read_app(config)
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
        if signing is None:
            signing = feedback(existing if same else None, config)
        reviewer = ""
        if signing:
            if account["type"] != "User":
                ui.note(
                    "For an organization, choose one person whose comments and reviews can trigger follow-up work."
                )
                login = ui.ask("GitHub username whose reviews wake ansi")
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
    previous = load(target)
    roles = ["runtime"]
    if any(c and (c.signing or c.app) for c in (previous, connection)):
        roles.insert(0, "receiver")
    services.replace(
        target.github,
        wizard.render("", connection.values()) if connection else None,
        roles,
    )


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
        choice = ui.ask(
            "Number, or Enter to keep these settings", choices=["", "1", "2"]
        )
        if not choice:
            if existing.signing and services.running("receiver"):
                routing.check_github(config.redirect, existing.signing, target=target)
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
    ui.note(
        "The agent can read code, issues and PRs. Your model and readers of the Linear thread may see repository content."
    )
    ui.heading("Choose GitHub access")
    choice = ui.menu(
        "Number",
        [
            (
                "Register a GitHub App in your browser",
                "Clone, edit and open draft PRs in installed repositories",
                "Choose the App for coding. You decide which repositories it can access. Enable PR feedback to have ansi revise drafts from your comments.",
            ),
            (
                "Personal token",
                "Read-only access to one repository",
                "Choose a fine-grained personal token to ask questions about one repository. This grants no permission to push changes.",
            ),
            (
                "Use an existing GitHub App",
                "Reuse a saved installation or supply your own key",
                "Choose this for an existing App or if you cannot open a browser on the setup host.",
            ),
        ],
        default="3" if existing and existing.app else "1",
    )
    if choice in ("1", "3"):
        connection = connect_app(target, existing, config, register=choice == "1")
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
        "The first build needs Git and Rust 1.91 or later and can take several minutes."
    )
    ui.note(
        "This restarts active Coworker services and keeps the tunnel running. Finish pending turns first."
    )
    if not wizard.confirm("Apply GitHub settings?"):
        ui.note("Cancelled. Existing settings are unchanged.")
        if choice == "1":
            ui.note(
                "Your new GitHub App is registered. Repeat setup --github to finish connecting it."
            )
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
    if choice == "1":
        manifest.pending(target).unlink(missing_ok=True)
    ui.ok("GitHub settings saved")
    if not services.running("runtime"):
        ui.note("Run ./ansi-coworker setup to start the agent.")
    if connection.signing and services.running("receiver"):
        routing.check_github(config.redirect, connection.signing, target=target)
    instructions(connection, config.redirect)
