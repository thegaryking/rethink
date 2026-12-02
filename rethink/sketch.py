#!/usr/bin/env python3
"""/rethink for ideas with a visible form (a dossier with display "sketch"):
design brainstorm → select 30 → rate all of them → draw the 20 best rated → labelled, scored gallery.

  scope    quest.py brainstorms (10 obvious + 30 divergent); one editorial call keeps 30 distinct designs
           and names each.
  rate     the four judges of the brief's framework (creative by default: appeal, relevance, surprise,
           novelty; or practical) score every kept design, all four in one call per design. No search:
           the judges go on their own knowledge of the field. Scores live in ratings.json.
  draw     the 20 best by total (plus the author's current design) are drawn as SVG line sketches, in
           bounded parallel workers within a shared time budget.
  report   gallery.html (cards in rank order with their scores) and rethink_report.md (every design,
           drawn or not, with its scores).
  serve    the sketchbook page (sketch_workspace.py + sketchbook.html), which runs the four steps.

Models (models.py): brainstorm and selection on the main model, ratings on the judge model, drawings on
the draw model. The brainstorm is the sibling quest engine, unchanged.
"""
import argparse
import functools
import hashlib
import html
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager

HERE = os.path.dirname(os.path.abspath(__file__))
QUEST_DIR = os.path.join(HERE, "engine")   # a copy of /quest shipped inside, so the two can never mismatch
_spec = importlib.util.spec_from_file_location("rd_core", os.path.join(QUEST_DIR, "rd_core.py"))
Q = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(Q)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import frameworks as F      # the rating frameworks: criteria and rubrics
import models as M          # which model runs each stage
import page_parts as P      # page helpers (here: can the user's browser reach this machine?)
uopen = Q.uopen
KEEP_N = 30             # designs kept from the brainstorm; every one is rated
DRAW_N = 20             # the best rated of those are drawn
DRAW_DEADLINE = 175.0  # five seconds reserved for cleanup within the three-minute target
RATE_DEADLINE = 90.0   # shared budget for the ratings: one short call per design
MAX_WORKERS = 8
MIN_WORDS = 6
_LOCK = threading.Lock()


@functools.lru_cache(maxsize=1)
def default_workers():
    """Bound CLI processes by physical memory as well as CPU count."""
    try:
        if sys.platform == "darwin":
            memory = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=2))
        else:
            memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        memory_gb = memory / 2**30
        cap = 4 if memory_gb <= 8 else (6 if memory_gb <= 16 else 8)
    except (OSError, ValueError, subprocess.SubprocessError):
        cap = 4
    return max(1, min(cap, os.cpu_count() or 4))


