"""Interactive and unattended configuration for the single-user quickstart."""

import asyncio
import json
from urllib.parse import urlencode

from . import directory, routing, settings, ui
from .bootstrap import COMMAND
from .host import require

LINEAR_SETTINGS = "https://linear.app/settings/api"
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
    if field in settings.SECRETS:
        return "hidden"
    if field == "endpoint":
        return value.removesuffix(settings.CALLBACK)
    return ", ".join("…" + item[-6:] for item in value.split(","))


def read_answer(field):
    if field in settings.SECRETS:
        return ui.hidden(FIELDS[field])
    return ui.ask(FIELDS[field])


def choose():
    ui.heading("Which setting would you like to change?")
    fields = {str(n): field for n, field in enumerate(FIELDS, 1)}
    for number, field in fields.items():
        ui.choice(number, FIELDS[field])
    choice = ui.ask("Number, or Enter to cancel", choices=["", *fields])
    return [fields[choice]] if choice else []


def webhook_url(redirect):
    return redirect.removesuffix(settings.CALLBACK) + routing.WEBHOOK


def app_url(redirect):
    """Linear's public creation form takes a manifest, never OAuth credentials."""
    origin = redirect.removesuffix(settings.CALLBACK)
    require(
        settings.validate("endpoint", origin) == redirect,
        "Check the saved Linear redirect URI or use --discard-draft to begin again.",
    )
    manifest = {
        "schemaVersion": "1.0.0",
        "distribution": "private",
        "developer": {"name": "ansi-coworker"},
        "display": {
            "iconUrl": "https://raw.githubusercontent.com/rlouf/ansi-coworker/main/assets/ansi.png",
        },
        "oauth": {
            "client_name": "ansi",
            "client_uri": "https://github.com/rlouf/ansi-coworker",
            "redirect_uris": [redirect],
            "grant_types": ["authorization_code"],
        },
        "webhook": {
            "enabled": True,
            "url": webhook_url(redirect),
            "resourceTypes": [
                "AgentSessionEvent",
                "Issue",
                "PermissionChange",
                "OAuthAuthorization",
            ],
        },
    }
    return (
        LINEAR_SETTINGS
        + "/applications/new?"
        + urlencode({"manifest": json.dumps(manifest, separators=(",", ":"))})
    )


def endpoints(redirect):
    ui.value("Redirect URI", redirect)
    ui.space()
    ui.value("Webhook URL", webhook_url(redirect))


def choose_new_app(client):
    ui.heading("Which Linear OAuth app should ansi use?")
    choice = ui.menu(
        "Linear app",
        [
            (
                "Use an existing app",
                f"Continue with the saved client …{client[-6:]}."
                if client
                else "Keep its credentials and check its URLs.",
                "Choose this to keep the same app when a tunnel address changes.",
            ),
            (
                "Create a new app",
                "Replace the app details in this draft with fresh credentials."
                if client
                else "Open a prefilled form for a private app in your workspace.",
                "Review the icon, redirect URI, webhook URL and events in Linear before saving.",
            ),
        ],
        default="1" if client else None,
    )
    return choice == "2"


def app_instructions(redirect, create_url):
    if create_url:
        ui.heading("Review the prefilled form as a workspace admin")
        ui.space()
        ui.link(
            "Create ansi in Linear ↗",
            create_url,
            hint="Type ? at the client ID prompt to print the full link.",
        )
    else:
        ui.heading("Edit your existing app under OAuth applications")
        ui.value("Linear API settings", LINEAR_SETTINGS)
    ui.space()
    ui.note(
        "Check both URLs on the app. They must match exactly, with no trailing slash."
    )
    ui.space()
    endpoints(redirect)
    if create_url:
        ui.heading("Included webhook events")
        ui.note(
            "Agent session events, Issues, Permission changes and OAuth authorization."
        )
        ui.note("Save the private app in Linear to get its credentials.")
    else:
        ui.heading("Enable webhooks on the OAuth app")
        ui.note(
            "Select Issues, Permission changes and Agent session events at the bottom of the list. "
            "Include OAuth authorization if shown. Save any changes."
        )


