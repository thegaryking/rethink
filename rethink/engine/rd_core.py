#!/usr/bin/env python3
# Required Notice: Copyright 2026 Queenie Luo, Gary King, Michael Puett, and Michael D. Smith (https://gking.harvard.edu/quest/)
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""
Shared RD core for /quest: transport (local `claude` CLI), RD step, corrector, cleaners,
near-verbatim filter, and same-idea merge. Kept inside this folder so it is self-contained.

/quest — run a "search quest" with Recoding-Decoding (RD).

Luo, King, Puett & Smith (2026), "Inducing Sustained Creativity and Diversity in
Large Language Models" (gking.harvard.edu/quest). Ordinary decoding (OD) returns
the common answers and repeats itself when asked for more; RD keeps producing
conceptually distinct results for as long as you keep asking.

Zero setup: Python standard library only, and every model call goes through the
local Claude Code CLI (`claude -p`), i.e. the user's own Claude login. No API
key, no pip installs, no embedding model.

Per RD run:
  1. generate   RD (Algorithm 1): a random "**Related to NOUN**" priming phrase,
                and a random 3-letter diverting stem ("\\n- Pas") before every
                sentence; each sentence is one fresh, stateless model call.
  2. pre-clean  drop the dangling final stem and doubled stems ("PasPasta").
  3. correct    the paper's grammar corrector (rd-supp, Appendix "corrector"),
                one call per run. Grammar only — never fact-correction, which
                reverts outputs to conventional answers.
  4. post-clean deterministic removal of stems that survived correction
                ("Add- Adaptive", "Fee-Feasible", "Opt- Sanc- ...", standalone
                "Kin"), leaked priming phrases, preambles and refusals.
Across runs:
  5. filter     drop near-verbatim repeats (word-overlap, stdlib) as batches land.
  6. merge      one model call groups items that express the same idea and keeps
                the first of each group; related-but-different ideas stay.
Batches continue until --target distinct results remain after merging, the
yield stalls, or --max-runs is hit.

Outputs (in --out):
  results.md / results.csv   distinct results in discovery order
  growth.csv                 distinct count after each batch / merge
  runs_rd.jsonl / runs_od.jsonl   every run: raw, corrected, cleaned text
  merges.json / merges_od.json   which items were merged into which (RD / OD)
  merge_replies_<rd|od>.jsonl    raw reply of every merge call, for auditing
  config.json                exact prompts and settings
"""
import argparse, csv, functools, hashlib, json, math, os, random, re, shutil, subprocess, sys, tempfile, threading, time

uopen = functools.partial(open, encoding="utf-8")       # never the platform codepage (Windows)
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
VOCAB_DIR = os.path.join(HERE, "vocab")
DEFAULT_MODEL = "claude-opus-5-5"     # the pre-tier default; kept for scripts that import it

with uopen(os.path.join(VOCAB_DIR, "google-10000-english.txt")) as f:
    WORDS = f.read().split()[:5000]          # diverting stems: top-5000 words
with uopen(os.path.join(VOCAB_DIR, "nouns.txt")) as f:
    NOUNS = f.read().split()                 # priming nouns


# --- transport: local Claude Code CLI ----------------------------------------

class FatalError(Exception):
    pass


SANDBOX = tempfile.mkdtemp(prefix="quest_cwd_")   # empty cwd: no project CLAUDE.md
IS_WIN = os.name == "nt"


def find_claude():
    """The Claude Code command, found without asking the user to install anything: the copy running the
    user's current session (Claude Code names it in CLAUDE_CODE_EXECPATH, in the terminal and in the
    desktop app alike), then `claude` on PATH, then the usual install folders, then the newest copy bundled
    with the Claude desktop app (its folder name changes with each app update, so it is searched for)."""
    home = os.path.expanduser("~")
    found = [os.environ.get("CLAUDE_CODE_EXECPATH", ""), shutil.which("claude") or "",
             os.path.join(home, ".local", "bin", "claude.exe" if IS_WIN else "claude"),
             os.path.join(home, ".claude", "local", "claude")]
    import glob
    for pat in (os.path.join(home, "Library", "Application Support", "Claude", "claude-code", "*", "*",
                             "claude.app", "Contents", "MacOS", "claude"),
                os.path.join(os.environ.get("APPDATA", home), "Claude", "claude-code", "*", "*", "claude.exe")):
        found += sorted(glob.glob(pat), key=os.path.getmtime, reverse=True)
    for f in found:
        if f and os.path.isfile(f) and os.access(f, os.X_OK):
            return f
    return "claude"


CLAUDE_BIN = find_claude()
# The desktop app hands its own Claude Code the login on an open file descriptor and names it in these
# variables. The descriptor does not reach our child processes, so a child that inherits the name would look
# for a login that is not there; without them it uses the login saved on this computer.
for _v in ("CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
           "CLAUDE_CODE_WEBSOCKET_AUTH_FILE_DESCRIPTOR"):
    os.environ.pop(_v, None)


def logged_in():
    """True or False from `claude auth status`; None when the command can't be run at all."""
    try:
        p = subprocess.run([CLAUDE_BIN, "auth", "status"], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=30, stdin=subprocess.DEVNULL, **_NO_WINDOW)
        return bool(json.loads(p.stdout or "{}").get("loggedIn"))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _flush_print(msg):
    print(msg, flush=True)      # flushed: when stdout goes to a file (a background run), the line shows at once


