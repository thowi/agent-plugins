#!/usr/bin/env python3
"""Usage limits: Saves what `claude -p "/usage"` prints, and gives the past windows.

Run: python3 limits.py
Appends one line to usage.jsonl in the data folder. The call reports 0 tokens.
"""
import datetime
import json
import os
import re
import subprocess
import tempfile

import settings

LOG = os.path.join(settings.DATA, "usage.jsonl")
LENGTH = {"five_hour": datetime.timedelta(hours=5), "seven_day": datetime.timedelta(days=7)}
_LINES = (
    ("five_hour", re.compile(r"Current session: (\d+)% used.*?resets (.+?) \(")),
    ("seven_day", re.compile(r"Current week \(all models\): (\d+)% used.*?resets (.+?) \(")),
)


def _reset(text, length, now):
    """UTC time of a local reset like "Dec 17 at 2:10am" or "2:10am"."""
    m = re.fullmatch(r"(?:(\w{3}) (\d+) at )?(\d+)(?::(\d\d))?(am|pm)", text.strip())
    if not m:
        return None
    month, day, hour, minute, half = m.groups()
    local = now.astimezone()
    at = local.replace(hour=int(hour) % 12 + 12 * (half == "pm"), minute=int(minute or 0), second=0, microsecond=0)
    if month:
        at = at.replace(month=datetime.datetime.strptime(month, "%b").month, day=int(day))
    elif at < local:
        at += datetime.timedelta(days=1)
    if at < local - length:
        at = at.replace(year=at.year + 1)
    return at.astimezone(datetime.UTC)


def snapshot():
    """Saves and returns {"time", "text", "windows": {type: {"used", "resets"}}}."""
    out = subprocess.run(["claude", "-p", "/usage", "--no-session-persistence", "--output-format", "json"],
                         capture_output=True, text=True, timeout=120, cwd=tempfile.gettempdir(), check=True,
                         stdin=subprocess.DEVNULL)
    text, now = json.loads(out.stdout)["result"], datetime.datetime.now(datetime.UTC)
    windows = {}
    for kind, p in _LINES:
        m = p.search(text)
        resets = m and _reset(m.group(2), LENGTH[kind], now)
        if resets:
            windows[kind] = {"resets": resets.isoformat(), "used": int(m.group(1))}
    row = {"text": text, "time": now.isoformat(), "windows": windows}
    os.makedirs(settings.DATA, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(json.dumps(row) + "\n")
    return row


def observations(errors):
    """[(type, source, window start, time, used %)] of saved snapshots and of limit hits in transcript errors."""
    rows = []
    if os.path.exists(LOG):
        with open(LOG) as f:
            for line in f:
                row = json.loads(line)
                for kind, w in row["windows"].items():
                    start = datetime.datetime.fromisoformat(w["resets"]) - LENGTH[kind]
                    rows.append((kind, "snapshot", start, datetime.datetime.fromisoformat(row["time"]), w["used"]))
    hits = {}
    for e in errors:
        limit = e["limit"] or {}
        if limit.get("status") == "rejected" and limit.get("rateLimitType") in LENGTH and limit.get("resetsAt"):
            key, when = (limit["rateLimitType"], limit["resetsAt"]), datetime.datetime.fromisoformat(e["time"])
            hits[key] = min(hits.get(key, when), when)
    for (kind, resets), when in hits.items():
        start = datetime.datetime.fromtimestamp(resets, datetime.UTC) - LENGTH[kind]
        rows.append((kind, "limit hit", start, when, 100))
    return rows


if __name__ == "__main__":
    print(snapshot()["text"])
