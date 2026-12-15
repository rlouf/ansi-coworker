"""Loopback HTTP receiver and durable agent activity writer."""

import asyncio
import json
import logging
import os
import random
import sqlite3
import time
from contextlib import closing, suppress
from dataclasses import replace

from aiohttp import ClientSession, ClientTimeout, web

from . import checkpoints, github, inbox, projects, specialist, state, workflow
from .linear import SOURCE, Config, Failure, Linear, Uncertain, authorize
from .webhooks import SessionDenied, accept, identifier, signed_json, verify

logger = logging.getLogger(__name__)

# Hold the head of each thread, and the head of the shared issue-edit queue,
# even when delayed or quarantined. Sleep until the earliest runnable deadline.
PENDING = """
SELECT q.* FROM delivery_queue q JOIN installation
WHERE access IS NOT NULL AND NOT q.held AND NOT EXISTS (
    SELECT 1 FROM delivery_queue prev WHERE prev.position < q.position
    AND (prev.thread=q.thread OR
         (q.edits_issue AND prev.edits_issue AND prev.issue=q.issue)))
ORDER BY q.due>?1, CASE WHEN q.due<=?1 THEN q.kind!='thought' END, q.due, q.position LIMIT 1
"""


async def git_source(linear, row):
    """Only grant a draft for the session creator's actual source comment."""
    db = linear.db
    install, source = json.loads(row["body"])
    text = None
    try:
        if install == linear.config.git_installation:
            data = await linear.graphql(
                await linear.access(), SOURCE, thread=row["thread"]
            )
            session = data["agentSession"]
            comment = session["sourceComment"]
            actor = db.execute(
                "SELECT actor FROM inbox WHERE request=?", (row["request"],)
            ).fetchone()[0]
            if (
                session["id"] == row["thread"]
                and session["issue"]["id"] == row["issue"]
                and session["issue"]["team"]["id"] == linear.config.team
                and comment["id"] == source
                and comment["user"]["id"] == session["creator"]["id"] == actor
            ):
                text = comment["body"]
    except (Failure, KeyError, TypeError):
        # A direct reply can still authorize a draft when a lookup fails.
        pass
    with state.transaction(db):
        if db.execute(
            "SELECT 1 FROM delivery_queue WHERE id=?", (row["id"],)
        ).fetchone():
            github.grant(db, row["request"], install, text)
            db.execute(
                "UPDATE outbox SET remote='checked',sent=? WHERE id=?",
                (time.time(), row["id"]),
            )


async def deliver(linear, row):
    db = linear.db
    if row["kind"] == "git.source":
        await git_source(linear, row)
    elif row["kind"].startswith("board."):
        await workflow.dispatch(linear, row)
    elif row["kind"] == "work_log":
        await checkpoints.dispatch(linear, row)
    else:
        await workflow.require_delivery(linear, row)
        if row["kind"].startswith("work."):
            await specialist.dispatch(linear, row)
        elif row["kind"] == "project.create":
            await projects.execute(linear, row)
        else:
            signal = (
                projects.selection(db, row["request"])
                if row["kind"] == "elicitation"
                else {}
            )
            remote = await linear.send(row, **signal)
            with state.transaction(db):
                state.finish_write(db, row)
                db.execute(
                    "UPDATE outbox SET remote=?,sent=?,problem=NULL WHERE id=?",
                    (remote, time.time(), row["id"]),
                )


def hold(db, row, reason):
    db.execute(
        "UPDATE outbox SET held=1,tries=tries+1,problem=? WHERE id=?",
        (reason, row["id"]),
    )
    logger.error(
        "Held delivery %s (%s). Inspect with ansi-coworker deliveries.",
        row["id"],
        reason,
    )


def failed(db, row, err):
    if not db.execute(
        "SELECT 1 FROM delivery_queue WHERE id=?", (row["id"],)
    ).fetchone():
        return
    if err.status == 401:
        db.execute("UPDATE installation SET expires=0")
    uncertain = state.pending(db, row)
    denied = err.status in (400, 403, 404)
    if not uncertain:
        if row["mode"] == "stop" and denied:
            inbox.retire(db, row["thread"])
            return
        if row["kind"] == "project.create" and (
            denied or (row["tries"] >= 3 and err.status != 429)
        ):
            projects.finish(db, row)
            return
    reason = "rate limited" if err.status == 429 else "provider unavailable"
    if uncertain:
        reason = "awaiting reconciliation"
    if denied or (row["tries"] >= 5 and err.status != 429):
        hold(db, row, "cannot verify write" if uncertain else "delivery failed")
        return
    limit = min(60, 2 ** min(6, row["tries"]))
    delay = max(err.retry_after, random.uniform(limit / 2, limit))
    db.execute(
        "UPDATE outbox SET tries=tries+1,due=?,problem=? WHERE id=?",
        (time.time() + delay, reason, row["id"]),
    )
    logger.warning("Retrying delivery %s in %.2fs (%s)", row["id"], delay, reason)


async def dispatch(linear, sock, root):
    db = linear.db
    while True:
        try:
            row = db.execute(PENDING, (time.time(),)).fetchone()
            if row is None or row["due"] > time.time():
                await state.wait(sock, row["due"] - time.time() if row else None)
                continue
            if row["tries"]:
                logger.info("Local retry timer due for delivery %s", row["id"])
            try:
                await deliver(linear, row)
            except Uncertain as err:
                hold(db, row, str(err))
            except Failure as err:
                failed(db, row, err)
            state.wake(root, "listener")
        except sqlite3.Error:
            logger.error("Activity store unavailable. Retrying.")
            await asyncio.sleep(1)


