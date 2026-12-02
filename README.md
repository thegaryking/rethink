# ReThink

To install the ReThink skill for Claude Code, run:

```bash
rm -rf /tmp/rethink-src && git clone --depth 1 https://github.com/thegaryking/rethink /tmp/rethink-src && mkdir -p ~/.claude/skills && rm -rf ~/.claude/skills/rethink && cp -r /tmp/rethink-src/rethink ~/.claude/skills/
```

Then type `/rethink <request>` in a new session. Requirements: Claude Code (logged in) and Python 3.9+. No API key. Copyright © 2026 Gary King and Queenie Luo.
