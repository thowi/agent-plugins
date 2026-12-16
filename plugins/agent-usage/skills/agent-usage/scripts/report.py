#!/usr/bin/env python3
"""Usage report from facts.db, one function per section.

Run: python3 report.py [--since TIME] [--until TIME] [--out DIR]
Writes report.md and report.json, by default into runs/<today> in the data
folder, and puts findings.md of that folder on top. Times are UTC.

Terms: The weight of a call is its list price. A share is a share of the
weight. "5h win" is the weight over the estimated weight of one full 5-hour
limit window (_window_weights).
"""
import argparse
import collections
import datetime
import json
import os
import re
import sqlite3
import statistics

import settings

_DAYS = (7, 30, 90)
_TOP = 10
_BAR = 20
_STALE_HOURS = 24
# Below this, the rounding of the used percent moves the estimate too much.
_MIN_USED = 10
_IDLE = ((5, "<5 min"), (60, "5-60 min"), (float("inf"), "60+ min"))
_CONTEXT = ((50e3, "<50k"), (100e3, "50-100k"), (150e3, "100-150k"), (200e3, "150-200k"), (float("inf"), "200k+"))
# A call that writes more than this share of its prompt lost the cache.
_REWRITE = 0.5
_CHEAPER = "claude-sonnet-5-5"
# Work that often runs well on a smaller model. An assumption, not a measurement.
_SIMPLE_LABELS = ("other", "ship", "verify")
_RETRY = re.compile(r"\b(try (it |that )?again|still (not|broken|fail|the same|getting|seeing|doesn|didn|isn)"
                    r"|(doesn|didn)['’]?t work|not working|revert (it|that|this)|undo)", re.I)
# Commands of Claude Code itself: The work after them belongs to the next message.
_BUILT_IN = {"autocompact", "clear", "compact", "model"}
# First word: Checked (a second source agrees), Estimate (a model or assumption), Lead (look before you act).
_CONFIDENCE = {
    "0 Trends": "Checked 2026-12-16: Same parts as in the sections below. Other work in a period also moves a metric, so "
                "a change after a date does not prove the cause.",
    "1 Totals": "Checked 2026-12-16: Tokens equal an independent count on each full day, list $ per model too. The size of a full "
                "window is an Estimate: Use on other devices and on claude.ai counts in the limit but not here.",
    "2 Token parts": "Checked 2026-12-16: All four token counts equal an independent count.",
    "3 Cold cache": "Checked 2026-12-16: One chat counted by hand gives the same rewrites. The reason is an Estimate "
                    "from the time gap.",
    "4 Context size": "Checked 2026-12-16: The size that Claude Code logs at a compaction is within 1% of the last call "
                      "before it.",
    "5 Commands and skills": "Checked 2026-12-16: Same number of requests as /usage for 24 h and 7 d, and skill shares "
                             "within 3 points. \"Whole turn\" is an upper bound.",
    "6 Work labels": "Estimate: 24 labels read on 2026-12-16, 2 looked wrong.",
    "7 Subagents": "Checked 2026-12-16: One run counted by hand is equal. The shares differ from /usage by up to 8 "
                   "points, as /usage does not say how it weighs tokens.",
    "8 Model fit": "Estimate: The prices are checked, the same number of tokens on a smaller model is an assumption.",
    "9 Automations": "Checked 2026-12-16: A text search for SDK sessions finds the same chats.",
    "10 Time of day": "Checked 2026-12-16: Tokens per local day equal an independent count.",
    "11 Outcome": "Lead: Commits include the ones from other machines, and commits differ in size.",
    "12 Waste": "Lead: A turn with a mark can still be good work.",
    "13 Context cost": "Estimate: Token counts come from /context. The list $ assumes today's setup for all calls.",
}


