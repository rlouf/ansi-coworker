"""Interactive and unattended configuration for the single-user quickstart."""

import asyncio
import getpass
import hashlib
import json
import os
import re
import shlex
import sqlite3
import sys
import tempfile
import tomllib
import warnings
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

import click

from . import bootstrap, host, ui
from .host import require
from .install import Installation, private_file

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
SECRETS = ("client_secret", "webhook_secret")
CALLBACK = "/oauth/callback"


def key(field):
    return "LINEAR_REDIRECT_URI" if field == "endpoint" else "LINEAR_" + field.upper()


def describe(field, value):
    if field in SECRETS:
        return "hidden"
    if field == "endpoint":
        return value.removesuffix(CALLBACK)
    return ", ".join("…" + item[-6:] for item in value.split(","))


def validate(field, value):
    if field == "actor_ids" and isinstance(value, list):
        require(
            all(isinstance(v, str) for v in value),
            "Use a list of human UUIDs for actor_ids.",
        )
        value = ",".join(value)
    require(
        isinstance(value, str) and value.strip() and value.isprintable(),
        f"Supply a non-empty, single-line value for {field}.",
    )
    value = value.strip()
    if field == "endpoint":
        # A plain origin keeps credentials, paths and query strings out of previews.
        value = value.removesuffix("/").lower()
        label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        require(
            len(value) <= 261
            and re.fullmatch(rf"https://(?:{label}\.)+{label}", value),
            "Use a public HTTPS origin such as https://ansi.example.org without a path.",
        )
        return value + CALLBACK
    if field == "client_id":
        require(
            value != "REPLACE_WITH_CLIENT_ID"
            and re.fullmatch(r"[A-Za-z0-9._-]+", value),
            "Copy the OAuth client ID from Linear.",
        )
    if field in ("team_id", "actor_ids"):
        items = (
            [v.strip().lower() for v in value.split(",")]
            if field == "actor_ids"
            else [value.lower()]
        )
        try:
            if any(str(UUID(v)) != v for v in items):
                raise ValueError
        except ValueError:
            source = "the team" if field == "team_id" else "each user’s profile"
            raise ValueError(
                f"Expected a UUID. Use Copy ID on {source} in Linear."
            ) from None
        return ",".join(dict.fromkeys(items))
    return value


def read_config(path):
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError(
            "Cannot read setup TOML. Check the path and syntax in config/setup.toml.example."
        ) from None
    rotate = data.pop("rotate_secrets", False)
    require(isinstance(rotate, bool), "Use true or false for rotate_secrets.")
    require(
        data.keys() <= FIELDS.keys() - set(SECRETS),
        "Unknown setup setting. Follow config/setup.toml.example and keep secrets in the environment.",
    )
    require(data or rotate, "Supply at least one setup setting.")
    return {key(f): validate(f, v) for f, v in data.items()}, rotate


def existing(text):
    """Read literal values without executing a shell or sourcing user code."""
    values = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, sep, raw = line.partition("=")
        message = "Use one literal KEY=value per line in receiver.env. Preserve a private backup before editing."
        require(
            sep and re.fullmatch(r"[A-Z][A-Z0-9_]*", name) and name not in values,
            message,
        )
        try:
            words = shlex.split(raw)
        except ValueError:
            raise ValueError(message) from None
        require(len(words) <= 1, message)
        value = words[0] if words else ""
        require(
            raw == shlex.quote(value)
            or raw == ""
            or (raw in (f"'{value}'", f'"{value}"') and not re.search(r"[$`\\]", raw)),
            message,
        )
        values[name] = value
    return values


def render(original, updates):
    remaining = dict(updates)
    lines = []
    for line in original.splitlines():
        name = line.partition("=")[0]
        if name in remaining:
            line = f"{name}={shlex.quote(remaining.pop(name))}"
        lines.append(line)
    lines.extend(f"{k}={shlex.quote(v)}" for k, v in remaining.items())
    return "\n".join(lines) + "\n"


