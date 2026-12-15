"""Render the schemas that ansi needs in both event files and agent headers."""

import argparse
import json
from pathlib import Path

from ansi_coworker.contracts import DIALECT, events

ROOT = Path(__file__).resolve().parents[1]


def render(workspace, schemas, *, check=False):
    for name, schema in schemas.items():
        path = workspace / "events" / f"{name}.json"
        data = json.dumps({"$schema": DIALECT, **schema}, indent=2) + "\n"
        if check:
            if not path.exists() or path.read_text() != data:
                raise ValueError(f"{path} is stale. Run make contracts.")
        else:
            path.write_text(data)

    for path in (workspace / "agents").glob("*.md"):
        original = path.read_text()
        header, body = original.split("\n---\n", 1)
        if "\noutput:\n" not in header:
            continue
        before, output = header.split("\noutput:\n")
        name = output.splitlines()[0].removeprefix("  event: ")
        schema = json.loads((workspace / "events" / f"{name}.json").read_text())
        schema.pop("$schema", None)
        # JSON objects are valid YAML. Only the generated output field is replaced.
        value = json.dumps(schema, indent=2).replace("\n", "\n    ")
        data = f"{before}\noutput:\n  event: {name}\n  schema: {value}\n---\n{body}"
        if check:
            if data != original:
                raise ValueError(f"{path} is stale. Run make contracts.")
        else:
            path.write_text(data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    render(ROOT / "live", events(), check=parser.parse_args().check)