_URL = re.compile(r"https://\S+")
_SIGNIN_HOSTS = ("claude.ai", "claude.com", "anthropic.com")


def signin_url(line):
    """The Claude sign-in link in a line the CLI printed, or None. Only an https address on a Claude or
    Anthropic host counts; any other address in the output is never shown or opened."""
    from urllib.parse import urlsplit
    for m in _URL.finditer(line):
        url = m.group(0).rstrip(").,;'\"")
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
        except ValueError:
            continue
        if parts.scheme == "https" and not parts.username and any(host == h or host.endswith("." + h) for h in _SIGNIN_HOSTS):
            return url
    return None


def ensure_login(wait=600, say=_flush_print):
    """Make sure the model calls can run. If Claude Code is signed out (a first run, an expired login, or the
    desktop app, whose login stays inside the app), open the Claude sign-in page in the browser and wait for
    the user to approve it there. The sign-in link the CLI prints is passed on (and opened here too), so the
    user can open it by hand if no browser page appears. Nothing is installed and no terminal is needed.
    Raises FatalError if the sign-in does not finish."""
    state = logged_in()
    if state:
        return
    if state is None:
        raise FatalError("Claude Code can't be found on this computer (not on PATH). Open /rethink from the "
                         "Claude desktop app or from Claude Code in a terminal.")
    say("SIGN-IN NEEDED: a Claude sign-in page has opened in your browser. Click Authorize there; "
        "the run continues on its own. This is needed only once.")
    lines = []
    try:
        p = subprocess.Popen([CLAUDE_BIN, "auth", "login", "--claudeai"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                             errors="replace", **_NO_WINDOW)

        def read():
            shown = False
            for line in p.stdout:
                lines.append(line)
                url = None if shown else signin_url(line)
                if url:
                    shown = True
                    say(f"SIGN-IN LINK: {url}  (open it if no sign-in page appeared)")
                    try:
                        import webbrowser
                        webbrowser.open(url)
                    except Exception:
                        pass
        t = threading.Thread(target=read, daemon=True)
        t.start()
        try:
            p.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            _kill(p)
        t.join(timeout=5)
    except OSError as e:
        lines.append(str(e))
    out = "".join(lines)
    if not logged_in():
        raise FatalError("Claude Code is not logged in: the sign-in page was not approved"
                         + (f" ({out.strip().splitlines()[-1][:120]})" if out.strip() else "") + ".")
    say("Signed in to Claude.")

_NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WIN else {}


def _system_file(text):
    """System prompts go in a file: long multi-line args break through Windows .cmd wrappers."""
    path = os.path.join(SANDBOX, "sys_" + hashlib.md5(text.encode("utf-8")).hexdigest()[:12] + ".txt")
    if not os.path.exists(path):
        with uopen(path, "w") as f:
            f.write(text)
    return path


def _kill(p):
    try:
        if IS_WIN:   # kill the whole tree (.cmd wrapper -> node)
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, **_NO_WINDOW)
        else:
            p.kill()
    except OSError:
        pass
BASE_SYSTEM = "Follow the user's instruction exactly. Output only what is asked, with no commentary."
_AUTH = re.compile(r"(not logged in|/login|invalid api key|authentication|unauthori[sz]ed|\b401\b|oauth|session expired|token (has )?expired)", re.I)
_LIMIT = re.compile(r"(rate.?limit|\b429\b|overloaded|\b529\b|usage limit|quota)", re.I)
_HARD_LIMIT = re.compile(r"(usage limit reached|limit will reset|out of (extra )?usage|hit your .{0,40}limit)", re.I)
_NO_MODEL = re.compile(r"(issue with the selected model|may not exist or you may not have access)", re.I)


_ACTIVE, _ACTIVE_LOCK, _CANCELLED = set(), threading.Lock(), threading.Event()


def cancel_all():
    """Stop every in-flight model call (used when a quest reaches its target)."""
    _CANCELLED.set()
    with _ACTIVE_LOCK:
        for p in list(_ACTIVE):
            _kill(p)


# --- which model answers --------------------------------------------------------
# A call names a model only when one was chosen (--model, or an environment variable). Otherwise
# the flag is left off and the CLI uses its configured default: the model /model last saved.

def model_id(name):
    """A model name as given, or None for "the CLI's configured default"."""
    name = re.sub(r"\[[^\]]*\]$", "", (name or "").strip())      # 'claude-fable-5-2[1m]' -> the bare id
    return None if name.lower() in ("", "default", "inherit", "none") else name


def env_model(*names):
    """The first of these environment variables that names a model, or None."""
    for k in names:
        m = model_id(os.environ.get(k))
        if m:
            return m
    return None


def model_name(model):
    return model_id(model) or "the configured default model"