class _Data:
    """Calls of the window with their chat and turn, and the trend windows."""

    def __init__(self, db, since, until):
        db.row_factory = sqlite3.Row
        self.db, self.since, self.until = db, since, until
        self.calls = [dict(r) for r in db.execute(
            "SELECT k.*, c.kind, c.root, c.parent, c.forked, r.name AS title, r.trigger, t.text, t.commands, t.context,"
            " t.failed, t.interrupted, coalesce(l.label, 'unlabeled') AS label FROM calls k"
            " JOIN chats c ON c.id = k.chat JOIN chats r ON r.id = c.root LEFT JOIN turns t ON t.id = k.turn"
            " LEFT JOIN labels l ON l.turn = k.turn WHERE k.time >= ? AND k.time < ? ORDER BY k.time", (since, until))]
        self.weight = sum(c["weight"] for c in self.calls) or 1
        end = datetime.datetime.fromisoformat(until)
        self.marks = {n: (end - datetime.timedelta(days=n)).isoformat(" ") for n in _DAYS}
        self.recent = {n: sum(c["weight"] for c in self.calls if c["time"] >= self.marks[n]) or 1 for n in _DAYS[:2]}
        self.windows = _window_weights(db)

    def rows(self, table, time="time"):
        return [dict(r) for r in self.db.execute(
            f"SELECT * FROM {table} WHERE {time} >= ? AND {time} < ? ORDER BY {time}", (self.since, self.until))]

    def win(self, weight):
        full = self.windows["five_hour"]["full"]
        return round(weight / full, 2) if full else None

    def group(self, key, calls=None, trend=True, limit=_TOP, weight=lambda c: c["weight"], order=None):
        """Table rows per key(call), most weight first. key may return a list, then rows overlap."""
        by = collections.defaultdict(list)
        for c in self.calls if calls is None else calls:
            keys = key(c)
            for k in keys if isinstance(keys, (list, set)) else [keys]:
                by[k].append(c)
        rows = []
        for k, cs in by.items():
            w = sum(map(weight, cs))
            row = {"key": k, "calls": len(cs), "M tokens": round(sum(c["tokens"] for c in cs) / 1e6, 1),
                   "list $": round(w, 1), "$ share": _pct(w / self.weight), "_w": w}
            for n in sorted(self.recent, reverse=True) if trend else ():
                row[f"$ share {n} d"] = _pct(sum(weight(c) for c in cs if c["time"] >= self.marks[n]) / self.recent[n])
            row["5h win"] = self.win(w)
            rows.append(row)
        if order:
            return sorted(rows, key=lambda r: order.index(r["key"]))
        return sorted(rows, key=lambda r: -r["_w"])[:limit]


def _pct(x):
    return f"{100 * x:.1f}%"


def _bucket(x, buckets):
    return next(name for limit, name in buckets if x < limit)


def _names(buckets):
    return [name for _, name in buckets]


def _prompt_tokens(c):
    return c["tokens"] - c["output"]


def _window_weights(db):
    """{type: {"full", "low", "n"}}: Estimated weight of a full limit window.

    The limit also counts use that this machine does not see, so each known
    state gives a lower bound, and the highest one is the best estimate.
    """
    out = {}
    for kind in ("five_hour", "seven_day"):
        found = [r["weight"] * 100 / r["used"] for r in db.execute(
            "SELECT weight, used FROM limits WHERE type = ? AND used >= ? AND weight > 0"
            " AND start >= (SELECT value FROM meta WHERE key = 'window_start')", (kind, _MIN_USED))]
        out[kind] = {"full": max(found, default=None), "low": min(found, default=None), "n": len(found)}
    return out


