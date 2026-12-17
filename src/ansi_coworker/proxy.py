"""Recognize the legacy per-user Linear proxy without taking over other sites."""

import asyncio
import os
import stat
import subprocess
import tempfile
from pathlib import Path

from . import funnel, routing, ui
from .bootstrap import COMMAND
from .host import require

UNIT = "coworker-linear-proxy.service"
PROC = Path("/proc")
SYSTEMCTL = ["systemctl", "--user"]


def _run(args, directory):
    env = funnel.environment()
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if key in os.environ:
            env[key] = os.environ[key]
    try:
        return subprocess.run(
            args,
            cwd=directory,
            env=env,
            check=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"Could not run {' '.join(map(str, args))}.") from None


def discover(current):
    target = current.target
    directory = target.home / ".local/opt/coworker-proxy"
    path = directory / "Caddyfile"
    if not path.is_file() or routing.socket_path(target, current.config.redirect):
        return None
    try:
        pid = _run([*SYSTEMCTL, "show", UNIT, "-p", "MainPID", "--value"], directory)
        if not pid.isdigit() or int(pid) == 0:
            return None
        process = PROC / str(int(pid))
        if (process / "cwd").resolve(strict=True) != directory:
            return None
        if (process / "exe").resolve(strict=True) != directory / "caddy":
            return None
        args = (process / "cmdline").read_bytes().split(b"\0")[1:]
        if args == [b"run", b"--config", b"Caddyfile", b""]:
            return path
    except (OSError, ValueError):
        pass
    return None


def guidance(current):
    if routing.temporary(current.config.redirect):
        return f"For an older Quick Tunnel, run {COMMAND} stop and repeat setup. Update both Linear URLs and the GitHub webhook URL."
    if routing.socket_path(current.target, current.config.redirect):
        return (
            "Check the guided tunnel and receiver in setup. Retry Verify PR feedback."
        )
    path = discover(current)
    if path:
        return f"Found {UNIT} using {path}. Run {COMMAND} setup --github and keep the settings to check the route."
    return (
        "Forward POST /webhooks/github to the same receiver as /webhooks/linear. "
        "In the Caddy template uncomment @github and handle @github only, "
        "keep the explanation commented, then validate and restart the active proxy."
    )


def _stage(path, content):
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix="Caddyfile.", delete=False
    ) as file:
        file.write(content.encode())
        file.flush()
        os.fsync(file.fileno())
        return Path(file.name)


def _restart(directory):
    _run([*SYSTEMCTL, "restart", UNIT], directory)


def _apply(current, path, original, updated, enable):
    directory = path.parent
    staged = _stage(path, updated)
    try:
        _run(
            ["./caddy", "validate", "--adapter", "caddyfile", "--config", staged.name],
            directory,
        )
        require(
            discover(current) == path and path.read_bytes() == original.encode(),
            "The running proxy or Caddyfile changed. Retry setup.",
        )
        backup = _stage(path, original)
        ui.value("Private Caddyfile backup", str(backup))
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)

    try:
        _restart(directory)
        require(
            discover(current) == path,
            "Proxy did not restart with the expected Caddyfile.",
        )
        routing.verify(
            current.target,
            current.config.redirect,
            active=True,
            feedback=enable,
            handover=True,
        )
        asyncio.run(
            routing.github_ping(
                current.config.redirect, current.github.signing, closed=not enable
            )
        )
    except BaseException:
        try:
            require(path.read_bytes() == updated.encode(), "Caddyfile changed.")
            _stage(path, original).replace(path)
            _restart(directory)
        except (ValueError, OSError):
            raise ValueError(
                f"Could not restore the proxy. Check {UNIT} and backup {backup}."
            ) from None
        ui.warn("Restored the original proxy configuration and restarted it.")
        raise


def offer(current, *, enable):
    path = discover(current)
    if not path:
        if not enable and not routing.socket_path(
            current.target, current.config.redirect
        ):
            ui.note(
                "Remove POST /webhooks/github from your proxy if it is still published."
            )
        return False
    try:
        info = path.lstat()
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and not info.st_mode & 0o022,
            f"Check ownership and permissions on {path}.",
        )
        original = path.read_bytes().decode()
        template = (current.target.bundle / "deploy/Caddyfile").read_text()
        updated = routing.github_routes(original, template, enable)
        if updated is None:
            ui.note(
                f"Left {path} unchanged. Check the @github matcher and handle @github block in {UNIT}."
            )
            return False
        action = "Enable" if enable else "Disable"
        ui.value("Caddy configuration", str(path))
        if not ui.confirm(
            f"{action} POST /webhooks/github, back up the file and restart {UNIT}?"
        ):
            return False
        _apply(current, path, original, updated, enable)
    except (ValueError, OSError) as exc:
        ui.warn(f"Proxy update failed. {exc}")
        return False
    ui.ok("Verified the updated proxy routes")
    return True
