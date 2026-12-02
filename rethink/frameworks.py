"""
Rating frameworks for /rethink: what an idea is scored on, and against what.

A dossier's `profile` picks one of four frameworks. Each has four criteria scored 1-5 (max 20): two that
say what "good" means in that domain, plus surprise and novelty.

  scholarly   significance, surprise, contribution, novelty   judged against published scholarship
  practical   utility, relevance, surprise, novelty             judged against current practice
  creative    appeal, relevance, surprise, novelty              judged against existing work of the kind
  analytic    stakes, plausibility, surprise, novelty         judged against prevailing assessments

The scholarly prompts are the original /rethink prompts, unchanged (test_frameworks.py holds them to
that). The other three share one rubric per criterion and one search prompt, worded per profile.

Both pipelines use this module: rethink.py (rated table) and sketch.py (rated sketches).
"""
import re

# --- scholarly: the original prompts and vocabulary, unchanged ------------------------------------------

SCOPE_Q = ("What larger and more impactful, perhaps surprising questions, can we answer using the evidence "
           "above, to the audiences in {home_field}, {home_audience}?")

KINDS = ["question", "framing", "interpretation", "method", "data", "case", "other"]
KIND_DESC = {
    "question": "an alternative research question",
    "framing": "an alternative theoretical framing, or a different scholarly conversation the work could join",
    "interpretation": "an alternative interpretation of the findings",
    "method": "an alternative method or analytic strategy",
    "data": "an alternative or additional body of evidence or sources",
    "case": "an alternative case selection, comparison set, or scope of cases",
    "other": "an alternative choice",
}

JUDGES = ["significance", "surprise", "contribution", "novelty"]
MAX_TOTAL = 5 * len(JUDGES)
NOVELTY_V = "rarity2"     # novelty ratings without this stamp are from the old (departure) judge -> re-rated

CONSOLIDATE = """Below are candidate {what_pl} for a study in {field}, intended for {audience}. Each has an ID.

{ask}

{items}

Select {n} candidates, or all candidates if there are fewer than {n}, to maximize the range of genuinely different ideas represented.

A candidate is covered by a selected candidate if {audience} would consider them the same proposal: the same core move, requiring essentially the same study and supporting the same kind of claim. Differences alone do not establish distinctness when they concern:
- Wording, tone, or framing.
- Illustrative examples, periods, texts, or anecdotes.
- Scope or emphasis.
- Labels or theory names for the same mechanism or contrast.
- Sub-parts or restatements of the same proposal.

Prefer candidates that require different evidence or analysis, or support genuinely different conclusions. Ask: would someone who read the other selected candidates learn something substantially new from this one?

Select for distinctness, not quality, safety, or familiarity. Prioritize unusual ideas not represented elsewhere. Among mutually covering candidates, keep the most specific and complete version.

{existing_rule}

Return only JSON in this format:
{{"keep": ["Q003", "Q017"], "covered_by": {{"Q021": "Q003", "Q030": "Q017"}}}}

Requirements:
- "keep": List every selected ID in priority order, starting with the candidate most distinct from the others and least studied in {field}, followed by decreasing distinctness and novelty.
- "covered_by": Map every unselected ID to the selected candidate that covers it, or to the closest selected candidate if none covers it."""

SIGNIF = """Field: {field}
Audience: {audience}

RESEARCH QUESTION
{question}

CURRENT SCHOLARSHIP (web-search summary)
{literature}

Assess the question’s significance to {audience} within {field}, using only the scholarship above. Consider its prominence in current debates, the extent of research addressing it, and whether it remains unresolved.

Assign a score from 1 (marginal to the field) to 5 (one of the field’s central unsolved questions).

Return only valid JSON with an integer score and a two-sentence explanation:
{{"score": 1, "why": "First sentence. Second sentence."}}"""

PRIOR_SYS = """You are a senior scholar in {field}, addressing {audience}. Present the field’s prevailing view, not personal opinions."""

PRIOR = """A team plans to investigate:
{question}

Materials:
{materials}

State the answer that the prevailing view in the relevant field would predict before seeing the results. If no clear prevailing expectation exists, say so; do not invent a consensus.

Return only valid JSON, with "expected" containing at most 50 words:
{{"expected": "Expected answer"}}"""

PRIOR_WEB_SYS = """You are a research assistant for {audience} in {field}. Search the web and report findings from published scholarship, not your own opinions."""

PRIOR_WEB = """Establish the current state of published scholarship on this question in {field}:

{question}

Use web search to find relevant books, journal articles, review essays, and handbook chapters. If no work addresses the question directly, use the closest related literature. Search in English and, where relevant, Chinese or other languages used in the field. Use search results only; do not open pages. Two or three searches are usually sufficient.

Assess:
- The prevailing view and main competing positions or disputes.
- How much literature addresses the question directly and how central it is to current debates.
- What remains unresolved.
- What answer the scholarship would lead one to expect.

Ignore any preliminary findings or numbers from the team included in the question. Report only what published scholarship supports. Do not infer a consensus where none is clear, and acknowledge insufficient evidence. Cite only works found in your searches, each with a real URL; do not invent sources.

Return only valid JSON in this structure, observing the word limits:
{{
  "state_of_field": "Prevailing view and main positions or disputes; at most 120 words.",
  "attention": "Volume of directly relevant work and centrality to current debates; at most 50 words.",
  "open_questions": "Unresolved issues; at most 50 words.",
  "expected": "Answer current scholarship would lead one to expect; at most 50 words.",
  "sources": [
    {{"author": "...", "year": "...", "title": "...", "url": "..."}}
  ]
}}"""

