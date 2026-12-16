---
name: agent-usage
description: Report where Claude Code usage goes (slash commands, skills, subagents, kinds of work, repos) in tokens and share of the 5-hour and weekly limits, list levers, and answer follow-up questions with SQL. Use when the user asks what uses their tokens or limits, why they hit a limit, what a command, skill, subagent or chat costs, or invokes /agent-usage.
---

# Agent usage

Scripts compute every number. You pick the levers and answer follow-up questions.

- `<skill-dir>`: The folder of this file.
- `<data>`: `$AGENT_USAGE_DATA`, else `~/.local/share/agent-usage/`. Config: `<data>/config.toml`, keys in `config.example.toml`.

Every number in chat comes from a field of `report.json` or from a query you show. Never add or average numbers yourself.

## 1. Refresh

1. `python3 <skill-dir>/scripts/facts.py build`: Reads all transcripts, saves snapshots of `/usage` and `/context`, and rebuilds `facts.db`. `--prs` also refreshes merged PRs from GitHub.
2. `python3 <skill-dir>/scripts/labels.py`: Labels turns that no rule covers. It asks Sonnet through `claude -p`, so it uses the limits too. It prints the list $.
3. `python3 <skill-dir>/scripts/check.py`: Optional, run it after a Claude Code update. Compares with `/usage` and with [ccusage](https://github.com/ccusage/ccusage), which `npx` downloads. Nothing else needs ccusage. If a full day differs, find out why before you report. Claude Code may have changed the transcript format.
4. `python3 <skill-dir>/scripts/report.py`: Writes `<data>/runs/<today>/report.md` and `report.json`.

If `facts.py` prints `No price`, add the model to `PRICES` in `settings.py` from the pricing page linked there.

## 2. Findings

Read `report.md` and write `findings.md` next to it, then run `report.py` again. It puts the findings on top. Never edit `report.md`. The run is done when it prints neither `NO FINDINGS` nor `OLD FINDINGS`.

`## Recommendations`: At most 8 open lines, largest first, in `### Open`, `### Done` and `### Accepted`:

`- [ ] **<lever>**: At most <$ share 30 d>, <trend> (<section>, <confidence>). Do: <change>.`

- Lever: A change the user can make.
- Size: An upper bound. Use the last 30 days, as habits change. Add the 7-day value if it differs a lot.
- Trend: From "0 Trends". Never call something a problem from the whole window alone.
- Confidence: First word of the section's `Confidence:` line. For Lead, say why.
- Done: The metric got better, with the numbers. Add each dated setup change that you find to `[[changes]]` in `config.toml`, so "Change of the setup" measures it. Say if a change had no effect, or if the drop began before it.
- Accepted: Cost that the user wants to keep, with the reason and date. Copy these lines from the last run and don't suggest them again.

`## Best practices`: Each entry below, as `- [x]` with the place and date where you found it, or `- [ ]`. No sizes.

Find applied levers with `rg -il <words>` in `~/.claude/` (`CLAUDE.md`, `rules/`, `settings.json` and its hooks, `skills/`, `commands/`, `agents/`). Date a hit with `git log -1 --format=%cs -S'<phrase>' -- <file>`.

## Best practices

Chats and context:

- One chat per task. At the end of a task, save the plan to a file and start a fresh chat. Detect: A rule on fresh chats or plan files.
- Before a long break, update the plan file while the cache is warm. Detect: A rule with "break" or "end of day".
- Large chat with a cold cache: Start fresh from the plan. Detect: A `UserPromptSubmit` hook that reads the context size.
- Keep the start of each chat small: Turn off unused skills, plugins and MCP servers, trim rules. Detect: "13 Context cost", for a repo's own skills `claude -p "/context"` in the repo.

Subagents:

- Send gathering (5 or more searches or reads) to a subagent that returns a digest. Detect: A delegation rule.
- Pick the subagent model per task: Read-only work on Haiku, clear plans on Sonnet, design and review on the main model. Detect: A rule with subagent models, or `model:` in `agents/*.md`.
- Browser checks in a subagent, few per run. Detect: The verify step of the ship command.
- Batch jobs: A small fresh chat per batch, one level of subagents. Detect: The batch skill.

Models and automations:

- Mechanical work with a clear plan on a smaller main chat model. Detect: A rule on main chat models.
- Unattended calls: `claude -p` on a small model with `--setting-sources "" --tools ""`. Detect: `rg 'claude -p'` in scripts and hooks.

Cache:

- 1-hour cache for the main chat if pauses of 5 to 60 min are common, 5 min for subagents. Detect: `promptCacheTtl` and `subagentPromptCacheTtl` in `settings.json`, "Cache lifetime" in "3 Cold cache".

## Why the levers work

- Each call reads the whole context again. A large chat pays that on every call.
- After an idle time longer than the cache lifetime, the next call writes the whole context again. At list price a 1-hour write costs 2x the input price, and a read 0.05x to 0.1x on most models ([pricing](https://platform.claude.com/docs/en/about-claude/pricing)).
- A compaction also makes the next call write its context again. It pays off only if many calls follow on a much smaller context. Compare "After compaction" with "Fresh chat" in "4 Context size".
- A fresh chat from a plan file skips both the old context and the summary.

## 3. Follow-up questions

End each report or answer with 3 questions that `facts.db` can answer, tied to the largest findings. Start from a recipe in `queries.md`, show the SQL with the result, and give the confidence. If you check a section again, update `_CONFIDENCE` in `scripts/report.py` with the date.

## Caveats

- Limits count all devices and claude.ai. The transcripts cover this machine only. So the size of a full window is the highest known state, and may be too low. More snapshots make it better.
- The limit may weigh tokens in another way than list price. Anthropic does not publish the weights, as far as I know.
- Transcripts older than `cleanupPeriodDays` are gone. Some side calls (compaction, titles) and `--no-session-persistence` runs are not in transcripts.