def jload(path, default=None):
    try:
        with uopen(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_text(path, text):
    path = os.fspath(path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".rethink-", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def jsave(path, obj):
    save_text(path, json.dumps(obj, ensure_ascii=False, indent=1) + "\n")


class ModelError(RuntimeError):
    pass


class ProviderUnavailable(ModelError):
    pass


def model_text(prompt, system=Q.BASE_SYSTEM, effort="low", deadline=None, timeout=60, tier="main", meta=None):
    """One stateless, tool-free call on a model tier (models.py); no hidden retries or backoff beyond the
    shared deadline. `meta`, a dict, receives the model that answered."""
    left = timeout if deadline is None else min(timeout, deadline - time.monotonic())
    if left <= 0:
        raise ModelError("Drawing time budget reached; retry unfinished drawings.")
    model, fallback = M.tier(Q, tier)
    cmd = Q.cli_cmd(model, system, effort=effort, fallback=fallback)
    options = dict(Q._NO_WINDOW)
    if os.name != "nt":
        options["start_new_session"] = True
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace", cwd=Q.SANDBOX, **options)
    except OSError as e:
        raise ModelError(f"Could not start the Claude CLI: {e}") from e
    try:
        out, err = p.communicate(prompt, timeout=left)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "nt":
                Q._kill(p)
            else:
                os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.communicate()
        raise ModelError("Model call timed out; retry unfinished drawings.")
    text, answered, message = Q.parse_reply(out, err)
    if text is None or p.returncode:
        message = message or "Model call failed"
        if M.limit_hit(message) and M.switch_on_limit(Q, tier, model, fallback, message):
            return model_text(prompt, system, effort, deadline, timeout, tier, meta)   # now on the fallback
        # a usage limit, a login problem or a model this account lacks will fail every queued call the same way
        if Q.unavailable(message, model) or re.search(
                r"hit your .*limit|usage limit|quota|rate.?limit|not logged in|unauthori[sz]ed|"
                r"authentication|invalid api key|out of .*usage|\b429\b", message, re.I):
            raise ProviderUnavailable(message[:240])
        raise ModelError(message[:240])
    if meta is not None:
        meta["model"] = answered
    return text


def parse_json(text, want=(dict, list)):
    """Largest top-level JSON value of the wanted type in a model reply, or None."""
    dec, found, best, pos = json.JSONDecoder(), None, -1, 0
    text = text or ""
    while True:
        m = re.compile(r"[\[{]").search(text, pos)
        if not m:
            return found
        try:
            obj, end = dec.raw_decode(text, m.start())
        except ValueError:
            pos = m.start() + 1; continue
        if isinstance(obj, want) and end - m.start() >= best:
            found, best = obj, end - m.start()
        pos = end


def no_periods(t):
    """quest.py ends each RD item at the first '.', so abbreviations and decimals in the prompt
    ('c. 550', '1.78x') get copied into items and cut them off. Rewrite them without periods."""
    t = re.sub(r"\bc\.\s*(?=\d)", "circa ", t)
    t = re.sub(r"\b(?:vs|cf|ca)\.\s*", lambda m: {"vs": "versus ", "cf": "compare ", "ca": "circa "}[m.group(0)[:2].lower()], t)
    t = re.sub(r"\b(?:e\.g|i\.e)\.\s*", "for example ", t)
    t = re.sub(r"\b(Ch|ch|No|no|pp|p|vol|Vol)\.\s*(?=\d)", r"\1 ", t)
    t = re.sub(r"(\d)\.(\d)", r"\1·\2", t)
    return t



def audience(d):
    return d.get("home_audience") or d.get("home_field", "")


def rq_text(d):
    return d.get("brief") or d.get("summary", "")


def requirements_text(d):
    return "\n".join(f"[{e.get('id', '')}] {e['text']}" for e in d.get("requirements", []))


def setup(a):
    d = jload(os.path.join(a.out, "dossier.json"))
    if not d:
        raise ValueError("dossier.json missing: write the design brief first.")
    return d, os.path.abspath(a.out)


def valid_id(cid):
    return bool(re.fullmatch(r"ORIG|Q\d{1,5}", str(cid)))


def clean_label(label, fallback="Design sketch"):
    if isinstance(label, str):
        label = " ".join(re.sub(r"[<>\n\r]", " ", label).strip(" .:;\"'").split())
        if 1 < len(label.split()) <= 6 and len(label) <= 64:
            return label
    return fallback


def fallback_label(text):
    words = re.sub(r"^[Aa]n?\s+", "", text).split()
    return " ".join(words[:5]).strip(" .,:;") or "Design sketch"


def ordered(cands):
    return sorted(cands, key=lambda c: (c["id"] == "ORIG", c.get("priority", 99999), c["id"]))


def subject(d):
    """What the user asked to have designed, in their own words (the dossier's `query`), else the brief. It
    leads the brainstorm, the selection and every drawing, so each of them stays on the thing requested."""
    return " ".join((d.get("query") or "").split()) or rq_text(d)


def scope_prompt(d):
    asked = f"User request: {subject(d).rstrip('.')}. " if subject(d) != rq_text(d) else ""
    return no_periods(
        asked + f"Design brief: {rq_text(d)}. Requirements: {requirements_text(d)}. "
        f"Constraints: {d.get('constraints', '')}. Design field: {d['home_field']}. "
        f"Target audience: {audience(d)}. What other, more impactful and perhaps surprising designs "
        "could answer this brief? Each idea must be a design of exactly what was requested, never some "
        "other object standing in for it, with a visibly different layout, silhouette, structure or "
        "defining detail, described so it can be drawn as a line drawing")


SELECT = """Select {n} designs for this brief. This is one editorial selection, with no scores or judges.
User request: {query}
Brief: {brief}
Audience: {audience}
Requirements:
{requirements}
Constraints: {constraints}

{items}

Choose exactly {n} different IDs. Favor designs that answer the brief and satisfy its requirements,
then a wide range of visibly distinct silhouettes, structures and defining details. Color or fabric
alone does not make a new line drawing. Exclude advice, commentary, fragments, and anything that is not a
design of what the user requested: an object that only stands for it (a notebook, a machine, a building in
place of a web page) is not a design of it. Return the chosen IDs in preference order. Do not research
existing work or claim verified novelty. Use only the candidate IDs supplied above.
Give EVERY selected design a unique, concise 2–5 word label naming its defining visual feature and
object, such as "Mermaid dress", "Scalloped collar shirt", "Side-tie blouse". Avoid generic labels,
marketing language and truncated descriptions. Return only JSON in this shape:
{{"selected": [{{"id": "Q001", "label": "Scalloped collar shirt"}}]}}"""


def candidate_pool(work, d):
    st = jload(os.path.join(work, "quests", "scope", "state.json"), {})
    old = jload(os.path.join(work, "candidates.json"), [])
    known = jload(os.path.join(work, "pool.json"), []) + old + [v for c in old for v in c.get("variants", [])]
    mapping = {c["question"]: c["id"] for c in known if c.get("id") != "ORIG" and valid_id(c.get("id"))}
    next_id = max([int(v[1:]) for v in mapping.values()] or [0])
    items = [(s, "OD") for s in st.get("od_items", [])] + [(s, "RD") for s in st.get("items", [])]
    if not items:
        items = [(c["question"], c.get("method", "saved")) for c in known if c.get("id") != "ORIG"]
    pool, seen = [], set()
    for text, method in items:
        if not isinstance(text, str) or len(text.split()) < MIN_WORDS or text in seen:
            continue
        seen.add(text)
        cid = mapping.get(text)
        if not cid:
            next_id += 1
            cid = f"Q{next_id:03d}"
        pool.append({"id": cid, "question": text, "method": method})
    return pool


def build_candidates(work, d, keep_n=KEEP_N):
    pool = candidate_pool(work, d)
    if not pool:
        raise ValueError("No usable brainstorm ideas. Check the model connection and retry Start.")
    jsave(os.path.join(work, "pool.json"), pool)
    n = min(keep_n, len(pool))
    prompt = SELECT.format(n=n, query=subject(d), brief=rq_text(d), audience=audience(d),
                           requirements=requirements_text(d),
                           constraints=d.get("constraints", ""),
                           items="\n".join(f"{c['id']}: {c['question']}" for c in pool))
    fingerprint = hashlib.sha256(prompt.encode()).hexdigest()       # the brief and the pool, whatever the model
    legacy = hashlib.sha256(("claude-opus-5-5" + prompt).encode()).hexdigest()   # selections saved before model tiers
    cached = jload(os.path.join(work, "selection.json"), {})
    by_id = {c["id"]: c for c in pool}
    selected, error = None, ""
    if cached.get("fingerprint") in (fingerprint, legacy) and cached.get("method") == "editorial":
        selected = cached.get("selected")
    if selected is None:
        for _ in range(2):
            try:
                res = parse_json(model_text(prompt, timeout=75), dict) or {}
                seq = res.get("selected", [])
                if not isinstance(seq, list) or len(seq) != n:
                    raise ValueError(f"Selection must contain exactly {n} designs.")
                ids = [x.get("id") for x in seq if isinstance(x, dict)]
                labels = [clean_label(x.get("label"), "") for x in seq if isinstance(x, dict)]
                if (len(set(ids)) != n or any(cid not in by_id for cid in ids)
                        or len(labels) != n or not all(labels) or len(set(x.casefold() for x in labels)) != n):
                    raise ValueError("Selection contains duplicate IDs, invalid IDs or missing/distinctive labels.")
                selected = seq
                break
            except (ModelError, ValueError) as e:
                error = str(e)
                if isinstance(e, ModelError):
                    break
    method = "editorial"
    if selected is None:
        # Keep a bounded, reproducible subset; don't silently call unreviewed items 'top' designs.
        selected = [{"id": c["id"], "label": fallback_label(c["question"])} for c in pool[:n]]
        method = "fallback"
        print(f"[scope] Selection unavailable; using {n} ideas in brainstorm order: {error}", flush=True)
    cands = [{**by_id[x["id"]], "label": x["label"], "label_source": method, "priority": i + 1}
             for i, x in enumerate(selected)]
    if d.get("current_design"):
        cands.append({"id": "ORIG", "method": "ORIG", "question": d["current_design"],
                      "label": "Current design", "priority": n + 1})
    jsave(os.path.join(work, "selection.json"), {"fingerprint": fingerprint, "selected": selected,
          "method": method, "available": len(pool), "requested": keep_n, "error": error})
    jsave(os.path.join(work, "candidates.json"), cands)
    print(f"[scope] Selected {n} of {len(pool)} designs" +
          (" plus your current design" if d.get("current_design") else ""), flush=True)
    if n < keep_n:
        print(f"[scope] Only {n} usable designs available; use --more to generate more.", flush=True)
    return cands


def cmd_scope(a):
    d, work = setup(a)
    qout = os.path.join(work, "quests", "scope")
    os.makedirs(qout, exist_ok=True)
    done = any(jload(os.path.join(qout, "state.json"), {}).get(k) for k in ("od_items", "items"))
    if a.more or not done:    # a brainstorm that produced nothing (e.g. stopped by the usage limit) runs again
        cmd = [sys.executable, os.path.join(QUEST_DIR, "quest.py"), "--out", qout,
               "--target", str(a.target), "--words", str(a.words),
               "--workers", str(min(a.workers, MAX_WORKERS)), "--od-n", str(a.od)]
        main_model = M.tier(Q, "main")[0]
        if main_model:                       # otherwise quest uses the CLI's configured default
            cmd += ["--model", main_model]
        cmd += ["--more"] if a.more else ["--prompt", scope_prompt(d)]
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode:
            stopped = re.search(r"Stopped early: (.+)", result.stdout or "")
            raise ValueError("Brainstorm failed: " + (stopped.group(1) if stopped
                                                     else (result.stderr or result.stdout)[-400:]))
        stepped = re.search(r"^\d+% of your .+ usage limit is used, so this runs on .+$", result.stdout or "", re.M)
        if stepped:                          # the brainstorm stepped down to a cheaper model: say so
            print(f"[scope] {stepped.group(0)}", flush=True)
        brainstorm = (jload(os.path.join(qout, "stats.json"), {}) or {}).get("spent")
    else:
        brainstorm = None
        print("[scope] Reusing the saved brainstorm.", flush=True)
    build_candidates(work, d, a.keep_n)
    spent = M.record_spend(Q, work, "scope", brainstorm)
    if spent:
        print(f"[scope] used {M.cost_line(spent)}", flush=True)


# --- rate: the four judges score every kept design; no search -----------------------------------------

def profile(d):
    """The rating framework for a design brief: creative, unless the dossier says practical."""
    p = F.profile_of(d)
    return p if p in F.SKETCH_PROFILES else "creative"


def cats_of(d):
    """The rating categories the user added or removed on the page (dossier "categories"), or None."""
    c = (d or {}).get("categories")
    return c if isinstance(c, dict) else None


def judge_keys(d):
    """The criteria this brief is scored on: the framework's, as adjusted on the page."""
    cats = cats_of(d)
    F.register(cats)
    return F.keys_for(profile(d), cats)


def ratings_path(work):
    return os.path.join(work, "ratings.json")


def load_ratings(work, p, cats=None):
    """{design id: {criterion: rating}} under this framework. Kept apart from candidates.json, which the
    selection step rewrites. A score on one of the user's own categories counts only under its current
    definition."""
    saved = jload(ratings_path(work), {}) or {}
    cust = F.custom(cats)
    return {cid: {k: r for k, r in rs.items() if isinstance(r, dict) and not F.stale(r, p)
                  and (k not in cust or r.get("cdef") == cust[k].get("def"))}
            for cid, rs in saved.items() if isinstance(rs, dict)}


def rated(work, d, cands=None):
    """The candidates with their ratings attached, best first. Fully rated designs come in rank order
    (total, then the framework's tie-breaks, then selection order) and carry `rank`; the rest follow in
    selection order."""
    p = profile(d)
    keys = judge_keys(d)
    if cands is None:
        cands = jload(os.path.join(work, "candidates.json"), [])
    rs = load_ratings(work, p, cats_of(d))
    full = [{**c, "ratings": rs.get(c["id"], {})} for c in ordered(cands)]
    done = F.ranked(full, keys, p)
    for i, c in enumerate(done):
        c["rank"] = i + 1
    got = {c["id"] for c in done}
    return done + [c for c in full if c["id"] not in got]


def draw_set(work, d, n=DRAW_N, cands=None):
    """The designs to draw: the n best rated (selection order fills any places the ratings leave), plus the
    author's own design."""
    rk = rated(work, d, cands)
    return [c for c in rk if c["id"] != "ORIG"][:n] + [c for c in rk if c["id"] == "ORIG"]


def judge_context(d, c, peers=()):
    facts = requirements_text(d)
    if d.get("constraints"):
        facts += ("\n" if facts else "") + "Constraints: " + d["constraints"]
    return {"field": d["home_field"], "audience": audience(d), "question": c["question"], "pq": c["question"],
            "lit": "", "ev": facts, "rq": rq_text(d), "use_area": False,
            "custom": F.custom(cats_of(d)),
            # no search in this mode: the rest of the set is what the judge calibrates against
            "peers": [f"{o.get('label') or fallback_label(o['question'])}: {o['question']}" for o in peers
                      if o["id"] != c["id"]]}


def rate_one(work, d, c, p, deadline, effort="low", stopped=None, stop_reason=None, peers=()):
    """Every judge this design still lacks, in one call (a judge the reply misses runs alone)."""
    keys, used, x = judge_keys(d), {}, judge_context(d, c, peers)
    cust = x["custom"]
    got = dict(load_ratings(work, p, cats_of(d)).get(c["id"], {}))

    def ask(prompt, single):
        if stopped is not None and stopped.is_set():
            raise ModelError(stop_reason[0] if stop_reason else "Provider unavailable; retry later.")
        return parse_json(model_text(prompt, effort=effort, deadline=deadline, tier="judge", meta=used), dict)

    def store(key, res):
        s = F.score_of(res)
        if s is not None and 1 <= s <= 5:
            got[key] = {"score": s, "why": " ".join(str(res.get("why", "")).split())[:600], "fw": p,
                        **({"cdef": cust[key].get("def")} if key in cust else {}),   # the definition it was judged on
                        **({"model": used["model"]} if used.get("model") else {})}

    error = ""
    try:
        F.run_judges(got, keys, lambda k: F.judge_prompt(p, k, x), ask, store)
    except (ModelError, ValueError, OSError) as e:
        error = str(e).replace("Drawing time budget reached; retry unfinished drawings.",
                               "Rating time budget reached.").replace("retry unfinished drawings", "rate again")
        if isinstance(e, ProviderUnavailable) and stopped is not None:
            with _LOCK:
                if not stop_reason:
                    stop_reason.append(str(e))
                stopped.set()
    with _LOCK:                                      # one writer at a time; each save is atomic
        saved = jload(ratings_path(work), {}) or {}
        saved[c["id"]] = got
        jsave(ratings_path(work), saved)
    missing = [k for k in keys if got.get(k, {}).get("score") is None]
    return not missing, (error or ("no verdict for " + ", ".join(missing) if missing else "rated"))


def cmd_rate(a):
    d, work = setup(a)
    p = profile(d)
    keys = judge_keys(d)
    cands = ordered(jload(os.path.join(work, "candidates.json"), []))
    if not cands:
        raise ValueError("No candidates: run scope first.")
    if a.redo:
        jsave(ratings_path(work), {})
    have = load_ratings(work, p, cats_of(d))
    todo = [c for c in cands if any(have.get(c["id"], {}).get(k, {}).get("score") is None for k in keys)]
    started = time.monotonic()
    deadline = started + min(a.deadline, RATE_DEADLINE)
    workers = min(a.workers, MAX_WORKERS, max(1, len(todo)))
    print(f"[rate] {len(todo)} designs to rate on {' / '.join(keys)}; {workers} workers", flush=True)
    stopped, stop_reason = threading.Event(), []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(rate_one, work, d, c, p, deadline, a.effort, stopped, stop_reason, cands): c
                   for c in todo}
        for future in as_completed(futures):
            ok, msg = future.result()
            if not ok:
                print(f"[rate] {futures[future]['id']} not fully rated: {msg}", flush=True)
    have = load_ratings(work, p, cats_of(d))
    done = sum(all(have.get(c["id"], {}).get(k, {}).get("score") is not None for k in keys) for c in cands)
    by = sorted({r["model"] for rs in have.values() for r in rs.values() if r.get("model")})
    print(f"[rate] {done}/{len(cands)} designs rated in {time.monotonic() - started:.1f}s"
          + (f" by {', '.join(by)}" if by else "")
          + ("" if done == len(cands) else "; the rest keep their selection order"), flush=True)
    spent = M.record_spend(Q, work, "rate")
    if spent:
        print(f"[rate] used {M.cost_line(spent)}", flush=True)
    if stopped.is_set():
        raise ValueError("Rating stopped: " + (stop_reason[0] if stop_reason else "provider unavailable"))


SVG_SIZE = 240
SVG_SHAPES = {"path", "line", "polyline", "polygon", "circle", "ellipse", "rect"}
_NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_NUMLIST = re.compile(rf"^\s*{_NUM}(?:[\s,]+{_NUM})*\s*$")
_PATH = re.compile(r"^[MmLlHhVvCcSsQqTtAaZz0-9\s,.\-+eE]+$")
_TRANSFORM = re.compile(r"^(?:\s*(?:translate|scale|rotate|skewX|skewY|matrix)\s*\([-+0-9.eE\s,]*\)\s*,?)+$")
SVG_ATTRS = {                     # attribute -> pattern its value must match; everything else is dropped
    **{k: _NUMLIST for k in ("x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "width", "height",
                             "points", "stroke-width", "stroke-dasharray", "opacity")},
    "d": _PATH, "transform": _TRANSFORM,
}
SVG_ROOT = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {SVG_SIZE} {SVG_SIZE}" width="{SVG_SIZE}" '
            f'height="{SVG_SIZE}" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            'stroke-linejoin="round" role="img">')

DRAW_SYS = """You are an illustrator who writes clean SVG line drawings by hand, in the manner of a fashion \
flat, a patent figure, an industrial designer's outline sketch or a page wireframe. You draw exactly the \
design described, as the kind of thing the user asked for, in correct proportion, with confident, economical \
lines."""

DRAW = """User request: {query}
Design field: {field}
Brief: {brief}

THE DESIGN TO DRAW
{design}
{others}
Draw THE DESIGN TO DRAW as one SVG line drawing of what the user requested ({query}): the whole thing, in \
the single view that shows it most clearly. For clothing, that is the front view on an invisible body, with \
no figure, face or hanger. For a web page, an app screen, a poster or any other layout, it is the whole page \
as a wireframe: its frame first, then boxes and lines standing for its sections, images, buttons and text.

The drawing must read first as what was requested ({query}). If the design borrows an idea from some other \
object, draw how that idea shapes the thing requested; do not draw the other object.

First decide the 3 to 6 visible features that define this design and set it apart, then draw the outline \
and those features. Someone who sees only the drawing should be able to tell which design it is.

Rules:
- Start with exactly this root element and close it with </svg>:
  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" fill="none" stroke="currentColor" \
stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
- Use only these elements: path, line, polyline, polygon, circle, ellipse, rect, g.
- Lines only: no fill, no colours, no text, no style, no class, no defs, no gradients, no images.
- The only extra attributes allowed are stroke-width (use 1.2 for inner detail lines such as seams, folds \
and texture) and stroke-dasharray (use "4 4" for parts that are sheer, detachable, optional or hidden).
- In path data use absolute commands (capital letters) and at most one decimal place.
- Centre the drawing and make it fill most of the canvas, keeping every point between 10 and {hi}.
- If the design is symmetric, mirror it exactly about x = {mid}.
- Use between 12 and 28 elements. Draw the outline first with smooth curves (C or Q), then the defining \
features. Do not shade or cross-hatch.
- Every proportion must be believable for the real thing.

Reply in exactly this form, with nothing else:
LABEL: a distinctive two-to-five-word name, such as Scalloped collar shirt
FEATURES: feature one; feature two; feature three
<svg ...>...</svg>"""

DRAW_OTHERS = """
OTHER DESIGNS IN THE SAME SET (do not draw these; make your drawing clearly different from what theirs \
would be)
{items}
"""


def svg_path(work, cid):
    return os.path.join(work, "drawings", f"{cid}.svg")


def clean_svg(text, label=""):
    """(clean svg, number of shapes) rebuilt from the model's reply, or (None, why it was rejected)."""
    m = re.search(r"<svg\b[\s\S]*</svg>", text or "", re.I)
    if not m:
        return None, "the reply had no complete <svg>...</svg>"
    try:
        root = ET.fromstring(m.group(0))
    except ET.ParseError as e:
        return None, f"the SVG was not well-formed XML ({e})"
    out, shapes, coords = [], [0], []

    def attrs(el, allowed):
        got = []
        for k, v in el.attrib.items():
            k = k.rsplit("}", 1)[-1]
            v = " ".join(str(v).split())
            if k in allowed and len(v) < 6000 and SVG_ATTRS[k].match(v):
                got.append(f' {k}="{v}"')
                if k == "d" and not re.search(r"[a-y]", v):          # absolute path: its numbers are coordinates
                    coords.extend(float(x) for x in re.findall(_NUM, re.sub(r"[Aa][^A-Za-z]*", " ", v)))
                elif k in ("points", "x1", "y1", "x2", "y2", "cx", "cy", "x", "y"):
                    coords.extend(float(x) for x in re.findall(_NUM, v))
        return "".join(got)

    def walk(el, depth):
        tag = el.tag.rsplit("}", 1)[-1].lower() if isinstance(el.tag, str) else ""
        if tag == "g" and depth < 6:
            out.append(f"<g{attrs(el, ('transform', 'stroke-width', 'stroke-dasharray', 'opacity'))}>")
            for ch in el:
                walk(ch, depth + 1)
            out.append("</g>")
        elif tag in SVG_SHAPES:
            a = attrs(el, tuple(SVG_ATTRS))
            if a:
                shapes[0] += 1
                out.append(f"<{tag}{a}/>")
        # anything else (text, style, script, defs, use, image, a, foreignObject...) is dropped with its children

    for ch in root:
        walk(ch, 1)
    if shapes[0] < 4:
        return None, f"it had only {shapes[0]} drawable shapes; a recognisable drawing needs at least 12"
    if shapes[0] > 400:
        return None, "it had far too many elements"
    off = [x for x in coords if x < -6 or x > SVG_SIZE + 6]
    if coords and len(off) > 0.12 * len(coords):
        return None, f"much of the drawing fell outside the {SVG_SIZE} by {SVG_SIZE} canvas"
    title = f"<title>{html.escape(label)}</title>" if label else ""
    return SVG_ROOT + title + "".join(out) + "</svg>", shapes[0]



def read_art(work, c):
    path = svg_path(work, c['id'])
    meta = jload(path[:-4] + '.json', {})
    svg = ''
    try:
        with uopen(path) as f:
            svg = clean_svg(f.read(), c.get('label', ''))[0] or ''
    except OSError:
        pass
    try:
        drawing = time.time() - os.path.getmtime(path[:-4] + '.pending') < DRAW_DEADLINE + 10
    except OSError:
        drawing = False
    label = c.get('label') if c.get('label_source') == 'editorial' else meta.get('label')
    return {'svg': svg, 'label': clean_label(label, c.get('label') or fallback_label(c['question'])),
            'features': meta.get('features', []) if svg else [], 'drawing': drawing,
            'error': meta.get('error', ''), 'svgfile': f"drawings/{c['id']}.svg" if svg else ''}


def save_drawing_record(work, rec):
    path = svg_path(work, rec['id'])
    jsave(path[:-4] + '.json', rec)
    with _LOCK, uopen(os.path.join(work, 'drawings', 'drawings.jsonl'), 'a') as f:
        f.write(json.dumps(rec, ensure_ascii=False) + '\n')


def draw_one(work, d, c, others, deadline, effort='low', attempt=1, stopped=None, stop_reason=None):
    cid, started = c['id'], time.monotonic()
    path = svg_path(work, cid)
    pending = path[:-4] + '.pending'
    save_text(pending, str(time.time()))
    old = jload(path[:-4] + '.json', {})
    try:
        if stopped is not None and stopped.is_set():
            raise ModelError(stop_reason[0] if stop_reason else 'Provider unavailable; retry later.')
        prompt = DRAW.format(query=subject(d), field=d['home_field'], brief=rq_text(d), design=c['question'],
                             size=SVG_SIZE,
                             hi=SVG_SIZE - 10, mid=SVG_SIZE // 2,
                             others=DRAW_OTHERS.format(items='\n'.join(
                                 f"- {o.get('label') or fallback_label(o['question'])}: {o['question']}" for o in others)))
        prompt += f"\nPreferred label: {c.get('label', '')}. Keep this label unless it is generic."
        if attempt > 1:
            prompt += f"\nPrevious attempt failed: {old.get('error', '')}. Correct the drawing."
        used = {}
        reply = model_text(prompt, system=DRAW_SYS, effort=effort, deadline=deadline, tier='draw', meta=used)
        lm = re.search(r'^LABEL:\s*(.+)$', reply, re.M)
        label = clean_label(lm.group(1) if lm else '', c.get('label') or fallback_label(c['question']))
        if c.get('label_source') == 'editorial':
            label = c['label']  # keep the unique labels assigned across the whole selected set
        svg, shapes = clean_svg(reply, label)
        if not svg:
            raise ValueError(shapes)
        fm = re.search(r'^FEATURES:\s*(.+)$', reply, re.M)
        features = [s.strip(' .') for s in fm.group(1).split(';') if s.strip(' .')][:6] if fm else []
        save_text(path, svg + '\n')
        rec = {'id': cid, 'label': label, 'features': features, 'shapes': shapes, 'attempt': attempt, 'model': used.get('model'),
               'seconds': round(time.monotonic() - started, 2), 'at': time.time()}
        save_drawing_record(work, rec)
        return True, f'{shapes} shapes'
    except (ModelError, ValueError, OSError) as e:
        if isinstance(e, ProviderUnavailable) and stopped is not None:
            with _LOCK:
                if not stop_reason:
                    stop_reason.append(str(e))
                stopped.set()
        # A failed redraw preserves its last valid SVG and feature metadata.
        save_drawing_record(work, {**old, 'id': cid, 'error': str(e), 'attempt': attempt, 'at': time.time()})
        return False, str(e)
    finally:
        try:
            os.remove(pending)
        except FileNotFoundError:
            pass


@contextmanager
def drawing_lock(work):
    """Prevent overlapping CLI or page batches from multiplying the worker budget."""
    path = os.path.join(work, '.drawing.lock')
    for attempt in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            try:
                with uopen(path) as f:
                    pid = int(f.read())
                os.kill(pid, 0)
            except ProcessLookupError:
                os.remove(path)
                continue
            except (ValueError, OSError):
                pass
            raise ValueError('A drawing batch is already running for this folder.')
    else:
        raise ValueError('Could not acquire the drawing lock.')
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(str(os.getpid()))
        yield
    finally:
        os.remove(path)


def cmd_draw(a):
    d, work = setup(a)
    cands = ordered(jload(os.path.join(work, 'candidates.json'), []))
    if not cands:
        raise ValueError('No candidates: run scope first.')
    if any(not valid_id(c.get('id')) for c in cands):
        raise ValueError('Invalid candidate ID.')
    if a.ids:
        wanted = {s.strip() for s in a.ids.split(',') if s.strip()}
        unknown = wanted - {c['id'] for c in cands}
        if unknown or not wanted:
            raise ValueError('Unknown design IDs: ' + ', '.join(sorted(unknown)))
        pick = [c for c in cands if c['id'] in wanted]
    else:                                   # the best rated, plus the author's own design
        pick = draw_set(work, d, a.top, cands) if a.top else []
    os.makedirs(os.path.join(work, 'drawings'), exist_ok=True)
    with drawing_lock(work):
        todo = [c for c in pick if a.redo or not read_art(work, c)['svg']]
        if len(todo) > 2:                   # a batch, not a single redraw: check the usage limit first
            try:
                stepped = M.draw_by_budget(Q)
            except Q.FatalError as e:
                raise ValueError(str(e))
            if stepped:
                print(f'[draw] {stepped}', flush=True)
        started = time.monotonic()
        deadline = started + min(a.deadline, DRAW_DEADLINE)
        workers = min(a.workers, MAX_WORKERS, max(1, len(todo)))
        print(f'[draw] {len(todo)} drawings; {workers} workers; {deadline - started:.0f}s total budget', flush=True)
        failed = []
        stopped, stop_reason = threading.Event(), []
        # Complete the first pass before retrying failures, so one bad drawing cannot starve the rest.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for attempt in (1, 2):
                queue = todo if attempt == 1 else failed
                if not queue or stopped.is_set() or (attempt == 2 and deadline - time.monotonic() < 10):
                    break
                futures = {pool.submit(draw_one, work, d, c,
                           [o for o in pick if o['id'] != c['id']][:6], deadline, a.effort, attempt,
                           stopped, stop_reason): c
                           for c in queue}
                failed = []
                for future in as_completed(futures):
                    c = futures[future]
                    ok, msg = future.result()
                    if not ok:
                        failed.append(c)
                    print(f"[draw] {c['id']} {'drawn' if ok else 'unfinished'}: {msg}", flush=True)
        completed = sum(bool(read_art(work, c)['svg']) for c in pick)
        prev = jload(os.path.join(work, 'drawing_run.json'), {}) or {}
        summary = {'requested': len(pick), 'drawn': completed, 'attempted': len(todo),
                   'failed_ids': [c['id'] for c in failed], 'workers': workers,
                   'seconds': round(time.monotonic() - started, 2), 'budget_seconds': min(a.deadline, DRAW_DEADLINE),
                   # how many designs a full batch draws; a single redraw keeps the batch's number
                   'draw_n': prev.get('draw_n', DRAW_N) if a.ids else a.top,
                   # said on the page: a model that reached its limit, or why the unfinished ones stopped
                   'note': M.SWITCHED.get('draw', ''),
                   'stopped': (stop_reason[0] if stop_reason else '')[:240],
                   'models': sorted({m for m in (jload(svg_path(work, c['id'])[:-4] + '.json', {}).get('model')
                                                 for c in pick) if m})}
        jsave(os.path.join(work, 'drawing_run.json'), summary)
        print(f"[draw] {completed}/{len(pick)} drawings available in {summary['seconds']:.1f}s" +
              ('; retry unfinished drawings from the page.' if failed else ''), flush=True)
        spent = M.record_spend(Q, work, 'draw')
        if spent:
            print(f'[draw] used {M.cost_line(spent)}', flush=True)
        write_gallery(work, d)


def view(work, d):
    """Everything the gallery and the page show, in display order: each candidate with its drawing, its
    scores and whether it is one of the designs this run draws."""
    p = profile(d)
    keys = judge_keys(d)
    rk = rated(work, d)
    n = (jload(os.path.join(work, 'drawing_run.json'), {}) or {}).get('draw_n', DRAW_N)
    target = {c['id'] for c in [c for c in rk if c['id'] != 'ORIG'][:n] + [c for c in rk if c['id'] == 'ORIG']}
    rows = []
    for c in rk:
        if not valid_id(c.get('id')):
            continue
        r = c['ratings']
        done = F.complete(c, keys)
        rows.append({**{k: c.get(k, '') for k in ('id', 'question', 'label')}, **read_art(work, c),
                     's': {k: r[k]['score'] for k in keys if r.get(k, {}).get('score') is not None},
                     'why': {k: r[k].get('why', '') for k in keys if r.get(k, {}).get('score') is not None},
                     'total': F.total(c, keys) if done else None, 'rank': c.get('rank') if done else None,
                     'target': c['id'] in target})
    return {'rows': rows, 'judges': F.meta(p, cats_of(d)), 'max': F.max_total(p, keys), 'profile': p, 'draw_n': n}


GALLERY_JS = """<script>document.addEventListener('click', async e => {
  const b = e.target.closest('[data-copy]'); if (!b) return;
  try { await navigator.clipboard.writeText(b.dataset.copy); }
  catch (_) { const t = document.createElement('textarea'); t.value = b.dataset.copy; document.body.appendChild(t); t.select();
              document.execCommand('copy'); t.remove(); }
  b.textContent = 'Copied'; setTimeout(() => { b.textContent = 'Copy'; }, 1400);
});</script>"""

GALLERY_CSS = """
:root{color-scheme:light dark;--bg:#ffffff;--ink:#1d2433;--muted:#59617a;--line:#d3d9e5;--accent:#4f6faa}
@media(prefers-color-scheme:dark){:root{--bg:#161a22;--ink:#e6eaf2;--muted:#97a0b2;--line:#343b4a;--accent:#8fa9d8}}
*{box-sizing:border-box}
body{margin:0;overflow-wrap:anywhere;background:var(--bg);color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,"Helvetica Neue",Arial,"PingFang SC",sans-serif}
main{max-width:1120px;margin:auto;padding:18px 28px 70px}
h1{font-size:24px;line-height:1.25;font-weight:650;letter-spacing:-.02em;margin:0 0 8px;max-width:38em}
.subtitle,.note,.shortlist{font-size:13px;color:var(--muted);margin:0 0 4px}.shortlist b{color:var(--ink);font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(215px,1fr));gap:18px;margin-top:20px}
.card{background:var(--bg);border:1px solid var(--line);border-radius:10px;overflow:hidden;min-width:0}
.art{display:flex;align-items:center;justify-content:center;padding:18px;aspect-ratio:1;color:var(--ink)}
.art svg{display:block;width:100%;height:100%;max-width:280px;max-height:280px}.caption{padding:0 18px 16px}
h2{font-size:15px;line-height:1.4;font-weight:600;margin:0 0 6px}details{font-size:13px;color:var(--muted)}summary{cursor:pointer}
details p{color:var(--ink);margin:8px 0}a{color:var(--accent);text-underline-offset:4px}.download,.copy{display:inline-block;margin-top:10px;font-size:12px}.copy{margin-right:12px;border:0;background:none;padding:0;font-family:inherit;color:var(--accent);cursor:pointer;text-decoration:underline;text-underline-offset:4px}
.badge{font-size:11px;font-weight:600;color:var(--accent);margin:0 0 2px}.missing{margin-top:28px;font-size:14px}.missing li{margin:10px 0}
.scores{font-size:12px;color:var(--muted);margin:0 0 8px;font-variant-numeric:tabular-nums}.scores b{color:var(--ink)}
.why{padding-left:18px;color:var(--muted)}.why li{margin:4px 0}.why b{color:var(--ink);font-weight:600}
footer{margin-top:36px;padding-top:12px;border-top:1px solid var(--line);font-size:12px;color:var(--muted)}
.license{margin-top:8px;font-size:12px}.license pre{white-space:pre-wrap;overflow-wrap:anywhere;font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;max-width:92ch}
@media(max-width:640px){main{padding:16px 16px 60px}h1{font-size:21px}.grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.art{padding:8px}.caption{padding:0 10px 12px}h2{font-size:14px}}
"""


def score_line(row, v):
    """'#3 · 15/20 · Appeal 4 · Relevance 5 · Surprise 3 · Novelty 3', or '' for a design with no complete rating."""
    if row['total'] is None:
        return ''
    return (f"<b>#{row['rank']}</b> · {row['total']}/{v['max']} · "
            + ' · '.join(f"{html.escape(j['label'])} {row['s'][j['k']]}" for j in v['judges']))


def write_gallery(work, d):
    from urllib.parse import quote
    v = view(work, d)
    cards, missing = [], []
    by_id = {row['id']: row for row in v['rows']}
    pinned = [x.get('id') for x in (jload(os.path.join(work, 'pins.json'), []) or []) if x.get('id') in by_id]
    for row in v['rows']:
        label = html.escape(row['label'])
        scores = score_line(row, v)
        if not row['svg']:
            if row['target']:            # designs outside the ones this run draws are left off the page
                missing.append(f'<li><b>{label}</b> — {html.escape(row["error"] or "Not drawn yet")}</li>')
            continue
        download = 'data:image/svg+xml;charset=utf-8,' + quote(row['svg'], safe='')
        badge = '<p class="badge">Your current design</p>' if row['id'] == 'ORIG' else ''
        if row['id'] in pinned:               # the user's shortlist, numbered in the order they pinned
            badge += f'<p class="badge">Shortlist · {pinned.index(row["id"]) + 1}</p>'
        why = ''.join(f'<li><b>{html.escape(j["label"])} {row["s"][j["k"]]}/5.</b> {html.escape(row["why"].get(j["k"], ""))}</li>'
                      for j in v['judges'] if j['k'] in row['s'])
        cards.append(f'<article class="card"><div class="art">{row["svg"]}</div><div class="caption">'
                     f'{badge}<h2>{label}</h2>' + (f'<p class="scores">{scores}</p>' if scores else '')
                     + f'<details><summary>Design details</summary><p>{html.escape(row["question"])}</p>'
                     + (f'<ul class="why">{why}</ul>' if why else '')
                     + f'</details><button type="button" class="copy" data-copy="{html.escape(row["label"] + ": " + row["question"])}">Copy</button>'
                     f'<a class="download" href="{download}" '
                     f'download="{row["id"]}.svg">Download SVG</a></div></article>')
    title = html.escape(d.get('meta', {}).get('title') or rq_text(d))
    selection = jload(os.path.join(work, 'selection.json'), {})
    note = '<p class="note">Selection unavailable; showing saved ideas in brainstorm order.</p>' if selection.get('method') == 'fallback' else ''
    is_rated = any(row['total'] is not None for row in v['rows'])
    short = ('<p class="shortlist"><b>Shortlist</b> ' + ' · '.join(
        f'{i} {html.escape(by_id[cid]["label"])}' for i, cid in enumerate(pinned, 1)) + '</p>') if pinned else ''
    scored = (' · scored on ' + html.escape(' · '.join(j['label'] for j in v['judges']))
              + ' (1–5 each), best first') if is_rated else ''
    pending = '<section class="missing"><h2>Unfinished drawings</h2><ul>' + ''.join(missing) + '</ul></section>' if missing else ''
    # the saved file travels on its own, so the software license goes with it, at the end
    try:
        with uopen(os.path.join(HERE, 'LICENSE.md')) as f:
            lic = ('<details class="license"><summary>Software license</summary><pre>'
                   + html.escape(f.read().strip()) + '</pre></details>')
    except OSError:
        lic = ''
    foot = f'<footer><a href="https://gking.harvard.edu/rethink">gking.harvard.edu/rethink</a>{lic}</footer>'
    page = ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title}</title><style>{GALLERY_CSS}</style><main><h1>{title}</h1>'
            f'<p class="subtitle">{len(cards)} drawings · {html.escape(audience(d))}{scored}</p>{short}{note}'
            f'<div class="grid">{"".join(cards)}</div>{pending}{foot}</main>{GALLERY_JS}</html>')
    save_text(os.path.join(work, 'gallery.html'), page)


