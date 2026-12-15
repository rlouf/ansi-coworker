"""Prepare the quickstart layout for one dedicated, unprivileged user."""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import bootstrap, host
from .host import require

LISTENER = "liaison-listener"


def private_file(path, *, confirm_permissions=None):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    require(
        not stat.S_ISLNK(info.st_mode),
        f"{path} is a symbolic link. Use a private regular file with mode 0600.",
    )
    require(stat.S_ISREG(info.st_mode), f"{path} must be a regular file.")
    require(
        info.st_uid == os.getuid(),
        f"{path} belongs to another user. Use a file owned by your account.",
    )
    require(
        info.st_nlink == 1,
        f"{path} has multiple hard links. Use a separate private file.",
    )
    mode = stat.S_IMODE(info.st_mode)
    if mode == 0o600:
        return
    message = f"{path} has mode {mode:04o}."
    if confirm_permissions is None or mode & 0o600 != 0o600:
        raise ValueError(f"{message} Use 0600 (owner read/write only).")

    # Pin the original file while the user decides. Never chmod a replacement
    # or a file that acquired another link during the prompt.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        require(
            confirm_permissions(
                f"{message} Restrict it to 0600 (owner read/write only)?"
            ),
            "Permissions unchanged. Check ~/.ansi/models.toml and repeat setup.",
        )
        current = os.fstat(fd)
        require(
            os.path.samestat(info, current)
            and os.path.samestat(current, path.lstat())
            and current.st_uid == os.getuid()
            and current.st_nlink == 1
            and current.st_ctime_ns == info.st_ctime_ns,
            "The model profile changed. Check ~/.ansi/models.toml and repeat setup.",
        )
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def child_env():
    # The model check needs the runtime's provider key. Receiver-only secrets
    # supplied for unattended setup must never reach ansi.
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LINEAR_", "GITHUB_", "ANSI_LINEAR_"))
    }


def doctor_failure(report):
    # Details can contain profile contents and paths. Only quote known check
    # names, even if a plugin or an agent supplies a name of its own.
    checks = report.get("checks") if isinstance(report, dict) else None
    if not isinstance(checks, list):
        return ""
    known = [
        "config",
        "model",
        "vm",
        "agents",
        "global-agents",
        "plugins",
        "skills",
        "database",
        "journal",
        "queue",
    ]
    names = ", ".join(
        check["name"]
        for check in checks
        if isinstance(check, dict)
        and check.get("status") == "error"
        and check.get("name") in known
    )
    return f"ansi doctor failed ({names}). " if names else "ansi doctor failed. "


class Probe(StrEnum):
    PROFILE = "Default model"
    MODEL = "Live model"
    SERVICES = "Receiver and listener"
    HTTPS = "HTTPS"
    LINEAR = "Linear grant"
    GITHUB = "GitHub"
    FEEDBACK = "GitHub App webhook settings"
    SIGNATURE = "Signed GitHub webhook"


class HostCheck(StrEnum):
    STORAGE = "Private storage"
    WORKSPACE = "Workspace and plugins"
    ANSI = f"ansi {bootstrap.ANSI_VERSION}"


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""
    repair: str | None = None