def _metrics(d):
    """[(name, unit, better, value(calls, rewrites, days))]. better: -1 if lower is better, 0 if neither."""
    def share(pick, weight=lambda c: c["weight"]):
        return lambda cs, lost, days: 100 * sum(weight(c) for c in cs if pick(c)) / (sum(c["weight"] for c in cs) or 1)

    def rewritten(why):
        return lambda cs, lost, days: 100 * sum(c["w_write"] for c in lost if c["why"] == why) / (
            sum(c["weight"] for c in cs) or 1)

    def prompt(of, pick):
        return lambda cs, lost, days: of(sizes) / 1e3 if (sizes := [_prompt_tokens(c) for c in cs if pick(c)]) else None

    def per_turn(cs, lost, days):
        by = collections.Counter()
        for c in cs:
            by[c["turn"]] += c["weight"]
        return statistics.median(by.values()) if by else None

    def over_100k(c):
        return c["w_cache_read"] * (1 - 100e3 / c["cache_read"])
    return [
        ("List $ per week", "$", 0, lambda cs, lost, days: 7 * sum(c["weight"] for c in cs) / days),
        ("List $ per turn, median", "$", -1, per_turn),
        ("Prompt of a main chat call, mean", "k", -1, prompt(statistics.mean, lambda c: not c["parent"])),
        ("First prompt of a fresh chat, median", "k", -1, prompt(statistics.median, _starts_chat)),
        ("Cache reads above 100k", "%", -1, share(lambda c: not c["parent"] and c["cache_read"] > 100e3, over_100k)),
        ("Rewrites after 60+ min idle", "%", -1, rewritten("idle 60+ min")),
        ("Rewrites after compaction", "%", -1, rewritten("after compaction")),
        ("Subagents", "%", 0, share(lambda c: c["parent"])),
        ("Sonnet and Haiku", "%", 0, share(lambda c: re.search("sonnet|haiku", c["model"]))),
    ]


def _value(x, unit):
    if x is None:
        return "-"
    return {"$": f"${x:,.2f}" if x < 10 else f"${x:,.0f}", "%": f"{x:.1f}%", "k": f"{x:.0f}k"}[unit]


def _verdict(now, before, better):
    if not before or now is None:
        return "-"
    change = now / before - 1
    word = "" if not better or abs(change) < 0.1 else "better, " if change * better > 0 else "worse, "
    return f"{word}{100 * change:+.0f}%"


def trends(d):
    lost, end = _rewrites(d), datetime.datetime.fromisoformat(d.until)

    def measure(value, since, until):
        since = max(since, d.since)
        inside = [[c for c in cs if since <= c["time"] < until] for cs in (d.calls, lost)]
        days = (datetime.datetime.fromisoformat(until) - datetime.datetime.fromisoformat(since)).total_seconds() / 86400
        return value(*inside, days) if inside[0] else None
    metrics, rows, changes = _metrics(d), [], []
    for name, unit, better, value in metrics:
        row = {"key": name}
        for n in reversed(_DAYS):
            row[f"last {n} d"] = _value(measure(value, d.marks[n], d.until), unit)
        month = d.marks[30]
        row["last 30 d vs before"] = _verdict(measure(value, month, d.until), measure(value, d.since, month), better)
        rows.append(row)
    known = {m[0]: m for m in metrics}
    for change in sorted(settings.config()["changes"], key=lambda c: c["date"]):
        name, unit, better, value = known[change["metric"]]
        at = datetime.datetime.fromisoformat(change["date"])
        if not d.since < str(at) < d.until:
            continue
        before = measure(value, (at - datetime.timedelta(days=30)).isoformat(" "), at.isoformat(" "))
        after = measure(value, at.isoformat(" "), min(end, at + datetime.timedelta(days=30)).isoformat(" "))
        changes.append({"key": f"{change['date']}: {change['name']}", "metric": name, "30 d before": _value(before, unit),
                        "up to 30 d after": _value(after, unit), "result": _verdict(after, before, better)})
    return ["% is the share of the period's list $. \"Before\" is the rest of the report's time."], [
        ("Metric", rows), ("Change of the setup", changes)]