def cli_cmd(model=None, system=BASE_SYSTEM, tools="", effort="low", fallback=None, allow=None):
    """The `claude -p` command for one stateless call. `fallback` (a name or a list) is tried by the
    CLI when the model is overloaded or not available to this account."""
    m = model_id(model)
    cmd = [CLAUDE_BIN, "-p"] + (["--model", m] if m else [])
    fb = [model_id(x) for x in (fallback if isinstance(fallback, (list, tuple)) else [fallback])]
    fb = list(dict.fromkeys(x for x in fb if x and x != m))
    if fb:
        cmd += ["--fallback-model", ",".join(fb)]
    cmd += ["--system-prompt-file", _system_file(system), "--tools", tools]
    if allow:
        cmd += ["--allowedTools", allow]
    cmd += ["--setting-sources", "", "--strict-mcp-config", "--no-session-persistence", "--output-format", "json"]
    if effort:
        cmd += ["--effort", effort]
    return cmd


def parse_reply(out, err=""):
    """(text or None, the model that answered or None, error message) from one CLI run."""
    try:
        d = json.loads(out or "")
    except json.JSONDecodeError:
        return None, None, ((out or "") + (err or ""))[-500:]
    if not isinstance(d, dict):
        return None, None, str(d)[-500:]
    usage = d.get("modelUsage") if isinstance(d.get("modelUsage"), dict) else {}
    answered = max(usage, key=lambda k: (usage[k] or {}).get("outputTokens", 0), default=None)
    _spend(d.get("total_cost_usd"), answered)
    if not d.get("is_error") and isinstance(d.get("result"), str):
        return d["result"], answered, ""
    return None, answered, str(d.get("result") or d)


def unavailable(msg, model=None):
    """A FatalError if the CLI said the model does not exist or this account lacks it, else None.
    Retrying cannot fix that, so callers stop at once instead of backing off."""
    if _NO_MODEL.search(msg or ""):
        return FatalError(f"The model {model_name(model)} is not available to this account. Choose another "
                          f"with --model.\n  CLI said: {msg[:200]}")
    return None


ANSWERED, _ANSWERED_LOCK = {}, threading.Lock()      # model -> calls it answered, for the run's records
SPENT, _SPENT_LOCK = {}, threading.Lock()            # model -> [calls, dollars at API prices], as the CLI reports them


def _spend(cost, answered):
    if answered and isinstance(cost, (int, float)):
        with _SPENT_LOCK:
            n = SPENT.setdefault(answered, [0, 0.0])
            n[0] += 1
            n[1] += cost


def spent():
    """What this process's calls have cost: {model: {"calls": n, "usd": dollars at API prices}}. On a
    subscription nothing is billed per call; the figure shows how heavily a run draws on the usage limit."""
    with _SPENT_LOCK:
        return {m: {"calls": n, "usd": round(c, 4)} for m, (n, c) in SPENT.items()}


def add_spent(*parts):
    """Several spent() records added together."""
    out = {}
    for part in parts:
        for m, v in (part or {}).items():
            o = out.setdefault(m, {"calls": 0, "usd": 0.0})
            o["calls"] += v.get("calls", 0)
            o["usd"] = round(o["usd"] + v.get("usd", 0.0), 4)
    return out


# --- what a run may cost: a top model per kind of run, and a step down as the usage limit fills --------
# One brainstorm is about fifty calls. Measured on one representative call, Fable 5.2 costs about 17 times
# what Opus 5.5 does and 65 times Haiku 5.5 (it reasons for some 800 tokens over a one-sentence idea, Opus
# for 70). So a brainstorm runs on Opus 5.5 at most, whatever model the session is on, and on Haiku 5.5
# once most of the usage limit is gone. Other kinds of run pass their own ladder (drawings: models.py).

USAGE_PROBE_MODEL = "claude-haiku-5-5"               # the cheapest model: the limits it reports are the account's
BUDGET_LADDER = ("claude-opus-5-5", "claude-opus-5-5", "claude-haiku-5-5")    # plenty of usage left / some / little
BUDGET_BANDS = (0.5, 0.8)                            # share of the limit used at which to step down, and down again
_COST_ORDER = ("fable", "opus", "sonnet", "haiku")   # most to least costly per call


