"""Interactive and unattended configuration for the single-user quickstart."""

import asyncio
import getpass
import sys
import warnings

import click

from . import bootstrap, directory, settings, ui
from .host import require
from .install import Installation
from .settings import (
    CALLBACK,
    SECRETS,
    existing,
    key,
    locked,
    read_config,
    render,
    unattended,
    validate,
)

__all__ = ["existing", "render"]

FIELDS = {
    "endpoint": "Public HTTPS origin",
    "client_id": "OAuth client ID",
    "team_id": "Team UUID",
    "actor_ids": "Allowed user IDs",
    "client_secret": "OAuth client secret",
    "webhook_secret": "Webhook signing secret",
}
HINTS = {
    "endpoint": "Enter the public origin only, such as https://ansi.example.org. Setup adds the paths.",
    "client_id": "Copy the client ID from the saved app. You’ll enter the secrets later.",
    "team_id": (
        "Use Copy ID on the Linear team that owns your test issue. "
        "Paste the 36-character ID with hyphens. A team key like ENG won’t work."
    ),
    "actor_ids": (
        "Who can ask ansi to work? Use Copy ID on your Linear user profile. "
        "Start with your own ID so you can test. Separate additional user IDs with commas."
    ),
    "client_secret": "Paste the same app’s OAuth client secret. Your input stays hidden.",
    "webhook_secret": (
        "Open Webhooks in that app and copy its separate signing secret. "
        "ansi uses it to verify events from Linear. Your input stays hidden."
    ),
}


def describe(field, value):
    if field in SECRETS:
        return "hidden"
    if field == "endpoint":
        return value.removesuffix(CALLBACK)
    return ", ".join("…" + item[-6:] for item in value.split(","))


