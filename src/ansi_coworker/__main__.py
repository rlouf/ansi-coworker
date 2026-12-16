"""Command-line entry point for ansi-coworker."""

import asyncio
import os
import sqlite3
import sys
from pathlib import Path

import click

from . import ui, wizard
from .bootstrap import COMMAND
from .bridge import specialist
from .install import Probe


@click.group(
    invoke_without_command=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.version_option(package_name="ansi-coworker", message="ansi-coworker %(version)s")
@click.pass_context
def cli(ctx):
    """Connect ansi to Linear and GitHub.

    Run ansi-coworker setup to get started or resume a saved installation.
    """
    if ctx.invoked_subcommand is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return ctx.invoke(setup)
        click.echo(ctx.get_help())


def exclusive(options, *names, required=False):
    selected = sum(bool(options.get(name)) for name in names)
    if selected > 1 or (required and not selected):
        flags = ", ".join("--" + name.replace("_", "-") for name in names)
        rule = "exactly one" if required else "at most one"
        raise click.UsageError(f"Choose {rule} of {flags}.")


def setup_options(fn):
    """Options shared by setup and configure."""
    fn = click.option(
        "--apply", is_flag=True, help="Apply --config without prompting."
    )(fn)
    fn = click.option(
        "--config",
        type=click.Path(path_type=Path),
        metavar="FILE",
        help="Preview a TOML file without prompting.",
    )(fn)
    fn = click.option(
        "--discard-draft", is_flag=True, help="Forget unfinished answers only."
    )(fn)
    return click.option(
        "--check", is_flag=True, help="Inspect this host and saved connections locally."
    )(fn)


def run_wizard(command, options):
    from . import control

    modes = ("github", "prepare_only") if command == "setup" else ("only",)
    exclusive(options, "check", "config", "discard_draft", *modes)
    try:
        control.run(command, **options)
    except (KeyboardInterrupt, EOFError, click.Abort):
        click.echo("\nPaused. Run the same command to resume.")
        raise SystemExit(130) from None
    except (ValueError, OSError) as exc:
        ui.error("Setup stopped", str(exc))
        raise SystemExit(2) from None


@cli.command()
@click.option(
    "--github", is_flag=True, help="Connect or change GitHub after connecting Linear."
)
@click.option("--prepare-only", is_flag=True, help="Prepare files for manual startup.")
@setup_options
def setup(**options):
    """Install or resume your coworker.

    Choose a model, connect Linear and optionally register a GitHub App.
    Run again to check connections, manage people or repair your setup.
    Ctrl-C pauses the wizard. Run setup again to resume.
    """
    run_wizard("setup", options)


@cli.command()
@click.option(
    "--only",
    type=click.Choice(list(wizard.FIELDS)),
    help="Prompt for just one setting.",
)
@setup_options
def configure(**options):
    """Manage an installation or edit one setting with --only."""
    run_wizard("configure", options)


def manage(command):
    from . import control
    from .install import Installation

    control.service(command, Installation(progress=ui.busy))


@cli.command("_service", hidden=True)
@click.argument("role", type=click.Choice(["receiver", "runtime"]))
def service_worker(role):
    from . import managed
    from .install import Installation

    managed.serve_unit(Installation(), role)


@cli.command()
def start():
    """Start the configured receiver and runtime."""
    manage("start")


@cli.command()
def stop():
    """Stop only the processes started by setup."""
    manage("stop")


@cli.command()
def status():
    """Show local services, connections and recent activity."""
    manage("status")


@cli.command()
@click.option(
    "--workspace",
    is_flag=True,
    help="Show private workspace diagnostics, even during setup.",
)
@click.option(
    "--only",
    type=click.Choice([probe.name.lower() for probe in Probe]),
    multiple=True,
    help="Check just this connection. Repeat to combine checks. Only model makes a billable request.",
)
def doctor(workspace, only):
    """Check the live model, services, Linear and any GitHub connection."""
    from .install import Installation

    exclusive({"workspace": workspace, "only": only}, "workspace", "only")
    target = Installation()
    if workspace:
        raise SystemExit(target.show_workspace_doctor())

    from . import control, operations

    probes = tuple(Probe[name.upper()] for name in only) or None
    current = operations.inspect(target, model=not only)
    if not control.check(current, only=probes, probe_model=True):
        raise SystemExit(1)


def receiver(command, **options):
    from .bridge.server import run

    run(command, **options)


@cli.command()
def authorize():
    """Print a single-use Linear admin install URL."""
    receiver("authorize")


@cli.command()
def uninstall():
    """Revoke Linear access and keep local files."""
    if "ANSI_LINEAR_STATE_DIR" in os.environ:
        receiver("uninstall")
    else:
        manage("uninstall")


@cli.command()
def listen():
    """Run the trusted ansi plugin listener."""
    from .bridge.listener import listen as run_listener

    asyncio.run(run_listener())


@cli.command()
@click.option("--delivery", help="Trace a Linear delivery ID or github:DELIVERY_ID.")
def health(delivery):
    """Check the listener, local journal and pending work."""
    from .bridge.health import run

    run(delivery)


@cli.command()
@click.argument("operation", required=False, metavar="[ID]")
@click.option(
    "--retry",
    is_flag=True,
    help="Recheck a held operation, preserving evidence of a write.",
)
@click.option(
    "--confirm-absent",
    is_flag=True,
    help="Resend only after verifying the activity is absent.",
)
def deliveries(**options):
    """Inspect deliveries or recover one by operation ID."""
    exclusive(options, "retry", "confirm_absent")
    from .bridge.recovery import run

    run(**options)


@cli.command("recover-draft")
@click.argument("request")
def recover_draft(request):
    """Look up a missing draft receipt without pushing or creating a PR."""
    from contextlib import closing, nullcontext

    from . import github_connection, managed, settings
    from .bridge import repositories, state
    from .github_app import App, GitHubError
    from .host import require
    from .install import Installation

    target = None if os.getenv("ANSI_LINEAR_STATE_DIR") else Installation()
    try:
        with settings.locked(target) if target else nullcontext():
            if target:
                _, config = managed.settings(target)
                gh = github_connection.load(target)
                require(gh and gh.app, "Connect the original GitHub App first.")
                app, scope = gh.app, gh.repo
                reviewer, actors = gh.reviewer if gh.signing else "", config.actors
                env = managed.local_env(target)
            else:
                # The manual runtime profile has no verified Linear access list.
                env = os.environ
                app, scope = App.load(), env["ANSI_LINEAR_GITHUB_REPO"]
                reviewer, actors = "", ()
            app.validate(Path(env["ANSI_LINEAR_WORKSPACE"]))
            root = state.directory(env)
            require((root / "bridge.sqlite").is_file(), "No receiver store found.")
            with closing(state.connect(root)) as db:
                url = repositories.recover_draft(
                    db, request, app, scope, reviewer=reviewer, actors=actors
                )
    except GitHubError as exc:
        raise ValueError(str(exc)) from None
    except (KeyError, TypeError, AttributeError):
        raise ValueError("Check the GitHub App profile and draft on GitHub.") from None
    click.echo(url)


if specialist:
    from coworker_packing.cli import register, workflow_options

    register(cli)
else:

    def workflow_options(fn):
        return fn


@cli.command()
@click.option("--dry-run", is_flag=True, help="Resolve IDs without enabling writes.")
@click.option("--apply", is_flag=True, help="Save the verified mapping.")
@click.option("--disable", is_flag=True, help="Turn off board updates.")
@click.option(
    "--in-progress",
    default="In Progress",
    show_default=True,
    help="Started state name or ID.",
)
@click.option(
    "--in-review",
    default="In Review",
    show_default=True,
    help="Review state name or ID.",
)
@click.option("--needs-input", help="Label name or ID.")
@click.option(
    "--work-log", is_flag=True, help="Maintain a Work log on delegated issues."
)
@click.option(
    "--create-subissues",
    is_flag=True,
    help="Create proposed sub-issues with --work-log.",
)
@workflow_options
def workflow(**options):
    """Preview or enable delegated Linear status updates."""
    exclusive(options, "dry_run", "apply", "disable", required=True)
    options.pop("dry_run")  # Preview is the default when neither write flag is set.
    receiver("workflow", **options)


@cli.command()
@click.option("--port", type=click.IntRange(0, 65535), default=8787, show_default=True)
@click.option(
    "--verbose",
    is_flag=True,
    help="Log local retries, reconciliation and OAuth refresh.",
)
def serve(**options):
    """Serve OAuth and webhooks on loopback behind HTTPS."""
    receiver("serve", **options)


def main():
    """Return normally on success, including when invoked from Python."""
    try:
        cli.main(prog_name="ansi-coworker", standalone_mode=False)
        return
    except click.ClickException as exc:
        exc.show()
        raise SystemExit(exc.exit_code) from None
    except click.Abort:
        raise SystemExit(130) from None
    except ModuleNotFoundError as exc:
        if exc.name not in ("aiohttp", "ansi"):
            raise
        message = "Reinstall ansi-coworker to restore its receiver and runtime SDK."
    except sqlite3.Error:
        message = f"Cannot read the receiver store. Check {COMMAND} status and the private state directory."
    except (ValueError, OSError) as exc:
        message = str(exc)
    ui.error("Command failed", message)
    raise SystemExit(2)


if __name__ == "__main__":
    main()
