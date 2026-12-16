"""Run both setup front ends against disposable profiles. No providers or KVM."""

import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import chdir, closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from ansi_coworker import bootstrap, host, managed, settings
from ansi_coworker.__main__ import main
from ansi_coworker.bridge import state
from ansi_coworker.bridge.linear import Config, Failure, Linear
from ansi_coworker.host import private_file
from ansi_coworker.install import Installation

ROOT = Path(__file__).resolve().parents[2]
TEAM, OWNER, OTHER = (str(UUID(int=i)) for i in range(1, 4))
ORIGIN = "https://ansi.example.org"
SECRET, SIGNING = "client's private $value", "private $(never-evaluated)"
PUBLIC = f"""endpoint = "{ORIGIN}"
client_id = "client"
team_id = "{TEAM}"
actor_ids = ["{OWNER}"]
"""
ANSWERS = [ORIGIN, "client", TEAM, OWNER, SECRET, SIGNING]
REUSE_APP = [ORIGIN, "1", *ANSWERS[1:]]


class Setup(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.home),
                    "PATH": os.environ["PATH"],
                    "LINEAR_CLIENT_SECRET": SECRET,
                    "LINEAR_WEBHOOK_SECRET": SIGNING,
                },
                clear=True,
            )
        )
        self.target = Installation()
        self.enterContext(patch("ansi_coworker.systemd.available", return_value=False))
        self.file = self.home / "install.toml"
        self.file.write_text(PUBLIC)
        self.args = ["--config", str(self.file)]
        self.kvm = self.enterContext(patch.object(host, "virtualization"))
        self.enterContext(patch("shutil.which", return_value="/usr/bin/tool"))
        self.enterContext(patch.object(host, "command", side_effect=self.command))
        self.enterContext(patch.object(bootstrap, "unpack", side_effect=self.boot))
        self.calls = []
        self.version = f"ansi {bootstrap.ANSI_VERSION}".encode()

    def command(self, *args, env, **kwargs):
        self.assertNotIn(SECRET, env.values())
        self.assertNotIn(SIGNING, env.values())
        if args[:2] == ("ansi", "--version"):
            return self.version
        if args[:2] == ("ansi", "models"):
            return [{"default": True, "auth": {"ready": True}}]
        if args[:3] == ("ansi", "plugins", "install"):
            self.calls.append("listener")
            self.assertEqual(args[-1], "--no-connect")
            folder = Path(env["HOME"]) / ".ansi/plugins/liaison-listener"
            folder.mkdir(parents=True)
            (folder / "plugin.yaml").write_bytes((args[3] / "plugin.yaml").read_bytes())
        elif args[:2] == ("ansi", "doctor"):
            self.calls.append("doctor")
        else:
            self.fail(f"Unexpected host command {args[0]}")

    def boot(self, tool, destination):
        self.assertEqual(tool, "boot")
        self.calls.append("boot")
        destination.mkdir()
        for name in ("vmlinuz", "initramfs.cpio.gz"):
            (destination / name).write_bytes(b"fixture")
        return destination

    def cli(self, *args, answers=None, status=0, tty=False):
        stream = io.StringIO()
        inputs = iter(answers or ())

        def answer(prompt):
            if answers is None:
                self.fail("Unexpected prompt in unattended mode")
            value = next(inputs)
            if value is None:
                raise KeyboardInterrupt
            return value

        with (
            patch.object(sys, "argv", ["ansi-coworker", *args]),
            patch.object(sys.stdin, "isatty", return_value=answers is not None),
            patch.object(stream, "isatty", return_value=tty),
            patch("click.termui.visible_prompt_func", side_effect=answer),
            patch("getpass.getpass", side_effect=answer) as hidden,
            redirect_stdout(stream),
            redirect_stderr(stream),
        ):
            try:
                main()
            except SystemExit as exc:
                self.assertEqual(exc.code, status, stream.getvalue())
            else:
                self.assertEqual(status, 0)
        output = stream.getvalue()
        self.assertNotIn(SECRET, output)
        self.assertNotIn(SIGNING, output)
        self.hidden = hidden.call_count
        return output

    def test_bare_command_needs_both_streams_and_respects_help(self):
        for args, answers, tty in (
            ((), None, False),
            ((), None, True),
            ((), [], False),
            (("--help",), [], True),
        ):
            output = self.cli(*args, answers=answers, tty=tty)
            self.assertIn("Usage: ansi-coworker", output)
            self.assertFalse(self.target.state.exists())
            self.assertFalse(self.calls)

    def test_bare_command_starts_and_resumes_the_guided_interview(self):
        with (
            patch("ansi_coworker.prerequisites.prepare_tools"),
            patch("ansi_coworker.prerequisites.verify_model"),
            patch(
                "ansi_coworker.endpoints.choose",
                return_value=ORIGIN + settings.CALLBACK,
            ),
        ):
            fresh = self.cli(
                answers=["1", "client", SECRET, None], tty=True, status=130
            )
            self.assertIn("Host and model", fresh)
            self.assertIn("Use an existing app", fresh)
            self.assertIn("Create a new app", fresh)
            self.assertIn("OAuth applications", fresh)
            self.assertNotIn("/applications/new", fresh)
            self.assertEqual(self.target.draft.stat().st_mode & 0o777, 0o600)
            resumed = self.cli(answers=["", None], tty=True, status=130)
            self.assertIn("Resuming with 3 saved answers", resumed)
            self.assertIn("saved client", resumed)
            self.assertNotIn("/applications/new", resumed)
            self.assertEqual(self.hidden, 1)
            self.assertFalse(self.target.receiver.exists())

    def test_standard_install_has_only_the_liaison_and_no_example_files(self):
        self.install_grant()
        root = self.target.workspace
        self.assertEqual(
            [p.name for p in (root / "agents").glob("*.md")], ["liaison.md"]
        )
        self.assertFalse(list((root / "reference").iterdir()))
        self.assertNotIn(
            "sample_patch", (root / "events/linear.request.json").read_text()
        )
        self.assertNotIn("implement", (root / "events/liaison.update.json").read_text())
        self.assertNotIn("packing-list", (root / "skills/answer/SKILL.md").read_text())

    def test_guidance_before_credentials_and_review(self):
        output = self.cli("setup", "--prepare-only", answers=[*REUSE_APP, "n"])
        self.assertIn("Agent session events", output)
        self.assertIn("36-character ID", output)
        self.assertIn("your Linear user profile", output)
        self.assertIn("separate signing secret", output)
        self.assertEqual(self.hidden, 2)
        self.assertFalse(self.target.receiver.exists())

    def test_interrupt_after_every_answer_and_rerun_with_existing_journal(self):
        journal = self.home / ".ansi/ansi.sqlite"
        journal.parent.mkdir()
        journal.write_bytes(b"private journal")
        os.environ["ANSI_SESSION_STORE"] = str(journal)
        private = self.target.state / "journal/ansi.sqlite"
        for i, answer in enumerate(ANSWERS):
            answers = ["1", answer] if i else [answer]
            output = self.cli(
                "setup", "--prepare-only", answers=[*answers, None], status=130
            )
            self.assertIn("Paused", output)
            self.assertFalse(self.target.receiver.exists())
            self.assertEqual(self.target.draft.stat().st_mode & 0o777, 0o600)
        review = self.cli("setup", "--prepare-only", answers=["1", "y"])
        self.assertIn(str(private), review)
        self.assertEqual(private.parent.stat().st_mode & 0o777, 0o700)
        # Receiver activation and the first runtime launch can be separate commands.
        self.assertFalse(private.exists())
        self.assertEqual(
            Installation().runtime_env()["ANSI_SESSION_STORE"], str(private)
        )
        with closing(state.connect(self.target.state)):
            self.assertEqual(Installation().journal, private)
        self.assertFalse(self.target.draft.exists())
        self.assertEqual(self.calls, ["boot", "listener", "doctor"])
        active = self.target.receiver
        self.assertEqual(active.stat().st_mode & 0o777, 0o600)
        self.assertEqual(active.parent.stat().st_mode & 0o777, 0o700)
        profile = settings.existing(active.read_text())
        self.assertEqual(Config.load(profile).secret, SECRET)
        self.assertEqual(Config.load(profile).signing, SIGNING)
        self.assertEqual(active.parent, self.target.state)
        self.assertEqual(
            [self.target.workspace], list(self.target.workspace.parent.iterdir())
        )
        self.assertFalse(
            any(
                SECRET.encode() in p.read_bytes()
                for p in self.target.workspace.rglob("*")
                if p.is_file()
            )
        )
        changed = self.target.workspace / "agents/liaison.md"
        changed.write_text("customized")
        inode = active.stat().st_ino
        resumed = self.cli("setup", "--prepare-only", answers=[])
        self.assertIn("Nothing changed", resumed)
        self.assertIn("saved webhook signing secret", resumed)
        self.assertEqual(self.hidden, 0)
        self.assertIn("Nothing changed", self.cli("setup", *self.args, "--apply"))
        self.assertEqual(active.stat().st_ino, inode)
        self.assertEqual(self.calls, ["boot", "listener", "doctor"])
        self.assertEqual(changed.read_text(), "customized")
        self.assertEqual(journal.read_bytes(), b"private journal")

    def install_grant(self):
        self.cli("setup", *self.args, "--apply")
        with (
            settings.locked(self.target),
            closing(state.connect(self.target.state)) as db,
        ):
            db.execute(
                "INSERT INTO installation VALUES(1,'client','org',?,'app','access','refresh',0)",
                (TEAM,),
            )

    def test_guided_uninstall_revokes_once_without_exporting_secrets(self):
        self.install_grant()
        del os.environ["LINEAR_CLIENT_SECRET"], os.environ["LINEAR_WEBHOOK_SECRET"]
        original = self.target.receiver.read_bytes()
        with (
            patch.object(Linear, "post") as post,
            patch.object(managed.Services, "stop") as stop,
        ):
            result = self.cli("uninstall")
            self.assertIn("Linear access revoked", result)
            self.assertEqual(
                [call.args[0] for call in stop.call_args_list], list(managed.ROLES)
            )
            self.cli("uninstall")
            post.assert_awaited_once_with(
                "/oauth/revoke",
                data={"token": "refresh", "token_type_hint": "refresh_token"},
            )
        with managed.database(self.target) as db:
            self.assertEqual(
                tuple(db.execute("SELECT access,refresh FROM installation").fetchone()),
                (None, None),
            )
        self.assertNotIn("LINEAR_CLIENT_SECRET", os.environ)
        self.assertEqual(original, self.target.receiver.read_bytes())
        self.assertTrue(self.target.workspace.is_dir())

    def test_uninstall_refuses_missing_unsafe_or_mismatched_state(self):
        with (
            patch.object(Linear, "post") as post,
            patch.object(managed.Services, "stop") as stop,
        ):
            self.assertIn("No guided", self.cli("uninstall", status=2))
            self.assertFalse(self.target.state.exists())
            self.install_grant()
            with patch.dict(os.environ, ANSI_LINEAR_STATE_DIR="relative"):
                self.assertIn("ANSI_LINEAR_STATE_DIR", self.cli("uninstall", status=2))
            with patch.dict(os.environ, LINEAR_TEAM_ID=OTHER):
                self.assertIn("different Linear", self.cli("uninstall", status=2))
            self.target.receiver.chmod(0o644)
            self.assertIn("0600", self.cli("uninstall", status=2))
            self.target.receiver.chmod(0o600)
            (self.target.state / "RESTORE_PENDING").touch()
            self.assertIn("offline", self.cli("uninstall", status=2))
            post.assert_not_awaited()
            stop.assert_not_called()

    def test_uninstall_obeys_writer_lock_and_preserves_grant_on_failure(self):
        self.install_grant()
        with patch.object(Linear, "post", side_effect=Failure()) as post:
            with state.channel(self.target.state, "writer"):
                self.assertIn("writer already running", self.cli("uninstall", status=2))
                post.assert_not_awaited()
            self.assertIn("Revocation failed", self.cli("uninstall", status=2))
        with managed.database(self.target) as db:
            self.assertTrue(managed.authorized(db))

    def test_previous_installation_keeps_state_workspace_and_listener(self):
        self.assertEqual(self.target.state.name, "ansi-coworker")
        self.cli("setup", *self.args, "--apply")
        # Simulate the layout used before the wizard created a private journal.
        self.target.journal_dir.rmdir()
        original = self.home / ".ansi/ansi.sqlite"
        self.assertEqual(Installation().journal, original)
        state_dir = self.target.state.rename(self.home / ".local/state/ansi-linear")
        data_dir = self.target.data.rename(self.home / ".local/share/ansi-linear")
        manifest = self.target.plugin / "plugin.yaml"
        previous = manifest.read_bytes().replace(b'"ansi-coworker"', b'"ansi-linear"')
        manifest.write_bytes(previous)
        store = state_dir / "bridge.sqlite"
        with closing(state.connect(state_dir)) as db:
            db.execute(
                "INSERT INTO installation VALUES(1,'client','org',?,'app','access','refresh',0)",
                (TEAM,),
            )
        inode = store.stat().st_ino
        upgrade = Installation()
        self.assertEqual(upgrade.workspace, data_dir / "work/live")
        self.assertEqual(upgrade.state, state_dir)
        self.assertEqual(upgrade.runtime_env()["ANSI_SESSION_STORE"], str(original))
        self.assertIn("ansi-linear", bootstrap.path("uv").parts)
        self.assertIn(
            "liaison-listener command", self.cli("setup", "--check", status=1)
        )
        self.assertIn("Update the liaison-listener", self.cli("setup", *self.args))
        self.assertEqual(manifest.read_bytes(), previous)
        self.assertIn(
            "Updating the liaison-listener", self.cli("setup", *self.args, "--apply")
        )
        self.assertEqual(store.stat().st_ino, inode)
        self.assertEqual(
            manifest.read_bytes(), (upgrade.source / "plugin.yaml").read_bytes()
        )
        self.assertIn("Nothing changed", self.cli("setup", *self.args, "--apply"))
        self.assertFalse(self.target.state.exists())
        manifest.write_bytes(previous.replace(b'"listen"', b'"serve"'))
        self.assertIn("manifest differs", self.cli("setup", "--check", status=1))

    def test_mixed_installation_paths_never_start_a_second_store(self):
        self.target.data.mkdir(parents=True)
        (self.home / ".local/state/ansi-linear").mkdir(parents=True)
        self.assertIn("Found both", self.cli("setup", *self.args, "--apply", status=2))
        self.assertFalse(self.target.state.exists())

    def test_resume_between_each_host_step_and_after_activation(self):
        rename = Path.rename

        def completed(path, target):
            rename(path, target)
            raise KeyboardInterrupt

        for _, resource, _ in self.target.resources():
            with patch.object(Path, "rename", completed):
                self.cli("setup", *self.args, "--apply", status=130)
            self.assertTrue(resource.exists())
            self.assertFalse(self.target.receiver.exists())
        replace = os.replace

        def committed(tmp, target):
            replace(tmp, target)
            if target == self.target.receiver:
                raise KeyboardInterrupt

        with patch("os.replace", committed):
            self.cli("setup", "--prepare-only", answers=[*REUSE_APP, "yes"], status=130)
        self.assertTrue(self.target.draft.exists())
        self.assertIn(
            "Nothing changed", self.cli("setup", "--prepare-only", answers=[])
        )
        self.assertFalse(self.target.draft.exists())
        self.assertEqual(self.calls, ["boot", "listener", "doctor"])

    def test_private_workspace_doctor_works_before_receiver_setup(self):
        with settings.locked(self.target):
            self.target.workspace.mkdir(parents=True)
            settings.save(self.target.runtime, "OPENAI_API_KEY=fixture")
        with (
            patch("builtins.open") as tty,
            patch("subprocess.run") as run,
        ):
            run.return_value.returncode = 1
            self.cli("doctor", "--workspace", status=1)
        tty.assert_called_once_with("/dev/tty", "w")
        self.assertEqual(run.call_args.args[0], ["ansi", "doctor"])
        opts = run.call_args.kwargs
        self.assertEqual(opts["cwd"], self.target.workspace)
        self.assertEqual(opts["env"]["OPENAI_API_KEY"], "fixture")
        self.assertEqual(opts["env"]["ANSI_SESSION_STORE"], str(self.target.journal))
        self.assertNotIn(SECRET, opts["env"].values())
        self.assertNotIn(SIGNING, opts["env"].values())
        self.assertIs(opts["stderr"], tty.return_value.__enter__.return_value)
        self.assertIs(opts["stdout"], opts["stderr"])
        self.assertFalse(self.target.receiver.exists())

    def test_private_journal_cannot_link_to_a_personal_store(self):
        personal = self.home / "personal.sqlite"
        personal.write_bytes(b"private journal")
        personal.chmod(0o600)
        with settings.locked(self.target):
            folder = self.target.journal_dir
            folder.symlink_to(self.home, target_is_directory=True)
            self.assertIn("journal directory", self.cli("setup", "--check", status=1))
            folder.unlink()
            folder.mkdir()
            self.target.journal.hardlink_to(personal)
            self.cli("setup", "--check", status=1)
            self.target.journal.unlink()
            self.target.journal.symlink_to(personal)
            self.cli("setup", "--check", status=1)
        self.assertEqual(personal.read_bytes(), b"private journal")

    def test_setup_with_shared_umask_keeps_new_directories_private(self):
        previous = os.umask(0o002)
        try:
            self.cli("setup", *self.args, "--apply")
            self.assertEqual(os.umask(0o002), 0o002)
            self.cli("setup", "--check")
            for path in (self.target.state, self.target.data, self.target.workspace):
                self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        finally:
            os.umask(previous)

    def test_preview_cancel_and_equivalent_front_ends(self):
        with chdir(self.home):
            self.assertIn(
                "Preview only", self.cli("setup", "--config", "./install.toml")
            )
        self.assertFalse(self.target.state.exists())
        self.cli("setup", "--prepare-only", answers=["invalid", *REUSE_APP, "n"])
        self.assertEqual(self.hidden, 2)
        self.assertFalse(self.target.draft.exists())
        self.assertFalse(self.target.receiver.exists())
        self.assertFalse(self.calls)
        self.cli("setup", "--prepare-only", answers=[*REUSE_APP, "yes"])
        original = self.target.receiver.read_text()
        self.target.receiver.unlink()
        self.cli("setup", *self.args, "--apply")
        self.assertEqual(
            settings.existing(original),
            settings.existing(self.target.receiver.read_text()),
        )

    def test_change_one_value_keep_extras_rotate_and_reject_wrong_installation(self):
        self.cli("setup", *self.args, "--apply")
        receiver = self.target.receiver
        with receiver.open("a") as out:
            out.write(f"# my original note\nLINEAR_PROJECT_CREATOR_IDS={OWNER}\n")
        original = receiver.read_text()
        with closing(state.connect(self.target.state)) as db:
            db.execute(
                "INSERT INTO installation VALUES(1,'client','org',?,'app','access','refresh',0)",
                (TEAM,),
            )
        self.file.write_text(f'team_id = "{OTHER}"')
        self.assertIn(
            "mismatch", self.cli("configure", *self.args, "--apply", status=2)
        )
        self.file.write_text(f'actor_ids = ["{OTHER}"]')
        self.assertIn("subset", self.cli("configure", *self.args, "--apply", status=2))
        self.assertIn(
            "subset",
            self.cli("configure", "--only", "actor_ids", answers=[OTHER], status=2),
        )
        self.assertFalse(self.target.draft.exists())
        self.assertEqual(receiver.read_text(), original)
        self.cli(
            "configure",
            "--only",
            "actor_ids",
            answers=[f"{OWNER},{OTHER}", None],
            status=130,
        )
        self.assertEqual(receiver.read_text(), original)
        self.cli("configure", answers=["y"])
        updated = receiver.read_text()
        self.assertEqual(
            updated,
            original.replace(
                f"LINEAR_ACTOR_IDS={OWNER}", f"LINEAR_ACTOR_IDS={OWNER},{OTHER}"
            ),
        )
        self.file.write_text('endpoint = "https://new.example.org"')
        os.environ["LINEAR_CLIENT_SECRET"] = "replacement-value"
        self.cli("configure", *self.args, "--apply")
        self.assertEqual(
            receiver.read_text(), updated.replace(ORIGIN, "https://new.example.org")
        )
        self.file.write_text("rotate_secrets = true")
        self.assertNotIn(
            "replacement-value", self.cli("configure", *self.args, "--apply")
        )
        self.assertEqual(
            settings.existing(receiver.read_text())["LINEAR_CLIENT_SECRET"],
            "replacement-value",
        )
        with closing(sqlite3.connect(self.target.state / "bridge.sqlite")) as db:
            self.assertEqual(
                db.execute("SELECT refresh FROM installation").fetchone()[0], "refresh"
            )

    def test_invalid_input_never_blocks_or_logs_values(self):
        for text in (
            "bad syntax " + SIGNING,
            f'client_secret = "{SECRET}"',
            'client_id = "REPLACE_WITH_CLIENT_ID"',
            'team_id = "not-a-uuid"',
            "actor_ids = []",
            'endpoint = "https://user:password@example.org"',
            'endpoint = "https://ansi.example.org/oauth/callback"',
            'rotate_secrets = "yes"',
        ):
            self.file.write_text(text)
            output = self.cli("setup", *self.args, "--apply", status=2)
            self.assertIn("Setup stopped", output)
            self.assertNotIn("usage:", output)
        self.file.write_text(PUBLIC)
        del os.environ["LINEAR_WEBHOOK_SECRET"]
        self.assertIn(
            "LINEAR_WEBHOOK_SECRET", self.cli("setup", *self.args, "--apply", status=2)
        )
        self.assertFalse(self.calls)
        self.assertFalse(self.target.receiver.exists())

    def test_missing_prerequisites_before_prompts_and_offline_option(self):
        self.version = b"ansi 0.9.9"
        self.kvm.side_effect = ValueError("Check /dev/kvm")
        output = self.cli("setup", "--prepare-only", answers=["y"], status=1)
        self.assertIn(f"install the paired ansi v{bootstrap.ANSI_VERSION}", output)
        self.assertIn("/dev/kvm", output)
        self.assertIn("docs/setup.md", output)
        self.assertEqual(self.hidden, 0)
        self.assertFalse(self.target.state.exists())
        self.assertIn("docs/setup.md", self.cli("setup", *self.args, status=1))

    def test_only_guided_setup_can_tighten_model_permissions_with_consent(self):
        profile = self.target.profile
        profile.parent.mkdir(mode=0o700)
        profile.write_text(f"# {SECRET}\n[[models]]\nname='existing'\n")
        profile.chmod(0o644)
        before = profile.read_bytes(), profile.stat().st_ino
        for options in (("--check",), self.args, (*self.args, "--apply")):
            output = self.cli("setup", *options, status=1)
            self.assertIn("models.toml has mode 0644", output)
            self.assertIn("0600", output)
        self.assertIn(
            "Permissions unchanged", self.cli("setup", answers=[""], status=2)
        )
        self.assertEqual(profile.stat().st_mode & 0o777, 0o644)
        with (
            patch("ansi_coworker.prerequisites.prepare_tools"),
            patch("ansi_coworker.guided.setup") as setup,
        ):
            self.cli("setup", answers=["y"])
            setup.assert_called_once()
            self.cli("setup", answers=[])
        self.assertEqual(profile.stat().st_mode & 0o777, 0o600)
        self.assertEqual(before, (profile.read_bytes(), profile.stat().st_ino))

    def test_model_permissions_never_follow_links_or_change_foreign_files(self):
        profile = self.target.profile
        profile.parent.mkdir(mode=0o700)
        self.file.chmod(0o644)
        profile.symlink_to(self.file)
        self.assertIn("symbolic link", self.cli("setup", answers=[], status=2))
        profile.unlink()
        profile.hardlink_to(self.file)
        self.assertIn("hard links", self.cli("setup", answers=[], status=2))
        profile.unlink()
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o644)
        profile.write_text(SECRET)
        profile.chmod(0o644)
        with (
            patch("os.getuid", return_value=os.getuid() + 1),
            self.assertRaisesRegex(ValueError, "another user"),
        ):
            private_file(
                profile, confirm_permissions=lambda _: self.fail("unexpected prompt")
            )
        self.assertEqual(profile.stat().st_mode & 0o777, 0o644)

    def test_model_replaced_during_prompt_is_left_alone(self):
        profile = self.target.profile
        profile.parent.mkdir(mode=0o700)
        profile.write_text(SECRET)
        profile.chmod(0o644)
        self.file.chmod(0o644)
        original = self.home / "original"

        def replace(_):
            profile.rename(original)
            profile.symlink_to(self.file)
            return True

        with self.assertRaisesRegex(ValueError, "profile changed"):
            self.target.paths(confirm_profile=replace)
        for path in (original, self.file):
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)

    def test_private_paths_and_conflicting_listeners(self):
        directory = self.target.state
        directory.mkdir(parents=True, mode=0o700)
        directory.chmod(0o755)
        self.assertIn("0700", self.cli("setup", "--check", status=1))
        directory.chmod(0o700)
        self.target.receiver.symlink_to(self.file)
        self.assertIn("0600", self.cli("setup", "--check", status=1))
        self.target.receiver.unlink()
        self.target.draft.write_text("untrusted")
        self.target.draft.chmod(0o644)
        self.cli("setup", "--check", status=1)
        self.target.draft.unlink()
        (self.target.plugin.parent / "linear-bridge").mkdir(parents=True)
        self.assertIn("previous plugin names", self.cli("setup", "--check", status=1))
        self.assertFalse(self.calls)

    def test_reject_stale_draft_and_concurrent_wizard(self):
        self.cli("setup", *self.args, "--apply")
        with settings.locked(self.target):
            self.assertIn(
                "Another setup", self.cli("configure", *self.args, "--apply", status=2)
            )
        self.cli(
            "configure", answers=["1", "https://other.example.org", None], status=130
        )
        with self.target.receiver.open("a") as out:
            out.write("# changed separately\n")
        self.assertIn("changed", self.cli("configure", answers=[], status=2))
        self.cli("configure", "--discard-draft")
        self.assertFalse(self.target.draft.exists())
        self.assertTrue(
            self.target.receiver.read_text().endswith("# changed separately\n")
        )