PRIOR_WEB_AREA = """A research team studying:
{rq}

is reconsidering {title} and weighing this {kind_desc}:
{proposal}

Establish the current state of published scholarship on the proposal, independent of the team’s preliminary results.

Search instructions:
- Use web search to find books, journal articles, review essays, or handbook chapters using this approach, framing, or reading for the research question. If none are found, use the closest related topics in {field}.
- Search in English and, where relevant to the field, Chinese or other languages.
- Use search results only; do not open pages. Two or three searches are usually sufficient.

Assess:
- How scholarship typically handles {title} for questions like this, including major positions and disputes.
- How widely this proposal has been used for this question or closely related ones, and its prominence in current debates.
- What remains unresolved.
- What the literature would lead one to expect the proposal to show or yield.

Rules:
- Ignore any preliminary numbers or findings in the team’s text.
- Cite only published works found in your searches, each with a real URL. Do not invent sources.
- State when the literature lacks a clear prevailing view or the search evidence is insufficient.

Return only valid JSON in this structure, observing each word limit:
{{"state_of_field": "Typical treatment, major positions, and disputes; at most 120 words",
  "attention": "Extent of prior use and prominence in current debates; at most 50 words",
  "open_questions": "Unresolved issues; at most 50 words",
  "expected": "Expected findings or contributions based on the literature; at most 50 words",
  "sources": [{{"author": "...", "year": "...", "title": "...", "url": "..."}}]}}"""

PRIOR_WEB_BATCH = """For each of the {n} items below, assess the current state of published scholarship according to that item's instructions.

- Search for multiple items in parallel. Two or three searches per item are usually sufficient.
- Use only search results; do not open pages.
- Keep findings separate. Share sources or conclusions across items only when they genuinely apply to both.

{items}

Return only a valid JSON object with item IDs ({ids}) as keys and each item's requested JSON object as its value."""

JUDGES_ALL = """Complete each of the {n} rating tasks below independently, following its instructions without considering the other tasks. All tasks concern the same proposal.

{tasks}

Return only a valid JSON object with task names ({names}) as keys and each task’s requested JSON object as its value."""

GAP = """Evaluate how far the reported findings depart from the field’s prior expectation, recorded before the findings were shown. Use the research question and audience as context.

Field: {field}
Audience: {audience}
Research question: {question}
Prior expectation: {expected}

Reported findings:
{findings}

Assign one score:
5 = Opens a completely new perspective or line of inquiry.
4 = Substantially reshapes an existing perspective or redirects an established line of inquiry.
3 = Meaningfully extends or qualifies an existing perspective without fundamentally changing it.
2 = Adds minor refinements or details within an existing perspective.
1 = Reinforces an existing perspective without meaningfully extending it, or does not address the research question.

Return only valid JSON with an integer score from 1 to 5 and a gap description of at most 40 words contrasting the prior expectation with the reported evidence:
{{"score": 1, "gap": "..."}}

Replace the example score with an integer from 1 to 5."""

CONTRIB = """Assess how much a convincing answer to the research question, using the available evidence, would advance {field} for {audience}.

AVAILABLE EVIDENCE
{evidence}

RESEARCH QUESTION
{question}

CURRENT SCHOLARSHIP (web-search summary)
{literature}

Evaluate the contribution against what the summarized scholarship has established and leaves unresolved, not your general impression of the field.

Assign an integer score from 1 to 5:
- 5: Would reshape a central debate or open a new line of research.
- 1: Trivial, already settled, or unanswerable with the available evidence.
- 2–4: Intermediate levels of contribution.

Return only JSON with an integer "score" and a two-sentence "why":
{{"score": 1, "why": "First sentence. Second sentence."}}"""

SIGNIF_AREA = """Field: {field}
Audience: {audience}

STUDY RESEARCH QUESTION
{rq}

STUDY COMPONENT UNDER REVIEW
{title}

PROPOSAL ({kind_desc})
{proposal}

CURRENT SCHOLARSHIP (web-search summary)
{literature}

Assess the proposal’s significance to {audience} in {field}. Base your judgment only on the scholarship above, considering:
- How central the issue is to current debates.
- How much scholarship addresses it.
- Whether it remains unresolved.

Assign an integer score from 1 to 5:
1 = marginal to the field.
5 = addresses one of the field’s central unresolved problems.

Return only JSON with this structure:
{{"score": <integer from 1 to 5>, "why": "<two-sentence explanation>"}}"""

NOVELTY = """Field: {field}
Audience: {audience}

RESEARCH QUESTION OF THE STUDY
{rq}

PART OF THE STUDY BEING RECONSIDERED: {title}
PROPOSAL ({kind_desc})
{proposal}

CURRENT SCHOLARSHIP ON THIS PROPOSAL (summarized from a web search)
{literature}

""" + "{novelty_rule}"

NOVELTY_RULE = """Assess NOVELTY for {audience} as the rarity of scholarly coverage in {field}.

Evaluate the proposal’s underlying subject—its topic, theme, body of evidence, or approach—not its exact wording or specific framing. A fresh angle on a heavily studied subject still scores low. Use the scholarship above, especially the amount of published work identified, and established knowledge of the field’s coverage. Assess rarity only, not quality, importance, or surprise.

For example, in pre-Qin China, military history has thin coverage (high novelty), while philosophy has extensive coverage (low novelty).

Score:
5 = Almost no published work; a neglected subject or approach.
4 = Only a handful of studies; clearly marginal to the field.
3 = Some published work; not a main research area.
2 = Well studied; regularly covered in books and articles.
1 = Saturated; among the field’s most studied subjects or standard approaches.

Return only JSON, with an integer score from 1 to 5 and a two-sentence explanation:
{{"score": 1-5, "why": "two sentences"}}"""

