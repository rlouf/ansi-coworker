"""First-run prerequisites for the guided Linux installation."""

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

from . import bootstrap, host, wizard
from .host import require


def prepare_tools(installation):
    device = Path("/dev/kvm")
    if os.uname().machine != "x86_64" or not device.is_char_device():
        return  # The normal host report includes the offline demo.
    missing = [
        pkg
        for exe, pkg in (("qemu-system-x86_64", "qemu-system-x86"), ("curl", "curl"))
        if not shutil.which(exe)
    ]
    if missing and shutil.which("sudo") and shutil.which("apt-get"):
        packages = " ".join(missing)
        if wizard.confirm(f"Install {packages} with sudo apt-get for the microVM?"):
            for action in (
                ["update"],
                ["install", "--no-install-recommends", *missing],
            ):
                require(
                    subprocess.run(["sudo", "apt-get", *action], check=False).returncode
                    == 0,
                    "Check apt and sudo permissions, then rerun ./ansi-linear setup.",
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
                os.execlp("sg", "sg", "kvm", "-c", "exec ./ansi-linear setup")
        return
    try:
        installation.binaries()
    except ValueError:
        if wizard.confirm(
            "Install ansi 0.10.0, runtime and guest privately in ~/.local/opt/ansi-linear?"
        ):
            tool = bootstrap.install("ansi")
            os.environ["PATH"] = str(tool.parent) + os.pathsep + os.environ["PATH"]


def model(installation, *, replace=False):
    profile = installation.profile
    contents = None
    if profile.exists():
        try:
            if replace:
                raise ValueError(
                    "Check the provider and model ID in ~/.ansi/models.toml."
                )
            host.model(False, installation.ansi)
        except ValueError:
            defaults = [
                m
                for m in tomllib.loads(profile.read_text()).get("models", [])
                if m.get("default")
            ]
            if len(defaults) != 1 or defaults[0].get("api_key_env") not in (
                "ANTHROPIC_API_KEY",
                "OPENAI_API_KEY",
            ):
                raise
            variable = defaults[0]["api_key_env"]
            print(
                "  Enter a key for your existing model. Check its URL in ~/.ansi/models.toml."
            )
        else:
            print("  [ok] Keeping the configured default model.")
            return
    else:
        print(
            "\n  Choose a model for the live agent. It will see authorized issue content."
        )
        print("  1  Anthropic Messages\n  2  OpenAI Chat Completions")
        while (choice := input("Provider [1/2] > ").strip()) not in ("1", "2"):
            print(
                "  Choose 1 or 2. For other providers, configure ~/.ansi/models.toml."
            )
        if choice == "1":
            variable, api, example = (
                "ANTHROPIC_API_KEY",
                "anthropic-messages",
                "claude-sonnet-4-6",
            )
            url = ""
        else:
            variable, api, example = "OPENAI_API_KEY", "chat-completions", "gpt-4.1"
            url = 'url = "https://api.openai.com/v1/chat/completions"\n'
        while True:
            name = input(f"Model ID [{example}] > ").strip() or example
            if re.fullmatch(r"[A-Za-z0-9._:-]+", name):
                break
            print("  Enter a model ID available to this account.")
        contents = (
            '[[models]]\nname = "liaison"\n'
            + f'model = {json.dumps(name)}\napi = "{api}"\n'
            + url
            + f'api_key_env = "{variable}"\ndefault = true\n'
        )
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
