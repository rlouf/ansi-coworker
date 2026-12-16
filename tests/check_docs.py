"""Check the tracked public examples without credentials or network requests."""

import json
import os
import re
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from coworker_packing.sample import Settings

from ansi_coworker.bridge.linear import Config
from ansi_coworker.install import Installation
from ansi_coworker.provision import new_profile

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config"
FENCE = re.compile(r"^ *```(\w*)\n(.*?)^ *``` *$", re.MULTILINE | re.DOTALL)
LINK = re.compile(r'\]\(<?([^\s)>]+)>?\)|(?:src|href)="([^"]+)"')
RECEIVER = {
    "LINEAR_CLIENT_ID": "client",
    "LINEAR_CLIENT_SECRET": "local-client",
    "LINEAR_WEBHOOK_SECRET": "local-signature",
    "LINEAR_TEAM_ID": "team",
    "LINEAR_ACTOR_IDS": "human",
}


def headings(text):
    for title in re.findall(r"^#{1,6} (.+)$", text, re.MULTILINE):
        yield re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")


class PublicExamples(unittest.TestCase):
    def test_installer_requires_a_terminal_and_preserves_unmanaged_commands(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def run(*command):
            return subprocess.run(
                command,
                check=False,
                cwd=ROOT,
                env={
                    "HOME": str(home),
                    "PATH": os.environ["PATH"],
                    "GIT_ALLOW_PROTOCOL": "file",
                },
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=10,
            )

        checkout = home / "ansi-coworker"
        result = run("sh", "install.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"terminal", result.stdout)
        self.assertFalse(checkout.exists())

        launcher = home / ".local/bin/ansi-coworker"
        launcher.parent.mkdir(parents=True)
        launcher.write_text('#!/bin/sh\ntouch "$HOME/ran"\n')
        launcher.chmod(0o700)
        result = run("sh", "install.sh", "--no-setup")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"original package manager", result.stdout)
        self.assertTrue(launcher.exists())
        self.assertFalse((home / "ran").exists())

    def test_links_shell_and_public_data(self):
        names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
        files = {ROOT / os.fsdecode(name) for name in names.split(b"\0") if name}
        paths = files | {
            p for file in files for p in file.parents if p.is_relative_to(ROOT)
        }
        for path in sorted(files):
            if path.suffix == ".png":
                continue  # Images also need human review.
            with self.subTest(path=path.relative_to(ROOT)):
                text = path.read_text()
                if re.search(
                    r"""https?://linear\.app/(?!developers/|docs/|example/|oauth/|settings/api(?=["')\s]|$))""",
                    text,
                ):
                    self.fail(
                        "Use public documentation or a synthetic Linear workspace"
                    )
                if path.suffix != ".md":
                    continue
                for language, code in FENCE.findall(text):
                    if language in {"bash", "sh"}:
                        subprocess.run(
                            ["bash", "-n"], input=code, text=True, check=True
                        )
                for md, html in LINK.findall(FENCE.sub("", text)):
                    url = urlsplit(md or html)
                    if url.scheme or url.netloc:
                        continue
                    target = (
                        (path.parent / unquote(url.path)).resolve()
                        if url.path
                        else path
                    )
                    self.assertIn(
                        target, paths, f"Missing tracked destination {md or html}"
                    )
                    if url.fragment and target.suffix == ".md":
                        titles = headings(FENCE.sub("", target.read_text()))
                        self.assertIn(unquote(url.fragment), list(titles), md or html)

    def test_replay_and_receiver_templates(self):
        with tempfile.TemporaryDirectory() as home:
            config = Path(home) / "config"
            config.mkdir()
            (config / "example.toml").write_bytes(
                (CONFIG / "example.toml").read_bytes()
            )
            self.assertEqual(Settings.load(Path(home)), Settings("ansi", "DEMO"))
        contents = (CONFIG / "linear.env.example").read_text()
        entries = [
            line.split("=", 1)
            for line in contents.splitlines()
            if line and not line.startswith("#")
        ]
        env = dict(entries)
        self.assertEqual(len(entries), len(env))
        self.assertEqual(
            env["LINEAR_REDIRECT_URI"], "https://ansi.example.org/oauth/callback"
        )
        self.assertEqual(
            set(env),
            set(RECEIVER)
            | {
                "LINEAR_PROJECT_CREATOR_IDS",
                "LINEAR_REDIRECT_URI",
                "GITHUB_WEBHOOK_SECRET",
                "ANSI_LINEAR_GITHUB_REPO",
            },
        )
        self.assertFalse(
            any(value for key, value in env.items() if key != "LINEAR_REDIRECT_URI"),
            "Leave credentials and team IDs blank",
        )
        with patch.dict(os.environ, env | RECEIVER, clear=True):
            settings = Config.load()
            self.assertFalse(settings.project_creators)
            self.assertIsNone(settings.github)

    def test_ansi_init_creates_private_key_references_for_both_providers(self):
        for provider, api in (
            ("anthropic", "anthropic-messages"),
            ("openai", "chat-completions"),
        ):
            key = provider.upper() + "_API_KEY"
            contents = new_profile(Installation(ROOT), key, "example-model")
            (model,) = tomllib.loads(contents)["models"]
            self.assertEqual(model["api"], api)
            self.assertEqual(model["api_key_env"], key)
            self.assertEqual(model["model"], "example-model")
            self.assertTrue(model["default"])
            self.assertNotIn("api_key", model)

    def test_compatible_profile_with_pinned_cli(self):
        contents = new_profile(
            Installation(ROOT),
            "OPENAI_COMPATIBLE_API_KEY",
            "org/name:latest",
            endpoint="https://models.example.org/v1",
        )
        (model,) = tomllib.loads(contents)["models"]
        self.assertEqual(model["api"], "chat-completions")
        self.assertEqual(model["url"], "https://models.example.org/v1/chat/completions")
        self.assertEqual(model["api_key_env"], "OPENAI_COMPATIBLE_API_KEY")
        self.assertEqual(model["model"], "org/name:latest")
        self.assertNotIn("api_key", model)

    def test_model_template_with_pinned_cli(self):
        contents = (CONFIG / "models.toml.example").read_bytes()
        (profile,) = tomllib.loads(contents.decode())["models"]
        self.assertEqual(profile["api_key_env"], "ANTHROPIC_API_KEY")
        self.assertNotIn("api_key", profile)
        with tempfile.TemporaryDirectory() as home:
            config = Path(home) / ".ansi"
            config.mkdir(mode=0o700)
            (config / "models.toml").write_bytes(contents)
            (model,) = json.loads(
                subprocess.check_output(
                    ["ansi", "models", "--json"],
                    cwd=ROOT / "live",
                    env={
                        "HOME": home,
                        "PATH": os.environ["PATH"],
                        "ANTHROPIC_API_KEY": "fixture",
                    },
                )
            )
        self.assertEqual(model["name"], "liaison")
        self.assertTrue(model["default"] and model["auth"]["ready"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
