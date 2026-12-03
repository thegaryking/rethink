---
name: rethink
description: Rethink a research topic, a paper, a plan, an open question or a design brief for one target audience. Uses /quest to brainstorm alternatives, then scores them on the rating framework that fits the domain (scholarly, practical, creative or analytic; four scores each) and shows them on a local workspace page. Ideas that are claims or plans appear as a live, sortable table that fills in idea by idea; ideas with a visible form (garments, products, logos, furniture) are scored and the best 20 drawn as labelled SVG line sketches in a grid. The author's current choice is rated alongside the new ideas. Topic mode confirms a dossier before brainstorming; paper mode identifies areas to rethink and asks which to explore. Use when the user invokes /rethink or /rethink-design, or asks to rethink a research question, thesis, method, data, cases, framing, interpretation, strategy, plan, pitch, name, scenario or design.
---

# /rethink

Files: `rethink.py` runs the table, `sketch.py` the sketches, `frameworks.py` holds the frameworks and prompts, `models.py` picks the model per stage, `logo.html` is the animated logo both pages show, `engine/` is a bundled copy of /quest (refresh with `cp ../quest/quest.py ../quest/rd_core.py engine/` before a release; `test_frameworks.py` fails while they differ).

**Only on the user's own computer.** /rethink runs on the user's local Claude Code login and opens a page in their browser. It does not work in claude.ai chat, the Claude mobile app, or a Claude Code cloud session (claude.ai/code on the web). First run `sh <skill_dir>/find_python.sh`. If it prints `CLOUD`, or you have no shell tool, or you are running in claude.ai or the Claude app rather than Claude Code, stop: run nothing else and tell the user exactly this: "/rethink works only in Claude Code on your own computer (the terminal, the Claude desktop app with a local session, or VS Code/JetBrains), not in claude.ai or a cloud session. Install Claude Code from https://claude.com/claude-code, open it on your computer, and say: Install the rethink skill from gking.harvard.edu/rethink"

**Python.** Use the path `find_python.sh` prints wherever this says `python3`. Never run a bare `python3` to check (it opens an install dialog on Macs without developer tools). On Windows use `py -3`, or a `python` from `where python` outside `WindowsApps`. If it prints `NONE`, tell the user /rethink needs Python 3 and stop.

Out dir `<out>` = `./rethink/<slug>_<YYYYMMDD_HHMM>`. Write commands out in full.

## Step 0 — Route

Read the input (.pdf: Read with `pages`; .docx: `textutil -convert txt -stdout <file>`).

**Find the current version.** If the request points to something that exists (a site, file, draft, paper, product, name, "my/our X"), find it yourself (working directory, then the web) without asking. Enter it only as `ORIG` (`current_design` in sketch mode, `current_thesis`/`current_rq` in topic mode), never in any other field: the brainstorm must not see it.

Decide three things and tell the user in one line, with the current version found (or none); let them override.

**1. Display.** Could a viewer tell two ideas apart from a line drawing alone?
- **Sketch** (garments, products, furniture, logos, buildings, characters) → follow `sketch_mode.md`.
- **Table** (questions, theses, methods, strategies, names, slogans, scenarios) → continue.

**2. Framework (`profile`).** Four scores each, 1–5, max 20.

| `profile` | Scores | Judged against | Use for |
|---|---|---|---|
| `scholarly` | significance, surprise, contribution, novelty | published scholarship | research in any discipline |
| `practical` | utility, relevance, surprise, novelty | current practice | strategy, policy, products, programs, engineering, grant and business pitches |
| `creative` | appeal, relevance, surprise, novelty | existing work of the kind | designs, names, slogans, stories, campaigns |
| `analytic` | stakes, plausibility, surprise, novelty | prevailing assessments | risks, scenarios, explanations, forecasts |

Pick by what "good" means to the audience: new knowledge, a problem solved, a response wanted, or a sound judgment. A grant proposal for funders is practical.

**3. Mode** (table only), by structure:
- **Paper mode**: the input has two or more distinct parts (question, method, data, findings; or goal, approach, audience, resources) → follow `paper_mode.md`.
- **Topic mode**: anything else → continue.

**Models.** Pass `--model <your exact model ID>` to `serve` (and `scope` in the fallback). The brainstorm runs on that model, capped at Opus 5.5; search and judges on Haiku 5.5; sketches on Fable 5.2. The scripts step down to cheaper models as the usage limit fills, and stop with the reset time if it is used up: tell the user and don't retry before then. `QUEST_BUDGET=off` disables this. Costs go to `<out>/usage.jsonl`.

