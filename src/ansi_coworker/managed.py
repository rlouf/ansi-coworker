"""Start only this user's quickstart processes. No machine-wide service changes."""

import asyncio
import hashlib
import json
import os
import secrets
import select
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import funnel, host, mac_service, routing, ui, wizard
from .bridge import health, state
from .bridge.linear import Config
from .github_setup import check_receiver
from .github_setup import load as github_connection
from .host import require, until
from .install import private_file

ROLES = ("tunnel", "receiver", "runtime")


def local_env(target):
    return {
        "HOME": str(target.home),
        "PATH": os.environ["PATH"],
        "ANSI_LINEAR_STATE_DIR": str(target.state),
        "ANSI_LINEAR_WORKSPACE": str(target.workspace),
    }


def settings(target):
    private_file(target.receiver)
    require(target.receiver.exists(), "Run ./ansi-coworker setup first.")
    values = wizard.existing(target.receiver.read_text())
    config = Config.load(values)
    host.binding(target.state, config, values)
    return values, config


def database(target):
    path = target.state / "bridge.sqlite"
    require(
        path.is_file() and not path.is_symlink(), "Run ./ansi-coworker setup first."
    )
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return closing(db)


def authorized(db):
    return bool(
        db.execute("SELECT 1 FROM installation WHERE access IS NOT NULL").fetchone()
    )


@dataclass(frozen=True)
class Child:
    process: subprocess.Popen
    instance: str


