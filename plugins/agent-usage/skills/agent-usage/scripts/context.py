"""What the start of a fresh chat holds, from Claude Code's own /context command.

Runs in the temp folder, so it covers user-level skills, tools and rules, and
no project ones. Token counts are estimates of Claude Code.
"""
import json
import os
import re
import subprocess
import tempfile

import settings

_FILE = os.path.join(settings.DATA, "context.json")
_UNITS = {"": 1, "k": 1e3, "m": 1e6}


def _tokens(text):
    m = re.search(r"([\d.,]+)\s*([km]?)", text.lower())
    return int(float(m.group(1).replace(",", "")) * _UNITS[m.group(2)]) if m else 0


def snapshot():
    """Saves the text of /context."""
    out = subprocess.run(["claude", "-p", "/context", "--no-session-persistence", "--output-format", "json"],
                         capture_output=True, text=True, timeout=120, cwd=tempfile.gettempdir(), check=True,
                         stdin=subprocess.DEVNULL)
    os.makedirs(settings.DATA, exist_ok=True)
    with open(_FILE, "w") as f:
        json.dump({"text": json.loads(out.stdout)["result"]}, f)


def rows():
    """[{"part", "name", "source", "tokens"}] of the saved text. part: category, skill, mcp tool, agent or memory."""
    if not os.path.exists(_FILE):
        return []
    with open(_FILE) as f:
        text = json.load(f)["text"]
    parts = {"Estimated usage by category": "category", "MCP Tools": "mcp tool", "Custom Agents": "agent",
             "Memory Files": "memory", "Skills": "skill"}
    out = []
    for block in text.split("### ")[1:]:
        title, _, body = block.partition("\n")
        if not (part := parts.get(title.strip())):
            continue
        lines = [[c.strip() for c in line.strip("| ").split("|")] for line in body.splitlines() if line.startswith("|")]
        for cells in lines[2:]:
            if part == "category":
                name, source, size = cells[0], None, cells[1]
            elif part == "memory":
                source, name, size = cells
            else:
                name, source, size = cells
            out.append({"part": part, "name": name, "source": source, "tokens": _tokens(size)})
    return out
