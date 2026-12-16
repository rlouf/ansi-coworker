"""Ask the operator about the available host and model plans."""

import os
import shutil

from . import bootstrap, operations, provision, settings, ui
from .host import QEMU_PACKAGES, require
from .operations import Probe, Tool


def prepare_tools(installation):
    current = operations.inspect(installation, model=False)
    prompts = {
        Tool.QEMU: f"Install {' '.join(QEMU_PACKAGES.get(os.uname().machine, ()))} with sudo apt-get for the microVM?",
        Tool.IPXE: "Install ipxe-qemu with sudo apt-get for the missing efi-virtio.rom?",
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


def model_id(example=""):
    if example:
        ui.note("Press Enter for the model in brackets or type another model ID.")
    while True:
        name = ui.ask("Model ID", default=example)
        if provision.MODEL_ID.fullmatch(name):
            return name
        ui.warn("Enter a model ID available to your account.")


def compatible_endpoint():
    ui.note(
        "Enter the base URL or the full chat completions URL. Leave the key out of the URL."
    )
    ui.note("For a local model on this machine, try http://127.0.0.1:8000/v1.")
    while True:
        try:
            url = provision.compatible_url(ui.ask("Endpoint URL"))
            ui.value("Requests will go to", url)
            return url
        except ValueError as exc:
            ui.warn(str(exc))


def choose_provider(installation):
    home = installation.codex_home()
    codex = provision.codex_available(home)
    ui.heading("Choose a model")
    ui.note("This provider will receive the Linear issue and conversation.")
    if not codex and (shutil.which("codex") or (home / "auth.json").exists()):
        ui.note("No file-backed ChatGPT login found. " + provision.CODEX_LOGIN)
    choice = ui.menu(
        "Provider",
        [
            (
                "Anthropic (API Key)",
                "",
                "Choose Anthropic for Claude. You’ll need an Anthropic API key with API credits.",
            ),
            (
                "OpenAI (API Key)",
                "",
                "Use an OpenAI API key with separate API billing.",
            ),
            (
                "Codex Subscription",
                "",
                "Use the ChatGPT login detected on this computer. Usage counts toward your subscription limits.",
            )
            if codex
            else None,
            (
                "OpenAI-compatible endpoint (API Key)",
                "",
                "Use a local server or another provider with the Chat Completions API. Supply its URL, model ID and key.",
            ),
        ],
        default="3" if codex else None,
    )
    ui.space()
    if choice == "3":
        ui.note(
            "ANSI will use and refresh your existing ChatGPT login. Subscription limits apply."
        )
        if home != installation.home / ".codex":
            ui.value("Codex directory saved for restarts", home)
        return operations.Codex(home, model_id("gpt-5.3-codex"))
    if choice == "4":
        endpoint = compatible_endpoint()
        return api_model(provision.COMPAT_KEY, model_id(), endpoint)
    variable, example = {
        "1": ("ANTHROPIC_API_KEY", "claude-sonnet-4-6"),
        "2": ("OPENAI_API_KEY", "gpt-4.1"),
    }[choice]
    return api_model(variable, model_id(example))


def api_model(variable, name=None, endpoint=None):
    ui.space()
    ui.note("Your key stays in a private runtime.env file for restarts.")
    key = os.getenv(variable)
    if not key or not ui.confirm(f"Save the existing {variable} from this shell?"):
        ui.note("Paste your API key and press Enter. The terminal hides what you type.")
        key = ui.hidden(f"{variable} (hidden)")
    return operations.Model(variable, key, name, endpoint)


def save_model(current, action):
    change = operations.plan(current, action)
    require(
        ui.confirm("Save these model settings in your private host profile?"),
        "No new model settings saved. Repeat setup to continue.",
    )
    operations.apply(change, approved=True)
    updated = operations.inspect(current.target, model=False)
    (profile,) = operations.verify(updated, only=[Probe.PROFILE])
    require(profile.ok, profile.detail)
    ui.ok(
        "Using your Codex subscription"
        if updated.model.codex
        else "Default model configured. Only the runtime receives its key."
    )
    return updated


def model(installation, *, replace=False):
    current = operations.inspect(installation, model=False)
    files = current.model
    require(files, "Check the private model files.")
    if files.profile is None:
        return save_model(current, choose_provider(installation))
    if files.codex:
        require(
            provision.codex_available(installation.codex_home()), provision.CODEX_LOGIN
        )
    if not replace:
        (profile,) = operations.verify(current, only=[Probe.PROFILE])
        if profile.ok:
            ui.ok("Using your default ansi model")
            return current
        require(not files.codex, profile.detail)
    variable = files.variable()
    if variable == provision.COMPAT_KEY:
        destination = files.default().get("url", "")
        provision.compatible_url(destination)
        ui.value("Check the saved destination before entering a key", destination)
    else:
        ui.note(
            "Enter a key for your existing model. Check its URL in ~/.ansi/models.toml."
        )
    return save_model(current, api_model(variable))


def service_model(current):
    files = current.model
    if files and files.codex:
        home = current.target.codex_home()
        if home != current.target.home / ".codex" and not settings.existing(
            files.runtime
        ).get("CODEX_HOME"):
            ui.value("Always on needs this Codex directory after reboot", home)
            return save_model(current, operations.Codex(home))
        return current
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
        if current.model.codex:
            raise ValueError(
                "Check your model access and subscription limits. "
                + provision.CODEX_LOGIN
            )
        if not ui.confirm("Replace the model key and retry the request?"):
            raise ValueError(check.detail)
        current = model(installation, replace=True)
