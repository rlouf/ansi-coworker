"""Independent connection probes. A probe cannot approve or apply changes."""

import asyncio
import sqlite3
from datetime import UTC, datetime

from aiohttp import ClientError

from . import directory, github_connection, host, managed, manifest, routing, settings
from .bootstrap import COMMAND
from .bridge import health, linear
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


SESSIONS = """query RecentSessions {
  agentSessions(first: 25, orderBy: createdAt) {
    nodes { id createdAt appUser { id } creator { id } issue { team { id } } }
  }
}"""


async def _latest_session(target, config):
    """One bounded lookup on explicit request. Never read conversation text."""
    async with directory.verified_app(target, config) as (api, access, app):
        try:
            data = await api.graphql(access, SESSIONS)
            for session in data["agentSessions"]["nodes"]:
                issue = session["issue"]
                if (
                    session["appUser"]["id"] != app
                    or not issue
                    or issue["team"]["id"] != config.team
                ):
                    continue
                created = datetime.fromisoformat(session["createdAt"])
                if not created.tzinfo or not isinstance(session["id"], str):
                    raise ValueError
                return session, created.astimezone(UTC)
        except (linear.Failure, KeyError, TypeError, ValueError, OverflowError):
            raise ValueError(
                "Could not read agent sessions from Linear. Check app access and retry."
            ) from None
    raise ValueError(
        "No matching session in the last 25. Select @ansi from the mention menu on an issue in the configured team."
    )


def _delivery(current):
    require(current.authorized and current.config, "Authorize Linear first.")
    session, created = asyncio.run(_latest_session(current.target, current.config))
    prefix = f"Session created {created:%Y-%m-%d %H:%M:%S UTC}. "
    with managed.database(current.target) as db:
        # A follow-up can arrive before creation. Only the original request
        # and its own thought receipt confirm the first activity.
        row = db.execute(
            """SELECT i.received, i.stopped, a.id, a.remote, a.sent, a.held, a.tries
               FROM work_items i LEFT JOIN outbox a
                 ON a.request=i.request AND a.kind='thought'
               WHERE i.request=? AND i.thread=?""",
            ("session:" + session["id"], session["id"]),
        ).fetchone()
        if not row:
            hint = managed.rejected_session(db, since=created.timestamp())
            if hint:
                raise ValueError(
                    prefix
                    + "No accepted webhook. This host also recorded a rejection since then, possibly for another session. "
                    + hint
                )
            require(
                (session["creator"] or {}).get("id") in current.config.actors,
                prefix + "Check who is allowed to use ansi on this team.",
            )
            raise ValueError(
                prefix
                + "No accepted webhook on this host. In Linear's OAuth app, check that the webhook is enabled, "
                "uses the HTTPS address from setup plus /webhooks/linear and includes Agent session events. "
                "For HTTP 401, check the signing secret and host clock."
            )
    if not row["sent"] or row["remote"] != row["id"]:
        prefix += "Webhook accepted. "
        require(not row["stopped"], prefix + "Session stopped before acknowledgment.")
        require(
            not row["held"],
            prefix + "First activity held. See docs/linear.md#find-a-blocked-reply.",
        )
        stage = "retrying" if row["tries"] else "pending"
        raise ValueError(prefix + f"First activity {stage}. Check {COMMAND} status.")
    arrival = row["received"] - created.timestamp()
    duration = row["sent"] - row["received"]
    require(
        arrival >= -1 and duration >= 0,
        prefix + "Check the host clock before comparing timestamps.",
    )
    detail = (
        prefix
        + f"Webhook accepted after {max(0, arrival):.1f}s. First activity confirmed {duration:.1f}s later."
    )
    if duration > 10:
        raise ValueError(
            detail
            + " The receipt exceeded the ten-second deadline. Check delivery retries."
        )
    if arrival + duration > 10:
        raise ValueError(
            detail
            + " More than ten seconds elapsed since creation. Check webhook retries and the host clock."
        )
    return detail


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
    asyncio.run(routing.github_ping(current.config.redirect, gh.signing))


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
        Probe.DELIVERY: _delivery,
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
        except routing.MissingGithubRoute as exc:
            from . import proxy

            hint = proxy.guidance(current)
            results.append(Check(name, False, f"{exc} {hint}", repair="github_route"))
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
