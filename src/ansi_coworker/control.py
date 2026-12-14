"""Inspect local state, plan relevant actions and verify connections independently."""

import asyncio
import sqlite3
from dataclasses import dataclass
from types import SimpleNamespace

from . import (
    directory,
    github_setup,
    guided,
    host,
    managed,
    manifest,
    prerequisites,
    routing,
    ui,
    wizard,
)
from .bridge import health, linear
from .github_app import GitHubError, api
from .host import require


@dataclass(frozen=True, repr=False)
class Inspection:
    checks: tuple
    config: linear.Config
    github: github_setup.Connection | None
    authorized: bool
    receiver: bool
    runtime: bool
    expired: bool
    ready: bool
    feedback: str
    stale: bool

    def plan(self):
        """Show recovery first and omit actions whose dependencies are absent."""
        tasks = {}
        if self.expired:
            tasks["repair"] = "Renew the tunnel and update callback URLs"
        elif not self.authorized:
            tasks["repair"] = "Authorize Linear"
        elif not self.ready:
            tasks["repair"] = "Repair host or service configuration"
        elif self.stale:
            tasks["reload"] = "Reload saved settings and keep the tunnel"
        elif not (self.receiver and self.runtime):
            tasks["start"] = "Start the agent"
        if (
            self.receiver
            and not self.stale
            and not self.expired
            and self.github
            and self.github.signing
        ):
            tasks["feedback"] = "Verify PR feedback"
        if (
            self.authorized
            and self.ready
            and self.receiver
            and self.runtime
            and not self.expired
            and not self.stale
        ):
            tasks["test"] = "Test a conversation in Linear"
        if self.authorized:
            tasks["people"] = "Change who can use ansi"
            tasks["github"] = "Manage GitHub" if self.github else "Connect GitHub"
        tasks["verify"] = "Check all connections"
        tasks["settings"] = "Edit a Linear setting"
        if self.receiver or self.runtime:
            tasks["stop"] = "Stop the agent"
        else:
            tasks.setdefault("repair", "Reconnect or change the public endpoint")
        return tasks


def inspect(target, *, checks=None):
    """No provider calls, model requests, edits or service launches."""
    services = managed.Services(target)
    if checks is None:
        checks = tuple(target.checks())
    _, config = managed.settings(target)
    github = github_setup.load(target)
    authorized = False
    if (target.state / "bridge.sqlite").exists():
        with managed.database(target) as db:
            authorized = managed.authorized(db)
    installed = all(path.exists() for _, path, _ in target.resources())
    receiver = services.running("receiver")
    runtime = services.running("runtime")
    ready = installed and all(ok for _, ok, _ in checks)
    return Inspection(
        checks,
        config,
        github,
        authorized,
        receiver,
        runtime,
        routing.expired(services, config.redirect),
        ready,
        routing.last_check(target, config.redirect, github.signing)
        if github and github.signing
        else "Off",
        receiver and not services.settings_current(),
    )


def display(target, current):
    config = current.config
    labels = directory.names(target)

    def name(uid):
        return labels.get(uid, "…" + uid[-6:])

    ui.section("Your installation")
    ui.report(current.checks)
    origin = config.redirect.removesuffix(wizard.CALLBACK)
    if current.expired:
        ui.warn("The temporary tunnel expired. Renew it before starting the agent.")
    if not current.authorized:
        ui.warn("Linear needs authorization.")
    if not current.ready:
        ui.warn("Host setup is incomplete. Run the repair step.")
    if current.stale:
        ui.warn(
            "The running receiver still uses older settings. Reload to apply changes."
        )
    ui.rows(
        [
            (
                "Services",
                f"Receiver {'running' if current.receiver else 'stopped'} · Runtime {'running' if current.runtime else 'stopped'}",
            ),
            ("HTTPS", origin),
            ("Linear team", name(config.team)),
            ("Allowed people", ", ".join(name(uid) for uid in sorted(config.actors))),
            ("GitHub", current.github.repo if current.github else "Off"),
            ("PR feedback", current.feedback),
        ]
    )
    if manifest.pending(target).exists():
        ui.note("GitHub registration is saved. Choose GitHub and resume registration.")


