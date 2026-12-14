"""Interactive and unattended configuration for the single-user quickstart."""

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
    "client_id": "Copy the client ID from your Linear OAuth app.",
    "team_id": "In Linear, use Copy ID on the team where ansi should work.",
    "actor_ids": (
        "Who can ask ansi to work? Use Copy ID on your Linear profile. "
        "Separate multiple user IDs with commas."
    ),
    "client_secret": "Copy the OAuth client secret. Your input will stay hidden.",
    "webhook_secret": "Copy the separate signing secret from the app’s Webhooks section.",
}
SECRETS = ("client_secret", "webhook_secret")
CALLBACK = "/oauth/callback"


def arguments(commands):
    for name, help_text in (
        ("setup", "prepare a new Linear installation or resume setup"),
        ("configure", "change settings for this installation"),
    ):
        parser = commands.add_parser(name, help=help_text)
        group = parser.add_mutually_exclusive_group()
        group.add_argument(
            "--check", action="store_true", help="check this host and exit"
        )
        group.add_argument(
            "--config", type=Path, help="preview a TOML file without prompting"
        )
        group.add_argument(
            "--discard-draft",
            action="store_true",
            help="forget unfinished answers only",
        )
        if name == "configure":
            group.add_argument("--only", choices=FIELDS, help="prompt for one setting")
        else:
            group.add_argument(
                "--github",
                action="store_true",
                help="connect or change GitHub for an existing Linear installation",
            )
            group.add_argument(
                "--prepare-only",
                action="store_true",
                help="prepare files for manual startup",
            )
        parser.add_argument(
            "--apply", action="store_true", help="apply --config without prompting"
        )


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
    prompt = ui.prompt(FIELDS[field] + " > ")
    return hidden(prompt) if field in SECRETS else input(prompt)


def confirm(prompt):
    return input(ui.prompt(prompt + " [y/N] ")).strip().lower() in ("y", "yes")


def choose():
    ui.heading("Which setting would you like to change?")
    for n, label in enumerate(FIELDS.values(), 1):
        ui.choice(n, label)
    while True:
        choice = input(ui.prompt("Number, or Enter to cancel > ")).strip()
        if not choice:
            return []
        for n, field in enumerate(FIELDS, 1):
            if choice == str(n):
                return [field]
        ui.warn("Choose a number from the list.")


def endpoints(redirect):
    ui.value("Redirect URI", redirect)
    ui.value("Webhook URL", redirect.removesuffix(CALLBACK) + "/webhooks/linear")


def app_instructions(redirect):
    ui.heading("In Linear  →  Workspace settings  →  API")
    ui.note("Create or edit the OAuth app for your agent. Name it ansi.")
    ui.note("Use assets/ansi.png for its icon.")
    ui.note("Copy both addresses into the app and enable webhooks.")
    print()
    endpoints(redirect)
    ui.heading("Webhook events")
    ui.note(
        "Select Agent session events, Issues and Permission changes. "
        "Keep OAuth app revocation enabled, then save the app."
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
    elif args.command == "configure":
        fields = [args.only] if args.only else choose()
    else:
        fields = [field for field in FIELDS if not current.get(key(field))]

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
    if not fields:
        return {}
    if args.command == "configure":
        field = fields[0]
        ui.note(
            f"Current value is {describe(field, current.get(key(field), ''))}. Enter keeps it."
        )
    for field in fields:
        name = key(field)
        if name not in changes and field in HINTS:
            print()
            ui.note(HINTS[field])
        while name not in changes:
            try:
                raw = read_answer(field)
                if not raw and current.get(name):
                    return {}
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


def review(installation, current, changes, *, guided=False):
    ui.section("Review this installation", 3 if guided else None)
    ui.heading("On this computer")
    for title, target, _ in installation.resources():
        action = (
            ui.style("Keep  ", "2") if target.exists() else ui.style("Create", "32")
        )
        print(f"  {action}  {title}")
    if changes:
        ui.heading("Linear settings")
        ui.rows(
            [
                (
                    label + (" (change)" if current.get(key(f)) else ""),
                    describe(f, changes[key(f)]),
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
    review(installation, current, changes, guided=bool(select_endpoint))
    pending = any(not target.exists() for _, target, _ in installation.resources())
    if not pending and not changes:
        if config is None:
            installation.draft.unlink(missing_ok=True)
        ui.ok("Already configured. Nothing changed.")
    elif config is not None and not args.apply:
        ui.note("Preview only. Repeat with --apply to install.")
        return
    else:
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
            save(installation.receiver, render(original, changes))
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
    ui.banner("Setup" if args.command == "setup" else "Settings")
    if guided:
        ui.note("Connect one Linear team, then optionally add GitHub.")
        ui.note(
            "Ctrl-C pauses setup. Your answers are saved privately on this computer."
        )
    ui.section("Host and model" if guided else "Check this host", 1 if guided else None)
    if guided:
        from .prerequisites import prepare_tools

        installation.paths(confirm_profile=confirm)
        prepare_tools(installation)
    if not installation.check(model=not guided):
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
