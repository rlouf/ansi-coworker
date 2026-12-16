"""Scrollback-friendly terminal layout for the setup commands."""

import getpass
import os
import shutil
import sys
import textwrap
import warnings
from contextlib import contextmanager

import click
from rich.cells import cell_len
from rich.console import Console
from rich.control import Control, ControlType
from rich.panel import Panel
from rich.style import Style
from rich.text import Text

ACCENT = "bold #ffaf5f"


def console(*, error=False):
    stream = sys.stderr if error else sys.stdout
    color = (
        stream.isatty() and os.getenv("TERM") != "dumb" and not os.getenv("NO_COLOR")
    )
    return Console(
        file=stream,
        width=min(88, shutil.get_terminal_size().columns),
        force_terminal=color,
        force_jupyter=False,
        color_system="auto" if color else None,
        no_color=not color,
        markup=False,
        highlight=False,
        emoji=False,
    )


def space():
    """Separate groups in a terminal, including when color is disabled."""
    if sys.stdout.isatty():
        print()


def banner(title, *details):
    out = console()
    brand = Text.assemble(("ansi-coworker", ACCENT), "  /  ", (title, "bold"))
    out.print()
    if out.is_terminal:
        if details:
            brand.append("\n\n" + "\n".join(details))
        out.print(Panel(brand, border_style="dim", padding=(0, 1)))
    else:
        out.print(brand)
        if details:
            space()
        for line in details:
            note(line)


def private_link(url):
    """Single-use browser links must never be copied into redirected output."""
    with open("/dev/tty", "w") as terminal:
        print(url, file=terminal)


def link(label, url, *, hint):
    """Keep long public URLs copyable even without terminal hyperlink support."""
    out = console()
    if not out.is_terminal:
        value(label, url)
        return
    style = Style(color="cyan", underline=True, link=url)
    out.print(Text("  " + label, style), soft_wrap=True)
    note(hint)


def section(title, step=None):
    out = console()
    label = Text.assemble((f"{step}/5  " if step else "", ACCENT), (title, "bold"))
    out.print()
    if out.is_terminal and label.cell_len + 5 <= out.width:
        out.rule(label, align="left", style="dim")
    else:
        out.print("  ", label, sep="")


def _line(text, prefix=None, *, style="", error=False):
    # Wrap prose, but never split a path or URL in the middle.
    out = console(error=error)
    prefix = prefix or Text("  ")
    if out.file.isatty():
        text = textwrap.fill(
            text,
            max(1, out.width - prefix.cell_len),
            break_long_words=False,
            break_on_hyphens=False,
        ).replace("\n", "\n" + " " * prefix.cell_len)
    out.print(Text.assemble(prefix, (text, style)), soft_wrap=True)


def heading(title):
    console().print()
    _line(title, style="bold")


def note(text):
    _line(text)


def ok(text):
    _line(text, Text("  ✓  ", "bold green"))


def warn(text):
    _line(text, Text("  !  ", "bold yellow"))


def busy(text):
    _line(text, Text("  ·  ", "bold cyan"))


def choice(number, label, detail=""):
    _line(label, Text(f"  {number}  ", ACCENT), style="bold")
    if detail:
        _line(detail, Text("     "), style="dim")


def prompt(label):
    """Render a single prompt for Click or the private getpass reader."""
    out = console()
    with out.capture() as result:
        if out.file.isatty():
            out.print()
        out.print(Text("  " + label, ACCENT), soft_wrap=True, end="")
    return result.get()


def hidden(label):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt(label + " > "))
        except getpass.GetPassWarning:
            raise ValueError(
                "Use a private terminal with hidden input or --config."
            ) from None


def confirm(label):
    return click.confirm(
        prompt(label + " [y/N] "), show_default=False, prompt_suffix=""
    )


def ask(label, *, default="", choices=None):
    if default:
        label = f"{label} [{default}]"
    return click.prompt(
        prompt(label + " > "),
        prompt_suffix="",
        default=default,
        show_default=False,
        type=click.Choice(choices) if choices else str,
        show_choices=False,
    ).strip()


def menu(label, options, *, default=None):
    """Offer more context on demand without advancing the interview."""
    tips = {}
    space()
    for number, option in enumerate(options, 1):
        if option is None:
            continue  # Keep the other shortcuts stable when a provider is unavailable.
        title, detail, tip = option
        choice(number, title, detail)
        tips[str(number)] = tip
        if detail:
            space()
    choice("?", "Help me choose")
    if default is None:
        label += f" [{'/'.join(tips)}]"
    while True:
        answer = ask(label, default=default, choices=[*tips, "?"])
        if answer != "?":
            return answer
        space()
        for number, tip in tips.items():
            _line(tip, Text(f"  {number}  ", ACCENT))


def resource(title, *, exists):
    action = Text("  Keep    ", "dim") if exists else Text("  Create  ", "green")
    _line(title, action)


def value(label, text):
    # Leave wrapping to the terminal so copied values contain no extra newlines.
    _line(label, style="bold")
    console().print(Text("  " + str(text), "cyan"), soft_wrap=True)


def rows(items):
    """Align a summary when it fits. Stack long values on narrow screens."""
    out = console()
    column = max(cell_len(label) for label, _ in items)
    for label, detail in items:
        if 4 + column + cell_len(detail) <= out.width:
            gap = " " * (column - cell_len(label) + 2)
            out.print(
                Text.assemble(("  " + label + gap, "dim"), detail), soft_wrap=True
            )
        else:
            value(label, detail)


def error(title, message):
    console(error=True).print(Text("\n  " + title, "bold red"))
    _line(message, error=True)


@contextmanager
def countdown():
    """Redraw one short line on a terminal. In logs print each stage once."""
    out = console()
    clear = Control(ControlType.CARRIAGE_RETURN, (ControlType.ERASE_IN_LINE, 2))
    previous = None
    inline = False

    def update(stage, seconds):
        nonlocal previous, inline
        if previous == (stage, seconds):
            return
        timer = f"{seconds // 60}:{seconds % 60:02} left"
        status = Text.assemble((f"  {timer}  ", ACCENT), stage)
        live = out.is_terminal and out.width > status.cell_len
        if inline:
            out.control(clear)
        if out.is_terminal and not live and out.width > len(timer) + 2:
            if not previous or stage != previous[0]:
                busy(stage)
            status = Text("  " + timer, ACCENT)
            live = True
        if live:
            out.print(status, end="", soft_wrap=True)
        elif inline or not previous or stage != previous[0]:
            busy(stage)
        previous, inline = (stage, seconds), live

    try:
        yield update
    finally:
        if inline:
            out.control(clear)


def report(checks):
    passed = True
    for check in checks:
        text = f"{check.name} — {check.detail}" if check.detail else check.name
        (ok if check.ok else warn)(text)
        passed &= check.ok
    return passed
