"""Run from the root of the ansi-coworker checkout."""

import argparse
import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from . import wizard
from .demo import demo
from .sample import Event, Settings, conversation


def reset(root: Path) -> None:
    """Replace only the disposable example, keeping previous work for review."""
    source = root / "examples/packing-list"
    target = root / "workspace/packing-list"
    if not source.is_dir() or not target.parent.is_dir():
        raise ValueError("run reset from the ansi-coworker checkout")
    if (
        target.parent.is_symlink()
        or target.is_symlink()
        or (root / ".state").is_symlink()
    ):
        raise ValueError("refusing to reset through a symlink")
    if target.exists():
        (root / ".state").mkdir(exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix="previous-", dir=root / ".state"))
        target.rename(backup / target.name)
        print(f"Previous copy saved under {backup}")
    shutil.copytree(
        source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    print(f"Ready in {target}")


async def emit(socket: Path, event: Event) -> None:
    from ansi import Runtime

    async with Runtime.connect(f"unix://{socket.absolute()}") as runtime:
        if not any(agent["slug"] == "liaison" for agent in await runtime.agents()):
            raise ValueError("the selected runtime does not serve the liaison agent")
        receipt = await runtime.publish(
            event.type, event.payload, idempotency_key=event.key
        )
        print(json.dumps(receipt, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(prog="ansi-coworker", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    wizard.arguments(commands)
    for name, description in (
        ("start", "start the configured receiver and runtime"),
        ("stop", "stop only the processes started by setup"),
        ("status", "inspect the local installation"),
    ):
        commands.add_parser(name, help=description)
    doctor = commands.add_parser(
        "doctor", help="check the model, public routes and local services"
    )
    doctor.add_argument(
        "--workspace",
        action="store_true",
        help="show local ansi doctor details in a private terminal, even during setup",
    )
    commands.add_parser("demo", help="replay the conversation offline")
    commands.add_parser("reset", help="restore the task and back up the previous copy")
    request = commands.add_parser(
        "event", help="preview a sample event or send it to local ansi"
    )
    request.add_argument("step", choices=["question", "delegate", "reply"])
    request.add_argument(
        "--run", default="sample", help="use one name for all steps of a run"
    )
    request.add_argument(
        "--socket", type=Path, help="publish to this trusted ansi Unix socket"
    )

    commands.add_parser("authorize", help="print a single-use Linear admin install URL")
    commands.add_parser(
        "uninstall",
        help="stop a guided installation and revoke Linear access, keeping local files",
    )
    commands.add_parser("listen", help="run the trusted ansi plugin listener")
    health = commands.add_parser(
        "health", help="check the listener, local journal and pending work"
    )
    health.add_argument(
        "--delivery", help="trace one Linear delivery ID or github:DELIVERY_ID"
    )
    deliveries = commands.add_parser(
        "deliveries", help="inspect pending deliveries or recover one held operation"
    )
    deliveries.add_argument("id", nargs="?", help="exact outbox operation UUID")
    recovery = deliveries.add_mutually_exclusive_group()
    recovery.add_argument(
        "--retry",
        action="store_true",
        help="recheck one held operation, preserving evidence of a possible write",
    )
    recovery.add_argument(
        "--confirm-absent",
        action="store_true",
        help="allow resending a missing activity after independently verifying its absence",
    )
    board = commands.add_parser(
        "workflow", help="preview or enable delegated Linear status updates"
    )
    action = board.add_mutually_exclusive_group(required=True)
    action.add_argument(
        "--dry-run", action="store_true", help="resolve IDs without enabling writes"
    )
    action.add_argument(
        "--apply", action="store_true", help="save the verified mapping"
    )
    action.add_argument("--disable", action="store_true", help="turn off board updates")
    board.add_argument(
        "--in-progress", default="In Progress", help="started state name or ID"
    )
    board.add_argument(
        "--in-review", default="In Review", help="started state name or ID"
    )
    board.add_argument("--needs-input", help="optional label name or ID")
    board.add_argument(
        "--work-log",
        action="store_true",
        help="maintain a Work log on delegated issues",
    )
    board.add_argument(
        "--create-subissues",
        action="store_true",
        help="create proposed sub-issues in the same team (requires --work-log)",
    )
    board.add_argument(
        "--sample-project",
        help="Linear project UUID for the tested packing-list sample",
    )
    board.add_argument(
        "--sample-repo",
        help="local ansi-coworker Git checkout (default: current directory)",
    )
    board.add_argument(
        "--sample-base", help="Git revision to pin at setup (default: HEAD)"
    )
    board.add_argument(
        "--draft-pr",
        action="store_true",
        help="publish the sample as a draft in ANSI_LINEAR_GITHUB_REPO and wait for CI",
    )
    board.add_argument("--ci-check", help="exact required GitHub check run name")
    board.add_argument(
        "--ci-app-id", type=int, help="numeric GitHub App ID that runs the check"
    )
    receiver = commands.add_parser(
        "serve", help="serve OAuth and webhooks on loopback behind HTTPS"
    )
    receiver.add_argument("--port", type=int, default=8787)
    receiver.add_argument(
        "--verbose",
        action="store_true",
        help="log local retries, reconciliation and OAuth refresh",
    )

    args = parser.parse_args()
    root = Path.cwd()
    try:
        if args.command in ("start", "stop", "status", "doctor") or (
            args.command == "uninstall" and "ANSI_LINEAR_STATE_DIR" not in os.environ
        ):
            from . import managed
            from .install import Installation

            target = Installation(root)
            if args.command == "doctor" and args.workspace:
                raise SystemExit(target.show_workspace_doctor())
            managed.run(args.command, target)
            return
        if args.command in ("setup", "configure"):
            try:
                wizard.run(args, root)
            except (KeyboardInterrupt, EOFError):
                print("\nPaused. Run the same command to resume.")
                raise SystemExit(130) from None
            return
        if args.command == "health":
            from .bridge.health import run

            run(args)
            return
        if args.command == "deliveries":
            from .bridge.recovery import run

            run(args)
            return
        if args.command in ("serve", "authorize", "uninstall", "workflow"):
            from .bridge.server import run

            run(args)
            return
        if args.command == "listen":
            from .bridge.listener import listen

            asyncio.run(listen())
            return
        if args.command == "reset":
            reset(root)
            return
        settings = Settings.load(root)
        if args.command == "demo":
            demo(settings)
            return
        event = conversation(settings, args.run)[args.step]
        if args.socket is None:
            print(json.dumps({"type": event.type, "payload": event.payload}, indent=2))
        else:
            asyncio.run(emit(args.socket, event))
    except ModuleNotFoundError as error:
        if error.name == "aiohttp":
            parser.error(
                "install the receiver with uv sync --locked --extra live --extra runtime"
            )
        if error.name != "ansi":
            raise
        parser.error("install the pinned SDK with uv sync --locked --extra runtime")
    except sqlite3.Error:
        parser.error(
            "Cannot read the receiver store. Check ./ansi-coworker status and the private state directory."
        )
    except (ValueError, OSError) as error:
        if args.command in ("setup", "configure"):
            from . import ui

            print(
                ui.style("\n  Setup stopped", "1;31", stream=sys.stderr),
                file=sys.stderr,
            )
            print(f"  {error}", file=sys.stderr)
            raise SystemExit(2) from None
        parser.error(str(error))


if __name__ == "__main__":
    main()
