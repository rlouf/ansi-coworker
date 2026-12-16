"""Install the exact release from a local mirror. No user tools or providers."""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def verify(archive, root):
    home = root / "new user"
    home.mkdir(mode=0o700)
    caller = root / "another project"
    caller.mkdir()
    (caller / "ansi_coworker.py").write_text("raise AssertionError('untrusted')")
    for name in (
        "ansi",
        "ansi-runtime",
        "ansi-shell-guest",
        "python3",
        "python",
        "uv",
        "git",
    ):
        tool = caller / name
        tool.write_text("#!/bin/sh\nexit 91\n")
        tool.chmod(0o755)
    env = {
        "HOME": str(home),
        "PATH": f"{caller}:/usr/bin:/bin",
        "TMPDIR": str(root.parent),
    }

    def run(*cmd, data="", status=0):
        proc = subprocess.run(
            cmd,
            check=False,
            cwd=caller,
            env=env,
            input=data,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=90,
        )
        if proc.returncode != status:
            raise RuntimeError(f"{cmd} returned {proc.returncode}\n{proc.stdout}")
        return proc.stdout

    mirror = root / "mirror"
    mirror.mkdir()
    (mirror / archive.name).symlink_to(archive)
    checksum = mirror / (archive.name + ".sha256")
    checksum.write_text(archive.with_suffix(".gz.sha256").read_text())
    installer = (
        (ROOT / "install.sh")
        .read_text()
        .replace(
            "https://github.com/rlouf/ansi-coworker/releases/download/v$version",
            mirror.as_uri(),
        )
    )
    old = home / "ansi-coworker"
    old.mkdir()
    (old / "ansi-coworker").write_text("old checkout")
    run("sh", "-s", "--", "--no-setup", data=installer)
    cli = home / ".local/bin/ansi-coworker"
    app = cli.resolve().parents[1]
    version = run(cli, "--version").strip()
    assert archive.name.startswith(version.replace(" ", "-") + "-")
    assert "Usage: ansi-coworker" in run(cli)
    assert "ansi-coworker setup" in run(cli, "status", status=2)
    assert "ansi-coworker setup" in run(cli, "setup", "--help")
    assert not (home / ".local/state/ansi-coworker").exists()
    check = run(cli, "setup", "--check", status=1)
    assert "✓  Workspace and plugins" in check and "✓  ansi " in check, check
    assert (old / "ansi-coworker").read_text() == "old checkout"
    run("sh", "-s", "--", "--no-setup", data=installer)
    checksum.write_text("0" * 64 + "  " + archive.name + "\n")
    assert "Checksum mismatch" in run(
        "sh", "-s", "--", "--no-setup", data=installer, status=1
    )
    assert cli.resolve().parents[1] == app and run(cli, "--version").strip() == version

    python = app / "python/bin/python3"
    probe = """
import ssl
from ansi_coworker.install import Installation
from ansi_coworker import bootstrap
assert ssl.create_default_context().get_ca_certs() or ssl.get_default_verify_paths().capath
target = Installation()
target.binaries()
assert bootstrap.install('ansi').parent == target.bundle / 'host'
print(target.bundle)
print(target.tools_path())
"""
    assets, env["PATH"] = run(python, "-IB", "-c", probe).splitlines()
    # Exercise the shipped wizard and CLI together without contacting a provider.
    run(
        python,
        "-IB",
        "-c",
        """
import json, os, tempfile
from pathlib import Path
from unittest.mock import patch
from ansi_coworker import prerequisites, settings
from ansi_coworker.install import Installation

with tempfile.TemporaryDirectory() as tmp:
    os.environ["HOME"] = str(Path(tmp).resolve())
    target = Installation()
    login = target.home / "custom codex" / "auth.json"
    login.parent.mkdir(mode=0o700)
    auth = json.dumps({"tokens": {"access_token": "fixture-token", "account_id": "test"}})
    settings.save(login, auth)
    os.environ["CODEX_HOME"] = str(login.parent)
    with patch("click.termui.visible_prompt_func", side_effect=["3", "", "y", "n"]):
        prerequisites.verify_model(target, always_on=True)
    del os.environ["CODEX_HOME"]
    (profile,) = Installation().ansi("ansi", "models", "--json", error="Cannot read profile")
    assert profile["api"] == "codex-responses" and profile["auth"]["ready"]
    assert settings.existing(target.runtime.read_text()) == {"CODEX_HOME": str(login.parent)}
    assert login.read_text() == auth and "fixture-token" not in target.profile.read_text()
""",
    )
    assets = Path(assets)
    assert assets.is_relative_to(app)
    for name in ("live", "plugins"):
        shutil.copytree(assets / name, root / name)
    for plugin, policy in (("linear-reads", "read"), ("github-reads", "github")):
        helper = f"ansi-coworker-{policy}-policy"
        assert not json.loads(run(helper, data="{}"))["allow"]
        run("ansi", "plugins", "install", assets / "plugins" / plugin, "--no-connect")
        hooks = json.loads(run("ansi", "plugins", "show", plugin, "--json"))["hooks"]
        for phase in ("before-call", "after-call"):
            assert hooks[phase] == [helper]
    run("ansi-coworker-git")
    # Reuse the two-turn runtime test with the shipped workspace, SDK, plugin
    # and listener. Only the test harness comes from the source tree.
    suite = root / "tests/live"
    suite.mkdir(parents=True)
    for name in ("test_runtime.py", "fixture.py"):
        shutil.copy(ROOT / "tests/live" / name, suite)
    result = run(
        python,
        "-IB",
        "-m",
        "unittest",
        "discover",
        "-s",
        suite,
        "-k",
        "test_real_listener_restart_followup_and_destination",
    )
    assert "Ran 1 test" in result, result
    print(result)
    # A damaged distribution must not mix a host with a guest found on PATH.
    (assets / "host/ansi-shell-guest").unlink()
    assert "bundled ansi release is incomplete" in run(
        cli, "setup", "--check", status=1
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        verify(Path(sys.argv[1]).resolve(), Path(tmp).resolve())
