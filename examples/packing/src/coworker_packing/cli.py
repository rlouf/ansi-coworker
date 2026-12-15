"""Commands available only with the example installed."""

import asyncio
import json
from pathlib import Path

import click

from .demo import demo, reset
from .sample import Settings, conversation


def register(cli):
    cli.command()(demo)
    cli.command()(reset)
    cli.add_command(event)


@click.command()
@click.argument("step", type=click.Choice(["question", "delegate", "reply"]))
@click.option(
    "--run",
    default="sample",
    show_default=True,
    help="Use one name for every step of a run.",
)
@click.option(
    "--socket",
    type=click.Path(path_type=Path),
    help="Send to this trusted ansi Unix socket.",
)
def event(step, run, socket):
    """Preview a sample event or send it to local ansi."""
    item = conversation(Settings.load(Path.cwd()), run)[step]
    if socket is None:
        click.echo(json.dumps({"type": item.type, "payload": item.payload}, indent=2))
    else:
        asyncio.run(emit(socket, item))


async def emit(socket, item):
    from ansi import Runtime

    async with Runtime.connect(f"unix://{socket.absolute()}") as runtime:
        if not any(agent["slug"] == "liaison" for agent in await runtime.agents()):
            raise ValueError("the selected runtime does not serve the liaison agent")
        receipt = await runtime.publish(
            item.type, item.payload, idempotency_key=item.key
        )
        click.echo(json.dumps(receipt, indent=2))


def workflow_options(fn):
    for option in (
        click.option(
            "--sample-project", help="Linear project UUID for the packing-list sample."
        ),
        click.option(
            "--sample-repo",
            help="Local Git checkout. Defaults to the current directory.",
        ),
        click.option("--sample-base", help="Git revision to pin. Defaults to HEAD."),
        click.option(
            "--draft-pr",
            is_flag=True,
            help="Publish the sample to ANSI_LINEAR_GITHUB_REPO and wait for CI.",
        ),
        click.option("--ci-check", help="Exact required GitHub check run name."),
        click.option(
            "--ci-app-id", type=int, help="GitHub App ID that runs the check."
        ),
    ):
        fn = option(fn)
    return fn
