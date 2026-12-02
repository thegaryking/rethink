#!/usr/bin/env python3
# Required Notice: Copyright 2026 Queenie Luo, Gary King, Michael Puett, and Michael D. Smith (https://gking.harvard.edu/quest/)
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""
/quest — a fast, streaming search quest with Recoding-Decoding components.

Same two random interventions as the paper's RD (a "**Related to NOUN**" priming
phrase and a 3-letter diverting stem), but FANNED OUT instead of chained: each
idea is one independent call, so dozens run at once and wall-clock time per wave
is about one model call. To keep RD's recoding (previous outputs in context),
every call continues a list that already holds the OD baseline plus a random
sample of ideas accepted so far, so the model is pushed past what is listed.
(The archived chain version chains ~10 diverted sentences per run: closer to
Algorithm 1, but serial.)

Streaming: an instant OD baseline is printed first ("[od] ..."), then every RD
idea that survives dedup is printed the moment it is accepted ("[+N] ..."), and
results.md is rewritten live.

Pipeline (all calls via the local `claude` CLI; stdlib only):
  generate  W parallel single-sentence RD calls
  correct   batches of B items -> one stem-aware corrector call (keeps
            unconventional words; only repairs broken stems/grammar)
  clean     deterministic post-clean (shared with /quest)
  dedup     stdlib near-verbatim filter on the fly; strict same-idea merge at end
