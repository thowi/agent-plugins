# Agent plugins

Plugins for coding agents, starting with Claude Code.

| Plugin | What it does |
|---|---|
| [agent-usage](plugins/agent-usage) | Shows where your Claude Code usage goes: Commands, skills, subagents, kinds of work and repos |

## Install

In Claude Code:

```
/plugin marketplace add thowi/agent-plugins
/plugin install agent-usage@thowi
```

## Develop

Add your clone as the marketplace instead: `/plugin marketplace add <path to the clone>`. Claude Code then reads the plugins from the clone. Run `/reload-plugins` after an edit.

Check the manifests with `claude plugin validate .` and `claude plugin validate plugins/<name>`. The warning about the missing version is expected.

The plugins have no `version`, so each pushed commit is an update.

## License

[MIT](LICENSE)
