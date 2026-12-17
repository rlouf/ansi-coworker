"""Installation operations usable from a terminal, automation or tests.

Inspection reads the local host. Planning uses that snapshot alone. Applying
checks approval and the inputs again under the installation lock. Verification
reports individual results and never performs a repair.
"""

import sqlite3
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal

from . import (
    bootstrap,
    directory,
    funnel,
    github_connection,
    github_host,
    host,
    managed,
    manifest,
    provision,
    routing,
    settings,
    systemd,
)
from .bootstrap import COMMAND
from .bridge.linear import Config
from .github_app import api
from .host import private_file, require
from .install import Check, HostCheck, Installation, Probe
from .provision import Codex, Model, ModelFiles, Tool
from .verification import verify

__all__ = [
    "Action",
    "Codex",
    "GitHub",
    "Inspection",
    "Linear",
    "Model",
    "Plan",
    "Probe",
    "Tool",
    "apply",
    "inspect",
    "plan",
    "verify",
]


@dataclass(frozen=True, repr=False)
class Inspection:
    target: Installation
    checks: tuple[Check, ...]
    resources: tuple[tuple[str, bool], ...]
    tools: tuple[Tool, ...] = ()
    model: ModelFiles | None = None
    original: str = ""
    config: Config | None = None
    identity: tuple | None = None
    authorized: bool = False
    github: github_connection.Connection | None = None
    installed_hosts: tuple[Path, ...] = ()
    update_listener: bool = False
    registration: bool = False
    receiver: bool = False
    runtime: bool = False
    expired: bool = False
    stale: bool = False
    feedback: str = "Off"
    labels: tuple[tuple[str, str], ...] = ()
    rejected_session: str | None = None

    @property
    def storage(self):
        return next(c for c in self.checks if c.name == HostCheck.STORAGE)

    @property
    def ready(self):
        return (
            not self.update_listener
            and all(exists for _, exists in self.resources)
            and all(c.ok for c in self.checks)
        )

    @property
    def running(self):
        return tuple(role for role in ("receiver", "runtime") if getattr(self, role))

    @property
    def values(self):
        return settings.existing(self.original)

    def options(self):
        """Show recovery first and omit actions whose dependencies are absent."""
        tasks = []
        if self.expired:
            tasks.append("renew")
        elif not self.authorized:
            tasks.append("authorize")
        elif not self.ready:
            tasks.append("repair")
        elif self.stale:
            tasks.append("reload")
        elif not (self.receiver and self.runtime):
            tasks.append("start")
        if (
            self.receiver
            and not self.stale
            and not self.expired
            and self.github
            and self.github.signing
        ):
            tasks.append("feedback")
        if (
            self.authorized
            and self.ready
            and self.receiver
            and self.runtime
            and not self.expired
            and not self.stale
        ):
            tasks.append("test")
            tasks.append("reload")
        if self.authorized and self.config:
            tasks.append("people")
            tasks.append("github")
        tasks.append("verify")
        tasks.append("settings")
        if self.receiver or self.runtime:
            tasks.append("stop")
        elif not any(t in tasks for t in ("renew", "authorize", "repair")):
            tasks.append("endpoint")
        return tuple(tasks)


def _resources(target):
    return tuple((name, path.exists()) for name, path, _ in target.resources())


def _receiver(target):
    private_file(target.receiver)
    return target.receiver.read_text() if target.receiver.exists() else ""


def _installation(target):
    if not (target.state / "bridge.sqlite").exists():
        return None, False, None
    with managed.database(target) as db:
        row = db.execute(
            "SELECT client,team,org,app,access IS NOT NULL FROM installation"
        ).fetchone()
        if not row:
            return None, False, None
        return row[:4], bool(row[4]), managed.rejected_session(db)


