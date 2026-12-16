#!/usr/bin/env python3
"""Builds facts.db: Claude Code usage per call, turn and chat.

Run: python3 facts.py build [--days 90] [--prs] [--no-snapshot]
Rebuilds the file on each run. _SCHEMA explains the tables and columns. Calls
cover the window. Limit windows use all transcripts. --prs reads my merged PRs
of the repos with usage from GitHub (gh).
"""
import argparse
import bisect
import collections
import datetime
import functools
import json
import os
import re
import sqlite3
import subprocess
import sys

import context
import labels
import limits
import settings
import transcripts

_PRS = os.path.join(settings.DATA, "cache", "prs.json")
# Times are naive ISO text, so SQLite date functions take them as they are.
_SCHEMA = """
CREATE TABLE chats (
    id TEXT PRIMARY KEY,  -- Session ID, or file name of a subagent
    parent TEXT,          -- Session that started this subagent, NULL for a session
    root TEXT,            -- The session itself, or the parent
    kind TEXT,            -- Subagent type like code-reviewer, NULL for a session
    name TEXT,            -- Session title or subagent task
    trigger TEXT,         -- interactive, headless (claude -p, SDK) or scheduled. Same for session and subagents
    forked INTEGER,       -- 1 if the session starts with a copy of another one
    path TEXT             -- Transcript file
);
CREATE TABLE turns (
    id TEXT PRIMARY KEY,  -- uuid of the user message that starts the turn
    chat TEXT,            -- Session
    start TEXT,           -- UTC
    local_start TEXT,
    text TEXT,            -- First 400 characters of the message
    commands TEXT,        -- JSON [[name, how]] of slash names. how: lead (first word) or inline (known names only)
    activities TEXT,      -- JSON {tool label: count}, subagents included
    context INTEGER,      -- Prompt tokens of the first main chat call
    failed INTEGER,       -- Failed tool calls, subagents included
    interrupted INTEGER   -- 1 if the user stopped the turn
);
CREATE TABLE calls (      -- One row per API call. Copies in forked sessions are dropped
    id TEXT PRIMARY KEY,  -- API message ID
    time TEXT,            -- UTC
    local_time TEXT,
    chat TEXT,            -- Session or subagent that made the call
    turn TEXT,            -- Turn of the session, NULL if none matches
    model TEXT,
    repo TEXT,            -- From the working directory
    branch TEXT,
    input INTEGER,
    output INTEGER,
    cache_read INTEGER,
    write_5m INTEGER,     -- Cache write with 5 min lifetime
    write_1h INTEGER,     -- Cache write with 1 h lifetime
    tokens INTEGER,       -- Sum of the five
    weight REAL,          -- List $. A weight across models and token parts, not a bill
    w_input REAL, w_output REAL, w_cache_read REAL, w_write REAL,  -- Parts of weight
    skill TEXT,           -- Active skill, agent type, plugin and MCP server as Claude Code saved them
    agent TEXT,
    plugin TEXT,
    mcp TEXT,
    activities TEXT,      -- JSON list of tool labels
    loaded TEXT,          -- JSON list of skills the call loaded
    idle_min REAL         -- Minutes since the chat's call before, NULL for its first call
);
CREATE TABLE labels (turn TEXT PRIMARY KEY, label TEXT, source TEXT);  -- Kind of work, see labels.py
CREATE TABLE errors (id TEXT PRIMARY KEY, time TEXT, chat TEXT, kind TEXT, text TEXT);  -- Failed API calls
CREATE TABLE compactions (id TEXT PRIMARY KEY, time TEXT, chat TEXT, trigger TEXT, tokens INTEGER);
CREATE TABLE limits (     -- Known states of a limit window
    type TEXT,            -- five_hour or seven_day
    source TEXT,          -- snapshot (/usage) or limit hit (100 %)
    start TEXT,           -- UTC start of the window
    time TEXT,            -- UTC time of the state
    used INTEGER,         -- Percent used, by all devices and apps
    weight REAL,          -- Weight of the local calls in the window up to time
    tokens INTEGER
);
CREATE TABLE context (    -- Start of a fresh chat today, from /context
    part TEXT,            -- category, skill, mcp tool, agent or memory
    name TEXT, source TEXT, tokens INTEGER
);
CREATE TABLE prs (url TEXT PRIMARY KEY, repo TEXT, title TEXT, branch TEXT, created TEXT, merged TEXT);
CREATE TABLE commits (sha TEXT PRIMARY KEY, repo TEXT, time TEXT, title TEXT);  -- Mine, all branches, all machines
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);  -- built, window_start, window_end (UTC), unpriced
CREATE INDEX calls_chat ON calls (chat);
CREATE INDEX calls_turn ON calls (turn);
"""


