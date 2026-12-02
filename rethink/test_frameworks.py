#!/usr/bin/env python3
"""Offline tests for the rating frameworks and the table pipeline. No model calls.

The golden test locks the scholarly path: every prompt the pipeline sends (judges, literature search,
consolidation, area set-up) and every report it writes must match golden_scholarly.json, which was
captured from the pre-framework rethink.py. Regenerate it only from a known-good copy:

    python3 test_frameworks.py --write-golden <dir holding rethink.py and workspace.py>
    python3 test_frameworks.py --dump <dir> <file.json>     # full prompts, for diffing two versions
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["QUEST_BUDGET"] = "off"      # offline: no usage-limit probe unless a test sets one up
GOLDEN = os.path.join(HERE, "golden_scholarly.json")


def load(dirpath, name):
    """Import <dirpath>/<name>.py under a private module name, with its own directory importable."""
    modname = f"_t_{name}_{hashlib.md5(dirpath.encode()).hexdigest()[:8]}"
    spec = importlib.util.spec_from_file_location(modname, os.path.join(dirpath, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[modname] = mod
    sys.path.insert(0, dirpath)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(dirpath)
    return mod


# --- a deterministic stand-in for the model: the reply depends only on the prompt -------------------

def _n(text, salt=""):
    return 1 + int(hashlib.sha256((salt + text).encode()).hexdigest(), 16) % 5


def _prior(tag):
    return {"state_of_field": f"State of the field for {tag}.", "attention": f"Attention for {tag}.",
            "open_questions": f"Open for {tag}.", "expected": f"Expected for {tag}.",
            "sources": [{"author": "Doe", "year": "2020", "title": f"On {tag}", "url": "https://example.org/x"}]}


def fake_reply(prompt):
    if "=== ITEM " in prompt:
        return json.dumps({i: _prior(i) for i in re.findall(r"=== ITEM (\S+) ===", prompt)})
    if "=== TASK " in prompt:
        return json.dumps({k: {"score": _n(prompt, k), "why": f"why {k}", "gap": f"gap {k}"}
                           for k in re.findall(r"=== TASK (\w+) ===", prompt)})
    if '"covered_by"' in prompt:
        ids = re.findall(r"^(Q\d+)(?: \(already rated\))?: ", prompt, re.M)
        n = int(re.search(r"(?:Select|Keep exactly) (\d+) candidates", prompt).group(1))
        return json.dumps({"keep": ids[:n], "covered_by": {i: ids[0] for i in ids[n:]}})
    if '"state_of_field"' in prompt:
        return json.dumps(_prior("single"))
    if '{"expected": ' in prompt:
        return json.dumps({"expected": "The prevailing view expects little change."})
    if '{"context": "...", "ask": "..."}' in prompt:
        return json.dumps({"context": "The question and the data stay fixed",
                           "ask": "What other, more impactful and perhaps surprising methods could work?"})
    return json.dumps({"score": _n(prompt), "why": "single why", "gap": "single gap"})


class Recorder:
    def __init__(self):
        self.calls, self.lock = [], threading.Lock()

    def llm(self, prompt, model=None, system=None, **kw):
        with self.lock:
            self.calls.append(["llm", system or "", prompt])
        return fake_reply(prompt)

    def web(self, prompt, model=None, system=None, **kw):
        with self.lock:
            self.calls.append(["web", system or "", prompt])
        return fake_reply(prompt)

    def take(self):
        with self.lock:
            out, self.calls = sorted(self.calls), []
        return out


# --- fixture ---------------------------------------------------------------------------------------

def _items(n, stem):
    return [f"{stem} number {i} asks how the garrison records could reveal a pattern nobody expected to find"
            for i in range(1, n + 1)]


DOSSIER = {
    "meta": {"title": "Garrison records and frontier supply", "doc_type": "abstract"},
    "current_thesis": "Frontier garrisons were supplied locally rather than from the capital.",
    "current_rq": "How were frontier garrisons supplied circa 100 BCE?",
    "home_field": "Early China", "home_audience": "Early China historians",
    "summary": "A study of supply records from frontier garrisons.", "summary_kind": "summary",
    "evidence": [
        {"id": "E1", "type": "dataset", "text": "1,200 wooden slips recording grain issues at four garrisons"},
        {"id": "E2", "type": "method", "text": "Network analysis of named officials across slips"},
        {"id": "E3", "type": "finding", "text": "Seventy percent of grain came from within 50 km"},
        {"id": "E4", "type": "source", "text": "Transmitted histories on frontier policy"},
    ],
    "constraints": "",
    "areas": [
        {"id": "A1", "title": "The research question", "kind": "question",
         "current": "How were frontier garrisons supplied circa 100 BCE?",
         "context": "The evidence is 1,200 wooden slips recording grain issues at four garrisons",
         "ask": "What larger and more impactful, perhaps surprising questions, can we answer using the "
                "evidence above, to the audiences in Early China, Early China historians?"},
        {"id": "A2", "title": "Method", "kind": "method",
         "current": "Network analysis of the officials named on each slip, one garrison at a time.",
         "context": "The question is how frontier garrisons were supplied and the data are 1,200 slips",
         "ask": "What other, more impactful and perhaps surprising methods could answer this question, "
                "for the audiences in Early China, Early China historians?"},
    ],
}


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def _run(mod, argv):
    """Call the module's own CLI entry point; returns what it printed."""
    buf, old = io.StringIO(), sys.argv
    sys.argv = ["rethink.py"] + argv
    try:
        with contextlib.redirect_stdout(buf):
            mod.main()
    except SystemExit as e:
        if e.code not in (0, None):
            raise AssertionError(f"{argv}: {e.code}")
    finally:
        sys.argv = old
    return buf.getvalue()


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def capture(dirpath):
    """Everything the scholarly pipeline emits for the fixture: {name: text or sorted [kind, system, prompt]}."""
    R = load(dirpath, "rethink")
    W = load(dirpath, "workspace")
    rec = Recorder()
    R.Q.claude, R.claude_web = rec.llm, rec.web
    out, tmp = {}, tempfile.mkdtemp(prefix="rethink_golden_")
    try:
        topic = {k: v for k, v in DOSSIER.items() if k != "areas"}
        # 1. topic mode: consolidation, batched web search, combined judges, report
        o = os.path.join(tmp, "t1")
        _write(os.path.join(o, "dossier.json"), topic)
        _write(os.path.join(o, "quests", "scope", "state.json"),
               {"od_items": _items(2, "Obvious question"), "items": _items(12, "Divergent question")})
        out["topic.scope_prompt"] = R.scope_prompt(topic, None)
        _run(R, ["scope", "--out", o, "--keep-n", "10"])
        out["topic.scope"] = rec.take()
        _run(R, ["rate", "--out", o, "--prior", "web", "--batch", "2", "--deadline", "0",
                 "--workers", "4", "--web-workers", "4"])
        out["topic.rate_web_batch"] = rec.take()
        out["topic.report_stdout"] = _run(R, ["report", "--out", o]).replace(o, "<out>")
        out["topic.report_md"] = _read(os.path.join(o, "rethink_report.md"))
        # 2. topic mode: the model's own knowledge as prior, one call per judge
        o = os.path.join(tmp, "t2")
        _write(os.path.join(o, "dossier.json"), topic)
        _write(os.path.join(o, "quests", "scope", "state.json"),
               {"od_items": _items(1, "Obvious question"), "items": _items(3, "Divergent question")})
        _run(R, ["scope", "--out", o])
        _run(R, ["rate", "--out", o, "--prior", "llm", "--separate-judges", "--workers", "4"])
        out["topic.rate_llm_separate"] = rec.take()
        # 3. paper mode: a question-kind area (v1 prompts) and a method area (*_AREA prompts)
        o = os.path.join(tmp, "p1")
        _write(os.path.join(o, "dossier.json"), DOSSIER)
        for aid, batch, prior in (("A1", "1", "web"), ("A2", "2", "web")):
            area = next(a for a in DOSSIER["areas"] if a["id"] == aid)
            out[f"{aid}.scope_prompt"] = R.scope_prompt(DOSSIER, area)
            _write(os.path.join(o, aid, "quests", "scope", "state.json"),
                   {"od_items": _items(2, "Obvious alternative"), "items": _items(11, "Divergent alternative")})
            _run(R, ["scope", "--out", o, "--area", aid, "--keep-n", "10"])
            out[f"{aid}.scope"] = rec.take()
            _run(R, ["rate", "--out", o, "--area", aid, "--prior", prior, "--batch", batch, "--deadline", "0",
                     "--workers", "4", "--web-workers", "4"])
            out[f"{aid}.rate_web"] = rec.take()
            out[f"{aid}.report_stdout"] = _run(R, ["report", "--out", o, "--area", aid]).replace(o, "<out>")
            out[f"{aid}.report_md"] = _read(os.path.join(o, aid, "rethink_report.md"))
        # 4. a method area rated from the model's own knowledge
        o2 = os.path.join(tmp, "p2")
        _write(os.path.join(o2, "dossier.json"), DOSSIER)
        _write(os.path.join(o2, "A2", "quests", "scope", "state.json"),
               {"od_items": [], "items": _items(3, "Divergent alternative")})
        _run(R, ["scope", "--out", o2, "--area", "A2"])
        _run(R, ["rate", "--out", o2, "--area", "A2", "--prior", "llm", "--workers", "4"])
        out["A2.rate_llm"] = rec.take()
        # 5. the workspace drafts an added area's brainstorm set-up
        ws = W.Workspace(o, R)
        ws.draft_setup(DOSSIER, "Cases", "case", "Four garrisons on the northwest frontier")
        out["add_area"] = rec.take()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out