def totals(d):
    days = len({c["local_time"][:10] for c in d.calls})
    w5, w7 = d.windows["five_hour"], d.windows["seven_day"]
    text = [f"{len(d.calls):,} calls in {len({c['root'] for c in d.calls})} chats on {days} days, "
            f"{sum(c['tokens'] for c in d.calls) / 1e6:,.0f}M tokens, list ${d.weight:,.0f}."]
    for name, w in (("5-hour window", w5), ("week", w7)):
        if w["full"]:
            text.append(f"- A full {name} is about list ${w['full']:.0f} (highest of {w['n']} known states, "
                        f"lowest ${w['low']:.0f}).")
        else:
            text.append(f"- A full {name}: Unknown, no state with {_MIN_USED}% or more used.")
    tooling = set(settings.config()["tooling_repos"])
    tables = [("Week (Monday, local)", d.group(
        lambda c: (day := datetime.date.fromisoformat(c["local_time"][:10])) - datetime.timedelta(days=day.weekday()),
        trend=False, limit=None))]
    tables[0][1].sort(key=lambda r: r["key"])
    for r in tables[0][1]:
        r["of weekly limit"] = _pct(r["_w"] / w7["full"]) if w7["full"] else "-"
    tables += [("Repo", d.group(lambda c: c["repo"])), ("Model", d.group(lambda c: c["model"]))]
    if tooling:
        tables.append(("Goal", d.group(lambda c: "agent tooling" if c["repo"] in tooling else "projects")))
    tables.append(("Chat", d.group(lambda c: f"{c['title']} ({c['root'][:8]})", trend=False)))
    hits = []
    for r in d.rows("limits"):
        if r["source"] != "limit hit":
            continue
        inside = [c for c in d.calls if r["start"] <= c["time"] <= r["time"]]
        w = sum(c["weight"] for c in inside) or 1
        top = collections.Counter()
        for c in inside:
            top[f"{c['title']} ({c['root'][:8]})"] += c["weight"]
        hits.append({"key": r["time"][:16], "limit": r["type"], "M tokens": round(r["tokens"] / 1e6, 1),
                     "list $": round(r["weight"], 1), "chats": len(top),
                     "top chat": next((f"{k} {_pct(v / w)}" for k, v in top.most_common(1)), "-"),
                     "subagents": _pct(sum(c["weight"] for c in inside if c["parent"]) / w)})
    tables.append(("Limit hits (local use up to the hit)", hits))
    return text, tables


def token_parts(d):
    parts = [("cache read", "cache_read", "w_cache_read"), ("cache write", None, "w_write"),
             ("output", "output", "w_output"), ("input", "input", "w_input")]
    rows = []
    for name, col, w in parts:
        n = sum(c[col] if col else c["write_5m"] + c["write_1h"] for c in d.calls)
        weight = sum(c[w] for c in d.calls)
        rows.append({"key": name, "M tokens": round(n / 1e6, 1), "token share": _pct(
            n / (sum(c["tokens"] for c in d.calls) or 1)), "list $": round(weight, 1),
            "$ share": _pct(weight / d.weight), "5h win": d.win(weight)})
    return ["Each call reads the whole context again, so cache reads are most of the tokens. A token costs more or less by "
            "part, so read the $ share."], [("Token part", rows)]


def _rewrites(d):
    """Calls that wrote most of their prompt again, with the reason."""
    last_model, cuts, out = {}, collections.defaultdict(list), []
    for c in d.rows("compactions"):
        cuts[c["chat"]].append(c["time"])
    last_time = {}
    for c in d.calls:
        before, model = last_time.get(c["chat"]), last_model.get(c["chat"])
        last_time[c["chat"]], last_model[c["chat"]] = c["time"], c["model"]
        if before is None or c["write_5m"] + c["write_1h"] <= _REWRITE * _prompt_tokens(c):
            continue
        if any(before < t <= c["time"] for t in cuts[c["chat"]]):
            why = "after compaction"
        elif model != c["model"]:
            why = "model change"
        else:
            why = "idle " + _bucket(c["idle_min"], _IDLE)
        out.append({**c, "why": why})
    return out


def cold_cache(d):
    lost = _rewrites(d)
    idle = [c for c in lost if c["why"].startswith("idle") and c["why"] != "idle <5 min"]
    text = [f"A rewrite is a call, not the first of its chat, that writes over {_pct(_REWRITE)} of its prompt to the "
            f"cache. Share and windows count only the cache write part. After an idle gap: {len(idle)} rewrites, "
            f"{_pct(sum(c['w_write'] for c in idle) / d.weight)} of all usage, median prompt "
            f"{statistics.median([_prompt_tokens(c) for c in idle] or [0]) / 1e3:.0f}k tokens."]
    write = {"weight": lambda c: c["w_write"]}
    kept = {True: 0.0, False: 0.0}
    for c in d.calls:
        kept[c["parent"] is None] += c["write_1h"]
    return text, [
        ("Reason", d.group(lambda c: c["why"], lost, **write)),
        ("Prompt size of idle rewrites", d.group(
            lambda c: _bucket(_prompt_tokens(c), _CONTEXT), idle, trend=False, order=_names(_CONTEXT), **write)),
        ("Chat (idle rewrites)", d.group(lambda c: f"{c['title']} ({c['root'][:8]})", idle, trend=False, **write)),
        ("Cache lifetime", [{"key": name, "M tokens 5 min": round(sum(c["write_5m"] for c in cs) / 1e6, 1),
                             "M tokens 1 h": round(sum(c["write_1h"] for c in cs) / 1e6, 1)} for name, cs in (
            ("main chat", [c for c in d.calls if not c["parent"]]), ("subagents", [c for c in d.calls if c["parent"]]))]),
    ]


