"""Optional per-user Linux services for a guided installation."""

import os
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

from . import bootstrap, host, routing, settings
from .host import require

TEMPLATE = "ansi-coworker@.service"
ROLES = ("receiver", "runtime")
MARKER = "# Managed by ansi-coworker setup\n"


def available():
    return (
        sys.platform == "linux"
        and Path("/run/systemd/system").is_dir()
        and all(shutil.which(tool) for tool in ("systemctl", "loginctl", "systemd-run"))
    )


def template(target):
    return target.home / ".config/systemd/user" / TEMPLATE


def installed(target):
    path = template(target)
    if sys.platform != "linux" or not path.is_file() or path.is_symlink():
        return False
    with path.open("rb") as file:
        return file.read(len(MARKER)) == MARKER.encode()


def unit(role):
    return f"ansi-coworker@{role}.service"


def ctl(*args):
    return host.command(
        "systemctl",
        "--user",
        *args,
        raw=True,
        error=f"Could not run systemctl --user {args[0]}. Check your systemd user session and retry.",
    )


def running(role):
    return ctl("show", "-p", "ActiveState", "--value", unit(role)) == b"active"


def check():
    require(available(), "Always on requires a Linux systemd user session.")
    require(
        Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
        == Path.home() / ".config",
        "Always on requires the standard ~/.config directory.",
    )
    ctl("show", "-p", "Version", "--value")


def check_kvm():
    # A new SSH shell can see a newly granted kvm group while the long-lived
    # user manager still has the old groups. Catch that before asking for keys.
    host.command(
        "systemd-run",
        "--user",
        "--quiet",
        "--wait",
        "--pipe",
        "--collect",
        "/usr/bin/test",
        "-w",
        "/dev/kvm",
        raw=True,
        error="Your systemd user services cannot access /dev/kvm. If you just joined the kvm group, reboot and repeat setup.",
    )


def contents(target):
    # Follow the installer's stable link across upgrades. An extracted archive
    # or a checkout instead uses its own interpreter, never one found on PATH.
    link = target.home / ".local/bin/ansi-coworker"
    if (
        bootstrap.BUNDLED_HOST.is_dir()
        and link.resolve() == Path(sys.prefix).parent / "bin/ansi-coworker"
    ):
        command = '"%h/.local/bin/ansi-coworker"'
    else:
        path = sys.executable
        require(
            path.isprintable() and os.path.isabs(path), "Use an absolute Python path."
        )
        escaped = path.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        command = f'"{escaped}" -IB -m ansi_coworker'
    # Clear the manager's inherited environment before loading private files.
    return (
        MARKER
        + f"""[Unit]
Description=ansi-coworker %i
StartLimitIntervalSec=0

[Service]
Type=exec
ExecStart=:/usr/bin/env -i "HOME=%h" "PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin" {command} _service %i
UMask=0077
Restart=always
RestartSec=10s
KillSignal=SIGINT
KillMode=mixed
TimeoutStopSec=45s
StandardOutput=null
StandardError=null

[Install]
WantedBy=default.target
"""
    )


def remove(target):
    if not installed(target):
        return
    path = template(target)
    require(path.resolve() == path, f"Check symbolic links in {path} before removal.")
    host.private_file(path)
    ctl("disable", "--now", *map(unit, ROLES))
    path.unlink()
    ctl("daemon-reload")


@contextmanager
def install(target, redirect):
    """Start through systemd first. Enable at boot only after a healthy connection."""
    require(
        not routing.temporary(redirect),
        "Always on needs Funnel or a stable HTTPS hostname.",
    )
    check()
    path = template(target)
    require(
        path.resolve() == path and not path.exists(),
        f"Keep the existing {path}. Check it before installing.",
    )
    for parent in path.parents:
        if parent.exists():
            info = parent.stat()
            require(
                info.st_uid == os.getuid() and not info.st_mode & 0o022,
                f"Use an owned, non-shared directory at {parent}.",
            )
        if parent == target.home:
            break
    for role in ROLES:
        require(
            ctl("show", "-p", "LoadState", "--value", unit(role)) == b"not-found",
            f"Check the existing {unit(role)} before installing.",
        )
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    settings.save(path, contents(target))
    try:
        ctl("daemon-reload")
        yield
        ctl("enable", *map(unit, ROLES))
        if (
            host.command(
                "loginctl",
                "show-user",
                str(os.getuid()),
                "-p",
                "Linger",
                "--value",
                raw=True,
                error="Could not check login lingering.",
            )
            != b"yes"
        ):
            host.command(
                "loginctl",
                "enable-linger",
                raw=True,
                error='Run sudo loginctl enable-linger "$USER" and retry Always on in setup.',
            )
    except BaseException:
        remove(target)
        raise