NOVELTY = NOVELTY.replace("{novelty_rule}", NOVELTY_RULE)

NOVELTY_Q = """Field: {field}
Audience: {audience}

RESEARCH QUESTION
{question}

CURRENT SCHOLARSHIP ON THIS QUESTION (summarized from a web search)
{literature}

""" + NOVELTY_RULE

CONTRIB_AREA = """You are evaluating a proposed change to a study.

Field: {field}
Audience: {audience}

Research question:
{rq}

Available evidence:
{evidence}

Part of the study being reconsidered: {title}
Proposal type: {kind_desc}
Proposal:
{proposal}

Current scholarship on this proposal (summarized from a web search):
{literature}

Assess how much the proposal would advance the field for {audience} if implemented convincingly using the available evidence or additional evidence the author could realistically obtain. Base your judgment on what the summarized scholarship has established and what remains unresolved, not on your general impression of the field.

Assign an integer score from 1 to 5:
- 5: Would reshape a central debate or open a new line of research.
- 1: Trivial, already established, or unsupported by available or realistically obtainable evidence.
- 2–4: Intermediate levels of contribution.

Return only JSON in this format:
{{"score": <integer from 1 to 5>, "why": "<exactly two sentences; name any additional evidence needed>"}}"""

LABEL = {"significance": "Significance", "surprise": "Surprise", "contribution": "Contribution",
         "novelty": "Novelty"}
JUDGE_DESC = {
    "significance": "how central the issue is in current debates",
    "surprise": "how far your findings depart from what scholarship expects",
    "contribution": "how far a convincing answer would advance the field",
    "novelty": "how rarely the field has studied it (5 = neglected, 1 = saturated)",
}

ADD_AREA = """A scholar in {field}, writing for {audience}, wants to explore alternatives for one area of a draft paper.

RESEARCH QUESTION: {rq}
SUMMARY: {summary}
AVAILABLE EVIDENCE:
{evidence}

AREA TO RETHINK: {title}
AREA TYPE: {kind}
CURRENT CHOICE: {current}

Return a JSON object with exactly two keys: {{"context": "...", "ask": "..."}}.

context:
State what the alternatives must work with and what remains fixed, based on the area type:
- Method: the research question and data
- Data: the research question and method
- Framing or interpretation: the research question and findings
- Question: the evidence

Use plain sentences. Use periods only to end sentences, not in abbreviations or decimals.

ask:
Write one question using the appropriate template:
- Method, data, framing, or interpretation: "What other, more impactful and perhaps surprising [methods / sources of evidence / cases / framings / readings of these findings] could [relevant action], for the audiences in {field}, {audience}?"
- Question: "What larger and more impactful, perhaps surprising questions, can we answer using the evidence above, to the audiences in {field}, {audience}?"

Choose the alternative type that matches the area. Never mention or paraphrase the current choice in either field; it is evaluated separately.

Return only the JSON object."""


def score_of(res):
    try:
        return int(round(float(res.get("score"))))
    except (TypeError, ValueError, AttributeError):
        return None


def total(c, keys):
    r = c["ratings"]
    return sum(r[k]["score"] for k in keys if r.get(k, {}).get("score") is not None)


def complete(c, keys):
    return all(c["ratings"].get(k, {}).get("score") is not None for k in keys)


# --- the four frameworks ---------------------------------------------------------------------------------

LABEL.update({"utility": "Utility", "relevance": "Relevance", "appeal": "Appeal", "stakes": "Stakes",
              "plausibility": "Plausibility"})
ABBR = {"significance": "Sig", "surprise": "Sur", "contribution": "Con", "novelty": "Nov", "utility": "Uti",
        "relevance": "Rel", "appeal": "App", "stakes": "Stk", "plausibility": "Pla"}

