# Ronak Mistry’s plugin marketplace

## Obsidian Memory

Set up a local Obsidian vault shared by Claude Code and Codex on macOS and Windows.
Both clients can load curated notes and search the same vault. If you enable logging,
hooks save prompts and final replies as Markdown. Both platforms support optional
local Qwen summaries through Ollama. macOS uses QMD, and Windows searches the Markdown
files directly.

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
It uses Homebrew for missing macOS dependencies and can configure either or both clients,
regardless of which client started setup. Restart the configured clients afterward.
Codex prompts you to review and trust the native hooks under **Settings → Hooks**
or `/hooks` in the CLI.

**Windows terminal setup**

Install Python 3.10 or newer and the Obsidian desktop app. From the repository root
in PowerShell, run the following, adding `--host claude` to configure Claude Code too.

```powershell
python .\plugins\obsidian-memory\scripts\memoryctl.py setup --vault "$env:USERPROFILE\Documents\Obsidian Memory" --host codex --logging off
```

Use the PowerShell command printed by setup to run `status`, `search`, or `disable`.
The `search` command matches literal text without a separate index.

### Summaries and search

Logging is opt-in. It captures bounded user prompts and final replies with
best-effort redaction. Pick a folder outside synced storage if you want the
logged text to stay on this Mac.

Session notes are named by date, project, and first request, such as
`2026-01-15 Website - Fix the sync job (a1b2c3).md`. You can rename a note as long as
you keep the short ID in parentheses at the end. Prompts that the Codex app sends on
its own, such as suggested messages and memory consolidation, are not logged. Notes
from earlier versions keep their names and continue to work.

You can preview Qwen3 4B and choose daily, weekly, monthly, or any combination, using
**7:00 a.m. local time** by default. Summaries use closed periods and link to the
evidence. If daily notes are off, longer summaries link straight to session notes.
The first run can summarize existing session notes even with future logging disabled.

On macOS, `summary-preview` installs Ollama as needed. On Windows, install Ollama
first with `winget install --id Ollama.Ollama --exact`. Run `summary-preview` to
download the model and review a sample from synthetic data. Then run
`summary-enable --cadence daily --time 07:00` using the command printed by setup.
A macOS LaunchAgent or a per-user Windows scheduled task retries missed runs. On
Windows, the task runs while you are signed in and also checks for work at sign-in.
Its log is at `~/.local/share/ronakmistry-obsidian-memory/state/summary.log`.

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
