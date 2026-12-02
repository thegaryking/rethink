#!/usr/bin/env python3
"""
/rethink — single-audience, scope-first reframing of a research project, a plan, or any open question.
(Ideas with a visible form go to sketch.py, which scores them and draws the best: see main().)

The dossier's `profile` picks one of four rating frameworks (frameworks.py): scholarly, practical, creative
or analytic, four judges each. The description below is the scholarly one; the others swap the judges and
what the search looks for, and their brainstorm sees the brief (only the author's current answer is hidden).
Models (models.py): the brainstorm and consolidation run on the main model, the search and the judges on the
judge model.

Two modes share one pipeline:
  topic mode  (no --area)  the research question is reframed, exactly as in v1; files live in <out>/.
  paper mode  (--area ID)  one paper-specific area (method, data, case, framing, interpretation, the
                           question, ...) from dossier.json "areas" is reframed; files live in <out>/<ID>/.
                           The author's current choice for the area is hidden from the brainstorm and
                           rated as candidate ORIG.

Pipeline:
  scope      The RD engine (engine/quest.py, a copy of /quest's quest.py) gets the evidence (topic mode) or the area's
             fixed context (paper mode), the home field and the target audience — never the author's
             current thesis/choice — and is asked for larger, more impactful, perhaps surprising
             alternatives. 10 OD + 30 RD by default; dedup keeps the 20 most distinct, in priority order
             (most distinct and least studied first). No literature is shown to the brainstorm.
  rate       A web literature search per candidate (incl. ORIG; 2 candidates per call, 70 s limit, then
             the model's own knowledge), run without the findings, in priority order; four judges read
             it, all four in one call: significance, surprise, contribution, novelty (= rarity of
             coverage in the field). 1-5 each, no cutoffs. Every result is appended to ratings.jsonl
             as it arrives, which is what the workspace page shows live.
  report     Ranks by the four-judge total (max 20); prints the top 5; writes rethink_report.md.

Out dir layout:
  dossier.json            written by Claude (schema in SKILL.md / paper_mode.md)
  [<ID>/]quests/scope/    the quest.py run (state.json = OD + RD items)
  [<ID>/]candidates.json  candidates (+ ORIG) with their literature summary and ratings
  [<ID>/]ratings.jsonl    one line per call (audit trail)
  [<ID>/]rethink_report.md

  serve      The rethink workspace (workspace.py + workspace.html): a local page where the user confirms
             the draft dossier, picks areas, presses Start, and follows the runs; it runs scope, rate,
             report itself, then prints a wrap-up for Claude when the user presses Finish.

Subcommands: scope | rate | report | serve
"""
import argparse, hashlib, importlib.util, json, os, re, shutil, subprocess, sys, threading, time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
QUEST_DIR = os.path.join(HERE, "engine")   # a copy of /quest shipped inside, so the two can never mismatch
_spec = importlib.util.spec_from_file_location("rd_core", os.path.join(QUEST_DIR, "rd_core.py"))
Q = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(Q)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import frameworks as F      # the four rating frameworks and their prompts
import models as M          # which model runs each stage
import page_parts as P      # page helpers (here: can the user's browser reach this machine?)

uopen = Q.uopen
_LOCK = threading.Lock()
KEEP_N = 20             # consolidation keeps the N most distinct candidates (excl. ORIG)
MIN_WORDS = 10          # brainstormed items shorter than this are fragments, not questions
TOP_PRINT, TOP_REPORT, TOP_HTML = 5, 20, 50

# names that workspace.py and the tests read from this module
SCOPE_Q, KINDS, KIND_DESC, LABEL, JUDGE_DESC = F.SCOPE_Q, F.KINDS, F.KIND_DESC, F.LABEL, F.JUDGE_DESC
JUDGES, MAX_TOTAL, NOVELTY_V = F.JUDGES, F.MAX_TOTAL, F.NOVELTY_V
score_of, total, complete = F.score_of, F.total, F.complete


def profile(d):
    """The dossier's rating framework: scholarly, practical, creative or analytic."""
    return F.profile_of(d)


def judges(kind=None, p="scholarly", d=None):
    """The criteria this run scores on: the framework's, as adjusted on the page (removed or added categories)."""
    if d is None:
        return F.keys(p)
    F.register(d.get("categories"))
    return F.keys_for(p, d.get("categories"))


# --- helpers -------------------------------------------------------------------------

def jload(path, default=None):
    if not os.path.exists(path):
        return default
    with uopen(path) as f:
        return json.load(f)


