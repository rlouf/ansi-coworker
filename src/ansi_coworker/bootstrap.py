"""Pinned tools and boot files for setup, deployment and CI. Runs before uv exists."""

import hashlib
import io
import os
import shlex
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

# Wheels carry a private copy. Editable installs use the same files in the
# source tree. Never search the caller's directory for executable templates.
PACKAGE = Path(__file__).resolve().parent
CHECKOUT = (
    PACKAGE.parent.name == "src" and (PACKAGE.parents[1] / "pyproject.toml").is_file()
)
RESOURCES = PACKAGE.parents[1] if CHECKOUT else PACKAGE / "_assets"
# Only the standalone archive contains this directory. The host, runtime
# and guest must come from the same verified release even after a brew upgrade.
BUNDLED_HOST = RESOURCES / "host"

COMMAND = "ansi-coworker"
if CHECKOUT:
    COMMAND = (
        "./ansi-coworker"
        if Path.cwd() == RESOURCES
        else shlex.quote(str(RESOURCES / "ansi-coworker"))
    )

ANSI_VERSION = "0.11.0"
RELEASE = f"rlouf/ansi/releases/download/v{ANSI_VERSION}"
DIGESTS = {
    "x86_64": "6b2fa727e47aade719cbf2639540f20dc0a990ee57f1cbc12fa1709a2f0971a4",
    "aarch64": "dd4396d0ba91754ac5b18ca8afb93a61d1428337ab6b19871d5b255172356aa0",
}
LINUX = {
    "github-mcp-server": (
        "github/github-mcp-server/releases/download/v2.3.0/github-mcp-server_Linux_x86_64.tar.gz",
        "c420926e6a59bf29b18eb80c36f0f48fafb733c3c008bb1d487c294f4d3c6fd7",
        ("github-mcp-server",),
    ),
    "uv": (
        "astral-sh/uv/releases/download/0.13.9/uv-x86_64-unknown-linux-gnu.tar.gz",
        "a7fbaff2b9a271d85c1bdb540941090fd1ce011797b4abeb48e4dcd39c2471d5",
        ("uv-x86_64-unknown-linux-gnu/uv",),
    ),
    "ansi": (
        f"{RELEASE}/ansi-{ANSI_VERSION}-x86_64-unknown-linux-gnu.tar.gz",
        "8c211540872d9102d11ccc4a8e4905da248c5403304deb4ccd2db1ab4ff686aa",
        ("ansi", "ansi-runtime", "ansi-shell-guest"),
    ),
    "cloudflared": (
        "cloudflare/cloudflared/releases/download/2026.12.0/cloudflared-linux-amd64",
        "55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef",
        (),
    ),
}
LINUX_ARM64 = {
    "github-mcp-server": (
        "github/github-mcp-server/releases/download/v2.3.0/github-mcp-server_Linux_arm64.tar.gz",
        "6f79d97406ab6ac5a19f418f25ad5eca2a739f8d651d3b59595cbb90c0b8b648",
        ("github-mcp-server",),
    ),
    "uv": (
        "astral-sh/uv/releases/download/0.13.9/uv-aarch64-unknown-linux-gnu.tar.gz",
        "0797542018e541a9288855df555c8077eed06f7a47d206362030480e8ecc9f3d",
        ("uv-aarch64-unknown-linux-gnu/uv",),
    ),
    "ansi": (
        f"{RELEASE}/ansi-{ANSI_VERSION}-aarch64-unknown-linux-gnu.tar.gz",
        "f7f7e7b7ad3774418a3ee59644b51f5f53fd862c6ba5baeb690f3f0669e55679",
        ("ansi", "ansi-runtime", "ansi-shell-guest"),
    ),
    "cloudflared": (
        "cloudflare/cloudflared/releases/download/2026.12.0/cloudflared-linux-arm64",
        "113022beb797eb4bb1fa4a32f451aac7ea013dbfad1a55ee22b59c424bf2d373",
        (),
    ),
}
MACOS = {
    "github-mcp-server": (
        "github/github-mcp-server/releases/download/v2.3.0/github-mcp-server_Darwin_arm64.tar.gz",
        "dbe8322b27ab50af8e378e0ceebabb98512ac481e498bd5d239d95a8c2a8a93e",
        ("github-mcp-server",),
    ),
    "uv": (
        "astral-sh/uv/releases/download/0.13.9/uv-aarch64-apple-darwin.tar.gz",
        "5aeca67f2283f75235de40d0bd9c0a5bbc5fce23b6d48b3bf9fa1b2db08382ca",
        ("uv-aarch64-apple-darwin/uv",),
    ),
    "ansi": (
        f"{RELEASE}/ansi-{ANSI_VERSION}-aarch64-apple-darwin.tar.gz",
        "dd926c6906690fe2ecf3564efb3249f070e602ae7731a37ff966f968ff4b9cdf",
        ("ansi", "ansi-runtime", "ansi-shell-guest"),
    ),
    "cloudflared": (
        "cloudflare/cloudflared/releases/download/2026.12.0/cloudflared-darwin-arm64.tgz",
        "898c3fbb9660b56c1badc03e9cb978e9c503c206dc9ce611126da681de726d60",
        ("cloudflared",),
    ),
}


