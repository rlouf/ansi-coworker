"""Build a separate, disposable workspace for the specialist demonstration."""

import json
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = HERE / "live"


def prepare():
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir()
    source = ROOT / "live"
    for pattern in (
        "ansi.toml",
        "agents/*.md",
        "events/*.json",
        "skills/answer/SKILL.md",
        "skills/answer/bin/*",
    ):
        for path in source.glob(pattern):
            if path.is_file() and not path.is_symlink():
                dest = OUT / path.relative_to(source)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(path, dest)
    for folder in ("events", "agents"):
        shutil.copytree(HERE / folder, OUT / folder, dirs_exist_ok=True)
    (OUT / "reference").mkdir()
    for name in ("packlist.py", "test_packlist.py", "TASK.md"):
        shutil.copyfile(ROOT / "examples/packing-list" / name, OUT / "reference" / name)
    for name in ("linear.request", "linear.reply", "liaison.update"):
        path = OUT / "events" / (name + ".json")
        schema = json.loads(path.read_text())
        props = schema["properties"]
        if name == "liaison.update":
            props["outcome"]["enum"].append("implement")
            props["empty"] = {"type": "string", "enum": ["array", "silent"]}
        else:
            props["sample_patch"] = {"enum": ["ask", "decision", "revision"]}
        path.write_text(json.dumps(schema, indent=2) + "\n")
    agent = OUT / "agents/liaison.md"
    agent.write_text(
        agent.read_text()
        .replace("  - linear.request", "  - work.finished\n  - linear.request")
        .replace(
            "resumed]}",
            "resumed, implement]}\n      empty: {type: string, enum: [array, silent]}",
        )
    )
    skill = OUT / "skills/answer/SKILL.md"
    skill.write_text(
        skill.read_text().split("For code changes without the GitHub App")[0]
        + (HERE / "skill.md").read_text()
    )


if __name__ == "__main__":
    prepare()
