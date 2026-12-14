"""Private ansi host for the official, read-only GitHub MCP server."""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import bootstrap, host, ui, wizard
from .host import require
from .install import LISTENER

# Same host revision as the SDK. Releases 0.10.0 and 0.10.1 lack MCP hooks.
REVISION = "487cfbd4ca74082a6027f1b5146d9a99099ce718"
PLUGIN = "github-reads"
SERVER = "github-mcp-server"


def home(target):
    return target.data / f"github-host-{REVISION[:12]}"


def build(root):
    """Build only the two host binaries. Keep using the release's Linux guest."""
    if not shutil.which("cargo") and sys.platform == "darwin" and shutil.which("brew"):
        if wizard.confirm("Install Rust with Homebrew for this build?"):
            require(
                subprocess.run(["brew", "install", "rust"], check=False).returncode
                == 0,
                "Install Rust 1.91 or later, then retry setup --github.",
            )
    require(
        shutil.which("cargo") and shutil.which("git"),
        "Install Git and Rust 1.91 or later, then retry ./ansi-coworker setup --github.",
    )
    ui.busy(
        "Building ansi with MCP call hooks. The first build can take several minutes…"
    )
    env = {
        k: os.environ[k]
        for k in (
            "PATH",
            "HOME",
            "CARGO_HOME",
            "RUSTUP_HOME",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "no_proxy",
        )
        if k in os.environ
    }
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:

        def run(*cmd):
            result = subprocess.run(
                cmd,
                cwd=tmp,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
            )
            require(
                result.returncode == 0,
                f"{cmd[0]} {cmd[1]} failed. Check GitHub access, disk space and Rust 1.91+. See docs/runtime.md.",
            )
            return result.stdout.strip()

        run("git", "init", "-q")
        run("git", "fetch", "--depth=1", "https://github.com/rlouf/ansi.git", REVISION)
        run("git", "checkout", "--detach", "FETCH_HEAD")
        require(
            run("git", "rev-parse", "HEAD") == REVISION.encode(),
            "Unexpected ansi revision.",
        )
        command = [
            "cargo",
            "build",
            "--locked",
            "--release",
            "--bin",
            "ansi",
            "--bin",
            "ansi-runtime",
        ]
        started = time.monotonic()
        with subprocess.Popen(
            command,
            cwd=tmp,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as build:
            try:
                while True:
                    try:
                        result = build.wait(timeout=30)
                        break
                    except subprocess.TimeoutExpired:
                        elapsed = int(time.monotonic() - started)
                        ui.busy(
                            f"Building the GitHub runtime… {elapsed // 60}:{elapsed % 60:02} elapsed"
                        )
            except BaseException:
                build.terminate()
                raise
        require(
            result == 0,
            "Cargo build failed. Check Rust 1.91+, disk space and the build steps in docs/runtime.md.",
        )
        for name in ("ansi", "ansi-runtime"):
            shutil.copy(Path(tmp) / "target/release" / name, root / "bin" / name)


def prepare(target):
    """Publish a complete host only after checking both hooks without credentials."""
    dest = home(target)
    if dest.exists():
        return
    ui.note(
        "GitHub needs a private build of ansi with MCP call hooks and GitHub MCP Server 2.3.0."
    )
    ui.note("This uses Git and Rust 1.91+. Your usual ansi install stays in place.")
    require(
        wizard.confirm("Download and build these tools for Coworker?"),
        "Skipped GitHub. Linear is unchanged.",
    )
    with tempfile.TemporaryDirectory(dir=target.data) as tmp:
        root = Path(tmp) / "host"
        root.mkdir()
        bootstrap.unpack(SERVER, root / "bin")
        build(root)
        env = {
            "HOME": str(root),
            "PATH": str(root / "bin") + os.pathsep + os.environ["PATH"],
        }
        for name in (LISTENER, PLUGIN):
            host.command(
                "ansi",
                "plugins",
                "install",
                target.checkout / "plugins" / name,
                "--no-connect",
                cwd=target.checkout / "live",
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
            cwd=target.checkout / "live",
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
        (root / ".ansi/models.toml").symlink_to(target.profile)
        root.rename(dest)
    ui.ok("Installed GitHub MCP Server and verified both policy hooks")


def runtime(target, env, repo, token):
    root = home(target)
    message = "Check the private GitHub host, then run ./ansi-coworker setup --github."
    require(root.resolve() == root and root.is_dir(), message)
    # A workspace plugin takes precedence over an installed one. Do not give
    # a substituted plugin access to the operator's GitHub credential.
    for name in (PLUGIN, LISTENER):
        manifest = root / ".ansi/plugins" / name / "plugin.yaml"
        require(
            not (target.workspace / "plugins" / name).exists()
            and manifest.resolve() == manifest
            and manifest.is_file()
            and manifest.read_bytes()
            == (target.checkout / "plugins" / name / "plugin.yaml").read_bytes(),
            f"Check the {name} manifest before using GitHub.",
        )
    for name in ("ansi", "ansi-runtime", SERVER):
        binary = root / "bin" / name
        require(
            binary.resolve() == binary
            and binary.is_file()
            and os.access(binary, os.X_OK),
            message,
        )
    guest = shutil.which("ansi-shell-guest", path=env["PATH"])
    require(guest, "Install the paired ansi-shell-guest binary.")
    return dict(
        env,
        HOME=str(root),
        CODEX_HOME=str(target.home / ".codex"),
        PATH=str(root / "bin") + os.pathsep + env["PATH"],
        MINIMAL_VM_EXECUTOR=guest,
        ANSI_LINEAR_GITHUB_REPO=repo,
        GITHUB_PERSONAL_ACCESS_TOKEN=token,
    )