def jsave(path, obj):
    tmp = path + ".tmp"
    with uopen(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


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


def ask_json(prompt, model=None, system=Q.BASE_SYSTEM, effort="medium", want=dict, tries=2, tier="main",
             meta=None):
    """One model call that must return JSON. `tier` picks the model (models.py) unless `model` names one;
    `meta`, a dict, receives the model that answered."""
    mdl, fb = (model, None) if model else M.tier(Q, tier)
    for _ in range(tries):
        obj = parse_json(Q.claude(prompt, mdl, system=system, effort=effort, fallback=fb, meta=meta), want)
        if obj is not None:
            return obj
    return None


def claude_web(prompt, model=None, system=Q.BASE_SYSTEM, effort="medium", retries=3, timeout=900,
               tools="WebSearch,WebFetch", deadline=None, meta=None):
    """Like rd_core.claude, but with web tools enabled (pre-approved), on the judge tier. `deadline` (epoch
    seconds) caps the call: it is killed at the deadline and not retried after it."""
    mdl, fb = (model, None) if model else M.tier(Q, "judge")
    cmd = Q.cli_cmd(mdl, system, tools=tools, effort=effort, fallback=fb, allow=tools)
    for k in range(retries):
        left = timeout if deadline is None else min(timeout, deadline - time.time())
        if left <= 5:
            return None
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace", cwd=Q.SANDBOX, **Q._NO_WINDOW)
        try:
            out, err = p.communicate(prompt, timeout=left)
        except subprocess.TimeoutExpired:
            Q._kill(p); p.communicate(); time.sleep(2 ** k); continue
        text, answered, msg = Q.parse_reply(out, err)
        if text is not None:
            if meta is not None:
                meta["model"] = answered
            return text
        gone = Q.unavailable(msg, mdl)
        if gone:                        # no retry can fix a model the account lacks
            raise gone
        time.sleep(5 * (2 ** k))
    return None


def ask_json_web(prompt, system=Q.BASE_SYSTEM, tries=2, timeout=900, **kw):
    for _ in range(tries):
        obj = parse_json(claude_web(prompt, system=system, timeout=timeout, **kw), dict)
        if obj is not None:
            return obj
    return None


def pmap(fn, items, workers):
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(fn, items))