FW = {
    "scholarly": {
        "label": "Scholarly", "blurb": "research in any discipline, judged against published scholarship",
        "keys": JUDGES, "tiebreak": ["contribution", "significance", "novelty"], "desc": JUDGE_DESC,
        "bench": "published scholarship",
        "kinds": KINDS, "kind_desc": KIND_DESC,
        "what_pl": {"question": "research questions", "framing": "framings", "interpretation": "interpretations",
                    "method": "methods", "data": "sources of evidence", "case": "cases or comparison sets"},
        "lit": {"state_of_field": "Current scholarship", "attention": "Attention to this question",
                "open_questions": "Still open", "expected": "What the field expects now"},
        "terms": {"summary": "Abstract", "rq": "Research question", "thesis": "Thesis",
                  "ev_box": "Evidence detected", "ev_col": "Evidence", "ev_add": "+ Add evidence",
                  "ev_types": ["finding", "dataset", "source", "method"],
                  "orig": "Your current thesis", "field": "Home field",
                  "bench": "Current scholarship", "expected": "What the field expects",
                  "bench_the": "the scholarship", "own": "the model's own knowledge of the field",
                  "rail": "Literature", "unit": "work", "search_noun": "literature search",
                  "check": "the question and thesis", "example": "e.g. the 450 BCE periodization"},
    },
    "practical": {
        "label": "Practical", "blurb": "strategy, policy options, products, programs, engineering, pitches; "
                                       "judged against current practice",
        "keys": ["utility", "relevance", "surprise", "novelty"], "tiebreak": ["utility", "relevance", "novelty"],
        "desc": {"utility": "how much it would help reach the goal if carried out well",
                 "relevance": "how well it fits the brief, its constraints and the resources at hand",
                 "surprise": "how far it departs from what practitioners would ordinarily do",
                 "novelty": "how rarely this approach is already used (5 = almost never, 1 = standard)"},
        "bench": "current practice", "bench_title": "CURRENT PRACTICE",
        "usual": "what practitioners would ordinarily do here",
        "kinds": ["goal", "approach", "framing", "audience", "resources", "scope", "other"],
        "kind_desc": {"goal": "an alternative goal or problem to solve",
                      "approach": "an alternative approach or way of doing it",
                      "framing": "an alternative framing of the case for it",
                      "audience": "an alternative audience, user or beneficiary",
                      "resources": "an alternative set of resources, partners or inputs",
                      "scope": "an alternative scope, scale or sequence", "other": "an alternative choice"},
        "what_pl": {"": "options"},
        "scope_q": "What other, more impactful and perhaps surprising ways could {audience} achieve this, "
                   "given the facts above?",
        "search": {"what": "current practice",
                   "sources": "what organizations and practitioners already do (case studies, reports, product "
                              "or program pages, official guidance, news)",
                   "state": "how this is usually handled, the main alternatives in use, and what is known "
                            "about how well they work",
                   "attention": "how widely this approach is already used or offered",
                   "expected": "what a practitioner would ordinarily do here",
                   "j_attention": "how widely this approach is already used or offered",
                   "j_open": "what current practice has not solved",
                   "j_expected": "what a practitioner would ordinarily do here"},
        "prior_q": "what would a practitioner ordinarily do here?",
        "lit": {"state_of_field": "Current practice", "attention": "How widely this is used",
                "open_questions": "Still unsolved", "expected": "What practitioners would ordinarily do"},
        "terms": {"summary": "Abstract", "rq": "Goal", "thesis": "Current plan",
                  "ev_box": "Facts, requirements and constraints", "ev_col": "Item", "ev_add": "+ Add item",
                  "ev_types": ["fact", "requirement", "constraint", "resource"],
                  "orig": "Your current plan", "field": "Field",
                  "bench": "Current practice", "expected": "What practitioners would ordinarily do",
                  "bench_the": "current practice", "own": "the model's own knowledge of current practice",
                  "rail": "Search", "unit": "source", "search_noun": "search",
                  "check": "the goal and current plan", "example": "e.g. the pricing model"},
    },
    "creative": {
        "label": "Creative", "blurb": "designs, names, slogans, stories, campaigns; judged against existing "
                                      "work of the kind",
        "keys": ["appeal", "relevance", "surprise", "novelty"], "tiebreak": ["appeal", "relevance", "novelty"],
        "desc": {"appeal": "how strongly the audience would want it, remember it or be moved by it",
                 "relevance": "how well it answers the brief and could be made",
                 "surprise": "how far it departs from what the audience would ordinarily expect",
                 "novelty": "how rarely existing work does this (5 = almost never, 1 = standard)"},
        "bench": "existing work of this kind", "bench_title": "EXISTING WORK OF THIS KIND",
        "usual": "what this audience would ordinarily expect here",
        "kinds": ["concept", "form", "voice", "audience", "medium", "other"],
        "kind_desc": {"concept": "an alternative concept or premise",
                      "form": "an alternative form, structure or look",
                      "voice": "an alternative voice, tone or style", "audience": "an alternative audience",
                      "medium": "an alternative medium or format", "other": "an alternative choice"},
        "what_pl": {"": "ideas"},
        "scope_q": "What other, more striking and perhaps surprising ideas could answer this brief, for "
                   "{audience}?",
        "search": {"what": "existing work of this kind",
                   "sources": "existing work of this kind (products, designs, published works, campaigns, "
                              "collections, reviews)",
                   "state": "the conventions of the genre, the main directions in current work, and what has "
                            "become overdone",
                   "attention": "how often existing work already does this",
                   "expected": "what this audience would ordinarily expect here",
                   "j_attention": "how often existing work already does this",
                   "j_open": "what existing work has left unexplored",
                   "j_expected": "what this audience would ordinarily expect here"},
        "prior_q": "what would this audience ordinarily expect here?",
        "lit": {"state_of_field": "Existing work", "attention": "How often this is done",
                "open_questions": "Left unexplored", "expected": "What the audience would ordinarily expect"},
        "terms": {"summary": "Abstract", "rq": "Brief", "thesis": "Current version",
                  "ev_box": "Requirements and constraints", "ev_col": "Item", "ev_add": "+ Add item",
                  "ev_types": ["requirement", "constraint", "material", "reference"],
                  "orig": "Your current version", "field": "Field",
                  "bench": "Existing work", "expected": "What the audience would ordinarily expect",
                  "bench_the": "existing work", "own": "the model's own knowledge of existing work",
                  "rail": "Search", "unit": "source", "search_noun": "search",
                  "check": "the brief and current version", "example": "e.g. the opening scene"},
    },
    "analytic": {
        "label": "Analytic", "blurb": "risks, scenarios, consequences, explanations; judged against "
                                      "prevailing assessments",
        "keys": ["stakes", "plausibility", "surprise", "novelty"],
        "tiebreak": ["stakes", "plausibility", "novelty"],
        "desc": {"stakes": "how much it would change what the audience should decide, if it held",
                 "plausibility": "how well the known facts and current assessments support it",
                 "surprise": "how far it departs from the prevailing assessment",
                 "novelty": "how rarely this possibility is discussed (5 = almost never, 1 = standard)"},
        "bench": "prevailing assessments", "bench_title": "PREVAILING ASSESSMENTS",
        "usual": "what most analysts expect here",
        "kinds": ["question", "explanation", "scenario", "evidence", "framing", "other"],
        "kind_desc": {"question": "an alternative question to ask",
                      "explanation": "an alternative explanation",
                      "scenario": "an alternative scenario or outcome",
                      "evidence": "an alternative body of evidence or set of indicators",
                      "framing": "an alternative framing of the problem", "other": "an alternative choice"},
        "what_pl": {"": "possibilities"},
        "scope_q": "What other, more consequential and perhaps surprising possibilities should {audience} "
                   "consider, given the facts above?",
        "search": {"what": "the prevailing assessment",
                   "sources": "current assessments (official reports, expert analysis, forecasts, serious "
                              "journalism)",
                   "state": "the prevailing view, the main competing views, and the evidence they rest on",
                   "attention": "how much attention analysts already give this possibility",
                   "expected": "what most analysts expect here",
                   "j_attention": "how much attention analysts already give this possibility",
                   "j_open": "what the assessments leave unresolved or contested",
                   "j_expected": "what most analysts expect here"},
        "prior_q": "what do most analysts expect here?",
        "lit": {"state_of_field": "Prevailing assessment", "attention": "Attention to this possibility",
                "open_questions": "Still contested", "expected": "What most analysts expect"},
        "terms": {"summary": "Abstract", "rq": "Question", "thesis": "Current assessment",
                  "ev_box": "Known facts", "ev_col": "Item", "ev_add": "+ Add item",
                  "ev_types": ["fact", "indicator", "source", "constraint"],
                  "orig": "Your current assessment", "field": "Field",
                  "bench": "Prevailing assessment", "expected": "What most analysts expect",
                  "bench_the": "current assessments", "own": "the model's own knowledge of current assessments",
                  "rail": "Search", "unit": "source", "search_noun": "search",
                  "check": "the question and current assessment", "example": "e.g. the main risk"},
    },
}
PROFILES = list(FW)
SKETCH_PROFILES = ["creative", "practical"]     # frameworks that can judge a design with no search


