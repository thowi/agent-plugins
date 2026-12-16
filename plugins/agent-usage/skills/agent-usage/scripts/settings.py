"""Data folder, config and list prices that the other scripts share."""
import os
import re
import tomllib

DATA = os.path.expanduser(os.environ.get("AGENT_USAGE_DATA") or "~/.local/share/agent-usage")
DB = os.path.join(DATA, "facts.db")
CLAUDE = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")

# List $/M: Input, output, cache read, 5 min write, 1 h write.
# https://platform.claude.com/docs/en/about-claude/pricing, 2026-12-16.
PRICES = {
    "claude-fable-5": (10, 50, 1, 12.5, 20),
    "claude-fable-5-1": (10, 50, 0.25, 12.5, 20),
    "claude-fable-5-2": (8, 40, 0.2, 10, 16),
    "claude-haiku-4-5": (1, 5, 0.1, 1.25, 2),
    "claude-haiku-5-5": (0.1, 0.5, 0.01, 0.125, 0.2),
    "claude-opus-4-5": (5, 25, 0.5, 6.25, 10),
    "claude-opus-4-6": (5, 25, 0.5, 6.25, 10),
    "claude-opus-4-7": (5, 25, 0.5, 6.25, 10),
    "claude-opus-4-8": (5, 25, 0.5, 6.25, 10),
    "claude-opus-5": (5, 25, 0.5, 6.25, 10),
    "claude-opus-5-5": (4, 20, 0.2, 5, 8),
    "claude-sonnet-4-5": (3, 15, 0.3, 3.75, 6),
    "claude-sonnet-4-6": (3, 15, 0.3, 3.75, 6),
    "claude-sonnet-5": (2, 10, 0.2, 2.5, 4),
    "claude-sonnet-5-5": (2, 10, 0.1, 2.5, 4),
}
# Prompts over 100k tokens cost 5x on this model.
_LONG_PROMPT = {"claude-haiku-5-5": (100_000, 5)}


def config():
    """config.toml of the data folder, with defaults. Keys: See config.example.toml."""
    path = os.path.join(DATA, "config.toml")
    found = {}
    if os.path.exists(path):
        with open(path, "rb") as f:
            found = tomllib.load(f)
    return {"changes": [], "code_roots": ["~/Code"], "command_labels": {}, "repo_names": {}, "tooling_repos": [], **found}


def model_name(model):
    return re.sub(r"-\d{8}$|\[.*\]$", "", model or "")


def weight_parts(model, tokens):
    """List $ per part of a (input, output, cache read, 5 min write, 1 h write) tuple, None without a price."""
    name = model_name(model)
    prices = PRICES.get(name)
    if not prices:
        return None
    limit, factor = _LONG_PROMPT.get(name, (float("inf"), 1))
    scale = factor if tokens[0] + sum(tokens[2:]) > limit else 1
    return tuple(n * p * scale / 1e6 for n, p in zip(tokens, prices))
