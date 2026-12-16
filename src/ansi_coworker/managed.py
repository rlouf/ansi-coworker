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
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import funnel, host, mac_service, routing, systemd
from .bootstrap import COMMAND
from .bridge import health, journal, linear, state
from .bridge.linear import Config
from .github_connection import load as github_connection
from .github_connection import receiver_env
from .host import private_file, require, until
from .settings import CALLBACK, existing, locked, save

ROLES = ("tunnel", "receiver", "runtime")


def local_env(target):
    return {
        "HOME": str(target.home),
        "PATH": target.tools_path(),
        "ANSI_LINEAR_STATE_DIR": str(target.state),
        "ANSI_LINEAR_WORKSPACE": str(target.workspace),
    }


def settings(target):
    private_file(target.receiver)
    require(target.receiver.exists(), f"Run {COMMAND} setup first.")
    values = existing(target.receiver.read_text())
    config = Config.load(values)
    host.binding(target.state, config, values)
    return values, config


def database(target):
    path = target.state / "bridge.sqlite"
    require(path.is_file() and not path.is_symlink(), f"Run {COMMAND} setup first.")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return closing(db)


def authorized(db):
    return db.execute(
        "SELECT org,app,team FROM installation WHERE access IS NOT NULL"
    ).fetchone()


def rejected_session(db, since=0):
    # The dashboard can read an older installation before its first restart.
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rejected_session'"
    ).fetchone():
        return None
    row = db.execute(
        "SELECT status,problem FROM rejected_session WHERE received>=?", (since,)
    ).fetchone()
    if row:
        return (
            f"Signed Linear session rejected (HTTP {row['status']}). {row['problem']}"
        )


@contextmanager
def authorization(db, config):
    """Expire the one-time browser link even if the operator cancels."""
    url = linear.authorize(db, config)
    try:
        yield url
    finally:
        db.execute("DELETE FROM authorization")


@dataclass(frozen=True)
class Child:
    process: subprocess.Popen
    instance: str


def receiver_command(target, values, path):
    env = local_env(target)
    env.update(receiver_env(values, github_connection(target)))
    if path:
        env["ANSI_LINEAR_TUNNEL_SOCKET"] = str(path)
    return [sys.executable, "-I", "-m", "ansi_coworker", "serve"], env, target.bundle


def runtime_command(target):
    connection = github_connection(target)
    env = connection.runtime(target) if connection else target.runtime_env()
    return ["ansi", "runtime", "serve"], env, Path(env["ANSI_LINEAR_WORKSPACE"])


def serve_unit(target, role):
    """Rebuild the same private environment on every boot and crash recovery."""
    target.paths()
    require(systemd.installed(target), "Enable Always on in setup first.")
    values, config = settings(target)
    require(not routing.temporary(config.redirect), "Always on needs a stable address.")
    if role == "receiver":
        args, env, cwd = receiver_command(
            target, values, routing.socket_path(target, config.redirect)
        )
    else:
        with database(target) as db:
            require(authorized(db), "Authorize Linear first.")
        host.virtualization()
        host.model(False, target.ansi)
        args, env, cwd = runtime_command(target)
    os.chdir(cwd)
    marker = secrets.token_hex(16)
    Services(target).remember(role, os.getpid(), marker)
    os.execvpe(args[0], args, {**env, "ANSI_LINEAR_INSTANCE": marker})