def profile_of(d):
    """The dossier's framework. A dossier that names none is scholarly, or creative if it is a design brief."""
    d = d or {}
    if d.get("profile") in FW:
        return d["profile"]
    return "creative" if d.get("brief") or d.get("requirements") else "scholarly"


def keys(p):
    return list(FW[p]["keys"])


def max_total(p, ks=None):
    return 5 * len(ks if ks is not None else FW[p]["keys"])


def meta(p, cats=None):
    """The criteria as the pages show them: the framework's, minus any the user removed, plus their own."""
    cu = custom(cats)
    return [{"k": k, "label": LABEL[k], "abbr": ABBR[k], "desc": cu[k]["def"] if k in cu else FW[p]["desc"][k],
             "own": k in cu} for k in keys_for(p, cats)]


# --- rating categories the user adds or removes on the page (dossier "categories") -------------------------
MAX_CUSTOM = 3


def custom(cats):
    """{key: {"k", "name", "def"}} for the user's own categories, in the order added."""
    out = {}
    for c in ((cats or {}).get("add") or [])[:MAX_CUSTOM]:
        if (isinstance(c, dict) and re.fullmatch(r"u_[a-z0-9_]{1,60}", str(c.get("k", "")))
                and isinstance(c.get("name"), str) and c["name"].strip()):
            out[c["k"]] = {**c, "name": c["name"].strip()[:40], "def": str(c.get("def") or "")[:200]}
    return out


def keys_for(p, cats=None):
    """The criteria this run scores on. At least one always stays."""
    drop = set((cats or {}).get("drop") or [])
    ks = [k for k in FW[p]["keys"] if k not in drop] + [k for k in custom(cats) if k not in drop]
    return ks or list(FW[p]["keys"][:1])


def register(cats):
    """Make the user's categories known to the report and the pages."""
    for k, c in custom(cats).items():
        LABEL[k], ABBR[k] = c["name"], c["name"][:3].title()


def terms(p):
    """Everything the workspace page needs to speak this framework's language."""
    fw = FW[p]
    return {**fw["terms"], "profile": p, "label": fw["label"], "blurb": fw["blurb"], "kinds": fw["kinds"],
            "judges": meta(p), "max": max_total(p)}


def kind_of(p, kind):
    return kind if kind in FW[p]["kinds"] else "other"


def kind_desc(p, kind):
    return FW[p]["kind_desc"][kind_of(p, kind)]


def what_pl(p, kind):
    w = FW[p]["what_pl"]
    return w.get(kind) or w.get("") or "alternatives"


def ranked(cands, keys, p="scholarly", cats=None):
    """Fully rated candidates, best first: by total, then the framework's tie-breaks; the author's own last."""
    tb = [k for k in FW[p]["tiebreak"] if k in keys]
    done = [c for c in cands if complete(c, keys)]
    return sorted(done, key=lambda c: (-total(c, keys),
                                       *[-(c["ratings"].get(k, {}).get("score") or 0) for k in tb],
                                       c["id"] == "ORIG"))


def stale(rating, p):
    """True if this rating (or literature summary) was made under a different framework."""
    return (rating or {}).get("fw", "scholarly") != p


# --- the three non-scholarly frameworks: one rubric per criterion ------------------------------------------
# Every prompt is built by joining pieces. Only the fixed rubric text goes through str.format, and user
# text is passed to it as an argument, so braces in a brief or an idea can never break a prompt.

