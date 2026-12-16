"""Host prerequisites and model profile changes for a private installation."""

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from . import bootstrap, host, settings
from .bootstrap import COMMAND
from .host import private_file, require


class Tool(Enum):
    QEMU = "qemu"
    KVM = "kvm"
    SESSION = "sg"
    VFKIT = "vfkit"
    ANSI = "ansi"


def brew():
    return shutil.which("brew") or shutil.which("/opt/homebrew/bin/brew")


def available_tools(*, ansi_ready):
    """Offer only supported repairs. Probing a host never installs anything."""
    if sys.platform == "darwin":
        if not host.vfkit():
            if not brew():
                return
            yield Tool.VFKIT
    else:
        device = Path("/dev/kvm")
        machine = os.uname().machine
        if machine not in host.QEMU_PACKAGES or not device.is_char_device():
            return
        if (
            not shutil.which(f"qemu-system-{machine}")
            and shutil.which("sudo")
            and shutil.which("apt-get")
        ):
            yield Tool.QEMU
        if not os.access(device, os.R_OK | os.W_OK):
            import grp
            import pwd

            user = pwd.getpwuid(os.getuid()).pw_name
            group = grp.getgrgid(device.stat().st_gid)
            if group.gr_name == "kvm" and shutil.which("sg") and shutil.which("sudo"):
                if group.gr_gid not in os.getgrouplist(user, os.getgid()):
                    yield Tool.KVM
                if group.gr_gid not in os.getgroups() and os.getgid() != group.gr_gid:
                    yield Tool.SESSION
            return
    if not ansi_ready:
        yield Tool.ANSI


def install_tool(tool):
    def run(*cmd, error):
        require(subprocess.run(list(cmd), check=False).returncode == 0, error)

    if tool is Tool.ANSI:
        bootstrap.install("ansi")
    elif tool is Tool.VFKIT:
        run(
            brew(),
            "install",
            tool.value,
            error=f"Check Homebrew, then retry 'brew install {tool.value}'.",
        )
    elif tool is Tool.QEMU:
        for args in (
            ["update"],
            [
                "install",
                "--no-install-recommends",
                host.QEMU_PACKAGES[os.uname().machine],
            ],
        ):
            run(
                "sudo",
                "apt-get",
                *args,
                error=f"Check apt and sudo permissions, then rerun {COMMAND} setup.",
            )
    elif tool is Tool.KVM:
        import pwd

        run(
            "sudo",
            "usermod",
            "-aG",
            "kvm",
            pwd.getpwuid(os.getuid()).pw_name,
            error="Ask an administrator for access to /dev/kvm.",
        )
    elif tool is Tool.SESSION:
        command = shlex.join([sys.executable, "-I", "-m", "ansi_coworker", "setup"])
        os.execlp("sg", "sg", "kvm", "-c", "exec " + command)


@dataclass(frozen=True, repr=False)
class ModelFiles:
    profile: str | None
    runtime: str

    @classmethod
    def read(cls, target):
        private_file(target.profile)
        private_file(target.runtime)
        return cls(
            target.profile.read_text() if target.profile.exists() else None,
            target.runtime.read_text() if target.runtime.exists() else "",
        )

    def default_key(self):
        defaults = [
            m.get("api_key_env")
            for m in tomllib.loads(self.profile).get("models", [])
            if m.get("default")
        ]
        return defaults[0] if len(defaults) == 1 else None

    def variable(self):
        key = self.default_key()
        require(
            key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"),
            "Check the default model and credentials in ~/.ansi/models.toml.",
        )
        return key


@dataclass(frozen=True, repr=False)
class Model:
    variable: str
    key: str
    name: str | None = None

    def validate(self, files):
        require(
            self.key.strip() and self.key.isprintable(),
            "Supply a model key and retry setup.",
        )
        if files.profile is None:
            require(
                self.variable in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
                and self.name
                and re.fullmatch(r"[A-Za-z0-9._:-]+", self.name),
                "Choose a provider and a valid model ID.",
            )
        else:
            require(
                not self.name and self.variable == files.variable(),
                "Check the existing default model in ~/.ansi/models.toml.",
            )

    def save(self, target, files):
        contents = new_profile(target, self.variable, self.name) if self.name else None
        require(
            ModelFiles.read(target) == files, "The model settings changed. Retry setup."
        )
        if contents:
            target.profile.parent.mkdir(mode=0o700, exist_ok=True)
            settings.save(target.profile, contents)
        settings.save(
            target.runtime,
            settings.render(files.runtime, {self.variable: self.key.strip()}),
        )


def new_profile(target, variable, name):
    """Obtain ansi defaults in isolation without sending credentials."""
    provider = variable.removesuffix("_API_KEY").lower()
    with tempfile.TemporaryDirectory() as home:
        host.command(
            "ansi",
            "init",
            "--name=liaison",
            f"--provider={provider}",
            f"--model={name}",
            f"--api-key-env={variable}",
            "--no-verify",
            env={"HOME": home, "PATH": target.tools_path()},
            cwd=home,
            raw=True,
            error="Could not initialize the model. Check the provider and model ID.",
        )
        return (Path(home) / ".ansi/models.toml").read_text()
