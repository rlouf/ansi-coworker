"""First-run prerequisites for the guided installation."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from . import bootstrap, host, wizard
from .host import require


def prepare_linux():
    device = Path("/dev/kvm")
    if os.uname().machine != "x86_64" or not device.is_char_device():
        return  # The normal host report includes the offline demo.
    if (
        not shutil.which("qemu-system-x86_64")
        and shutil.which("sudo")
        and shutil.which("apt-get")
        and wizard.confirm("Install qemu-system-x86 with sudo apt-get for the microVM?")
    ):
        for action in (
            ["update"],
            ["install", "--no-install-recommends", "qemu-system-x86"],
        ):
            require(
                subprocess.run(["sudo", "apt-get", *action], check=False).returncode
                == 0,
                "Check apt and sudo permissions, then rerun ./ansi-coworker setup.",
            )
    if not os.access(device, os.R_OK | os.W_OK):
        import grp
        import pwd

        user = pwd.getpwuid(os.getuid()).pw_name
        group = grp.getgrgid(device.stat().st_gid)
        if group.gr_name == "kvm" and shutil.which("sg") and shutil.which("sudo"):
            if group.gr_gid not in os.getgrouplist(user, os.getgid()):
                if not wizard.confirm(
                    f"Give {user} access to /dev/kvm with sudo usermod -aG kvm?"
                ):
                    return
                require(
                    subprocess.run(
                        ["sudo", "usermod", "-aG", "kvm", user], check=False
                    ).returncode
                    == 0,
                    "Ask an administrator for access to /dev/kvm.",
                )
            if group.gr_gid not in os.getgroups() and os.getgid() != group.gr_gid:
                print("  Continuing in the kvm group for this session.", flush=True)
                os.execlp("sg", "sg", "kvm", "-c", "exec ./ansi-coworker setup")
        return
    return True


def prepare_tools(installation):
    if sys.platform == "darwin":
        if not host.vfkit():
            brew = shutil.which("brew") or shutil.which("/opt/homebrew/bin/brew")
            if not brew or not wizard.confirm(
                "Install vfkit with Homebrew for ansi's microVM?"
            ):
                return
            require(
                subprocess.run([brew, "install", "vfkit"], check=False).returncode == 0,
                "Check Homebrew, then retry 'brew install vfkit'.",
            )
    elif not prepare_linux():
        return
    try:
        installation.binaries()
    except ValueError:
        if wizard.confirm(
            f"Install ansi {bootstrap.ANSI_VERSION}, runtime and guest privately in ~/.local/opt/{bootstrap.install_name()}?"
        ):
            tool = bootstrap.install("ansi")
            os.environ["PATH"] = str(tool.parent) + os.pathsep + os.environ["PATH"]


def new_profile(provider, name):
    """Let ansi supply its model defaults without a key or a billable probe."""
    variable = provider.upper() + "_API_KEY"
    with tempfile.TemporaryDirectory() as home:
        host.command(
            "ansi",
            "init",
            "--name=liaison",
            f"--provider={provider}",
            f"--model={name}",
            f"--api-key-env={variable}",
            "--no-verify",
            env={"HOME": home, "PATH": os.environ["PATH"]},
            cwd=home,
            raw=True,
            error="Could not initialize the model. Check the provider and model ID.",
        )
        return variable, (Path(home) / ".ansi/models.toml").read_text()


def model(installation, *, replace=False):
    profile = installation.profile
    contents = None
    if profile.exists():
        if not replace:
            try:
                host.model(False, installation.ansi)
            except ValueError:
                pass  # The configured provider may just need a key.
            else:
                print("  [ok] Keeping the configured default model.")
                return
        defaults = [
            m.get("api_key_env")
            for m in tomllib.loads(profile.read_text()).get("models", [])
            if m.get("default")
        ]
        require(
            len(defaults) == 1
            and defaults[0] in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"),
            "Check the default model and credentials in ~/.ansi/models.toml.",
        )
        variable = defaults[0]
        print(
            "  Enter a key for your existing model. Check its URL in ~/.ansi/models.toml."
        )
    else:
        print(
            "\n  Choose a model for the live agent. It will see authorized issue content."
        )
        print("  1  Anthropic Messages\n  2  OpenAI Chat Completions")
        choices = {"1": ("anthropic", "claude-sonnet-4-6"), "2": ("openai", "gpt-4.1")}
        while (choice := input("Provider [1/2] > ").strip()) not in choices:
            print(
                "  Choose 1 or 2. For other providers, configure ~/.ansi/models.toml."
            )
        provider, example = choices[choice]
        while True:
            name = input(f"Model ID [{example}] > ").strip() or example
            if re.fullmatch(r"[A-Za-z0-9._:-]+", name):
                break
            print("  Enter a model ID available to this account.")
        variable, contents = new_profile(provider, name)
    print("  A private runtime.env keeps the model key available across restarts.")
    key = os.getenv(variable)
    if not key or not wizard.confirm(f"Save the existing {variable} from this shell?"):
        key = wizard.hidden(f"{variable} (hidden) > ")
    require(key.strip() and key.isprintable(), "Supply a model key and retry setup.")
    require(
        wizard.confirm("Save these model settings in your private host profile?"),
        "No new model settings saved. Repeat setup to continue.",
    )
    if contents:
        require(not profile.exists(), "The model profile changed. Retry setup.")
        profile.parent.mkdir(mode=0o700, exist_ok=True)
        wizard.save(profile, contents)
    original = installation.runtime.read_text() if installation.runtime.exists() else ""
    wizard.save(installation.runtime, wizard.render(original, {variable: key.strip()}))
    host.model(False, installation.ansi)
    print("  [ok] Default model configured. Only the runtime receives its key.")


def verify_model(installation):
    model(installation)
    if not wizard.confirm(
        "Check this model now with a small, potentially billable request?"
    ):
        print(
            "  Provider check skipped. The runtime can still contact the provider on startup."
        )
        return
    while True:
        try:
            host.model(True, installation.ansi)
            print("  [ok] Model answered the check.")
            return
        except ValueError as exc:
            print(f"  {exc}")
            if not wizard.confirm("Replace the model key and retry the request?"):
                raise
            model(installation, replace=True)