def digest(cap):
    def h(v):
        return hashlib.sha256(json.dumps(v, ensure_ascii=False).encode()).hexdigest()[:16]
    return {k: {"n": len(v) if isinstance(v, list) else 1, "sha": h(v)} for k, v in cap.items()}


class GoldenScholarly(unittest.TestCase):
    def test_scholarly_prompts_and_reports_unchanged(self):
        with open(GOLDEN, encoding="utf-8") as f:
            want = json.load(f)
        got = digest(capture(HERE))
        self.assertEqual(sorted(got), sorted(want))
        changed = [k for k in want if got[k] != want[k]]
        self.assertEqual(changed, [], f"scholarly output changed in: {changed}")


PRACTICAL = {
    "meta": {"title": "Cutting clinic no-shows"}, "profile": "practical",
    "current_rq": "Reduce missed appointments at a community clinic by half within a year",
    "current_thesis": "Send two text reminders before each appointment and call anyone who does not reply.",
    "home_field": "Community health operations", "home_audience": "clinic managers",
    "summary": "A clinic loses a fifth of its appointments to no-shows.",
    "evidence": [{"id": "E1", "type": "fact", "text": "One in five appointments is missed"},
                 {"id": "E2", "type": "constraint", "text": "No budget for new staff {yet}"}],
}


