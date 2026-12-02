"""Pages assembled from shared parts. Both rethink pages (workspace.html, sketchbook.html) carry the markers
below; load_page() replaces each with its file, so the progress track and the error popup stay the same on
both pages and in their downloaded copies."""
import os
import re
import subprocess
import sys
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
PARTS = {"<!--@progress_track@-->": "progress_track.html", "<!--@error_popup@-->": "error_popup.html",
         "<!--@logo@-->": "logo.html"}


def load_page(path):
    with open(path, encoding="utf-8") as f:
        page = f.read()
    for mark, name in PARTS.items():
        with open(os.path.join(HERE, name), encoding="utf-8") as f:
            page = page.replace(mark, f.read(), 1)
    return page


# What the popup says for each known failure: what happened and what the user can do on their own. The run
# may have failed because the usage limit is spent, so nothing here may depend on asking Claude. Finished work
# is always kept, and Start picks up where a run stopped (the brainstorm and finished ratings are not redone).
SAVED = "Your results so far are saved."
KNOWN = [
    (r"usage limit is used up; it resets at (.+?)\.",
     "Your Claude usage limit is used up. It resets at \\1; then press Start again and the run picks up where it stopped. " + SAVED),
    (r"usage limit",
     "Your Claude usage limit ran out during the run. " + SAVED + " When the limit resets, press Start again and the run picks up where it stopped."),
    (r"not logged in|sign-in|/login|oauth|session expired|authentication|unauthori[sz]ed",
     "Claude needs you to sign in. Press Start again: a Claude sign-in page opens in your browser; click "
     "Authorize there and the run continues. " + SAVED),
    (r"not on PATH|can't be found|No such file", "This computer's Claude Code couldn't be found. Close this page and "
     "start /rethink again from the Claude desktop app or from Claude Code in a terminal. " + SAVED),
    (r"model (.+?) is not available to this account",
     "This Claude account can't use the model chosen for the run (\\1). Start /rethink again from a Claude session on a model this account has."),
    (r"quotes (the author's|your) current choice",
     "The brainstorm set-up repeats your current choice, so the brainstorm would see it. Reword the current choice, "
     "or the goal and evidence in the summary, so they don't share a phrase, then press Start."),
    (r"missing|not in dossier|Selection|Invalid|Unknown design",
     "This run's set-up is incomplete ({reason}). Start /rethink again to rebuild it."),
    (r"time|provider|unavailable|connection|no ideas",
     "The model service didn't answer. Wait a few minutes, then press Start again. " + SAVED),
]
WRAPPERS = r"^(the brainstorm returned no ideas[:.]?|Stopped:|Brainstorm failed:|Rating stopped:)\s*"


def no_local_browser():
    """Why the user's browser can't reach a page served on this machine's 127.0.0.1, or "" when it can: a
    Claude Code session running in the cloud, over SSH, or on a Linux machine with no display."""
    env = os.environ
    if env.get("CLAUDE_CODE_REMOTE", "").lower() in ("1", "true", "yes"):
        return "this Claude Code session runs in the cloud"
    if env.get("CODESPACES") or env.get("REMOTE_CONTAINERS"):
        return "this session runs in a remote dev container"
    if env.get("SSH_CONNECTION") or env.get("SSH_TTY"):
        return "this session runs on a remote machine over SSH"
    if sys.platform.startswith("linux") and not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")
                                                 or env.get("WSL_DISTRO_NAME")):
        return "this machine has no screen to open a browser on"
    return ""


def open_page(url):
    """Open a page (an http:// address or a local file) in the user's browser, and say so either way."""
    if "://" not in url:
        url = "file://" + os.path.abspath(url)
    try:
        ok = (subprocess.run(["open", url]).returncode == 0) if sys.platform == "darwin" else webbrowser.open(url)
    except Exception:
        ok = False
    print(f"Opened {url} in the browser." if ok else f"Couldn't open a browser; open {url} yourself.", flush=True)


def error_message(lines, step=""):
    """What the page's popup says when a step fails, from the step's own output: a plain account of what
    happened and what the user can do about it without Claude."""
    lines = [l.rstrip() for l in lines if l.strip()]
    if any(l.startswith("Traceback") for l in lines):   # an unexpected crash: a bug, not something the user did
        return f"Something went wrong in the {step or 'run'} step ({lines[-1].strip()}). {SAVED} Press Start to try again."
    # the message is the last unindented line; indented lines after it are detail (e.g. "  CLI said: ...")
    raw = next((l for l in reversed(lines) if not l.startswith((" ", "\t"))), "")
    raw = re.sub(r"^(\[[^\]]*\]\s*)+", "", raw).strip()
    for pat, text in KNOWN:
        m = re.search(pat, raw, re.I)
        if m:
            return m.expand(text).replace("{reason}", re.sub(r"\s*\([^)]*\)\.?$", "", raw).rstrip("."))
    reason = re.sub(WRAPPERS, "", raw, flags=re.I).strip() or "The run stopped without giving a reason."
    return f"{reason[0].upper() + reason[1:]} {SAVED} Press Start to try again."
