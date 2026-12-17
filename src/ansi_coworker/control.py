"""Route setup and service commands and present installation status."""

import sys
import time
from contextlib import nullcontext

from . import (
    bootstrap,
    funnel,
    github_connection,
    github_setup,
    guided,
    managed,
    operations,
    prerequisites,
    routing,
    settings,
    systemd,
    ui,
    wizard,
)
from .bootstrap import COMMAND
from .bridge import journal
from .github_app import GitHubError
from .host import require
from .install import Installation
from .operations import Action, Probe


def run(
    command,
    *,
    config=None,
    apply=False,
    check=False,
    discard_draft=False,
    prepare_only=False,
    github=False,
    only=None,
):
    require(
        not apply or config is not None,
        "Use --apply together with --config FILE.",
    )
    config = settings.read_config(config) if config is not None else None
    bootstrap.tools()  # Reject unsupported hosts before prompting for credentials.
    installation = Installation(progress=ui.busy)
    if discard_draft:
        installation.paths()
        with settings.locked(installation):
            settings.discard(installation.draft)
        print("Discarded unfinished answers. Active settings are unchanged.")
        return
    interactive = config is None and not check and sys.stdin.isatty()
    guided_setup = interactive and command == "setup" and not prepare_only
    if guided_setup and github:
        ui.banner("GitHub")
        installation.paths()
        with settings.locked(installation):
            connect_github(installation)
        return
    edit_settings = interactive and command == "configure" and not only
    if (
        (guided_setup or edit_settings)
        and installation.receiver.exists()
        and not installation.draft.exists()
    ):
        installation.paths(confirm_profile=ui.confirm if guided_setup else None)
        with settings.locked(installation):
            snapshot = operations.inspect(installation)
            if guided_setup or snapshot.authorized:
                ui.banner("Setup" if guided_setup else "Settings")
                dashboard(snapshot)
                return
    if guided_setup:
        ui.banner(
            "Setup",
            "Have Linear admin access and a test issue ready. GitHub is optional.",
            f"Ctrl-C pauses setup. Run {COMMAND} setup again to resume.",
        )
        always_on = guided.startup(installation)
        ui.section("Host and model", 1)
        ui.note(
            "ansi runs tools in an isolated Linux microVM. Keep this computer awake to receive requests."
        )
        ui.note("Setup saves unfinished Linear answers privately on this computer.")
        ui.space()
        installation.paths(confirm_profile=ui.confirm)
        prerequisites.prepare_tools(installation)
    else:
        ui.banner("Setup" if command == "setup" else "Settings")
        ui.section("Check this host")
    snapshot = operations.inspect(installation, model=not guided_setup)
    if check and snapshot.config:
        display(snapshot)
        if snapshot.update_listener or not all(c.ok for c in snapshot.checks):
            raise SystemExit(1)
        return
    if not ui.report(snapshot.checks):
        if bootstrap.CHECKOUT:
            ui.note(
                "See docs/setup.md for fixes. Run make demo for the offline example."
            )
        else:
            ui.note(
                "See https://github.com/rlouf/ansi-coworker/blob/main/docs/setup.md for fixes."
            )
        raise SystemExit(1)
    if check:
        return
    require(
        config is not None or interactive,
        "Use a terminal or supply --config FILE for unattended setup.",
    )
    # A TOML preview leaves no lock or directories on a fresh machine.
    preview = config is not None and not apply
    with nullcontext() if preview else settings.locked(installation):
        if guided_setup:
            return guided.setup(installation, always_on=always_on)
        wizard.configure(
            installation,
            command=command,
            config=config,
            snapshot=snapshot,
            only=only,
            apply=apply,
        )


def display(current):
    config = current.config
    labels = dict(current.labels)

    def name(uid):
        return labels.get(uid, "…" + uid[-6:])

    ui.section("Your installation")
    ui.report(current.checks)
    if not config:
        ui.warn("Check the Linear settings before starting the agent.")
        return
    origin = config.redirect.removesuffix(settings.CALLBACK)
    if current.expired:
        ui.warn("The temporary tunnel expired. Renew it before starting the agent.")
    if not current.authorized:
        ui.warn("Linear needs authorization.")
    if current.rejected_session:
        ui.warn(current.rejected_session)
    if not current.ready:
        ui.warn("Host setup is incomplete. Run the repair step.")
    if current.stale:
        ui.warn(
            "The running receiver still uses older settings. Reload to apply changes."
        )
    if systemd.installed(current.target):
        ui.note("Always on · systemd starts the agent at boot.")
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
    if current.registration:
        ui.note("GitHub registration is saved. Choose GitHub and resume registration.")