def _starts_chat(c):
    return c["idle_min"] is None and not c["parent"] and not c["forked"]


def context_size(d):
    cuts = d.rows("compactions")
    big = [c for c in d.calls if _prompt_tokens(c) >= 150e3]
    text = [f"Calls with a prompt of 150k tokens or more: {_pct(sum(c['weight'] for c in big) / d.weight)} of usage."]
    by = collections.defaultdict(list)
    for c in cuts:
        by[c["trigger"] or "unknown"].append(c["tokens"] or 0)
    first = [c for c in d.calls if _starts_chat(c)]
    after, waiting = [], {}
    events = sorted([(c["time"], 0, c) for c in cuts] + [(c["time"], 1, c) for c in d.calls], key=lambda e: e[:2])
    for _, is_call, c in events:
        if not is_call:
            waiting[c["chat"]] = True
        elif waiting.pop(c["chat"], False):
            after.append(_prompt_tokens(c))
    starts = []
    for name, sizes in (("Fresh chat", [_prompt_tokens(c) for c in first]), ("After compaction", after)):
        if sizes:
            starts.append({"key": name, "count": len(sizes), "median k tokens": round(statistics.median(sizes) / 1e3),
                           "lowest": round(min(sizes) / 1e3), "highest": round(max(sizes) / 1e3)})
    return text, [
        ("Prompt size of the call", d.group(
            lambda c: _bucket(_prompt_tokens(c), _CONTEXT), order=_names(_CONTEXT))),
        ("First prompt (system prompt, tools, rules, message or summary)", starts),
        ("Compactions", [{"key": k, "count": len(v), "median k tokens before": round(statistics.median(v) / 1e3)}
                         for k, v in by.items()]),
        ("Chat (calls at 150k or more)", d.group(lambda c: f"{c['title']} ({c['root'][:8]})", big, trend=False)),
    ]


def _used_names(d):
    """{turn: names of slash commands and skills that it named, loaded or had active}."""
    used = collections.defaultdict(set)
    for c in d.calls:
        if c["turn"]:
            used[c["turn"]] |= {n for n, _ in json.loads(c["commands"] or "[]")} - _BUILT_IN | set(json.loads(c["loaded"]))
            if c["skill"]:
                used[c["turn"]].add(c["skill"])
    # A plugin skill shows up with and without its prefix.
    return {t: {n for n in names if not any(o != n and o.endswith(":" + n) for o in names)} for t, names in used.items()}


def commands(d):
    used = _used_names(d)
    whole = d.group(lambda c: used.get(c["turn"], set()))
    for r in whole:
        per = collections.Counter()
        for c in d.calls:
            if r["key"] in used.get(c["turn"], ()):
                per[c["turn"]] += c["weight"]
        r["turns"], r["5h win per turn (median)"] = len(per), d.win(statistics.median(per.values()))
    none = sum(c["weight"] for c in d.calls if not used.get(c["turn"]))
    return [
        f"Turns with no command or skill: {_pct(none / d.weight)} of usage.",
        "\"Whole turn\" counts all work of a turn that named, loaded or ran the skill, subagents included. It is an "
        "upper bound, and rows overlap. \"While active\" counts the calls that Claude Code marked with the skill.",
    ], [("Whole turn", whole), ("While active", d.group(lambda c: c["skill"] or [])),
        ("MCP server (calls that used its results)", d.group(lambda c: c["mcp"] or [])),
        ("Plugin", d.group(lambda c: c["plugin"] or []))]


