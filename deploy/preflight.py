"""Local service checks. Never relay provider errors, command output or credentials."""

import argparse
import os
import shutil
import sqlite3
import sys
import tomllib
from pathlib import Path

from ansi_coworker import host
from ansi_coworker.bridge import state
from ansi_coworker.bridge.linear import Config
from ansi_coworker.host import command, require, storage

RELEASE = Path(__file__).resolve().parents[1]
LISTENER = "liaison-listener"


def receiver(root):
    if not host.binding(root, Config.load(), os.environ):
        print(
            "No installation yet. Complete Linear authorization before checking readiness."
        )


def virtualization():
    host.virtualization()
    for key in ("MINIMAL_VM_KERNEL", "MINIMAL_VM_INITRD"):
        path = Path(os.getenv(key, ""))
        require(
            path.is_file() and os.access(path, os.R_OK), f"missing or unreadable {key}"
        )


def model(probe):
    host.model(probe, command)


def check_share(workspace):
    # ansi resolves a nonempty relative project name beneath the shared root.
    require(
        os.getenv("ANSI_SHELL_WORKSPACE_ROOT") == str(workspace.parent)
        and list(workspace.parent.iterdir()) == [workspace],
        "share the dedicated parent containing only live/ with the guest",
    )


def runtime(workspace, probe):
    storage(Path.home())
    virtualization()
    require(
        not any(
            os.getenv(k)
            for k in (
                "LINEAR_CLIENT_SECRET",
                "LINEAR_WEBHOOK_SECRET",
                "GITHUB_WEBHOOK_SECRET",
                "ANSI_LINEAR_PUBLISH_TOKEN",
                "ANSI_SHELL_CONTROLLER",
            )
        ),
        "remove receiver credentials and shell overrides from runtime",
    )
    check_share(workspace)
    require(
        Path.cwd() == workspace
        and not os.access(workspace.parent, os.W_OK)
        and not os.access(workspace, os.W_OK)
        and not os.access(RELEASE, os.W_OK),
        "use the canonical, read-only release and workspace",
    )
    config = (workspace / "ansi.toml").read_bytes()
    require(
        config == (RELEASE / "live/ansi.toml").read_bytes()
        and not {"http", "ninep"}.intersection(tomllib.loads(config.decode())),
        "restore the reviewed Unix-only ansi.toml",
    )
    host.version(command)
    for name in ("ansi", "ansi-runtime", "ansi-shell-guest", "ansi-coworker"):
        exe = shutil.which(name)
        require(
            exe and Path(exe).resolve().is_relative_to(RELEASE),
            f"unexpected or missing {name} executable",
        )
    plugins = Path.home() / ".ansi/plugins"
    manifest = plugins / LISTENER / "plugin.yaml"
    error = "install only the reviewed global liaison-listener plugin"
    require(
        manifest.is_file()
        and not manifest.is_symlink()
        and manifest.resolve() == manifest
        and list(plugins.iterdir()) == [plugins / LISTENER]
        and not any((workspace / "plugins").iterdir())
        and manifest.read_bytes()
        == (RELEASE / "plugins" / LISTENER / "plugin.yaml").read_bytes(),
        error,
    )
    plugin = command("ansi", "plugins", "show", LISTENER, "--json", error=error)
    require(
        plugin["scope"] == "global"
        and plugin["auth_ok"]
        and plugin["listener"]["command"] == ["ansi-coworker", "listen"]
        and plugin["listener"]["http"] is False,
        error,
    )
    model(probe)
    command(
        "ansi",
        "doctor",
        raw=True,
        error="ansi doctor failed. Check the workspace and profile.",
    )


def running(workspace):
    report = command(
        "ansi-coworker",
        "health",
        allow_failure=True,
        error="cannot read receiver health",
    )
    require("listener" in report, "receiver store missing or unavailable")
    require(report["receiver"] == "running", "receiver stopped")
    require(
        report["listener"]["status"] == "connected",
        "liaison-listener disconnected. Check runtime and plugin.",
    )
    require(report["access"] == "enabled", "Linear installation missing or revoked")
    error = "expected the dedicated runtime and its private Unix socket"
    status = command("ansi", "runtime", "status", "--json", error=error)
    socket = Path(status["socket"] or "/")
    require(
        status["status"] == "running"
        and status["project_root"] == str(workspace)
        and socket.is_socket()
        and socket.resolve().is_relative_to(os.environ["XDG_RUNTIME_DIR"])
        and socket.parent.stat().st_mode & 0o077 == 0,
        error,
    )
    require(not report["alerts"], "inspect local ansi-coworker health alerts")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["receiver", "runtime", "running"])
    parser.add_argument(
        "--probe-model", action="store_true", help="send a small provider request"
    )
    args = parser.parse_args()
    require(
        not args.probe_model or args.role == "runtime",
        "probe the model under the runtime identity",
    )
    require(os.getuid() != 0, "run as the dedicated non-root service user")
    root = state.directory()
    storage(root)
    workspace = Path(os.environ["ANSI_LINEAR_WORKSPACE"])
    require(
        workspace.is_dir() and workspace.resolve() == workspace,
        "invalid workspace path",
    )
    if args.role == "runtime":
        runtime(workspace, args.probe_model)
    else:
        receiver(root)
        if args.role == "running":
            running(workspace)
    print(f"{args.role} checks passed")


if __name__ == "__main__":
    try:
        main()
    except (OSError, sqlite3.Error, KeyError, TypeError, tomllib.TOMLDecodeError):
        sys.exit(
            "Cannot read deployment configuration or state. Check permissions and versions."
        )
    except ValueError as exc:
        sys.exit(str(exc))