def hidden(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise ValueError(
                "Use a private terminal with hidden input or --config."
            ) from None


def read_answer(field):
    if field in SECRETS:
        return hidden(ui.prompt(FIELDS[field] + " > "))
    return ui.ask(FIELDS[field])


def confirm(prompt):
    return click.confirm(
        ui.prompt(prompt + " [y/N] "), show_default=False, prompt_suffix=""
    )


def choose():
    ui.heading("Which setting would you like to change?")
    fields = {str(n): field for n, field in enumerate(FIELDS, 1)}
    for number, field in fields.items():
        ui.choice(number, FIELDS[field])
    choice = ui.ask("Number, or Enter to cancel", choices=["", *fields])
    return [fields[choice]] if choice else []


def endpoints(redirect):
    ui.value("Redirect URI", redirect)
    ui.value("Webhook URL", redirect.removesuffix(CALLBACK) + "/webhooks/linear")


def app_instructions(redirect):
    ui.heading("In Linear  →  Workspace settings  →  API")
    ui.note("Create or edit the OAuth app named ansi. Use assets/ansi.png as its icon.")
    ui.note("Enable webhooks on the app itself. Paste both addresses exactly as shown.")
    print()
    endpoints(redirect)
    ui.heading("Enable these webhook events")
    ui.rows(
        [
            ("Agent session events", "Mentions, delegation, replies and Stop"),
            ("Issues", "Issue closure and changes to delegation"),
            ("Permission changes", "Loss of team access"),
        ]
    )
    ui.note(
        "Keep OAuth app revocation enabled and save the app. You’ll authorize it later."
    )


def interview(installation, args, current, original, select_endpoint=None):
    draft = settings.Draft(installation.draft, args.command, original)
    changes = {}
    if saved := draft.resume(current, getattr(args, "only", None)):
        fields, changes = saved
        if not fields:
            return {}
        ui.ok(f"Resuming with {len(changes)} saved answers.")
        if not select_endpoint and args.command == "setup" and not current:
            fields += [
                field for field in ("team_id", "actor_ids") if field not in fields
            ]
    elif args.command == "configure":
        fields = [args.only] if args.only else choose()
    else:
        fields = [field for field in FIELDS if not current.get(key(field))]
        if select_endpoint and not current:
            fields = [
                field for field in fields if field not in ("team_id", "actor_ids")
            ]

    if select_endpoint:
        name = key("endpoint")
        previous = changes.get(name, current.get(name))
        redirect = select_endpoint(previous)
        if redirect != previous:
            if "endpoint" not in fields:
                fields.insert(0, "endpoint")
            changes[name] = redirect
            draft.checkpoint(fields, changes)
        elif "endpoint" not in fields:
            endpoints(redirect)
    if args.command == "setup" and key("webhook_secret") in (current | changes):
        ui.ok("Using your saved webhook signing secret")
        ui.note(
            "If your tunnel URL changed, update both addresses on the same Linear app. Its signing secret still works."
        )
    if not fields:
        return {}
    if args.command == "configure":
        field = fields[0]
        ui.note(
            f"Current value is {describe(field, current.get(key(field), ''))}. Enter keeps it."
        )
    for field in fields:
        name = key(field)
        if name not in changes:
            print()
            ui.note(HINTS[field])
        while name not in changes:
            raw = read_answer(field)
            if not raw and current.get(name):
                return {}
            try:
                answer = validate(field, raw)
                if field in SECRETS:
                    other = next(f for f in SECRETS if f != field)
                    require(
                        answer != (current | changes).get(key(other)),
                        "Use distinct client and webhook secrets.",
                    )
                changes[name] = answer
            except ValueError as exc:
                ui.warn(str(exc))
                continue
            draft.checkpoint(fields, changes)
        if field == "endpoint":
            app_instructions(changes[name])
    return changes


def review(change, *, guided=False):
    ui.section("Review this installation", 3 if guided else None)
    ui.heading("On this computer")
    target = change.before.target
    for title, exists in change.before.resources:
        ui.resource(title, exists=exists)
    changes = dict(change.changes)
    grant = change.action.grant
    if changes:
        ui.heading("Linear settings")
        rows = []
        existing_values = change.before.values
        for field, label in FIELDS.items():
            name = key(field)
            if name not in changes:
                continue
            if grant and field in ("actor_ids", "team_id"):
                label = "Team" if field == "team_id" else "Allowed people"
                value = ", ".join(
                    grant.names[item] for item in changes[name].split(",")
                )
            else:
                value = describe(field, changes[name])
            rows.append(
                (label + (" (change)" if existing_values.get(name) else ""), value)
            )
        ui.rows(rows)
    ui.heading("Private files")
    ui.rows([("Settings", str(target.receiver)), ("Sessions", str(target.journal))])
    if grant:
        ui.note(
            "Applying saves the Linear grant and restricts access to these people. No agent starts until you approve startup."
        )
    else:
        ui.note("Your model profile, grants and board settings stay in place.")
    print()


def linear_link(url):
    from .bridge.linear import SCOPES

    ui.heading("Authorize Linear to find your team")
    ui.note(
        "Open this private link as a workspace admin. Grant access only to the team you want. The link expires in ten minutes."
    )
    ui.note("You’ll choose who can use ansi before it accepts any issues.")
    ui.rows([("Permissions", SCOPES)])
    ui.private_link(url)
    ui.busy("Waiting for browser approval…")


def select_members(entries, *, people=False):
    require(
        entries,
        "No active people in this team. Check Linear membership."
        if people
        else "No visible teams. Check the Linear app’s team access and retry setup.",
    )
    ui.heading("Who may ask ansi to work?" if people else "Choose the Linear team")
    if people:
        ui.note(
            "Include yourself to test. Only selected people can start work. Separate numbers with commas."
        )
    indexed = {str(n): uid for n, uid in enumerate(entries, 1)}
    for number, uid in indexed.items():
        ui.choice(number, entries[uid] + (f" · …{uid[-6:]}" if people else ""))
    while True:
        raw = ui.ask(
            "People" if people else "Team",
            default="1" if not people and len(entries) == 1 else "",
        )
        keys = [v.strip() for v in raw.split(",")]
        if (people or len(keys) == 1) and all(k in indexed for k in keys):
            return {indexed[k]: entries[indexed[k]] for k in keys}
        ui.warn(
            "Choose numbers from the list." if people else "Choose one team number."
        )


def permissions(current):
    from . import operations

    config = current.config
    members = asyncio.run(directory.installed(current.target, config, people=True))
    ui.value(
        "Currently allowed",
        ", ".join(members.get(uid, "…" + uid[-6:]) for uid in sorted(config.actors)),
    )
    people = select_members(members, people=True)
    change = operations.plan(current, operations.Linear("people", {}, people=people))
    if change.unchanged:
        ui.ok("Access unchanged.")
        return
    ui.value("Only these people will be allowed", ", ".join(people.values()))
    if confirm("Update Linear access and restart active services?"):
        operations.apply(change, approved=True)
        ui.ok("Linear access updated.")


def configure(installation, args, config, select_endpoint=None, *, snapshot=None):
    from . import operations

    snapshot = snapshot or operations.inspect(installation, model=False)
    require(snapshot.storage.ok, snapshot.storage.detail)
    current = snapshot.values
    draft = settings.Draft(installation.draft, args.command, snapshot.original)
    ui.section("Linear settings", 2 if select_endpoint else None)
    if args.command == "configure":
        require(snapshot.original, "Run ansi-coworker setup first.")
    if config is not None:
        ui.note("Reading the unattended configuration.")
        require(
            not installation.draft.exists(),
            "Resume the saved interview first or use --discard-draft.",
        )
        updates = unattended(current, config)
    else:
        updates = interview(
            installation, args, current, snapshot.original, select_endpoint
        )
        if args.command == "configure" and not updates:
            return

    grant = None
    if select_endpoint and not current and key("team_id") not in updates:
        grant = asyncio.run(
            directory.discover(
                installation, updates, show_link=linear_link, select=select_members
            )
        )
    mode = "reconnect" if select_endpoint else args.command
    try:
        change = operations.plan(snapshot, operations.Linear(mode, updates, grant))
    except ValueError as exc:
        if config is None and installation.draft.exists():
            if args.command == "configure":
                draft.clear()
            else:
                raise ValueError(
                    f"{exc}. Use --discard-draft to re-enter settings."
                ) from None
        raise

    review(change, guided=bool(select_endpoint))
    if change.unchanged:
        ui.ok("Already configured. Nothing changed.")
    elif config is not None and not args.apply:
        ui.note("Preview only. Repeat with --apply to install.")
        return
    else:
        if select_endpoint and not grant:
            ui.note(
                "Apply to prepare these files. You’ll approve background startup separately."
            )
        if config is None and not confirm("Apply these changes?"):
            draft.clear()
            ui.note("Cancelled. Active settings are unchanged.")
            return
        operations.apply(change, approved=True)
        if not select_endpoint:
            ui.ok("Host prepared. Restart any running receiver to load changes.")
    if config is None:
        draft.clear()
    if select_endpoint:
        return change.config
    ui.section("Connect Linear")
    endpoints(change.config.redirect)
    ui.note("Follow docs/setup.md to authorize the app and start the two processes.")


def run(args, checkout):
    from . import operations

    require(
        not args.apply or args.config is not None,
        "Use --apply together with --config FILE.",
    )
    config = read_config(args.config) if args.config is not None else None
    bootstrap.tools()  # Reject unsupported hosts before prompting for credentials.
    installation = Installation(checkout, progress=ui.busy)
    if args.discard_draft:
        installation.paths()
        with locked(installation):
            settings.Draft(installation.draft, args.command, "").clear()
        print("Discarded unfinished answers. Active settings are unchanged.")
        return
    guided = (
        args.command == "setup"
        and config is None
        and not args.check
        and not args.prepare_only
        and sys.stdin.isatty()
    )
    if guided and args.github:
        from .github_setup import setup as connect_github

        ui.banner("GitHub")
        installation.paths()
        installation.binaries()
        with locked(installation):
            connect_github(installation)
        return
    if (
        installation.receiver.exists()
        and not installation.draft.exists()
        and (
            guided
            or (
                args.command == "configure"
                and config is None
                and not args.check
                and not args.only
                and sys.stdin.isatty()
            )
        )
    ):
        from . import control

        installation.paths(confirm_profile=confirm if guided else None)
        with locked(installation):
            snapshot = operations.inspect(installation)
            if guided or snapshot.authorized:
                ui.banner("Setup" if guided else "Settings")
                control.dashboard(snapshot)
                return
    if guided:
        ui.banner(
            "Setup",
            "Have Linear admin access and a test issue ready. GitHub is optional.",
            "Ctrl-C pauses setup. Run ./ansi-coworker setup again to resume.",
        )
    else:
        ui.banner("Setup" if args.command == "setup" else "Settings")
    ui.section("Host and model" if guided else "Check this host", 1 if guided else None)
    if guided:
        from .prerequisites import prepare_tools

        ui.note(
            "ansi runs tools in an isolated Linux microVM. Keep this computer awake to receive requests."
        )
        ui.note("Setup saves unfinished Linear answers privately on this computer.")
        installation.paths(confirm_profile=confirm)
        prepare_tools(installation)
    snapshot = operations.inspect(installation, model=not guided)
    if args.check and snapshot.config:
        from . import control

        control.display(snapshot)
        if not all(c.ok for c in snapshot.checks):
            raise SystemExit(1)
        return
    if not ui.report(snapshot.checks):
        ui.note("See docs/setup.md for fixes. Run make demo for the offline example.")
        raise SystemExit(1)
    if args.check:
        return
    if config is not None and not args.apply:
        configure(installation, args, config, snapshot=snapshot)
        return
    require(
        config is not None or sys.stdin.isatty(),
        "Use a terminal or supply --config FILE for unattended setup.",
    )
    with locked(installation):
        if guided:
            from .guided import setup

            setup(installation, args)
        else:
            configure(installation, args, config, snapshot=snapshot)