def log(out, rec):
    with _LOCK, uopen(os.path.join(out, "ratings.jsonl"), "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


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
    return d.get("home_audience") or d["home_field"]


def evidence_text(d):
    return "\n".join(f"[{e['id']}] ({e.get('type', '')}) {e['text']}" for e in d.get("evidence", []))


def rq_text(d):
    return d.get("current_rq") or d.get("current_thesis") or d.get("summary", "")


def setup(a):
    """(dossier, area spec or None, working dir, kind) for this invocation."""
    d = jload(os.path.join(a.out, "dossier.json"))
    if not d:
        sys.exit("dossier.json missing: write it first (SKILL.md step 0).")
    area = None
    if getattr(a, "area", None):
        area = next((x for x in d.get("areas", []) if x.get("id") == a.area), None)
        if not area:
            sys.exit(f"area {a.area} not in dossier.json 'areas' "
                     f"(have: {', '.join(x.get('id', '?') for x in d.get('areas', [])) or 'none'})")
        for k in ("title", "context", "ask"):
            if not area.get(k):
                sys.exit(f"area {a.area} is missing '{k}' (schema in paper_mode.md).")
    work = os.path.join(a.out, area["id"]) if area else a.out
    os.makedirs(work, exist_ok=True)
    # a kind the framework does not list is treated as "other"
    return d, area, work, (F.kind_of(profile(d), area.get("kind", "other")) if area else "question")


def tag(area):
    return f"[{area['id']}] " if area else ""


# --- step 1: scope brainstorm (quest.py, unmodified) ---------------------------------

def scope_prompt(d, area):
    if area:
        # paper mode: the area's fixed context first, the area's question last; never the current choice
        return no_periods(f"Context: {area['context'].strip()} Home field: {d['home_field']}. "
                          f"Target audience: {audience(d)}. {area['ask'].strip()}")
    p = profile(d)
    if p == "scholarly":
        # evidence first, question last: the RD call continues a list that follows the prompt
        return no_periods(
            "Evidence: " + " ".join(f"[{e['id']}] {e['text']}" for e in d["evidence"])
            + f" Home field: {d['home_field']}. Target audience: {audience(d)}. "
            + SCOPE_Q.format(home_field=d["home_field"], home_audience=audience(d)))
    # the other frameworks: the brief is what the ideas must answer, so the brainstorm sees it. Only the
    # author's current answer stays hidden (it is rated as ORIG).
    facts = " ".join(f"[{e['id']}] {e['text']}" for e in d.get("evidence", []))
    brief = (d.get("current_rq") or d.get("summary", "")).strip().rstrip(".")
    return no_periods(f"{F.FW[p]['terms']['rq']}: {brief}. " + (f"Facts: {facts} " if facts else "")
                      + f"Field: {d['home_field']}. Target audience: {audience(d)}. "
                      + F.scope_question(p, d, audience(d)))


def leaks_current(area, prompt):
    """True if a sizeable chunk of the author's current choice appears verbatim in the prompt."""
    cur = re.sub(r"\s+", " ", (area or {}).get("current", "")).strip().lower()
    p = re.sub(r"\s+", " ", prompt).lower()
    words = cur.split()
    return any(" ".join(words[i:i + 8]) in p for i in range(0, max(1, len(words) - 7))) if len(words) >= 8 else False


def cmd_scope(a):
    d, area, work, _ = setup(a)
    qout = os.path.join(work, "quests", "scope")
    os.makedirs(qout, exist_ok=True)
    quest_py = os.path.join(QUEST_DIR, "quest.py")
    common = ["--out", qout, "--target", str(a.target), "--words", str(a.words),
              "--workers", str(a.workers), "--od-n", str(a.od)]
    main_model = M.tier(Q, "main")[0]
    if main_model:                       # otherwise quest uses the CLI's configured default
        common += ["--model", main_model]
    if a.more:
        cmd = [sys.executable, quest_py, "--more"] + common
    elif any(jload(os.path.join(qout, "state.json"), {}).get(k) for k in ("od_items", "items")):
        print(f"{tag(area)}[scope] already brainstormed (use --more for additional items)")
        return build_candidates(work, d, area, consolidate_on=not a.no_consolidate, keep_n=a.keep_n)
    else:
        prompt = scope_prompt(d, area)
        hidden = area or ({"current": d.get("current_thesis", "")} if profile(d) != "scholarly" else None)
        if hidden and leaks_current(hidden, prompt):
            sys.exit(f"{tag(area)}[scope] the brainstorm set-up quotes the author's current choice; "
                     "remove it so the brainstorm does not see it (it is rated separately as ORIG).")
        cmd = [sys.executable, quest_py, "--prompt", prompt] + common
    t0 = time.time()
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    st = jload(os.path.join(qout, "state.json"), {})
    msg = f"{len(st.get('od_items', []))} OD + {len(st.get('items', []))} RD in {time.time() - t0:.0f}s"
    if r.returncode != 0 or not st:
        msg += f" — FAILED: {(r.stderr or r.stdout)[-300:]}"
    print(f"{tag(area)}[scope] {msg}", flush=True)
    if not (st.get("od_items") or st.get("items")):
        stopped = re.search(r"Stopped early: (.+)", r.stdout or "")
        sys.exit(f"{tag(area)}[scope] the brainstorm returned no ideas"
                 + (f": {stopped.group(1)}" if stopped else ". Check the model connection and try again."))
    stepped = re.search(r"^\d+% of your .+ usage limit is used, so this runs on .+$", r.stdout or "", re.M)
    if stepped:                          # the brainstorm stepped down to a cheaper model: say so
        print(f"{tag(area)}[scope] {stepped.group(0)}", flush=True)
    build_candidates(work, d, area, consolidate_on=not a.no_consolidate, keep_n=a.keep_n)
    spent = M.record_spend(Q, a.out, "scope", (jload(os.path.join(qout, "stats.json"), {}) or {}).get("spent"))
    if spent:
        print(f"{tag(area)}[scope] used {M.cost_line(spent)}", flush=True)


def build_candidates(work, d, area=None, consolidate_on=True, keep_n=None):
    """Brainstormed items become candidates directly; the author's thesis / current choice, if given,
    is added as ORIG."""
    st = jload(os.path.join(work, "quests", "scope", "state.json"), {})
    cpath = os.path.join(work, "candidates.json")
    cands = jload(cpath, [])
    if not any(c["id"] == "ORIG" for c in cands):
        if area and area.get("current"):
            cands.insert(0, {"id": "ORIG", "method": "ORIG", "question": area["current"],
                             "prior_question": area["current"], "ratings": {}})
        elif not area and profile(d) != "scholarly":
            if d.get("current_thesis"):          # the current answer; the brief itself is not a candidate
                cands.insert(0, {"id": "ORIG", "method": "ORIG", "question": d["current_thesis"],
                                 "prior_question": d["current_thesis"], "ratings": {}})
        elif not area and (d.get("current_thesis") or d.get("current_rq")):
            q = " ".join(x for x in [d.get("current_rq", ""),
                                     f"Thesis: {d['current_thesis']}" if d.get("current_thesis") else ""] if x)
            cands.insert(0, {"id": "ORIG", "method": "ORIG", "question": q,
                             "prior_question": d.get("current_rq") or d.get("current_thesis"), "ratings": {}})
    have = {c["question"] for c in cands}
    have |= {v["question"] for c in cands for v in c.get("variants", [])}   # merged-away items stay merged
    n0 = max([int(c["id"][1:]) for c in cands if c["id"] != "ORIG"] or [0])
    frag, fresh = 0, []
    for text, method in [(s, "OD") for s in st.get("od_items", [])] + [(s, "RD") for s in st.get("items", [])]:
        if text in have:
            continue
        if len(text.split()) < MIN_WORDS:
            frag += 1; continue
        n0 += 1
        fresh.append({"id": f"Q{n0:03d}", "question": text, "method": method, "ratings": {}})
        have.add(text)
    kept, n_merged = consolidate(work, d, area, [c for c in cands if c["id"] != "ORIG"], fresh,
                                 enabled=consolidate_on, keep_n=keep_n)
    cands += kept
    jsave(cpath, cands)
    has_orig = any(c["id"] == "ORIG" for c in cands)
    what = "the current choice" if area else orig_label(None, profile(d)).replace("Your", "the", 1)
    print(f"{tag(area)}[scope] {len(kept)} new candidates ({frag} fragments under {MIN_WORDS} words dropped; "
          f"{n_merged} left out as covered by a more distinct one); "
          f"{len(cands)} total" + (f" incl. {what}" if has_orig else ""), flush=True)


# --- step 1b: consolidate same-idea candidates -----------------------------------------
# quest.py's own merge is deliberately strict (only wording-level duplicates), so many RD items still
# make the SAME move framed differently. Rating each one costs a web search and four judges and
# floods the report with near-repeats, so one more aggressive pass merges them before rating.



def consolidate(work, d, area, existing, fresh, enabled=True, keep_n=None):
    """Keep only the most distinct of `fresh` (the model selects them; `existing`, already in
    candidates.json, are always kept). Returns (fresh candidates kept, number left out). Each left-out
    item is recorded on the kept candidate that covers it as `variants`, and in consolidation.json; a
    left-out item the model maps to nothing is kept rather than lost."""
    keep_n = max(keep_n or KEEP_N, len(existing))
    if not enabled or not fresh or len(existing) + len(fresh) <= keep_n:
        return fresh, 0
    pool = existing + fresh
    old_ids = {c["id"] for c in existing}
    by_id = {c["id"]: c for c in pool}
    p = profile(d)
    kind = area.get("kind", "other") if area else "question"
    body = "\n".join(f"{c['id']}{' (already rated)' if c['id'] in old_ids else ''}: {c['question']}" for c in pool)
    existing_rule = ("Candidates marked (already rated) must all be kept; leave out new candidates they cover.\n"
                     if old_ids else "")
    ask = area["ask"] if area else F.scope_question(p, d, audience(d))
    prompt = F.consolidate_prompt(p, kind, keep_n, d["home_field"], audience(d), ask, body, existing_rule)
    res = ask_json(prompt, effort="low", want=dict)
    if res is None or not isinstance(res.get("keep"), list):
        print(f"{tag(area)}[scope] WARNING: consolidation reply unusable; keeping all candidates", flush=True)
        return fresh, 0
    keep = {str(x).strip() for x in res["keep"]} | old_ids
    cov = res.get("covered_by") if isinstance(res.get("covered_by"), dict) else {}
    drop, groups = set(), {}
    for c in fresh:
        if c["id"] in keep:
            continue
        k = str(cov.get(c["id"], "")).strip()
        if k in by_id and k in keep and k != c["id"]:
            drop.add(c["id"]); groups.setdefault(k, []).append(c)
    record = []
    for k, gone in groups.items():
        by_id[k].setdefault("variants", []).extend(
            {"id": c["id"], "method": c["method"], "question": c["question"]} for c in gone)
        record.append({"kept": k, "merged": [c["id"] for c in gone]})
    if record:
        prev = jload(os.path.join(work, "consolidation.json"), [])
        jsave(os.path.join(work, "consolidation.json"), prev + record)
    order = {str(x).strip(): i for i, x in enumerate(res["keep"])}
    kept = [c for c in fresh if c["id"] not in drop]
    kept.sort(key=lambda c: order.get(c["id"], len(order)))      # most distinct and novel first
    for i, c in enumerate(kept):
        c["priority"] = i + 1
    return kept, len(drop)


# --- step 2: ratings -------------------------------------------------------------------
# The prompts live in frameworks.py. Scholarly topic mode and scholarly areas of kind "question" use the v1
# prompts (SIGNIF / PRIOR / PRIOR_WEB / GAP / CONTRIB); other scholarly areas use the *_AREA prompts. The
# practical, creative and analytic frameworks share one rubric per criterion, in both modes.

def lit_text(c, p="scholarly"):
    """The benchmark summary (for scholarly: the literature), as fed to all four judges."""
    return F.lit_text(c, p)


def cmd_rate(a):
    d, area, work, kind = setup(a)
    p = profile(d)
    keys = judges(kind, p, d)
    cust = F.custom(d.get("categories"))
    cpath = os.path.join(work, "candidates.json")
    cands = jload(cpath)
    if not cands:
        sys.exit("candidates.json missing: run scope first.")
    if a.prior == "none" and p == "scholarly":
        sys.exit("--prior none is for the practical, creative and analytic frameworks. The scholarly judges "
                 "read a literature summary; use --prior llm for one without a web search.")
    field, aud = d["home_field"], audience(d)
    ev = evidence_text(d)
    evidence = d.get("evidence", [])
    materials = "; ".join(e["text"] for e in evidence if e.get("type") != "finding")
    findings = "\n".join(f"[{e['id']}] {e['text']}" for e in evidence if e.get("type") == "finding") or ev
    # scholarly question-kind areas use the v1 prompts; every other area is judged as a proposal
    use_area = area is not None and (p != "scholarly" or kind != "question")
    rq = rq_text(d)
    ak = {"title": area["title"], "kind_desc": F.kind_desc(p, kind)} if use_area else {}
    redo = {x for x in a.redo.split(",") if x} if a.redo else set()
    unknown = redo - set(keys) - {"prior"}
    if unknown:
        sys.exit(f"--redo: {', '.join(sorted(unknown))} is not in the {p} framework "
                 f"(use {', '.join(keys)} or prior).")
    if "prior" in redo:
        redo |= set(keys)
    for c in cands:
        c.setdefault("ratings", {})
        if c.get("prior") and F.stale(c["prior"], p):          # summarized under another framework
            c.pop("prior")
        for k in [k for k, r in c["ratings"].items() if F.stale(r, p)
                  or (k in cust and r.get("cdef") != cust[k].get("def"))]:   # a category redefined since
            c["ratings"].pop(k)
        for k in redo & set(keys):
            c["ratings"].pop(k, None)
        nv = c["ratings"].get("novelty")
        if p == "scholarly" and nv and nv.get("v") != NOVELTY_V:   # old "departure from usual approaches" judge
            c["ratings"].pop("novelty", None)
        if "prior" in redo:
            c.pop("prior", None)
    # phase 1: ONE benchmark search per candidate; its summary feeds all four judges
    need = [c for c in cands if not (c.get("prior") or {}).get("expected")] if a.prior != "none" else []
    t0 = time.time()
    web_deadline = t0 + a.deadline if a.deadline > 0 else None
    web_kw = dict(tools=a.web_tools, effort=a.web_effort, deadline=web_deadline)
    what = "literature" if p == "scholarly" else "benchmark"

    def ctx(c):
        """This candidate as the prompts see it (frameworks.py)."""
        pr = c.get("prior") or {}
        x = {"field": field, "audience": aud, "question": c["question"],
             "pq": c.get("prior_question") or c["question"], "lit": lit_text(c, p),
             "lit_web": pr.get("method") == "web", "ev": ev, "findings": findings, "materials": materials,
             "rq": rq, "use_area": use_area, "custom": cust, **ak}
        if a.prior == "none":       # no summary to calibrate against: the judge sees the rest of the set instead
            x["peers"] = [o["question"] for o in cands if o is not c]
        return x

    web_sys = F.web_sys(p, {"field": field, "audience": aud})

    def web_prompt(c):
        return F.web_prompt(p, ctx(c))

    def keep_prior(c, prior, how, method=None, model=None):
        if not prior.get("expected"):
            return False
        prior["method"] = method or a.prior
        if how:
            prior["batch"] = how
        prior["fw"] = p
        if model:
            prior["model"] = model
        c["prior"] = prior
        log(work, {"id": c["id"], "rating": "prior", **prior})
        for k in keys:                            # ratings made without this summary are stale
            c["ratings"].pop(k, None)
        return True

    def search_batch(group):
        """One claude call researches several candidates (parallel web searches inside it); any candidate
        the reply misses gets its own single search."""
        if len(group) > 1:
            items = "\n\n".join(f"=== ITEM {c['id']} ===\n{web_prompt(c)}" for c in group)
            ids = ", ".join(c["id"] for c in group)
            m = {}
            res = ask_json_web(F.web_batch(p, len(group), items, ids), system=web_sys,
                               tries=1, timeout=1500, meta=m, **web_kw) or {}
            group = [c for c in group if not (isinstance(res.get(c["id"]), dict)
                                              and keep_prior(c, res[c["id"]], len(group), model=m.get("model")))]
        for c in group:
            search(c)

    def model_prior(c, effort="medium", m=None):
        x = ctx(c)
        return ask_json(F.prior_prompt(p, x), effort=effort, system=F.prior_sys(p, x), tier="judge", meta=m) or {}

    def search(c):
        m = {}
        if a.prior != "web":
            keep_prior(c, model_prior(c, m=m), None, model=m.get("model"))
            return
        if web_deadline is None or time.time() < web_deadline - 5:
            if keep_prior(c, ask_json_web(web_prompt(c), system=web_sys, tries=1, meta=m, **web_kw) or {}, None,
                          model=m.get("model")):
                return
        # past the time limit, or the web search failed: the model's own knowledge, marked as such, so no
        # candidate is left unrated
        late = web_deadline is not None and time.time() >= web_deadline - 5
        keep_prior(c, model_prior(c, effort="low", m=m), None,
                   method="llm-after-deadline" if late else "llm-after-web-failed", model=m.get("model"))

    # phase 2: the four judges, each against that summary. They start for a candidate as soon as ITS
    # summary exists, so judging overlaps with the remaining searches.
    def judge_prompt(c, key):
        return F.judge_prompt(p, key, ctx(c))

    def one(job):
        c, key = job
        m = {}
        store(c, key, ask_json(judge_prompt(c, key), effort=a.judge_effort, tier="judge", meta=m), m.get("model"))

    def all_judges(c):
        """All missing judges for one candidate in a single call; any judge the reply misses runs alone."""
        m = {}
        F.run_judges(c["ratings"], keys, lambda k: judge_prompt(c, k),
                     lambda prompt, single: ask_json(prompt, effort=a.judge_effort, tier="judge", meta=m,
                                                     tries=2 if single else 1),
                     lambda k, res: store(c, k, res, m.get("model")))

    def store(c, key, res, model=None):
        if p == "scholarly" and key == "surprise" and res is not None:
            res = {**res, "elicited_prior": (c.get("prior") or {}).get("expected", "")}
        s = score_of(res)
        out = {**(res or {}), "score": s} if s is not None else {"error": "no parseable verdict", "score": None}
        if p == "scholarly" and key == "novelty":
            out["v"] = NOVELTY_V
        out["fw"] = p                             # which framework this score belongs to
        if key in cust:
            out["cdef"] = cust[key].get("def")    # the definition it was judged on
        if model:
            out["model"] = model                  # which model judged it
        c["ratings"][key] = out
        log(work, {"id": c["id"], "rating": key, **out})

    judge_pool, futs, flock, n_jobs = ThreadPoolExecutor(a.workers), [], threading.Lock(), [0]

    def submit_judges(c):
        if a.prior != "none" and not (c.get("prior") or {}).get("expected"):
            return
        todo = [k for k in keys if c["ratings"].get(k, {}).get("score") is None]
        if not todo:
            return
        with flock:
            n_jobs[0] += len(todo)
            if a.separate_judges:
                futs.extend(judge_pool.submit(one, (c, k)) for k in todo)
            else:
                futs.append(judge_pool.submit(all_judges, c))

    need_ids = {id(c) for c in need}
    for c in cands:
        if id(c) not in need_ids:
            submit_judges(c)
    if need:
        size = max(1, a.batch) if a.prior == "web" else 1
        groups = [need[i:i + size] for i in range(0, len(need), size)]
        print(f"{tag(area)}[rate] {what}: {len(need)} candidates, "
              + (f"web search in {len(groups)} calls of up to {size}"
                 + (f", time limit {a.deadline}s" if web_deadline else "") if a.prior == "web" else "model alone")
              + "; judges start as each call finishes", flush=True)

        def search_then_judge(group):
            search_batch(group)
            for c in group:
                submit_judges(c)
        pmap(search_then_judge, groups, a.web_workers if a.prior == "web" else a.workers)
        miss = [c["id"] for c in need if not (c.get("prior") or {}).get("expected")]
        late = [c["id"] for c in need if str((c.get("prior") or {}).get("method", "")).startswith("llm-after")]
        print(f"{tag(area)}[rate] {what} done ({time.time() - t0:.0f}s)"
              + (f"; {len(late)} without a web summary used the model's own knowledge" if late else "")
              + (f"; no summary for {', '.join(miss)} — rerun rate" if miss else ""), flush=True)
    for f in list(futs):                 # every search has finished, so no more jobs are added
        f.result()
    judge_pool.shutdown()
    jobs = range(n_jobs[0])
    jsave(cpath, cands)
    bad = sum(1 for c in cands if not complete(c, keys))
    print(f"{tag(area)}[rate] {'/'.join(keys)} for {aud}: {len(jobs)} ratings "
          f"({time.time() - t0:.0f}s)" + (f"; {bad} candidates incomplete — rerun rate" if bad else ""), flush=True)
    spent = M.record_spend(Q, a.out, "rate")
    if spent:
        print(f"{tag(area)}[rate] used {M.cost_line(spent)}", flush=True)


# --- step 3: rank + report ---------------------------------------------------------------

def ranked(cands, keys, p="scholarly", cats=None):
    return F.ranked(cands, keys, p, cats)


def field_lines(c, p="scholarly"):
    pr = c.get("prior") or {}
    lab = F.FW[p]["lit"]
    out = []
    for k in ("state_of_field", "attention", "open_questions"):
        if pr.get(k):
            out.append(f"- **{lab[k]}:** {pr[k]}")
    exp = pr.get("expected") or c["ratings"].get("surprise", {}).get("elicited_prior", "")
    if exp:
        out.append(f"- **{lab['expected']}:** {exp}")
    src = [x for x in pr.get("sources", []) if isinstance(x, dict)]
    if src:
        out.append("- **Sources found:** " + "; ".join(
            (f"[{x.get('author', '')} {x.get('year', '')}, *{x.get('title', '')}*]({x['url']})" if x.get("url")
             else f"{x.get('author', '')} {x.get('year', '')}, *{x.get('title', '')}*").strip() for x in src))
    return out


def why_of(c, k):
    r = c["ratings"].get(k, {})
    return r.get("gap" if k == "surprise" and r.get("gap") else "why", "")


def orig_label(area, p="scholarly"):
    return "Your current choice" if area else F.FW[p]["terms"]["orig"]


def entry(k, c, d, keys, area=None):
    r, p = c["ratings"], profile(d)
    if c["id"] == "ORIG" and area:
        body = [f"## {k}. ★ Your current choice\n", f"- **{area['title']}:** {area.get('current', '')}"]
    elif c["id"] == "ORIG" and p != "scholarly":
        body = [f"## {k}. ★ {orig_label(None, p)}\n",
                f"- **{F.FW[p]['terms']['thesis']}:** {d.get('current_thesis', '')}"]
    elif c["id"] == "ORIG":
        body = [f"## {k}. ★ Your current thesis\n"]
        if d.get("current_rq"):
            body.append(f"- **Research question:** {d['current_rq']}")
        if d.get("current_thesis"):
            body.append(f"- **Thesis:** {d['current_thesis']}")
    else:
        body = [f"## {k}. {c['question']}\n"]
    body += [f"- **{LABEL[j]} ({r[j]['score']}/5):** {why_of(c, j)}" for j in keys]
    body += field_lines(c, p)
    if c.get("variants"):
        body.append("- *Also covers (merged as the same idea):* "
                    + " | ".join(f"{v['id']} ({v['method']}): {v['question']}" for v in c["variants"]))
    body.append(f"- *Total {total(c, keys)}/{F.max_total(p, keys)}; id {c['id']}; source {c['method']}*\n")
    return body


def orig_text(d, area):
    """The author's own choice, as shown beside the brainstormed ideas."""
    if area:
        return area.get("current", "")
    if profile(d) != "scholarly":
        return d.get("current_thesis", "")
    return " ".join(x for x in [d.get("current_rq", ""),
                                f"Thesis: {d['current_thesis']}" if d.get("current_thesis") else ""] if x)


def row_data(rank, c, d, keys, area):
    p = c.get("prior") or {}
    text = orig_text(d, area) if c["id"] == "ORIG" else c["question"]
    return {
        "rank": rank, "id": c["id"], "src": c["method"], "orig": c["id"] == "ORIG", "text": text,
        "litsrc": p.get("method", ""),
        "s": {k: c["ratings"][k]["score"] for k in keys}, "total": total(c, keys),
        "why": {k: why_of(c, k) for k in keys},
        "lit": {k: p.get(k, "") for k in ("state_of_field", "attention", "open_questions", "expected")},
        "sources": [{"t": f"{x.get('author', '')} {x.get('year', '')}, {x.get('title', '')}".strip(),
                     "u": x.get("url", "")} for x in p.get("sources", []) if isinstance(x, dict)],
        "variants": [{"id": v["id"], "src": v["method"], "text": v["question"]} for v in c.get("variants", [])],
    }


def cmd_report(a):
    d, area, work, kind = setup(a)
    p = profile(d)
    keys, t = judges(kind, p, d), F.FW[p]["terms"]
    mx, cats = F.max_total(p, keys), d.get("categories")
    cands = jload(os.path.join(work, "candidates.json"))
    if not cands:
        sys.exit("candidates.json missing: run scope and rate first.")
    rk = ranked(cands, keys, p, cats)
    pos = {c["id"]: i + 1 for i, c in enumerate(rk)}
    orig = next((c for c in rk if c["id"] == "ORIG"), None)
    miss = [c["id"] for c in cands if not complete(c, keys)]
    score_line = (f"**Score.** {' + '.join(keys)} (each 1–5, max {mx}); {len(rk)} candidates rated.\n")
    if area:
        head = [f"# Rethink [{area['id']}]: {area['title']}\n",
                f"**{t['rq']}.** {rq_text(d)}  \n**Area.** {area['title']} ({kind})  \n"
                f"**{t['field']}.** {d['home_field']}  \n**Audience.** {audience(d)}  \n" + score_line]
    else:
        head = [f"# Rethink: {d.get('current_rq') or d['home_field']}\n",
                f"**{t['field']}.** {d['home_field']}  \n**Audience.** {audience(d)}  \n" + score_line]
    orig_line = ""
    if orig:
        r = orig["ratings"]
        orig_line = (f"{orig_label(area, p)} ranks {pos['ORIG']} of {len(rk)} — total {total(orig, keys)}/{mx} ("
                     + ", ".join(f"{k} {r[k]['score']}" for k in keys) + ")")
        head.append(f"> **{orig_line}**\n")
    L = head + [line for k, c in enumerate(rk[:TOP_HTML], 1) for line in entry(k, c, d, keys, area)]
    if orig and pos["ORIG"] > TOP_HTML:
        L += entry(pos["ORIG"], orig, d, keys, area)
    if miss:
        L.append(f"\nUnrated (rerun rate): {', '.join(miss)}")
    md = os.path.join(work, "rethink_report.md")
    with uopen(md, "w") as f:
        f.write("\n".join(L) + "\n")
    # compact terminal block: where the author's choice ranks + top 5, one line each
    out = [f"{tag(area)}{len(rk)} rated · score = {' + '.join(keys)} (max {mx})"]
    if orig_line:
        out.append(f"★ {orig_line}")
    for k, c in enumerate(rk[:TOP_PRINT], 1):
        sc = " ".join(f"{F.ABBR[j].lower()} {c['ratings'][j]['score']}" for j in keys)
        name = f"★ {orig_label(area, p)}" if c["id"] == "ORIG" else c["question"]
        out.append(f"{k}. [{total(c, keys)}/{mx} · {sc} · {c['id']} {c['method']}] {name}")
    if miss:
        out.append(f"Unrated (rerun rate): {', '.join(miss)}")
    print("\n".join(out))
    print(f"\nText version: {md}")


def cmd_serve(a):
    """The rethink workspace page (workspace.py): the user confirms the dossier, picks areas and follows the
    runs in the browser; this process runs scope -> rate -> report itself."""
    import workspace
    workspace.serve(a.out, sys.modules[__name__], port=a.port, open_page=not a.no_open,
                    auto_start=getattr(a, 'start', False))


def is_sketch(out):
    """True if the dossier in `out` is a design brief, which the sketch pipeline (sketch.py) runs."""
    d = jload(os.path.join(out, "dossier.json"), {}) or {}
    return d.get("display") == "sketch" or ("display" not in d and bool(d.get("brief")))


def _out_arg(argv):
    for i, x in enumerate(argv):
        if x == "--out" and i + 1 < len(argv):
            return argv[i + 1]
        if x.startswith("--out="):
            return x[6:]
    return None


def main():
    out = _out_arg(sys.argv[1:])
    if out and is_sketch(out):           # ideas with a visible form: scope -> rate -> draw -> report
        import sketch
        return sketch.main()
    ap = argparse.ArgumentParser(description="/rethink pipeline")
    sub = ap.add_subparsers(dest="cmd", required=True)
    area_help = "paper mode: the area id from dossier.json 'areas' (omit for topic mode)"
    model_help = ("the main model (brainstorm, consolidation): pass the model you are running as. "
                  "Default: RETHINK_MODEL, else the CLI's configured model")
    p = sub.add_parser("scope"); p.add_argument("--out", required=True); p.add_argument("--area", help=area_help)
    p.add_argument("--model", help=model_help)
    p.add_argument("--od", type=int, default=10); p.add_argument("--target", type=int, default=30)
    p.add_argument("--words", type=int, default=40); p.add_argument("--workers", type=int, default=16)
    p.add_argument("--more", action="store_true", help="add --target new RD questions to the existing run")
    p.add_argument("--no-consolidate", action="store_true",
                   help="skip the same-idea merge (keep every item quest.py returns)")
    p.add_argument("--keep-n", type=int, default=KEEP_N,
                   help="keep the N most distinct candidates after the brainstorm (default 20)")
    p = sub.add_parser("rate"); p.add_argument("--out", required=True); p.add_argument("--area", help=area_help)
    p.add_argument("--model", help=model_help + " (here it is only the judges' fallback)")
    p.add_argument("--workers", type=int, default=24, help="parallel judge calls")
    p.add_argument("--separate-judges", action="store_true",
                   help="one call per judge (4 per candidate) instead of all four in one call")
    p.add_argument("--judge-effort", default="low", help="effort for judge calls (low/medium/high)")
    p.add_argument("--prior", choices=["web", "llm", "none"], default="web",
                   help="what the judges read: a web-searched summary (default), the model's own summary, or "
                        "nothing (none: judges rate directly; not for the scholarly framework)")
    p.add_argument("--web-workers", type=int, default=12, help="parallel web-search calls")
    p.add_argument("--batch", type=int, default=2, help="candidates researched per web-search call (1 = one call each)")
    p.add_argument("--deadline", type=int, default=70,
                   help="seconds for the search phase; later candidates use the model's own knowledge (0 = no limit)")
    p.add_argument("--web-tools", default="WebSearch",
                   help="tools for the search (WebSearch = results only; WebSearch,WebFetch also opens pages)")
    p.add_argument("--web-effort", default="low", help="effort for search calls")
    p.add_argument("--redo", default="", help="comma list to re-rate: any of the framework's four criteria, or "
                                              "prior (prior = new search, re-rates all four)")
    p = sub.add_parser("report"); p.add_argument("--out", required=True); p.add_argument("--area", help=area_help)
    p = sub.add_parser("serve", help="local web page: review the dossier, pick areas, run, see results")
    p.add_argument("--out", required=True)
    p.add_argument("--model", help=model_help)
    p.add_argument("--port", type=int, default=0, help="default: any free port")
    p.add_argument("--no-open", action="store_true", help="don't open the page in the browser")
    p.add_argument("--start", action="store_true", help="start the run at once (no Start click; not paper mode)")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    M.use_main(Q, getattr(a, "model", None))      # also inherited by the steps the workspace starts
    try:
        if a.cmd == "serve" and P.no_local_browser():
            sys.exit(f"NO LOCAL PAGE: {P.no_local_browser()}, so the workspace page can't open in the "
                     "user's browser. Use the in-chat fallback flow instead.")
        if a.cmd in ("scope", "rate", "serve"):
            Q.ensure_login()                       # opens the Claude sign-in page if needed; no install
        {"scope": cmd_scope, "rate": cmd_rate, "report": cmd_report, "serve": cmd_serve}[a.cmd](a)
    except Q.FatalError as e:
        sys.exit(f"Stopped: {e}")


if __name__ == "__main__":
    main()