class Services:
    def __init__(self, target):
        self.target = target
        self.children = {}

    def record(self, role):
        return self.target.state / (role + ".process")

    def matches(self, role, pid, instance):
        # Linux can expose an empty /proc/PID/environ just after exec.
        # For a direct child we already have its launch nonce and live handle.
        if child := self.children.get(role):
            return (
                child.instance == instance
                and child.process.pid == pid
                and child.process.poll() is None
            )
        marker = ("ANSI_LINEAR_INSTANCE=" + instance).encode()
        return marker in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")

    @contextmanager
    def owned(self, role):
        # Pin the process before testing its launch nonce. Never signal a
        # reused PID, another checkout's server, or a systemd installation.
        record = self.record(role)
        private_file(record)
        fd = None
        try:
            if record.exists():
                try:
                    data = json.loads(record.read_text())
                    if sys.platform == "darwin":
                        fd = mac_service.connect(self.target.state, data["instance"])
                    else:
                        pid = int(data["pid"])
                        fd = os.pidfd_open(pid)
                        if not self.matches(role, pid, data["instance"]):
                            os.close(fd)
                            fd = None
                except (KeyError, TypeError, ValueError, OverflowError):
                    raise ValueError(
                        f"Inspect the invalid {record.name} in private host state."
                    ) from None
                except (
                    FileNotFoundError,
                    ProcessLookupError,
                    PermissionError,
                    ConnectionRefusedError,
                ):
                    if fd is not None:
                        os.close(fd)
                    fd = None
            yield fd
        finally:
            if isinstance(fd, socket.socket):
                fd.close()
            elif fd is not None:
                os.close(fd)

    def running(self, role):
        with self.owned(role) as fd:
            return fd is not None

    def stop(self, role):
        with self.owned(role) as fd:
            timeout = f"Timed out stopping {role}. Check ./ansi-coworker status."
            if isinstance(fd, socket.socket):
                try:
                    fd.send(b"stop")
                except (
                    ConnectionRefusedError,
                    ConnectionResetError,
                    FileNotFoundError,
                ):
                    pass
                until(lambda: not self.running(role), 30, timeout)
            elif fd is not None:
                try:
                    signal.pidfd_send_signal(fd, signal.SIGINT)
                except ProcessLookupError:
                    pass
                poller = select.poll()
                poller.register(fd, select.POLLIN)
                require(poller.poll(30000), timeout)
            if fd is not None:
                ui.ok(f"Stopped {role}.")
        self.record(role).unlink(missing_ok=True)
        if child := self.children.pop(role, None):
            child.process.wait(timeout=3)

    def launch(self, role, args, env, cwd):
        require(not self.running(role), f"{role} already running.")
        marker = secrets.token_hex(16)
        options = {
            "cwd": cwd,
            "env": {**env, "ANSI_LINEAR_INSTANCE": marker},
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "start_new_session": True,
            "umask": 0o077,
        }
        if sys.platform == "darwin":
            process = mac_service.launch(self.target.state, marker, args, **options)
        else:
            process = subprocess.Popen(args, **options)
        try:
            data = {"pid": process.pid, "instance": marker}
            if role == "receiver":
                data["config"] = hashlib.sha256(
                    self.target.receiver.read_bytes()
                ).hexdigest()
            wizard.save(self.record(role), json.dumps(data))
            self.children[role] = Child(process, marker)
        except BaseException:
            process.terminate()
            process.wait()
            raise

    def rollback(self):
        for role in reversed(tuple(self.children)):
            self.stop(role)

    def replace(self, path, contents, roles):
        """Reload a private settings file, preserving the tunnel and previous services."""
        private_file(path)
        original = path.read_text() if path.exists() else None
        running = [role for role in roles if self.running(role)]
        changed = contents != original
        try:
            for role in running:
                self.stop(role)
            if changed:
                if contents is None:
                    path.unlink(missing_ok=True)
                else:
                    wizard.save(path, contents)
            for role in running:
                getattr(self, role)()
        except BaseException:
            self.rollback()
            if not changed:
                raise
            if original is None:
                path.unlink(missing_ok=True)
            else:
                wizard.save(path, original)
            for role in running:
                getattr(self, role)()
            raise

    def settings_current(self):
        record = json.loads(self.record("receiver").read_text())
        return (
            record.get("config")
            == hashlib.sha256(self.target.receiver.read_bytes()).hexdigest()
        )

    def receiver(self):
        target = self.target
        if self.running("receiver"):
            require(
                self.settings_current(),
                "The running receiver has older settings. Run ./ansi-coworker setup to reload.",
            )
        else:
            require(
                not health.running(target.state, "writer"),
                "A separate receiver owns this store. Stop it before using guided setup.",
            )
            values, config = settings(target)
            env = local_env(target)
            connection = github_connection(target)
            if connection:
                check_receiver(values)
                env.update(connection.receiver())
                if connection.signing:
                    env["ANSI_LINEAR_GITHUB_WEBHOOK"] = "1"
            env.update(
                {
                    k: v
                    for k, v in values.items()
                    if k.startswith(("LINEAR_", "GITHUB_"))
                    or k in ("ANSI_LINEAR_GITHUB_REPO", "ANSI_LINEAR_PUBLISH_TOKEN")
                }
            )
            if path := routing.socket_path(target, config.redirect):
                env["ANSI_LINEAR_TUNNEL_SOCKET"] = str(path)
            self.launch(
                "receiver",
                [sys.executable, "-I", "-m", "ansi_coworker", "serve"],
                env,
                target.checkout,
            )

        def ready():
            require(
                self.running("receiver"),
                "Receiver exited. Check port 8787 and the app settings, then rerun setup.",
            )
            return health.running(target.state, "writer")

        until(ready, 20, "Receiver startup timed out. Check ./ansi-coworker status.")
        ui.ok("Receiver running")

    def runtime(self):
        target = self.target
        with database(target) as db:
            require(
                authorized(db), "Authorize this app with ./ansi-coworker setup first."
            )
            if not self.running("runtime"):
                require(
                    not health.running(target.state, "listener"),
                    "A separate listener already owns the store. Stop it before starting.",
                )
                ui.busy(
                    "Starting the runtime and listener. The first VM boot can take a few minutes…"
                )
                connection = github_connection(target)
                env = connection.runtime(target) if connection else target.runtime_env()
                self.launch(
                    "runtime",
                    ["ansi", "runtime", "serve"],
                    env,
                    Path(env["ANSI_LINEAR_WORKSPACE"]),
                )

            def ready():
                require(
                    self.running("runtime"),
                    "Runtime exited. Check the model and microVM with ./ansi-coworker setup --check.",
                )
                if health.running(target.state, "listener"):
                    row = db.execute("SELECT phase FROM listener_state").fetchone()
                    return row and row[0] == "connected"
                return False

            until(
                ready,
                600,
                "Listener did not connect. Check ./ansi-coworker status and retry setup.",
            )
        ui.ok("Runtime and listener connected")