RUBRIC = {
    "utility": """Evaluate UTILITY for {audience}: if executed well, how much would it help them achieve the brief’s goals beyond what {bench} already delivers? Assess the benefit, not novelty or ease of implementation.

Score from 1 to 5:
- 1: Little or no benefit, or addresses a problem this audience does not have.
- 5: Solves the core problem or delivers a large, lasting benefit.

Return only JSON with an integer score and a two-sentence explanation:
{{"score": 1, "why": "First sentence. Second sentence."}}""",
    "relevance": """Assess RELEVANCE for {audience}: how well does the proposal meet the brief’s stated requirements and constraints, and can it realistically be implemented with the available resources? Judge only relevance, not value or novelty.

Score from 1 to 5:
- 5: Meets all stated requirements and is feasible with available resources.
- 1: Violates a key requirement or constraint, or is not realistically feasible.

Return only JSON with a numeric score and a two-sentence explanation. Identify any additional resources or prerequisites needed in "why":
{{"score": 1-5, "why": "two sentences"}}""",
    "appeal": """Assess how strongly this would appeal to {audience}: would they want it, remember it, or be moved by it? Focus on their likely response, not practicality or novelty.

Rate from 1 (indifferent) to 5 (compelling and memorable).

Return only JSON, with a two-sentence explanation:
{{"score": 1-5, "why": "Two-sentence explanation"}}""",
    "stakes": """Assess the STAKES for {audience}: If this were true or occurred, how much would it change what they should decide, do, or believe? Evaluate consequences, not likelihood.

Score from 1 to 5:
- 1: No meaningful change.
- 5: Overturns a central decision or assessment.

Return only JSON: {{"score": 1-5, "why": "Two sentences explaining the score."}}""",
    "plausibility": """Assess PLAUSIBILITY for {audience}: how well do known facts and {bench} support the claim, and is there a coherent mechanism? Do not assess importance or novelty.

Score from 1 to 5:
- 1: Contradicted by known facts or lacks a plausible mechanism.
- 5: Well supported with a clear mechanism.

Return only JSON, with a two-sentence explanation:
{{"score": 1-5, "why": "Two-sentence explanation."}}""",
    "surprise": """Rate SURPRISE for {audience} based on how far the underlying approach departs from {usual}. Ignore wording, quality, and importance.

5 = Introduces an approach the audience would not have considered.
4 = Substantially redirects the usual approach.
3 = Meaningfully extends or qualifies the usual approach.
2 = Makes a minor variation on the usual approach.
1 = Follows the usual approach or an obvious variant.

Return only JSON: {{"score": 1-5, "why": "Explain the rating in two sentences."}}""",
    "novelty": """Assess NOVELTY for {audience} based on how rarely the underlying approach or type appears in {bench}. Ignore differences in wording or framing: a fresh angle on a common approach is still low novelty. Judge rarity only—not quality, importance, or surprise.

5 = Almost no comparable examples.
4 = Very few examples; clearly marginal.
3 = Some examples; uncommon.
2 = Common; regularly used.
1 = Saturated; a standard choice.

Return only JSON: {{"score": 1-5, "why": "Two sentences explaining the rarity assessment."}}""",
}
CUSTOM_RUBRIC = """Judge {NAME} for {audience}: {definition}. Judge {name} only, not how valuable or how new it is.
Rate between 1-5, with 5 = it does very well on {name}, and 1 = it does very poorly on {name}

Return only JSON: {{"score": 1-5, "why": "two sentences"}}"""
USES_FACTS = {"utility", "relevance", "plausibility"}      # these criteria also read the facts and constraints

WEB_SYS_X = """You are a research assistant for {audience} in {field}. Search the web to report what {bench} shows, relying on evidence rather than opinion."""

WEB_X = """Before evaluating the idea above, establish {what}.

1. Search the web for {sources} addressing the idea, or the closest related work in {field}. Search in English and other languages used in the field. Usually, two or three searches are enough.
2. Summarize the findings: {state}.
3. Explain {attention}.
4. Explain {expected}.

Rules:
- Use only web search results; do not open pages.
- Ignore numbers or results attributed to the idea’s author in the text above. Report only findings from your searches.
- Cite only sources found in your searches, using real URLs. Do not invent sources or findings.
- If the evidence is inconclusive, say so.

Return only valid JSON in this format, observing each field’s word limit:
{{
  "state_of_field": "{state}; at most 120 words",
  "attention": "{j_attention}; at most 50 words",
  "open_questions": "{j_open}; at most 50 words",
  "expected": "{j_expected}; at most 50 words",
  "sources": [
    {{"author": "...", "year": "...", "title": "...", "url": "..."}}
  ]
}}"""

WEB_BATCH_X = """Process the following {n} items according to their individual instructions.

- Run web searches for multiple items in parallel. Two or three searches per item are usually sufficient.
- Use only search results; do not open pages.
- Keep findings separate. Share sources or conclusions across items only when the source directly supports both.

{items}

Return only valid JSON: a single object with item IDs ({ids}) as keys and each item's requested JSON object as its value."""

PRIOR_SYS_X = """Draw on your expertise in {bench} within {field} to address {audience}, presenting the prevailing view rather than personal opinions."""

PRIOR_X = """Using only your existing knowledge of {bench} in {field}, answer: {prior_q}

State the expectation plainly. If no clear expectation exists, say so rather than inventing one.

Return only valid JSON with this structure, limiting the value to 50 words:
{{"expected": "..."}}"""