class Frameworks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.F = load(HERE, "rethink").F

    def test_every_framework_has_four_scores_and_the_same_vocabulary(self):
        F = self.F
        self.assertEqual(F.PROFILES, ["scholarly", "practical", "creative", "analytic"])
        self.assertEqual(F.keys("scholarly"), ["significance", "surprise", "contribution", "novelty"])
        words = set(F.FW["scholarly"]["terms"])
        for p in F.PROFILES:
            fw = F.FW[p]
            self.assertEqual(len(fw["keys"]), 4)
            self.assertLessEqual({"surprise", "novelty"}, set(fw["keys"]))
            if p != "scholarly":                                               # two domain scores, then the shared two
                self.assertEqual(fw["keys"][2:], ["surprise", "novelty"])
            self.assertEqual(set(fw["desc"]), set(fw["keys"]))
            self.assertLessEqual(set(fw["tiebreak"]), set(fw["keys"]))
            self.assertEqual(len({F.ABBR[k] for k in fw["keys"]}), 4)
            self.assertEqual(F.max_total(p), 20)
            self.assertIn("other", fw["kinds"])
            self.assertEqual(set(fw["kinds"]), set(fw["kind_desc"]))
            self.assertEqual(set(fw["terms"]), words, p)
            self.assertEqual(set(fw["lit"]), {"state_of_field", "attention", "open_questions", "expected"})
            self.assertEqual([j["k"] for j in F.terms(p)["judges"]], fw["keys"])
        self.assertEqual(F.kind_of("practical", "method"), "other")           # a kind the framework lacks

    def test_the_dossier_picks_the_framework(self):
        F = self.F
        self.assertEqual(F.profile_of({}), "scholarly")
        self.assertEqual(F.profile_of({"profile": "analytic"}), "analytic")
        self.assertEqual(F.profile_of({"profile": "nonsense"}), "scholarly")
        self.assertEqual(F.profile_of({"brief": "A lamp"}), "creative")       # a design brief saved before frameworks

    def test_braces_in_user_text_cannot_break_a_prompt(self):
        F = self.F
        x = {"field": "Design {x}", "audience": "parents {y}", "question": "A stroller {that} folds {0}",
             "pq": "A stroller {that} folds {0}", "lit": "", "ev": "[E1] under {price}", "rq": "A {brief}",
             "use_area": False}
        for p in ("practical", "creative", "analytic"):
            for k in F.keys(p):
                out = F.judge_prompt(p, k, x)
                self.assertIn("A stroller {that} folds {0}", out)
                self.assertIn("No search was run", out)
            self.assertIn("A stroller {that} folds {0}", F.web_prompt(p, x))
            self.assertIn("A stroller {that} folds {0}", F.prior_prompt(p, x))
        area = {**x, "title": "Pricing {tier}", "kind_desc": F.kind_desc("practical", "approach"), "lit": "Current practice: x"}
        out = F.judge_prompt("practical", "relevance", area)
        self.assertIn("PART BEING RETHOUGHT: Pricing {tier}", out)
        self.assertIn("CURRENT PRACTICE (summarized from a web search)", out)
        self.assertIn("WHAT IS FIXED OR KNOWN", out)

    def test_ties_break_on_the_domain_scores_and_the_author_goes_last(self):
        F = self.F
        def c(cid, u, f, s, n):
            return {"id": cid, "ratings": {k: {"score": v} for k, v in zip(F.keys("practical"), (u, f, s, n))}}
        got = [x["id"] for x in F.ranked([c("ORIG", 4, 3, 3, 2), c("Q1", 3, 3, 3, 3), c("Q2", 4, 3, 3, 2),
                                          c("Q3", 3, 4, 3, 2), c("Q4", 5, 5, 5, 5)], F.keys("practical"), "practical")]
        self.assertEqual(got, ["Q4", "Q2", "ORIG", "Q3", "Q1"])


