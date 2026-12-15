"""In-memory substitutes for Linear and the model. No live webhook endpoint."""

import hashlib
import hmac
import json
import secrets
import shutil
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from ansi_coworker import worklog
from .sample import Event, Settings, conversation


@dataclass(frozen=True)
class Activity:
    thread: str
    kind: str
    body: str


class FakeLinear:
    def __init__(self):
        self.secret = secrets.token_bytes(32)
        self.activities: list[Activity] = []
        self.description = ""
        self.owned = None

    def sign(self, event: Event) -> tuple[bytes, str]:
        # Sign the fixture's normalized event, not a production webhook.
        raw = json.dumps(asdict(event), ensure_ascii=False).encode()
        return raw, hmac.new(self.secret, raw, hashlib.sha256).hexdigest()

    def create_activity(self, thread: str, kind: str, body: str) -> None:
        self.activities.append(Activity(thread, kind, body))

    def checkpoint(self, thread: str, data: dict[str, str]) -> None:
        section = worklog.render(data, f"https://example.test/threads/{thread}")
        updated = worklog.replace_section(self.description, self.owned, section)
        if updated is not None:
            self.description = updated
            self.owned = {"section": section, "digest": worklog.digest(section)}


class ScriptedWorker:
    """Only simulates the three sample turns. The real agent lives in workspace/."""

    def __init__(self, linear: FakeLinear):
        self.linear = linear
        self.seen: set[str] = set()
        self.waiting_for: tuple[str, str, str] | None = None

    def receive(self, raw: bytes, signature: str) -> None:
        expected = hmac.new(self.linear.secret, raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise ValueError("invalid fixture signature")
        event = Event(**json.loads(raw))
        if event.key in self.seen:
            return

        thread = event.payload["agent_session_id"]
        if event.type == "linear.reply":
            if self.waiting_for != event.thread:
                raise ValueError("reply does not match the waiting thread")
            self.waiting_for = None
            kind = "progress"
            body = "Resumed. I’ll test [] in JSON mode and preserve empty text output."
            self.linear.checkpoint(
                thread,
                {
                    "plan": "Keep text output unchanged and add optional JSON export.",
                    "decisions": event.payload["body"],
                    "evidence": "test_preserves_unicode covers text. JSON coverage is still missing.",
                    "next": "Add the empty-array and Unicode JSON regression tests.",
                },
            )
        elif event.payload["mode"] == "advice":
            kind = "response"
            body = "Nothing. The loop in packlist.py prints one line per item."
        else:
            self.waiting_for = event.thread
            kind = "question"
            body = "Should an empty JSON list print [] or nothing? I recommend []."
            self.linear.description = event.payload["body"]
            self.linear.checkpoint(
                thread,
                {
                    "plan": "Check the text tests and agree on the JSON contract.",
                    "decisions": "Empty JSON output is undecided.",
                    "evidence": "TASK.md requires preserving the current text output.",
                    "next": "Wait for the empty-list decision.",
                },
            )

        self.linear.create_activity(thread, kind, body)
        self.seen.add(event.key)


def reset(root: Path | None = None) -> None:
    """Back up and restore the disposable example."""
    root = root or Path.cwd()
    source = root / "examples/packing-list"
    target = root / "workspace/packing-list"
    if not source.is_dir() or not target.parent.is_dir():
        raise ValueError("run reset from the ansi-coworker checkout")
    if (
        target.parent.is_symlink()
        or target.is_symlink()
        or (root / ".state").is_symlink()
    ):
        raise ValueError("refusing to reset through a symlink")
    if target.exists():
        (root / ".state").mkdir(exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix="previous-", dir=root / ".state"))
        target.rename(backup / target.name)
        print(f"Previous copy saved under {backup}")
    shutil.copytree(
        source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    print(f"Ready in {target}")


def demo(settings: Settings | None = None) -> None:
    """Replay the sample conversation offline."""
    settings = settings or Settings.load(Path.cwd())
    linear = FakeLinear()
    worker = ScriptedWorker(linear)
    print(f"{settings.team}-1  ·  Packing list  ·  offline simulation")
    for step, event in conversation(settings, "offline").items():
        print(f"\nYou ({step})  {event.payload['body']}")
        worker.receive(*linear.sign(event))
        activity = linear.activities[-1]
        print(f"{settings.app_name} ({activity.kind})  {activity.body}")
        if worker.waiting_for:
            print("  Waiting for input in the task thread.")
        if linear.owned:
            print(f"\nIssue after {step}\n\n{linear.description}")
    print("\nEnd of replay. No files changed or messages sent.")
