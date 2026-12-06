#!/bin/sh
set -eu
if [ "$(uname -s)" != Darwin ]; then
  printf '%s\n' 'Obsidian Memory setup currently supports macOS.' >&2
  exit 1
fi
for brew in "$(command -v brew || true)" /opt/homebrew/bin/brew /usr/local/bin/brew; do
  if [ -x "$brew" ]; then
    break
  fi
done
if [ ! -x "$brew" ]; then
  printf '%s\n' 'Install Homebrew from https://brew.sh/ in a terminal, then resume setup.' >&2
  exit 1
fi
for python in "$(command -v python3 || true)" /usr/bin/python3; do
  if [ -x "$python" ] && "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    export OBSIDIAN_MEMORY_BREW="$brew"
    exec "$python" "$(dirname "$0")/memoryctl.py" "$@"
  fi
done
if ! "$brew" list --versions python@3.13 >/dev/null 2>&1; then
  "$brew" install python@3.13
fi
export OBSIDIAN_MEMORY_BREW="$brew"
exec "$("$brew" --prefix python@3.13)/bin/python3.13" "$(dirname "$0")/memoryctl.py" "$@"
