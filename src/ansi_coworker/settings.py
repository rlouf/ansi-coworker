"""Literal host settings, private writes and the installation lock."""

import hashlib
import json
import os
import re
import shlex
import tempfile
import tomllib
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from .bootstrap import RESOURCES
from .host import private_file, require

FIELDS = (
    "endpoint",
    "client_id",
    "team_id",
    "actor_ids",
    "client_secret",
    "webhook_secret",
)
SECRETS = ("client_secret", "webhook_secret")
CALLBACK = "/oauth/callback"


def key(field):
    return "LINEAR_REDIRECT_URI" if field == "endpoint" else "LINEAR_" + field.upper()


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
    example = RESOURCES / "config/setup.toml.example"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError(
            f"Cannot read setup TOML. Check the path and syntax in {example}."
        ) from None
    rotate = data.pop("rotate_secrets", False)
    require(isinstance(rotate, bool), "Use true or false for rotate_secrets.")
    require(
        data.keys() <= set(FIELDS) - set(SECRETS),
        f"Unknown setup setting. Follow {example} and keep secrets in the environment.",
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

    # A CLI interview can hold the lock across several approved plans.
    import threading

    owner = threading.get_ident()
    if getattr(installation, "_lock_owner", None) == owner:
        yield
        return
    fd = None
    previous = os.umask(0o077)
    try:
        installation.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(installation.state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another setup is running. Finish it first.") from None
        installation._lock_owner = owner
        try:
            yield
        finally:
            del installation._lock_owner
    finally:
        os.umask(previous)
        if fd is not None:
            os.close(fd)


def unattended(current, config):
    values, rotate = config
    updates = values.copy()
    for field in set(FIELDS) - set(SECRETS):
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


def discard(path):
    path.unlink(missing_ok=True)


class Draft:
    """Resumable answers are separate from the receiver's approved settings."""

    def __init__(self, path, command, original):
        self.path = path
        self.command = command
        self.repair = False
        self.base = hashlib.sha256(original.encode()).hexdigest()

    def resume(self, current, only=None):
        private_file(self.path)
        if not self.path.exists():
            return None
        try:
            saved = json.loads(self.path.read_text())
            self.repair = saved.get("repair") is True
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
                saved["command"] == self.command and (not only or fields == [only]),
                "Resume the original command or use --discard-draft.",
            )
            if saved["base"] != self.base:
                require(
                    changes.items() <= current.items(),
                    "receiver.env changed during setup. Review it and use --discard-draft.",
                )
                self.clear()
                return [], {}
        except (KeyError, TypeError, json.JSONDecodeError):
            raise ValueError(
                "Unreadable setup draft. Use --discard-draft to begin again."
            ) from None
        return fields, changes

    def checkpoint(self, fields, changes):
        save(
            self.path,
            json.dumps(
                {
                    "repair": self.repair,
                    "command": self.command,
                    "base": self.base,
                    "fields": fields,
                    "changes": changes,
                }
            ),
        )

    def clear(self):
        discard(self.path)
