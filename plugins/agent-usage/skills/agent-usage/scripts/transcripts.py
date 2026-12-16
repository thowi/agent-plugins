"""Reads Claude Code transcripts (JSONL), one compact dict per file.

A forked or resumed session copies earlier lines into its own file. A copy
keeps the sessionId of the session that wrote it, so every row here carries
its session, and facts.py drops the copies. Call scan() for all files.
"""
import glob
import json
import multiprocessing
import os
import re

import settings

_CACHE = os.path.join(settings.DATA, "cache", "files")
# Bump when _read returns other data.
_VERSION = 3
_WORKERS = 4
_COMMAND = re.compile(r"<command-name>/?(.*?)</command-name>(?:.*?<command-args>(.*?)</command-args>)?", re.S)
_SKILL_FILE = re.compile(r"/([\w.-]+)/SKILL\.md")
_IDE_NOTE = re.compile(r"^(<(ide_\w+|system-reminder)>.*?</\2>\s*)+", re.S)
_NOT_A_PROMPT = ("<bash-", "<local-command", "<task-notification", "<system-reminder", "[Request interrupted", "Caveat: ")
# First match wins: A compound command gets the label of its most specific part.
_SHELL = (
    ("ci-logs", re.compile(r"\bgh (run|pr checks|api\b.*\b(logs|jobs|check-runs))")),
    ("tests", re.compile(r"\b(pytest|jest|vitest|playwright test|(yarn|npm|pnpm)( run)? test|(cargo|go|swift) test)")),
    ("lint/types", re.compile(r"\b(tsc|eslint|ruff|mypy|pyright|prettier|biome|(yarn|npm|pnpm)( run)? (lint|type))")),
    ("build/install", re.compile(
        r"\b((yarn|npm|pnpm)( run)? (build|install|ci)|pip3? install|uv (sync|pip)|brew install|xcodebuild)\b")),
    ("servers", re.compile(r"localhost|127\.0\.0\.1|\b((yarn|npm|pnpm)( run)? (dev|start)|lsof -i|uvicorn)\b")),
    ("browser", re.compile(r"\bagent-browser\b|chrome", re.I)),
    ("git/gh", re.compile(r"(^|[\s;&|(])(git|gh|stax)\s")),
    ("explore", re.compile(r"(^|&&|;)\s*(rg|grep|ls|cat|find|head|tail|wc|stat|tree|jq|sed -n)\s")),
)
_TOOLS = {
    "Agent": "subagent", "AskUserQuestion": "todo/plan", "Edit": "edit", "EnterPlanMode": "todo/plan",
    "ExitPlanMode": "todo/plan", "Glob": "explore", "Grep": "explore", "LS": "explore", "MultiEdit": "edit",
    "NotebookEdit": "edit", "Read": "explore", "Task": "subagent", "TodoWrite": "todo/plan", "WebFetch": "web",
    "WebSearch": "web", "Write": "edit",
}


