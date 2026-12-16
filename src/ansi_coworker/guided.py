"""Connect the host to one Linear team without a second terminal."""

import math
import secrets
import time
from contextlib import closing, nullcontext

from . import (
    endpoints,
    github_setup,
    managed,
    operations,
    prerequisites,
    routing,
    settings,
    systemd,
    ui,
    verification,
    wizard,
)
from .bootstrap import COMMAND
from .bridge import linear, state
from .host import require

QUESTION = "What is two plus three?"
FOLLOWUP = "What do you get if you double that answer?"


def approval(url):
    ui.heading("Authorize ansi in your browser")
    ui.note(
        "Open the link below on any device. Sign in as a Linear admin and grant access only to your selected team."
    )
    ui.note(
        "This lets you mention ansi and delegate issues to it. Return here after Linear confirms installation."
    )
    ui.note("Keep the link private. It works once and expires in 10 minutes.")
    ui.rows([("Permissions", linear.SCOPES)])
    print(flush=True)
    # The one-use state must not be sent to a redirected stdout or logfile.
    ui.private_link(url)
    ui.ask("Press Enter after Linear confirms installation")


def connect(services, config):
    target = services.target
    ui.section("Connect Linear", 4)
    current = operations.inspect(target)
    handover = not current.receiver and routing.socket_path(target, config.redirect)
    operations.apply(
        operations.plan(current, operations.Action.RECEIVER),
        approved=True,
        services=services,
    )
    current = operations.inspect(target)
    if handover:
        ui.busy(
            f"Checking the tunnel against the running receiver. Retrying for up to {routing.HANDOVER_WAIT} seconds…"
        )
        while True:
            try:
                with ui.countdown() as update:
                    routing.verify(
                        target,
                        config.redirect,
                        active=True,
                        handover=True,
                        feedback=bool(current.github and current.github.signing),
                        progress=update,
                    )
                break
            except routing.TunnelUnavailable as exc:
                ui.warn(str(exc))
                if routing.temporary(config.redirect):
                    ui.note("Closing a new Quick Tunnel expires both Linear URLs.")
                if not ui.confirm("Retry with the same address?"):
                    raise
    else:
        (https,) = operations.verify(current, only=[operations.Probe.HTTPS])
        require(https.ok, https.detail)
    with closing(state.connect(target.state)) as db:
        while not (identity := managed.authorized(db)):
            with managed.authorization(db, config) as link:
                approval(link)
            if identity := managed.authorized(db):
                break
            ui.warn(
                "No grant recorded. Check the redirect URI, app secrets and team access."
            )
            wizard.endpoints(config.redirect)
            choice = ui.ask(
                "Enter for a new link, 'team' to correct the team, or 'q' to pause"
            )
            if choice == "team":
                services.stop("receiver")
                wizard.configure(target, command="configure", only="team_id")
                _, config = managed.settings(target)
                current = operations.inspect(target)
                operations.apply(
                    operations.plan(current, operations.Action.RECEIVER),
                    approved=True,
                    services=services,
                )
            elif choice:
                raise ValueError(
                    f"Authorization paused. Use {COMMAND} configure for edits, then repeat setup."
                )
        ui.ok(
            f"Linear app …{identity['app'][-6:]} connected to team …{identity['team'][-6:]}"
        )
        github = "Configured" if config.github else "Off"
        if connection := current.github:
            github = "Configured" if connection.signing else "Off"
            if connection.signing:
                ui.value(
                    "GitHub webhook URL",
                    config.redirect.removesuffix(settings.CALLBACK)
                    + "/webhooks/github",
                )
                github_setup.signed_route(current)
        elif config.github and routing.socket_path(target, config.redirect):
            github = "Off · this tunnel only accepts Linear"
        ui.rows(
            [
                (
                    "Allowed users",
                    wizard.describe("actor_ids", ",".join(sorted(config.actors))),
                ),
                (
                    "Project creators",
                    f"{len(config.project_creators)} (confirmation required)",
                ),
                ("GitHub webhook", github),
            ]
        )
    current = operations.inspect(target)
    operations.apply(
        operations.plan(current, operations.Action.RUNTIME),
        approved=True,
        services=services,
    )


def waiting(initial):
    return (
        "Waiting for your reply in Linear"
        if initial
        else "Waiting for your new comment in Linear"
    )


