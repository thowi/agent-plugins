# agent-usage

Shows where your Claude Code usage goes: By slash command, skill, subagent, kind of work and repo. It gives tokens, list price, and share of the 5-hour and weekly limits.

Install it with `/plugin install agent-usage --marketplace thowi/agent-plugins`. Then run `/agent-usage:agent-usage`, or ask "What uses my tokens?". You get:

- A report with trends over 90, 30 and 7 days.
- A list of changes that can lower your usage, largest first.
- Answers to follow-up questions, from a local SQLite database.

## Needs

- Python 3.11 or newer, without extra packages.
- `sqlite3` for follow-up questions.
- Optional: `gh` for merged PRs, `npx` for the check against [ccusage](https://github.com/ccusage/ccusage).

Tested on macOS only.

## Data

All data stays in `~/.local/share/agent-usage/`. Set `AGENT_USAGE_DATA` to use another folder. Copy [config.example.toml](skills/agent-usage/config.example.toml) there as `config.toml` to name your repos and to measure changes of your setup.

The data holds text from your chats, so don't share it. To label the kind of work, the skill sends short parts of your messages to Claude through your own Claude Code login. This also uses your limits.

## Limits of the numbers

- The transcripts cover one machine. The limits count all your devices and claude.ai.
- List price is a weight to compare models, not your bill.
- Each section of the report states its confidence. The dated checks ran on the author's data.
