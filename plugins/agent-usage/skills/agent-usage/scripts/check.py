#!/usr/bin/env python3
"""Compares facts.db with two other sources: ccusage (tokens per day) and the last /usage snapshot (requests).

Run: python3 check.py
Today never matches exactly while a session runs.
"""
import datetime
import json
import os
import re
import sqlite3
import subprocess

import limits
import settings

_CCUSAGE = "ccusage@20.1.3"


def main():
    db = sqlite3.connect(settings.DB)
    meta = dict(db.execute("SELECT key, value FROM meta"))
    start = datetime.datetime.fromisoformat(meta["window_start"] + "+00:00").astimezone().strftime("%Y%m%d")
    out = subprocess.run(["npx", "-y", _CCUSAGE, "claude", "daily", "--json", "--offline", "--since", start],
                         capture_output=True, text=True, check=True)
    other = {r["date"]: r["totalTokens"] for r in json.loads(out.stdout)["daily"]}
    mine = dict(db.execute("SELECT date(local_time), sum(tokens) FROM calls GROUP BY 1"))
    days = sorted(set(other) | set(mine))
    off = [day for day in days if other.get(day) != mine.get(day)]
    print(f"ccusage: {len(days) - len(off)} of {len(days)} days equal")
    for day in off:
        print(f"  {day}: ccusage {other.get(day)}, facts.db {mine.get(day)}")

    if not os.path.exists(limits.LOG):
        return
    with open(limits.LOG) as f:
        last = json.loads(f.readlines()[-1])
    end = datetime.datetime.fromisoformat(last["time"])
    for name, count in re.findall(r"Last (24h|7d) · ([\d,]+) requests", last["text"]):
        since = end - datetime.timedelta(days=1 if name == "24h" else 7)
        n, = db.execute("SELECT count(*) FROM calls WHERE time >= ? AND time <= ?", tuple(
            t.replace(tzinfo=None).isoformat(" ", "milliseconds") for t in (since, end))).fetchone()
        print(f"/usage {name}: {count} requests, facts.db {n}")


if __name__ == "__main__":
    main()