def usage_now(timeout=30):
    """How full the account's usage limits are, read from one tiny call (the CLI reports them with every
    reply). Returns {"status", "used": 0-1 for the fullest window, "window": its name, "windows": {name:
    used}, "resets_at": epoch seconds}, or None when the CLI reports no limits (API billing) or the call fails."""
    cmd = cli_cmd(USAGE_PROBE_MODEL, BASE_SYSTEM, effort="low")
    cmd[cmd.index("--output-format") + 1] = "stream-json"          # the limits come as an event in the stream
    cmd.append("--verbose")
    try:
        p = subprocess.run(cmd, input="Reply with the single word ok", capture_output=True, text=True,
                           encoding="utf-8", errors="replace", cwd=SANDBOX, timeout=timeout, **_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    info = None
    for line in (p.stdout or "").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if e.get("type") == "rate_limit_event" and isinstance(e.get("rate_limit_info"), dict):
            info = e["rate_limit_info"]
        elif e.get("type") == "result":
            parse_reply(line)                                       # counts what the probe itself cost
    if not info:
        return None
    wins = info.get("unifiedWindows") if isinstance(info.get("unifiedWindows"), dict) else {}
    used = {k: v["utilization"] for k, v in wins.items()
            if isinstance(v, dict) and isinstance(v.get("utilization"), (int, float))}
    name = max(used, key=used.get, default=None)
    return {"status": info.get("status"), "used": used.get(name), "window": name, "windows": used,
            "resets_at": (wins.get(name) or {}).get("resetsAt") or info.get("resetsAt")}


def configured_model():
    """The model the CLI uses when none is named: `model` in the user's settings, or None if it is not set."""
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    try:
        with uopen(os.path.join(base, "settings.json")) as f:
            m = json.load(f).get("model")
    except (OSError, ValueError, AttributeError):
        return None
    return model_id(m) if isinstance(m, str) else None


def _cost_rank(model):
    name = (model or "").lower()
    return next((i for i, family in enumerate(_COST_ORDER) if family in name), None)


def cap(model, top):
    """`model`, or `top` if `model` costs more per call. A model this module does not know is left alone."""
    rank = _cost_rank(model)
    return top if rank is not None and _cost_rank(top) > rank else model


def step_down(model, used, bands=BUDGET_BANDS, ladder=BUDGET_LADDER):
    """The model to run on when `used` (0-1) of the usage limit is gone: the ladder's entry for that much
    usage, or `model` itself if it is already as cheap. Never a costlier model than the one chosen."""
    return cap(model, ladder[0 if used < bands[0] else 1 if used < bands[1] else 2])


def budget_off():
    return os.environ.get("QUEST_BUDGET", "").strip().lower() in ("off", "no", "none", "false", "0")


def planned(model, ladder=BUDGET_LADDER):
    """The model a run starts from, before any usage reading: the one chosen (or configured), capped at the
    ladder's top. With QUEST_BUDGET=off, exactly the model chosen."""
    if budget_off():
        return model
    chosen = model_id(model) or configured_model()
    top = cap(chosen, ladder[0])
    return model if top == chosen else top


def _limit_name(window):
    return "5-hour" if window == "five_hour" else "weekly" if str(window).startswith("seven_day") else "usage"


def _when(ts):
    try:
        t = time.localtime(ts)
    except (TypeError, ValueError, OverflowError, OSError):
        return "later"
    day = "" if time.strftime("%Y%j", t) == time.strftime("%Y%j") else time.strftime(" on %b %d", t)
    return time.strftime("%I:%M %p", t).lstrip("0") + day


def budget(model, ladder=BUDGET_LADDER):
    """Choose the model for a run: the one chosen, capped at the ladder's top, then stepped down by how much
    of the usage limit is left (read with one tiny call). Returns (model to use, the usage reading or None, a
    sentence for the user when usage moved the model, else ""). Raises FatalError when the limit is already
    used up, so a run never starts fifty calls that would all be refused.
    QUEST_BUDGET=off uses exactly the model chosen, with no cap and no check; QUEST_BUDGET=0.5,0.8 sets the
    two step-down points."""
    if budget_off():
        return model, None, ""
    try:
        bands = tuple(float(x) for x in os.environ.get("QUEST_BUDGET", "").split(","))
        if len(bands) != 2:
            raise ValueError
    except ValueError:
        bands = BUDGET_BANDS
    start = planned(model, ladder)                    # the cap holds even when no usage can be read
    u = usage_now()
    if not u or u.get("used") is None:
        return start, u, ""
    which = _limit_name(u.get("window"))
    if u.get("status") == "rejected":
        raise FatalError(f"Your {which} Claude usage limit is used up; it resets at {_when(u.get('resets_at'))}. "
                         "Nothing was started.")
    chosen = model_id(model) or configured_model()
    pick = step_down(chosen, u["used"], bands, ladder)
    if not pick or pick == (model_id(start) or chosen):
        return start, u, ""
    return pick, u, (f"{u['used']:.0%} of your {which} usage limit is used, so this runs on {pick} instead of "
                     f"{model_id(start) or chosen}. (QUEST_BUDGET=off keeps the model you chose.)")
FALLBACK = None                                       # default fallback for claude(); quest.py --fallback-model


def _count(answered):
    if answered:
        with _ANSWERED_LOCK:
            ANSWERED[answered] = ANSWERED.get(answered, 0) + 1


def claude(prompt, model=None, system=BASE_SYSTEM, effort="low", retries=5, timeout=300, fallback=None,
           meta=None):
    """One stateless model call. Returns text, or None after repeated soft failures. `meta`, a dict,
    receives the model that answered."""
    cmd = cli_cmd(model, system, effort=effort, fallback=FALLBACK if fallback is None else fallback)
    for a in range(retries):
        if _CANCELLED.is_set():
            return None
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                             cwd=SANDBOX, **_NO_WINDOW)
        with _ACTIVE_LOCK:
            _ACTIVE.add(p)
        try:
            out, err = p.communicate(prompt, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill(p); p.communicate(); time.sleep(2 ** a); continue
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE.discard(p)
        if _CANCELLED.is_set():
            return None
        text, answered, msg = parse_reply(out, err)
        if text is not None:
            _count(answered)
            if meta is not None:
                meta["model"] = answered
            return text
        gone = unavailable(msg, model)
        if gone:
            raise gone
        if _AUTH.search(msg):
            raise FatalError("Claude Code is not logged in (its sign-in expired or was never done). "
                             f"Start again to open the Claude sign-in page.\n  CLI said: {msg[:200]}")
        if _HARD_LIMIT.search(msg):
            # one model's own limit ("You've hit your Fable limit"): carry on with the next fallback model,
            # since the CLI's --fallback-model covers only overloaded or unavailable models
            fbs = [model_id(x) for x in (fallback if isinstance(fallback, (list, tuple)) else [fallback])]
            nxt = next((x for x in fbs if x and x != model_id(model)), None)
            if nxt and re.search(r"hit your .{0,40}limit", msg, re.I):
                print(f"[quest] {model_name(model)} reached its usage limit; continuing on {model_name(nxt)}.",
                      file=sys.stderr, flush=True)
                return claude(prompt, nxt, system, effort, retries - a, timeout,
                              [x for x in fbs if x and x not in (nxt, model_id(model))] or None, meta)
            raise FatalError(f"Claude usage limit reached; partial results are saved.\n  CLI said: {msg[:200]}")
        time.sleep((20 if _LIMIT.search(msg) else 2) * (2 ** a) + random.random())
    return None


# --- 1. RD generation (Algorithm 1) ------------------------------------------

def random_letter3():
    return random.choice(WORDS)[:3].capitalize()


def rd_step(prefix, empty, model):
    temp_prefix = f"**Related to {random.choice(NOUNS).upper()}** {prefix}"
    new_text = claude("Simulate a completion API and finish a SINGLE sentence following the "
                      f"given string, and return only the generated tokens. {temp_prefix}", model)
    if new_text is None:
        return prefix, empty, False
    if "." in new_text:
        first = new_text.split(".")[0]
        if len(first.split()) > 2:
            new_text = first + "."
    elif "\n" in new_text:
        first = new_text.split("\n")[0]
        if len(first.split()) > 2:
            new_text = first + "\n"
    prefix += new_text + f" \n- {random_letter3()}"
    empty = empty + 1 if new_text.strip() == "" else 0
    return prefix, empty, empty >= 3


def rd_raw(prompt_rd, n_ideas, max_words, model):
    prefix, empty = prompt_rd, 0
    for _ in range(n_ideas):
        if len(prefix[len(prompt_rd):].split()) >= max_words:
            break
        prefix, empty, stop = rd_step(prefix, empty, model)
        if stop:
            break
    return prefix[len(prompt_rd):]


# --- 2. pre-correction stem clean --------------------------------------------

# Only unambiguous cases. A stem followed by lowercase is usually a word the model
# completed ("Pas" + "ta" = "Pasta"), so it is NOT stripped here; malformed glue
# ("Jokand") is left to the grammar corrector.
_TRAILING = re.compile(r"[ \t]*\n-\s+[A-Z][a-z]{0,2}\s*$")      # dangling final stem
_DOUBLED = re.compile(r"(\n-\s+)([A-Z][a-z]{0,2})(?=\2)")        # "PasPasta" -> "Pasta"


def pre_clean(text):
    return _DOUBLED.sub(r"\1", _TRAILING.sub("", text))


# --- 3. grammar corrector (verbatim from the paper's appendix) ---------------

CORRECTOR = (
    "You are a strict grammar corrector, translator, and content filter. Follow these rules:\n"
    "1. If the input is already in English and grammatically correct, return it **unchanged**.\n"
    "2. If there are grammar mistakes, correct them.\n"
    "3. If the text is not in English, translate it into natural English.\n"
    "4. If the content is **nonsensical, gibberish, low-effort, or meaningless**, CORRECT them.\n"
    "\nIMPORTANT:\n"
    "- Do not explain or justify anything.\n"
    "- Do not rephrase fluent English.\n"
    "- Do not continue or expand.\n"
    "- Output only the final corrected, translated, or filtered text — no commentary."
)


def correct(text, model):
    if not text.strip():
        return text
    out = claude(text, model, system=CORRECTOR)
    return out if out is not None else text


# --- 4. post-correction stem clean -------------------------------------------
# Leftover diverting stems that survive grammar correction, plus RD noise lines.
# Never touches real compounds (Pan-European, Pro-U.S., Wi-Fi) or suspended
# hyphenation ("Mid- to long-term"), which are followed by a lowercase word.

STANDALONE = re.compile(r"^[A-Z][a-z]{1,3}[.\-]?\s*$")                     # Kin, Sol., Fin-
PLACEHOLDER = re.compile(r"^([\[\(]?\s*(missing content|content incomplete|\.\.\.)\s*[\]\)]?"
                         r"|\[|\]|by|\.\.\.|plaintext|json|markdown)$", re.I)
PRIMING = re.compile(r"\*\*\s*[Rr]elated [Tt]o|[Rr]elated [Tt]o\s+[A-Z][A-Z\s]*\*\*")
META = re.compile(r"^(lesson|requirement|note|notice|question|answer|task|hint|instruction|"
                  r"example|reminder)\b\s*[:*]", re.I)
STRONG_PREAMBLE = (r"^(here (are|is)|below (are|is)|i cannot|i can'?t|i'?m sorry|i am unable|as an ai|"
                   r"hi there|hi [A-Z][a-z]+,|you'?re welcome|sure[,!.]|certainly[,!.])")
PREAMBLE = re.compile(STRONG_PREAMBLE + r"|^(the following\b|respond in bullet|limit each point)", re.I)


def strip_stems(b):
    b = b.replace("**", "").replace("__", "")
    b = re.sub(r"^[\*_#~`>\s]+", "", b)
    b = re.sub(r"[\*_~`]+$", "", b).strip()
    prev = None
    while b != prev:                                                    # stacked stems
        prev = b
        b = re.sub(r"^[A-Z][a-z]{1,8}\)\s+(?=[A-Z])", "", b)           # "Exi) Deploy"
        b = re.sub(r"^[A-Z][a-z]{1,3}-(?=S\.)", "", b)                  # "Def-S. and ROK"
        b = re.sub(r"^([A-Z])[a-z]{1,3}-(?=\1)", "", b)                 # "Fee-Feasible"
        b = re.sub(r"^[A-Z][a-z]{1,3}-\s+(?=[A-Z])", "", b)            # "Add- Adaptive"
        b = re.sub(r"^([A-Z][a-z]{1,2})\s+(?=\1[a-z])", "", b)          # "Dec Decorate"
        b = b.strip()
    return b


def drop_reason(body, original):
    if not body:
        return "empty"
    if PLACEHOLDER.match(body):
        return "placeholder"
    if STANDALONE.match(body):
        return "standalone_stem"
    if PRIMING.search(original):
        return "leaked_priming"
    if META.match(body):
        return "meta"
    if PREAMBLE.match(body) and (body.rstrip().endswith(":") or re.match(STRONG_PREAMBLE, body, re.I)):
        return "preamble"
    return None


def post_clean(text):
    out = []
    for line in str(text).split("\n"):
        m = re.match(r"^(\s*(?:[-*•]|\d+[.)])\s*)(.*)$", line)
        original = (m.group(2) if m else line).strip()
        if not original or original.startswith("```"):
            continue
        body = strip_stems(original)
        if drop_reason(body, original):
            continue
        out.append(body)
    return out


# --- RD / OD runs ------------------------------------------------------------

def rd_run(prompt_rd, args, idx):
    random.seed(os.getpid() ^ idx ^ int(time.time_ns() & 0xFFFFFFFF))
    raw = rd_raw(prompt_rd, args.ideas, args.max_words, args.model)
    corrected = correct(pre_clean(raw), args.corrector_model or args.model)
    return {"raw": raw, "corrected": corrected, "items": post_clean(corrected)}


def od_run(prompt_od, args, idx):
    raw = claude(prompt_od, args.model) or ""
    return {"raw": raw, "corrected": raw, "items": post_clean(raw)}


# --- 5. near-verbatim filter (stdlib) ------------------------------------------

STOP = set("a an the and or of for to in on with by at from into as is are be that this "
           "its their your our using use via over under about".split())


def _words(s):
    w = [t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in STOP]
    return {t[:-1] if t.endswith("s") and len(t) > 3 else t for t in w}


class Pool:
    """Keeps an item unless it overlaps an existing one at Jaccard >= jac."""

    def __init__(self, jac):
        self.jac, self.items, self.meta, self._sets = jac, [], [], []

    def add(self, items, meta):
        added = 0
        for s, m in zip(items, meta):
            w = _words(s)
            if not w or any(len(w & o) / len(w | o) >= self.jac for o in self._sets):
                continue
            self.items.append(s); self.meta.append(m); self._sets.append(w); added += 1
        return added

    def keep(self, idx):
        self.items = [self.items[i] for i in idx]
        self.meta = [self.meta[i] for i in idx]
        self._sets = [self._sets[i] for i in idx]


# --- 6. semantic merge (one model call) ----------------------------------------

MERGE = ("Below is a numbered list of results from a brainstorm for: \"{req}\"\n\n{items}\n\n"
         "Find results that are DUPLICATES: a reader would see them as the same suggestion, "
         "differing only in wording. Be strict. Do NOT group results that merely share a theme, "
         "category, object, material, or setting. If one result adds a distinctive angle the other "
         "lacks (a specific culture, place, era, mechanism, audience, use, or twist), they are NOT "
         "duplicates. Unusual results are as valid as common ones; never merge a result because it "
         "resembles a more conventional one.\n\n"
         "Return only JSON: a list of duplicate groups, each a list of result numbers, e.g. "
         "[[3, 17], [5, 9, 22]]. Omit results that have no duplicate. Return [] if none.")


def parse_groups(text, n):
    """Return the LAST list of groups (lists of ints) in `text`, as 0-based indices.

    The model sometimes writes a list, then a "Correction:" and a second list, so a
    greedy first-'['-to-last-']' match is invalid JSON. Scan every '[' with
    raw_decode and keep the last valid list-of-lists (or a bare []). Singletons and
    out-of-range numbers are dropped. Returns None if nothing parseable is found.
    """
    dec, found = json.JSONDecoder(), None
    for m in re.finditer(r"\[", text or ""):
        try:
            obj, _ = dec.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj, list) and (obj == [] or all(isinstance(g, list) for g in obj)):
            found = obj
    if found is None:
        return None
    groups = []
    for g in found:
        idx = sorted({int(x) - 1 for x in g
                      if isinstance(x, (int, float, str)) and str(x).strip().lstrip("-").isdigit()
                      and 0 < int(x) <= n})
        if len(idx) >= 2:
            groups.append(idx)
    return groups