def _text(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def _tool_label(block):
    name, args = block.get("name") or "", block.get("input") or {}
    if name == "Bash":
        command = args.get("command") or ""
        return next((label for label, p in _SHELL if p.search(command)), "shell-other")
    if name.startswith("mcp__"):
        server = name.split("__")[1].lower()
        return "browser" if re.search("browser|chrome|playwright|preview", server) else "mcp:" + server
    return _TOOLS.get(name, name)


def _call(d, calls):
    """Adds one assistant line: A call spans a line per content block, and the line with most output is final."""
    m, u = d["message"], d["message"]["usage"]
    written = u.get("cache_creation") or {}
    hour = written.get("ephemeral_1h_input_tokens", 0)
    tokens = (u.get("input_tokens", 0), u.get("output_tokens", 0), u.get("cache_read_input_tokens", 0),
              u.get("cache_creation_input_tokens", 0) - hour, hour)
    c = calls.setdefault(m["id"], {
        "agent": d.get("attributionAgent"), "branch": d.get("gitBranch"), "cwd": d.get("cwd"),
        "entry": d.get("entrypoint"), "mcp": d.get("attributionMcpServer"), "model": m.get("model"),
        "plugin": d.get("attributionPlugin"), "session": d.get("sessionId"), "skill": d.get("attributionSkill"),
        "time": d["timestamp"], "tokens": tokens, "tools": {},
    })
    if tokens[1] > c["tokens"][1]:
        c["tokens"] = tokens
    for b in m.get("content") or []:
        if b.get("type") == "tool_use":
            args = b.get("input") or {}
            loaded = {args["skill"]} if b.get("name") == "Skill" and args.get("skill") else set()
            loaded |= set(_SKILL_FILE.findall(json.dumps(args))) if "SKILL.md" in str(args) else set()
            c["tools"][b["id"]] = (_tool_label(b), sorted(loaded))


def _prompt(d):
    """Row of a user line that gives the agent work, from a person, a schedule, a script or another session, or None."""
    if d.get("isMeta") or d.get("isCompactSummary") or d.get("isVisibleInTranscriptOnly"):
        return None
    origin = d.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human", "peer"):
        return None
    text = _text((d.get("message") or {}).get("content")).strip()
    text = _IDE_NOTE.sub("", text)
    if not text or text.startswith(_NOT_A_PROMPT):
        return None
    m = _COMMAND.search(text)
    if m:
        text = f"/{m.group(1)} {m.group(2) or ''}".strip()
    return {"id": d["uuid"], "prompt": d.get("promptId"), "session": d.get("sessionId"), "text": text[:400],
            "time": d["timestamp"], "typed_command": m.group(1) if m else None}


def _read(path):
    calls, prompts, errors, compactions, failed, interrupted, titles, first_prompt = {}, {}, {}, {}, {}, {}, {}, None
    with open(path) as f:
        for line in f:
            if '"type":"assistant"' in line and '"usage"' in line:
                d = json.loads(line)
                if d.get("type") != "assistant":
                    continue
                if d.get("isApiErrorMessage"):
                    errors[d["uuid"]] = {"limit": d.get("quotaLimits"), "session": d.get("sessionId"),
                                         "text": _text(d["message"].get("content"))[:200], "time": d["timestamp"]}
                elif d["message"].get("model") != "<synthetic>":
                    _call(d, calls)
            elif '"type":"user"' in line:
                if '"tool_use_id"' in line and '"is_error":true' not in line:
                    continue
                d = json.loads(line)
                if d.get("type") != "user":
                    continue
                first_prompt = first_prompt or d.get("promptId")
                content = (d.get("message") or {}).get("content")
                for b in content if isinstance(content, list) else []:
                    if b.get("type") == "tool_result" and b.get("is_error"):
                        failed[b["tool_use_id"]] = {"session": d.get("sessionId"), "time": d["timestamp"]}
                if _text(content).startswith("[Request interrupted"):
                    interrupted[d["uuid"]] = {"session": d.get("sessionId"), "time": d["timestamp"]}
                if row := _prompt(d):
                    prompts[row["id"]] = row
            elif '"compact_boundary"' in line:
                d = json.loads(line)
                if d.get("subtype") == "compact_boundary":
                    meta = d.get("compactMetadata") or {}
                    compactions[d["uuid"]] = {"session": d.get("sessionId"), "time": d["timestamp"],
                                              "tokens": meta.get("preTokens"), "trigger": meta.get("trigger")}
            elif '"customTitle"' in line or '"aiTitle"' in line:
                d = json.loads(line)
                titles.update({k: d[k] for k in ("customTitle", "aiTitle") if k in d})
    return {"calls": calls, "compactions": compactions, "errors": errors, "failed": failed,
            "first_prompt": first_prompt, "interrupted": interrupted, "path": path, "prompts": prompts,
            # The last name that a person gave wins over a generated one.
            "title": titles.get("customTitle") or titles.get("aiTitle")}


def _cached(path):
    st = os.stat(path)
    key = [_VERSION, st.st_mtime, st.st_size]
    cache = os.path.join(_CACHE, re.sub(r"[^\w.-]", "-", os.path.relpath(path, settings.CLAUDE)) + ".json")
    if os.path.exists(cache):
        with open(cache) as f:
            got = json.load(f)
        if got["key"] == key:
            return got["data"]
    data = _read(path)
    os.makedirs(_CACHE, exist_ok=True)
    with open(cache + ".tmp", "w") as f:
        json.dump({"data": data, "key": key}, f)
    os.replace(cache + ".tmp", cache)
    # Same types as from the cache.
    return json.loads(json.dumps(data))


def scan():
    """Rows of all transcripts, subagents included. parent is the session of a subagent file, else None."""
    paths = sorted(glob.glob(os.path.join(glob.escape(settings.CLAUDE), "projects/*/*.jsonl")) + glob.glob(
        os.path.join(glob.escape(settings.CLAUDE), "projects/*/*/subagents/**/*.jsonl"), recursive=True))
    paths = [p for p in paths if os.path.basename(p) != "journal.jsonl"]
    with multiprocessing.Pool(_WORKERS) as pool:
        files = pool.map(_cached, paths, chunksize=1)
    for f in files:
        parts = f["path"].split(os.sep)
        f["id"] = parts[-1].removesuffix(".jsonl")
        f["parent"] = parts[parts.index("subagents") - 1] if "subagents" in parts else None
    return files
