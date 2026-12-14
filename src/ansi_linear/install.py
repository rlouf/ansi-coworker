"""Prepare the quickstart layout for one dedicated, unprivileged user."""

import os
import shutil
import stat
import sys
import tempfile
import tomllib
from pathlib import Path

from . import bootstrap, host
from .host import require

LISTENER = "liaison-listener"
SAMPLE = ("TASK.md", "packlist.py", "test_packlist.py")


def private_file(path):
    if path.exists() or path.is_symlink():
        info = path.lstat()
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600,
            f"Use a regular file owned by you with mode 0600 and no links for {path.name}.",
        )


def child_env():
    # The model check needs the runtime's provider key. Receiver-only secrets
    # supplied for unattended setup must never reach ansi or the boot helper.
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LINEAR_", "GITHUB_", "ANSI_LINEAR_"))
    }


class Installation:
    def __init__(self, checkout):
        self.checkout = checkout.resolve()
        self.home = Path.home()
        self.state = self.home / ".local/state/ansi-linear"
        self.data = self.home / ".local/share/ansi-linear"
        self.workspace = self.data / "work/live"
        self.boot = self.data / "boot-v0.10.0"
        self.plugin = self.home / ".ansi/plugins" / LISTENER
        self.receiver = self.state / "receiver.env"
        self.runtime = self.state / "runtime.env"
        self.profile = self.home / ".ansi/models.toml"
        self.draft = self.state / "setup.pending"
        self.source = self.checkout / "plugins" / LISTENER

    def paths(self, *, stopping=False):
        require(os.getuid() != 0, "Run setup as a dedicated non-root user.")
        for key, path in (
            ("ANSI_LINEAR_STATE_DIR", self.state),
            ("ANSI_LINEAR_WORKSPACE", self.workspace),
        ):
            require(
                os.getenv(key, str(path)) == str(path),
                f"Use the quickstart path for {key} or keep the existing manual installation.",
            )
        for path in (self.state, self.data, self.workspace, self.boot, self.plugin):
            require(
                path.is_absolute()
                and path.resolve() == path
                and not path.is_relative_to(self.checkout)
                and not self.checkout.is_relative_to(path),
                "Use a separate checkout and real directories outside it for host data.",
            )
            for parent in (path, *path.parents):
                if parent.exists():
                    info = parent.stat()
                    require(
                        parent.is_dir()
                        and info.st_uid == os.getuid()
                        and not info.st_mode & 0o022
                        and os.access(parent, os.W_OK | os.X_OK),
                        f"Use an owned, writable directory without shared write access at {parent}.",
                    )
                if parent == self.home:
                    break
        if stopping:
            return
        for directory in (self.state, self.data):
            if directory.exists():
                host.storage(directory)
            else:
                host.space(next(p for p in directory.parents if p.exists()))
        for path in (self.receiver, self.draft, self.profile, self.runtime):
            private_file(path)
        require(
            not (self.state / "RESTORE_PENDING").exists(),
            "Keep this restored installation offline. See docs/deployment.md.",
        )
        require(
            not (self.state / "bridge.sqlite").is_symlink(),
            "Use the original receiver database.",
        )

    def inspect(self):
        require(
            (self.source / "plugin.yaml").is_file()
            and (self.checkout / "live/ansi.toml").is_file()
            and (self.checkout / "tests/live/guest_boot.py").is_file(),
            "Run setup from the root of a reviewed ansi-linear checkout.",
        )
        work = self.workspace.parent
        require(
            not work.exists() or all(p == self.workspace for p in work.iterdir()),
            "Keep only live/ under the guest mount work/. Move other files out first.",
        )
        if self.workspace.exists():
            manifest = self.workspace / "ansi.toml"
            require(
                manifest.is_file()
                and not manifest.is_symlink()
                and (self.workspace / "agents/liaison.md").is_file(),
                "Existing live workspace is incomplete. Inspect it before retrying.",
            )
            try:
                project = tomllib.loads(manifest.read_text())
            except ValueError:
                raise ValueError("Check the installed live/ansi.toml syntax.") from None
            require(
                not {"http", "ninep"}.intersection(project),
                "Keep the runtime on the private Unix socket. Review live/ansi.toml.",
            )
        if self.boot.exists():
            require(
                all(
                    (self.boot / name).is_file()
                    and not (self.boot / name).is_symlink()
                    and os.access(self.boot / name, os.R_OK)
                    for name in ("vmlinuz", "initramfs.cpio.gz")
                ),
                "Inspect the incomplete boot bundle. See docs/runtime.md.",
            )
        else:
            require(
                shutil.which("curl"),
                "Install curl to download the verified Linux boot bundle.",
            )
        for plugins in (self.plugin.parent, self.workspace / "plugins"):
            require(not plugins.is_symlink(), "Use a real plugins directory.")
            for name in ("linear-bridge", "linear-github"):
                require(
                    not (plugins / name).exists(),
                    "Remove the previous plugin names first. See docs/linear.md.",
                )
        require(
            not (self.workspace / "plugins" / LISTENER).exists(),
            "Remove the workspace copy of liaison-listener. Use the global plugin only.",
        )
        if self.plugin.exists():
            manifest = self.plugin / "plugin.yaml"
            require(
                manifest.is_file()
                and not manifest.is_symlink()
                and manifest.read_bytes() == (self.source / "plugin.yaml").read_bytes(),
                "Review the existing liaison-listener. Its manifest differs from this checkout.",
            )

    def runtime_env(self):
        from .wizard import existing

        env = child_env()
        if self.runtime.exists():
            private_file(self.runtime)
            settings = existing(self.runtime.read_text())
            require(
                settings.keys() <= {"ANTHROPIC_API_KEY", "OPENAI_API_KEY"},
                "Only store model credentials in the wizard's runtime.env.",
            )
            env.update(settings)
        # Never pass the calling shell's unrelated credentials to a daemon.
        allowed = {
            "HOME",
            "PATH",
            "LANG",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "no_proxy",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
        }
        if self.profile.is_file():
            private_file(self.profile)
            try:
                models = tomllib.loads(self.profile.read_text()).get("models", [])
                for model in models:
                    name = model.get("api_key_env")
                    if name and name.endswith(("_KEY", "_TOKEN")):
                        allowed.add(name)
            except (ValueError, AttributeError, TypeError):
                raise ValueError("Check ~/.ansi/models.toml syntax.") from None
        runtime = {k: v for k, v in env.items() if k in allowed}
        runtime.update(
            ANSI_LINEAR_STATE_DIR=str(self.state),
            ANSI_LINEAR_WORKSPACE=str(self.workspace),
            ANSI_SHELL_WORKSPACE_ROOT=str(self.workspace.parent),
            MINIMAL_VM_KERNEL=str(self.boot / "vmlinuz"),
            MINIMAL_VM_INITRD=str(self.boot / "initramfs.cpio.gz"),
        )
        return runtime

    def ansi(self, *args, **kwargs):
        return host.command(*args, cwd=self.checkout, env=self.runtime_env(), **kwargs)

    def binaries(self):
        tool = bootstrap.path("ansi")
        if tool.is_file() and shutil.which("ansi") != str(tool):
            os.environ["PATH"] = str(tool.parent) + os.pathsep + os.environ["PATH"]
        host.version(self.ansi)
        require(
            all(shutil.which(n) for n in ("ansi-runtime", "ansi-shell-guest")),
            "Install ansi-runtime and ansi-shell-guest alongside ansi v0.10.0.",
        )

    def check(self, *, model=True):
        checks = (
            ("Private storage", self.paths),
            ("Workspace and plugins", self.inspect),
            ("ansi 0.10.0", self.binaries),
            ("QEMU and KVM", host.virtualization),
        )
        if model:
            checks += (("Default model", lambda: host.model(False, self.ansi)),)
        ok = True
        for title, check in checks:
            try:
                check()
            except ValueError as exc:
                print(f"  [!] {title} — {exc}")
            except (OSError, KeyError, TypeError):
                print(
                    f"  [!] {title} — Check the profile, file permissions and installed versions."
                )
            else:
                print(f"  [ok] {title}")
                continue
            ok = False
        return ok

    def resources(self):
        return (
            ("Linux boot files", self.boot, self.prepare_boot),
            ("Private workspace", self.workspace, self.prepare_workspace),
            ("Trusted liaison-listener", self.plugin, self.prepare_listener),
        )

    def prepare_boot(self, stage):
        host.command(
            sys.executable,
            "-I",
            self.checkout / "tests/live/guest_boot.py",
            stage / "boot",
            env={
                k: v
                for k, v in os.environ.items()
                if k.upper()
                in {
                    "PATH",
                    "HTTP_PROXY",
                    "HTTPS_PROXY",
                    "NO_PROXY",
                    "ALL_PROXY",
                    "SSL_CERT_FILE",
                    "SSL_CERT_DIR",
                    "CURL_CA_BUNDLE",
                }
            },
            raw=True,
            error="Could not prepare verified boot files. Check curl and retry setup.",
        )
        return stage / "boot"

    def prepare_workspace(self, stage):
        live = stage / "live"
        live.mkdir(mode=0o700)
        for folder in ("plugins", "reference"):
            (live / folder).mkdir()
        source = self.checkout / "live"
        for pattern in (
            "ansi.toml",
            "agents/*.md",
            "events/*.json",
            "skills/answer/SKILL.md",
            "skills/answer/bin/linear-turn",
        ):
            for path in source.glob(pattern):
                require(path.resolve() == path, "Remove links from the guest template.")
                target = live / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(path, target)
        for name in SAMPLE:
            shutil.copyfile(
                self.checkout / "examples/packing-list" / name,
                live / "reference" / name,
            )
        return live

    def prepare_listener(self, stage):
        host.command(
            "ansi",
            "plugins",
            "install",
            self.source,
            "--no-connect",
            cwd=self.checkout / "live",
            env={"HOME": str(stage), "PATH": os.environ["PATH"]},
            raw=True,
            error="Could not install liaison-listener. Review its manifest and retry.",
        )
        return stage / ".ansi/plugins" / LISTENER

    def prepare(self):
        self.paths()
        self.inspect()
        for title, target, build in self.resources():
            if target.exists():
                continue
            print(f"  Preparing {title}…", flush=True)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Publish whole directories. Never stage anything in the guest mount.
            parent = self.data if target == self.workspace else target.parent
            with tempfile.TemporaryDirectory(dir=parent) as tmp:
                ready = build(Path(tmp))
                require(
                    not target.exists(),
                    "Installation changed during setup. Review and retry.",
                )
                ready.rename(target)
        host.command(
            "ansi",
            "doctor",
            cwd=self.workspace,
            env=self.runtime_env(),
            raw=True,
            error="Run ansi doctor privately in the live workspace, then retry setup.",
        )