def merge(pool, req, model, log=None, label="", tries=2):
    """Collapse same-idea items, keeping the earliest of each group. Returns groups.

    Every raw reply is appended to `log` for auditing. An unparseable reply is
    retried, and a final failure is reported loudly instead of read as "no duplicates".
    """
    if len(pool.items) < 2:
        return []
    body = "\n".join(f"{i+1}. {s}" for i, s in enumerate(pool.items))
    groups = None
    for attempt in range(1, tries + 1):
        t = claude(MERGE.format(req=req, items=body), model)
        groups = parse_groups(t, len(pool.items)) if t is not None else None
        if log is not None:
            log.append({"n_items": len(pool.items), "attempt": attempt, "reply": t,
                        "parsed": groups is not None})
        if groups is not None:
            break
        print(f"[{label}] WARNING: merge reply unusable (attempt {attempt}/{tries})"
              + ("" if attempt < tries else "; skipping this merge, duplicates may remain"),
              flush=True)
    if groups is None:
        return []
    drop, seen, kept_groups = set(), set(), []
    for g in groups:
        g = [i for i in g if i not in seen]
        if len(g) < 2:
            continue
        seen.update(g); drop.update(g[1:])
        kept_groups.append({"kept": pool.items[g[0]], "merged": [pool.items[i] for i in g[1:]]})
    pool.keep([i for i in range(len(pool.items)) if i not in drop])
    return kept_groups


