"""Pinned tools and boot files for setup, deployment and CI. Runs before uv exists."""

import gzip
import hashlib
import io
import os
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ANSI_VERSION = "0.10.0"
RELEASE = f"rlouf/ansi/releases/download/v{ANSI_VERSION}"
DIGESTS = {
    "x86_64": "e519b3746c3b1979e923bd5c92583036faec0f9c854b5f27704f31776a99a8ed",
    "aarch64": "07a4ced5d7adbb1117901168824b1ba6374a9aa5b4e1013f6936fe166ae5d01d",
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
        "940bf6e87b2d0f093b8af3229ad7fc82e9bbcc24dc305dc88dbbc19864d1d2c2",
        ("ansi", "ansi-runtime", "ansi-shell-guest"),
    ),
    "cloudflared": (
        "cloudflare/cloudflared/releases/download/2026.12.0/cloudflared-linux-amd64",
        "55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef",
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
        "9d7790e374fc34c2acb3a4f4998f1250620c608a7be5c07cc75776a890f5f1a0",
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
    if sys.platform == "linux" and machine == "x86_64":
        return LINUX
    raise ValueError(
        "Use Apple Silicon macOS or x86-64 Linux, or run make demo offline."
    )


def single_open(initrd):
    # The Linux virtio console only permits one opener. Share the
    # read/write descriptor between the guest's stdin and stdout.
    old = b"--guest-stdio < /dev/virtio-ports/ansi-executor > /dev/virtio-ports/ansi-executor"
    new = b"--guest-stdio 0<> /dev/virtio-ports/ansi-executor 1>&0"
    cpio = gzip.decompress(initrd)
    if not cpio.startswith(b"070701") or cpio.count(old) != 1:
        raise ValueError("Unexpected ansi v0.10.0 initramfs")
    # Keep the newc file length, offsets, modes and ownership intact.
    return gzip.compress(cpio.replace(old, new.ljust(len(old))), mtime=0)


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
                        if member == "initramfs.cpio.gz" and sys.platform == "linux":
                            contents = single_open(contents)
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
    return Path.home() / ".local/opt" / install_name() / tools()[tool][1][:16] / tool


def install(tool):
    binary = path(tool)
    root = binary.parent.parent
    if not os.getuid():
        raise ValueError("Run setup as a regular user without sudo.")
    if root.resolve() != root or root.is_relative_to(Path.cwd().resolve()):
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
                "Install uv from https://docs.astral.sh/uv/ or run make demo offline."
            )
        uv = install("uv")
        os.environ["PATH"] = str(uv.parent) + os.pathsep + os.environ["PATH"]
        os.execv("./ansi-coworker", ["./ansi-coworker", *sys.argv[2:]])
    except (OSError, ValueError) as error:
        sys.exit(str(error))
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
