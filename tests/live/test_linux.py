"""Linux release selection and systemd integration without a live user bus."""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_setup import ANSWERS, ORIGIN, SECRET, SIGNING, TEAM

from ansi_coworker import (
    bootstrap,
    control,
    endpoints,
    guided,
    host,
    managed,
    prerequisites,
    provision,
    routing,
    settings,
    systemd,
    ui,
    wizard,
)
from ansi_coworker.bridge import state
from ansi_coworker.install import Installation


@unittest.skipUnless(sys.platform == "linux", "Linux release")
class LinuxHost(unittest.TestCase):
    def test_native_downloads_and_qemu(self):
        for arch, package, helpers, spelling in (
            ("aarch64", "qemu-system-arm", bootstrap.LINUX_ARM64, "arm64"),
            ("x86_64", "qemu-system-x86", bootstrap.LINUX, "amd64"),
        ):
            with (
                self.subTest(machine=arch),
                patch("os.uname") as uname,
                patch("os.path.exists", return_value=True),
                patch.object(Path, "is_char_device", return_value=True),
                patch("os.access", return_value=True),
                patch(
                    "shutil.which", side_effect=lambda name: name in ("apt-get", "sudo")
                ) as which,
                patch(
                    "subprocess.run", return_value=subprocess.CompletedProcess([], 0)
                ) as run,
            ):
                uname.return_value.machine = arch
                self.assertIs(bootstrap.tools(), helpers)
                self.assertIn(arch, helpers["ansi"][0])
                self.assertIn(arch, helpers["uv"][0])
                self.assertIn(spelling, helpers["cloudflared"][0])
                self.assertIn(
                    "arm64" if arch == "aarch64" else arch,
                    helpers["github-mcp-server"][0],
                )
                with self.assertRaisesRegex(ValueError, package):
                    host.virtualization()
                which.assert_called_once_with("qemu-system-" + arch)
                self.assertEqual(
                    list(provision.available_tools(ansi_ready=True)),
                    [provision.Tool.QEMU],
                )
                provision.install_tool(provision.Tool.QEMU)
                extra = ["ipxe-qemu"] if arch == "aarch64" else []
                self.assertEqual(
                    run.call_args.args[0],
                    [
                        "sudo",
                        "apt-get",
                        "install",
                        "--no-install-recommends",
                        package,
                        *extra,
                    ],
                )

    def test_existing_arm_qemu_can_repair_just_the_missing_network_rom(self):
        with (
            tempfile.TemporaryDirectory() as root,
            patch("os.uname", return_value=SimpleNamespace(machine="aarch64")),
            patch("os.path.exists", return_value=True),
            patch.object(Path, "is_char_device", return_value=True),
            patch("os.access", return_value=True),
            patch("shutil.which", side_effect=lambda name: "/usr/bin/" + name),
            patch.object(
                host, "command", return_value=os.fsencode(f"/missing\n{root}")
            ) as probe,
            patch(
                "subprocess.run", return_value=subprocess.CompletedProcess([], 0)
            ) as run,
        ):
            with self.assertRaisesRegex(
                ValueError, "efi-virtio.rom.*apt-get install ipxe-qemu"
            ):
                host.virtualization()
            self.assertEqual(
                probe.call_args.args, ("/usr/bin/qemu-system-aarch64", "-L", "help")
            )
            self.assertEqual(
                list(provision.available_tools(ansi_ready=True)), [provision.Tool.IPXE]
            )
            run.assert_not_called()
            provision.install_tool(provision.Tool.IPXE)
            self.assertEqual(
                run.call_args.args[0],
                ["sudo", "apt-get", "install", "--no-install-recommends", "ipxe-qemu"],
            )
            (Path(root) / "efi-virtio.rom").write_bytes(b"fixture")
            self.assertEqual(list(provision.available_tools(ansi_ready=True)), [])
            self.assertTrue(
                host.has_network_rom("aarch64", "/usr/bin/qemu-system-aarch64")
            )

    def test_reject_other_architectures_and_missing_kvm(self):
        with patch("os.uname") as uname, patch("os.path.exists", return_value=False):
            uname.return_value.machine = "riscv64"
            with self.assertRaisesRegex(ValueError, "ARM64"):
                bootstrap.tools()
            uname.return_value.machine = "aarch64"
            with self.assertRaisesRegex(ValueError, "/dev/kvm"):
                host.virtualization()