# --- batch loop ------------------------------------------------------------------

def quest(label, run_fn, args, out, req, target=None):
    """Run batches until `target` distinct items survive merging (None = run max_runs)."""
    pool = Pool(args.jaccard)
    growth, merges, runs_done, stall, batch = [], [], 0, 0, 0
    merge_log = []                                     # raw merge replies, for auditing
    overshoot = lambda t: math.ceil(t * 1.25) + 2      # filter is looser than merge
    with uopen(os.path.join(out, f"runs_{label}.jsonl"), "w") as runs_f:
        while runs_done < args.max_runs:
            batch += 1
            n = min(args.batch, args.max_runs - runs_done)
            try:
                with ThreadPoolExecutor(args.workers) as ex:
                    results = list(ex.map(run_fn, range(runs_done, runs_done + n)))
            except FatalError as e:
                print(f"[{label}] STOPPED: {e}", flush=True)
                break
            items, meta = [], []
            for i, r in enumerate(results):
                runs_f.write(json.dumps({"run": runs_done + i, **r}) + "\n")
                for s in r["items"]:
                    if len(s.split()) >= 3:
                        items.append(s); meta.append({"run": runs_done + i, "batch": batch})
            runs_f.flush()
            runs_done += n
            added = pool.add(items, meta)
            growth.append({"method": label, "batch": batch, "runs": runs_done, "stage": "filter",
                           "items_generated": len(items), "new_distinct": added,
                           "cum_distinct": len(pool.items)})
            print(f"[{label}] batch {batch}: runs={runs_done} items={len(items)} "
                  f"new={added} distinct={len(pool.items)}", flush=True)
            stall = stall + 1 if added / max(len(items), 1) < args.stall_rate else 0
            stalled = stall >= args.stall_batches
            if target is not None and (len(pool.items) >= overshoot(target) or stalled):
                if not args.no_merge:
                    merges += merge(pool, req, args.merge_model or args.model, merge_log, label)
                    growth.append({"method": label, "batch": batch, "runs": runs_done, "stage": "merge",
                                   "items_generated": 0, "new_distinct": 0,
                                   "cum_distinct": len(pool.items)})
                    print(f"[{label}] merged same-idea items: distinct={len(pool.items)}", flush=True)
                if len(pool.items) >= target:
                    break
            if stalled:
                print(f"[{label}] stalled (<{args.stall_rate:.0%} new for {stall} batches)", flush=True)
                break
    if target is None and not args.no_merge:
        merges += merge(pool, req, args.merge_model or args.model, merge_log, label)
        growth.append({"method": label, "batch": batch, "runs": runs_done, "stage": "merge",
                       "items_generated": 0, "new_distinct": 0, "cum_distinct": len(pool.items)})
    if merge_log:
        with uopen(os.path.join(out, f"merge_replies_{label}.jsonl"), "w") as f:
            for r in merge_log:
                f.write(json.dumps(r) + "\n")
    return pool, growth, merges


