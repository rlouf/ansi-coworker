"""Checksum-pinned tools for the interactive installer. Runs before uv exists."""

import hashlib
import os
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

TOOLS = {
    "uv": (
        "astral-sh/uv/releases/download/0.13.9/uv-x86_64-unknown-linux-gnu.tar.gz",
        "a7fbaff2b9a271d85c1bdb540941090fd1ce011797b4abeb48e4dcd39c2471d5",
        ("uv-x86_64-unknown-linux-gnu/uv",),
    ),
    "ansi": (
        "rlouf/ansi/releases/download/v0.10.0/ansi-0.10.0-x86_64-unknown-linux-gnu.tar.gz",
        "940bf6e87b2d0f093b8af3229ad7fc82e9bbcc24dc305dc88dbbc19864d1d2c2",
        ("ansi", "ansi-runtime", "ansi-shell-guest"),
    ),
    "cloudflared": (
        "cloudflare/cloudflared/releases/download/2026.12.0/cloudflared-linux-amd64",
        "55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef",
        (),
    ),
}


def path(tool):
    return Path.home() / ".local/opt/ansi-linear" / TOOLS[tool][1][:16] / tool


def install(tool):
    source, digest, members = TOOLS[tool]
    binary = path(tool)
    root = binary.parent.parent
    if not (sys.platform == "linux" and os.uname().machine == "x86_64" and os.getuid()):
        raise ValueError("Use a regular user on x86-64 Linux, or run make demo.")
    if root.resolve() != root or root.is_relative_to(Path.cwd().resolve()):
        raise ValueError(
            "Keep ~/.local/opt/ansi-linear outside the checkout and free of links."
        )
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
        raise ValueError("Check ownership and permissions of ~/.local/opt/ansi-linear.")
    if binary.is_file() and not binary.is_symlink():
        return binary
    print(f"  Downloading {tool} from GitHub and checking SHA-256…", flush=True)
    try:
        with tempfile.TemporaryDirectory(dir=root) as work:
            package = Path(work) / "download"
            stage = Path(work) / "bin"
            stage.mkdir(mode=0o700)
            with (
                urllib.request.urlopen(
                    "https://github.com/" + source, timeout=60
                ) as response,
                package.open("wb") as file,
            ):
                shutil.copyfileobj(response, file)
            if hashlib.sha256(package.read_bytes()).hexdigest() != digest:
                raise ValueError(f"{tool} checksum mismatch. No executable installed.")
            if members:
                with tarfile.open(package, "r:gz") as archive:
                    for member in members:
                        target = stage / Path(member).name
                        with (
                            archive.extractfile(member) as stream,
                            target.open("xb") as file,
                        ):
                            shutil.copyfileobj(stream, file)
                        target.chmod(0o700)
            else:
                package.rename(stage / tool)
                (stage / tool).chmod(0o700)
            stage.rename(binary.parent)
    except (OSError, KeyError, tarfile.TarError):
        raise ValueError(
            f"Could not install {tool}. Check GitHub access, disk space and ~/.local/opt, then retry."
        ) from None
    return binary


if __name__ == "__main__":
    os.umask(0o077)
    try:
        if not path("uv").is_file() and not (
            sys.stdin.isatty()
            and sys.argv[1:] == ["setup"]
            and input(
                "Install uv 0.13.9 in ~/.local/opt/ansi-linear for this user? [y/N] "
            )
            .strip()
            .lower()
            in ("y", "yes")
        ):
            sys.exit(
                "Install uv from https://docs.astral.sh/uv/ or run make demo offline."
            )
        uv = install("uv")
        os.execv(
            uv,
            [
                str(uv),
                "run",
                "--locked",
                "--extra",
                "live",
                "--extra",
                "runtime",
                "python",
                "-I",
                "-m",
                "ansi_linear",
                *sys.argv[1:],
            ],
        )
    except (OSError, ValueError) as error:
        sys.exit(str(error))
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