def work_labels(d):
    top = [r["key"] for r in d.group(lambda c: c["repo"], limit=4)]
    return ["One label per turn, subagents included. Unlabeled: No rule fits and no model answer yet."], [
        ("Kind of work", d.group(lambda c: c["label"])),
        ("Repo and kind of work", d.group(lambda c: f"{c['repo']}: {c['label']}" if c["repo"] in top else [], limit=15))]


def subagents(d):
    subs = [c for c in d.calls if c["parent"]]
    rows = d.group(lambda c: c["kind"], subs)
    for r in rows:
        r["runs"] = len({c["chat"] for c in subs if c["kind"] == r["key"]})
        r["5h win per run"] = d.win(r["_w"] / r["runs"])
    tasks = {r["id"]: r["name"] for r in d.db.execute("SELECT id, name FROM chats")}
    return [f"Subagents: {_pct(sum(c['weight'] for c in subs) / d.weight)} of usage."], [
        ("Where", d.group(lambda c: "subagent" if c["parent"] else "main chat")), ("Type", rows),
        ("Type and model", d.group(lambda c: f"{c['kind']}, {c['model']}", subs)),
        ("Run", d.group(lambda c: f"{tasks.get(c['chat']) or c['kind']} ({c['chat'][:14]})", subs, trend=False))]


def _alternative(c):
    """Weight of the same tokens on _CHEAPER, at most the real weight."""
    parts = settings.weight_parts(_CHEAPER, tuple(c[k] for k in ("input", "output", "cache_read", "write_5m", "write_1h")))
    return min(c["weight"], sum(parts))


def model_fit(d):
    def saving(key, calls):
        rows = d.group(key, calls, trend=False)
        by = collections.Counter()
        for c in calls:
            by[key(c)] += c["weight"] - _alternative(c)
        for r in rows:
            r["saved 5h win"], r["saved $ share"] = d.win(by[r["key"]]), _pct(by[r["key"]] / d.weight)
        return rows
    simple = [c for c in d.calls if not c["parent"] and c["label"] in _SIMPLE_LABELS]
    return [f"\"Saved\" is what the same tokens would save on {_CHEAPER}. An upper bound: A smaller model may need more "
            "calls. Test one task before you switch."], [
        ("Main chat, kind of work that may fit a smaller model", saving(lambda c: f"{c['label']}, {c['model']}", simple)),
        ("Subagent type", saving(lambda c: f"{c['kind']}, {c['model']}", [c for c in d.calls if c["parent"]]))]


def automations(d):
    auto = [c for c in d.calls if c["trigger"] != "interactive"]
    return ["Headless: `claude -p` and the Agent SDK. Runs with `--no-session-persistence` leave no transcript, so they "
            "are missing here."], [
        ("Trigger", d.group(lambda c: c["trigger"])),
        ("Headless or scheduled chat", d.group(lambda c: f"{c['title']} ({c['root'][:8]})", auto, trend=False))]


def _with_bars(rows):
    """The rows with a bar of block characters as second column, which any Markdown viewer shows."""
    top = max((r["_w"] for r in rows), default=0) or 1
    return [{"key": r["key"], "bar": "█" * round(_BAR * r["_w"] / top), **r} for r in rows]


def time_of_day(d):
    hours = d.group(lambda c: c["local_time"][11:13], trend=False, limit=None)
    days = d.group(lambda c: datetime.date.fromisoformat(c["local_time"][:10]).strftime("%a"), trend=False, limit=None)
    return ["Local time. Bars show list $, the longest one is the maximum of its table."], [
        ("Hour", _with_bars(sorted(hours, key=lambda r: r["key"]))),
        ("Weekday", _with_bars(sorted(days, key=lambda r: "Mon Tue Wed Thu Fri Sat Sun".split().index(r["key"]))))]


