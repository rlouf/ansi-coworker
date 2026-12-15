"""Pair a private bridge store with one ansi journal before replay or dispatch."""

import json

# Renaming this consumer would replay old events on upgrade. A separate named
# cursor at zero records ownership even before the first event is published.
CONSUMER = "ansi-linear"
PAIR_PREFIX = CONSUMER + "-pair-"
RESTORE = (
    "The Coworker store and ansi journal do not match. Stop both services "
    "and restore the matching pair of backups. Do not reset the cursor."
)


class Mismatch(ConnectionError):
    """The journal cannot account for already committed local work."""


def cursor_value(receipt, name=CONSUMER):
    try:
        result = json.loads(receipt)
        value = result["cursor"]
        if result["consumer"] == name and type(value) is int and value >= 0:
            return value
    except (ValueError, KeyError, TypeError):
        pass
    raise ConnectionError("Invalid ansi consumer checkpoint")


async def acknowledge(namespace, cursor, name=CONSUMER):
    receipt = await namespace.call(f"consumers/{name}/ctl", {"cursor": cursor})
    if cursor_value(receipt, name) != cursor:
        raise ConnectionError("Unexpected ansi consumer checkpoint")


async def record(namespace, **filters):
    data = await namespace.call("journal/query", {**filters, "limit": 1})
    if not data.strip():
        return 0, None
    try:
        event = json.loads(data)
        seq, key = event["cursor"], event["id"]
        if type(seq) is int and seq > 0 and isinstance(key, str) and key:
            return seq, key
    except (ValueError, KeyError, TypeError):
        pass
    raise ConnectionError("Invalid ansi journal record")


async def journal_head(namespace):
    seq, _ = await record(namespace, newest_first=True)
    return seq


def remember(db, seq, key):
    """Save evidence in the same transaction as the input receipt or cursor."""
    db.execute("UPDATE journal_binding SET seq=?,event=? WHERE seq<?", (seq, key, seq))


async def markers(namespace):
    return {n for n in await namespace.list("consumers") if n.startswith(PAIR_PREFIX)}


async def resume(db, namespace):
    """Validate before draining even one request. A lost acknowledgement is safe."""
    cursor = cursor_value(await namespace.read(f"consumers/{CONSUMER}/cursor"))
    local = db.execute("SELECT seq FROM checkpoint").fetchone()[0]
    binding = db.execute("SELECT * FROM journal_binding").fetchone()
    if cursor > local:
        raise Mismatch(RESTORE)

    name = PAIR_PREFIX + binding["identity"]
    found = await markers(namespace)
    if found != {name} and (found or binding["confirmed"]):
        raise Mismatch(RESTORE)

    # Also detect a rollback or divergent copy of the *same* installation.
    # An input can already have a durable receipt ahead of the stream cursor.
    seq = max(local, binding["seq"])
    key = None
    if seq:
        position, key = await record(namespace, after_cursor=seq - 1)
        if position != seq or (binding["seq"] == seq and key != binding["event"]):
            raise Mismatch(RESTORE)

    if not binding["confirmed"]:
        # Pre-pairing installations can have a published input at cursor zero
        # or a different journal with an equally long history.
        last = db.execute(
            "SELECT event FROM inbox WHERE event IS NOT NULL ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if last:
            from ansi import ProtocolError

            try:
                event = json.loads(await namespace.read("journal/events/" + last[0]))
                position, previous = event["cursor"], event["id"]
            except (ProtocolError, FileNotFoundError, ValueError, KeyError, TypeError):
                raise Mismatch(RESTORE) from None
            if previous != last[0] or type(position) is not int or position < 1:
                raise Mismatch(RESTORE)
            if position > seq:
                seq, key = position, previous

        # The local identity was committed before the first remote call. If
        # ctl or its receipt is lost, the same name is safe to retry.
        if not found:
            await acknowledge(namespace, 0, name)
            if await markers(namespace) != {name}:
                raise Mismatch(RESTORE)
    if not binding["confirmed"] or binding["blocked"]:
        db.execute(
            "UPDATE journal_binding SET confirmed=1,blocked=0,seq=?,event=?", (seq, key)
        )
    return cursor