def cmd_report(a):
    d, work = setup(a)
    if not jload(os.path.join(work, 'candidates.json'), []):
        raise ValueError('No candidates: run scope first.')
    v = view(work, d)
    body = ['# ' + (d.get('meta', {}).get('title') or rq_text(d)), '', rq_text(d), '',
            'Audience: ' + audience(d), '', '[Open the drawing gallery](gallery.html)', '']
    if any(row['total'] is not None for row in v['rows']):
        body += ['Scored on ' + ', '.join(j['label'].lower() for j in v['judges'])
                 + f" (1–5 each, max {v['max']}); best first. The {v['draw_n']} best are drawn.", '']
    selection = jload(os.path.join(work, 'selection.json'), {})
    if selection.get('method') == 'fallback':
        body += ['Selection unavailable; these ideas are in brainstorm order.', '']
    for row in v['rows']:
        body += ['## ' + row['label'], '', row['question'], '']
        if row['id'] == 'ORIG':
            body += ['Your current design, included for comparison.', '']
        if row['total'] is not None:
            body += [f"Rank {row['rank']} · total {row['total']}/{v['max']} ("
                     + ', '.join(f"{j['label'].lower()} {row['s'][j['k']]}" for j in v['judges']) + ')', '']
            body += [f"- {j['label']}: {row['why'].get(j['k'], '')}" for j in v['judges']] + ['']
        if row['svg']:
            body += [f"![{row['label']}]({row['svgfile']})", '']
        elif row['target']:
            body += ['Drawing unfinished: ' + (row['error'] or 'not drawn yet'), '']
        else:
            body += ['Rated, not drawn.' if row['total'] is not None else 'Not drawn.', '']
    save_text(os.path.join(work, 'rethink_report.md'), '\n'.join(body))
    write_gallery(work, d)
    print(f"Gallery: {os.path.join(work, 'gallery.html')}")
    print(f"Text version: {os.path.join(work, 'rethink_report.md')}")


def positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError('must be positive')
    return n


def nonnegative(value):
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError('must be zero or positive')
    return n


def deadline_arg(value):
    n = float(value)
    if not 0 < n <= DRAW_DEADLINE:
        raise argparse.ArgumentTypeError(f'must be between 0 and {DRAW_DEADLINE:g} seconds')
    return n


def rate_deadline_arg(value):
    n = float(value)
    if not 0 < n <= RATE_DEADLINE:
        raise argparse.ArgumentTypeError(f'must be between 0 and {RATE_DEADLINE:g} seconds')
    return n


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    model_help = ('the main model (brainstorm, selection): pass the model you are running as. '
                  "Default: RETHINK_MODEL, else the CLI's configured model")
    p = sub.add_parser('scope'); p.add_argument('--out', required=True); p.add_argument('--model', help=model_help)
    p.add_argument('--od', type=nonnegative, default=10); p.add_argument('--target', type=positive, default=30)
    p.add_argument('--words', type=positive, default=40); p.add_argument('--workers', type=positive, default=default_workers())
    p.add_argument('--more', action='store_true'); p.add_argument('--keep-n', type=positive, default=KEEP_N)
    p.set_defaults(func=cmd_scope)
    p = sub.add_parser('rate'); p.add_argument('--out', required=True); p.add_argument('--model', help=model_help)
    p.add_argument('--workers', type=positive, default=default_workers())
    p.add_argument('--deadline', type=rate_deadline_arg, default=RATE_DEADLINE)
    p.add_argument('--effort', choices=['low', 'medium', 'high'], default='low')
    p.add_argument('--redo', action='store_true', help='rate every design again')
    p.set_defaults(func=cmd_rate)
    p = sub.add_parser('draw'); p.add_argument('--out', required=True); p.add_argument('--model', help=model_help)
    p.add_argument('--top', type=nonnegative, default=DRAW_N, help='draw the N best rated designs (default 20)')
    p.add_argument('--ids')
    p.add_argument('--redo', action='store_true'); p.add_argument('--workers', type=positive, default=default_workers())
    p.add_argument('--deadline', type=deadline_arg, default=DRAW_DEADLINE)
    p.add_argument('--effort', choices=['low', 'medium', 'high'], default='low'); p.set_defaults(func=cmd_draw)
    p = sub.add_parser('report'); p.add_argument('--out', required=True); p.set_defaults(func=cmd_report)
    p = sub.add_parser('serve'); p.add_argument('--out', required=True); p.add_argument('--model', help=model_help)
    p.add_argument('--port', type=int, default=0); p.add_argument('--no-open', action='store_true')
    p.add_argument('--start', action='store_true', help='start the run at once (no Start click)')
    a = parser.parse_args()
    M.use_main(Q, getattr(a, 'model', None))       # also inherited by the steps the page starts
    try:
        if a.command == 'serve' and P.no_local_browser():
            parser.exit(3, f"NO LOCAL PAGE: {P.no_local_browser()}, so the sketchbook can't open in the user's "
                           "browser. Use the in-chat fallback flow instead.\n")
        if a.command in ('scope', 'rate', 'draw', 'serve'):
            Q.ensure_login()                       # opens the Claude sign-in page if needed; no install
        if a.command == 'serve':
            import sketch_workspace
            sketch_workspace.serve(a.out, sys.modules[__name__], port=a.port, open_page=not a.no_open,
                                   auto_start=a.start)
        else:
            a.func(a)
    except (ValueError, ModelError) as e:
        parser.exit(1, str(e) + '\n')
    except Q.FatalError as e:
        parser.exit(1, f'Stopped: {e}\n')


if __name__ == '__main__':
    main()