@web.middleware
async def storage_errors(request, handler):
    try:
        return await handler(request)
    except sqlite3.Error:
        raise web.HTTPServiceUnavailable() from None


def application(root, db, config, *, linear_only=False):
    app = web.Application(
        client_max_size=512 * 1024,
        middlewares=[storage_errors],
        handler_args={"auto_decompress": False},
    )
    linear = None

    async def services(_):
        nonlocal config, linear
        with state.channel(root, "writer") as sock:
            async with ClientSession(timeout=ClientTimeout(total=4)) as http:
                if config.github:
                    config = replace(config, github=await config.github.connected(http))
                with state.transaction(db):
                    inbox.withdraw(db, config.actors)
                    github.reconcile(db, config)
                state.wake(root, "listener")
                linear = Linear(db, config, http, root=root)
                await linear.bind_application()
                writer = asyncio.create_task(dispatch(linear, sock, root))
                try:
                    yield
                finally:
                    writer.cancel()
                    with suppress(asyncio.CancelledError):
                        await writer

    async def callback(request):
        try:
            await linear.install(
                request.query.get("state", ""), request.query.get("code", "")
            )
        except Failure:
            raise web.HTTPBadRequest(
                text="Installation failed. Start a new authorization."
            ) from None
        await linear.bind_application()
        state.wake(root, "writer")
        state.wake(root, "listener")
        return web.Response(
            text="Installed. You can close this tab.",
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    async def webhook(request):
        if request.headers.get("Content-Encoding", "identity") != "identity":
            raise web.HTTPUnsupportedMediaType()
        raw = await request.read()
        event = verify(raw, request.headers.get("Linear-Signature", ""), config.signing)
        try:
            accept(db, config, request.headers.get("Linear-Delivery"), event)
        except web.HTTPClientError as error:
            # Only a verified delivery can update diagnostics. Never keep
            # rejected payloads, actor IDs, headers or provider error text.
            if event.get("type") == "AgentSessionEvent":
                problem = "Check the session payload and delivery headers."
                if isinstance(error, SessionDenied):
                    problem = error.problem
                elif error.status == 413:
                    problem = "Try a shorter message on a new issue."
                db.execute(
                    "INSERT OR REPLACE INTO rejected_session VALUES(1,?,?,?)",
                    (time.time(), error.status, problem),
                )
            raise
        state.wake(root, "writer")
        state.wake(root, "listener")
        return web.Response()

    async def github_webhook(request):
        if request.headers.get("Content-Encoding", "identity") != "identity":
            raise web.HTTPUnsupportedMediaType()
        event = signed_json(
            await request.read(),
            request.headers.get("X-Hub-Signature-256", ""),
            config.github.signing,
            prefix="sha256=",
        )
        delivery = identifier(request.headers.get("X-GitHub-Delivery"))
        kind = request.headers.get("X-GitHub-Event", "")
        if kind == "ping":
            return web.Response()
        if kind == "check_run":
            if specialist and specialist.accept(db, config, delivery, event):
                state.wake(root, "writer")
        elif config.github.owner is None:
            raise web.HTTPServiceUnavailable()
        elif github.accept(db, config, kind, delivery, event):
            state.wake(root, "listener")
        return web.Response()

    app.cleanup_ctx.append(services)
    app.router.add_get("/oauth/callback", callback, allow_head=False)
    app.router.add_post("/webhooks/linear", webhook)
    if config.github and not linear_only:
        app.router.add_post("/webhooks/github", github_webhook)
    return app


async def uninstall(db, config):
    async with ClientSession(timeout=ClientTimeout(total=5)) as http:
        await Linear(db, config, http).uninstall()


def revoke(root, db, config):
    with state.channel(root, "writer"):
        try:
            asyncio.run(uninstall(db, config))
            state.wake(root, "listener")
        except Failure:
            raise ValueError(
                "Revocation failed. Check the installation in Linear before retrying."
            ) from None


async def configure_workflow(db, config, **options):
    async with ClientSession(timeout=ClientTimeout(total=10)) as http:
        await workflow.configure(Linear(db, config, http), **options)


def run(command, *, verbose=False, port=8787, **options):
    root, config = state.directory(), Config.load()
    with closing(state.connect(root)) as db:
        row = db.execute("SELECT client,team FROM installation").fetchone()
        if row and tuple(row) != (config.client, config.team):
            raise ValueError("use a separate state directory for each app and team")
        if command == "authorize":
            print(authorize(db, config))
        elif command == "workflow":
            with state.channel(root, "writer"):
                try:
                    asyncio.run(configure_workflow(db, config, **options))
                    state.wake(root, "listener")
                except Failure:
                    raise ValueError(
                        "Check the installed app and its access to the configured team."
                    ) from None
        elif command == "uninstall":
            revoke(root, db, config)
        else:
            if verbose:
                logging.basicConfig(level=logging.WARNING)
                logging.getLogger("ansi_coworker.bridge").setLevel(logging.INFO)
            # Each tunnel has a dedicated socket. Never forward to a different
            # service that might take over port 8787 when the receiver stops.
            socket = os.environ.get("ANSI_LINEAR_TUNNEL_SOCKET")
            if socket and socket not in (
                str(root / "public.sock"),
                str(root / "funnel.sock"),
            ):
                raise ValueError("Invalid tunnel socket.")
            address = (
                {"path": socket} if socket else {"host": "127.0.0.1", "port": port}
            )
            web.run_app(
                application(
                    root,
                    db,
                    config,
                    linear_only=bool(socket)
                    and os.getenv("ANSI_LINEAR_GITHUB_WEBHOOK") != "1",
                ),
                **address,
                access_log=None,
            )
