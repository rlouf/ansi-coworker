"""Publish the guided receiver through Tailscale's persistent HTTPS proxy."""

import os
import shutil
import subprocess
import sys

from . import host, settings
from .host import require
from .install import private_file

SOCKET = "funnel.sock"
INSTALL = (
    "Install or update the open-source tailscale and tailscaled (brew install tailscale). "
    "The sandboxed Mac apps cannot publish Unix sockets. You can also use Quick Tunnel."
    if sys.platform == "darwin"
    else "Install or update Tailscale at https://tailscale.com/download/linux then select Funnel again."
)
CONFLICT = "Tailscale Serve or Funnel already uses port 443. Check 'tailscale serve status' or choose another endpoint."
REPAIR = "Check 'tailscale funnel status'. Stop the agent and run ./ansi-coworker setup to reconnect."


def selected(target, redirect):
    # A user-supplied ts.net hostname can have its own reverse proxy.
    if not redirect.endswith(".ts.net" + settings.CALLBACK):
        return False
    path = target.state / "funnel.url"
    private_file(path)
    return path.exists() and path.read_text() == redirect


def environment():
    # Keep model credentials, webhook secrets and other shell variables out.
    return {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}


def sudo(*args):
    # Tailscale may display a one-use sign-in or policy approval link.
    require(shutil.which("sudo"), "Install sudo or choose another endpoint.")
    with open("/dev/tty", "w") as terminal:
        result = subprocess.run(
            ["sudo", "tailscale", *args],
            env=environment(),
            stdout=terminal,
            stderr=terminal,
            check=False,
        )
    require(
        result.returncode == 0, "Tailscale could not complete the request. " + REPAIR
    )


def address(*, interactive=False):
    require(shutil.which("tailscale"), INSTALL)
    status = host.command(
        "tailscale",
        "status",
        "--json",
        "--peers=false",
        env=environment(),
        error="Start tailscaled and sign in with 'sudo tailscale up'.",
    )
    require(isinstance(status, dict), REPAIR)
    if interactive and status.get("BackendState") in ("NeedsLogin", "Stopped"):
        from . import ui, wizard

        ui.note(
            "Follow Tailscale's sign-in link in your browser to connect this host to your tailnet."
        )
        if wizard.confirm("Run sudo tailscale up now?"):
            sudo("up")
            return address()
    node = status.get("Self")
    require(
        status.get("BackendState") == "Running" and isinstance(node, dict),
        "Sign in with 'sudo tailscale up' and approve this device before continuing.",
    )
    name = node.get("DNSName")
    tailnet = status.get("CurrentTailnet") or {}
    require(
        isinstance(tailnet, dict)
        and tailnet.get("MagicDNSEnabled") is not False
        and isinstance(name, str)
        and name.removesuffix(".").endswith(".ts.net"),
        "Enable MagicDNS for this tailnet and check the device's ts.net hostname.",
    )
    return settings.validate("endpoint", "https://" + name.removesuffix("."))


def configured(target, redirect):
    """Only reuse the dedicated socket. Never convert a private Serve route."""
    data = host.command(
        "tailscale", "funnel", "status", "--json", env=environment(), error=REPAIR
    )
    authority = (
        redirect.removeprefix("https://").removesuffix(settings.CALLBACK) + ":443"
    )
    proxy = "unix:" + str(target.state / SOCKET)
    expected = {
        "TCP": {"443": {"HTTPS": True}},
        "Web": {authority: {"Handlers": {"/": {"Proxy": proxy}}}},
        "AllowFunnel": {authority: True},
    }

    def port443(config):
        require(isinstance(config, dict), REPAIR)
        result = {}
        for key in expected:
            entries = config.get(key, {})
            require(isinstance(entries, dict), REPAIR)
            matches = {k: v for k, v in entries.items() if k.split(":")[-1] == "443"}
            if matches:
                result[key] = matches
        return result

    current = port443(data)
    foreground = data.get("Foreground", {})
    require(
        isinstance(foreground, dict)
        and not any(port443(c) for c in foreground.values()),
        CONFLICT,
    )
    require(not current or current == expected, CONFLICT)
    return bool(current)


def check(target, redirect):
    if not selected(target, redirect):
        return False
    require(address() == redirect and configured(target, redirect), REPAIR)
    return True


def supports_socket():
    try:
        result = subprocess.run(
            ["tailscale", "funnel", "--help"],
            env=environment(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and b"unix:" in result.stdout


def available(target):
    """Recommend Funnel only on a signed-in device with an available route."""
    try:
        redirect = address()
        return configured(target, redirect) or supports_socket()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def setup(target):
    from . import ui, wizard

    ui.heading("Tailscale Funnel")
    if sys.platform == "darwin":
        ui.note(
            "Funnel needs open-source tailscaled on macOS for Unix socket forwarding."
        )
    redirect = address(interactive=True)
    ready = configured(target, redirect)
    if ready and selected(target, redirect):
        return redirect
    ui.value("Public HTTPS address", redirect.removesuffix(settings.CALLBACK))
    ui.value("Private socket", target.state / SOCKET)
    ui.warn("Anyone on the internet can reach the Linear callback and signed webhook.")
    ui.note(
        "Funnel persists across reboots. Stopping ansi closes its private socket but leaves Funnel configured."
    )
    if not ready:
        require(supports_socket(), INSTALL)
        ui.note(
            "Tailscale may ask for approval to enable HTTPS and allow Funnel for all tailnet members."
        )
        require(
            wizard.confirm(
                "Use sudo to publish this private socket with Tailscale Funnel?"
            ),
            "Funnel setup cancelled.",
        )
        # An admin could have changed the configuration during the prompt.
        require(address() == redirect and not configured(target, redirect), REPAIR)
        sudo("funnel", "--bg", "--https=443", "unix:" + str(target.state / SOCKET))
        require(address() == redirect and configured(target, redirect), REPAIR)
    else:
        require(
            wizard.confirm("Use this existing public Funnel for ansi?"),
            "Funnel setup cancelled.",
        )
    settings.save(target.state / "funnel.url", redirect)
    return redirect