class OtherFrameworksInTheTablePipeline(unittest.TestCase):
    """The practical framework end to end, offline: the same steps as a scholarly run, different judges."""

    def setUp(self):
        self.R = load(HERE, "rethink")
        self.rec = Recorder()
        self.R.Q.claude, self.R.claude_web = self.rec.llm, self.rec.web
        self.tmp = tempfile.mkdtemp(prefix="rethink_fw_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def folder(self, dossier, name="run", items=12, area=None):
        o = os.path.join(self.tmp, name)
        _write(os.path.join(o, "dossier.json"), dossier)
        _write(os.path.join(o, *([area] if area else []), "quests", "scope", "state.json"),
               {"od_items": _items(2, "Obvious option"), "items": _items(items, "Divergent option")})
        return o

    def test_own_rating_categories_are_judged_and_counted(self):
        R = self.R
        cats = {"add": [{"k": "u_safety", "name": "Safety", "def": "how unlikely it is to cause harm"}],
                "drop": ["surprise"]}
        o = self.folder({**PRACTICAL, "categories": cats})
        _run(R, ["scope", "--out", o, "--keep-n", "6"])
        self.rec.take()
        _run(R, ["rate", "--out", o, "--prior", "none", "--workers", "2"])
        prompts = [c[2] for c in self.rec.take()]
        self.assertTrue(any("Judge SAFETY for clinic managers: how unlikely it is to cause harm." in x for x in prompts))
        self.assertFalse(any("=== TASK surprise ===" in x for x in prompts))          # a removed category is not judged
        cands = R.jload(os.path.join(o, "candidates.json"))
        keys = R.judges(None, "practical", {**PRACTICAL, "categories": cats})
        self.assertEqual(keys, ["utility", "relevance", "novelty", "u_safety"])
        self.assertTrue(all(c["ratings"]["u_safety"]["cdef"] == "how unlikely it is to cause harm" for c in cands))
        rk = R.ranked(cands, keys, "practical", cats)
        totals = [R.F.total(c, keys) for c in rk if c["id"] != "ORIG"]
        self.assertEqual(totals, sorted(totals, reverse=True))        # ranked by total; a low own score is not set apart
        self.assertFalse(hasattr(R.F, "flagged"))
        self.assertEqual(R.F.max_total("practical", keys), 20)
        out = _run(R, ["report", "--out", o])
        self.assertIn("utility + relevance + novelty + u_safety (max 20)", out)
        # a category redefined later is judged again; nothing else is
        cats2 = {**cats, "add": [{**cats["add"][0], "def": "how safe it is for patients"}]}
        _write(os.path.join(o, "dossier.json"), {**PRACTICAL, "categories": cats2})
        _run(R, ["rate", "--out", o, "--prior", "none", "--workers", "2"])
        again = [c[2] for c in self.rec.take()]
        self.assertTrue(again and all("Judge SAFETY" in x and "Judge UTILITY" not in x for x in again))

    def test_brainstorm_sees_the_brief_and_never_the_current_answer(self):
        R = self.R
        prompt = R.scope_prompt(PRACTICAL, None)
        self.assertTrue(prompt.startswith("Goal: Reduce missed appointments"))
        self.assertIn("Facts: [E1] One in five appointments is missed", prompt)
        self.assertTrue(prompt.endswith("What other, more impactful and perhaps surprising ways could clinic "
                                        "managers achieve this, given the facts above?"))
        self.assertNotIn("text reminders", prompt)
        own = {**PRACTICAL, "ask": "What other, more surprising ways could a clinic fill its empty slots?"}
        self.assertTrue(R.scope_prompt(own, None).endswith("fill its empty slots?"))
        leaky = {**PRACTICAL, "current_rq": "Improve on this: " + PRACTICAL["current_thesis"]}
        o = os.path.join(self.tmp, "leak")
        _write(os.path.join(o, "dossier.json"), leaky)
        with self.assertRaisesRegex(AssertionError, "quotes the author's current choice"):
            _run(R, ["scope", "--out", o])

    def test_scored_directly_with_no_search(self):
        R, o = self.R, self.folder(PRACTICAL)
        _run(R, ["scope", "--out", o, "--keep-n", "10"])
        scope = self.rec.take()
        self.assertIn("Below are candidate options for clinic managers in Community health operations", scope[0][2])
        cands = R.jload(os.path.join(o, "candidates.json"))
        self.assertEqual(cands[0]["question"], PRACTICAL["current_thesis"])    # ORIG is the current answer alone
        self.assertEqual(len(cands), 11)
        _run(R, ["rate", "--out", o, "--prior", "none", "--workers", "4"])
        calls = self.rec.take()
        self.assertEqual({c[0] for c in calls}, {"llm"})                       # no search of any kind
        self.assertEqual(len(calls), 11)
        self.assertTrue(all("No search was run" in c[2] and "=== TASK utility ===" in c[2] for c in calls))
        self.assertTrue(all("THE OTHER IDEAS IN THIS SET" in c[2] for c in calls))   # the set stands in for the search
        self.assertTrue(all("No budget for new staff {yet}" in c[2] for c in calls))
        cands = R.jload(os.path.join(o, "candidates.json"))
        for c in cands:
            self.assertEqual(sorted(c["ratings"]), ["novelty", "relevance", "surprise", "utility"])
            self.assertTrue(all(r["fw"] == "practical" for r in c["ratings"].values()))
            self.assertNotIn("prior", c)
        out = _run(R, ["report", "--out", o])
        self.assertIn("score = utility + relevance + surprise + novelty (max 20)", out)
        self.assertIn("Your current plan ranks", out)
        md = _read(os.path.join(o, "rethink_report.md"))
        self.assertIn("**Utility (", md)
        self.assertIn("**Current plan:** Send two text reminders", md)
        self.assertNotIn("Thesis", md)

    def test_scored_against_a_search_of_current_practice(self):
        R, o = self.R, self.folder(PRACTICAL, items=4)
        _run(R, ["scope", "--out", o])
        self.rec.take()
        _run(R, ["rate", "--out", o, "--batch", "2", "--deadline", "0", "--workers", "4", "--web-workers", "4"])
        calls = self.rec.take()
        web = [c for c in calls if c[0] == "web"]
        self.assertTrue(web and all("establish current practice" in c[2] for c in web))
        self.assertTrue(all("report what current practice shows" in c[1] for c in web))
        self.assertNotIn("scholarship", " ".join(c[1] + c[2] for c in calls))
        judges = [c for c in calls if c[0] == "llm"]
        self.assertTrue(all("CURRENT PRACTICE (summarized from a web search)" in c[2] for c in judges))
        self.assertFalse(any("THE OTHER IDEAS IN THIS SET" in c[2] for c in judges))  # a search summary is the yardstick
        md_out = _run(R, ["report", "--out", o])
        self.assertIn("rated", md_out)
        self.assertIn("**Current practice:**", _read(os.path.join(o, "rethink_report.md")))

    def test_scholarly_judges_need_a_literature_summary(self):
        R = self.R
        o = self.folder({k: v for k, v in DOSSIER.items() if k != "areas"}, items=3)
        _run(R, ["scope", "--out", o])
        with self.assertRaisesRegex(AssertionError, "--prior none is for the practical"):
            _run(R, ["rate", "--out", o, "--prior", "none"])
        with self.assertRaisesRegex(AssertionError, "utility is not in the scholarly framework"):
            _run(R, ["rate", "--out", o, "--redo", "utility"])

    def test_scores_from_another_framework_are_rated_again_not_mixed(self):
        R, o = self.R, self.folder(PRACTICAL, items=3)
        _run(R, ["scope", "--out", o])
        _run(R, ["rate", "--out", o, "--prior", "none"])
        self.rec.take()
        _write(os.path.join(o, "dossier.json"), {**PRACTICAL, "profile": "analytic"})
        W = load(HERE, "workspace")
        res = W.Workspace(o, R).results("topic", R.jload(os.path.join(o, "dossier.json")))
        self.assertEqual((res["rated"], [j["k"] for j in res["judges"]][:2]), (0, ["stakes", "plausibility"]))
        _run(R, ["rate", "--out", o, "--prior", "none"])
        self.assertEqual(len(self.rec.take()), len(R.jload(os.path.join(o, "candidates.json"))))
        for c in R.jload(os.path.join(o, "candidates.json")):
            self.assertEqual(sorted(c["ratings"]), ["novelty", "plausibility", "stakes", "surprise"])

    def test_one_part_of_a_plan_is_judged_as_a_proposal(self):
        R = self.R
        d = {**PRACTICAL, "areas": [{"id": "A1", "title": "How patients are reminded", "kind": "approach",
                                     "current": "Two text messages", "context": "The goal is fewer missed visits",
                                     "ask": "What other, more impactful ways could remind patients, for clinic managers?"},
                                    {"id": "A2", "title": "Who is targeted", "kind": "method",       # not a practical kind
                                     "current": "Everyone", "context": "The goal is fewer missed visits",
                                     "ask": "What other groups could be targeted, for clinic managers?"}]}
        o = self.folder(d, items=3, area="A1")
        _write(os.path.join(o, "A2", "quests", "scope", "state.json"),
               {"od_items": [], "items": _items(3, "Divergent option")})
        for aid, desc in (("A1", "an alternative approach or way of doing it"), ("A2", "an alternative choice")):
            _run(R, ["scope", "--out", o, "--area", aid])
            _run(R, ["rate", "--out", o, "--area", aid, "--prior", "none"])
            calls = self.rec.take()
            self.assertTrue(all(f"PROPOSAL ({desc})" in c[2] and "PROJECT\nReduce missed appointments" in c[2]
                                for c in calls), aid)
            self.assertIn("Your current choice ranks", _run(R, ["report", "--out", o, "--area", aid]))


class Models(unittest.TestCase):
    def setUp(self):
        self.R = load(HERE, "rethink")
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("RETHINK_", "QUEST_"))}
        p = unittest.mock.patch.dict(os.environ, clean, clear=True)
        p.start(); self.addCleanup(p.stop)

    def test_each_tier_has_its_model(self):
        Q, M = self.R.Q, self.R.M
        self.assertEqual(M.tier(Q, "main"), (None, None))                      # the CLI's configured default
        self.assertEqual(M.tier(Q, "judge"), ("claude-haiku-5-5", None))
        self.assertEqual(M.tier(Q, "draw"), ("claude-fable-5-2", "claude-opus-5-5"))
        M.use_main(Q, "claude-fable-5-2[1m]")                                  # --model, as the session names itself
        self.assertEqual(M.tier(Q, "main"), ("claude-fable-5-2", None))
        self.assertEqual(M.tier(Q, "judge"), ("claude-haiku-5-5", "claude-fable-5-2"))
        os.environ["RETHINK_JUDGE_MODEL"], os.environ["RETHINK_DRAW_MODEL"] = "claude-sonnet-5-5", "opus"
        self.assertEqual(M.tier(Q, "judge")[0], "claude-sonnet-5-5")
        self.assertEqual(M.tier(Q, "draw")[0], "opus")
        self.assertEqual(M.names(Q), {"main": "claude-opus-5-5", "judge": "claude-sonnet-5-5", "draw": "opus"})   # the brainstorm's cap shows

    def test_the_command_names_a_model_only_when_one_was_chosen(self):
        Q = self.R.Q
        for unset in (None, "", "default", " Default "):
            self.assertIsNone(Q.model_id(unset))
            self.assertNotIn("--model", Q.cli_cmd(unset))
        cmd = Q.cli_cmd("claude-fable-5-2", fallback=["claude-fable-5-2", "claude-opus-5-5", None])
        self.assertEqual(cmd[2:6], ["--model", "claude-fable-5-2", "--fallback-model", "claude-opus-5-5"])
        self.assertNotIn("--fallback-model", Q.cli_cmd("a", fallback="a"))      # a fallback equal to the model is no fallback
        web = Q.cli_cmd("a", tools="WebSearch", allow="WebSearch")
        self.assertEqual(web[web.index("--tools") + 1:web.index("--tools") + 4], ["WebSearch", "--allowedTools", "WebSearch"])
        self.assertEqual(Q.parse_reply(json.dumps({"result": "hi", "modelUsage": {
            "small": {"outputTokens": 2}, "big": {"outputTokens": 90}}})), ("hi", "big", ""))

    def test_a_model_the_account_lacks_stops_at_once(self):
        Q = self.R.Q
        tmp = tempfile.mkdtemp(prefix="rethink_stub_"); self.addCleanup(shutil.rmtree, tmp, True)
        stub = os.path.join(tmp, "no-model")
        with open(stub, "w") as f:
            f.write('#!/usr/bin/env python3\nimport json,sys\nsys.stdin.read()\n'
                    'print(json.dumps({"is_error": True, "result": "There\'s an issue with the selected model '
                    '(nope). It may not exist or you may not have access to it."}))\nsys.exit(1)\n')
        os.chmod(stub, 0o700)
        import time
        t0 = time.time()
        with unittest.mock.patch.object(Q, "CLAUDE_BIN", stub):
            with self.assertRaisesRegex(Q.FatalError, "nope is not available"):
                Q.claude("x", "nope")                                           # used to back off for a minute, then give up silently
            with self.assertRaisesRegex(Q.FatalError, "not available"):
                self.R.claude_web("x", model="nope")
        self.assertLess(time.time() - t0, 5)


