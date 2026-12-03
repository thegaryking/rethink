#!/bin/sh
# Prints the path of a working Python 3.8+ for /rethink, or "NONE" when this computer has none.
# Never runs macOS's /usr/bin/python3 stub while Apple's developer tools are missing: running it pops up an
# "install command line developer tools" dialog, and /rethink must not ask the user to install anything.
# Usage: sh find_python.sh
# Claude Code cloud sessions (claude.ai/code) and claude.ai chat can't run /rethink: it needs the user's own
# computer, their local `claude` login and a browser that can reach this machine. Print CLOUD and stop there.
case "$CLAUDE_CODE_REMOTE" in 1|true|TRUE|True|yes) echo CLOUD; exit 0 ;; esac
case "$0" in /mnt/skills/*|/mnt/user-data/*) echo CLOUD; exit 0 ;; esac
ok() {   # $1 = candidate; prints it and exits when it is a real Python 3.8+
  [ -n "$1" ] && [ -x "$1" ] || return 1
  if [ "$(uname)" = "Darwin" ] && [ "$1" = "/usr/bin/python3" ] && ! xcode-select -p >/dev/null 2>&1; then
    return 1   # the stub: no developer tools behind it
  fi
  "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1 || return 1
  echo "$1"; exit 0
}
for c in "$(command -v python3 2>/dev/null)" \
         /opt/homebrew/bin/python3 /usr/local/bin/python3 \
         /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
         "$HOME/.pyenv/shims/python3" "$HOME/miniconda3/bin/python3" "$HOME/anaconda3/bin/python3" \
         "$HOME/opt/anaconda3/bin/python3" /opt/anaconda3/bin/python3 /opt/miniconda3/bin/python3 \
         "$HOME/.local/bin/python3" "$(command -v python 2>/dev/null)" /usr/bin/python3; do
  ok "$c"
done
for c in /Library/Frameworks/Python.framework/Versions/3.*/bin/python3 \
         /opt/homebrew/opt/python@3.*/bin/python3 /usr/local/opt/python@3.*/bin/python3; do
  ok "$c"
done
echo NONE
