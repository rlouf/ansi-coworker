"""Connect the host to one Linear team without a second terminal."""

import secrets
import time
from contextlib import closing
from types import SimpleNamespace

from . import managed, prerequisites, routing, wizard
from .bridge import linear, state
from .host import require

QUESTION = "What does packlist print with no arguments?"
FOLLOWUP = "Does that include a newline?"


def approval(db, config):
    print(
        "\n  Open this one-use link privately as a Linear admin, including from another computer."
    )
    print("  Grant access only to the selected team. The link expires in ten minutes.")
    print("  App scopes   " + linear.SCOPES)
    # The one-use state must not be sent to a redirected stdout or logfile.
    with open("/dev/tty", "w") as terminal:
        print(linear.authorize(db, config), file=terminal)
    input("Press Enter after Linear confirms installation > ")


def connect(services, config):
    target = services.target
    print("\n4  Connect Linear")
    wizard.endpoints(config.redirect)
    services.receiver()
    routing.verify(target, config.redirect, active=True)
    with closing(state.connect(target.state)) as db:
        while not managed.authorized(db):
            try:
                approval(db, config)
                if managed.authorized(db):
                    break
            finally:
                # A cancelled or superseded browser link cannot complete later.
                db.execute("DELETE FROM authorization")
            print(
                "  No grant recorded. Check the redirect URI, app secrets and team access."
            )
            choice = input(
                "Enter for a new link, 'team' to correct the team, or 'q' to pause > "
            ).strip()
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
        print(
            f"  [ok] Linear app …{identity['app'][-6:]} in team …{identity['team'][-6:]}"
        )
        print(
            f"  Allowed requesters   {wizard.describe('actor_ids', ','.join(sorted(config.actors)))}"
        )
        print(
            f"  Project creators   {len(config.project_creators)} (confirmation required)"
        )
        if config.github and routing.socket_path(target, config.redirect):
            print("  GitHub webhook   off (this tunnel only accepts Linear)")
        else:
            print("  GitHub webhook   " + ("configured" if config.github else "off"))
    services.runtime()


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
        return "Waiting for a matching signed webhook", None
    if not rows["event"]:
        return "Webhook received, waiting for the listener", None
    if not rows["attempt"] or not rows["finished"]:
        return "Turn submitted, waiting for the model", None
    if not rows["sent"] or rows["remote"] != rows["id"]:
        return "Turn finished, waiting for delivery", None
    return "Response delivered in the original thread", (rows["thread"], rows["actor"])


def conversation(target, timeout=120):
    print("\n5  Try a conversation")
    if not wizard.confirm(
        "Check a live reply in a test issue now? This uses your model."
    ):
        print("  Live check pending. Repeat setup whenever you are ready.")
        return
    initial = None
    with managed.database(target) as db:
        for question in (QUESTION, FOLLOWUP):
            marker = secrets.token_hex(5)
            if initial:
                print("  Reply in the same Linear thread.")
            else:
                print(
                    "  Mention the app on a test issue. Select @ansi from the menu and include the code."
                )
            print(f"  {'' if initial else '@ansi '}{question} [{marker}]", flush=True)
            last = None
            deadline = time.monotonic() + timeout
            while True:
                stage, receipt = delivery(db, marker, question, initial)
                if stage != last:
                    print("  " + stage, flush=True)
                    last = stage
                if receipt:
                    initial = receipt
                    break
                if time.monotonic() >= deadline:
                    print(
                        "  Live check pending. Use ./ansi-coworker status and repeat setup to retry."
                    )
                    return
                time.sleep(0.5)
    print("  [ok] Two deliveries confirmed. Check the answers in your Linear thread.")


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
            print(
                "  Setup can run the receiver and ansi in the background. Startup may use model credits."
            )
            require(
                wizard.confirm("Start and connect the agent now?"),
                "Files prepared. Repeat ./ansi-coworker setup to connect.",
            )
        connect(services, config)
    except BaseException:
        services.rollback()
        raise
    print("\n  Agent running. Use ./ansi-coworker status or ./ansi-coworker stop.")
    if routing.temporary(config.redirect):
        print(
            "  Stopping the tunnel expires both public URLs. Rerun setup to renew them."
        )
    conversation(target)