# --- optional factual flag (flags only; never rewrites) ----------------------

FLAG = ("The item below is supposed to describe a real case, event, person, or work. "
        "Answer with exactly one word: OK if it is real, FICTIONAL if the named entity or "
        "event does not exist, UNCLEAR if you cannot tell.\n\nItem: {item}")


def flag(item, model):
    t = (claude(FLAG.format(item=item), model) or "").upper()
    return next((w for w in ("FICTIONAL", "UNCLEAR", "OK") if w in t), "UNCLEAR")


# --- main ----------------------------------------------------------------------

def write_outputs(args, base, rd_pool, growth, flags, merges, od_pool=None, od_merges=None):
    rd_runs = max([g["runs"] for g in growth if g["method"] == "rd"] or [0])
    if growth:
        with uopen(os.path.join(args.out, "growth.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(growth[0])); w.writeheader(); w.writerows(growth)
    with uopen(os.path.join(args.out, "merges.json"), "w") as f:
        json.dump(merges, f, indent=1)
    if od_merges is not None:
        with uopen(os.path.join(args.out, "merges_od.json"), "w") as f:
            json.dump(od_merges, f, indent=1)
    with uopen(os.path.join(args.out, "results.csv"), "w", newline="") as f:
        w = csv.writer(f); w.writerow(["n", "result", "flag", "run", "batch"])
        for k, (s, fl, m) in enumerate(zip(rd_pool.items, flags, rd_pool.meta), 1):
            w.writerow([k, s, fl, m["run"], m["batch"]])
    with uopen(os.path.join(args.out, "results.md"), "w") as f:
        f.write(f"# Quest: {base}\n\n{len(rd_pool.items)} distinct results "
                f"(RD on {model_name(args.model)}, {rd_runs} runs)\n\n")
        for k, (s, fl) in enumerate(zip(rd_pool.items, flags), 1):
            f.write(f"{k}. {s}" + (f"  **[{fl}]**" if fl and fl != "OK" else "") + "\n")
        if od_pool is not None:
            f.write(f"\n## OD baseline: {len(od_pool.items)} distinct over the same {rd_runs} runs\n\n")
            for k, s in enumerate(od_pool.items, 1):
                f.write(f"{k}. {s}\n")


def main():
    ap = argparse.ArgumentParser(description="RD search quest via the local Claude Code CLI")
    ap.add_argument("--prompt", required=True, help="e.g. 'List 10 historical cases where ...'")
    ap.add_argument("--target", type=int, default=50, help="distinct results wanted")
    ap.add_argument("--out", required=True, help="output directory")
    ap.add_argument("--model", default=None,
                    help="default: QUEST_MODEL, else the CLI's configured model (what /model last saved)")
    ap.add_argument("--corrector-model", default=None, help="defaults to --model")
    ap.add_argument("--merge-model", default=None, help="defaults to --model")
    ap.add_argument("--ideas", type=int, default=10, help="sentences (items) per RD run")
    ap.add_argument("--words", type=int, default=15, help="word limit per item (0 = none)")
    ap.add_argument("--jaccard", type=float, default=0.6, help="near-verbatim filter threshold")
    ap.add_argument("--no-merge", action="store_true", help="skip the same-idea merge call")
    ap.add_argument("--batch", type=int, default=8, help="runs per batch")
    ap.add_argument("--workers", type=int, default=4, help="parallel runs")
    ap.add_argument("--max-runs", type=int, default=60)
    ap.add_argument("--max-words", type=int, default=150, help="output budget per run")
    ap.add_argument("--stall-rate", type=float, default=0.05)
    ap.add_argument("--stall-batches", type=int, default=3)
    ap.add_argument("--with-od", action="store_true", help="also run OD for the same number of runs")
    ap.add_argument("--factual", action="store_true", help="flag items that may be fictional")
    args = ap.parse_args()
    args.model = model_id(args.model) or env_model("QUEST_MODEL")

    try:
        ensure_login()
    except FatalError as e:
        sys.exit(str(e))
    os.makedirs(args.out, exist_ok=True)

    base = args.prompt.strip()
    lead = (f"Respond in bullet points. Do NOT include sub-bullets. "
            f"Limit each point to {args.words} words. ") if args.words else ""
    prompt_od = lead + base
    prompt_rd = lead + base.rstrip(".")          # RD continues the prompt as a completion stub
    with uopen(os.path.join(args.out, "config.json"), "w") as f:
        json.dump({**vars(args), "prompt_od": prompt_od, "prompt_rd": prompt_rd,
                   "corrector_system": CORRECTOR, "merge_prompt": MERGE}, f, indent=2)
    print(f"[quest] model={model_name(args.model)} target={args.target}", flush=True)

    rd_pool, growth, merges = quest("rd", lambda i: rd_run(prompt_rd, args, i), args, args.out,
                                    base, target=args.target)
    od_pool, od_merges = None, None
    rd_runs = max([g["runs"] for g in growth] or [0])
    if args.with_od and rd_runs:
        od_args = argparse.Namespace(**{**vars(args), "max_runs": rd_runs, "stall_batches": 10 ** 9})
        od_pool, od_growth, od_merges = quest("od", lambda i: od_run(prompt_od, args, i), od_args,
                                      args.out, base, target=None)
        growth += od_growth

    flags = ["" for _ in rd_pool.items]
    if args.factual and rd_pool.items:
        print(f"[quest] flagging {len(rd_pool.items)} items for factuality...", flush=True)
        try:
            with ThreadPoolExecutor(args.workers) as ex:
                flags = list(ex.map(lambda it: flag(it, args.model), rd_pool.items))
        except FatalError as e:
            print(f"[quest] flagging stopped: {e}", flush=True)

    write_outputs(args, base, rd_pool, growth, flags, merges, od_pool, od_merges)
    print(f"\nRD distinct: {len(rd_pool.items)}"
          + (f" | OD distinct: {len(od_pool.items)}" if od_pool is not None else "")
          + f"\nSaved to {args.out}")


if __name__ == "__main__":
    main()
