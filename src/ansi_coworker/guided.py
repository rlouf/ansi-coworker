"""Connect the host to one Linear team without a second terminal."""

import math
import secrets
import time
from contextlib import closing
from types import SimpleNamespace

from . import github_setup, managed, operations, prerequisites, routing, ui, wizard
from .bridge import linear, state
from .host import require

QUESTION = "What does packlist print with no arguments?"
FOLLOWUP = "Does that include a newline?"


def approval(db, config):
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
    ui.private_link(linear.authorize(db, config))
    print()
    ui.ask("Press Enter after Linear confirms installation")


def connect(services, config):
    target = services.target
    ui.section("Connect Linear", 4)
    current = operations.inspect(target)
    operations.apply(
        operations.plan(current, operations.Action.RECEIVER),
        approved=True,
        services=services,
    )
    current = operations.inspect(target)
    (https,) = operations.verify(current, only=[operations.Probe.HTTPS])
    require(https.ok, https.detail)
    with closing(state.connect(target.state)) as db:
        while not managed.authorized(db):
            try:
                approval(db, config)
                if managed.authorized(db):
                    break
            finally:
                # A cancelled or superseded browser link cannot complete later.
                db.execute("DELETE FROM authorization")
            ui.warn(
                "No grant recorded. Check the redirect URI, app secrets and team access."
            )
            wizard.endpoints(config.redirect)
            choice = ui.ask(
                "Enter for a new link, 'team' to correct the team, or 'q' to pause"
            )
            if choice == "team":
                services.stop("receiver")
                wizard.configure(
                    target, SimpleNamespace(command="configure", only="team_id"), None
                )
                _, config = managed.settings(target)
                services.receiver()
            elif choice:
                raise ValueError(
                    "Authorization paused. Use ./ansi-coworker configure for edits, then repeat setup."
                )
        identity = db.execute("SELECT org,app,team FROM installation").fetchone()
        ui.ok(
            f"Linear app …{identity['app'][-6:]} connected to team …{identity['team'][-6:]}"
        )
        github = "Configured" if config.github else "Off"
        if connection := current.github:
            github = "Configured" if connection.signing else "Off"
            if connection.signing:
                ui.value(
                    "GitHub webhook URL",
                    config.redirect.removesuffix(wizard.CALLBACK) + "/webhooks/github",
                )
                routing.check_github(config.redirect, connection.signing, target=target)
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


def delivery(db, marker, question, initial=None):
    rows = db.execute(
        """SELECT i.thread, i.actor, i.event, i.finished, i.attempt, i.activity, o.remote, o.sent,
                  o.id, i.request FROM work_items i LEFT JOIN outbox o
                  ON o.request=i.request AND o.kind='response'
           WHERE i.mode='advice' AND NOT i.stopped AND instr(i.body,?) AND instr(i.body,?)
             AND EXISTS (SELECT 1 FROM delivery_requests d WHERE d.request=i.request)
             AND ((? IS NULL AND i.activity IS NULL) OR
                  (i.thread=? AND i.actor=? AND i.activity IS NOT NULL))
           ORDER BY i.sequence LIMIT 1""",
        (
            marker,
            question,
            initial and initial[0],
            initial and initial[0],
            initial and initial[1],
        ),
    ).fetchone()
    if not rows:
        return waiting(initial), None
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
    ui.heading("Try again")
    ui.note("Check ./ansi-coworker status for the receiver and listener.")
    ui.note(
        "Run ./ansi-coworker setup and choose Test a conversation in Linear for a fresh code. Leave the agent running."
    )


def conversation(target, timeout=120):
    ui.section("Try a conversation", 5)
    ui.note(
        "Open a test issue in the selected team as one of the allowed Linear users."
    )
    ui.note(
        "Keep this terminal open beside Linear. You’ll send two messages, with two minutes per step including the response."
    )
    if not wizard.confirm(
        "Check a live reply in a test issue now? This uses your model."
    ):
        ui.note("Skipped. Run ./ansi-coworker setup whenever you want to test.")
        return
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
                    stage, receipt = delivery(db, marker, question, initial)
                    left = deadline - time.monotonic()
                    if receipt or left <= 0:
                        break
                    update(stage, math.ceil(left))
                    time.sleep(min(0.5, left))
            if not receipt:
                retry_help(stage, initial)
                return
            ui.ok(stage)
            initial = receipt
    ui.ok("Two deliveries confirmed. Check the answers in your Linear thread.")
    ui.note("The sample should print nothing for an empty list, including no newline.")


def setup(target, args):
    services = managed.Services(target)
    if not services.running("runtime"):
        prerequisites.verify_model(target)
        target.check_workspace(target.doctor_root())
    try:
        config = wizard.configure(
            target, args, None, lambda old: routing.choose(services, old)
        )
        if not config:
            services.rollback()
            return
        if not (services.running("receiver") and services.running("runtime")):
            ui.note(
                "The receiver and ansi run in the background. Startup may use model credits."
            )
            require(
                wizard.confirm("Start and connect the agent now?"),
                "Files prepared. Repeat ./ansi-coworker setup to connect.",
            )
        connect(services, config)
    except BaseException:
        services.rollback()
        raise
    ui.ok("Agent running")
    conversation(target)
    if not target.github.exists() and not config.github:
        ui.section("GitHub · optional")
        ui.note(
            "Connect a GitHub App to work across repositories, or enable read-only access."
        )
        if wizard.confirm("Connect GitHub now?"):
            github_setup.setup(target)
    ui.section("Your coworker is running")
    ui.note(
        "For a question, select @ansi in a new issue comment. Reply in the same thread to continue."
    )
    ui.note(
        "To delegate a task, open Assignee and choose ansi. You stay assigned while ansi works."
    )
    ui.heading("From this checkout")
    ui.rows(
        [
            ("Check status", "./ansi-coworker status"),
            ("Diagnose", "./ansi-coworker doctor"),
            ("Stop", "./ansi-coworker stop"),
        ]
    )
    if routing.temporary(config.redirect):
        ui.warn(
            "Stopping this tunnel expires its URLs. Run ./ansi-coworker setup again and update both Linear URLs and any GitHub webhook."
        )
    else:
        ui.note("After a restart, run ./ansi-coworker start to reconnect.")
    ui.note("Manage GitHub later with ./ansi-coworker setup --github.")
