"""Fixed packing-list profile. Only the two proposed files reach a disposable checkout."""

import asyncio
import difflib
import io
import json
import os
import shlex
import signal
import subprocess
import sysconfig
import tempfile
from contextlib import suppress
from pathlib import Path

DIRECTORY = "examples/packing-list"
COMMAND = "python3 -m unittest discover -v"
FILES = ("packlist.py", "test_packlist.py", "TASK.md")
PROFILE = "packing-list-v1"


class Rejected(Exception):
    """Only fixed, public diagnostics may leave the test runner."""


def snapshot(repository, revision):
    """Resolve the operator's Git ref once. Never copy a working tree or .git."""

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *args],
            stderr=subprocess.DEVNULL,
            timeout=10,
            env={
                "PATH": os.defpath,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_NO_LAZY_FETCH": "1",
            },
        )

    try:
        repo = Path(repository).resolve(strict=True)
        base = (
            git("rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
            .decode()
            .strip()
        )
        # A reviewer must be able to apply the new file and run the same
        # discovery command without picking up any extra tests at this base.
        entries = git("ls-tree", "--name-only", base, "--", DIRECTORY + "/")
        if set(entries.decode().splitlines()) != {
            f"{DIRECTORY}/{name}" for name in FILES
        }:
            raise ValueError("Choose a fresh sample with only the three original files")
        files = {}
        for name in FILES:
            path = f"{DIRECTORY}/{name}"
            if not git("ls-tree", base, "--", path).startswith(b"100644 blob "):
                raise ValueError(f"Expected a regular {path} at the selected revision")
            spec = f"{base}:{path}"
            if int(git("cat-file", "-s", spec)) > 12000:
                raise ValueError("The disposable sample is too large")
            files[name] = git("cat-file", "blob", spec).decode()
        if len(json.dumps(files)) > 18000 or not files["packlist.py"].endswith("\n"):
            raise ValueError("Use the original UTF-8 packing-list sample")
        return str(repo), base, files
    except (OSError, subprocess.SubprocessError, UnicodeError) as err:
        raise ValueError("Cannot read the sample at that Git revision") from err


def sandbox(path):
    # Expose just system Python, the platform libraries it needs and this job.
    # No host home, service executables, network, repository metadata or shared /tmp.
    python = Path("/usr/bin/python3").resolve(strict=True)
    lib = Path("/usr/lib") / sysconfig.get_config_var("MULTIARCH")
    stdlib = Path("/usr/lib") / python.name
    args = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--setenv",
        "PATH",
        "/usr/bin",
        "--setenv",
        "PYTHONDONTWRITEBYTECODE",
        "1",
        "--setenv",
        "PYTHONUTF8",
        "1",
        "--symlink",
        "usr/lib",
        "/lib",
    ]
    for target in [lib, stdlib, Path("/usr/bin/prlimit"), Path("/usr/bin/python3")]:
        args += ["--ro-bind", str(target), str(target)]
    if lib.name == "aarch64-linux-gnu":
        # ARM64 ELF binaries use /lib/ld-linux-aarch64.so.1. The host link
        # lives outside the multiarch directory mounted above.
        args += [
            "--ro-bind",
            "/lib/ld-linux-aarch64.so.1",
            "/usr/lib/ld-linux-aarch64.so.1",
        ]
    if Path("/usr/lib64").is_dir():
        args += [
            "--ro-bind",
            "/usr/lib64",
            "/usr/lib64",
            "--symlink",
            "usr/lib64",
            "/lib64",
        ]
    return [
        *args,
        "--ro-bind",
        str(path),
        "/work",
        "--chdir",
        "/work",
        "--remount-ro",
        "/",
        "--",
        "/usr/bin/prlimit",
        "--cpu=3",
        "--as=200000000",
        "--nproc=32",
        "--nofile=64",
        "--fsize=0",
        "--core=0",
        "--",
    ]


async def run(path, *args):
    """Never use a host shell, forward output to the model, or fall back to host Python."""
    # Start a dedicated session *before* Bubblewrap forks. Its child can
    # otherwise outlive a Stop arriving before --die-with-parent is armed.
    launch = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *sandbox(path),
            "python3",
            *args,
            start_new_session=True,
            env={},
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            limit=16384,
        )
    )
    try:
        proc = await asyncio.shield(launch)
        async with asyncio.timeout(6):
            try:
                await proc.stdout.readexactly(16385)
            except asyncio.IncompleteReadError as eof:
                output = eof.partial
            else:
                raise Rejected("The test process exceeded its output limit.")
            if await proc.wait():
                command = shlex.join(["python3", *args])
                raise Rejected(
                    f"Sandbox command failed: {command}. Check the sample tests and worker setup."
                )
            return output
    finally:
        # A cancellation during startup must still recover the group ID.
        proc = await launch
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.communicate()


async def probe():
    with tempfile.TemporaryDirectory() as folder:
        try:
            if (
                await run(Path(folder), "-c", "import unittest, json; print('ready')")
                == b"ready\n"
            ):
                return
        except (OSError, Rejected, TimeoutError):
            pass
    raise ValueError(
        "The packing-list worker needs Linux, Bubblewrap, prlimit and /usr/bin/python3"
    )


def normalized(text):
    """Use exactly the same bytes in the sandbox, diff and published commit."""
    return text.rstrip("\n") + "\n"


def diff(files, source, tests):
    changes = []
    for name, old, new in (
        ("packlist.py", files["packlist.py"], source),
        ("test_json.py", "", tests),
    ):
        if (
            not isinstance(new, str)
            or not new.strip()
            or "\0" in new
            or "\r" in new
            or len(new.encode()) > 10000
        ):
            raise Rejected("The specialist returned invalid or oversized files.")
        new = normalized(new)
        if old == new:
            raise Rejected("No implementation change was supplied.")
        path = f"{DIRECTORY}/{name}"
        changes.extend(
            difflib.unified_diff(
                io.StringIO(old).readlines(),
                io.StringIO(new).readlines(),
                "a/" + path if old else "/dev/null",
                "b/" + path,
            )
        )
    return "".join(changes)


async def verify(files, source, tests, decision, *, parent=None):
    """Test the exact bytes in the diff. The outer process judges independent CLI checks."""
    patch = diff(files, source, tests)
    with tempfile.TemporaryDirectory(prefix="ansi-pack-", dir=parent) as folder:
        path = Path(folder)
        (path / "packlist.py").write_bytes(normalized(source).encode())
        (path / "test_packlist.py").write_bytes(files["test_packlist.py"].encode())
        # Execute the original suite before introducing the proposed test module.
        await run(path, "-m", "unittest", "-v", "test_packlist")
        (path / "test_json.py").write_bytes(normalized(tests).encode())
        results = await run(path, "-m", "unittest", "discover", "-v")
        if (
            b"test_json." not in results
            or b"test_packlist." not in results
            or not results.endswith(b"\nOK\n")
        ):
            raise Rejected(
                "Test discovery must pass both the original and new regression tests."
            )
        items = ["café", "帽子", "spare socks", "café"]
        for values in ([], items):
            text = await run(path, "packlist.py", *values)
            if text != "".join(f"- {item}\n" for item in values).encode():
                raise Rejected("Default text output changed.")
            output = await run(path, "packlist.py", "--json", *values)
            if not values and decision == "silent":
                if output:
                    raise Rejected("Empty JSON output did not match the decision.")
                continue
            try:
                if json.loads(output.decode()) != values:
                    raise Rejected("The JSON array did not preserve the input items.")
            except (ValueError, RecursionError):
                raise Rejected("The CLI did not produce valid UTF-8 JSON.") from None
        return patch
