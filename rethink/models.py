"""
Which model runs each stage of /rethink.

  main    brainstorm (quest), consolidation, design selection, area set-up
          --model, else RETHINK_MODEL or QUEST_MODEL, else the CLI's configured default (what /model saved).
          The brainstorm itself, some fifty calls, runs on Opus 5.5 at most: a costlier model is capped there.
  judge   the benchmark search and the four judges
          RETHINK_JUDGE_MODEL, else Haiku 5.5; falls back to the main model if it is named
  draw    SVG sketches
          RETHINK_DRAW_MODEL, else Fable 5.2; falls back to Opus 5.5

A fallback is used by the CLI when the first model is overloaded or not available to the account. The
tiers are read from the environment, so a step started by the workspace runs on the same models as the
workspace itself.

Usage limits: the brainstorm (quest.py) and a drawing batch check how much of the account's usage limit is
left before they start (rd_core.budget), and step down as it fills: the brainstorm from Opus 5.5 to Haiku
5.5 at 80% used, drawings from Fable 5.2 to Opus 5.5 at 50%. A limit that is already used up stops the step
before any call is made. QUEST_BUDGET=off turns the cap and the check off; QUEST_BUDGET=0.5,0.8 sets the two
step-down points. The judges are always on the cheapest model.
"""
import re, threading
import json
import os
import time

JUDGE = "claude-haiku-5-5"
DRAW, DRAW_FALLBACK = "claude-fable-5-2", "claude-opus-5-5"
DRAW_LADDER = (DRAW, DRAW_FALLBACK, DRAW_FALLBACK)     # plenty of usage left / some / little: drawings never go below Opus
_PICKED = {}                                           # tier -> the model a usage check chose for this process


_SWITCH_LOCK = threading.Lock()
SWITCHED = {}                                          # tier -> sentence for the user, once a limit moved it


def limit_hit(message):
    """True when a reply says a usage limit is used up (one model's, e.g. "You've hit your Fable limit", or
    the account's), as opposed to a passing rate limit that a short wait fixes."""
    return bool(re.search(r"hit your .{0,40}limit|usage limit reached|out of (extra )?usage|limit will reset",
                          message or "", re.I))


def switch_on_limit(Q, name, model, fallback, message):
    """The tier's model hit its usage limit: run the rest of this process on `fallback` and return True, or
    False when there is nothing to fall back to (the caller then stops with the limit message)."""
    if not fallback or fallback == model:
        return False
    with _SWITCH_LOCK:
        if _PICKED.get(name) != fallback:
            _PICKED[name] = fallback
            reset = re.search(r"resets? (?:at )?([^.·]+)", message or "")
            SWITCHED[name] = (f"{Q.model_name(model)} reached its usage limit"
                              + (f" (it resets {reset.group(1).strip()})" if reset else "")
                              + f", so the rest ran on {Q.model_name(fallback)}.")
            print(f"[{name}] {SWITCHED[name]}", flush=True)
    return True


def tier(Q, name):
    """(model or None, fallback or None) for a tier. None as the model means the CLI's configured default."""
    main = Q.env_model("RETHINK_MODEL", "QUEST_MODEL")
    if name == "judge":
        m = _PICKED.get("judge") or Q.env_model("RETHINK_JUDGE_MODEL") or JUDGE
        return m, (main if main != m else None)
    if name == "draw":
        m = _PICKED.get("draw") or Q.env_model("RETHINK_DRAW_MODEL") or DRAW
        return m, (DRAW_FALLBACK if m != DRAW_FALLBACK else None)
    return main, None


def draw_by_budget(Q):
    """Before a drawing batch: check the usage limit and settle the draw model for this process. Returns a
    sentence for the user when the model was stepped down, else "". Raises Q.FatalError if the limit is used up."""
    _PICKED.pop("draw", None)
    model, usage, note = Q.budget(tier(Q, "draw")[0], DRAW_LADDER)
    _PICKED["draw"] = model
    return note


# --- what a run cost: each step appends its calls to <out>/usage.jsonl, and the pages add them up -------

def record_spend(Q, out, step, *more):
    """Append this process's calls (plus any records passed in, e.g. the brainstorm's own) to the run's ledger."""
    spent = Q.add_spent(Q.spent(), *more)
    if not spent:
        return spent
    try:
        with Q.uopen(os.path.join(out, "usage.jsonl"), "a") as f:
            f.write(json.dumps({"step": step, "at": round(time.time()), "spent": spent}) + "\n")
    except OSError:
        pass
    return spent


def run_spend(Q, out):
    """The whole run so far: {"usd": total at API prices, "by_model": {model: {"calls", "usd"}}}."""
    parts = []
    try:
        with Q.uopen(os.path.join(out, "usage.jsonl")) as f:
            for line in f:
                try:
                    parts.append(json.loads(line).get("spent"))
                except ValueError:
                    continue
    except OSError:
        pass
    by = Q.add_spent(*parts)
    return {"usd": round(sum(v["usd"] for v in by.values()), 2), "by_model": by}


def cost_line(spent):
    """'about $1.62 at API prices (claude-fable-5-2)', or '' when nothing was recorded."""
    usd = sum(v["usd"] for v in spent.values())
    return f"about ${usd:.2f} at API prices ({', '.join(sorted(spent))})" if spent else ""


def use_main(Q, model):
    """--model: the main model for this process and every step it starts."""
    m = Q.model_id(model)
    if m:
        os.environ["RETHINK_MODEL"] = m


def _ran_on(Q, out, step):
    """The model that made most of a step's calls in this run, from the ledger; None if the step has not run."""
    by = {}
    try:
        with Q.uopen(os.path.join(out, "usage.jsonl")) as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("step") == step:
                    by = Q.add_spent(by, rec.get("spent"))
    except OSError:
        return None
    return max(by, key=lambda m: by[m]["calls"], default=None)


def names(Q, out=None):
    """The models in words, for the pages: what each stage of the run in `out` ran on, where its ledger says;
    otherwise what it will start from ("main" is the brainstorm's model, so it shows the Opus cap)."""
    start = {"main": Q.planned(tier(Q, "main")[0]), "judge": tier(Q, "judge")[0],
             "draw": Q.planned(tier(Q, "draw")[0], DRAW_LADDER)}
    ran = {"main": "scope", "judge": "rate", "draw": "draw"}
    return {t: (out and _ran_on(Q, out, ran[t])) or Q.model_name(start[t]) for t in start}