def _when(stamp):
    return datetime.datetime.fromisoformat(stamp)


def _utc(when):
    return when.astimezone(datetime.UTC).replace(tzinfo=None).isoformat(" ", "milliseconds")


def _local(when):
    return when.astimezone().replace(tzinfo=None).isoformat(" ", "milliseconds")


@functools.cache
def _repo(cwd):
    """Repo name of a working directory: The folder below a code root, else the path below home."""
    cfg, home = settings.config(), os.path.expanduser("~")
    for root in cfg["code_roots"]:
        root = os.path.expanduser(root) + os.sep
        if (cwd or "").startswith(root):
            name = cwd[len(root):].split(os.sep)[0]
            return cfg["repo_names"].get(name, name)
    name = os.path.relpath(cwd, home) if cwd and cwd.startswith(home) else cwd or "unknown"
    name = "home" if name == "." else os.sep.join(name.split(os.sep)[:2])
    return cfg["repo_names"].get(name, name)


def _unique(files, table):
    """{row ID: (file, row)} with one file per row: The one of the session that wrote it."""
    out = {}
    for f in files:
        for key, row in f[table].items():
            owns = row["session"] == (f["parent"] or f["id"])
            if key not in out or owns and not out[key][2]:
                out[key] = f, row, owns
    return {k: (f, row) for k, (f, row, _) in out.items()}


def _subagent(f):
    try:
        with open(f["path"].removesuffix(".jsonl") + ".meta.json") as m:
            return json.load(m)
    except (OSError, ValueError):
        return {}


def _turn_finder(prompts):
    """find(session, prompt ID, time): The turn of a call, by the prompt that started a subagent, else by time."""
    by_chat, by_prompt = collections.defaultdict(list), {}
    for p in sorted(prompts, key=lambda p: p["time"]):
        by_chat[p["session"]].append(p)
        by_prompt.setdefault((p["session"], p["prompt"]), p["id"])
    times = {chat: [_when(p["time"]) for p in ps] for chat, ps in by_chat.items()}

    def find(session, prompt, when):
        if prompt and (turn := by_prompt.get((session, prompt))):
            return turn
        k = bisect.bisect_right(times.get(session, []), when) - 1
        return by_chat[session][k]["id"] if k >= 0 else None
    return find


def _trigger(entry, first_text):
    if first_text.startswith("<scheduled-task"):
        return "scheduled"
    return "headless" if (entry or "").startswith("sdk") else "interactive"


def _merged_prs(repos, fetch):
    """My merged PRs per repo, from the cache. fetch reads them from GitHub first."""
    cache = {}
    if os.path.exists(_PRS):
        with open(_PRS) as f:
            cache = json.load(f)
    for repo, cwd in repos.items() if fetch else ():
        if not cwd or not os.path.isdir(cwd):
            continue
        got = subprocess.run(["gh", "pr", "list", "--author", "@me", "--state", "merged", "--limit", "500", "--json",
                              "url,title,headRefName,createdAt,mergedAt"], cwd=cwd, capture_output=True, text=True)
        if got.returncode == 0:
            cache[repo] = json.loads(got.stdout)
    if fetch:
        os.makedirs(os.path.dirname(_PRS), exist_ok=True)
        with open(_PRS, "w") as f:
            json.dump(cache, f)
    return [{"url": p["url"], "repo": repo, "title": p["title"], "branch": p["headRefName"],
             "created": _utc(_when(p["createdAt"])), "merged": _utc(_when(p["mergedAt"]))}
            for repo, prs in cache.items() for p in prs]


def _commits(repos, since):
    """My commits since a UTC time on all branches. A rebased copy has the same title and author time, and counts once."""
    rows = {}
    for repo, cwd in repos.items():
        def git(where, *args):
            return subprocess.run(["git", "-C", where, *args], capture_output=True, text=True).stdout.strip()
        log = git(cwd, "log", "--branches", "--remotes", f"--since={since}Z",
                  f"--author={git(cwd, 'config', 'user.email')}", "--no-merges", "--format=%H%x09%aI%x09%s")
        for sha, when, title in (line.split("\t", 2) for line in log.splitlines()):
            if _utc(_when(when)) >= since:
                rows.setdefault((when, title), {"sha": sha, "repo": repo, "time": _utc(_when(when)), "title": title})
    return list(rows.values())