class UsageLimits(unittest.TestCase):
    """The limit is checked before a run, and the model steps down as it fills."""

    def setUp(self):
        self.R = load(HERE, "rethink")
        self.Q = self.R.Q
        self.tmp = tempfile.mkdtemp(prefix="rethink_usage_"); self.addCleanup(shutil.rmtree, self.tmp, True)

    @staticmethod
    def reading(used, status="allowed"):
        return {"status": status, "used": used, "window": "five_hour", "windows": {"five_hour": used},
                "resets_at": 1794888000}

    def stub(self, body):
        path = os.path.join(self.tmp, f"cli{len(os.listdir(self.tmp))}")
        with open(path, "w") as f:
            f.write("#!/usr/bin/env python3\nimport json,sys\nsys.stdin.read()\n" + body)
        os.chmod(path, 0o700)
        return path

    def test_model_steps_down_as_the_limit_fills_and_never_up(self):
        Q = self.Q
        F, O, H = "claude-fable-5-2", "claude-opus-5-5", "claude-haiku-5-5"
        self.assertEqual([Q.step_down(F, u) for u in (.1, .49, .5, .79, .8, .99)], [O, O, O, O, H, H])   # a brainstorm: Opus at most
        self.assertEqual([Q.step_down(O, u) for u in (.1, .6, .9)], [O, O, H])
        self.assertEqual((Q.cap(F, O), Q.cap(O, O), Q.cap(H, O), Q.cap("x", O), Q.cap(None, O)), (O, O, H, "x", None))
        self.assertEqual([Q.step_down("sonnet", u) for u in (.1, .6, .9)], ["sonnet", "sonnet", H])
        self.assertEqual(Q.step_down(H, .1), H)
        self.assertEqual(Q.step_down("my-own-model", .95), "my-own-model")                # a model the ladder does not know
        self.assertIsNone(Q.step_down(None, .95))
        self.assertEqual([Q.step_down(F, u, ladder=self.R.M.DRAW_LADDER) for u in (.1, .6, .9)], [F, O, O])

    def test_the_limit_is_read_before_a_run(self):
        Q, F = self.Q, "claude-fable-5-2"
        P = unittest.mock.patch
        with P.dict(os.environ, {"QUEST_BUDGET": ""}):
            for used in (.2, .62):                                                        # a brainstorm on a Fable session: Opus,
                with P.object(Q, "usage_now", return_value=self.reading(used)):           # and nothing to announce
                    self.assertEqual(Q.budget(F)[::2], ("claude-opus-5-5", ""))
            with P.object(Q, "usage_now", return_value=self.reading(.2)):
                self.assertEqual(Q.budget("claude-opus-5-5")[0], "claude-opus-5-5")
                self.assertEqual(Q.budget("claude-sonnet-5-5")[0], "claude-sonnet-5-5")   # a cheaper session model is kept
            with P.object(Q, "usage_now", return_value=self.reading(.9)):
                model, usage, note = Q.budget(F)
                self.assertEqual(model, "claude-haiku-5-5")
                self.assertIn("90% of your 5-hour usage limit is used, so this runs on claude-haiku-5-5 instead of claude-opus-5-5", note)
            draw = self.R.M.DRAW_LADDER                                                   # drawings keep Fable while usage allows
            with P.object(Q, "usage_now", return_value=self.reading(.2)):
                self.assertEqual(Q.budget(F, draw)[::2], (F, ""))
            with P.object(Q, "usage_now", return_value=self.reading(.62)):
                self.assertEqual(Q.budget(F, draw)[0], "claude-opus-5-5")
                self.assertIn("instead of claude-fable-5-2", Q.budget(F, draw)[2])
            with P.object(Q, "usage_now", return_value=self.reading(1.01, "rejected")):
                with self.assertRaisesRegex(Q.FatalError, "5-hour Claude usage limit is used up; it resets at .+Nothing was started"):
                    Q.budget(F)
            with P.object(Q, "usage_now", return_value=None):                             # API billing: no limits to read,
                self.assertEqual(Q.budget(F), ("claude-opus-5-5", None, ""))              # and the cap still holds
            with P.object(Q, "usage_now", return_value=self.reading(.62)):
                with P.object(Q, "configured_model", return_value="fable"):               # no model named: the configured one
                    self.assertEqual(Q.budget(None)[0], "claude-opus-5-5")
                with P.object(Q, "configured_model", return_value=None):                  # and nothing configured: left alone
                    self.assertIsNone(Q.budget(None)[0])
        with P.dict(os.environ, {"QUEST_BUDGET": "0.5,0.6"}), P.object(Q, "usage_now", return_value=self.reading(.62)):
            self.assertEqual(Q.budget(F)[0], "claude-haiku-5-5")                          # the step-down points can be moved
        with P.dict(os.environ, {"QUEST_BUDGET": "off"}), P.object(Q, "usage_now", side_effect=AssertionError("probed")):
            self.assertEqual(Q.budget(F), (F, None, ""))                                  # off: exactly the model chosen
            self.assertEqual(Q.planned(F), F)
        with P.dict(os.environ, {"QUEST_BUDGET": ""}):
            self.assertEqual((Q.planned(F), Q.planned("claude-haiku-5-5")), ("claude-opus-5-5", "claude-haiku-5-5"))
            with P.object(Q, "configured_model", return_value="haiku"):
                self.assertIsNone(Q.planned(None))                                        # the configured model is cheap enough: left as is

    def test_usage_comes_from_the_cli_stream_and_the_probe_is_counted(self):
        Q = self.Q
        events = [{"type": "system", "subtype": "init"},
                  {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1794888000,
                   "rateLimitType": "five_hour", "unifiedWindows": {
                       "five_hour": {"utilization": 0.12, "resetsAt": 1794888000, "status": "allowed"},
                       "seven_day_overage_included": {"utilization": 0.45, "resetsAt": 1795410000, "status": "allowed"}}}},
                  {"type": "result", "is_error": False, "result": "ok", "total_cost_usd": 0.0005,
                   "modelUsage": {"claude-haiku-5-5": {"outputTokens": 4}}}]
        cli = self.stub("assert 'stream-json' in sys.argv and '--verbose' in sys.argv\n"
                        f"for e in {events!r}:\n    print(json.dumps(e))\n")
        with unittest.mock.patch.object(Q, "CLAUDE_BIN", cli):
            u = Q.usage_now()
        self.assertEqual((u["status"], u["used"], u["window"], u["resets_at"]), ("allowed", 0.45, "seven_day_overage_included", 1795410000))
        self.assertEqual(u["windows"]["five_hour"], 0.12)                                 # the fullest window decides
        self.assertEqual(Q.spent(), {"claude-haiku-5-5": {"calls": 1, "usd": 0.0005}})
        silent = self.stub("print(json.dumps({'type': 'result', 'is_error': False, 'result': 'ok'}))\n")
        with unittest.mock.patch.object(Q, "CLAUDE_BIN", silent):
            self.assertIsNone(Q.usage_now())                                              # no limits reported

    def test_a_spent_limit_stops_a_call_at_once(self):
        Q = self.Q
        cli = self.stub("print(json.dumps({'is_error': True, 'api_error_status': 429, "
                        "'result': \"You've hit your 5-hour limit \\u00b7 resets 6pm (America/New_York)\"}))\nsys.exit(1)\n")
        import time
        t0 = time.time()
        with unittest.mock.patch.object(Q, "CLAUDE_BIN", cli):
            with self.assertRaisesRegex(Q.FatalError, "usage limit reached"):             # used to retry for a minute, then give up silently
                Q.claude("x", "claude-fable-5-2")
        self.assertLess(time.time() - t0, 5)

    def test_each_step_adds_what_it_cost_to_the_runs_ledger(self):
        Q, M = self.Q, self.R.M
        Q.parse_reply(json.dumps({"result": "a", "total_cost_usd": 0.03, "modelUsage": {"claude-fable-5-2": {"outputTokens": 9}}}))
        Q.parse_reply(json.dumps({"result": "b", "total_cost_usd": 0.02, "modelUsage": {"claude-fable-5-2": {"outputTokens": 9}}}))
        M.record_spend(Q, self.tmp, "scope", {"claude-fable-5-2": {"calls": 49, "usd": 1.5}})   # plus the brainstorm's own record
        Q.SPENT.clear()
        Q.parse_reply(json.dumps({"result": "c", "total_cost_usd": 0.001, "modelUsage": {"claude-haiku-5-5": {"outputTokens": 9}}}))
        M.record_spend(Q, self.tmp, "rate")
        run = M.run_spend(Q, self.tmp)
        self.assertEqual(run["by_model"], {"claude-fable-5-2": {"calls": 51, "usd": 1.55}, "claude-haiku-5-5": {"calls": 1, "usd": 0.001}})
        self.assertEqual(run["usd"], 1.55)
        self.assertEqual(M.cost_line(run["by_model"]), "about $1.55 at API prices (claude-fable-5-2, claude-haiku-5-5)")
        self.assertEqual(M.run_spend(Q, os.path.join(self.tmp, "nowhere")), {"usd": 0, "by_model": {}})
        self.assertEqual(M.names(Q, self.tmp)["main"], "claude-fable-5-2")                # the page names what actually ran
        self.assertEqual(M.names(Q, self.tmp)["judge"], "claude-haiku-5-5")