class Services:
    def __init__(self, target):
        self.target = target
        self.children = {}
        self.units = set()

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
        if role in systemd.ROLES and systemd.installed(self.target):
            return systemd.running(role)
        with self.owned(role) as fd:
            return fd is not None

    def stop(self, role):
        if role in systemd.ROLES and systemd.installed(self.target):
            systemd.ctl("stop", systemd.unit(role))
            self.units.discard(role)
            self.record(role).unlink(missing_ok=True)
            self.target.progress(f"Stopped {role}.")
            return
        with self.owned(role) as fd:
            timeout = f"Timed out stopping {role}. Check {COMMAND} status."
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
                self.target.progress(f"Stopped {role}.")
        self.record(role).unlink(missing_ok=True)
        if child := self.children.pop(role, None):
            child.process.wait(timeout=3)

    def remember(self, role, pid, marker):
        data = {"pid": pid, "instance": marker}
        if role == "receiver":
            data["config"] = hashlib.sha256(
                self.target.receiver.read_bytes()
            ).hexdigest()
        save(self.record(role), json.dumps(data))

    def launch(self, role, args, env, cwd):
        require(not self.running(role), f"{role} already running.")
        if role in systemd.ROLES and systemd.installed(self.target):
            self.units.add(role)
            systemd.ctl("start", systemd.unit(role))
            return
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
            self.remember(role, process.pid, marker)
            self.children[role] = Child(process, marker)
        except BaseException:
            process.terminate()
            process.wait()
            raise

    def rollback(self):
        for role in reversed(systemd.ROLES):
            if role in self.units:
                self.stop(role)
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
                    save(path, contents)
            for role in running:
                getattr(self, role)()
        except BaseException:
            self.rollback()
            if not changed:
                raise
            if original is None:
                path.unlink(missing_ok=True)
            else:
                save(path, original)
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
        values, config = settings(target)
        path = routing.socket_path(target, config.redirect)
        if self.running("receiver"):
            require(
                self.settings_current(),
                f"The running receiver has older settings. Run {COMMAND} setup to reload.",
            )
        else:
            require(
                not health.running(target.state, "writer"),
                "A separate receiver owns this store. Stop it before using guided setup.",
            )
            self.launch("receiver", *receiver_command(target, values, path))

        def ready():
            require(
                self.running("receiver"),
                "Receiver exited. Check port 8787 and the app settings, then rerun setup.",
            )
            if not health.running(target.state, "writer"):
                return False
            # The writer lock precedes provider setup. Wait for the HTTP
            # listener before testing the public route through the tunnel.
            with socket.socket(socket.AF_UNIX if path else socket.AF_INET) as probe:
                probe.settimeout(0.5)
                return probe.connect_ex(str(path) if path else ("127.0.0.1", 8787)) == 0

        until(ready, 20, f"Receiver startup timed out. Check {COMMAND} status.")
        target.progress("Receiver running")

    def runtime(self):
        target = self.target
        with database(target) as db:
            require(authorized(db), f"Authorize this app with {COMMAND} setup first.")
            if not self.running("runtime"):
                require(
                    not health.running(target.state, "listener"),
                    "A separate listener already owns the store. Stop it before starting.",
                )
                target.progress(
                    "Starting the runtime and listener. The first VM boot can take a few minutes…"
                )
                self.launch("runtime", *runtime_command(target))

            def ready():
                require(
                    self.running("runtime"),
                    f"Runtime exited. Check the model and microVM with {COMMAND} setup --check.",
                )
                if health.running(target.state, "listener"):
                    row = db.execute("SELECT phase FROM listener_state").fetchone()
                    require(not row or row[0] != "journal_mismatch", journal.RESTORE)
                    return row and row[0] == "connected"
                return False

            until(
                ready,
                600,
                f"Listener did not connect. Check {COMMAND} status and retry setup.",
            )
        target.progress("Runtime and listener connected")


def status(target):
    """Report local service health and activity without loading any terminal code."""
    services = Services(target)
    _, config = settings(target)
    with database(target) as db:
        info = asyncio.run(health.snapshot(db, target.state))
        info["rejected_session"] = rejected_session(db)
        info["last_request"] = db.execute("SELECT max(received) FROM inbox").fetchone()[
            0
        ]
        info["last_reply"] = db.execute(
            "SELECT max(sent) FROM outbox WHERE kind='response' AND remote IS NOT NULL"
        ).fetchone()[0]
    info["expired"] = routing.expired(services, config.redirect)
    info["funnel"] = (
        config.redirect.removesuffix(CALLBACK)
        if funnel.check(target, config.redirect)
        else None
    )
    info["processes"] = {
        role: services.running(role)
        for role in ROLES
        if role != "tunnel" or services.record(role).exists()
    }
    return info


def stop_all(services):
    for role in ROLES:
        services.stop(role)
    if (services.target.state / "funnel.url").is_file():
        services.target.progress(
            "Tailscale manages Funnel separately. Check tailscale funnel status."
        )


def uninstall(target):
    from .bridge.server import revoke

    store = target.state / "bridge.sqlite"
    require(
        target.receiver.exists() and store.is_file(),
        "No guided Linear installation found. For a manual installation, load the receiver environment first.",
    )
    root = state.directory(local_env(target))
    with locked(target):
        private_file(store)
        _, config = settings(target)
        require(
            os.getenv("LINEAR_CLIENT_ID", config.client) == config.client
            and os.getenv("LINEAR_TEAM_ID", config.team) == config.team,
            "The shell selects a different Linear app or team. Check the receiver environment.",
        )
        stop_all(Services(target))
        systemd.remove(target)
        with closing(state.connect(root)) as db:
            revoke(root, db, config)