def inspect(target, *, model=True) -> Inspection:
    """Collect capabilities and partial installations without creating state."""
    checks = list(target.checks(model=model))
    capabilities = {c.name: c.ok for c in checks}
    if not capabilities[HostCheck.STORAGE]:
        return Inspection(target, tuple(checks), ())

    def read(name, fn, fallback=None):
        try:
            return fn()
        except ValueError as exc:
            checks.append(Check(name, False, str(exc)))
        except (sqlite3.Error, OSError, TypeError, KeyError):
            checks.append(Check(name, False, "Check the private installation files."))
        return fallback

    gh = read("GitHub settings", lambda: github_connection.load(target))
    # Existing GitHub installations need the verified bundle even if a
    # matching system CLI is already on PATH.
    ansi_ready = capabilities[HostCheck.ANSI] and (
        not gh or bootstrap.path("ansi").is_file()
    )
    tools = read(
        "Host tools",
        lambda: tuple(provision.available_tools(ansi_ready=ansi_ready)),
        (),
    )
    model_files = read("Model files", lambda: ModelFiles.read(target))
    original = read("Linear settings", lambda: _receiver(target), "")
    identity, authorized, rejection = read(
        "Receiver database", lambda: _installation(target), (None, False, None)
    )

    def linear():
        values = settings.existing(original)
        config = Config.load(values)
        host.check_binding(identity, config, values)
        return config

    config = read("Linear settings", linear) if original else None
    if config:
        read(
            "Receiver settings",
            lambda: github_connection.receiver_env(settings.existing(original), gh),
        )
    services = managed.Services(target)
    receiver = read("Receiver", lambda: services.running("receiver"), False)
    runtime = read("Runtime", lambda: services.running("runtime"), False)
    stale = receiver and not read("Running settings", services.settings_current)
    expired = bool(
        config
        and read("Tunnel", lambda: routing.expired(services, config.redirect), True)
    )
    feedback = "Off"
    if gh and gh.signing:
        feedback = "Route needs verification"
        if config:
            feedback = read(
                "PR feedback",
                lambda: routing.last_check(target, config.redirect, gh.signing),
                feedback,
            )
    labels = read("Linear names", lambda: directory.names(target), {})
    return Inspection(
        target=target,
        checks=tuple(checks),
        resources=_resources(target),
        tools=tools,
        model=model_files,
        original=original,
        config=config,
        identity=identity,
        authorized=authorized,
        github=gh,
        installed_hosts=tuple(
            root
            for coding in (False, True)
            if (root := github_host.home(target, coding)).exists()
        ),
        update_listener=capabilities.get(HostCheck.WORKSPACE, False)
        and read("Listener command", target.listener_update, False),
        registration=manifest.pending(target).exists(),
        receiver=receiver,
        runtime=runtime,
        expired=expired,
        stale=stale,
        feedback=feedback,
        labels=tuple(labels.items()),
        rejected_session=rejection,
    )


@dataclass(frozen=True, repr=False)
class Linear:
    """A proposal from either the browser interview, the editor or TOML."""

    mode: Literal["setup", "reconnect", "configure", "people"]
    updates: dict[str, str]
    grant: directory.Grant | None = None
    people: dict[str, str] | None = None


@dataclass(frozen=True, repr=False)
class GitHub:
    connection: github_connection.Connection | None
    registered: bool = False


class Action(Enum):
    LOGIN = "tailscale_login"
    TUNNEL = "quick_tunnel"
    RECEIVER = "receiver"
    RUNTIME = "runtime"
    STOP = "stop"
    RELOAD = "reload"
    UPDATE_HOOK = "update_hook"


Request = Action | Linear | GitHub | Model | Codex | Tool | funnel.Route | routing.Proxy


@dataclass(frozen=True, repr=False)
class Plan:
    before: Inspection
    action: Request
    changes: tuple[tuple[str, str], ...] = ()
    config: Config | None = None
    create: tuple[str, ...] = ()
    restart: tuple[str, ...] = ()
    update_listener: bool = False
    webhook: str = ""

    @property
    def unchanged(self):
        return isinstance(self.action, Linear) and not (
            self.changes or self.create or self.update_listener
        )