def interview(draft, current, *, only=None, select_endpoint=None):
    command = draft.command
    changes = {}
    if saved := draft.resume(current, only):
        fields, changes = saved
        if not fields:
            return {}
        ui.ok(f"Resuming with {len(changes)} saved answers.")
        if not select_endpoint and command == "setup" and not current:
            fields += [
                field for field in ("team_id", "actor_ids") if field not in fields
            ]
    elif command == "configure":
        fields = [only] if only else choose()
    else:
        fields = [field for field in FIELDS if not current.get(settings.key(field))]
        if select_endpoint and not current:
            fields = [
                field for field in fields if field not in ("team_id", "actor_ids")
            ]

    if select_endpoint:
        name = settings.key("endpoint")
        previous = changes.get(name, current.get(name))
        redirect = select_endpoint(previous)
        if redirect != previous:
            if "endpoint" not in fields:
                fields.insert(0, "endpoint")
            changes[name] = redirect
            draft.checkpoint(fields, changes)
        elif "endpoint" not in fields:
            endpoints(redirect)
    if command == "setup" and settings.key("webhook_secret") in current:
        ui.ok("Using your saved webhook signing secret")
        ui.note(
            "If your tunnel URL changed, update both addresses on the same Linear app. Its signing secret still works."
        )
    if not fields:
        return {}
    if command == "configure":
        field = fields[0]
        ui.note(
            f"Current value is {describe(field, current.get(settings.key(field), ''))}. Enter keeps it."
        )
    create_url = None
    for field in fields:
        name = settings.key(field)
        if name not in changes:
            print()
            ui.note(HINTS[field])
        while name not in changes:
            raw = read_answer(field)
            if field == "client_id" and raw == "?" and create_url:
                ui.value("Copy this link into your browser", create_url)
                continue
            if not raw and current.get(name):
                return {}
            try:
                answer = settings.validate(field, raw)
                if field in settings.SECRETS:
                    other = next(f for f in settings.SECRETS if f != field)
                    require(
                        answer != (current | changes).get(settings.key(other)),
                        "Use distinct client and webhook secrets.",
                    )
                changes[name] = answer
            except ValueError as exc:
                ui.warn(str(exc))
                continue
            draft.checkpoint(fields, changes)
        if field == "endpoint":
            if not current and choose_new_app(changes.get(settings.key("client_id"))):
                create_url = app_url(changes[name])
                # App credentials and team access belong to the previous draft.
                changes = {name: changes[name]}
                draft.repair = False
                draft.checkpoint(fields, changes)
            app_instructions(changes[name], create_url)
    return changes


def review(change, *, guided=False):
    ui.section("Review this installation", 3 if guided else None)
    ui.heading("On this computer")
    target = change.before.target
    for title, exists in change.before.resources:
        if change.update_listener and title == "Trusted liaison-listener":
            ui.note("Update the liaison-listener command to ansi-coworker.")
        else:
            ui.resource(title, exists=exists)
    changes = dict(change.changes)
    grant = change.action.grant
    if changes:
        ui.heading("Linear settings")
        rows = []
        existing_values = change.before.values
        for field, label in FIELDS.items():
            name = settings.key(field)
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
        ui.note("Only these people can start work. Startup needs separate approval.")
    else:
        ui.note("Your model profile, grants and board settings stay in place.")


def linear_link(url, *, reconnect=False):
    from .bridge.linear import SCOPES

    ui.heading("Authorize ansi in Linear")
    ui.note(
        "Open the private link as a workspace admin. Grant access only to the team you want. "
        "The link works once and expires in ten minutes."
    )
    if not reconnect:
        ui.note("You’ll choose who can use ansi before it accepts any issues.")
    ui.rows([("Permissions", SCOPES)])
    ui.space()
    ui.note(
        "“Invalid redirect URI”? Save the exact Redirect URI shown above on the same "
        "OAuth app, then reopen this link before it expires."
    )
    print(flush=True)
    ui.private_link(url)
    if reconnect:
        ui.ask("Press Enter after Linear confirms installation")
    else:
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
        ui.note("Only selected people can start work.")
        ui.space()
    indexed = {str(n): uid for n, uid in enumerate(entries, 1)}

    def show(query=""):
        matches = [
            (n, uid)
            for n, uid in indexed.items()
            if query.casefold() in entries[uid].casefold()
        ]
        if not matches:
            ui.warn("No matches. Try another name or ? to show everyone.")
        for number, uid in matches:
            ui.choice(number, entries[uid] + (f" · …{uid[-6:]}" if people else ""))

    show()
    while True:
        if people:
            ui.note(
                "Include yourself. Enter numbers separated by commas, type a name to filter or ? to show all."
            )
        raw = ui.ask(
            "People" if people else "Team",
            default="1" if not people and len(entries) == 1 else "",
        )
        if people and (raw == "?" or any(c.isalpha() for c in raw)):
            show("" if raw == "?" else raw)
            continue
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
    if ui.confirm("Update Linear access and restart active services?"):
        operations.apply(change, approved=True)
        ui.ok("Linear access updated.")