def status(target):
    services = Services(target)
    _, config = settings(target)
    if connection := github_connection(target):
        events = "owner feedback on" if connection.signing else "PR feedback off"
        access = "clone and open drafts" if connection.app else "read only"
        print(f"  GitHub   {connection.repo} ({access}, {events})")
    if funnel.check(target, config.redirect):
        print(f"  Tailscale Funnel   {config.redirect.removesuffix(wizard.CALLBACK)}")
    expired = routing.expired(services, config.redirect)
    for role in ROLES:
        if role != "tunnel" or services.record(role).exists():
            print(f"  {role}   {'running' if services.running(role) else 'stopped'}")
    with database(target) as db:
        info = asyncio.run(health.snapshot(db, target.state))
        print(
            f"  Linear access   {info['access']}\n  Listener   {info['listener']['status']}"
        )
        for label, sql in (
            ("Last request", "SELECT max(received) FROM inbox"),
            (
                "Last reply",
                "SELECT max(sent) FROM outbox WHERE kind='response' AND remote IS NOT NULL",
            ),
        ):
            stamp = db.execute(sql).fetchone()[0]
            print(
                f"  {label}   "
                + (
                    time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(stamp))
                    if stamp
                    else "none yet"
                )
            )
    if info["alerts"]:
        print("  " + ", ".join(info["alerts"]))
    if expired or info["alerts"]:
        print(routing.RENEW if expired else "  Run ./ansi-coworker setup to reconnect.")
        raise SystemExit(1)


def stop_all(services):
    for role in ROLES:
        services.stop(role)
    if (services.target.state / "funnel.url").is_file():
        print("  Tailscale manages Funnel separately. Check tailscale funnel status.")


def uninstall(target):
    from .bridge.server import revoke

    store = target.state / "bridge.sqlite"
    require(
        target.receiver.exists() and store.is_file(),
        "No guided Linear installation found. For a manual installation, load the receiver environment first.",
    )
    root = state.directory(local_env(target))
    with wizard.locked(target):
        private_file(store)
        _, config = settings(target)
        require(
            os.getenv("LINEAR_CLIENT_ID", config.client) == config.client
            and os.getenv("LINEAR_TEAM_ID", config.team) == config.team,
            "The shell selects a different Linear app or team. Check the receiver environment.",
        )
        stop_all(Services(target))
        with closing(state.connect(root)) as db:
            revoke(root, db, config)
    ui.ok("Linear access revoked. Local delivery disabled.")
    ui.note(
        "Kept your settings, workspace and history. Check the app in Linear before retiring this host."
    )


def run(command, target):
    target.paths(stopping=command in ("stop", "uninstall"))
    if command == "status":
        return status(target)
    if command == "uninstall":
        return uninstall(target)
    with wizard.locked(target):
        services = Services(target)
        if command == "stop":
            stop_all(services)
            print("  Credentials, workspace and journal retained.")
            return
        if command == "doctor":
            from .control import inspect, verify

            if not verify(target, inspect(target), probe_model=True):
                raise SystemExit(1)
            return
        _, config = settings(target)
        require(not routing.expired(services, config.redirect), routing.RENEW)
        require(target.check(), "Fix the host checks above, then retry.")
        try:
            funnel.check(target, config.redirect)
            services.receiver()
            services.runtime()
        except BaseException:
            services.rollback()
            raise
