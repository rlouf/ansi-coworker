"""Optional GitHub integration for an existing guided installation."""

import asyncio
import re
from pathlib import Path

from . import github_connection, manifest, routing, settings, ui
from .bootstrap import COMMAND
from .bridge.github_policy import REPOSITORY
from .github_app import App, GitHubError
from .github_connection import Connection, check_receiver
from .host import require


def interview(existing, config):
    while True:
        repo = ui.ask(
            "GitHub repository (owner/name)", default=existing.repo if existing else ""
        )
        repo = repo.removeprefix("https://github.com/").rstrip("/").removesuffix(".git")
        if REPOSITORY.fullmatch(repo):
            break
        ui.warn("Use owner/repository or its GitHub URL.")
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
    if same and ui.confirm("Reuse your saved read token?"):
        token = existing.token
    else:
        token = ui.hidden("GitHub read token (hidden)").strip()
    require(
        re.fullmatch(r"github_pat_[A-Za-z0-9_]+", token),
        "Use a fine-grained personal access token from GitHub.",
    )
    github_connection.distinct_credentials(config, token=token)
    login, repo = asyncio.run(github_connection.verify_account(repo, token))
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
    if ui.confirm("Enable a signed GitHub webhook for these events?"):
        ui.note(
            "Use the same random secret in GitHub and here. It must be at least 20 characters and separate from your Linear credentials."
        )
        if (
            existing
            and existing.signing
            and ui.confirm("Reuse the saved webhook secret?")
        ):
            signing = existing.signing
        else:
            signing = ui.hidden("GitHub webhook secret (hidden)").strip()
        require(
            signing.isprintable() and len(signing) >= 20,
            "Use a distinct GitHub webhook secret of at least 20 characters.",
        )
        github_connection.distinct_credentials(config, token=token, signing=signing)
    return signing


