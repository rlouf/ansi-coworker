"""Ask the operator about the available host and model plans."""

import os
import re

from . import bootstrap, operations, settings, ui
from .host import QEMU_PACKAGES, require
from .operations import Probe, Tool


def prepare_tools(installation):
    current = operations.inspect(installation, model=False)
    prompts = {
        Tool.QEMU: f"Install {QEMU_PACKAGES.get(os.uname().machine)} with sudo apt-get for the microVM?",
        Tool.KVM: "Give this account access to /dev/kvm with sudo usermod -aG kvm?",
        Tool.SESSION: "Continue setup in the kvm group for this session?",
        Tool.VFKIT: "Install vfkit with Homebrew for ansi's microVM?",
        Tool.ANSI: f"Install ansi {bootstrap.ANSI_VERSION}, runtime and guest privately in ~/.local/opt/{bootstrap.install_name()}?",
    }
    for tool in current.tools:
        change = operations.plan(current, tool)
        if not ui.confirm(prompts[tool]):
            return
        operations.apply(change, approved=True)


def model(installation, *, replace=False):
    current = operations.inspect(installation, model=False)
    require(current.model, "Check the private model files.")
    name = None
    if current.model.profile is not None:
        if not replace:
            (profile,) = operations.verify(current, only=[Probe.PROFILE])
            if profile.ok:
                ui.ok("Using your default ansi model")
                return current
        variable = current.model.variable()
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
        ui.space()
        ui.note(
            "Press Enter for the model in brackets or type a model ID available to your account."
        )
        while True:
            name = ui.ask("Model ID", default=example)
            if re.fullmatch(r"[A-Za-z0-9._:-]+", name):
                break
            ui.warn("Enter a model ID available to this account.")
        variable = provider.upper() + "_API_KEY"
        ui.space()
    ui.note("Your key stays in a private runtime.env file for restarts.")
    key = os.getenv(variable)
    if not key or not ui.confirm(f"Save the existing {variable} from this shell?"):
        ui.note("Paste your API key and press Enter. The terminal hides what you type.")
        key = ui.hidden(f"{variable} (hidden)")
    change = operations.plan(current, operations.Model(variable, key, name))
    require(
        ui.confirm("Save these model settings in your private host profile?"),
        "No new model settings saved. Repeat setup to continue.",
    )
    operations.apply(change, approved=True)
    updated = operations.inspect(installation, model=False)
    (profile,) = operations.verify(updated, only=[Probe.PROFILE])
    require(profile.ok, profile.detail)
    ui.ok("Default model configured. Only the runtime receives its key.")
    return updated


def service_model(current):
    files = current.model
    if (
        files
        and files.profile
        and (key := files.default_key())
        and os.getenv(key)
        and not settings.existing(files.runtime).get(key)
    ):
        ui.note(
            "Always on cannot read model keys from your shell. Save the key privately to use it after reboot."
        )
        return model(current.target, replace=True)
    return current


def verify_model(installation, *, always_on=False):
    current = model(installation)
    if always_on:
        current = service_model(current)
    if not ui.confirm("Check this model with a small, potentially billable request?"):
        ui.note("Check skipped. Startup can still use model credits.")
        return
    while True:
        (check,) = operations.verify(current, only=[Probe.MODEL])
        if check.ok:
            ui.ok("Model answered the check")
            return
        ui.warn(check.detail)
        if not ui.confirm("Replace the model key and retry the request?"):
            raise ValueError(check.detail)
        current = model(installation, replace=True)
