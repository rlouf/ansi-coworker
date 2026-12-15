"""First-run prerequisites for the guided installation."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from . import bootstrap, host, ui, wizard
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
                ui.busy("Continuing in the kvm group for this session.")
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
                ui.ok("Using your default ansi model")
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
        ui.note(
            "Enter a key for your existing model. Check its URL in ~/.ansi/models.toml."
        )
    else:
        ui.heading("Choose a model")
        ui.note("This provider will receive the Linear issue and conversation.")
        ui.note("For other providers, configure ~/.ansi/models.toml.")
        choice = ui.menu(
            "Provider",
            [
                (
                    "Anthropic Messages",
                    "",
                    "Choose Anthropic for Claude. You’ll need an Anthropic API key with API credits.",
                ),
                (
                    "OpenAI Chat Completions",
                    "",
                    "Choose OpenAI for GPT models. You’ll need an OpenAI API key with API billing, separate from a ChatGPT subscription.",
                ),
            ],
        )
        choices = {"1": ("anthropic", "claude-sonnet-4-6"), "2": ("openai", "gpt-4.1")}
        provider, example = choices[choice]
        ui.note(
            "Press Enter for the model in brackets or type a model ID available to your account."
        )
        while True:
            name = ui.ask("Model ID", default=example)
            if re.fullmatch(r"[A-Za-z0-9._:-]+", name):
                break
            ui.warn("Enter a model ID available to this account.")
        variable, contents = new_profile(provider, name)
    ui.note("Your key stays in a private runtime.env file for restarts.")
    key = os.getenv(variable)
    if not key or not wizard.confirm(f"Save the existing {variable} from this shell?"):
        ui.note("Paste your API key and press Enter. The terminal hides what you type.")
        key = wizard.hidden(ui.prompt(f"{variable} (hidden) > "))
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
    ui.ok("Default model configured. Only the runtime receives its key.")


def verify_model(installation):
    model(installation)
    print()
    if not wizard.confirm(
        "Check this model with a small, potentially billable request?"
    ):
        ui.note("Check skipped. Startup can still use model credits.")
        return
    while True:
        try:
            host.model(True, installation.ansi)
            ui.ok("Model answered the check")
            return
        except ValueError as exc:
            ui.warn(str(exc))
            if not wizard.confirm("Replace the model key and retry the request?"):
                raise
            model(installation, replace=True)


def prepare_rust():
    if not shutil.which("cargo") and sys.platform == "darwin" and shutil.which("brew"):
        if wizard.confirm("Install Rust with Homebrew for this build?"):
            require(
                subprocess.run(["brew", "install", "rust"], check=False).returncode
                == 0,
                "Install Rust 1.91 or later, then retry setup --github.",
            )
