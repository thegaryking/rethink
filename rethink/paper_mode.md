# /rethink — paper mode

For a paper, chapter, plan, proposal or pitch with distinct parts. Runs scope → rate → report once per chosen **area**, each in `<out>/<area id>/`. Always a table. For non-scholarly frameworks read "research question" as the goal or brief and "thesis" as the current answer.

## P1 — Summary and areas in one pass

Read the **whole** document. Write the summary and the areas together; don't confirm the summary first. For ~15k+ words, run two subagents in parallel in one message: (a) items 1–2, (b) item 3.

1. **Summary**: the paper's abstract verbatim (`summary_kind: "abstract"`) or 1–3 sentences (`"summary"`). `evidence`: 6–15 one-line items typed `dataset|source|method|finding` (other frameworks: see `SKILL.md`). Fill `current_rq`, `current_thesis`.
2. ONE specific home field and ONE audience.
3. **3–7 areas** from this paper that could be rethought to raise its impact (e.g. "Close reading as the only method", "the 450 BCE periodization"). Each: a title of ≤7 words, a `kind` (`question|framing|interpretation|method|data|case|other`; practical: `goal|approach|framing|audience|resources|scope|other`; creative: `concept|form|voice|audience|medium|other`; analytic: `question|explanation|scenario|evidence|framing|other`), and the author's `current` choice. Prefer areas where the current choice is the field's default or the evidence could support more.
4. `meta` as in `SKILL.md`.
5. Write `<out>/dossier.json` with every area complete and **no `selected` field**. Post nothing about it in chat.

```json
{
  "meta": {"title": "the paper's own title, or a generated one", "title_generated": false,
           "authors": "as on the paper", "doc_type": "draft paper",
           "words": 12400, "pages": 38, "file": "chapter1.tex"},
  "profile": "scholarly", "display": "table",
  "current_thesis": "...", "current_rq": "...",
  "home_field": "Early China", "home_audience": "Early China historians",
  "summary": "the abstract, or 1–3 sentences", "summary_kind": "abstract|summary",
  "evidence": [{"id": "E1", "type": "dataset|source|method|finding", "text": "..."}],
  "constraints": "",
  "areas": [
    {"id": "A1", "title": "Close reading as the only method", "kind": "method",
     "current": "the author's current choice",
     "context": "what stays fixed, shown to the brainstorm",
     "ask": "the brainstorm question"}
  ]
}
```

The brainstorm sees only `context`, `ask`, field and audience.
- `context`: what alternatives must work with (method area: the RQ and data; data area: the RQ and method; framing area: the RQ and findings; question area: the evidence). Plain sentences, no internal periods.
- **Never put `current` in `context` or `ask`**: `scope` refuses 8+ consecutive words of it.
- `ask`: *"What other, more impactful and perhaps surprising {methods / sources of evidence / cases / framings} could {…}, for the audiences in {home_field}, {home_audience}?"* A `question` area uses the topic-mode question.

## P2 — The page

Start in the background: `python3 <skill_dir>/rethink.py serve --out <out> --model <your model ID>`

Post one message and stop: "I've opened the rethink workspace in your browser. Tick the areas you want and press Start; the title's "Abstract" holds the field, audience, research question and thesis if you want to check them. Progress and results appear on the page; press Finish there when you're done." Include the printed URL. Don't run scope/rate/report yourself.

When the page process exits, post a wrap-up: the **Shortlist** first if any; per finished area, where the current choice ranks and the top idea; the report paths; the areas not run. Ask: **"Want me to develop one of these, or rethink another area?"** Dossier changes asked in chat go into `dossier.json` (only while nothing is running).

Fallback (no page): post the summary and areas in chat, ask which to run, then run P3.

## P3 — Per area (fallback only)

Run each selected area as separate Bash calls in one message:

1. `python3 <skill_dir>/rethink.py scope --out <out> --area A1 --model <your model ID>`
2. `python3 <skill_dir>/rethink.py rate --out <out> --area A1` (with 2+ areas split workers, e.g. `--web-workers 12 --workers 12`)
3. `python3 <skill_dir>/rethink.py report --out <out> --area A1`

Post each report block verbatim with its `rethink_report.md` path, then ask the closing question above. Don't re-rank; flag in one line any problem the ratings missed.
