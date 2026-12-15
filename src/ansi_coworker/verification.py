"""Independent connection probes. A probe cannot approve or apply changes."""

import asyncio
import sqlite3

from aiohttp import ClientError

from . import directory, github_connection, host, managed, manifest, routing, settings
from .bridge import health
from .github_app import GitHubError, api
from .host import require
from .install import Check, Probe


def _services(current):
    require(not current.stale, "Reload the saved receiver settings in setup.")
    target = current.target
    with managed.database(target) as db:
        result = asyncio.run(health.snapshot(db, target.state))
    require(not result["alerts"], ", ".join(result["alerts"]))


def _https(current):
    require(
        current.config and current.receiver and not current.expired,
        "Start the receiver or renew the tunnel.",
    )
    routing.verify(
        current.target,
        current.config.redirect,
        active=True,
        feedback=bool(current.github and current.github.signing),
    )


def _linear(current):
    require(current.authorized and current.config, "Authorize Linear first.")
    asyncio.run(directory.installed(current.target, current.config))
    return "Team access confirmed. Test a conversation in Linear to verify delivery."


def _github(current):
    gh = current.github
    require(gh, "Connect GitHub first.")
    if gh.app:
        owner, count = github_connection.verify_app(gh.app, current.target.workspace)
        require(owner["login"] + "/*" == gh.repo, "The GitHub App owner changed.")
        return f"{gh.repo} · {count} repositories"
    asyncio.run(github_connection.verify_account(gh.repo, gh.token))
    return gh.repo


class WrongWebhook(ValueError):
    """The registered URL differs from the intended endpoint."""


def _feedback(current):
    gh = current.github
    require(
        gh and gh.signing and gh.app and current.config,
        "Connect a GitHub App with feedback first.",
    )
    redirect = current.config.redirect
    expected = redirect.removesuffix(settings.CALLBACK) + "/webhooks/github"
    auth = gh.app.jwt()
    hook = api(auth, "/app/hook/config")
    require(isinstance(hook, dict), "Check the GitHub App webhook settings.")
    if hook.get("url") != expected:
        raise WrongWebhook("Update the GitHub App webhook URL in setup.")
    app = api(auth, "/app")
    require(
        isinstance(app, dict)
        and isinstance(app.get("events"), list)
        and set(manifest.EVENTS).issubset(app["events"]),
        "Enable issue comments, PR review comments and PR reviews on the GitHub App.",
    )


def _signature(current):
    gh = current.github
    require(
        gh
        and gh.signing
        and current.config
        and current.receiver
        and not current.expired
        and not current.stale,
        "Enable GitHub feedback and start the receiver first.",
    )
    require(
        asyncio.run(routing.github_ping(current.config.redirect, gh.signing)),
        "Check your public GitHub webhook route.",
    )


def verify(current, *, only=None, probe_model=False) -> tuple[Check, ...]:
    """Collect every requested result, including failures, without writing state."""
    if not current.storage.ok:
        return (current.storage,)
    probes = {
        Probe.PROFILE: lambda snapshot: host.model(False, snapshot.target.ansi),
        Probe.MODEL: lambda snapshot: host.model(True, snapshot.target.ansi),
        Probe.SERVICES: _services,
        Probe.HTTPS: _https,
        Probe.LINEAR: _linear,
        Probe.GITHUB: _github,
        Probe.FEEDBACK: _feedback,
        Probe.SIGNATURE: _signature,
    }
    if only is None:
        only = [Probe.SERVICES, Probe.HTTPS, Probe.LINEAR]
        if probe_model:
            only.insert(0, Probe.MODEL)
        if current.github:
            only.append(Probe.GITHUB)
            if current.github.signing:
                if current.github.app:
                    only.append(Probe.FEEDBACK)
                only.append(Probe.SIGNATURE)
    results = []
    for name in dict.fromkeys(only):
        try:
            detail = probes[name](current)
        except WrongWebhook as exc:
            results.append(Check(name, False, str(exc), repair="update_hook"))
        except (ValueError, GitHubError) as exc:
            results.append(Check(name, False, str(exc)))
        except (
            ClientError,
            OSError,
            sqlite3.Error,
            TypeError,
            KeyError,
            AttributeError,
        ):
            results.append(
                Check(name, False, "Check the connection and private settings.")
            )
        else:
            results.append(Check(name, True, detail or ""))
    return tuple(results)


def delivery(db, marker, question, initial):
    """Match only signed, active webhook deliveries from the original conversation."""
    return db.execute(
        """SELECT i.thread, i.actor, i.event, i.finished, i.attempt, i.activity, o.remote, o.sent,
                  o.id, i.request, a.held AS ack_held, a.tries AS ack_tries,
                  a.remote AS ack_receipt FROM work_items i LEFT JOIN outbox o
                  ON o.request=i.request AND o.kind='response'
           LEFT JOIN outbox a ON a.request=i.request AND a.kind='thought'
           WHERE i.mode='advice' AND NOT i.stopped AND instr(i.body,?) AND instr(i.body,?)
             AND EXISTS (SELECT 1 FROM delivery_requests d WHERE d.request=i.request)
             AND ((? IS NULL AND i.activity IS NULL) OR
                  (i.thread=? AND i.actor=? AND i.activity IS NOT NULL))
           ORDER BY i.sequence LIMIT 1""",
        (
            marker,
            question,
            initial and initial[0],
            initial and initial[0],
            initial and initial[1],
        ),
    ).fetchone()