def app_webhook(config):
    ui.value(
        "Webhook URL",
        config.redirect.removesuffix(settings.CALLBACK) + "/webhooks/github",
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
        "Save the app. Under General, generate a private key and keep the .pem file outside the program directory and the agent workspace."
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


def registration_link(url, port):
    # Only the client knows the SSH alias, which may include a jump host.
    ui.space()
    ui.value(
        "Using SSH? Paste this in a second terminal on your local computer",
        "(printf 'SSH alias or user@host > ' && IFS= read -r dest && "
        f'ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:{port}:127.0.0.1:{port} -- "$dest")',
    )
    ui.note(
        "Keep that terminal open until the installation page loads, then press Ctrl+C there."
    )
    ui.space()
    ui.note("Open this private link and approve the app on GitHub within ten minutes.")
    ui.private_link(url)


def register_app(target, config):
    origin = config.redirect.removesuffix(settings.CALLBACK)
    reg = manifest.resume(target, config)
    if reg:
        ui.ok(f"Resuming GitHub App {reg.slug}")
        label = "Open this link to install the app and choose repositories"
    else:
        ui.heading("Register a private GitHub App")
        ui.note(
            "GitHub will create an App and generate a private key. Setup saves the key and any signing secret privately on this host so you can resume."
        )
        ui.rows(
            [
                ("Contents", "Read and write"),
                ("Pull requests", "Read and write"),
                ("Issues", "Read only"),
            ]
        )
        organization = ui.ask("Organization login, or Enter for your personal account")
        require(
            not organization or re.fullmatch("[a-zA-Z0-9-]{1,39}", organization),
            "Use the organization login without a URL.",
        )
        ui.note(
            "PR feedback lets one trusted reviewer wake ansi on linked drafts and request follow-up commits. Pushes can trigger CI."
        )
        feedback = (
            ui.ask("PR feedback (1 on, 2 off)", choices=["1", "2"], default="1") == "1"
        )
        hook = origin + "/webhooks/github" if feedback else ""
        if hook:
            ui.value("GitHub will send signed events here", hook)
        require(
            ui.confirm("Register this App in your browser and save its key here?"),
            "Registration cancelled.",
        )
        reg = asyncio.run(
            manifest.register(target, config, organization, hook, registration_link)
        )
        ui.ok("App registered. Continue in your browser to choose repositories.")
        label = "If the installation page didn’t open, use this link"
    if reg.hook and reg.hook != origin + "/webhooks/github":
        ui.value(
            "Update the GitHub App webhook before continuing",
            origin + "/webhooks/github",
        )
    ui.value(label, reg.install_url)
    while True:
        ui.ask("Press Enter after installation")
        if app := manifest.installation(target, reg):
            return app, reg.signing
        require(
            ui.confirm("No installation found. Check again?"),
            f"Registration saved. Resume with {COMMAND} setup --github.",
        )


def connect_app(target, existing, config, *, register=False):
    signing = None
    if register:
        try:
            app, signing = register_app(target, config)
        except GitHubError as error:
            raise ValueError(str(error)) from None
    elif (
        existing
        and existing.app
        and ui.confirm("Reuse the saved App, installation and private key path?")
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
        account, count = github_connection.verify_app(app, target.workspace)
        repo = account["login"] + "/*"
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
            else:
                login = None
            account = github_connection.reviewer(app, account, login)
            reviewer = str(account["id"])
            ui.ok(f"Following feedback from @{account['login']}")
        return Connection(repo, "", signing, app, reviewer)
    except GitHubError as error:
        raise ValueError(str(error)) from None


def instructions(connection, redirect, *, verified=False):
    if connection.signing and not verified:
        ui.warn(
            f"PR feedback pending. Verify PR feedback in {COMMAND} setup before testing comments."
        )
    ui.heading("Try it in Linear")
    ui.note("Start a new comment and choose @ansi from the mention menu.")
    if connection.app:
        ui.value("Ask", "Which repositories can you work on?")
        ui.value("Request a draft", "Open a PR in owner/repo to fix the failing test.")
        ui.note(
            "Replace owner/repo and describe the task. You can also reply /pr owner/repo followed by your instructions."
        )
        if connection.signing and verified:
            ui.value(
                "GitHub App webhook",
                redirect.removesuffix(settings.CALLBACK) + "/webhooks/github",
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
            "Payload URL", redirect.removesuffix(settings.CALLBACK) + "/webhooks/github"
        )
        ui.note(
            "Use application/json, your GitHub webhook secret and SSL verification."
        )
        ui.note(
            "Select Issue comments, Pull request review comments and Pull request reviews. Check for a successful ping."
        )
        ui.note(
            "After verifying the signed route and getting a reply, use watch PR #42 in that thread with your PR number."
        )


def check_feedback(current):
    while not signed_route(current):
        if not routing.socket_path(current.target, current.config.redirect):
            ui.note(
                "Using the Caddy template? Enable both GitHub blocks and reload Caddy."
            )
        if not ui.confirm("Retry the signed GitHub webhook check now?"):
            return False
    return True


def signed_route(current):
    from . import operations

    (result,) = operations.verify(current, only=[operations.Probe.SIGNATURE])
    target, redirect = current.target, current.config.redirect
    if result.ok:
        routing.record_check(target, redirect, current.github.signing)
        ui.ok("Signed GitHub webhook reached the receiver")
        return True
    routing.clear_check(target)
    ui.warn(result.detail)
    if routing.temporary(redirect):
        ui.note(
            f"For an older tunnel, run {COMMAND} stop and repeat setup. Update both Linear URLs and the GitHub webhook URL."
        )
    else:
        ui.note(
            "Check POST /webhooks/github in your HTTPS proxy, then retry setup --github."
        )
    return False


def setup(target):
    from . import operations

    ui.section("Connect GitHub")
    current = operations.inspect(target)
    require(
        current.config and current.authorized,
        f"Connect Linear with {COMMAND} setup first.",
    )
    check_receiver(current.values)
    config, existing = current.config, current.github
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
            verified = existing.signing and current.receiver and check_feedback(current)
            instructions(existing, config.redirect, verified=verified)
            return
        if choice == "2":
            change = operations.plan(current, operations.GitHub(None))
            if ui.confirm(
                "Remove saved GitHub credentials and restart active services?"
            ):
                operations.apply(change, approved=True)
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
                "Resume GitHub App installation"
                if current.registration
                else "Register a GitHub App in your browser",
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
    change = operations.plan(
        current, operations.GitHub(connection, registered=choice == "1")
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
    if change.create:
        ui.note(
            "Setup downloads GitHub MCP Server 2.3.0 and checks both MCP hooks with the prebuilt ansi release."
        )
    if change.restart:
        ui.value("Restart after active turns finish", ", ".join(change.restart))
        ui.note(
            "This keeps the tunnel running. Finish any pending turns before applying."
        )
    if not ui.confirm("Apply GitHub settings?"):
        ui.note("Cancelled. Existing settings are unchanged.")
        if choice == "1":
            ui.note(
                "Your new GitHub App is registered. Repeat setup --github to finish connecting it."
            )
        return
    operations.apply(change, approved=True)
    ui.ok("GitHub settings saved")
    if not current.runtime:
        ui.note(f"Run {COMMAND} setup to start the agent.")
    verified = (
        connection.signing
        and current.receiver
        and check_feedback(operations.inspect(target))
    )
    instructions(connection, config.redirect, verified=verified)
