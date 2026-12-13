"""A repeatable conversation shared by the offline demo and the SDK client."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5


@dataclass(frozen=True)
class Settings:
    app_name: str
    team: str

    @classmethod
    def load(cls, root: Path) -> "Settings":
        path = root / "config/local.toml"
        if not path.exists():
            path = root / "config/example.toml"
        with path.open("rb") as file:
            values = tomllib.load(file)
        if set(values) != {"app_name", "team"}:
            raise ValueError(f"{path} must contain exactly app_name and team")
        name, team = values["app_name"], values["team"]
        if not isinstance(name, str) or not name.strip() or not name.isprintable():
            raise ValueError("app_name must be a non-empty display name")
        if not isinstance(team, str) or not re.fullmatch("[A-Z][A-Z0-9]*", team):
            raise ValueError("team must be an uppercase team key, e.g. DEMO")
        return cls(**values)


@dataclass(frozen=True)
class Event:
    type: str
    payload: dict[str, str]

    @property
    def key(self) -> str:
        return self.payload.get("activity_id", self.payload["request_id"])

    @property
    def thread(self) -> tuple[str, str, str]:
        p = self.payload
        return p["organization_id"], p["issue_id"], p["agent_session_id"]


def conversation(settings: Settings, run: str) -> dict[str, Event]:
    """Stable synthetic IDs let separate commands address the same thread."""
    namespace = uuid5(NAMESPACE_URL, f"ansi-linear/{settings.team}/{settings.app_name}")

    def uid(name: str) -> str:
        return str(uuid5(namespace, f"{run}/{name}"))

    shared = {
        "organization_id": str(namespace),
        "issue_id": uid("issue"),
        "actor_id": uid("human"),
    }
    question = {
        **shared,
        "request_id": uid("mention"),
        "agent_session_id": uid("advice-thread"),
        "mode": "advice",
        "body": f"@{settings.app_name} What does packlist.py print for an empty list?",
    }
    assignment = {
        **shared,
        "request_id": uid("assignment"),
        "agent_session_id": uid("task-thread"),
        "mode": "delegate",
        "body": "Add --json to the packing list. Preserve the existing text output.",
    }
    reply = {
        **assignment,
        "activity_id": uid("decision"),
        "body": "Print [] for an empty JSON list. Include a Unicode regression test.",
    }
    return {
        "question": Event("linear.request", question),
        "delegate": Event("linear.request", assignment),
        "reply": Event("linear.reply", reply),
    }
