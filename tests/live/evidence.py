"""Only fixed operation names, numeric timings and HTTP statuses leave the tests."""

import time
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import patch

from aiohttp import ClientSession

from ansi_coworker.bridge import linear

measurements = {}


def utc():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def milliseconds(seconds):
    return round(seconds * 1000, 2)


@contextmanager
def observe(test, *, clock=time.monotonic, simulated=False):
    """Trace the receiver's HTTP transport, including unexpected non-GraphQL calls."""
    request = ClientSession._request
    start = clock()
    trace = []
    measurements["receiver_http"] = {
        "start_utc": utc(),
        "clock": "simulated" if simulated else "monotonic",
        "events": trace,
    }

    def mark(name):
        trace.append({"at_ms": milliseconds(clock() - start), "event": name})

    async def traced(client, method, url, **options):
        if client is test.client.session:  # The test injecting the signed webhook
            return await request(client, method, url, **options)
        operation = "unexpected"
        if method == "POST" and str(url) == linear.API + "/oauth/token":
            operation = "refresh"
        elif (
            method == "POST"
            and str(url) == linear.API + "/graphql"
            and options["json"]["query"] == linear.ACTIVITY
        ):
            operation = "send"
        mark(operation)
        entry = trace[-1]
        response = await request(client, method, url, **options)
        entry["status"] = response.status
        return response

    with patch.object(ClientSession, "_request", traced):
        mark("idle")
        yield mark
        mark("end")
    test.assertEqual(
        [e["event"] for e in trace],
        ["idle", "webhook", "refresh", "send", "send", "send", "idle", "end"],
    )
    test.assertEqual(
        [e["status"] for e in trace if "status" in e], [200, 429, 200, 200]
    )
    test.assertEqual(test.calls[0], test.calls[1])
    test.assertEqual(
        [c["content"]["type"] for c in test.calls], ["thought", "thought", "response"]
    )