def delivery(db, marker, question, initial=None, *, since=None):
    rows = verification.delivery(db, marker, question, initial)
    if not rows:
        if since is not None and (problem := managed.rejected_session(db, since)):
            return problem, None
        return waiting(initial), None
    if rows["ack_held"]:
        return f"Linear acknowledgment held. Check {COMMAND} status.", None
    if rows["ack_tries"] and not rows["ack_receipt"]:
        return "Webhook received, retrying the acknowledgment to Linear", None
    if not rows["event"]:
        return "Webhook received, waiting for the listener", None
    if not rows["attempt"] or not rows["finished"]:
        return "ansi is working on the answer", None
    if not rows["sent"] or rows["remote"] != rows["id"]:
        return "Sending the answer to Linear", None
    return "Response delivered in the original thread", (rows["thread"], rows["actor"])


def retry_help(stage, initial):
    ui.warn("Live check pending. This step timed out.")
    if stage == waiting(initial):
        ui.note(
            "Reply to ansi’s answer in the same thread with the exact text and code."
            if initial
            else "Check the @ansi mention, the exact question and the code."
        )
        ui.note("In Linear, check the webhook URL and Agent session events.")
        ui.heading("If Linear reports a delivery error")
        ui.rows(
            [
                ("HTTP 401", "Check the signing secret and your system clock."),
                ("HTTP 403", "Check app access, team and allowed user IDs."),
            ]
        )
    else:
        ui.note(f"Last update — {stage}.")
    if not initial:
        ui.note(
            f"Run {COMMAND} doctor --only delivery to compare Linear’s latest session with this receiver."
        )
    ui.heading("Try again")
    ui.note(f"Check {COMMAND} status for the receiver and listener.")
    ui.note(
        f"Run {COMMAND} setup and choose Test a conversation in Linear for a fresh code. Leave the agent running."
    )


def conversation(target, timeout=120):
    ui.section("Try a conversation", 5)
    ui.note(
        "Open a test issue in the selected team as one of the allowed Linear users."
    )
    ui.note(
        "Keep this terminal open beside Linear. You’ll send two messages, with two minutes per step including the response."
    )
    if not ui.confirm("Check a live reply in a test issue now? This uses your model."):
        ui.note(f"Skipped. Run {COMMAND} setup whenever you want to test.")
        return "skipped"
    initial = None
    with managed.database(target) as db:
        for question in (QUESTION, FOLLOWUP):
            marker = secrets.token_hex(5)
            if initial:
                ui.heading("2 of 2   Reply in the same thread")
                ui.note("Reply directly to ansi’s answer. No new mention is needed.")
            else:
                ui.heading("1 of 2   Post a new comment in Linear")
                ui.note("Start a new top-level comment on the issue.")
                ui.note("Type @ansi and select the agent from the mention menu.")
                ui.note(
                    "Include the code in brackets. Send the comment, then come back here for the second message."
                )
            print()
            started = time.time()
            ui.value(
                "Paste this entire line and send"
                if initial
                else "Paste this after the mention and send",
                f"{question} [{marker}]",
            )
            print()
            deadline = time.monotonic() + timeout
            with ui.countdown() as update:
                while True:
                    stage, receipt = delivery(
                        db, marker, question, initial, since=started
                    )
                    left = deadline - time.monotonic()
                    if receipt or left <= 0:
                        break
                    update(stage, math.ceil(left))
                    time.sleep(min(0.5, left))
            if not receipt:
                if (
                    stage == waiting(initial)
                    and db.execute(
                        "SELECT 1 FROM outbox WHERE kind='response' AND sent>=? AND remote=id LIMIT 1",
                        (started,),
                    ).fetchone()
                ):
                    ui.warn(
                        "A recent reply was sent. It may belong to another request. This test did not match."
                    )
                retry_help(stage, initial)
                return "pending"
            ui.ok(stage)
            initial = receipt
    ui.ok("Two deliveries confirmed. Check the answers in your Linear thread.")
    ui.note("Check that the two answers were five and ten.")

    return "verified"


