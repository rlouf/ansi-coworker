"""Only the ansi transport is scripted. Run the actual listener to each barrier."""

import asyncio
import json
from contextlib import asynccontextmanager, closing, suppress

from fixture import Example
from test_runtime import TURN

from ansi_coworker.bridge import listener, state


class Scripted(Example):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.requests = asyncio.Queue()
        self.events = asyncio.Queue()
        self.acks = asyncio.Queue()
        self.cursor = 0
        self.keys = []
        self.markers = set()

    @asynccontextmanager
    async def worker(self):
        # Separate SQLite connections, just like the two production processes.
        with (
            state.channel(self.root, "listener") as sock,
            closing(state.connect(self.root)) as db,
        ):
            task = asyncio.create_task(listener.bridge(self.root, db, self, sock))
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    @property
    def namespace(self):
        return self

    async def list(self, path):
        self.assertEqual(path, "consumers")
        return list(self.markers)

    async def read(self, path):
        self.assertEqual(path, "consumers/ansi-linear/cursor")
        return json.dumps({"consumer": "ansi-linear", "cursor": self.cursor}).encode()

    async def records(self, path, *, after):
        self.assertEqual((path, after), ("journal/stream", self.cursor))
        while True:
            yield await self.events.get()

    async def call(self, path, record):
        if path.startswith("consumers/ansi-linear-pair-"):
            name = path.split("/")[1]
            self.assertEqual(record, {"cursor": 0})
            self.markers.add(name)
            return json.dumps({"consumer": name, "cursor": 0}).encode()
        if path == "journal/query":
            seq = record.get("after_cursor", self.cursor - 1) + 1
            return json.dumps({"cursor": seq, "id": f"event-{seq}"}).encode()
        self.assertEqual(path, "consumers/ansi-linear/ctl")
        self.assertEqual(record["cursor"], self.cursor + 1)
        self.cursor += 1
        self.acks.put_nowait(self.cursor)
        return await self.read("consumers/ansi-linear/cursor")

    async def publish(self, kind, payload, *, idempotency_key):
        self.assertEqual(idempotency_key, "linear:org:" + payload["request_id"])
        self.assertNotIn(idempotency_key, self.keys)
        self.keys.append(idempotency_key)
        self.requests.put_nowait((kind, payload))
        # This fixture only streams the consequences of a published input.
        return {"event_id": idempotency_key, "cursor": self.cursor}

    async def take(self, kind, thread="thread"):
        received, payload = await asyncio.wait_for(self.requests.get(), 3)
        self.assertEqual((received, payload["agent_session_id"]), (kind, thread))
        return payload

    async def emit(self, session, kind, cause, payload, source="ansi"):
        seq = self.cursor + 1
        event_id = f"event-{seq}"
        self.events.put_nowait(
            {
                "cursor": seq,
                "id": event_id,
                "type": kind,
                "source": source,
                "caused_by": cause,
                "session_id": session,
                "payload": payload,
            }
        )
        self.assertEqual(await asyncio.wait_for(self.acks.get(), 3), seq)
        return event_id

    async def complete(self, turn, output, *, wait=False, resume=False):
        key = turn["request_id"]
        cause = "linear:org:" + key
        if key.startswith("worker:"):
            session = "agent/packer/packing-" + key.removeprefix("worker:")
            kind, source = "packing.proposal", "agent:packer"
        else:
            session = "agent/liaison/linear-org-" + turn["issue_id"]
            kind, source = "liaison.update", "agent:liaison"
        if resume:
            cause = await self.emit(
                session,
                "runtime.wait.matched",
                cause,
                {
                    "event_type": "linear.reply",
                    "matched_event_id": cause,
                    "handle": "decision",
                    "messages": [{"event_id": cause}],
                },
            )
        result = {
            "publish_event_requests": [
                {"event_type": kind, "at": None, "payload": output}
            ]
        }
        if wait:
            (arm,) = TURN["wait_for"](turn)
            result["wait_requests"] = [
                {
                    "mode": "all",
                    "handle": "decision",
                    "arms": [
                        {"event_type": arm["type"], "where": arm["where"], "fields": {}}
                    ],
                }
            ]
        attempt = await self.emit(
            session, "runtime.attempt.completed", cause, {"result": result}
        )
        if wait:
            await self.emit(
                session, "runtime.wait.created", attempt, {"handle": "decision"}
            )
        await self.emit(session, kind, attempt, output, source)
