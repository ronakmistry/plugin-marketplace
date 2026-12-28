# Ronak Mistry’s plugin marketplace

## Obsidian Memory

Set up a local Obsidian vault shared by Claude Code and Codex on macOS. Both clients
can load curated notes and search the same vault with QMD. If you enable logging,
hooks save prompts and final replies as Markdown. Optional Qwen summaries run
locally through Ollama.

### Install

**Claude Code**

```sh
claude plugin marketplace add ronakmistry/plugin-marketplace
claude plugin install obsidian-memory@ronakmistry-plugins
```

Start a new session and run `/obsidian-memory:setup`.

**Codex**

```sh
codex plugin marketplace add ronakmistry/plugin-marketplace
```

In the desktop app, open the Plugins Directory, select **Ronak Mistry’s Plugins**,
and install **Obsidian Memory**. In a new chat, invoke the plugin and ask
“Run Obsidian Memory Setup.”

Setup offers a new vault at `~/Documents/Obsidian Memory` or an existing vault.
It uses Homebrew for missing dependencies and can configure either or both clients,
regardless of which client started setup. Restart the configured clients afterward.
Codex prompts you to review and trust the native hooks under **Settings → Hooks**
or `/hooks` in the CLI.

### Summaries and search

Logging is opt-in. It captures bounded user prompts and final replies with
best-effort redaction. Pick a folder outside synced storage if you want the
logged text to stay on this Mac.

Session notes are named by date, project, and first request, such as
`2026-01-15 Website - Fix the sync job (a1b2c3).md`. You can rename a note as long as
you keep the short ID in parentheses at the end. Prompts that the Codex app sends on
its own, such as suggested messages and memory consolidation, are not logged. Notes
from earlier versions keep their names and continue to work.

With logging enabled, you can preview Qwen3 4B and choose daily, weekly, monthly,
or any combination. Setup asks your preferred time and defaults to **7:00 a.m.
local time**. A macOS LaunchAgent catches up after missed runs. Summaries use
closed periods and link to the evidence. If daily notes are off, longer summaries
link straight to session notes. Ollama and the model are installed only when
you request a preview. The first scheduled run can process existing eligible
session notes in the selected vault.

Use the installed launcher to manage the setup from a terminal:

```sh
~/.local/bin/ronak-obsidian-memory status
~/.local/bin/ronak-obsidian-memory search "deployment" --collection sessions
~/.local/bin/ronak-obsidian-memory refresh
~/.local/bin/ronak-obsidian-memory summary-enable --cadence daily --cadence weekly --time 08:30
~/.local/bin/ronak-obsidian-memory summary-disable
~/.local/bin/ronak-obsidian-memory disable
```

`summary-enable` takes the full desired cadence list and requires a prior preview.
Run setup again to repair or reconfigure hooks. The launcher and native hooks live
outside the marketplace cache. Run `disable` before removing the marketplace
plugin to stop its hooks and jobs. Your vault and notes are preserved.

### Development

Run `python3 -m unittest discover -s tests` and validate both the Claude Code
marketplace and plugin with `claude plugin validate <path>` before release.

## Warehouse Sentinel

Run Snowflake SQL, chat with named Cortex Agents, and rate their replies from
Codex or Claude Code.
Both hosts use the same local account configuration and concurrency limit.
See the [setup and usage guide](plugins/warehouse-sentinel/README.md).
