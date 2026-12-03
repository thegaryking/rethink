# ReThink

To install the ReThink skill for Claude Code, run:

```bash
rm -rf /tmp/rethink-src && git clone --depth 1 https://github.com/thegaryking/rethink /tmp/rethink-src && mkdir -p ~/.claude/skills && rm -rf ~/.claude/skills/rethink && cp -r /tmp/rethink-src/rethink ~/.claude/skills/
```

Run this in Claude Code on your own computer (the terminal, the Claude desktop app with a local session, or VS Code/JetBrains). ReThink does not work in claude.ai chat or in Claude Code cloud sessions.

Then type `/rethink <request>` in a new session. Requirements: Claude Code (logged in) and Python 3.9+. No API key. Copyright © 2026 Gary King and Queenie Luo.