def outcome(d):
    commits, rows = d.rows("commits"), []
    count = collections.Counter(c["repo"] for c in commits)
    for r in d.group(lambda c: c["repo"]):
        n = count[r["key"]]
        rows.append({**r, "commits": n, "5h win per commit": round(d.win(r["_w"]) / n, 2) if n and d.win(1) else "-",
                     "M tokens per commit": round(r["M tokens"] / n, 1) if n else "-"})
    prs = []
    for p in d.rows("prs", "merged"):
        mine = [c for c in d.calls if c["repo"] == p["repo"] and c["branch"] == p["branch"]]
        prs.append({"key": f"[{p['title'][:60]}]({p['url']})", "repo": p["repo"], "calls": len(mine),
                    "M tokens": round(sum(c["tokens"] for c in mine) / 1e6, 1),
                    "5h win": d.win(sum(c["weight"] for c in mine)), "_w": sum(c["weight"] for c in mine)})
    edits = {c["root"] for c in d.calls if "edit" in json.loads(c["activities"])}
    return [f"{len(commits)} commits of mine, {len(prs)} merged PRs. Chats without a file "
            f"edit: {_pct(sum(c['weight'] for c in d.calls if c['root'] not in edits) / d.weight)} of usage (questions, "
            "reviews and edits through the shell)."], [
        ("Usage per commit", rows), ("Merged PR", sorted(prs, key=lambda r: -r["_w"])[:_TOP])]


def waste(d):
    last, retry = {}, set()
    for c in d.calls:
        last.setdefault(c["root"], []).append(c["turn"])
        if c["text"] and _RETRY.search(c["text"][:200]):
            retry.add(c["turn"])

    def kinds(c):
        return [name for name, hit in (
            ("stopped by me", c["interrupted"]), ("asks again or undoes", c["turn"] in retry),
            ("10 or more failed tool calls", (c["failed"] or 0) >= 10)) if hit]
    errors = collections.Counter(e["kind"] for e in d.rows("errors"))
    return ["Each row counts whole turns, so it is a lead, not proof. Rows overlap. Failed API calls: "
            + (", ".join(f"{k} {n}" for k, n in errors.items()) or "none") + " (they have no tokens)."], [
        ("Lead", d.group(kinds)),
        ("Turn", d.group(lambda c: f"{' '.join((c['text'] or '')[:60].split())} ({c['turn'][:8]})" if kinds(c) else [],
                         trend=False))]


def context_cost(d):
    parts = [dict(r) for r in d.db.execute("SELECT * FROM context")]
    main = [c for c in d.calls if not c["parent"] and _prompt_tokens(c)]
    # List $ that one token costs if it is in the prompt of every main chat call.
    carry = sum((c["w_input"] + c["w_cache_read"] + c["w_write"]) / _prompt_tokens(c) for c in main)

    def row(name, tokens):
        return {"key": name, "tokens": tokens, "list $": round(tokens * carry, 1), "$ share": _pct(tokens * carry / d.weight)}
    turns, recent = collections.defaultdict(set), collections.defaultdict(set)
    when = {c["turn"]: c["time"] for c in d.calls}
    for turn, names in _used_names(d).items():
        for n in names:
            turns[n.split(":")[-1]].add(turn)
            if when[turn] >= d.marks[30]:
                recent[n.split(":")[-1]].add(turn)

    def used(names):
        return {"skills": len(names), "turns used": len(set().union(*(turns[n] for n in names))),
                "turns used 30 d": len(set().union(*(recent[n] for n in names)))}
    skills = [{**p, "short": p["name"].split(":")[-1]} for p in parts if p["part"] == "skill"]
    sources, servers = collections.defaultdict(list), collections.Counter()
    for s in skills:
        sources[s["source"]].append(s)
    for p in parts:
        if p["part"] == "mcp tool":
            servers[p["source"]] += p["tokens"]
    calls = collections.Counter(re.sub(r"\W", "_", c["mcp"]) for c in d.calls if c["mcp"])
    by_source = [{**row(k, sum(s["tokens"] for s in v)), **used([s["short"] for s in v])} for k, v in sources.items()]
    by_skill = [{**row(s["name"], s["tokens"]), "source": s["source"], "turns used": len(turns[s["short"]]),
                 "turns used 30 d": len(recent[s["short"]])} for s in skills]
    return ["\"list $\" is what these tokens cost if they are in each main chat call of the report's time. It covers the "
            "name and description of a skill, not its text, which loads on use. Deferred tools cost only their name "
            "until a chat loads them. Hooks that add text to each chat count in \"Messages\"."], [
        ("Part of a fresh chat", [row(p["name"], p["tokens"]) for p in parts if p["part"] == "category"
                                  and not re.search("deferred|Free space|buffer", p["name"])]),
        ("Skills by source", sorted(by_source, key=lambda r: -r["tokens"])),
        ("Largest skills not used in 30 d", sorted(
            (r for r in by_skill if not r["turns used 30 d"]), key=lambda r: -r["tokens"])[:15]),
        ("MCP server", [{"key": k, "tokens if loaded": n, "calls that used it": calls[k]} for k, n in servers.most_common()])]