def plan(current: Inspection, action: Request) -> Plan:
    """Derive the exact file changes, resources and affected services. No I/O."""
    require(current.storage.ok, current.storage.detail)
    if isinstance(action, (funnel.Route, routing.Proxy)) or action in (
        Action.LOGIN,
        Action.TUNNEL,
    ):
        require(not current.receiver, "Stop the receiver before changing the endpoint.")
        if isinstance(action, routing.Proxy):
            action.validate()
            return Plan(current, action, create=("Caddyfile",))
        if isinstance(action, funnel.Route):
            return Plan(
                current, action, create=() if action.ready else ("Public Funnel",)
            )
        return Plan(
            current, action, create=("Quick Tunnel",) if action is Action.TUNNEL else ()
        )
    if isinstance(action, Tool):
        require(
            action in current.tools, "This installation does not need that host change."
        )
        return Plan(current, action, create=(action.value,))
    if isinstance(action, (Model, Codex)):
        require(current.model, "Check the model settings.")
        action.validate(current.model)
        return Plan(current, action, create=("Model profile",) if action.name else ())
    if isinstance(action, Linear):
        existing = current.values
        editing = action.mode in ("configure", "people")
        require(not editing or current.original, "Run ansi-coworker setup first.")
        updates = dict(action.updates)
        if action.grant:
            grant = action.grant
            require(
                not existing and not current.identity, "An installation already exists."
            )
            updates[settings.key("team_id")] = grant.team
            updates[settings.key("actor_ids")] = ",".join(
                uid for uid in grant.names if uid != grant.team
            )
        if action.mode == "people":
            require(
                current.authorized and action.people and current.config,
                "Authorize Linear first.",
            )
            require(
                current.config.project_creators <= action.people.keys(),
                "Remove project creation privileges before removing those users.",
            )
            updates = {settings.key("actor_ids"): ",".join(action.people)}
            if current.config.actors == action.people.keys():
                updates = {}
        changes = {k: v for k, v in updates.items() if existing.get(k) != v}
        if not editing:
            require(
                not any(
                    existing.get(k)
                    for k in changes
                    if not (
                        action.mode == "reconnect" and k == settings.key("endpoint")
                    )
                ),
                "Settings already exist. Use ansi-coworker configure to change them.",
            )
        values = existing | changes
        config = Config.load(values)
        require(
            not routing.temporary(config.redirect)
            or not systemd.installed(current.target),
            "Turn off Always on in setup before choosing a Quick Tunnel.",
        )
        github_connection.receiver_env(values, current.github)
        host.check_binding(current.identity, config, values)
        reload = action.mode == "people"
        if current.update_listener:
            require(
                not current.running,
                f"Run {COMMAND} stop before refreshing the listener.",
            )
        return Plan(
            current,
            action,
            changes=tuple(changes.items()),
            config=config,
            update_listener=current.update_listener and not reload,
            create=()
            if reload
            else tuple(name for name, exists in current.resources if not exists),
            restart=current.running if reload and changes else (),
        )
    if isinstance(action, GitHub):
        require(
            current.config and current.authorized,
            f"Connect Linear with {COMMAND} setup first.",
        )
        github_connection.check_receiver(current.values)
        connection = action.connection
        github_connection.receiver_env(current.values, connection)
        new_profile = (
            connection
            and github_host.home(current.target, bool(connection.app))
            not in current.installed_hosts
        )
        receiver = any(c and (c.signing or c.app) for c in (current.github, connection))
        roles = tuple(r for r in current.running if receiver or r == "runtime")
        return Plan(
            current,
            action,
            create=("GitHub host",) if new_profile else (),
            restart=roles,
        )
    if action in (Action.RECEIVER, Action.RELOAD, Action.RUNTIME):
        require(
            not current.update_listener,
            "Run setup to update the liaison-listener command.",
        )
        github_connection.receiver_env(current.values, current.github)
    if action is Action.RELOAD:
        require(
            current.receiver and "reload" in current.options(),
            "Check the receiver and public endpoint before reloading.",
        )
        return Plan(current, action, restart=current.running)
    if action is Action.UPDATE_HOOK:
        gh = current.github
        require(
            current.config
            and gh
            and gh.app
            and gh.signing
            and current.receiver
            and not current.stale
            and not current.expired,
            "Enable GitHub feedback and start the receiver first.",
        )
        return Plan(
            current,
            action,
            webhook=current.config.redirect.removesuffix(settings.CALLBACK)
            + "/webhooks/github",
        )
    if action in (Action.RECEIVER, Action.RUNTIME):
        require(current.config and not current.expired, routing.RENEW)
        if action is Action.RUNTIME:
            require(current.authorized, "Authorize Linear first.")
    require(isinstance(action, Action), "Unknown installation operation.")
    return Plan(current, action)