CONSOLIDATE_X = """Below are candidate {what_pl} for {audience} in {field}, each with an ID.

{ask}

{items}

Keep exactly {n} candidates, or all candidates if there are fewer. Maximize the range of genuinely different ideas represented.

A kept candidate covers another when {audience} would see them as the same core move producing essentially the same result. Differences in wording, tone, framing, examples, labels, scale, or emphasis do not make an idea distinct. Sub-parts and restatements are also covered.

Test for distinctness: would someone who has read the kept candidates learn something substantially new from this candidate?

Select for distinctness, not quality. Do not favor conventional, safe, or familiar ideas over unusual ones. Prioritize ideas no other candidate expresses. When candidates cover each other, keep the most specific and complete version.

Assign every omitted candidate to the kept candidate that covers it, or, if none does, to the closest one.

{existing_rule}

Return only JSON:
{{"keep": ["Q003", "Q017"], "covered_by": {{"Q021": "Q003", "Q030": "Q017"}}}}

- "keep": all selected IDs in priority order, starting with the idea most distinct from the other candidates and least common in {field}.
- "covered_by": every omitted ID mapped to its covering or closest kept ID."""

ADD_AREA_X = """A professional in {field} is rethinking one part of a document or plan for {audience}.

{rq_label}: {rq}
SUMMARY: {summary}
FIXED FACTS, REQUIREMENTS, AND CONSTRAINTS:
{evidence}

PART TO RETHINK: {title}
KIND: {kind}
AUTHOR'S CURRENT CHOICE: {current}

Create a brainstorm setup as JSON:
{{"context": "...", "ask": "..."}}

Requirements:
- context: State the goal and the relevant facts, requirements, and constraints that alternatives must respect. Use plain sentences, with periods only at sentence endings. Avoid abbreviations and decimals.
- ask: Write one question using this pattern: "What other, more impactful and perhaps surprising [kind of thing] could [achieve the goal], for {audience}?" Replace the bracketed text to fit the part being reconsidered.
- Do not mention or paraphrase the author's current choice in either field; it is evaluated separately.

Return only the JSON."""


def _head(x):
    """Who is judging what: the brief and the idea, or (for one part of a document) the project and the proposal."""
    out = [f"Field: {x['field']}", f"Audience: {x['audience']}", ""]
    if x.get("title"):
        out += ["PROJECT", x.get("rq", ""), "", f"PART BEING RETHOUGHT: {x['title']}",
                f"PROPOSAL ({x['kind_desc']})", x["question"]]
    else:
        if x.get("rq"):
            out += ["BRIEF", x["rq"], ""]
        out += ["IDEA", x["question"]]
    return "\n".join(out)


def _bench(p, x):
    fw = FW[p]
    if x.get("lit"):
        how = "summarized from a web search" if x.get("lit_web", True) else "from the model's own knowledge; no search"
        return f"{fw['bench_title']} ({how})\n{x['lit']}"
    out = f"No search was run. Judge from what you know of {fw['bench']} in {x['field']}."
    if x.get("peers"):
        # with no search summary to calibrate against, the judge sees the set this idea belongs to
        out += ("\n\nTHE OTHER IDEAS IN THIS SET (do not score them; they show the range this idea sits in)\n"
                + "\n".join(f"- {t}" for t in x["peers"])
                + "\n\nUse the whole 1-5 scale across this set. Give 4 or 5 only where this idea clearly stands "
                  "above most of the others on the criterion you are judging, and 1 or 2 where it clearly falls "
                  "below them; an idea that is typical of the set on that criterion is a 3.")
    return out


# --- prompts, by framework ---------------------------------------------------------------------------------
# `x` is one candidate's context: field, audience, question (the idea), pq (the text searched on), lit (the
# benchmark summary as text), ev (evidence as text), findings, materials, rq, use_area, title, kind_desc.

def judge_prompt(p, key, x):
    cu = x.get("custom") or {}
    if key in cu:                    # a category the user added: the idea, what is known about it, their rubric
        parts = [_head(x)]
        if x.get("lit"):
            parts.append(f"{FW[p].get('bench_title', 'CURRENT SCHOLARSHIP')}\n{x['lit']}")
        elif x.get("peers"):         # no search (sketches): the rest of the set, as for the framework's own criteria
            parts.append(_bench(p, x))
        c = cu[key]
        parts.append(CUSTOM_RUBRIC.format(NAME=c["name"].upper(), name=c["name"].lower(), audience=x["audience"],
                                          definition=(c.get("def") or f"how well it does on {c['name'].lower()}").rstrip(".?")))
        return "\n\n".join(parts)
    if p != "scholarly":
        fw = FW[p]
        parts = [_head(x), _bench(p, x)]
        if key in USES_FACTS and x.get("ev"):
            parts.append("WHAT IS FIXED OR KNOWN\n" + x["ev"])
        parts.append(RUBRIC[key].format(audience=x["audience"], field=x["field"], bench=fw["bench"],
                                        usual=fw["usual"]))
        return "\n\n".join(parts)
    f, a, lit = x["field"], x["audience"], x["lit"]
    if not x["use_area"]:
        if key == "significance":
            return SIGNIF.format(field=f, audience=a, question=x["question"], literature=lit)
        if key == "contribution":
            return CONTRIB.format(evidence=x["ev"], field=f, audience=a, question=x["question"], literature=lit)
        if key == "novelty":
            return NOVELTY_Q.format(field=f, audience=a, question=x["question"], literature=lit)
        return GAP.format(field=f, audience=a, question=x["pq"], expected=lit, findings=x["findings"])
    common = dict(field=f, audience=a, proposal=x["question"], literature=lit, rq=x["rq"], title=x["title"],
                  kind_desc=x["kind_desc"])
    if key == "significance":
        return SIGNIF_AREA.format(**common)
    if key == "contribution":
        return CONTRIB_AREA.format(evidence=x["ev"], **common)
    if key == "novelty":
        return NOVELTY.format(**common)
    q = f"{x['rq']} — {x['title']}, using {x['kind_desc']}: {x['pq']}"
    return GAP.format(field=f, audience=a, question=q, expected=lit, findings=x["findings"])


