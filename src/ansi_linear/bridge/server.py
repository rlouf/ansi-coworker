"""Loopback HTTP receiver and durable agent activity writer."""

import asyncio
import logging
import sqlite3
import time
from contextlib import closing, suppress
from dataclasses import replace

from aiohttp import ClientSession, ClientTimeout, web

from . import checkpoints, drafts, github, patches, projects, state, workflow
from .linear import Config, Failure, Linear, authorize
from .webhooks import accept, identifier, signed_json, verify

logger = logging.getLogger(__name__)

# A failing receipt must not block other sessions. Keep answers behind their
# thread's receipt even when the answer finishes before the HTTP request.
PENDING = """
SELECT o.*, i.thread, i.mode FROM outbox o JOIN deliverable i USING(request) JOIN installation
WHERE o.remote IS NULL AND access IS NOT NULL
AND (o.kind='thought' OR NOT EXISTS (
    SELECT 1 FROM outbox prev JOIN deliverable p USING(request)
    WHERE p.thread=i.thread AND prev.remote IS NULL
    AND (prev.kind='thought' OR prev.rowid<o.rowid)))
ORDER BY o.due>?, o.kind!='thought', o.due, o.rowid LIMIT 1
"""


async def dispatch(linear, sock, root):
    db = linear.db
    while True:
        try:
            row = db.execute(PENDING, (time.time(),)).fetchone()
            if row is None or row["due"] > time.time():
                await state.wait(sock, row["due"] - time.time() if row else None)
                continue
            project = row["kind"] == "project.create"
            try:
                if row["kind"].startswith("board."):
                    await workflow.dispatch(linear, row)
                    state.wake(root, "listener")
                    continue
                if row["kind"] == "work_log":
                    await checkpoints.dispatch(linear, row)
                    state.wake(root, "listener")
                    continue
                if not await workflow.permits_delivery(linear, row):
                    state.wake(root, "listener")
                    continue
                if row["kind"].startswith("work."):
                    await patches.dispatch(linear, row)
                    state.wake(root, "listener")
                    continue
                if project:
                    await projects.execute(linear, row)
                    continue
                signal = (
                    projects.selection(db, row["request"])
                    if row["kind"] == "elicitation"
                    else {}
                )
                remote = await linear.send(row, **signal)
            except Failure as err:
                if not db.execute(
                    "SELECT 1 FROM deliverable WHERE request=?", (row["request"],)
                ).fetchone():
                    continue
                if row["mode"] == "stop" and err.status in (400, 403, 404):
                    db.execute(
                        "UPDATE inbox SET mode='withdrawn' WHERE request=?",
                        (row["request"],),
                    )
                    continue
                if project:
                    if err.status in (400, 403, 404) or row["tries"] >= 3:
                        projects.finish(db, row)
                        continue
                    if err.status == 401:
                        db.execute("UPDATE installation SET expires=0")
                logger.warning(
                    "Linear delivery failed. Retrying with the same operation ID."
                )
                db.execute(
                    "UPDATE outbox SET tries=tries+1,due=? WHERE id=?",
                    (time.time() + 2 ** min(6, row["tries"]), row["id"]),
                )
            else:
                db.execute(
                    "UPDATE outbox SET remote=?,sent=? WHERE id=?",
                    (remote, time.time(), row["id"]),
                )
        except sqlite3.Error:
            logger.error("Activity store unavailable. Retrying.")
            await asyncio.sleep(1)


@web.middleware
async def storage_errors(request, handler):
    try:
        return await handler(request)
    except sqlite3.Error:
        raise web.HTTPServiceUnavailable() from None


def application(root, db, config):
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
                github.reconcile(db, config)
                state.wake(root, "listener")
                linear = Linear(db, config, http, root=root)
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
        accept(db, config, request.headers.get("Linear-Delivery"), event)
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
            if drafts.accept(db, config, delivery, event):
                state.wake(root, "writer")
        elif config.github.owner is None:
            raise web.HTTPServiceUnavailable()
        elif github.accept(db, config, kind, delivery, event):
            state.wake(root, "listener")
        return web.Response()

    app.cleanup_ctx.append(services)
    app.router.add_get("/oauth/callback", callback, allow_head=False)
    app.router.add_post("/webhooks/linear", webhook)
    if config.github:
        app.router.add_post("/webhooks/github", github_webhook)
    return app


async def uninstall(db, config):
    async with ClientSession(timeout=ClientTimeout(total=5)) as http:
        await Linear(db, config, http).uninstall()


async def configure_workflow(db, config, args):
    async with ClientSession(timeout=ClientTimeout(total=10)) as http:
        await workflow.configure(Linear(db, config, http), args)


def run(args):
    root, config = state.directory(), Config.load()
    with closing(state.connect(root)) as db:
        row = db.execute("SELECT client,team FROM installation").fetchone()
        if row and tuple(row) != (config.client, config.team):
            raise ValueError("use a separate state directory for each app and team")
        if args.command == "authorize":
            print(authorize(db, config))
        elif args.command == "workflow":
            with state.channel(root, "writer"):
                try:
                    asyncio.run(configure_workflow(db, config, args))
                    state.wake(root, "listener")
                except Failure:
                    raise ValueError(
                        "Check the installed app and its access to the configured team."
                    ) from None
        elif args.command == "uninstall":
            with state.channel(root, "writer"):
                try:
                    asyncio.run(uninstall(db, config))
                    state.wake(root, "listener")
                except Failure:
                    raise ValueError(
                        "revocation failed. Check the installation in Linear."
                    ) from None
        else:
            web.run_app(
                application(root, db, config),
                host="127.0.0.1",
                port=args.port,
                access_log=None,
            )