class WorkspacePage(unittest.TestCase):
    def setUp(self):
        self.R, self.W = load(HERE, "rethink"), load(HERE, "workspace")
        self.out = tempfile.mkdtemp(prefix="rethink_ws_"); self.addCleanup(shutil.rmtree, self.out, True)
        _write(os.path.join(self.out, "dossier.json"), PRACTICAL)

    def test_criteria_can_change_until_the_first_brainstorm(self):
        ws = self.W.Workspace(self.out, self.R)
        st = ws.state()
        self.assertEqual((st["profile"], st["locked"]), ("practical", False))
        self.assertEqual(sorted(st["frameworks"]), ["analytic", "creative", "practical", "scholarly"])
        self.assertEqual(st["frameworks"]["practical"]["rq"], "Goal")
        d = ws.apply_edits({"profile": "analytic", "evidence": [{"type": "dataset", "text": "A fact"}]})
        self.assertEqual(d["profile"], "analytic")
        self.assertEqual(d["evidence"][0]["type"], "fact")                      # a type this framework lacks becomes its first
        os.makedirs(os.path.join(self.out, "quests", "scope"))
        self.assertTrue(ws.locked())
        with self.assertRaisesRegex(ValueError, "fixed once a run has started"):
            ws.apply_edits({"profile": "creative"})
        with self.assertRaisesRegex(ValueError, "Fill in the goal"):
            ws.apply_edits({"current_rq": " "})

    def test_shortlist_keeps_pin_order_and_never_holds_the_authors_own(self):
        ws = self.W.Workspace(self.out, self.R)
        ws.jobs["topic"] = {"status": "done", "log": [], "top": [], "report": ""}
        ws.pin({"key": "topic", "id": "Q007", "on": True})
        ws.pin({"key": "topic", "id": "Q002", "on": True})
        ws.pin({"key": "topic", "id": "Q007", "on": True})                      # pinned again: moves to the end, once
        self.assertEqual([x["id"] for x in ws.pins()], ["Q002", "Q007"])
        ws.pin({"key": "topic", "id": "Q002", "on": False})
        self.assertEqual([x["id"] for x in ws.state()["pins"]], ["Q007"])
        for bad in ({"key": "topic", "id": "ORIG", "on": True}, {"key": "nope", "id": "Q001", "on": True}):
            with self.assertRaises(ValueError):
                ws.pin(bad)
        self.assertIn('"pins": [{"key": "topic", "id": "Q007"', ws.snapshot())   # travels with the saved page

    def test_a_category_name_is_escaped_wherever_the_page_shows_it(self):
        with open(os.path.join(HERE, "workspace.html"), encoding="utf-8") as f:
            page = f.read()
        self.assertIn('>${esc(name)}${on ?', page)                             # the table header
        self.assertIn('data-sort="${esc(c)}"', page)
        self.assertIn('data-catdel="${esc(c)}"', page)
        self.assertNotRegex(page, r'>\$\{name\}|data-(sort|catdel)="\$\{c\}"')
        with open(os.path.join(HERE, "sketchbook.html"), encoding="utf-8") as f:
            sk = f.read()
        self.assertIn('data-catdel="${esc(x.k)}"', sk)
        self.assertNotRegex(sk, r'>\$\{x\.label\}')
        ws = self.W.Workspace(self.out, self.R)
        evil = '</script><img src=x onerror=1>'
        ws.categories({"add": {"name": evil, "def": '"><svg onload=1>'}})
        k = ws.dossier()["categories"]["add"][0]["k"]
        self.assertRegex(k, r"^u_[a-z0-9_]+$")                                  # the key carries none of the markup
        snap = ws.snapshot()
        self.assertNotIn("</script><img", snap)                                # the saved page can't be broken out of
        self.assertIn("<\\/script><img", snap)
        F = self.R.F                                                            # a hand-edited dossier: bad keys are ignored
        self.assertEqual(F.custom({"add": [{"k": 'u_x"><img src=x>', "name": "Bad"}, {"k": "u_ok", "name": "Fine"}]}).keys(),
                         {"u_ok"})

    def test_two_category_changes_at_once_start_one_rating_pass(self):
        ws = self.W.Workspace(self.out, self.R)
        ws.jobs["topic"] = {"status": "done", "log": [], "top": [], "report": "", "step": "", "ended": 1}
        started, gate = [], threading.Event()
        def run_batch(keys, steps=None):
            started.append(steps); gate.wait(5)
        ws.run_batch = run_batch
        errors = []
        def change(name):
            try:
                ws.categories({"add": {"name": name}})
            except ValueError as e:
                errors.append(str(e))
        ts = [threading.Thread(target=change, args=(n,)) for n in ("Safety", "Ethics")]
        for t in ts: t.start()
        for t in ts: t.join(5)
        gate.set()
        for t in ws.batch_threads: t.join(5)
        self.assertEqual(len(started), 1)                                       # one rating pass, not two
        self.assertEqual(len(errors), 1)
        self.assertIn("still going", errors[0])
        self.assertEqual(len(ws.dossier()["categories"]["add"]), 1)

    def test_only_a_claude_sign_in_link_is_shown_or_opened(self):
        C = load(os.path.join(HERE, "engine"), "rd_core")
        ok = "https://claude.ai/oauth/authorize?code=true&client_id=abc"
        self.assertEqual(C.signin_url(f"Open this link: {ok}"), ok)
        self.assertEqual(C.signin_url("see https://console.anthropic.com/login."), "https://console.anthropic.com/login")
        for bad in ("https://evil.example/login", "https://claude.ai.evil.example/x", "https://claude.ai@evil.example/x",
                    "https://notclaude.ai/x", "http://claude.ai/x", "no link here"):
            self.assertIsNone(C.signin_url("Visit " + bad), bad)
        self.assertEqual(C.signin_url(f"docs https://evil.example/a then {ok}"), ok)   # a stray address is skipped

    def test_a_design_brief_goes_to_the_sketch_pipeline(self):
        R = self.R
        for dossier, want in (({"brief": "A lamp"}, True), ({"display": "sketch", "current_rq": "x"}, True),
                              ({"display": "table", "brief": "A lamp"}, False), (PRACTICAL, False)):
            _write(os.path.join(self.out, "dossier.json"), dossier)
            self.assertEqual(R.is_sketch(self.out), want, dossier)


