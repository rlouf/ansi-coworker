"""Host prerequisites and model profile changes for a private installation."""

import json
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
from urllib.parse import urlsplit

from . import bootstrap, host, settings
from .bootstrap import COMMAND
from .host import private_file, require

COMPAT_KEY = "OPENAI_COMPATIBLE_API_KEY"
PROVIDERS = {
    "ANTHROPIC_API_KEY": "anthropic",
    "OPENAI_API_KEY": "openai",
    COMPAT_KEY: "openai-compatible",
}
MODEL_ID = re.compile(r"[A-Za-z0-9._:/-]+")
CODEX_LOGIN = (
    "Sign in with ChatGPT on this host as the user running setup. "
    "Run codex login --device-auth, then repeat setup."
)


class Tool(Enum):
    QEMU = "qemu"
    IPXE = "ipxe-qemu"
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
        if shutil.which("sudo") and shutil.which("apt-get"):
            qemu = shutil.which(f"qemu-system-{machine}")
            if not qemu:
                yield Tool.QEMU
            elif not host.has_network_rom(machine, qemu):
                yield Tool.IPXE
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
    elif tool in (Tool.QEMU, Tool.IPXE):
        packages = (
            host.QEMU_PACKAGES[os.uname().machine]
            if tool is Tool.QEMU
            else (tool.value,)
        )
        for args in (
            ["update"],
            ["install", "--no-install-recommends", *packages],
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


def compatible_url(value):
    """Keep credentials out of argv and send bearer keys over TLS or loopback."""
    message = (
        "Enter an HTTPS base URL or chat completions URL without credentials, "
        "a query or a fragment. HTTP is allowed on localhost."
    )
    require(isinstance(value, str), message)
    try:
        url = urlsplit(value)
        require(
            url.hostname
            and url.username is None
            and url.password is None
            and url.port != 0
            and not re.search(r"[?#\\\s]", value)
            and value.isprintable()
            and (
                url.scheme == "https"
                or (
                    url.scheme == "http"
                    and url.hostname in ("localhost", "127.0.0.1", "::1")
                )
            ),
            message,
        )
    except ValueError:
        raise ValueError(message) from None
    base = value.rstrip("/")
    if not url.path.rstrip("/"):
        base += "/v1"
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


def codex_available(home):
    """Distinguish a file-backed ChatGPT login from an API-key-only Codex install."""
    auth = home / "auth.json"
    try:
        if not auth.is_file() or auth.stat().st_uid != os.getuid():
            return False
        token = json.loads(auth.read_bytes()).get("tokens", {}).get("access_token")
        return isinstance(token, str) and bool(token.strip())
    except (OSError, ValueError, AttributeError):
        return False


def model_profiles(contents):
    message = "Check ~/.ansi/models.toml syntax."
    try:
        profiles = tomllib.loads(contents or "").get("models", [])
    except ValueError:
        raise ValueError(message) from None
    require(
        isinstance(profiles, list) and all(isinstance(p, dict) for p in profiles),
        message,
    )
    return profiles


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

    def default(self):
        defaults = [m for m in model_profiles(self.profile) if m.get("default")]
        return defaults[0] if len(defaults) == 1 else {}

    def default_key(self):
        return self.default().get("api_key_env")

    @property
    def codex(self):
        return self.default().get("api") == "codex-responses"

    def variable(self):
        key = self.default_key()
        require(
            isinstance(key, str) and key in PROVIDERS,
            "Check the default model and credentials in ~/.ansi/models.toml.",
        )
        return key

    def save(self, target, contents, updates):
        require(
            ModelFiles.read(target) == self, "The model settings changed. Retry setup."
        )
        if contents:
            target.profile.parent.mkdir(mode=0o700, exist_ok=True)
            settings.save(target.profile, contents)
        if updates:
            settings.save(target.runtime, settings.render(self.runtime, updates))


@dataclass(frozen=True)
class Codex:
    home: Path
    name: str | None = None

    def validate(self, files):
        require(
            self.home.is_absolute()
            and str(self.home).isprintable()
            and (
                (files.profile is None and self.name and MODEL_ID.fullmatch(self.name))
                or (files.codex and self.name is None)
            ),
            "Check the Codex home and default model.",
        )

    def save(self, target, files):
        contents = None
        if self.name:
            contents = new_profile(target, None, self.name, codex_home=self.home)
        else:
            require(codex_available(self.home), CODEX_LOGIN)
        # ANSI reads and refreshes the original login. Only a custom directory
        # needs to survive a clean systemd environment.
        updates = (
            {}
            if self.home == target.home / ".codex"
            else {"CODEX_HOME": str(self.home)}
        )
        files.save(target, contents, updates)


@dataclass(frozen=True, repr=False)
class Model:
    variable: str
    key: str
    name: str | None = None
    endpoint: str | None = None

    def validate(self, files):
        require(
            self.key.strip() and self.key.isprintable(),
            "Supply a model key and retry setup.",
        )
        if files.profile is None:
            require(
                self.variable in PROVIDERS
                and self.name
                and MODEL_ID.fullmatch(self.name)
                and (self.variable == COMPAT_KEY) == bool(self.endpoint),
                "Choose a provider and a valid model ID.",
            )
            if self.endpoint:
                compatible_url(self.endpoint)
        else:
            require(
                not self.name
                and not self.endpoint
                and self.variable == files.variable(),
                "Check the existing default model in ~/.ansi/models.toml.",
            )

    def save(self, target, files):
        contents = None
        if self.name:
            contents = new_profile(
                target, self.variable, self.name, endpoint=self.endpoint
            )
        files.save(target, contents, {self.variable: self.key.strip()})


def new_profile(target, variable, name, *, endpoint=None, codex_home=None):
    """Obtain ansi defaults in isolation without sending credentials."""
    options = []
    if codex_home is not None:
        provider = "codex"
        require(codex_available(codex_home), CODEX_LOGIN)
    else:
        provider = PROVIDERS[variable]
        options.append(f"--api-key-env={variable}")
        if endpoint:
            options.append(f"--url={compatible_url(endpoint)}")
    with tempfile.TemporaryDirectory() as home:
        env = {"HOME": home, "PATH": target.tools_path()}
        if codex_home is not None:
            env["CODEX_HOME"] = str(codex_home)
        host.command(
            "ansi",
            "init",
            "--name=liaison",
            f"--provider={provider}",
            f"--model={name}",
            *options,
            "--no-verify",
            env=env,
            cwd=home,
            raw=True,
            error="Could not initialize the model. Check the provider and model ID.",
        )
        return (Path(home) / ".ansi/models.toml").read_text()