def _insert(db, table, rows):
    for r in rows:
        values = [json.dumps(v) if isinstance(v, (dict, list)) else v for v in r.values()]
        db.execute(f"INSERT INTO {table} ({', '.join(r)}) VALUES ({', '.join('?' * len(r))})", values)


def _calls(files, find):
    """Rows of all unique calls, and the model names without a price."""
    rows, unpriced = [], collections.Counter()
    for cid, (f, c) in _unique(files, "calls").items():
        when, t = _when(c["time"]), c["tokens"]
        parts = settings.weight_parts(c["model"], t)
        if parts is None:
            unpriced[c["model"]] += 1
            parts = (0,) * 5
        rows.append({
            "id": cid, "time": _utc(when), "local_time": _local(when), "chat": f["id"] if f["parent"] else c["session"],
            "turn": find(c["session"], f["parent"] and f["first_prompt"], when), "model": settings.model_name(c["model"]),
            "repo": _repo(c["cwd"]), "branch": c["branch"], "input": t[0], "output": t[1], "cache_read": t[2],
            "write_5m": t[3], "write_1h": t[4], "tokens": sum(t), "weight": sum(parts), "w_input": parts[0],
            "w_output": parts[1], "w_cache_read": parts[2], "w_write": parts[3] + parts[4], "skill": c["skill"],
            "agent": c["agent"], "plugin": c["plugin"], "mcp": c["mcp"],
            "activities": [label for label, _ in c["tools"].values()],
            "loaded": sorted({s for _, loaded in c["tools"].values() for s in loaded}),
        })
    rows.sort(key=lambda r: r["time"])
    last = {}
    for r in rows:
        when = datetime.datetime.fromisoformat(r["time"])
        r["idle_min"] = (when - last[r["chat"]]).total_seconds() / 60 if r["chat"] in last else None
        last[r["chat"]] = when
    return rows, unpriced