_SECTIONS = (
    ("0 Trends", trends),
    ("1 Totals", totals), ("2 Token parts", token_parts), ("3 Cold cache", cold_cache),
    ("4 Context size", context_size), ("5 Commands and skills", commands), ("6 Work labels", work_labels),
    ("7 Subagents", subagents), ("8 Model fit", model_fit), ("9 Automations", automations),
    ("10 Time of day", time_of_day), ("11 Outcome", outcome), ("12 Waste", waste),
    ("13 Context cost", context_cost),
)


def _table(title, rows):
    if not rows:
        return f"**{title}**: No rows.\n"
    cols = [c for c in rows[0] if not c.startswith("_")]

    def cell(v):
        return "-" if v is None else str(v).replace("|", "\\|").replace("\n", " ")
    lines = ["| " + " | ".join(title if c == "key" else c for c in cols) + " |", "|" + "---|" * len(cols)]
    return "\n".join(lines + ["| " + " | ".join(cell(r.get(c)) for c in cols) + " |" for r in rows]) + "\n"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", help="Output folder.")
    p.add_argument("--since", help="UTC start. Default: Start of facts.db.")
    p.add_argument("--until", help="UTC end. Default: End of facts.db.")
    args = p.parse_args()
    db = sqlite3.connect(settings.DB)
    meta = dict(db.execute("SELECT key, value FROM meta"))
    d = _Data(db, args.since or meta["window_start"], args.until or meta["window_end"])
    name = "_".join([datetime.date.today().isoformat(), *(x[:10] for x in (args.since, args.until) if x)])
    out = args.out or os.path.join(settings.DATA, "runs", name)
    os.makedirs(out, exist_ok=True)
    sections = [(title, *f(d)) for title, f in _SECTIONS]

    lines = ["# Agent usage report\n", f"{d.since[:16]} to {d.until[:16]} UTC. \"list $\": API list price, a weight and not "
             "a bill. \"$ share\": Share of it. \"$ share 30 d\": Same for the last 30 days alone. \"5h win\": Full 5-hour "
             "limit windows, an estimate. \"Checked\": A check on the author's data, not on yours.\n"]
    findings = os.path.join(out, "findings.md")
    if os.path.exists(findings):
        with open(findings) as f:
            lines.append(f.read())
    for title, text, tables in sections:
        lines += [f"## {title}\n", f"Confidence: {_CONFIDENCE.get(title, 'Unverified.')}\n", "\n".join(text) + "\n"]
        lines += [_table(*t) for t in tables]
    with open(os.path.join(out, "report.md"), "w") as f:
        f.write("\n".join(lines))
    with open(os.path.join(out, "report.json"), "w") as f:
        json.dump({"meta": meta, "since": d.since, "until": d.until, "window_weights": d.windows, "sections": {
            title: {"text": text, "tables": dict(tables)} for title, text, tables in sections}}, f, indent=1, default=str)
    print(os.path.join(out, "report.md"))
    age = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.datetime.fromisoformat(meta["built"])
    if age > datetime.timedelta(hours=_STALE_HOURS):
        print(f"STALE: facts.db is {age.total_seconds() / 3600:.0f} h old")
    if not os.path.exists(findings):
        print("NO FINDINGS")
    elif os.path.getmtime(findings) < os.path.getmtime(settings.DB):
        print("OLD FINDINGS")


if __name__ == "__main__":
    main()