def tools():
    machine = os.uname().machine
    if sys.platform == "darwin":
        if machine not in ("arm64", "aarch64"):
            raise ValueError(
                "Use an Apple Silicon Mac with a native arm64 terminal and Python. "
                "Intel Macs and Rosetta are unsupported. Run make demo offline."
            )
        return MACOS
    if sys.platform == "linux":
        if machine == "aarch64":
            return LINUX_ARM64
        if machine == "x86_64":
            return LINUX
    raise ValueError(
        "Use Apple Silicon macOS or Linux on x86-64 or ARM64, or run make demo offline."
    )


def unpack(tool, destination):
    """Verify the archive before staging only the files needed by the host."""
    if tool == "boot":
        arch = "aarch64" if sys.platform == "darwin" else os.uname().machine
        source, digest = f"{RELEASE}/ansi-microvm-{arch}.tar.gz", DIGESTS[arch]
        members = ("vmlinuz", "initramfs.cpio.gz")
    else:
        source, digest, members = tools()[tool]
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"Choose a fresh directory for {tool}.")
    if __name__ == "__main__":
        print(f"  Downloading {tool} from GitHub and checking SHA-256…", flush=True)
    try:
        with urllib.request.urlopen(
            "https://github.com/" + source, timeout=60
        ) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"{tool} checksum mismatch. Nothing installed.")
        with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
            stage = Path(tmp) / "files"
            stage.mkdir(mode=0o700)
            if members:
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                    for member in members:
                        contents = archive.extractfile(member).read()
                        target = stage / Path(member).name
                        target.write_bytes(contents)
                        target.chmod(0o600 if tool == "boot" else 0o700)
            else:
                (stage / tool).write_bytes(data)
                (stage / tool).chmod(0o700)
            stage.rename(destination)
    except (OSError, KeyError, tarfile.TarError):
        raise ValueError(
            f"Could not install {tool}. Check GitHub access and disk space, then retry."
        ) from None
    return destination


def install_name():
    """Keep the original workspace and its delivery store together on upgrade."""
    roots = (Path.home() / ".local/state", Path.home() / ".local/share")
    if any(os.path.lexists(root / "ansi-linear") for root in roots):
        if any(os.path.lexists(root / "ansi-coworker") for root in roots):
            raise ValueError(
                "Found both ansi-linear and ansi-coworker data. "
                "Check the installation paths in docs/setup.md before continuing."
            )
        return "ansi-linear"
    return "ansi-coworker"


def path(tool):
    if tool == "ansi" and not CHECKOUT and BUNDLED_HOST.is_dir():
        return BUNDLED_HOST / "ansi"
    return Path.home() / ".local/opt" / install_name() / tools()[tool][1][:16] / tool


def install(tool):
    binary = path(tool)
    if binary.parent == BUNDLED_HOST:
        return binary
    root = binary.parent.parent
    if not os.getuid():
        raise ValueError("Run setup as a regular user without sudo.")
    if root.resolve() != root or root.is_relative_to(RESOURCES):
        raise ValueError(f"Keep {root} outside the checkout and free of links.")
    for folder in (Path.home(), root.parent.parent, root.parent):
        if folder.exists() and (
            folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o022
        ):
            raise ValueError("Use owned, non-shared directories under ~/.local/opt.")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (
        root.stat().st_uid != os.getuid()
        or root.stat().st_mode & 0o022
        or binary.parent.is_symlink()
    ):
        raise ValueError(f"Check ownership and permissions of {root}.")
    if not binary.is_file() or binary.is_symlink():
        unpack(tool, binary.parent)
    return binary


if __name__ == "__main__":
    os.umask(0o077)
    try:
        if len(sys.argv) == 3 and sys.argv[1] in ("ansi", "boot"):
            unpack(sys.argv[1], Path(sys.argv[2]))
            sys.exit(0)
        if sys.argv[1:2] != ["--launcher"]:
            sys.exit("Usage: bootstrap.py {ansi,boot} DIRECTORY")
        if sys.argv[2:] in ([], ["-h"], ["--help"]) and not path("uv").is_file():
            print(
                "Usage: ./ansi-coworker [COMMAND] [OPTIONS]\n"
                "Run ./ansi-coworker setup in a terminal to start or resume setup.\n"
                "Install uv for all commands and their help."
            )
            sys.exit(0)
        if (
            sys.argv[2:] in (["setup", "--help"], ["setup", "-h"])
            and not path("uv").is_file()
        ):
            print(
                "Usage: ./ansi-coworker setup [OPTIONS]\n"
                "Run setup to install uv and start or resume the wizard.\n"
                "--check          Inspect the installation\n"
                "--github         Connect GitHub after Linear\n"
                "--prepare-only   Prepare files for manual startup\n"
                "--config FILE    Preview a TOML file (--apply to save)\n"
                "--discard-draft  Forget unfinished answers only"
            )
            sys.exit(0)
        if not path("uv").is_file() and not (
            sys.stdin.isatty()
            and sys.argv[2:] == ["setup"]
            and input(
                f"Install uv 0.13.9 in ~/.local/opt/{install_name()} for this user? [y/N] "
            )
            .strip()
            .lower()
            in ("y", "yes")
        ):
            sys.exit(
                "Run cd ~/ansi-coworker && ./ansi-coworker setup to resume.\nInstall uv from https://docs.astral.sh/uv/ or run make demo offline."
            )
        uv = install("uv")
        os.environ["PATH"] = str(uv.parent) + os.pathsep + os.environ["PATH"]
        launcher = str(RESOURCES / "ansi-coworker")
        os.execv(launcher, [launcher, *sys.argv[2:]])
    except (OSError, ValueError) as error:
        sys.exit(str(error))
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