def first_grant(installation, draft, updates):
    fields = [field for field in FIELDS if settings.key(field) in updates]
    while True:
        if draft.repair:
            ui.choice(1, "Replace OAuth client secret")
            ui.choice(2, "Correct OAuth client ID")
            ui.choice(3, "Retry approval with these credentials")
            choice = ui.ask("Number, or Enter to pause", choices=["", "1", "2", "3"])
            if not choice:
                return None
            if choice != "3":
                field = "client_secret" if choice == "1" else "client_id"
                try:
                    value = settings.validate(field, read_answer(field))
                    if field == "client_secret":
                        require(
                            value != updates[settings.key("webhook_secret")],
                            "Use distinct client and webhook secrets.",
                        )
                except ValueError as exc:
                    ui.warn(str(exc))
                    continue
                updates[settings.key(field)] = value
                draft.checkpoint(fields, updates)
                if not ui.confirm("Retry browser approval now?"):
                    return None
        try:
            grant = asyncio.run(
                directory.discover(
                    installation, updates, show_link=linear_link, select=select_members
                )
            )
        except directory.ExchangeRejected as exc:
            ui.warn(str(exc))
            draft.repair = True
            draft.checkpoint(fields, updates)
            continue
        if draft.repair:
            draft.repair = False
            draft.checkpoint(fields, updates)
        return grant


def configure(
    installation,
    *,
    command="setup",
    config=None,
    select_endpoint=None,
    snapshot=None,
    only=None,
    apply=False,
):
    from . import operations

    snapshot = snapshot or operations.inspect(installation, model=False)
    require(snapshot.storage.ok, snapshot.storage.detail)
    current = snapshot.values
    draft = settings.Draft(installation.draft, command, snapshot.original)
    ui.section("Linear settings", 2 if select_endpoint else None)
    if command == "configure":
        require(snapshot.original, "Run ansi-coworker setup first.")
    if config is not None:
        ui.note("Reading the unattended configuration.")
        require(
            not installation.draft.exists(),
            "Resume the saved interview first or use --discard-draft.",
        )
        updates = settings.unattended(current, config)
    else:
        updates = interview(draft, current, only=only, select_endpoint=select_endpoint)
        if command == "configure" and not updates:
            return

    while True:
        grant = None
        if select_endpoint and not current and settings.key("team_id") not in updates:
            grant = first_grant(installation, draft, updates)
            if not grant:
                ui.note(f"Paused. Repeat {COMMAND} setup to resume.")
                return
        mode = "reconnect" if select_endpoint else command
        try:
            change = operations.plan(snapshot, operations.Linear(mode, updates, grant))
        except ValueError as exc:
            if config is None and installation.draft.exists():
                if command == "configure":
                    draft.clear()
                else:
                    raise ValueError(
                        f"{exc}. Use --discard-draft to re-enter settings."
                    ) from None
            raise

        review(change, guided=bool(select_endpoint))
        if not grant:
            break
        ui.note("Decline to edit, pause or discard. The app stays installed in Linear.")
        if ui.confirm("Apply these changes?"):
            break
        ui.choice(1, "Edit team or people by authorizing again")
        ui.choice(2, "Discard unfinished answers")
        choice = ui.ask("Number, or Enter to pause", choices=["", "1", "2"])
        if choice == "1":
            continue
        if choice == "2":
            draft.clear()
            ui.note("Discarded unfinished answers.")
        else:
            ui.note(f"Paused. Repeat {COMMAND} setup to authorize again.")
        return
    if change.unchanged:
        ui.ok("Already configured. Nothing changed.")
    elif config is not None and not apply:
        ui.note("Preview only. Repeat with --apply to install.")
        return
    else:
        if select_endpoint and not grant:
            ui.note(
                "Apply to prepare these files. You’ll approve background startup separately."
            )
        if config is None and not grant and not ui.confirm("Apply these changes?"):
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
