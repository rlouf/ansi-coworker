"""Install a real wheel outside the checkout with no environment activation."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def build(project, dist, env):
    subprocess.run(["uv", "build", "--out-dir", dist], cwd=project, env=env, check=True)
    (wheel,) = dist.glob("*.whl")
    return wheel


def install(wheel, env, *, check=True):
    return subprocess.run(
        ["uv", "tool", "install", "--python", sys._base_executable, wheel],
        cwd=wheel.parent,
        env=env,
        check=check,
        stderr=None if check else subprocess.PIPE,
    )


def tool_env(root):
    return {
        "UV_TOOL_DIR": str(root / "tools"),
        "UV_TOOL_BIN_DIR": str(root / "bin"),
        "UV_CACHE_DIR": subprocess.check_output(
            ["uv", "cache", "dir"], text=True
        ).strip(),
    }


class Installed(unittest.TestCase):
    def test_isolated_wheel(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home, caller = root / "home", root / "other repo"
        home.mkdir(mode=0o700)
        caller.mkdir()
        env = dict(os.environ, HOME=str(home), **tool_env(root))
        wheel = build(ROOT, root / "dist", env)
        install(wheel, env)
        scripts = root / "tools/ansi-coworker/bin"
        private = scripts / "python"
        cli = root / "bin/ansi-coworker"
        # Deliberately keep both the checkout and tool bin directories off PATH.
        # macOS /tmp is a symlink. The disposable profiles must use the
        # canonical directory too, just like a real private home.
        env = {
            "HOME": str(home),
            "PATH": f"{caller}:/usr/bin:/bin",
            "TMPDIR": str(root),
        }
        for suffix in ("", "-git", "-github-policy", "-read-policy"):
            name = "ansi-coworker" + suffix
            self.assertTrue(os.access(scripts / name, os.X_OK))
            fake = caller / name
            fake.write_text("#!/bin/sh\nexit 42\n")
            fake.chmod(0o700)

        def run(*cmd, status=0):
            p = subprocess.run(
                cmd,
                check=False,
                cwd=caller,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            self.assertEqual(p.returncode, status, p.stdout)
            return p.stdout

        probe = """
import shutil
from importlib.metadata import distribution
from ansi_coworker.install import Installation
target = Installation()
print(target.bundle)
for entry in distribution("ansi-coworker").entry_points:
    entry.load()
    print(shutil.which(entry.name, path=target.tools_path()))
"""
        bundle, *helpers = map(Path, run(private, "-I", "-c", probe).splitlines())
        self.assertTrue(bundle.is_relative_to(scripts.parent))
        self.assertEqual(len(helpers), 4)
        self.assertEqual({p.parent for p in helpers}, {scripts})
        tracked = subprocess.check_output(
            [
                "git",
                "ls-files",
                "live",
                "plugins",
                "deploy/Caddyfile",
                "assets/ansi.png",
                "config/setup.toml.example",
            ],
            cwd=ROOT,
            text=True,
        ).splitlines()
        for name in tracked:
            path = bundle / name
            self.assertEqual(path.read_bytes(), (ROOT / name).read_bytes())
            self.assertEqual(os.access(path, os.X_OK), os.access(ROOT / name, os.X_OK))
            fake = caller / name
            fake.parent.mkdir(parents=True, exist_ok=True)
            fake.write_text("untrusted")
        self.assertIn("Usage: ansi-coworker", run(cli))
        self.assertIn("Run ansi-coworker setup", run(cli, "status", status=2))
        (caller / "setup.toml").write_text('rotate_secrets = "yes"')
        self.assertIn(
            "Use true or false", run(cli, "setup", "--config", "./setup.toml", status=2)
        )
        self.assertFalse((home / ".local/state/ansi-coworker").exists())
        # Exercise fresh, interrupted, legacy and conflicting profiles through
        # the installed imports. The harness stubs the VM and host tools.
        shutil.copyfile(ROOT / "tests/live/test_setup.py", caller / "test_setup.py")
        run(private, "-I", "-m", "unittest", "discover", "-s", caller)


if __name__ == "__main__":
    unittest.main(verbosity=2)
