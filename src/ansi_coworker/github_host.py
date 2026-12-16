"""Private ansi host for the official, read-only GitHub MCP server."""

import os
import tempfile
from pathlib import Path

from . import bootstrap, host
from .bootstrap import COMMAND
from .github_app import OWNER
from .host import require
from .install import LISTENER

PLUGIN = "github-reads"
WORK = "github-work"
SERVER = "github-mcp-server"
# Version the bundled agent, schema and helper independently of the Rust host.
CODING_WORKSPACE = "work-v3"


def home(target, coding=False):
    profile = "github-app" if coding else "github-host"
    # Keep the existing private workspace when upgrading a source-built host.
    legacy = target.data / f"{profile}-487cfbd4ca74"
    return legacy if legacy.exists() else target.data / profile


def coding_workspace(target, root):
    dest = root / CODING_WORKSPACE
    if not dest.exists():
        # Also runs when upgrading an existing App profile on restart. Keep
        # older workspaces outside the new guest mount, including local edits.
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp) / "work"
            stage.mkdir(mode=0o700)
            target.prepare_workspace(stage)
            stage.rename(dest)
    return dest / "live"


def manifests(target, coding):
    plugins = target.bundle / "plugins"
    common = {LISTENER: plugins / LISTENER}
    if coding:
        return {**common, PLUGIN: plugins / "app" / PLUGIN, WORK: plugins / WORK}
    return {**common, PLUGIN: plugins / PLUGIN}


def _plugins(target, root, release, *, install=()):
    """Check policy hooks on new and reused profiles without credentials."""
    env = {
        "HOME": str(root),
        "PATH": os.pathsep.join((str(release), str(root / "bin"), target.tools_path())),
    }
    for name, source in install:
        host.command(
            "ansi",
            "plugins",
            "install",
            source,
            "--no-connect",
            cwd=target.bundle / "live",
            env=env,
            raw=True,
            error=f"Could not install {name} in the private profile.",
        )
    info = host.command(
        "ansi",
        "plugins",
        "show",
        PLUGIN,
        "--json",
        cwd=target.bundle / "live",
        env=env,
        error="Could not verify the GitHub plugin.",
    )
    require(
        all(
            info.get("hooks", {}).get(h) == ["ansi-coworker-github-policy"]
            for h in ("before-call", "after-call")
        ),
        "GitHub requires both MCP policy hooks. See docs/runtime.md.",
    )


def prepare(target, *, coding=False):
    """Publish a complete host only after checking both hooks without credentials."""
    # Reuse the checksum-pinned host and guest installed by guided setup.
    if not bootstrap.path("ansi").is_file():
        target.progress(f"Downloading and verifying ansi {bootstrap.ANSI_VERSION}…")
    release = bootstrap.install("ansi").parent
    dest = home(target, coding)
    if dest.exists():
        require(
            dest.resolve() == dest and dest.is_dir(), "Check the private GitHub host."
        )
        _plugins(target, dest, release)
        return
    with tempfile.TemporaryDirectory(dir=target.data) as tmp:
        root = Path(tmp) / "host"
        root.mkdir()
        target.progress("Downloading and verifying GitHub MCP Server…")
        bootstrap.unpack(SERVER, root / "bin")
        _plugins(target, root, release, install=manifests(target, coding).items())
        (root / ".ansi/models.toml").symlink_to(target.profile)
        if coding:
            coding_workspace(target, root)
        root.rename(dest)
    target.progress("Installed GitHub MCP Server and verified both policy hooks")


def runtime(target, env, connection):
    root = home(target, bool(connection.app))
    message = f"Check the private GitHub host, then run {COMMAND} setup --github."
    require(root.resolve() == root and root.is_dir(), message)
    # A workspace plugin takes precedence over an installed one. Do not give
    # a substituted plugin access to the operator's GitHub credential.
    workspace = coding_workspace(target, root) if connection.app else target.workspace
    require(workspace.resolve() == workspace and workspace.is_dir(), message)
    for name, source in manifests(target, connection.app).items():
        manifest = root / ".ansi/plugins" / name / "plugin.yaml"
        require(
            not (workspace / "plugins" / name).exists()
            and manifest.resolve() == manifest
            and manifest.is_file()
            and manifest.read_bytes() == (source / "plugin.yaml").read_bytes(),
            f"Check the {name} manifest before using GitHub.",
        )
    release = bootstrap.path("ansi").parent
    for binary in (
        release / "ansi",
        release / "ansi-runtime",
        release / "ansi-shell-guest",
        root / "bin" / SERVER,
    ):
        require(
            binary.resolve() == binary
            and binary.is_file()
            and os.access(binary, os.X_OK),
            message,
        )
    if connection.app:
        env.update(connection.app.values())
        env[OWNER] = connection.reviewer or "0"
    else:
        env["GITHUB_PERSONAL_ACCESS_TOKEN"] = connection.token
    return dict(
        env,
        HOME=str(root),
        CODEX_HOME=env.get("CODEX_HOME", str(target.home / ".codex")),
        # Older GitHub profiles also contain private builds of ansi. Always
        # select the paired release first, leaving those files untouched.
        PATH=os.pathsep.join((str(release), str(root / "bin"), env["PATH"])),
        MINIMAL_VM_EXECUTOR=str(release / "ansi-shell-guest"),
        ANSI_LINEAR_GITHUB_REPO=connection.repo,
        ANSI_LINEAR_WORKSPACE=str(workspace),
        ANSI_SHELL_WORKSPACE_ROOT=str(workspace.parent),
    )
