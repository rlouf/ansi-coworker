"""Build the native platform's self-contained Coworker release with uv."""

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
VERSION = PROJECT["version"]
PYTHON = "3.12.16%2B20261110"
TARGETS = {
    ("linux", "x86_64"): (
        "x86_64-unknown-linux-gnu",
        "6a9e62dad033790aef722dbd370e0ce76ce17b73627ba3ae679f537049350b39",
    ),
    ("linux", "aarch64"): (
        "aarch64-unknown-linux-gnu",
        "b6a41defec4975d94b4ff1950236e7383e5c02ba40ea48c9ec33c66087a35aab",
    ),
    ("darwin", "arm64"): (
        "aarch64-apple-darwin",
        "2f11b8aa3726bdbd87dd9eb76568412faddf4f47e26913fa45d6a2e424972acd",
    ),
}


def run(*cmd):
    subprocess.run(cmd, check=True, cwd=ROOT)


def interpreter(app):
    target, expected = TARGETS[sys.platform, os.uname().machine]
    url = (
        "https://github.com/astral-sh/python-build-standalone/releases/download/"
        f"20261110/cpython-{PYTHON}-{target}-install_only_stripped.tar.gz"
    )
    with tempfile.TemporaryFile() as archive:
        with urllib.request.urlopen(url, timeout=120) as response:
            shutil.copyfileobj(response, archive)
        archive.seek(0)
        if hashlib.file_digest(archive, "sha256").hexdigest() != expected:
            raise ValueError("Python archive checksum mismatch")
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            tar.extractall(app, filter="data")

    # Retain the standard library, shared libraries and Python license.
    # No compiler, installer or build-time scripts in the private environment.
    python = app / "python"
    for folder in ("include", "share", "lib/pkgconfig", "lib/python3.12/ensurepip"):
        shutil.rmtree(python / folder, ignore_errors=True)
    for entry in (python / "bin").iterdir():
        if entry.name not in ("python", "python3", "python3.12"):
            entry.unlink()
    return python / "bin/python3"


def populate(app, work):
    python = interpreter(app)
    site = app / "python/lib/python3.12/site-packages"
    shutil.rmtree(site)
    lock = work / "requirements.txt"
    run(
        "uv",
        "export",
        "--locked",
        "--no-dev",
        "--no-emit-project",
        "--no-header",
        "--no-annotate",
        "--output-file",
        lock,
        "--quiet",
    )
    run("uv", "build", "--wheel", "--out-dir", work)
    (wheel,) = work.glob("*.whl")
    # uv installs the wheel and the hash-locked runtime closure into an empty
    # target. The checkout's optional example and virtualenv never enter it.
    with lock.open("a") as out:
        out.write(
            f"\n{wheel.as_uri()} --hash=sha256:{hashlib.sha256(wheel.read_bytes()).hexdigest()}\n"
        )
    run(
        "uv",
        "pip",
        "install",
        "--python",
        python,
        "--target",
        site,
        "--require-hashes",
        "--only-binary=:all:",
        "--no-deps",
        "--link-mode",
        "copy",
        "-r",
        lock,
    )
    shutil.rmtree(site / "bin")
    # Generated console script shebangs reference the build directory. Resolve
    # the interpreter beside each private entry point after relocation instead.
    for name, entry in PROJECT["scripts"].items():
        module, function = entry.split(":")
        script = python.parent / name
        script.write_text(
            '#!/bin/sh\nexec "$(dirname "$0")/python3" -IB -c '
            f"'from {module} import {function}; raise SystemExit({function}())' "
            '"$@"\n'
        )
        script.chmod(0o755)
    (app / "bin").mkdir()
    shutil.copy(ROOT / "packaging/ansi-coworker", app / "bin")
    shutil.copy(ROOT / "LICENSE", app)
    host = site / "ansi_coworker/_assets/host"
    run(sys.executable, "-I", ROOT / "src/ansi_coworker/bootstrap.py", "ansi", host)
    for path in host.iterdir():
        path.chmod(0o755)
    host.chmod(0o755)


def main():
    if os.getenv("RELEASE_TAG", "v" + VERSION) != "v" + VERSION:
        sys.exit("Release tag must match the version in pyproject.toml")
    target, _ = TARGETS[sys.platform, os.uname().machine]
    name = f"ansi-coworker-{VERSION}-{target}"
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        app = work / name
        app.mkdir()
        populate(app, work)
        archive = dist / (name + ".tar.gz")
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(app, arcname=name)
        with archive.open("rb") as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        archive.with_suffix(".gz.sha256").write_text(f"{sha}  {archive.name}\n")
        print(archive)


if __name__ == "__main__":
    main()
