"""
/rethink workspace: a local web page for the whole run, so the user never has to read the terminal.

    python3 rethink.py serve --out <out>

Claude writes a draft <out>/dossier.json (summary, field, audience, evidence, and in paper mode the areas
with context/ask; `meta`: title, authors, doc_type, words, pages, file) and starts this server
in the background. The page fits on about one screen and lets the user:
  1. see the paper's title, with a closed "Abstract" under it: field, audience, the rating
     criteria (one of four frameworks, frameworks.py), the abstract or summary, the research question, the
     thesis and the evidence, editable if opened;
  2. (paper mode) tick the areas to rethink; "Other options" (closed) holds adding an area, the number of
     ideas kept and a deeper literature search, saved as dossier["options"];
  3. press Start: the server saves dossier.json and runs scope -> rate -> report for each selected area
     in parallel (topic mode: one run);
  4. watch each chosen area's ideas fill in, indented under that area, while the areas not chosen roll up
     under "Other areas to rethink"; pin the ideas worth keeping to a shortlist (pins.json); then pick more
     areas or press Finish.

Bound to 127.0.0.1 only. Stdlib only. The process exits on Finish (or after IDLE_HOURS without a page
open) and prints a summary for Claude: which runs finished, where their reports are, and their top lines.
"""
import json, os, re, socket, subprocess, sys, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, unquote

HERE = os.path.dirname(os.path.abspath(__file__))
RETHINK_PY = os.path.join(HERE, "rethink.py")
PAGE = os.path.join(HERE, "workspace.html")
from page_parts import load_page, error_message, open_page as open_browser
IDLE_HOURS = 3          # no page poll and no running job for this long -> exit
STEPS = ["scope", "rate", "report"]

PINS = "pins.json"       # the user's shortlist: ideas pinned on the page, in pin order