class Installation:
    def __init__(self, checkout, *, progress=lambda _: None):
        self.progress = progress
        self.checkout = checkout.resolve()
        self.home = Path.home()
        name = bootstrap.install_name()
        self.state = self.home / ".local/state" / name
        self.data = self.home / ".local/share" / name
        self.workspace = self.data / "work/live"
        self.boot = self.data / f"boot-v{bootstrap.ANSI_VERSION}"
        self.plugin = self.home / ".ansi/plugins" / LISTENER
        self.receiver = self.state / "receiver.env"
        self.github = self.state / "github.env"
        self.runtime = self.state / "runtime.env"
        self.profile = self.home / ".ansi/models.toml"
        self.draft = self.state / "setup.pending"
        self.source = self.checkout / "plugins" / LISTENER
        # Older receivers have a cursor into the user's default ansi journal.
        # Pin the private directory before activation, even if the first
        # runtime has not created the database yet.
        self.journal_dir = self.state / "journal"
        previous = self.receiver.exists() or (self.state / "bridge.sqlite").exists()
        if previous and not self.journal_dir.exists():
            self.journal = self.home / ".ansi/ansi.sqlite"
        else:
            self.journal = self.journal_dir / "ansi.sqlite"

    def paths(self, *, stopping=False, confirm_profile=None):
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
        for path in (self.receiver, self.draft, self.runtime):
            private_file(path)
        require(
            not (self.state / "RESTORE_PENDING").exists(),
            "Keep this restored installation offline. See docs/deployment.md.",
        )
        require(not self.journal_dir.is_symlink(), "Use a real ansi journal directory.")
        if self.journal_dir.exists():
            host.storage(self.journal_dir)
            private_file(self.journal_dir / "ansi.sqlite")
        require(
            not (self.state / "bridge.sqlite").is_symlink(),
            "Use the original receiver database.",
        )
        private_file(self.profile, confirm_permissions=confirm_profile)

    def inspect(self):
        require(
            (self.source / "plugin.yaml").is_file()
            and (self.checkout / "live/ansi.toml").is_file(),
            "Run setup from the root of a reviewed ansi-coworker checkout.",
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
        if self.listener_update():
            return "Run setup to update the liaison-listener command."

    def listener_update(self):
        """Only the untouched manifest shipped before the rename can be upgraded."""
        if not self.plugin.exists():
            return False
        manifest = self.plugin / "plugin.yaml"
        expected = (self.source / "plugin.yaml").read_bytes()
        installed = (
            manifest.read_bytes()
            if manifest.is_file() and not manifest.is_symlink()
            else None
        )
        if installed == expected:
            return False
        require(
            installed == expected.replace(b'"ansi-coworker"', b'"ansi-linear"'),
            "Review the existing liaison-listener. Its manifest differs from this checkout.",
        )
        return True

    def tools_path(self):
        path = os.environ["PATH"]
        tool = bootstrap.path("ansi")
        if tool.is_file() and shutil.which("ansi") != str(tool):
            return str(tool.parent) + os.pathsep + path
        return path

    def runtime_env(self):
        from .settings import existing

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
        if sys.platform == "darwin" and (binary := host.vfkit()):
            runtime["ANSI_VFKIT"] = binary
        runtime.update(
            PATH=self.tools_path(),
            ANSI_SESSION_STORE=str(self.journal),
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
        host.version(self.ansi)
        path = self.tools_path()
        require(
            all(
                shutil.which(n, path=path) for n in ("ansi-runtime", "ansi-shell-guest")
            ),
            f"Install ansi-runtime and ansi-shell-guest alongside ansi v{bootstrap.ANSI_VERSION}.",
        )

    def checks(self, *, model=True):
        checks = (
            (HostCheck.STORAGE, self.paths),
            (HostCheck.WORKSPACE, self.inspect),
            (HostCheck.ANSI, self.binaries),
            (
                "vfkit" if sys.platform == "darwin" else "QEMU and KVM",
                host.virtualization,
            ),
        )
        if model:
            checks += (("Default model", lambda: host.model(False, self.ansi)),)
        for title, check in checks:
            try:
                result = check()
            except ValueError as exc:
                yield Check(title, False, str(exc))
            except (OSError, KeyError, TypeError):
                yield Check(
                    title,
                    False,
                    "Check the profile, file permissions and installed versions.",
                )
            else:
                yield Check(title, True, result or "")
                continue
            if title is HostCheck.STORAGE:
                return  # Do not inspect more files or run binaries through unsafe paths.

    def resources(self):
        return (
            ("Linux boot files", self.boot, self.prepare_boot),
            ("Private workspace", self.workspace, self.prepare_workspace),
            ("Trusted liaison-listener", self.plugin, self.prepare_listener),
        )

    def prepare_boot(self, stage):
        return bootstrap.unpack("boot", stage / "boot")

    def prepare_workspace(self, stage):
        live = stage / "live"
        live.mkdir(mode=0o700)
        (live / "plugins").mkdir()
        (live / "reference").mkdir()
        source = self.checkout / "live"
        for pattern in (
            "ansi.toml",
            "agents/*.md",
            "events/*.json",
            "skills/answer/SKILL.md",
            "skills/answer/bin/linear-turn",
            "skills/answer/bin/github-work",
        ):
            for path in source.glob(pattern):
                require(path.resolve() == path, "Remove links from the guest template.")
                target = live / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(path, target)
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

    def prepare(self, *, update_listener):
        from .settings import save

        self.paths()
        self.inspect()
        require(
            self.listener_update() == update_listener,
            "Listener changed. Review setup again.",
        )
        if update_listener:
            self.progress("Updating the liaison-listener command…")
            save(self.plugin / "plugin.yaml", (self.source / "plugin.yaml").read_text())
        for title, target, build in self.resources():
            if target.exists():
                continue
            self.progress(f"Preparing {title}…")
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
        self.check_workspace(self.workspace)
        if self.journal.parent == self.journal_dir:
            self.journal_dir.mkdir(mode=0o700, exist_ok=True)

    def doctor_root(self):
        # A first run can check the profile and journal against the template
        # before creating public routes or installing the listener.
        return self.workspace if self.workspace.exists() else self.checkout / "live"

    def check_workspace(self, root):
        host.command(
            "ansi",
            "doctor",
            "--json",
            cwd=root,
            env=self.runtime_env(),
            explain=doctor_failure,
            error="Run ./ansi-coworker doctor --workspace in a private terminal, then retry setup.",
        )

    def show_workspace_doctor(self):
        self.paths()
        self.binaries()
        # Keep raw diagnostics out of redirected output and setup logs.
        with open("/dev/tty", "w") as terminal:
            return subprocess.run(
                ["ansi", "doctor"],
                cwd=self.doctor_root(),
                env=self.runtime_env(),
                stdin=subprocess.DEVNULL,
                stdout=terminal,
                stderr=terminal,
                check=False,
            ).returncode