**The user works on the local page, not the terminal.** Start `python3 <skill_dir>/rethink.py serve --out <out> --model <your model ID> --start` in the background (`run_in_background: true`; no `--start` in paper mode). The page runs scope → rate → report itself. If `serve` exits with `NO LOCAL PAGE` because the session runs in the cloud, stop with the message above; for any other reason, say so in one line and use the in-chat fallback.

## Topic mode

### T0 — Dossier, then the page

1. `short_title`: the question or brief in 7 words at most.
2. `summary`: 1–3 sentences (`summary_kind: "summary"`), or the input's own abstract verbatim (`"abstract"`). Fill `evidence`, `current_rq`, `current_thesis`.
3. ONE specific `home_field` and ONE `home_audience` (e.g. `Early China` / `Early China historians`).
4. Fill `meta`.
5. Write `<out>/dossier.json` without showing it in chat, start the page with `--start`, and post: "I've opened the rethink workspace in your browser and the run has started. Progress and results appear on the page; press Finish there when you're done. You can check "Abstract" under the title while it runs." Include the printed URL. If the output says `SIGN-IN NEEDED`: "A Claude sign-in page has opened in your browser. Click Authorize there (needed only once) and the workspace opens right after." Add the link from the `SIGN-IN LINK:` line, in case no page opened. Never ask the user to install anything.

```json
{
  "meta": {"title": "the author's own title, or a generated one", "title_generated": false,
           "authors": "", "doc_type": "abstract", "words": 0, "pages": 0, "file": ""},
  "profile": "scholarly", "display": "table",
  "current_thesis": "the author's thesis, or \"\"",
  "current_rq": "the author's research question, or \"\"",
  "short_title": "7 words at most",
  "home_field": "e.g. Early China",
  "home_audience": "e.g. Early China historians",
  "summary": "1–3 sentences, or the input's own abstract", "summary_kind": "summary|abstract",
  "evidence": [{"id": "E1", "type": "dataset|source|method|finding", "text": "..."}],
  "constraints": ""
}
```

- **`scholarly`**: `evidence` = 6–15 items the author has. The brainstorm sees only `evidence`, field and audience; the question and thesis are rated together as `ORIG`.
- **Other frameworks**: `current_rq` = the goal, brief or question (the brainstorm sees it). `current_thesis` = the author's current answer, hidden and rated as `ORIG`; never quote it elsewhere (`scope` refuses 8+ consecutive words of it). `evidence` = up to ~12 items typed `fact|requirement|constraint|resource` (practical), `requirement|constraint|material|reference` (creative) or `fact|indicator|source|constraint` (analytic). Add `ask`: *"What other, more impactful and perhaps surprising {ways to … / names for … / explanations of …} could {…}, for {home_audience}?"*

`meta.title`: the author's title verbatim, else a generated one (≤12 words, `title_generated: true`). Leave out unknown fields; never guess an author.

When the page process exits, post a short wrap-up: the **Shortlist** first if any, where the original ranks, the top idea, the report path. Then ask: **"Want me to develop one of these further, or rethink again with a different emphasis?"**

**Fallback (no page):** show summary, field, audience, framework and evidence in chat, ask the user to correct them (especially field and audience), then run T1–T3, posting each printed line.

### T1 — Scope (~1 min)

`python3 <skill_dir>/rethink.py scope --out <out> --model <your model ID>`

10 OD + 30 RD ideas, consolidated to the 20 most distinct (`--keep-n N`), plus `ORIG`.

### T2 — Rate (~1 min)

`python3 <skill_dir>/rethink.py rate --out <out>`

A literature review (web search) per candidate, then the four judges against it. Rerunning fills in only what is missing. Options: `--prior llm|none`, `--redo prior` or `--redo <criterion>`, `--web-workers N`, `--workers N`.

### T3 — Report

`python3 <skill_dir>/rethink.py report --out <out>`

Ranks by total and writes `rethink_report.md`. On the page, "+" beside Total adds up to 3 rating categories of the user's own (saved as `categories` in the dossier, judged on every idea, counted in the total), and × on a column header removes any category. The page saves `<out>/rethink_ideas.html` and pins in `<out>/pins.json`. In the fallback, post the printed block verbatim and ask the closing question above. Don't re-rank; if a top idea has a problem the ratings missed, say so in one line.

## Checks

`python3 <skill_dir>/test_frameworks.py` and `python3 <skill_dir>/test_sketch.py` run offline. A change to a scholarly prompt fails the golden test in `golden_scholarly.json`.