def check(current, *, only=None, probe_model=False):
    results = operations.verify(current, only=only, probe_model=probe_model)
    if only or not current.storage.ok:
        return ui.report(results)
    return ui.report((*current.checks, *results))


def feedback(current):
    github_setup.signed_route(current, repair=True)
    if not current.github.app:
        return
    (result,) = operations.verify(current, only=[Probe.FEEDBACK])
    if result.repair:
        change = operations.plan(current, Action(result.repair))
        ui.value("Expected GitHub App webhook", change.webhook)
        if not ui.confirm("Update the GitHub App webhook URL to this address?"):
            return
        operations.apply(change, approved=True)
        (result,) = operations.verify(current, only=[Probe.FEEDBACK])
    ui.report([result])


def connect_github(target):
    # A previous release has its own boot bundle. Upgrade in place before
    # asking for GitHub credentials or resuming a saved App registration.
    upgrading = target.receiver.exists() and not target.boot.exists()
    if upgrading:
        prerequisites.prepare_tools(target)
    require(target.receiver.exists(), f"Connect Linear with {COMMAND} setup first.")
    target.binaries()
    if upgrading:
        current = operations.inspect(target, model=False)
        if current.config and current.authorized:
            change = operations.plan(current, operations.Linear("setup", {}))
            wizard.review(change)
            if not ui.confirm(f"Prepare the host for ansi {bootstrap.ANSI_VERSION}?"):
                return
            operations.apply(change, approved=True)
    github_setup.setup(target)


def change_startup(current):
    target = current.target
    if systemd.installed(target):
        if ui.confirm("Turn off Always on and stop both services?"):
            systemd.remove(target)
            ui.note(
                f"Login lingering is unchanged. Run {COMMAND} start to run on demand."
            )
        return
    require(
        current.ready and current.authorized and current.config,
        "Finish connecting Linear before enabling Always on.",
    )
    require(
        not routing.temporary(current.config.redirect),
        "Stop the Quick Tunnel and change the endpoint to Funnel or your own HTTPS hostname first.",
    )
    if not guided.startup(target):
        return
    systemd.check_kvm()
    prerequisites.service_model(current)
    guided.explain_startup()
    if not ui.confirm("Restart the agent with Always on? This can use model credits."):
        return
    services = managed.Services(target)
    try:
        for role in current.running:
            services.stop(role)
        with systemd.install(target, current.config.redirect):
            guided.connect(services, current.config)
    except BaseException:
        services.rollback()
        for role in current.running:
            getattr(services, role)()
        raise
    ui.ok("Always on enabled. Your agent starts at boot.")


def perform(current, action):
    target = current.target
    services = managed.Services(target)
    if action == "startup":
        change_startup(current)
    elif action == "test":
        guided.test_reply(target)
    elif action == "verify":
        check(current)
    elif action == "feedback":
        feedback(current)
    elif action == "github":
        connect_github(target)
    elif action == "people":
        wizard.permissions(current)
    elif action == "settings":
        wizard.configure(target, command="configure")
    elif action in ("stop", "reload"):
        change = operations.plan(current, Action(action))
        prompt = (
            "Restart active services with the saved settings?"
            if action == "reload"
            else "Stop the runtime, receiver and any temporary tunnel?"
        )
        if ui.confirm(prompt):
            operations.apply(change, approved=True)
    elif action == "start":
        if ui.confirm("Start background services? This can use model credits."):
            try:
                guided.connect(services, current.config)
            except BaseException:
                services.rollback()
                raise
    elif action in ("renew", "authorize", "repair", "endpoint"):
        if current.expired and current.running:
            change = operations.plan(current, Action.STOP)
            if not ui.confirm("Stop active services to replace the expired route?"):
                return
            operations.apply(change, approved=True)
        prerequisites.prepare_tools(target)
        require(
            ui.report(operations.inspect(target, model=False).checks),
            "Fix the host checks above, then retry.",
        )
        guided.setup(target)
    else:
        raise ValueError("Choose an action from this installation.")