def verify_feedback(target, current, *, repair=False):
    gh = current.github
    require(
        gh and gh.signing and current.receiver and not current.expired,
        "Enable GitHub feedback and start the receiver first.",
    )
    redirect = current.config.redirect
    if gh.app:
        expected = redirect.removesuffix(wizard.CALLBACK) + "/webhooks/github"
        auth = gh.app.jwt()
        hook = api(auth, "/app/hook/config")
        require(isinstance(hook, dict), "Check the GitHub App webhook settings.")
        if hook.get("url") != expected:
            ui.value("Expected GitHub App webhook", expected)
            require(
                repair
                and wizard.confirm(
                    "Update the GitHub App webhook URL to this address?"
                ),
                "Update the GitHub App webhook URL.",
            )
            result = api(auth, "/app/hook/config", {"url": expected}, method="PATCH")
            require(
                isinstance(result, dict) and result.get("url") == expected,
                "GitHub did not confirm the new webhook address.",
            )
        app = api(auth, "/app")
        require(
            isinstance(app, dict)
            and isinstance(app.get("events"), list)
            and set(manifest.EVENTS).issubset(app["events"]),
            "Enable issue comments, PR review comments and PR reviews on the GitHub App.",
        )
    require(
        routing.check_github(redirect, gh.signing, target=target),
        "Check your public GitHub webhook route.",
    )


def verify(target, current, *, probe_model=False):
    """A failed connection should not hide failures in other integrations."""

    def local():
        require(not current.stale, "Reload the saved receiver settings in setup.")
        with managed.database(target) as db:
            result = asyncio.run(health.snapshot(db, target.state))
        require(not result["alerts"], ", ".join(result["alerts"]))

    def github():
        gh = current.github
        if gh.app:
            gh.app.validate(target.workspace)
            owner, count = gh.app.verify()
            require(owner["login"] + "/*" == gh.repo, "The GitHub App owner changed.")
            return f"{gh.repo} · {count} repositories"
        asyncio.run(github_setup.verify_account(gh.repo, gh.token))
        return gh.repo

    def routes():
        require(
            current.receiver and not current.expired,
            "Start the receiver or renew the tunnel.",
        )
        routing.verify(target, current.config.redirect, active=True)

    def verify_linear():
        require(current.authorized, "Authorize Linear first.")
        asyncio.run(directory.installed(target, current.config))

    checks = [
        ("Receiver and listener", local),
        ("HTTPS", routes),
        ("Linear grant", verify_linear),
    ]
    if probe_model:
        checks.insert(0, ("Live model", lambda: host.model(True, target.ansi)))
    if current.github:
        checks.append(("GitHub", github))
        if current.github.signing:
            checks.append(("PR feedback", lambda: verify_feedback(target, current)))
    passed = ui.report(current.checks)
    for name, check in checks:
        try:
            detail = check()
        except (ValueError, OSError, GitHubError) as exc:
            ui.warn(f"{name} — {exc}")
            passed = False
        except (sqlite3.Error, TypeError, KeyError, AttributeError):
            ui.warn(f"{name} — Unexpected response. Check the connection.")
            passed = False
        else:
            ui.ok(f"{name} · {detail}" if detail else name)
    return passed


def apply(target, current, action):
    services = managed.Services(target)
    if action == "test":
        guided.conversation(target)
    elif action == "verify":
        verify(target, current)
    elif action == "feedback":
        verify_feedback(target, current, repair=True)
    elif action == "github":
        github_setup.setup(target)
    elif action == "people":
        directory.permissions(services, current.config)
    elif action == "reload":
        if wizard.confirm("Restart active services with the saved settings?"):
            services.replace(
                target.receiver, target.receiver.read_text(), ["receiver", "runtime"]
            )
    elif action == "settings":
        wizard.configure(target, SimpleNamespace(command="configure", only=None), None)
    elif action == "stop":
        if wizard.confirm("Stop the runtime, receiver and any temporary tunnel?"):
            managed.stop_all(services)
    elif action == "start":
        if wizard.confirm("Start background services? This can use model credits."):
            try:
                guided.connect(services, current.config)
            except BaseException:
                services.rollback()
                raise
    elif action == "repair":
        if current.expired and (current.receiver or current.runtime):
            if not wizard.confirm("Stop active services to replace the expired route?"):
                return
            managed.stop_all(services)
        prerequisites.prepare_tools(target)
        require(target.check(model=False), "Fix the host checks above, then retry.")
        guided.setup(target, SimpleNamespace(command="setup"))
    else:
        raise ValueError("Choose an action from this installation.")


def dashboard(target):
    while True:
        current = inspect(target)
        display(target, current)
        tasks = current.plan()
        ui.heading("What would you like to do?")
        actions = {str(n): key for n, key in enumerate(tasks, 1)}
        for number, action in actions.items():
            ui.choice(number, tasks[action])
        selected = ui.ask("Number, or Enter to exit", choices=["", *actions])
        if not selected:
            return
        try:
            apply(target, current, actions[selected])
        except (ValueError, GitHubError) as exc:
            ui.warn(str(exc))
        if target.draft.exists():
            return