def web_sys(p, x):
    if p == "scholarly":
        return PRIOR_WEB_SYS.format(audience=x["audience"], field=x["field"])
    return WEB_SYS_X.format(audience=x["audience"], field=x["field"], bench=FW[p]["bench"])


def web_prompt(p, x):
    if p == "scholarly":
        if x["use_area"]:
            return PRIOR_WEB_AREA.format(proposal=x["pq"], field=x["field"], rq=x["rq"], title=x["title"],
                                         kind_desc=x["kind_desc"])
        return PRIOR_WEB.format(question=x["pq"], field=x["field"])
    return _head({**x, "question": x["pq"]}) + "\n\n" + WEB_X.format(field=x["field"], **FW[p]["search"])


def web_batch(p, n, items, ids):
    return (PRIOR_WEB_BATCH if p == "scholarly" else WEB_BATCH_X).format(n=n, items=items, ids=ids)


def prior_sys(p, x):
    if p == "scholarly":
        return PRIOR_SYS.format(audience=x["audience"], field=x["field"])
    return PRIOR_SYS_X.format(audience=x["audience"], field=x["field"], bench=FW[p]["bench"])


def prior_prompt(p, x):
    """The expected answer from the model's own knowledge, when no web summary is available."""
    if p == "scholarly":
        q = f"{x['rq']} — {x['title']}, using {x['kind_desc']}: {x['pq']}" if x["use_area"] else x["pq"]
        return PRIOR.format(question=q, materials=x["materials"])
    return (_head({**x, "question": x["pq"]}) + "\n\n"
            + PRIOR_X.format(field=x["field"], bench=FW[p]["bench"], prior_q=FW[p]["prior_q"]))


def consolidate_prompt(p, kind, n, field, audience, ask, items, existing_rule):
    tpl = CONSOLIDATE if p == "scholarly" else CONSOLIDATE_X
    return tpl.format(n=n, what_pl=what_pl(p, kind), field=field, audience=audience, ask=ask, items=items,
                      existing_rule=existing_rule)


def add_area_prompt(p, field, audience, rq, summary, evidence, title, kind, current):
    if p == "scholarly":
        return ADD_AREA.format(field=field, audience=audience, rq=rq, summary=summary, evidence=evidence,
                               title=title, kind=kind, current=current)
    return ADD_AREA_X.format(field=field, audience=audience, rq_label=FW[p]["terms"]["rq"].upper(), rq=rq,
                             summary=summary, evidence=evidence, title=title, kind=kind, current=current)


def scope_question(p, d, audience):
    """The question the brainstorm ends on (topic mode). Scholarly: the original; others: the dossier's own
    `ask` if the author of the dossier wrote one, else the framework's."""
    if p == "scholarly":
        return SCOPE_Q.format(home_field=d["home_field"], home_audience=audience)
    return (d.get("ask") or "").strip() or FW[p]["scope_q"].format(audience=audience)


# --- the benchmark summary as text ---------------------------------------------------------------------------

_LIT_KEYS = ("state_of_field", "attention", "open_questions", "expected")
_LIT_JUDGE = {"state_of_field": "Current state of the field", "attention": "Attention to this question",
              "open_questions": "Open questions", "expected": "Answer the scholarship would lead one to expect"}


def lit_text(c, p="scholarly"):
    """The benchmark summary (web-searched, or the model's own) as fed to the judges. For the non-scholarly
    frameworks an absent summary is "", which makes the judges say that no search was run."""
    pr = c.get("prior") or {}
    labels = _LIT_JUDGE if p == "scholarly" else FW[p]["lit"]
    parts = [f"{labels[k]}: {pr[k]}" for k in _LIT_KEYS if pr.get(k)]
    src = [x for x in pr.get("sources", []) if isinstance(x, dict)]
    if src:
        parts.append(("Works found: " if p == "scholarly" else "Sources found: ") + "; ".join(
            f"{x.get('author', '')} {x.get('year', '')}, {x.get('title', '')}".strip() for x in src))
    return "\n".join(parts) or ("(no scholarship summary available)" if p == "scholarly" else "")


# --- the judges ------------------------------------------------------------------------------------------------

def run_judges(ratings, keys, prompt_for, ask, store, combine=True):
    """Fill every criterion in `keys` that `ratings` lacks. All missing ones go in a single call; any the
    reply misses then runs alone.
      prompt_for(key) -> prompt        ask(prompt, single) -> dict or None        store(key, result)"""
    todo = [k for k in keys if ratings.get(k, {}).get("score") is None]
    if combine and len(todo) > 1:
        tasks = "\n\n".join(f"=== TASK {k} ===\n{prompt_for(k)}" for k in todo)
        res = ask(JUDGES_ALL.format(n=len(todo), tasks=tasks, names=", ".join(todo)), False) or {}
        for k in todo:
            if isinstance(res.get(k), dict) and score_of(res[k]) is not None:
                store(k, {**res[k], "combined": True})
        todo = [k for k in todo if ratings.get(k, {}).get("score") is None]
    for k in todo:
        store(k, ask(prompt_for(k), True))