class BundledEngine(unittest.TestCase):
    """engine/ is /rethink's own copy of /quest. Before a release it must match the sibling ../quest/."""

    def test_engine_matches_sibling_quest(self):
        sib = os.path.join(os.path.dirname(HERE), "quest")
        if not os.path.isdir(sib):
            self.skipTest("no sibling ../quest/ to compare with")
        for f in ("quest.py", "rd_core.py"):
            with open(os.path.join(HERE, "engine", f), "rb") as a, open(os.path.join(sib, f), "rb") as b:
                self.assertEqual(a.read(), b.read(), f"engine/{f} differs from ../quest/{f}: "
                                 f"cp ../quest/quest.py ../quest/rd_core.py engine/")


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--write-golden":
        with open(GOLDEN, "w", encoding="utf-8") as f:
            json.dump(digest(capture(os.path.abspath(sys.argv[2]))), f, indent=1, sort_keys=True)
        print(f"wrote {GOLDEN}")
    elif len(sys.argv) >= 4 and sys.argv[1] == "--dump":
        with open(sys.argv[3], "w", encoding="utf-8") as f:
            json.dump(capture(os.path.abspath(sys.argv[2])), f, indent=1, sort_keys=True, ensure_ascii=False)
        print(f"wrote {sys.argv[3]}")
    else:
        unittest.main()

