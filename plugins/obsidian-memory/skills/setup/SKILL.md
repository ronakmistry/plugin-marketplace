---
name: setup
description: Set up, inspect, repair, or disable shared Obsidian memory for local Claude Code and Codex on macOS or Windows.
---

# Obsidian Memory Setup

Use this skill when the user asks to set up or manage this plugin. Resolve paths relative
to this file. On macOS, run `../../scripts/bootstrap.sh` via `/bin/sh`. On Windows,
run `../../scripts/memoryctl.py` with Python 3.10 or newer in PowerShell. Use the command
printed by setup for subsequent operations. Quote paths and pass user input as arguments.

1. Check that this is a local macOS or Windows session. Offer a new vault at
   `~/Documents/Obsidian Memory` or ask for the folder of an existing vault. Offer Claude
   Code, Codex, or both. Ask separately whether to save prompts and final replies across
   local sessions for the selected clients. Explain that the text will live in Markdown
   in the chosen vault, that redaction is best effort, and that any sync already
   configured for that folder may sync the notes. Keep logging off unless they opt in.
2. Before installing dependencies or changing files, show the chosen vault, client hook
   settings (`~/.claude/settings.json` or `$CLAUDE_CONFIG_DIR/settings.json` and
   `~/.codex/hooks.json` or `$CODEX_HOME/hooks.json`), and dependencies. On macOS, setup
   installs missing Obsidian and QMD dependencies through Homebrew. On Windows, use native
   Python and install the Obsidian desktop app separately. Search reads Markdown directly.
   Run the installer with `plan` to check for
   earlier standalone hooks. If it finds any, ask before passing `--switch-legacy`.
   Switching removes the old registrations from the selected clients and stops the
   old summary LaunchAgents. The installer keeps backups and leaves previous notes and
   the old index available. If Homebrew is missing, give the official link printed by
   the bootstrap and resume after the user installs it.
3. Run the platform's installer with `setup --vault "<path>" --host claude --host codex --logging on`,
   substituting the actual vault, requested hosts, and logging choice. Setup opens
   Obsidian and may need the user's normal OS or sandbox approval for writes. Ask the
   user to restart the selected clients and use Codex `/hooks` to review new hooks.
   Verify configuration with the installed launcher’s `status` command.
4. Offer optional local Qwen summaries if logging is on or the vault already has session notes.
   Keep them off by default.
   If the user opts in, ask which of daily, weekly, and monthly to generate (any
   combination), and ask their preferred local time with **7:00 a.m.** as the default.
   Convert the user's choice to 24-hour `HH:MM`. Explain that downloading Qwen requires
   Ollama and a model download. On Windows, install Ollama first with
   `winget install --id Ollama.Ollama --exact`. Run `summary-preview` and show the sample (from synthetic
   data). After the user reviews it, run `summary-enable --cadence daily --time 07:00`
   substituting the time and repeating `--cadence` for each selected cadence. Explain
   that completed periods can be generated from existing session logs in the vault.
5. For later changes to time or cadences, ask for the new choice and pass the full
   desired cadence list and time to `summary-enable`. `summary-disable` stops only
   summaries. Run setup again to repair or change client registration. `disable`
   removes this plugin’s hooks and unloads its job while keeping the vault. Disable
   the installed hooks before uninstalling the plugin.