def build(days, fetch_prs, snapshot):
    if snapshot:
        for command, save in (("/usage", limits.snapshot), ("/context", context.snapshot)):
            try:
                save()
            except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
                print(f"No {command} snapshot: {e!r}", file=sys.stderr)
    files = transcripts.scan()
    end = datetime.datetime.now(datetime.UTC)
    start = datetime.datetime.combine(
        datetime.date.today() - datetime.timedelta(days=days), datetime.time()).astimezone(datetime.UTC)
    lo, hi = _utc(start), _utc(end)
    prompts = [row for _, row in _unique([f for f in files if not f["parent"]], "prompts").values()]
    find = _turn_finder(prompts)
    everything, unpriced = _calls(files, find)
    calls = [c for c in everything if lo <= c["time"] < hi]

    by_id, entry, cwd = {f["id"]: f for f in files}, {}, {}
    for f in files:
        for c in f["calls"].values():
            entry.setdefault(c["session"], c["entry"])
            if c["cwd"] and os.path.isdir(c["cwd"]):
                cwd.setdefault(_repo(c["cwd"]), c["cwd"])
    first = {}
    for p in sorted(prompts, key=lambda p: p["time"]):
        first.setdefault(p["session"], p["text"])
    chats, agent_of = [], {c["chat"]: c["agent"] for c in calls if c["agent"]}
    for cid in sorted({c["chat"] for c in calls} | {by_id[c["chat"]]["parent"] for c in calls
                                                   if c["chat"] in by_id and by_id[c["chat"]]["parent"]}):
        f = by_id.get(cid) or {"parent": None, "path": None, "title": None}
        root, meta = f["parent"] or cid, _subagent(f) if f["parent"] else {}
        chats.append({
            "id": cid, "parent": f["parent"], "root": root,
            "kind": (meta.get("agentType") or agent_of.get(cid) or "unknown") if f["parent"] else None,
            "name": meta.get("description") if f["parent"] else f["title"] or first.get(cid, "")[:60],
            "trigger": _trigger(entry.get(root), first.get(root, "")),
            "forked": int(any(c["session"] != root for c in f.get("calls", {}).values())), "path": f["path"]})

    failed, stopped = collections.Counter(), set()
    for f, row in _unique(files, "failed").values():
        failed[find(row["session"], f["parent"] and f["first_prompt"], _when(row["time"]))] += 1
    for f, row in _unique([f for f in files if not f["parent"]], "interrupted").values():
        stopped.add(find(row["session"], None, _when(row["time"])))
    acts, prompt_size = collections.defaultdict(collections.Counter), {}
    for c in calls:
        acts[c["turn"]].update(c["activities"])
        if c["chat"] not in by_id or not by_id[c["chat"]]["parent"]:
            prompt_size.setdefault(c["turn"], c["tokens"] - c["output"])
    known = labels.known_names({c["skill"] for c in everything if c["skill"]})
    turns = [{
        "id": p["id"], "chat": p["session"], "start": _utc(_when(p["time"])), "local_start": _local(_when(p["time"])),
        "text": p["text"], "commands": labels.invocations(p["text"], p["typed_command"], known),
        "activities": acts.get(p["id"], {}), "context": prompt_size.get(p["id"]), "failed": failed[p["id"]],
        "interrupted": int(p["id"] in stopped),
    } for p in prompts if p["id"] in acts or lo <= _utc(_when(p["time"])) < hi]

    errors = [(k, f, e) for k, (f, e) in _unique(files, "errors").items()]
    windows = []
    for kind, source, since, when, used in limits.observations([e for _, _, e in errors]):
        inside = [c for c in everything if _utc(since) <= c["time"] <= _utc(when)]
        windows.append({"type": kind, "source": source, "start": _utc(since), "time": _utc(when), "used": used,
                        "weight": sum(c["weight"] for c in inside), "tokens": sum(c["tokens"] for c in inside)})

    path = settings.DB + ".tmp"
    os.makedirs(settings.DATA, exist_ok=True)
    if os.path.exists(path):
        os.remove(path)
    db = sqlite3.connect(path)
    db.executescript(_SCHEMA)
    _insert(db, "chats", chats)
    _insert(db, "turns", turns)
    _insert(db, "calls", calls)
    _insert(db, "errors", [{
        "id": k, "time": _utc(_when(e["time"])), "chat": f["id"] if f["parent"] else e["session"],
        "kind": "limit" if re.search(r"hit your .*limit", e["text"]) else "api", "text": e["text"],
    } for k, f, e in errors if lo <= _utc(_when(e["time"])) < hi])
    _insert(db, "compactions", [{
        "id": k, "time": _utc(_when(c["time"])), "chat": f["id"] if f["parent"] else c["session"],
        "trigger": c["trigger"], "tokens": c["tokens"],
    } for k, (f, c) in _unique(files, "compactions").items() if lo <= _utc(_when(c["time"])) < hi])
    _insert(db, "limits", windows)
    _insert(db, "context", context.rows())
    used = {c["repo"] for c in calls}
    folders = {r: d for r, d in cwd.items() if r in used}
    _insert(db, "commits", _commits(folders, lo))
    _insert(db, "prs", _merged_prs(folders, fetch_prs))
    labels.insert(db)
    _insert(db, "meta", [{"key": k, "value": v} for k, v in (
        ("built", hi), ("unpriced", json.dumps(unpriced)), ("window_end", hi), ("window_start", lo))])
    db.commit()
    db.close()
    os.replace(path, settings.DB)
    loose = sum(c["tokens"] for c in calls if not c["turn"])
    print(f"{settings.DB}: {lo[:16]} to {hi[:16]} UTC, {len(chats)} chats, {len(turns)} turns, {len(calls)} calls, "
          f"{sum(c['tokens'] for c in calls) / 1e6:,.1f}M tokens ({loose / 1e6:,.1f}M in no turn)")
    if unpriced:
        print(f"No price, weight 0: {dict(unpriced)}. Add them to PRICES in settings.py.")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="Rebuild facts.db.")
    b.add_argument("--days", type=int, default=90, help="Last N days, from local midnight. Default: 90.")
    b.add_argument("--no-snapshot", action="store_true", help="Skip the /usage and /context calls.")
    b.add_argument("--prs", action="store_true", help="Refresh my merged PRs from GitHub.")
    args = p.parse_args()
    build(args.days, args.prs, not args.no_snapshot)


if __name__ == "__main__":
    main()