"""
import argparse, json, math, os, random, re, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("rd_core", os.path.join(HERE, "rd_core.py"))   # shared RD core
Q = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(Q)


# --- one fanned-out RD call ----------------------------------------------------

def fast_one(prompt_rd, model, context):
    """One diverted sentence continuing a list that already holds `context`."""
    stem = Q.random_letter3()
    noun = random.choice(Q.NOUNS).upper()
    so_far = "".join(f"\n- {c}" for c in context)
    txt = Q.claude("Simulate a completion API and finish a SINGLE sentence following the "
                   f"given string, and return only the generated tokens. "
                   f"**Related to {noun}** {prompt_rd}:{so_far}\n- {stem}", model)
    if txt is None:
        return None
    first = txt.split("\n")[0]
    if "." in first and len(first.split(".")[0].split()) > 2:
        first = first.split(".")[0] + "."
    # model either continued the stem ("tel ...") or restarted the word ("Pastel ...")
    raw = first if first[:len(stem)].lower() == stem.lower() else stem + first
    return {"noun": noun, "stem": stem, "raw": raw.strip()}


# --- fast path: skip the corrector when the stem became a common word ---------

COMMON = set(w.lower() for w in Q.uopen(os.path.join(Q.VOCAB_DIR, "google-10000-english.txt")).read().split())


def looks_clean(raw):
    first = re.match(r"[A-Za-z][A-Za-z'\-]*", raw)
    if not first:
        return False
    parts = [x for x in first.group(0).lower().replace("'s", "").split("-") if x]
    short_ok = {"a", "an", "at", "by", "in", "no", "of", "on", "to", "up"}
    return bool(parts) and all(x in COMMON and (len(x) >= 3 or x in short_ok) for x in parts)


# model talking about the task instead of doing it ("The string ends with ...")
LEAK = re.compile(r"single (sentence|bullet|item|line)|needs? (completing|completion)|[\"'][A-Z][a-z]{1,2}[\"']|"
                  r"generated tokens|the (given )?string|continuation|"
                  r"complete (a|the) sentence|\\brelated to [A-Z]{3,}|^(working off|beginning with) [\"']", re.I)


# --- batched stem-aware corrector ---------------------------------------------

CORRECT = (
    "Each numbered line below is one brainstormed idea. Each line was forced to begin with a "
    "random 3-letter word stem (e.g. \"Pas\", \"Gri\", \"Gov\"), so the first word may be "
    "glued, misspelled, or a dangling fragment.\n"
    "Rules:\n"
    "1. Repair only broken words, stray stems, and clear grammar errors.\n"
    "2. Keep every real word, even an unusual one (\"Governor-style\", \"Grip-sole\"). Never "
    "replace a specific or unconventional detail with a more common one.\n"
    "3. If the first word is a meaningless fragment, delete just that fragment.\n"
    "4. Do not rephrase fluent text, add content, or merge lines.\n\n"
    "{items}\n\n"
    "Return only a JSON list of strings, one per input line, in the same order.")


def correct_batch(raws, model):
    body = "\n".join(f"{i+1}. {r}" for i, r in enumerate(raws))
    t = Q.claude(CORRECT.format(items=body), model) or ""
    try:
        out = json.loads(re.search(r"\[.*\]", t, re.S).group(0))
        if isinstance(out, list) and len(out) == len(raws) and all(isinstance(x, str) for x in out):
            return out
    except Exception:
        pass
    return raws                                   # fall back to uncorrected


# --- live output ----------------------------------------------------------------

SUMMARY = (
    "The user query is \"{req}\". Summarize and emphasize the novel ideas generated below for "
    "the user. You should start by saying \"The novel ideas surfaced include\" and name the most "
    "novel, specific ones, putting the important terms and ideas in **bold** (Markdown). Keep it "
    "to one short paragraph (at most 80 words). Only describe ideas "
    "in the list; do not add new ones. No preamble, no bullet points.\n\n"
    "Ideas:\n{rd}")


def summarize(base, od_items, items, model):
    t = Q.claude(SUMMARY.format(req=base, rd="\n".join(f"- {s}" for s in items)), model)
    return (t or "").strip()


def write_md(path, base, od_items, pool, final=False, summary=""):
    with Q.uopen(path, "w") as f:
        f.write(f"# Quest: {base}\n\n")
        if summary:
            f.write(f"## Summary\n\n{summary}\n\n")
        if od_items:
            f.write("## Obvious answers (ordinary decoding)\n\n")
            f.write("".join(f"- {s}\n" for s in od_items) + "\n")
        f.write(f"## {'Distinct' if final else 'New ideas so far'} (RD, fan-out): {len(pool.items)}\n\n")
        f.write("".join(f"{k}. {s}\n" for k, s in enumerate(pool.items, 1)))


# --- streaming to the chat without background-task events ------------------------
# --start launches the quest detached and returns at once; --peek blocks until the next
# milestone in <out>/stream.txt and prints only the lines the user hasn't seen yet.

IDEA = re.compile(r"^\s*\d+\. ")
END = re.compile(r"^(Done:|Stopped early:)")


def start_detached(argv, out):
    os.makedirs(out, exist_ok=True)
    argv = [a for a in argv if a != "--start"]
    if Q.IS_WIN:
        detach = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        detach = {"start_new_session": True}
    with Q.uopen(os.path.join(out, "run.log"), "a") as err:
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__)] + argv,
                             stdout=subprocess.DEVNULL, stderr=err, stdin=subprocess.DEVNULL, **detach)
    with Q.uopen(os.path.join(out, "pid"), "w") as f:
        f.write(str(p.pid))


def _alive(out):
    try:
        pid = int(Q.uopen(os.path.join(out, "pid")).read())
    except Exception:
        return False
    if Q.IS_WIN:   # os.kill(pid, 0) would TERMINATE the process on Windows
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        k.GetExitCodeProcess(h, ctypes.byref(code)); k.CloseHandle(h)
        return code.value == 259                       # STILL_ACTIVE
    try:
        os.kill(pid, 0); return True
    except OSError:
        return False


def peek(out, until, timeout=600):
    """until: 'od' | 'done' | an integer N (wait for N more new ideas)."""
    stream, posf = os.path.join(out, "stream.txt"), os.path.join(out, "peek_pos")
    pos = int(Q.uopen(posf).read()) if os.path.exists(posf) else 0
    t0, extra = time.time(), []
    while True:
        lines = Q.uopen(stream).read().splitlines() if os.path.exists(stream) else []
        new = lines[pos:]
        ended = any(END.match(l) for l in new)
        if until == "od":
            head = next((i for i, l in enumerate(new) if l.startswith("Obvious answers:")), None)
            cut = None if head is None else next((i for i in range(head + 1, len(new)) if not new[i].strip()), None)
            ready = cut is not None or ended
            show = new[:cut] if cut is not None else new
        elif until == "done":
            ready, show = ended, new
            fin = os.path.join(out, "final.txt")
            if ended and os.path.exists(fin):          # print the complete renumbered result
                for l in Q.uopen(fin).read().splitlines():
                    print(l)
                show = []
                pos = len(lines)
        else:
            idx = [i for i, l in enumerate(new) if IDEA.match(l)]
            ready = len(idx) >= int(until) or ended
            show = new[:idx[int(until) - 1] + 1] if len(idx) >= int(until) else new
        if ready:
            break
        if not _alive(out) and time.time() - t0 > 5:
            show, extra = new, ["Stopped early: the quest exited unexpectedly (see run.log)."]
            break
        if time.time() - t0 > timeout:
            show, extra = new, ["(still running; peek again)"]
            break
        time.sleep(0.5)
    for l in show + extra:
        print(l)
    Q.uopen(posf, "w").write(str(pos + len(show)))


def main():
    ap = argparse.ArgumentParser(description="Fast streaming RD quest via the local Claude Code CLI")
    ap.add_argument("--prompt", help="the quest (not needed with --more)")
    ap.add_argument("--target", type=int, default=20)
    ap.add_argument("--out", required=True)
    ap.add_argument("--model", default=None,
                    help="default: QUEST_MODEL, else the CLI's configured model (what /model last saved). A quest "
                         "runs on Opus 5.5 at most, and on Haiku 5.5 when little of the usage limit is left; "
                         "QUEST_BUDGET=off in the environment uses exactly this model")
    ap.add_argument("--fallback-model", default=None,
                    help="tried by the CLI when the model is overloaded or not available to this account")
    ap.add_argument("--corrector-model", default=None)
    ap.add_argument("--merge-model", default=None)
    ap.add_argument("--words", type=int, default=15)
    ap.add_argument("--od-n", type=int, default=5, help="obvious answers shown first")
    ap.add_argument("--workers", type=int, default=16, help="parallel generation calls")
    ap.add_argument("--correct-batch", type=int, default=6)
    ap.add_argument("--context", type=int, default=10,
                    help="accepted ideas sampled into each call's list-so-far (plus the OD list)")
    ap.add_argument("--max-calls", type=int, default=300, help="cap on generation calls")
    ap.add_argument("--jaccard", type=float, default=0.6)
    ap.add_argument("--no-merge", action="store_true")
    ap.add_argument("--no-od", action="store_true", help="skip the instant OD baseline")
    ap.add_argument("--more", action="store_true",
                    help="continue the quest in --out: keep its ideas and add --target new ones")
    ap.add_argument("--stall-window", type=int, default=60,
                    help="stop if the last N corrected items added < stall-rate new ideas")
    ap.add_argument("--stall-rate", type=float, default=0.05)
    ap.add_argument("--start", action="store_true", help="run detached; follow it with --peek")
    ap.add_argument("--peek", default=None, help="block until 'od', N more ideas, or 'done'; print new lines")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # Windows consoles
    except Exception:
        pass
    if args.peek:
        return peek(args.out, args.peek)
    if args.start:
        return start_detached(sys.argv[1:], args.out)
    os.makedirs(args.out, exist_ok=True)
    args.model = Q.model_id(args.model) or Q.env_model("QUEST_MODEL")     # None = the configured default
    Q.FALLBACK = Q.model_id(args.fallback_model)
    t0 = time.time()
    el = lambda: f"{time.time() - t0:5.1f}s"

    if not args.prompt and not args.more:
        ap.error("--prompt is required")
    base = (args.prompt or "").strip()
    lead = (f"Respond in bullet points. Do NOT include sub-bullets. "
            f"Limit each point to {args.words} words. ") if args.words else ""
    prompt_od = lead + base + f" Give exactly {args.od_n} items."
    prompt_rd = lead + base.rstrip(".")
    cmodel, mmodel = args.corrector_model or args.model, args.merge_model or args.model
    if not args.more:
      json.dump({**vars(args), "prompt_od": prompt_od, "prompt_rd": prompt_rd, "corrector": CORRECT,
               "merge": Q.MERGE}, Q.uopen(os.path.join(args.out, "config.json"), "w"), indent=2)
    md = os.path.join(args.out, "results.md")
    state_path = os.path.join(args.out, "state.json")
    _runlog = Q.uopen(os.path.join(args.out, "run.log"), "a")
    _stream = Q.uopen(os.path.join(args.out, "stream.txt"), "a" if args.more else "w")
    if not args.more and os.path.exists(os.path.join(args.out, "peek_pos")):
        os.remove(os.path.join(args.out, "peek_pos"))

    def say(msg=""):                                # user-facing line: stdout + stream.txt
        print(msg, flush=True); _stream.write(msg + "\n"); _stream.flush()

    def note(msg):                                  # diagnostics stay out of the user's view
        _runlog.write(f"[{el()}] {msg}\n"); _runlog.flush()
    mode = "a" if args.more else "w"
    log = Q.uopen(os.path.join(args.out, "calls.jsonl"), mode)
    items_log = Q.uopen(os.path.join(args.out, "items.jsonl"), mode)
    pool = Q.Pool(args.jaccard)
    spare = Q.Pool(args.jaccard)       # new ideas that arrive after the target; used only to refill after merging
    od_items, history = [], []
    if args.more:
        if not os.path.exists(state_path):
            sys.exit(f"--more: no previous quest found in {args.out}")
        st = json.load(Q.uopen(state_path))
        od_items, base = st["od_items"], st["prompt"]
        prompt_rd = lead + base.rstrip(".")
        pool.add(st["items"], st["meta"])
        args.no_od = True
        note(f"continuing: {len(pool.items)} ideas so far")
    args.target += len(pool.items)                 # --target counts NEW ideas
    first_idea_at = None
    c = {"calls": 0, "items": 0, "fast": 0, "launched": 0, "shown": len(pool.items), "start": len(pool.items)}

    def accept(meta, txt):
        nonlocal first_idea_at
        cleaned = [s for s in Q.post_clean(txt) if len(s.split()) >= 3 and not LEAK.search(s)]
        c["items"] += len(cleaned)
        for s in cleaned:
            items_log.write(json.dumps({**meta, "item": s}) + "\n")
            if len(pool.items) >= args.target:
                w = Q._words(s)
                if w and not any(len(w & o) / len(w | o) >= args.jaccard for o in pool._sets):
                    spare.add([s], [meta])
                continue
            new = pool.add([s], [meta])
            history.append(new)
            if new:
                first_idea_at = first_idea_at or time.time() - t0
                if c["shown"] == c["start"]:
                    say("New ideas:")
                c["shown"] += 1
                say(f"{c['shown']:>3}. {s}")

    def run_round():
        """Generate until the target is reached, the yield stalls, or max-calls. Returns 'target'|'stall'|'cap'."""
        nonlocal od_items
        gen, aux = ThreadPoolExecutor(args.workers), ThreadPoolExecutor(4)
        od_f = None if (args.no_od or od_items) else aux.submit(Q.claude, prompt_od, args.model)
        gen_fs, cor_fs, buf, why = set(), set(), [], "cap"

        def top_up():
            if od_f is not None:                      # wait for the OD seed list
                return
            while len(gen_fs) < args.workers and c["launched"] < args.max_calls:
                ctx = od_items + random.sample(pool.items, min(args.context, len(pool.items)))
                gen_fs.add(gen.submit(fast_one, prompt_rd, args.model, ctx)); c["launched"] += 1

        def flush():
            nonlocal buf
            cor_fs.add(aux.submit(lambda b=buf[:]: (b, correct_batch([x["raw"] for x in b], cmodel))))
            buf = []

        try:
            top_up()
            while gen_fs or cor_fs or buf or od_f:
                waiting = gen_fs | cor_fs | ({od_f} if od_f else set())
                if not waiting:
                    flush(); continue
                done, _ = wait(waiting, return_when=FIRST_COMPLETED)
                for f in done:
                    if f is od_f:
                        od_items = [s for s in Q.post_clean(f.result() or "") if len(s.split()) >= 3][:args.od_n]
                        note(f"OD baseline: {len(od_items)} items")
                        say("Obvious answers:")
                        for s in od_items:
                            say(f"  - {s}")
                        say("")                       # blank line closes the block (peek od)
                        write_md(md, base, od_items, pool); od_f = None
                    elif f in gen_fs:
                        gen_fs.discard(f); c["calls"] += 1
                        r = f.result()
                        if r:
                            log.write(json.dumps(r) + "\n")
                            if looks_clean(r["raw"]):
                                c["fast"] += 1; accept(r, r["raw"]); write_md(md, base, od_items, pool)
                            else:
                                buf.append(r)
                    elif f in cor_fs:
                        cor_fs.discard(f)
                        batch, fixed = f.result()
                        for meta, txt in zip(batch, fixed):
                            accept(meta, txt)
                        write_md(md, base, od_items, pool)
                recent = history[-args.stall_window:]
                if len(pool.items) >= args.target:
                    why = "target"; break                     # don't wait for in-flight calls
                if len(recent) >= args.stall_window and sum(recent) / len(recent) < args.stall_rate:
                    note(f"stalled: <{args.stall_rate:.0%} new in last {args.stall_window}")
                    why = "stall"; break
                if len(buf) >= args.correct_batch or (buf and not gen_fs and c["launched"] >= args.max_calls):
                    flush()
                top_up()
        finally:
            Q.cancel_all()                                    # kill calls still running
            gen.shutdown(wait=True, cancel_futures=True)
            aux.shutdown(wait=True, cancel_futures=True)
            Q._CANCELLED.clear()
        return why

    # before anything runs: how much of the usage limit is left decides the model, and a spent limit stops here
    try:
        args.model, usage, stepped = Q.budget(args.model)
    except Q.FatalError as e:
        say(f"Stopped early: {e}")
        sys.exit(1)
    if usage:
        note(f"usage: {json.dumps(usage)}")
    if stepped:
        say(stepped)
        say("")
    cmodel, mmodel = args.corrector_model or args.model, args.merge_model or args.model   # follow a stepped-down model
    note(f"start: model={Q.model_name(args.model)} workers={args.workers} target={args.target}")
    merges, fatal = [], ""
    try:
        for rnd in range(3):
            why = run_round()
            if args.no_merge or len(pool.items) < 2:
                break
            before = len(pool.items)
            merges += Q.merge(pool, base, mmodel)
            refill = 0
            for s, m in zip(spare.items, spare.meta):          # top back up from spare ideas
                if len(pool.items) >= args.target:
                    break
                refill += pool.add([s], [m])
            spare = Q.Pool(args.jaccard)
            note(f"merged: {before} -> {len(pool.items) - refill}" + (f", refilled {refill}" if refill else ""))
            if len(pool.items) >= args.target or why != "target":
                break
            note(f"{args.target - len(pool.items)} short after merging; generating more")
    except Q.FatalError as e:
        fatal = str(e)
        say(f"\nStopped early: {e}")
    summary = ""
    if pool.items:
        try:
            summary = summarize(base, od_items, pool.items, args.model)
        except Q.FatalError:
            pass
        if summary:
            say(f"\nSummary: {summary}")
    write_md(md, base, od_items, pool, final=True, summary=summary)
    json.dump(merges, Q.uopen(os.path.join(args.out, "merges.json"), "w"), indent=1)
    json.dump({"prompt": base, "od_items": od_items, "items": pool.items, "meta": pool.meta},
              Q.uopen(state_path, "w"))
    stats = {"seconds": round(time.time() - t0, 1), "first_idea_s": round(first_idea_at or -1, 1),
             "gen_calls": c["calls"], "fast_path": c["fast"], "items": c["items"], "distinct": len(pool.items), "od_items": len(od_items),
             "models": dict(Q.ANSWERED), "spent": Q.spent()}
    json.dump(stats, Q.uopen(os.path.join(args.out, "stats.json"), "w"), indent=1)
    note(f"done: {json.dumps(stats)}")
    new = len(pool.items) - c["start"]
    done_line = f"Done: {new} new ideas in {stats['seconds']:.0f} s. Saved to {md}"
    # final.txt = the complete, renumbered result. `--peek done` prints it, so the last chat
    # message holds everything (earlier interim messages may be collapsed by the terminal).
    final = []
    if od_items and not args.more:
        final += ["Obvious answers:"] + [f"  - {s}" for s in od_items] + [""]
    final.append("New ideas:" if not args.more else f"More new ideas ({c['start'] + 1}-{len(pool.items)}):")
    final += [f"{k:>3}. {s}" for k, s in enumerate(pool.items, 1) if k > c["start"]]
    if summary:
        final += ["", f"Summary: {summary}"]
    final += ["", done_line]
    with Q.uopen(os.path.join(args.out, "final.txt"), "w") as f:
        f.write("\n".join(final) + "\n")
    say(f"\n{done_line}")
    if fatal and len(pool.items) == c["start"]:      # nothing new and a hard stop: let the caller see it failed
        sys.exit(1)


if __name__ == "__main__":
    main()