LABELS = {
    "startup": "Startup · change when the agent runs",
    "renew": "Renew the tunnel and update callback URLs",
    "authorize": "Authorize Linear",
    "repair": "Repair host or service configuration",
    "reload": "Reload saved settings and keep the tunnel",
    "start": "Start the agent",
    "feedback": "Verify PR feedback",
    "test": "Test a conversation in Linear",
    "people": "Change who can use ansi",
    "verify": "Check all connections",
    "settings": "Edit a Linear setting",
    "stop": "Stop the agent",
    "endpoint": "Reconnect or change the public endpoint",
}


def dashboard(current):
    target = current.target
    while True:
        display(current)
        if current.authorized and current.receiver and current.runtime:
            ui.note(
                "Connection checks cover team access. Test a conversation to verify replies."
            )
        labels = dict(
            LABELS, github="Manage GitHub" if current.github else "Connect GitHub"
        )
        ui.heading("What would you like to do?")
        actions = {str(n): key for n, key in enumerate(current.options(), 1)}
        if systemd.installed(target) or (current.authorized and systemd.available()):
            actions[str(len(actions) + 1)] = "startup"
        for number, action in actions.items():
            ui.choice(number, labels[action])
        selected = ui.ask("Number, or Enter to exit", choices=["", *actions])
        if not selected:
            return
        try:
            perform(current, actions[selected])
        except (ValueError, GitHubError) as exc:
            ui.warn(str(exc))
        if target.draft.exists():
            return
        current = operations.inspect(target)


def status(target):
    info = managed.status(target)
    rows = []
    if systemd.installed(target):
        rows.append(("Startup", "Always on · systemd"))
    if connection := github_connection.load(target):
        events = "PR feedback off"
        if connection.signing:
            _, config = managed.settings(target)
            events = "PR feedback · " + routing.last_check(
                target, config.redirect, connection.signing
            )
        access = "clone and open drafts" if connection.app else "read only"
        rows.append(("GitHub", f"{connection.repo} ({access}, {events})"))
    if info["funnel"]:
        rows.append(("Tailscale Funnel", info["funnel"]))
    rows.extend(
        (role, "running" if running else "stopped")
        for role, running in info["processes"].items()
    )
    rows.extend(
        [("Linear access", info["access"]), ("Listener", info["listener"]["status"])]
    )
    for label, stamp in (
        ("Last request", info["last_request"]),
        ("Last reply", info["last_reply"]),
    ):
        rows.append(
            (
                label,
                time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(stamp))
                if stamp
                else "none yet",
            )
        )
    ui.rows(rows)
    if info["rejected_session"]:
        ui.warn(info["rejected_session"])
    if info["alerts"]:
        ui.warn(", ".join(info["alerts"]))
    if info["expired"] or info["alerts"]:
        if {"journal_mismatch", "cursor_mismatch"} & set(info["alerts"]):
            ui.warn(journal.RESTORE)
        elif {"delivery_stalled", "turn_stalled"} & set(info["alerts"]):
            ui.warn(
                "Work is overdue. Inspect the queue before retrying. See docs/linear.md#check-a-quiet-thread."
            )
        else:
            ui.warn(
                routing.RENEW
                if info["expired"]
                else f"Run {COMMAND} setup to reconnect."
            )
        raise SystemExit(1)


def service(command, target):
    target.paths(stopping=command in ("stop", "uninstall"))
    if command == "status":
        return status(target)
    if command == "uninstall":
        managed.uninstall(target)
        ui.ok("Linear access revoked. Local delivery disabled.")
        ui.note(
            "Kept your settings, workspace and history. Check the app in Linear before retiring this host."
        )
        return
    with settings.locked(target):
        services = managed.Services(target)
        if command == "stop":
            # Stop remains usable even with a damaged settings file.
            managed.stop_all(services)
            if systemd.installed(target):
                ui.note(
                    f"Always on will restart at boot. Choose Startup in {COMMAND} setup to turn it off."
                )
            ui.note("Credentials, workspace and journal retained.")
            return
        current = operations.inspect(target)
        require(ui.report(current.checks), "Fix the host checks above, then retry.")
        require(current.config, f"Run {COMMAND} setup first.")
        receiver = operations.plan(current, Action.RECEIVER)
        runtime = operations.plan(current, Action.RUNTIME)
        try:
            funnel.check(target, current.config.redirect)
            operations.apply(receiver, approved=True, services=services)
            operations.apply(runtime, approved=True, services=services)
        except BaseException:
            services.rollback()
            raise