def test_reply(target):
    while (result := conversation(target)) == "pending":
        while True:
            ui.choice(1, "Diagnose the latest Linear session once")
            ui.choice(2, "Retry with a fresh code")
            choice = ui.ask(
                "Number, or Enter to finish with delivery pending",
                choices=["", "1", "2"],
            )
            if not choice:
                return result
            if choice == "2":
                break
            ui.note(
                "Compare the session time. It may be another person’s request. An acknowledgment alone does not confirm a reply."
            )
            ui.report(
                operations.verify(
                    operations.inspect(target), only=[operations.Probe.DELIVERY]
                )
            )
    return result


def startup(target):
    if systemd.installed(target):
        return True
    if not systemd.available():
        return False
    ui.heading("When should your coworker run?")
    while True:
        choice = ui.menu(
            "Startup",
            [
                (
                    "On demand",
                    "Start now and run in the background. Start again after reboot.",
                    "Use this for a trial or a temporary Cloudflare tunnel.",
                ),
                (
                    "Always on",
                    "Start at boot and recover from crashes with systemd. Requires a stable URL.",
                    "For a server, use Tailscale Funnel or your own HTTPS hostname. Login lingering keeps your user services running after logout.",
                ),
            ],
            default="1",
        )
        if choice == "1":
            return False
        try:
            systemd.check()
        except ValueError as exc:
            ui.warn(str(exc))
            continue
        return True


def explain_startup():
    ui.note(
        "Setup will install two systemd user services and enable login lingering. This keeps your user services running after you log out."
    )


def setup(target, *, always_on=False):
    services = managed.Services(target)
    existing = systemd.installed(target)
    always_on = always_on or existing
    if not services.running("runtime"):
        if always_on:
            systemd.check_kvm()
        prerequisites.verify_model(target, always_on=always_on)
        if not target.listener_update():
            target.check_workspace(target.doctor_root())
    try:
        config = wizard.configure(
            target,
            select_endpoint=lambda old: endpoints.choose(
                services, old, persistent=always_on
            ),
        )
        if not config:
            services.rollback()
            return
        installing = always_on and not existing
        if installing:
            require(
                not any(services.running(role) for role in systemd.ROLES),
                f"Run {COMMAND} stop before enabling Always on.",
            )
            explain_startup()
        if not (services.running("receiver") and services.running("runtime")):
            ui.note(
                "The receiver and ansi run in the background. Startup may use model credits."
            )
            if routing.temporary(config.redirect):
                ui.warn(
                    "Declining startup closes a new tunnel. You’ll need to update both URLs in Linear."
                )
            require(
                ui.confirm("Start and connect the agent now?"),
                f"Files prepared. Repeat {COMMAND} setup to connect.",
            )
        with systemd.install(target, config.redirect) if installing else nullcontext():
            connect(services, config)
    except BaseException:
        services.rollback()
        raise
    ui.ok("Agent running · Always on" if always_on else "Agent running")
    delivery_result = test_reply(target)
    if not target.github.exists() and not config.github:
        ui.section("GitHub · optional")
        ui.note(
            "Connect a GitHub App to work across repositories, or enable read-only access."
        )
        if ui.confirm("Connect GitHub now?"):
            github_setup.setup(target)
    if delivery_result == "verified":
        ui.section("Your coworker is running · Linear delivery verified")
    else:
        ui.section("Services running · Linear delivery unverified")
        ui.note(
            f"Conversation check {delivery_result}. Run {COMMAND} setup to test a reply."
        )
    ui.note(
        "For a question, select @ansi in a new issue comment. Reply in the same thread to continue."
    )
    ui.note(
        "To delegate a task, open Assignee and choose ansi. You stay assigned while ansi works."
    )
    ui.heading("Manage your coworker")
    ui.rows(
        [
            ("Check status", f"{COMMAND} status"),
            ("Diagnose", f"{COMMAND} doctor"),
            ("Stop", f"{COMMAND} stop"),
        ]
    )
    if routing.temporary(config.redirect):
        ui.warn(
            f"Stopping this tunnel expires its URLs. Run {COMMAND} setup again and update both Linear URLs and any GitHub webhook."
        )
    elif always_on:
        ui.note("Your agent starts at boot. To turn this off, choose Startup in setup.")
    else:
        ui.note(f"After a restart, run {COMMAND} start to reconnect.")
    ui.note(f"Manage GitHub later with {COMMAND} setup --github.")
