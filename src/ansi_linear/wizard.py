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

from . import host
from .host import require
from .install import Installation, private_file

FIELDS = {
    "endpoint": "Public HTTPS origin",
    "client_id": "OAuth client ID",
    "team_id": "Team UUID",
    "actor_ids": "Allowed human UUIDs, comma-separated",
    "client_secret": "OAuth client secret",
    "webhook_secret": "Webhook signing secret",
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
            raise ValueError(
                f"Use Copy ID in Linear for {field}. Expected a UUID."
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
    prompt = FIELDS[field] + " > "
    return hidden(prompt) if field in SECRETS else input(prompt)


def confirm(prompt):
    return input(prompt + " [y/N] ").strip().lower() in ("y", "yes")


def choose():
    print("\nWhich setting would you like to change?")
    for n, label in enumerate(FIELDS.values(), 1):
        print(f"  {n}  {label}")
    while True:
        choice = input("Number, or Enter to cancel > ").strip()
        if not choice:
            return []
        for n, field in enumerate(FIELDS, 1):
            if choice == str(n):
                return [field]
        print("Choose a number from the list.")


def endpoints(redirect):
    print(f"  Redirect URI   {redirect}")
    print(f"  Webhook URL    {redirect.removesuffix(CALLBACK)}/webhooks/linear")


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
        print(f"  Resuming with {len(changes)} saved answers.")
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
    if not fields:
        return {}
    print("  Ctrl-C pauses here. Completed answers are saved privately on this host.")
    if args.command == "setup":
        print("  Use your agent app in Linear's API settings. See docs/setup.md.")
    else:
        field = fields[0]
        print(
            f"  Current value is {describe(field, current.get(key(field), ''))}. Enter keeps it."
        )
    for field in fields:
        name = key(field)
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
                print(f"  {exc}")
                continue
            checkpoint()
        if field == "endpoint":
            endpoints(changes[name])
            print(
                "  Enable Agent session events, Issues, Permission changes and OAuth app revocation."
            )
            if select_endpoint:
                print(
                    "  In Linear workspace settings → API, create or edit an OAuth app for an agent."
                )
                print(
                    "  Name it ansi, upload assets/ansi.png and copy the two URLs above."
                )
                print(
                    "  Use Copy ID for the team and each person who may ask questions."
                )
                print("  Guide at https://linear.app/developers/agents")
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


def review(installation, current, changes):
    print("\n3  Review this installation")
    for title, target, _ in installation.resources():
        print(f"  {'Keep' if target.exists() else 'Create'}  {title}")
    for field, title in FIELDS.items():
        name = key(field)
        if name in changes:
            action = "Change" if current.get(name) else "Set"
            print(f"  {action}  {title} ({describe(field, changes[name])})")
    print("  Private settings in ~/.local/state/ansi-linear/receiver.env")
    print("  Keep the model profile, journal, existing grants and board settings.")


def configure(installation, args, config, select_endpoint=None):
    from .bridge.linear import Config

    installation.paths()
    original = (
        installation.receiver.read_text() if installation.receiver.exists() else ""
    )
    current = existing(original)
    print("\n2  Linear settings")
    if args.command == "configure":
        require(original, "Run ansi-linear setup first.")
    if config is not None:
        print("  Reading the unattended configuration.")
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
            "Settings already exist. Use ansi-linear configure to change them.",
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
    review(installation, current, changes)
    pending = any(not target.exists() for _, target, _ in installation.resources())
    if not pending and not changes:
        if config is None:
            installation.draft.unlink(missing_ok=True)
        print("  Already configured. Nothing changed.")
    elif config is not None and not args.apply:
        print("  Preview only. Repeat with --apply to install.")
        return
    else:
        if config is None and not confirm("Apply these changes?"):
            installation.draft.unlink(missing_ok=True)
            print("  Cancelled. Active settings are unchanged.")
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
            print("  Host prepared. Restart any running receiver to load changes.")
    if select_endpoint:
        return checked
    print("\n4  Connect Linear")
    endpoints(checked.redirect)
    print("  Follow docs/setup.md to authorize the app and start the two processes.")
    print("  OAuth, HTTPS routing and service startup remain separate steps.")


def run(args, checkout):
    require(
        not args.apply or args.config is not None,
        "Use --apply together with --config FILE.",
    )
    config = read_config(args.config) if args.config is not None else None
    if sys.platform != "linux":
        raise ValueError(
            "Use a Linux host with KVM. Run make demo for the offline example."
        )
    installation = Installation(checkout)
    if args.discard_draft:
        installation.paths()
        with locked(installation):
            installation.draft.unlink(missing_ok=True)
        print("Discarded unfinished answers. Active settings are unchanged.")
        return
    print("ansi-linear   /   " + args.command)
    print("\n1  Check this host")
    guided = (
        args.command == "setup"
        and config is None
        and not args.check
        and not args.prepare_only
        and sys.stdin.isatty()
    )
    if guided:
        from .prerequisites import prepare_tools

        installation.paths()
        prepare_tools(installation)
    if not installation.check(model=not guided):
        print("  See docs/setup.md for fixes. Run make demo for the offline example.")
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