def save(path, text):
    """Never truncate a live env file or leave a partially written checkpoint."""
    private_file(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def locked(installation):
    import fcntl

    fd = None
    previous = os.umask(0o077)
    try:
        installation.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(installation.state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another setup is running. Finish it first.") from None
        yield
    finally:
        os.umask(previous)
        if fd is not None:
            os.close(fd)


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
    draft = installation.draft
    base = hashlib.sha256(original.encode()).hexdigest()
    changes = {}
    if draft.exists():
        try:
            saved = json.loads(draft.read_text())
            fields, changes = saved["fields"], saved["changes"]
            require(
                isinstance(fields, list)
                and all(f in FIELDS for f in fields)
                and isinstance(changes, dict)
                and changes.keys() <= {key(f) for f in fields}
                and all(
                    isinstance(v, str) and v.isprintable() for v in changes.values()
                ),
                "Invalid draft. Use --discard-draft to begin again.",
            )
            require(
                saved["command"] == args.command
                and (not getattr(args, "only", None) or fields == [args.only]),
                "Resume the original command or use --discard-draft.",
            )
            if saved["base"] != base:
                require(
                    changes.items() <= current.items(),
                    "receiver.env changed during setup. Review it and use --discard-draft.",
                )
                draft.unlink()
                return {}
        except (KeyError, TypeError, json.JSONDecodeError):
            raise ValueError(
                "Unreadable setup draft. Use --discard-draft to begin again."
            ) from None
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

    def checkpoint():
        save(
            draft,
            json.dumps(
                {
                    "command": args.command,
                    "base": base,
                    "fields": fields,
                    "changes": changes,
                }
            ),
        )

    if select_endpoint:
        name = key("endpoint")
        previous = changes.get(name, current.get(name))
        redirect = select_endpoint(previous)
        if redirect != previous:
            if "endpoint" not in fields:
                fields.insert(0, "endpoint")
            changes[name] = redirect
            checkpoint()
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
            checkpoint()
        if field == "endpoint":
            app_instructions(changes[name])
    return changes


def unattended(current, config):
    updates, rotate = config
    for field in FIELDS.keys() - set(SECRETS):
        require(
            updates.get(key(field)) or current.get(key(field)),
            f"Set {field} in the setup TOML file.",
        )
    for field in SECRETS:
        name = key(field)
        if rotate or not current.get(name):
            require(
                os.getenv(name), f"Supply {name} via the receiver's secret manager."
            )
            updates[name] = validate(field, os.environ[name])
    return updates


def review(installation, current, changes, *, guided=False, grant=None):
    ui.section("Review this installation", 3 if guided else None)
    ui.heading("On this computer")
    for title, target, _ in installation.resources():
        ui.resource(title, exists=target.exists())
    if changes:
        ui.heading("Linear settings")
        ui.rows(
            [
                (
                    (
                        {"team_id": "Team", "actor_ids": "Allowed people"}.get(f, label)
                        if grant
                        else label
                    )
                    + (" (change)" if current.get(key(f)) else ""),
                    ", ".join(grant.names[item] for item in changes[key(f)].split(","))
                    if grant and f in ("actor_ids", "team_id")
                    else describe(f, changes[key(f)]),
                )
                for f, label in FIELDS.items()
                if key(f) in changes
            ]
        )
    ui.heading("Private files")
    ui.rows(
        [
            ("Settings", str(installation.receiver)),
            ("Sessions", str(installation.journal)),
        ]
    )
    if grant:
        ui.note(
            "Applying saves the Linear grant and restricts access to these people. No agent starts until you approve startup."
        )
    else:
        ui.note("Your model profile, grants and board settings stay in place.")
    print()


def configure(installation, args, config, select_endpoint=None):
    from .bridge.linear import Config

    installation.paths()
    original = (
        installation.receiver.read_text() if installation.receiver.exists() else ""
    )
    current = existing(original)
    ui.section("Linear settings", 2 if select_endpoint else None)
    if args.command == "configure":
        require(original, "Run ansi-coworker setup first.")
    if config is not None:
        ui.note("Reading the unattended configuration.")
        require(
            not installation.draft.exists(),
            "Resume the saved interview first or use --discard-draft.",
        )
        updates = unattended(current, config)
    else:
        updates = interview(installation, args, current, original, select_endpoint)
        if args.command == "configure" and not updates:
            return
    grant = None
    if select_endpoint and not current and key("team_id") not in updates:
        from . import directory

        grant = asyncio.run(directory.discover(installation, updates))
        updates[key("team_id")] = grant.team
        updates[key("actor_ids")] = ",".join(
            uid for uid in grant.names if uid != grant.team
        )
    changes = {k: v for k, v in updates.items() if current.get(k) != v}
    if args.command == "setup":
        require(
            not any(
                current.get(name)
                for name in changes
                if not (select_endpoint and name == key("endpoint"))
            ),
            "Settings already exist. Use ansi-coworker configure to change them.",
        )
    values = current | changes
    try:
        checked = Config.load(values)
        require(
            checked.secret != checked.signing,
            "Use distinct client and webhook secrets.",
        )
        host.binding(installation.state, checked, values)
    except ValueError as exc:
        if config is None and installation.draft.exists():
            if args.command == "configure":
                # The single proposed edit was invalid. Let the next run ask again.
                installation.draft.unlink()
            else:
                raise ValueError(
                    f"{exc}. Use --discard-draft to re-enter settings."
                ) from None
        raise
    except sqlite3.Error:
        raise ValueError(
            "Check the existing receiver database before changing settings."
        ) from None
    review(installation, current, changes, guided=bool(select_endpoint), grant=grant)
    pending = any(not target.exists() for _, target, _ in installation.resources())
    if not pending and not changes:
        if config is None:
            installation.draft.unlink(missing_ok=True)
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
            installation.draft.unlink(missing_ok=True)
            ui.note("Cancelled. Active settings are unchanged.")
            return
        installation.prepare()
        if changes:
            require(
                (
                    installation.receiver.read_text()
                    if installation.receiver.exists()
                    else ""
                )
                == original,
                "receiver.env changed. Review it before retrying.",
            )

            def write_settings():
                save(installation.receiver, render(original, changes))

            if grant:
                grant.activate(installation, checked, write_settings)
            else:
                write_settings()
        installation.draft.unlink(missing_ok=True)
        if not select_endpoint:
            ui.ok("Host prepared. Restart any running receiver to load changes.")
    if select_endpoint:
        return checked
    ui.section("Connect Linear")
    endpoints(checked.redirect)
    ui.note("Follow docs/setup.md to authorize the app and start the two processes.")


def run(args, checkout):
    require(
        not args.apply or args.config is not None,
        "Use --apply together with --config FILE.",
    )
    config = read_config(args.config) if args.config is not None else None
    bootstrap.tools()  # Reject unsupported hosts before prompting for credentials.
    installation = Installation(checkout)
    if args.discard_draft:
        installation.paths()
        with locked(installation):
            installation.draft.unlink(missing_ok=True)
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
        from . import control, managed

        installation.paths(confirm_profile=confirm if guided else None)
        connected = False
        if (installation.state / "bridge.sqlite").exists():
            with managed.database(installation) as db:
                connected = managed.authorized(db)
        if guided or connected:
            ui.banner("Setup" if guided else "Settings")
            with locked(installation):
                control.dashboard(installation)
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
    checks = tuple(installation.checks(model=not guided))
    if args.check and installation.receiver.exists() and all(ok for _, ok, _ in checks):
        from . import control

        control.display(installation, control.inspect(installation, checks=checks))
        return
    if not ui.report(checks):
        ui.note("See docs/setup.md for fixes. Run make demo for the offline example.")
        if (
            config is None
            and not args.check
            and sys.stdin.isatty()
            and confirm("Run the offline example now?")
        ):
            from .demo import demo
            from .sample import Settings

            demo(Settings.load(checkout))
        raise SystemExit(1)
    if args.check:
        return
    if config is not None and not args.apply:
        configure(installation, args, config)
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
            configure(installation, args, config)
