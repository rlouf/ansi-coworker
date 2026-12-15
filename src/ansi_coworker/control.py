"""Terminal presentation of the installation snapshot, plans and check results."""

from types import SimpleNamespace

from . import (
    directory,
    github_setup,
    guided,
    managed,
    operations,
    prerequisites,
    ui,
    wizard,
)
from .github_app import GitHubError
from .host import require
from .operations import Action, Probe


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
    if current.registration:
        ui.note("GitHub registration is saved. Choose GitHub and resume registration.")


def check(current, *, only=None, probe_model=False):
    results = operations.verify(current, only=only, probe_model=probe_model)
    if only or not current.storage.ok:
        return ui.report(results)
    return ui.report((*current.checks, *results))


def feedback(current):
    github_setup.signed_route(current)
    if not current.github.app:
        return
    (result,) = operations.verify(current, only=[Probe.FEEDBACK])
    if result.repair:
        change = operations.plan(current, Action(result.repair))
        ui.value("Expected GitHub App webhook", change.webhook)
        if not wizard.confirm("Update the GitHub App webhook URL to this address?"):
            return
        operations.apply(change, approved=True)
        (result,) = operations.verify(current, only=[Probe.FEEDBACK])
    ui.report([result])


def perform(current, action):
    target = current.target
    services = managed.Services(target)
    if action == "test":
        guided.conversation(target)
    elif action == "verify":
        check(current)
    elif action == "feedback":
        feedback(current)
    elif action == "github":
        github_setup.setup(target)
    elif action == "people":
        directory.permissions(current)
    elif action == "settings":
        wizard.configure(target, SimpleNamespace(command="configure", only=None), None)
    elif action in ("stop", "reload"):
        change = operations.plan(current, Action(action))
        prompt = (
            "Restart active services with the saved settings?"
            if action == "reload"
            else "Stop the runtime, receiver and any temporary tunnel?"
        )
        if wizard.confirm(prompt):
            operations.apply(change, approved=True)
    elif action == "start":
        if wizard.confirm("Start background services? This can use model credits."):
            try:
                guided.connect(services, current.config)
            except BaseException:
                services.rollback()
                raise
    elif action in ("renew", "authorize", "repair", "endpoint"):
        if current.expired and current.running:
            change = operations.plan(current, Action.STOP)
            if not wizard.confirm("Stop active services to replace the expired route?"):
                return
            operations.apply(change, approved=True)
        prerequisites.prepare_tools(target)
        require(
            ui.report(operations.inspect(target, model=False).checks),
            "Fix the host checks above, then retry.",
        )
        guided.setup(target, SimpleNamespace(command="setup"))
    else:
        raise ValueError("Choose an action from this installation.")


LABELS = {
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
        labels = dict(
            LABELS, github="Manage GitHub" if current.github else "Connect GitHub"
        )
        ui.heading("What would you like to do?")
        actions = {str(n): key for n, key in enumerate(current.options(), 1)}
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
