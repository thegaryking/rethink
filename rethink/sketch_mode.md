# /rethink — sketch mode

For ideas with a visible form (garments, products, furniture, logos, buildings, characters). Brainstorms designs, keeps 30, scores them, and draws the **20 best** as SVG line sketches. `/rethink-design` is this mode. Output folder: `./rethink/<slug>_<YYYYMMDD_HHMM>`.

## Dossier and page

Write `<out>/dossier.json`:

```json
{
  "meta": {"title": "Short title for the design brief", "title_generated": true, "doc_type": "design brief"},
  "display": "sketch", "profile": "creative",
  "query": "The user's own words for what to design, verbatim",
  "brief": "What to design and its intended use",
  "current_design": "",
  "home_field": "Specific design field",
  "home_audience": "The people this is for",
  "summary": "One to three sentences of context",
  "requirements": [{"id": "R1", "type": "requirement", "text": "A requirement from the request"}],
  "constraints": ""
}
```

- `query`: always fill it; it keeps every step designing the requested kind of thing (a web page is drawn as a wireframe, not as an object standing for it).
- `profile`: `creative`, or `practical` for objects judged on what they do (tools, devices).
- Requirement types: `requirement|constraint|material|reference`. Don't invent budgets, sizes or references.
- `current_design`: the current version from Step 0 of `SKILL.md`, described as a drawable layout; scored and drawn as `ORIG`.

Start `python3 <skill_dir>/rethink.py serve --out <out> --model <your model ID> --start` in the background. Tell the user the sketchbook is open and running; they can check "Abstract" meanwhile. Don't start a second pipeline. If the user asked for no page, run the commands below yourself.

## Commands (the page runs these)

1. `python3 <skill_dir>/rethink.py scope --out <out> --model <your model ID>`: 10 OD + 30 RD ideas, one selection keeps 30 with 2–5 word labels (`--more`, `--keep-n N`).
2. `python3 <skill_dir>/rethink.py rate --out <out>`: four judges per design, no web search (`--redo`).
3. `python3 <skill_dir>/rethink.py draw --out <out>`: draws the 20 best plus `ORIG` within a 175-second budget (`--ids Q003,Q017 --redo`, `--top N`, `--workers N`).
4. `python3 <skill_dir>/rethink.py report --out <out>`: writes `gallery.html` and `rethink_report.md`.

On the page, "+" beside the rating categories adds up to 3 of the user's own (saved as `categories` in the dossier, judged on every design, counted in the total), and × removes any category. The designs are then re-ranked, any that enter the best 20 are drawn, and the gallery is rewritten.

Without a search, surprise and novelty move together; say so if the user asks why a conventional, well-fitted design ranks low. Never substitute generic drawings for failed ones; report unfinished sketches.

## Wrap-up

After Finish, point to `gallery.html`, name the best-scored designs by label, where the current design ranks, and any unfinished sketches. Scores rank the written designs; look at the sketches before claiming anything about how they look.
