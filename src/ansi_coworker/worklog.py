"""Render the public section without parsing or reformatting the human brief."""

import hashlib
import re

LINE_LIMIT = 400
TITLE_LIMIT = 120
SUBISSUE_LIMIT = 3
FIELDS = {
    "plan": "Plan",
    "decisions": "Decisions",
    "evidence": "Evidence",
    "next": "Next",
}
HEADING = "## Work log"
MARKER = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+|\*\*)work[ \t]+log\b", re.IGNORECASE | re.MULTILINE
)


def line(text, limit):
    return (
        isinstance(text, str)
        and bool(text.strip())
        and len(text) <= limit
        and text.isprintable()
    )


def valid(data):
    if not isinstance(data, dict) or set(data) - FIELDS.keys() - {"subissues"}:
        return False
    titles = data.get("subissues", [])
    return (
        all(line(data.get(k), LINE_LIMIT) for k in FIELDS)
        and isinstance(titles, list)
        and len(titles) <= SUBISSUE_LIMIT
        and all(line(t, TITLE_LIMIT) for t in titles)
    )


def proposals(data):
    # The host owns the identity. Never accept a team, issue ID or link from the model.
    titles = {}
    for title in data.get("subissues", []):
        titles.setdefault(" ".join(title.split()).casefold(), title.strip())
    return titles


def render(data, discussion, children=()):
    lines = [HEADING]
    lines.extend(f"**{label}** — {data[key].strip()}" for key, label in FIELDS.items())
    if children:
        lines.append("**Sub-issues**\n\n" + "\n".join(f"- {item}" for item in children))
    if discussion:
        lines.append(f"[Discussion in Linear](<{discussion}>)")
    return "\n\n".join(lines)


def digest(section):
    return hashlib.sha256(section.encode()).hexdigest()


def replace_section(description, previous, section):
    """Return None on lost ownership. Match just the saved section, wherever it moved."""
    markers = list(MARKER.finditer(description))
    if previous is None:
        if markers:
            return None
        return description + ("\n\n" if description else "") + section
    if len(markers) != 1:
        return None
    start = markers[0].start()
    end = start + len(previous["section"])
    if digest(description[start:end]) != previous["digest"] or (
        end < len(description) and description[end] not in "\r\n"
    ):
        return None
    return description[:start] + section + description[end:]