def _preflight(change, services, *, prepared=False):
    before = change.before
    target = before.target
    require(
        _receiver(target) == before.original,
        "receiver.env changed. Review it before retrying.",
    )
    identity, authorized, _ = _installation(target)
    require(
        identity == before.identity and authorized == before.authorized,
        "Linear authorization changed. Review it again.",
    )
    if not prepared and isinstance(change.action, Linear):
        require(
            _resources(target) == before.resources,
            "Host resources changed. Review setup again.",
        )
    if isinstance(change.action, (GitHub, Linear)) or change.action in (
        Action.RECEIVER,
        Action.RELOAD,
        Action.RUNTIME,
        Action.UPDATE_HOOK,
    ):
        require(
            github_connection.load(target) == before.github,
            "GitHub settings changed. Review them again.",
        )
        if (
            not prepared
            and isinstance(change.action, GitHub)
            and (connection := change.action.connection)
        ):
            installed = github_host.home(target, bool(connection.app)).exists()
            require(
                installed == (not change.create),
                "GitHub tools changed. Review setup again.",
            )
    if (
        change.restart
        or change.update_listener
        or isinstance(change.action, (funnel.Route, routing.Proxy))
        or change.action in (Action.LOGIN, Action.TUNNEL)
        or (isinstance(change.action, Linear) and change.action.mode == "people")
        or isinstance(change.action, GitHub)
        or change.action in (Action.STOP, Action.UPDATE_HOOK)
    ):
        require(
            all(
                services.running(role) == getattr(before, role)
                for role in ("receiver", "runtime")
            ),
            "Active services changed. Review setup again.",
        )


def _apply_linear(change, services):
    if change.unchanged:
        return
    target = services.target
    action = change.action
    if action.mode != "people":
        target.prepare(update_listener=change.update_listener)
    if not change.changes:
        return
    _preflight(change, services, prepared=True)
    contents = settings.render(change.before.original, change.changes)
    if action.grant:
        action.grant.activate(
            target, change.config, lambda: settings.save(target.receiver, contents)
        )
    elif action.mode == "people":
        services.replace(target.receiver, contents, change.restart)
        team = change.config.team
        labels = dict(change.before.labels)
        directory.save_names(
            target, {team: labels.get(team, "…" + team[-6:]), **action.people}
        )
    else:
        settings.save(target.receiver, contents)


def _apply_github(change, services):
    target = services.target
    connection = change.action.connection
    if connection:
        github_connection.prepare(target, connection)
    # Recheck the approved settings after downloading and verifying the plugins.
    _preflight(change, services, prepared=True)
    services.replace(
        target.github,
        settings.render("", connection.values()) if connection else None,
        change.restart,
    )
    if change.action.registered:
        manifest.pending(target).unlink(missing_ok=True)


def apply(change: Plan, *, approved: bool, services=None):
    """Apply one reviewed plan. Declining never creates a lock or starts a service."""
    require(approved is True, "No changes approved.")
    target = change.before.target
    services = services or managed.Services(target)
    require(services.target is target, "Use the installation that was reviewed.")
    target.paths()
    with settings.locked(target):
        _preflight(change, services)
        action = change.action
        if isinstance(action, funnel.Route):
            return funnel.publish(target, action)
        if isinstance(action, routing.Proxy):
            gh = change.before.github
            return action.write(target, feedback=bool(gh and gh.signing))
        if action is Action.LOGIN:
            return funnel.sudo("up")
        if action is Action.TUNNEL:
            return routing.tunnel(services)
        if isinstance(action, Tool):
            provision.install_tool(action)
        elif isinstance(action, (Model, Codex)):
            action.save(target, change.before.model)
        elif isinstance(action, Linear):
            _apply_linear(change, services)
        elif isinstance(action, GitHub):
            _apply_github(change, services)
        elif action is Action.STOP:
            managed.stop_all(services)
        elif action is Action.RELOAD:
            services.replace(target.receiver, change.before.original, change.restart)
        elif action is Action.UPDATE_HOOK:
            auth = change.before.github.app.jwt()
            result = api(
                auth, "/app/hook/config", {"url": change.webhook}, method="PATCH"
            )
            require(
                isinstance(result, dict) and result.get("url") == change.webhook,
                "GitHub did not confirm the new webhook address.",
            )
        elif action is Action.RECEIVER:
            services.receiver()
        elif action is Action.RUNTIME:
            services.runtime()
        else:
            raise ValueError("Unknown installation operation.")
