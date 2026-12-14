"""Small, scrollback-friendly terminal layout for the setup commands."""

import os
import shutil
import sys
import textwrap
from contextlib import contextmanager


def interactive(stream):
    return stream.isatty() and os.getenv("TERM") != "dumb" and not os.getenv("NO_COLOR")


def width():
    return min(84, shutil.get_terminal_size().columns)


def style(text, code, *, stream=None):
    if not text or not interactive(stream or sys.stdout):
        return text
    return f"\033[{code}m{text}\033[0m"


def accent(text):
    return style(text, "1;38;5;208" if "256color" in os.getenv("TERM", "") else "1;33")


def banner(title):
    print(f"\n  [{accent('▮')}] {style('ansi-coworker', '1')}   {style(title, '2')}")


def section(title, step=None):
    number = f"{step}/5  " if step else ""
    rule = "─" * max(0, width() - len(title) - len(number) - 6)
    print(f"\n  {accent(number)}{style(title, '1')}  {style(rule, '2')}")


def heading(title):
    print("\n  " + style(title, "1"))


def note(text, *, indent=2):
    # Never fold a URL, a path or a code in the middle of a word.
    lines = textwrap.wrap(
        text,
        max(1, width() - indent - 2),
        break_long_words=False,
        break_on_hyphens=False,
    )
    for line in lines:
        print(" " * indent + line)


def ok(text):
    print("  " + style("✓", "1;32") + "  " + text, flush=True)


def warn(text):
    print("  " + style("!", "1;33") + "  " + text)


def busy(text):
    print("  " + style("·", "2") + "  " + text, flush=True)


def choice(number, label, detail=""):
    print(f"  {accent(str(number))}  {style(label, '1')}")
    if detail:
        note(detail, indent=5)


def prompt(label):
    return "  " + accent(label)


def value(label, text):
    # Copyable values get their own line. Leave wrapping to the terminal.
    print("  " + style(label, "1"))
    print("  " + style(str(text), "36"), flush=True)


def rows(items):
    """Keep labels aligned and move long values below them on narrow screens."""
    column = max(len(label) for label, _ in items) + 2
    for label, detail in items:
        if 2 + column + len(detail) > width():
            value(label, detail)
        else:
            print("  " + style(label.ljust(column), "2") + detail)


@contextmanager
def countdown():
    """Redraw one short line on a terminal. In logs print each stage once."""
    previous = None
    inline = False

    def update(stage, seconds):
        nonlocal previous, inline
        if previous == (stage, seconds):
            return
        timer = f"{seconds // 60}:{seconds % 60:02} left"
        live = interactive(sys.stdout) and width() > len(stage) + len(timer) + 6
        if inline:
            print("\r\033[2K", end="")
        if live:
            print(f"  {accent(timer)}  {stage}", end="", flush=True)
        elif inline or not previous or stage != previous[0]:
            busy(stage)
        previous, inline = (stage, seconds), live

    try:
        yield update
    finally:
        if inline:
            print("\r\033[2K", end="", flush=True)
