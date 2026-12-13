"""In-memory substitutes for Linear and the model. No live webhook endpoint."""

import hashlib
import hmac
import json
import secrets
from dataclasses import asdict, dataclass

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

    def sign(self, event: Event) -> tuple[bytes, str]:
        # Sign the fixture's normalized event, not a production webhook.
        raw = json.dumps(asdict(event), ensure_ascii=False).encode()
        return raw, hmac.new(self.secret, raw, hashlib.sha256).hexdigest()

    def create_activity(self, thread: str, kind: str, body: str) -> None:
        self.activities.append(Activity(thread, kind, body))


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
        elif event.payload["mode"] == "advice":
            kind = "response"
            body = "Nothing. The loop in packlist.py prints one line per item."
        else:
            self.waiting_for = event.thread
            kind = "question"
            body = "Should an empty JSON list print [] or nothing? I recommend []."

        self.linear.create_activity(thread, kind, body)
        self.seen.add(event.key)


def demo(settings: Settings) -> None:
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
    print("\nEnd of replay. No files changed or messages sent.")