@unittest.skipUnless(sys.platform == "linux", "systemd user services")
class Startup(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ, {"HOME": home, "PATH": os.environ["PATH"]}, clear=True
            )
        )
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.target = Installation()
        self.target.state.mkdir(parents=True, mode=0o700)
        self.services = managed.Services(self.target)
        self.enterContext(patch.object(systemd, "available", return_value=True))
        self.calls = self.enterContext(
            patch.object(host, "command", side_effect=self.command)
        )
        self.url = ORIGIN + settings.CALLBACK
        self.quick = "https://example.trycloudflare.com" + settings.CALLBACK
        self.unit = systemd.template(self.target)

    def command(self, *args, **kwargs):
        if "LoadState" in args:
            return b"not-found"
        if "Linger" in args:
            return b"no"
        return b""

    def test_default_and_noninteractive_paths_do_not_touch_systemd(self):
        with patch("click.termui.visible_prompt_func", return_value="") as prompt:
            self.assertFalse(guided.startup(self.target))
        self.assertIn("Startup [1]", prompt.call_args.args[0])
        self.assertIn("Always on", self.output.getvalue())
        with (
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(control.operations, "inspect") as inspect,
            patch.object(ui, "report", return_value=True),
            patch.object(guided, "startup") as startup,
        ):
            inspect.return_value.config = None
            control.run("setup", check=True)
            startup.assert_not_called()
        self.calls.assert_not_called()
        self.assertFalse(self.unit.exists())

    def test_choice_precedes_host_setup_and_reaches_interview(self):
        with (
            patch.object(sys.stdin, "isatty", return_value=True),
            patch("click.termui.visible_prompt_func", return_value="2"),
            patch.object(
                control.prerequisites,
                "prepare_tools",
                side_effect=lambda target: self.assertTrue(self.calls.called),
            ),
            patch.object(control.operations, "inspect"),
            patch.object(ui, "report", return_value=True),
            patch.object(guided, "setup") as setup,
        ):
            control.run("setup")
        self.assertTrue(setup.call_args.kwargs["always_on"])
        self.assertFalse(self.unit.exists())

    def test_check_systemd_kvm_access_before_interview(self):
        with (
            patch.object(host, "command", side_effect=ValueError("reboot")) as run,
            patch.object(prerequisites, "verify_model") as model,
            self.assertRaisesRegex(ValueError, "reboot"),
        ):
            guided.setup(self.target, always_on=True)
        self.assertIn("systemd-run", run.call_args.args)
        self.assertIn("/dev/kvm", run.call_args.args)
        model.assert_not_called()
        self.assertFalse(self.unit.exists())

    def test_shell_only_model_key_needs_private_storage_for_boot(self):
        profile = '[[models]]\ndefault=true\napi_key_env="OPENAI_API_KEY"\n'
        snapshot = SimpleNamespace(
            target=self.target, model=provision.ModelFiles(profile, "")
        )
        with (
            patch.dict(os.environ, OPENAI_API_KEY=SECRET),
            patch.object(prerequisites, "model") as model,
        ):
            prerequisites.service_model(snapshot)
            model.assert_called_once_with(self.target, replace=True)
            snapshot.model = provision.ModelFiles(profile, "OPENAI_API_KEY=saved\n")
            self.assertIs(prerequisites.service_model(snapshot), snapshot)
            model.assert_called_once()
        self.assertNotIn(SECRET, self.output.getvalue())

    def test_stable_endpoint_menu_omits_temporary_tunnels(self):
        with (
            patch("click.termui.visible_prompt_func", side_effect=["2", ORIGIN, ""]),
            patch.object(endpoints.funnel, "available", return_value=False),
            patch.object(routing, "probe"),
        ):
            self.assertEqual(
                endpoints.choose(self.services, None, persistent=True), self.url
            )
        self.assertNotIn("Cloudflare Quick Tunnel", self.output.getvalue())
        with (
            self.assertRaisesRegex(ValueError, "stable"),
            systemd.install(self.target, self.quick),
        ):
            self.fail("unexpected installation")
        self.assertFalse(self.unit.exists())

    def test_enable_only_after_success_and_keep_linger_on_removal(self):
        with systemd.install(self.target, self.url):
            self.assertTrue(systemd.installed(self.target))
            self.assertEqual(self.unit.stat().st_mode & 0o777, 0o600)
            text = self.unit.read_text()
            self.assertIn("Restart=always", text)
            self.assertIn("/usr/bin/env -i", text)
            self.assertNotIn(SECRET, text)
            self.assertNotIn(SIGNING, text)
            self.assertFalse(any("enable" in c.args for c in self.calls.call_args_list))
        commands = [c.args for c in self.calls.call_args_list]
        self.assertIn(
            ("systemctl", "--user", "enable", *map(systemd.unit, systemd.ROLES)),
            commands,
        )
        self.assertIn(("loginctl", "enable-linger"), commands)
        with patch.object(systemd, "ctl", return_value=b"active") as ctl:
            self.assertTrue(self.services.running("receiver"))
            self.services.stop("receiver")
            ctl.assert_called_with("stop", systemd.unit("receiver"))
        systemd.remove(self.target)
        self.assertFalse(self.unit.exists())
        self.assertFalse(
            any("disable-linger" in c.args for c in self.calls.call_args_list)
        )

    def test_cancel_or_denied_linger_removes_only_new_units(self):
        for cancel in (True, False):

            def command(*args, **kwargs):
                if "enable-linger" in args:
                    raise ValueError("denied")
                return self.command(*args, **kwargs)

            with (
                self.subTest(cancel=cancel),
                patch.object(host, "command", side_effect=command) as run,
                self.assertRaises(KeyboardInterrupt if cancel else ValueError),
                systemd.install(self.target, self.url),
            ):
                self.services.launch("runtime", [], {}, self.target.home)
                if cancel:
                    raise KeyboardInterrupt
            self.assertFalse(self.unit.exists())
            self.assertTrue(
                any(
                    "disable" in c.args and "--now" in c.args
                    for c in run.call_args_list
                )
            )

    def test_existing_units_are_never_overwritten_or_removed(self):
        self.unit.parent.mkdir(parents=True)
        self.unit.write_text("unrelated")
        with (
            self.assertRaisesRegex(ValueError, "existing"),
            systemd.install(self.target, self.url),
        ):
            self.fail("replaced existing unit")
        systemd.remove(self.target)
        self.assertEqual(self.unit.read_text(), "unrelated")

    def test_service_rebuilds_isolated_environments_from_private_files(self):
        values = {
            settings.key(k): settings.validate(k, v)
            for k, v in zip(wizard.FIELDS, ANSWERS)
        }
        settings.save(self.target.receiver, settings.render("", values))
        settings.save(
            self.target.runtime, settings.render("", {"OPENAI_API_KEY": "model-only"})
        )
        with closing(state.connect(self.target.state)) as db:
            db.execute(
                "INSERT INTO installation VALUES(1, 'client','org',?,'app','access','refresh',0)",
                (TEAM,),
            )
        with (
            systemd.install(self.target, self.url),
            patch.object(host, "virtualization"),
            patch.object(host, "model"),
            patch("os.chdir"),
            patch("os.execvpe") as execute,
        ):
            for role in systemd.ROLES:
                managed.serve_unit(self.target, role)
            receiver, runtime = [c.args[2] for c in execute.call_args_list]
            self.assertTrue(self.services.settings_current())
            self.assertIn(SECRET, receiver.values())
            self.assertNotIn("model-only", receiver.values())
            self.assertIn("model-only", runtime.values())
            self.assertNotIn(SECRET, runtime.values())
            self.assertNotIn(SIGNING, runtime.values())