class Workspace:
    def __init__(self, out, R):
        self.out, self.R = os.path.abspath(out), R
        self.lock = threading.Lock()
        self.jobs = {}            # key ("topic" or area id) -> job dict
        self.last_seen = time.time()
        self.finished = threading.Event()
        self.batch_threads = []
        d = self.dossier()
        if not d:
            sys.exit(f"{self.dpath()} missing: write the draft dossier first.")
        self.paper = bool(d.get("areas"))
        # runs that already finished in an earlier session show as done
        for key in ([a["id"] for a in d.get("areas", [])] if self.paper else ["topic"]):
            if os.path.exists(os.path.join(self.work(key), "rethink_report.md")):
                self.jobs[key] = {"status": "done", "step": "report", "log": ["Finished in an earlier session."],
                                  "report": self.report_rel(key), "started": None, "ended": None, "top": []}

    # --- files -------------------------------------------------------------------------------
    def dpath(self):
        return os.path.join(self.out, "dossier.json")

    def dossier(self):
        return self.R.jload(self.dpath())

    def read(self, rel):
        with self.R.uopen(os.path.join(self.out, rel)) as f:
            return f.read()

    def work(self, key):
        return self.out if key == "topic" else os.path.join(self.out, key)

    def report_rel(self, key):
        return "rethink_report.md" if key == "topic" else f"{key}/rethink_report.md"

    # --- live results: candidates.json (after the brainstorm) + ratings.jsonl (appended as each
    # literature summary and rating arrives), so the page fills in idea by idea ---------------------
    def results(self, key, d):
        R, work = self.R, self.work(key)
        area = None if key == "topic" else next((a for a in d.get("areas", []) if a["id"] == key), None)
        fw = R.profile(d)                       # the rating framework (not `p`: that is a candidate's prior below)
        kind = R.F.kind_of(fw, area.get("kind", "other")) if area else "question"
        keys = R.judges(kind, fw, d)
        cats = d.get("categories")
        cust = R.F.custom(cats)
        cands = R.jload(os.path.join(work, "candidates.json"), []) or []
        by = {c["id"]: c for c in cands}
        def fresh(k, v):                      # made under this framework, and (for the user's own) this definition
            return not R.F.stale(v, fw) and (k not in cust or v.get("cdef") == cust[k].get("def"))
        for c in cands:                       # scores and summaries made under another framework don't count
            c["ratings"] = {k: v for k, v in (c.get("ratings") or {}).items() if fresh(k, v)}
            if c.get("prior") and R.F.stale(c["prior"], fw):
                c.pop("prior")
        lp = os.path.join(work, "ratings.jsonl")
        if os.path.exists(lp):
            with R.uopen(lp) as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except ValueError:            # a line still being written
                        continue
                    c, r = by.get(rec.get("id")), rec.get("rating")
                    if not c:
                        continue
                    body = {k: v for k, v in rec.items() if k not in ("id", "rating")}
                    if R.F.stale(body, fw):
                        continue
                    if r == "prior":              # a new literature summary makes earlier ratings stale
                        c["prior"], c["ratings"] = body, {}
                    elif r in keys and fresh(r, body):
                        c["ratings"][r] = body
        done = [c for c in cands if R.complete(c, keys)]
        rows = [R.row_data(i + 1, c, d, keys, area) for i, c in enumerate(R.ranked(done, keys, fw, cats))]
        # ideas still being searched or judged, in search (priority) order, so the page can show every idea
        # as soon as the brainstorm ends and fill each one in as its literature and scores arrive
        pending = []
        for c in cands:
            if R.complete(c, keys):
                continue
            p = c.get("prior") or {}
            got = {k: c["ratings"][k]["score"] for k in keys if c["ratings"].get(k, {}).get("score") is not None}
            row = R.row_data(0, {**c, "ratings": {}}, d, [], area)
            row.update(phase="judging" if got else ("searched" if p.get("expected") else "searching"),
                       s=got, total=None, why={k: R.why_of(c, k) for k in got})
            pending.append(row)
        # while the brainstorm runs: how many raw ideas so far, and the latest few (quest appends items.jsonl live)
        raw, recent = 0, []
        ip = os.path.join(work, "quests", "scope", "items.jsonl")
        if os.path.exists(ip):
            with R.uopen(ip) as f:
                lines = [l for l in f if l.strip()]
            raw = len(lines)
            for l in lines[-3:]:
                try:
                    recent.append(json.loads(l).get("item", ""))
                except ValueError:
                    pass
        merged = sum(len(c.get("variants", [])) for c in cands)
        return {"rows": rows, "pending": pending, "raw": raw, "recent": recent if not cands else [],
                "merged": merged, "n": len(cands), "rated": len(done),
                "searched": sum(1 for c in cands if (c.get("prior") or {}).get("expected")),
                "judges": R.F.meta(fw, cats), "max": R.F.max_total(fw, keys), "currentLabel": R.orig_label(area, fw)}

    # --- state for the page ------------------------------------------------------------------
    # --- the downloadable copy: the same page, with the results built in and nothing left to run -----
    SNAPSHOT = "rethink_ideas.html"

    def snapshot(self):
        """Return the page as one self-contained HTML file and save it as <out>/rethink_ideas.html."""
        st = self.state()
        st["busy"] = False
        try:
            with open(os.path.join(HERE, "LICENSE.md"), encoding="utf-8") as f:
                lic = f.read()
        except OSError:
            lic = ""
        t = time.localtime()        # no %-d / %-I: the Windows strftime rejects them
        saved = (f"{time.strftime('%B', t)} {t.tm_mday}, {t.tm_year}, "
                 f"{(t.tm_hour % 12) or 12}:{t.tm_min:02d} {time.strftime('%p', t)}")
        data = {"state": st, "license": lic, "saved": saved}
        blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/").replace("<!--", "<\\!--")
        page = load_page(PAGE)
        mark = "\n<script>\n"
        i = page.index(mark)
        html = page[:i] + "\n<script>window.STATIC = " + blob + ";</script>" + page[i:]
        try:
            with open(os.path.join(self.out, self.SNAPSHOT), "w", encoding="utf-8") as f:
                f.write(html)
        except OSError:
            pass
        return html

    def state(self):
        self.last_seen = time.time()
        with self.lock:
            jobs = {k: {kk: v for kk, v in j.items()} for k, j in self.jobs.items()}
            for j in jobs.values():
                j["log"] = j["log"][-8:]
            d = self.dossier()
            results = {}
            for k in jobs:
                try:
                    results[k] = self.results(k, d)
                except (OSError, ValueError, KeyError, TypeError) as e:
                    results[k] = {"rows": [], "pending": [], "raw": 0, "recent": [], "merged": 0, "n": 0, "rated": 0, "searched": 0, "error": str(e)}
            F = self.R.F
            return {"mode": "paper" if self.paper else "topic", "dossier": d, "jobs": jobs,
                    "results": results, "busy": self.busy(), "out": self.out,
                    # the rating framework: this dossier's, and all four so the page can switch before Start
                    "profile": self.R.profile(d), "frameworks": {q: F.terms(q) for q in F.PROFILES},
                    "locked": self.locked(), "models": self.R.M.names(self.R.Q, self.out), "pins": self.pins(),
                    "spent": self.R.M.run_spend(self.R.Q, self.out)}

    def locked(self):
        """True once anything has been brainstormed: the framework can no longer change in this folder."""
        d = self.dossier() or {}
        return bool(self.jobs) or any(os.path.isdir(os.path.join(self.work(k), "quests"))
                                      for k in ["topic"] + [a["id"] for a in d.get("areas", [])])

    # --- the shortlist: ideas the user pinned, in pin order ------------------------------------------
    def pins(self):
        return self.R.jload(os.path.join(self.out, PINS), []) or []

    def pin(self, body):
        key, cid = str(body.get("key", "")), str(body.get("id", ""))
        if key not in self.jobs or not re.fullmatch(r"Q\d{1,5}", cid):      # the author's own choice is never pinned
            raise ValueError("That idea can't be pinned.")
        with self.lock:
            pins = [x for x in self.pins() if (x.get("key"), x.get("id")) != (key, cid)]
            if body.get("on"):
                pins.append({"key": key, "id": cid, "at": time.time()})
            self.R.jsave(os.path.join(self.out, PINS), pins)
        return pins

    def busy(self):
        return any(j["status"] in ("queued", "running") for j in self.jobs.values())

    # --- edits from the page -----------------------------------------------------------------
    def apply_edits(self, body):
        d = self.dossier()
        F = self.R.F
        if body.get("profile") in F.PROFILES and body["profile"] != self.R.profile(d):
            if self.locked():
                raise ValueError("The rating criteria are fixed once a run has started here. "
                                 "Start a new rethink to score on different ones.")
            d["profile"] = body["profile"]
        p = self.R.profile(d)
        t = F.FW[p]["terms"]
        for k in ("summary", "current_rq", "current_thesis", "home_field", "home_audience", "constraints"):
            if isinstance(body.get(k), str):
                d[k] = body[k].strip()
        if isinstance(body.get("title"), str) and body["title"].strip():      # the page's heading
            meta = d.get("meta") if isinstance(d.get("meta"), dict) else {}
            if meta.get("title") != body["title"].strip():
                meta["title"] = body["title"].strip()
                meta.pop("title_generated", None)                          # the user's own wording now
            d["meta"] = meta
        if isinstance(body.get("evidence"), list):
            ev = []
            for i, e in enumerate(x for x in body["evidence"] if (x.get("text") or "").strip()):
                ev.append({"id": f"E{i + 1}", "type": e.get("type") if e.get("type") in t["ev_types"]
                           else t["ev_types"][0], "text": e["text"].strip()})
            d["evidence"] = ev
        if self.paper and isinstance(body.get("areas"), list):
            by_id = {a["id"]: a for a in d.get("areas", [])}
            for e in body["areas"]:
                a = by_id.get(e.get("id"))
                if not a:
                    continue
                for k in ("title", "current", "context", "ask"):
                    if isinstance(e.get(k), str) and e[k].strip():
                        a[k] = e[k].strip()
                if e.get("kind") in F.FW[p]["kinds"]:
                    a["kind"] = e["kind"]
        if isinstance(body.get("options"), dict):      # the page's "Other options" box
            o, opt = body["options"], d.setdefault("options", {})
            if o.get("keep_n") in (10, 20, 30):
                opt["keep_n"] = o["keep_n"]
            opt.pop("deep", None)
        if not d.get("home_field") or not d.get("home_audience"):
            raise ValueError("Home field and audience can't be empty.")
        if p == "scholarly" and not d.get("evidence"):
            raise ValueError("Keep at least one evidence item.")
        if p != "scholarly" and not self.paper and not d.get("current_rq"):
            raise ValueError(f"Fill in the {t['rq'].lower()}: it is what the ideas have to answer.")
        return d

    def draft_setup(self, d, title, kind, current):
        """(context, ask) for an area, drafted by one model call; the current choice is never in them."""
        prompt = self.R.F.add_area_prompt(self.R.profile(d), d["home_field"], self.R.audience(d),
                                          self.R.rq_text(d), d.get("summary", ""), self.R.evidence_text(d),
                                          title, kind, current or "(not stated)")
        res = self.R.ask_json(prompt, effort="low")
        if not res or not res.get("context") or not res.get("ask"):
            raise ValueError(f"Couldn't draft the brainstorm set-up for “{title}” (the model call failed). Try again.")
        return self.R.no_periods(res["context"].strip()), res["ask"].strip()

    def add_area(self, body):
        title, kind, current = (body.get("title") or "").strip(), body.get("kind"), (body.get("current") or "").strip()
        if not title:
            raise ValueError("Give the new area a title.")
        d = self.apply_edits(body.get("edits") or {})
        if kind not in self.R.F.FW[self.R.profile(d)]["kinds"]:
            kind = "other"
        context, ask = self.draft_setup(d, title, kind, current)
        ids = [int(m.group(1)) for a in d.get("areas", []) if (m := re.match(r"A(\d+)$", a.get("id", "")))]
        area = {"id": f"A{max(ids, default=0) + 1}", "title": title, "kind": kind,
                "current": current or "(not stated)", "context": context, "ask": ask}
        d.setdefault("areas", []).append(area)
        self.R.jsave(self.dpath(), d)
        print(f"[workspace] added area {area['id']}: {title}", flush=True)
        return area

    def start(self, body):
        with self.lock:
            if self.busy():
                raise ValueError("A run is still going. Wait for it to finish before starting more.")
        d = self.apply_edits(body)
        if self.paper:
            sel = [s for s in body.get("selected", []) if any(a["id"] == s for a in d["areas"])]
            if not sel:
                raise ValueError("Tick at least one area.")
            for s in sel:
                area = next(a for a in d["areas"] if a["id"] == s)
                if not area.get("title"):
                    raise ValueError(f"{s} needs a title.")
                if not area.get("context") or not area.get("ask"):
                    area["context"], area["ask"] = self.draft_setup(d, area["title"], area.get("kind", "other"),
                                                                    area.get("current", ""))
                    self.R.jsave(self.dpath(), d)
                    print(f"[workspace] drafted the brainstorm set-up for {s}", flush=True)
                if self.R.leaks_current(area, self.R.scope_prompt(d, area)):
                    raise ValueError(f"{s}: the brainstorm set-up quotes your current choice. "
                                     "Edit its context or question so the current choice isn't in it.")
            d["selected"] = sorted(set(d.get("selected", [])) | set(sel), key=lambda x: int(x[1:]))
            keys = sel
        else:
            keys = ["topic"]
        d["confirmed"] = True
        d["profile"] = self.R.profile(d)          # fixed from here on: every score in this folder uses it
        self.R.jsave(self.dpath(), d)
        with self.lock:
            for k in keys:
                self.jobs[k] = {"status": "queued", "step": "", "log": [], "report": "", "top": [],
                                "started": time.time(), "ended": None}
        print(f"[workspace] confirmed; running {', '.join(keys)}", flush=True)
        t = threading.Thread(target=self.run_batch, args=(keys,), daemon=True)
        t.start()
        self.batch_threads.append(t)

    # --- rating categories: "+" adds one of the user's own, × removes any; finished areas are re-scored ---
    def categories(self, body):
        with self.lock:
            if self.busy():
                raise ValueError("A run is still going. Change the rating categories once it finishes.")
            d = self.dossier()
            F, p = self.R.F, self.R.profile(d)
            cats = d.get("categories") if isinstance(d.get("categories"), dict) else {}
            cats.setdefault("add", []); cats.setdefault("drop", [])
            add, drop = body.get("add"), body.get("drop")
            steps = ["report"]
            if isinstance(add, dict):
                name = re.sub(r"\s+", " ", str(add.get("name", ""))).strip()[:40]
                if not name:
                    raise ValueError("Give the rating category a name.")
                k = "u_" + (re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "own")
                if k in F.custom(cats) or name.lower() in {F.LABEL.get(x, "").lower() for x in F.keys_for(p, cats)}:
                    raise ValueError("That rating category is already there.")
                if len(F.custom(cats)) >= F.MAX_CUSTOM:
                    raise ValueError(f"Up to {F.MAX_CUSTOM} rating categories of your own.")
                cats["add"].append({"k": k, "name": name, "def": str(add.get("def", "")).strip()[:200]})
                if k in cats["drop"]:
                    cats["drop"].remove(k)
                steps = ["rate", "report"]
            elif isinstance(drop, str):
                if drop not in F.keys_for(p, cats):
                    raise ValueError("That rating category isn't there.")
                if len(F.keys_for(p, cats)) <= 1:
                    raise ValueError("Keep at least one rating category.")
                if drop in F.custom(cats):
                    cats["add"] = [c for c in cats["add"] if c.get("k") != drop]
                else:
                    cats["drop"].append(drop)
            else:
                raise ValueError("Nothing to change.")
            d["categories"] = cats
            self.R.jsave(self.dpath(), d)
            done = [k for k, j in self.jobs.items() if j["status"] == "done"]
            for k in done:                       # queued under the same lock as the check above, so a second
                self.jobs[k].update(status="queued", step="", ended=None)    # change sent at once is refused
        if done:
            t = threading.Thread(target=self.run_batch, args=(done, steps), daemon=True)
            t.start()
            self.batch_threads.append(t)
        print(f"[workspace] rating categories: {', '.join(F.keys_for(p, cats))}", flush=True)
        return cats

    # --- pipeline ----------------------------------------------------------------------------
    def run_batch(self, keys, steps=None):
        threads = [threading.Thread(target=self.run_job, args=(k, len(keys), steps), daemon=True) for k in keys]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    def run_job(self, key, n_parallel, steps=None):
        area_args = [] if key == "topic" else ["--area", key]
        job = self.jobs[key]
        job["status"] = "running"
        opt = (self.dossier() or {}).get("options") or {}
        for step in steps or STEPS:
            job["step"], job["step_at"] = step, time.time()
            cmd = [sys.executable, RETHINK_PY, step, "--out", self.out] + area_args
            if step == "rate":              # share the call budget across areas running at once
                cmd += ["--web-workers", str(max(6, 24 // n_parallel)), "--workers", str(max(8, 24 // n_parallel))]
            if step == "scope" and opt.get("keep_n"):
                cmd += ["--keep-n", str(opt["keep_n"])]
            lines = self.stream(cmd, job)
            if job.get("rc"):
                job.update(status="failed", ended=time.time(), error=error_message(lines, step))
                print(f"[{key}] FAILED during {step}: {' | '.join(lines[-3:])}", flush=True)
                return
            if step == "report":
                job["top"] = [l for l in lines if re.match(r"(★ |\d+\. \[)", l)][:6]
        job.update(status="done", report=self.report_rel(key), ended=time.time())
        print(f"[{key}] done: {os.path.join(self.out, self.report_rel(key))}", flush=True)
        try:
            self.snapshot()
            print(f"[{key}] page saved: {os.path.join(self.out, self.SNAPSHOT)}", flush=True)
        except Exception as e:                                  # the copy is a convenience; never fail a run for it
            print(f"[{key}] could not save the page copy: {e}", flush=True)
        for l in job["top"]:
            print(f"[{key}]   {l}", flush=True)

    def stream(self, cmd, job):
        lines = []
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             encoding="utf-8", errors="replace", bufsize=1)
        for line in p.stdout:
            line = line.rstrip()
            if line:
                lines.append(line)
                with self.lock:
                    job["log"].append(line)
                    del job["log"][:-40]
        job["rc"] = p.wait()
        return lines

    def final_summary(self):
        page = os.path.join(self.out, self.SNAPSHOT)
        if os.path.exists(page):
            from urllib.parse import quote
            print(f"\nYour idea page is saved to: {page}", flush=True)
            print(f"file://{quote(page)}", flush=True)
        else:
            print("\nNo idea page was saved.", flush=True)


def make_handler(ws):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self.send(200, load_page(PAGE), "text/html; charset=utf-8")
            if path == "/api/state":
                return self.send(200, json.dumps(ws.state(), ensure_ascii=False))
            if path == "/download":
                html = ws.snapshot().encode("utf-8")
                name = "ReThink_Ideas_" + re.sub(r"[^A-Za-z0-9_-]+", "_", os.path.basename(ws.out)) + ".html"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(len(html)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html)
                return
            if path == "/license":
                lic = os.path.join(os.path.dirname(os.path.abspath(__file__)), "LICENSE.md")
                if not os.path.isfile(lic):
                    return self.send(404, "not found", "text/plain")
                with open(lic, encoding="utf-8") as f:
                    return self.send(200, f.read(), "text/plain; charset=utf-8")
            if path.startswith("/out/"):
                rel = unquote(path[5:])
                full = os.path.realpath(os.path.join(ws.out, rel))
                if not full.startswith(os.path.realpath(ws.out) + os.sep) or not os.path.isfile(full):
                    return self.send(404, "not found", "text/plain")
                ctype = {".html": "text/html; charset=utf-8", ".md": "text/plain; charset=utf-8",
                         ".json": "application/json"}.get(os.path.splitext(full)[1], "application/octet-stream")
                with open(full, "rb") as f:
                    return self.send(200, f.read(), ctype)
            self.send(404, "not found", "text/plain")

        def do_POST(self):
            path = urlparse(self.path).path
            if self.headers.get("Origin") not in (None, f"http://127.0.0.1:{self.server.server_port}",
                                                  f"http://localhost:{self.server.server_port}"):
                return self.send(403, json.dumps({"error": "bad origin"}))
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if path == "/api/start":
                    ws.start(body)
                    return self.send(200, json.dumps({"ok": True}))
                if path == "/api/save":
                    ws.R.jsave(ws.dpath(), ws.apply_edits(body))
                    return self.send(200, json.dumps({"ok": True}))
                if path == "/api/add_area":
                    return self.send(200, json.dumps({"ok": True, "area": ws.add_area(body)}, ensure_ascii=False))
                if path == "/api/categories":
                    return self.send(200, json.dumps({"ok": True, "categories": ws.categories(body)}, ensure_ascii=False))
                if path == "/api/pin":
                    return self.send(200, json.dumps({"ok": True, "pins": ws.pin(body)}))
                if path == "/api/finish":
                    if ws.busy():
                        raise ValueError("A run is still going; finish after it ends (or stop it in the terminal).")
                    try:
                        ws.snapshot()
                    except Exception:
                        pass
                    self.send(200, json.dumps({"ok": True}))
                    ws.finished.set()
                    return
            except ValueError as e:
                return self.send(400, json.dumps({"error": str(e)}))
            except Exception as e:  # noqa: BLE001 - report anything to the page instead of dying
                return self.send(500, json.dumps({"error": f"{type(e).__name__}: {e}"}))
            self.send(404, json.dumps({"error": "unknown"}))
    return H


def serve(out, R, port=0, open_page=True, auto_start=False):
    ws = Workspace(out, R)
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(ws))
    url = f"http://127.0.0.1:{srv.server_port}/"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Rethink workspace: {url}  (out: {ws.out})", flush=True)
    names = R.M.names(R.Q)
    print(f"Models: brainstorm on {names['main']}; search and ratings on {names['judge']}", flush=True)
    if open_page:                            # as soon as the server listens, before the run starts
        open_browser(url)
    if auto_start and not ws.paper:          # the run starts at once; paper mode still waits for the areas to be ticked
        try:
            ws.start({})
        except ValueError as e:
            print(f"[workspace] could not start: {e}", flush=True)
    while not ws.finished.wait(30):
        if not ws.busy() and time.time() - ws.last_seen > IDLE_HOURS * 3600:
            print(f"[workspace] no page open for {IDLE_HOURS} h; closing.", flush=True)
            break
    srv.shutdown()
    ws.final_summary()
