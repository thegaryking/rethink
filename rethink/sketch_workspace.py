"""The /rethink sketchbook: a local page for ideas with a visible form. The user confirms the brief; the
page then runs scope → rate → draw → report (sketch.py) and shows the drawings as a scored, labelled grid.

    python3 rethink.py serve --out <out>      (a dossier with display "sketch" comes here)

Bound to 127.0.0.1 only. Stdlib only."""
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, unquote

HERE = os.path.dirname(os.path.abspath(__file__))
RETHINK_PY = os.path.join(HERE, 'sketch.py')
PAGE = os.path.join(HERE, 'sketchbook.html')
from page_parts import load_page, error_message, open_page as open_browser
STEPS = ['scope', 'rate', 'draw', 'report']
KEEP_N, DRAW_N = 30, 20          # designs selected and rated; designs drawn
IDLE_HOURS = 3


class Workspace:
    def __init__(self, out, R):
        self.out, self.R = os.path.abspath(out), R
        self.lock = threading.RLock()
        self.last_seen = time.time()
        self.finished = threading.Event()
        if not self.dossier():
            raise ValueError('dossier.json missing: write the design brief first.')
        existing = os.path.exists(os.path.join(self.out, 'rethink_report.md'))
        self.job = {'status': 'done' if existing else 'idle', 'step': '', 'log': [],
                    'started': None, 'ended': None}
        if existing:
            results = self.results()
            if results['drawn_target'] < results['n_target'] or any(r['error'] for r in results['rows']):
                self.job['status'] = 'partial'

    def dpath(self):
        return os.path.join(self.out, 'dossier.json')

    def dossier(self):
        return self.R.jload(self.dpath(), {})

    def busy(self):
        return self.job['status'] in ('queued', 'running')

    def results(self):
        R = self.R
        v = R.view(self.out, self.dossier())       # every candidate with its drawing, its scores and its rank
        rows, cands = v['rows'], v['rows']
        raw, recent = 0, []
        path = os.path.join(self.out, 'quests', 'scope', 'items.jsonl')
        try:
            with R.uopen(path) as f:
                for line in f:
                    try:
                        item = json.loads(line).get('item', '')
                    except ValueError:
                        continue
                    raw += 1
                    recent.append(item)
            recent = recent[-3:]
        except FileNotFoundError:
            pass
        target = [c for c in rows if c['target']]
        return {'rows': rows, 'drawn': sum(bool(c['svg']) for c in rows), 'n': len(rows),
                # the designs this run draws (the best rated, plus the author's own) and how far along they are
                'n_target': len(target), 'drawn_target': sum(bool(c['svg']) for c in target),
                'rated': sum(c['total'] is not None for c in rows),
                'judges': v['judges'], 'max': v['max'], 'draw_n': v['draw_n'],
                'drawing': sum(c['drawing'] for c in rows), 'raw': raw, 'recent': recent if not cands else [],
                'selection': R.jload(os.path.join(self.out, 'selection.json'), {}),
                'run': R.jload(os.path.join(self.out, 'drawing_run.json'), {})}

    def state(self):
        self.last_seen = time.time()
        with self.lock:
            return {'dossier': self.dossier(), 'job': {**self.job, 'log': self.job['log'][-8:]},
                    'results': self.results(), 'busy': self.busy(), 'out': self.out,
                    'default_workers': self.R.default_workers(),
                    'profile': self.R.profile(self.dossier()), 'locked': self.locked(),
                    'frameworks': {q: self.R.F.terms(q) for q in self.R.F.SKETCH_PROFILES},
                    'pins': self.pins(), 'models': self.R.M.names(self.R.Q, self.out), 'spent': self.R.M.run_spend(self.R.Q, self.out),
                    'has_gallery': os.path.isfile(os.path.join(self.out, 'gallery.html')),
                    'has_report': os.path.isfile(os.path.join(self.out, 'rethink_report.md'))}

    # --- the shortlist: sketches the user pinned, in pin order ---------------------------------------
    def pins(self):
        return self.R.jload(os.path.join(self.out, 'pins.json'), []) or []

    def pin(self, body):
        cid = str(body.get('id', ''))
        cands = self.R.jload(os.path.join(self.out, 'candidates.json'), []) or []
        if not re.fullmatch(r'Q\d{1,5}', cid) or cid not in {c['id'] for c in cands}:   # never the author's own design
            raise ValueError("That design can't be pinned.")
        with self.lock:
            pins = [x for x in self.pins() if x.get('id') != cid]
            if body.get('on'):
                pins.append({'id': cid, 'at': time.time()})
            self.R.jsave(os.path.join(self.out, 'pins.json'), pins)
            if os.path.isfile(os.path.join(self.out, 'gallery.html')) and not self.busy():
                self.R.write_gallery(self.out, self.dossier())       # the saved file marks the shortlist too
        return pins

    def locked(self):
        """True once the brainstorm exists: the brief and the rating framework are then fixed for this folder."""
        return os.path.exists(os.path.join(self.out, 'quests', 'scope', 'state.json'))

    def apply_edits(self, body):
        d = self.dossier()
        if body.get('profile') in self.R.F.SKETCH_PROFILES and body['profile'] != self.R.profile(d):
            if self.locked():
                raise ValueError('The rating criteria are fixed once a brief has been brainstormed. '
                                 'Use a new folder to score on different ones.')
            d['profile'] = body['profile']
        for k in ('summary', 'brief', 'current_design', 'home_field', 'home_audience', 'constraints'):
            if isinstance(body.get(k), str):
                d[k] = body[k].strip()
        if isinstance(body.get('title'), str) and body['title'].strip():
            d.setdefault('meta', {})['title'] = body['title'].strip()
        if isinstance(body.get('requirements'), list):
            reqs = []
            for e in body['requirements']:
                if not isinstance(e, dict) or not isinstance(e.get('text'), str) or not e['text'].strip():
                    continue
                reqs.append({'id': f'R{len(reqs)+1}', 'type': e.get('type', 'requirement'), 'text': e['text'].strip()})
            d['requirements'] = reqs
        workers = body.get('options', {}).get('workers', d.get('options', {}).get('workers', self.R.default_workers()))
        if type(workers) is not int or not 1 <= workers <= self.R.MAX_WORKERS:
            raise ValueError('Choose between 1 and 8 drawing workers.')
        # Old dossiers may still say 20 ideas / 5 drawings / deep search. Those settings are retired.
        d['options'] = {'keep_n': KEEP_N, 'draw_n': DRAW_N, 'workers': workers}
        if not d.get('brief') or not d.get('home_field') or not d.get('home_audience') or not d.get('requirements'):
            raise ValueError('Keep a brief, design field, audience and at least one requirement.')
        return d

    def save(self, body):
        with self.lock:
            if self.busy():
                raise ValueError('Wait for the current run to finish before editing.')
            if os.path.exists(os.path.join(self.out, 'quests', 'scope', 'state.json')):
                raise ValueError('This brief already has a brainstorm. Use a new folder for edits.')
            self.R.jsave(self.dpath(), self.apply_edits(body))

    def start(self, body):
        with self.lock:
            if self.busy():
                raise ValueError('A run is already in progress.')
            d = self.apply_edits(body)
            # Avoid reusing a brainstorm for a different brief through a stale browser tab.
            before = self.dossier()
            has_brainstorm = os.path.exists(os.path.join(self.out, 'quests', 'scope', 'state.json'))
            relevant = ('brief', 'home_field', 'home_audience', 'constraints')
            reqs = lambda x: [(e.get('type', 'requirement'), e['text']) for e in x.get('requirements', [])]
            changed = any(d.get(k) != before.get(k) for k in relevant) or reqs(d) != reqs(before)
            if has_brainstorm and changed:
                raise ValueError('This folder already has a brainstorm. Use a new run folder for a changed brief.')
            d['confirmed'] = True
            d['display'], d['profile'] = 'sketch', self.R.profile(d)
            self.R.jsave(self.dpath(), d)
            self.launch(STEPS)

    def redraw(self, body):
        with self.lock:
            if self.busy():
                raise ValueError('A drawing batch is already running.')
            cid = body.get('id')
            cands = self.R.jload(os.path.join(self.out, 'candidates.json'), [])
            if not cands:
                raise ValueError('Start the brainstorm first.')
            if cid is not None and (not self.R.valid_id(cid) or cid not in {c['id'] for c in cands}):
                raise ValueError('Unknown design.')
            if isinstance(body.get('options'), dict):
                self.R.jsave(self.dpath(), self.apply_edits({'options': body['options']}))
            self.launch(['draw', 'report'], cid=cid)

    # --- rating categories: "+" adds one of the user's own, × removes any; a finished run is re-scored, the
    # designs that enter the best 20 are drawn, and the gallery is rewritten -------------------------------
    def categories(self, body):
        with self.lock:
            if self.busy():
                raise ValueError('A run is still going. Change the rating categories once it finishes.')
            d = self.dossier()
            F, p = self.R.F, self.R.profile(d)
            cats = d.get('categories') if isinstance(d.get('categories'), dict) else {}
            cats.setdefault('add', []); cats.setdefault('drop', [])
            add, drop = body.get('add'), body.get('drop')
            steps = ['draw', 'report']
            if isinstance(add, dict):
                name = re.sub(r'\s+', ' ', str(add.get('name', ''))).strip()[:40]
                if not name:
                    raise ValueError('Give the rating category a name.')
                k = 'u_' + (re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_') or 'own')
                if k in F.custom(cats) or name.lower() in {F.LABEL.get(x, '').lower() for x in F.keys_for(p, cats)}:
                    raise ValueError('That rating category is already there.')
                if len(F.custom(cats)) >= F.MAX_CUSTOM:
                    raise ValueError(f'Up to {F.MAX_CUSTOM} rating categories of your own.')
                cats['add'].append({'k': k, 'name': name, 'def': str(add.get('def', '')).strip()[:200]})
                if k in cats['drop']:
                    cats['drop'].remove(k)
                steps = ['rate', 'draw', 'report']
            elif isinstance(drop, str):
                if drop not in F.keys_for(p, cats):
                    raise ValueError("That rating category isn't there.")
                if len(F.keys_for(p, cats)) <= 1:
                    raise ValueError('Keep at least one rating category.')
                if drop in F.custom(cats):
                    cats['add'] = [c for c in cats['add'] if c.get('k') != drop]
                else:
                    cats['drop'].append(drop)
            else:
                raise ValueError('Nothing to change.')
            d['categories'] = cats
            self.R.jsave(self.dpath(), d)
            if os.path.isfile(self.R.ratings_path(self.out)):      # designs already scored: bring them up to date
                self.launch(steps)
            print(f"[sketchbook] rating categories: {', '.join(F.keys_for(p, cats))}", flush=True)
            return cats

    def launch(self, steps, cid=None):
        self.job = {'status': 'queued', 'step': '', 'log': [], 'started': time.time(), 'ended': None}
        threading.Thread(target=self.run_job, args=(steps, cid), daemon=True).start()

    def run_job(self, steps, cid=None):
        job = self.job
        job['status'] = 'running'
        opt = self.dossier().get('options', {})
        workers = opt.get('workers', self.R.default_workers())
        try:
            for step in steps:
                with self.lock:
                    job.update(step=step, step_at=time.time())
                cmd = [sys.executable, RETHINK_PY, step, '--out', self.out]
                if step == 'scope':
                    cmd += ['--keep-n', str(KEEP_N), '--workers', str(workers)]
                if step == 'rate':
                    cmd += ['--workers', str(workers)]
                if step == 'draw':
                    cmd += ['--top', str(DRAW_N), '--workers', str(workers)]
                    if cid:
                        cmd += ['--ids', cid, '--redo']
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                     encoding='utf-8', errors='replace', bufsize=1)
                lines = []
                for line in p.stdout:
                    line = line.rstrip()
                    if line:
                        lines.append(line)
                        with self.lock:
                            job['log'].append(line)
                            del job['log'][:-30]
                        print(line, flush=True)
                if p.wait():
                    raise ValueError(error_message(lines, step))
            results = self.results()
            errors = any(r['error'] for r in results['rows'])
            job['status'] = 'partial' if results['drawn_target'] < results['n_target'] or errors else 'done'
        except Exception as e:
            with self.lock:
                job['log'].append(str(e))
                job['status'], job['error'] = 'failed', str(e)
        finally:
            job['ended'] = time.time()


def make_handler(ws):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, code, body, ctype='application/json; charset=utf-8'):
            data = body if isinstance(body, bytes) else body.encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ('/', '/index.html'):
                return self.send(200, load_page(PAGE), 'text/html; charset=utf-8')
            if path == '/api/state':
                return self.send(200, json.dumps(ws.state(), ensure_ascii=False))
            if path == '/license':
                lic = os.path.join(HERE, 'LICENSE.md')
                if not os.path.isfile(lic):
                    return self.send(404, 'not found', 'text/plain')
                with open(lic, encoding='utf-8') as f:
                    return self.send(200, f.read(), 'text/plain; charset=utf-8')
            if path.startswith('/out/'):
                full = os.path.realpath(os.path.join(ws.out, unquote(path[5:])))
                if not full.startswith(os.path.realpath(ws.out) + os.sep) or not os.path.isfile(full):
                    return self.send(404, 'not found', 'text/plain')
                types = {'.html': 'text/html; charset=utf-8', '.md': 'text/plain; charset=utf-8',
                         '.json': 'application/json', '.svg': 'image/svg+xml'}
                with open(full, 'rb') as f:
                    return self.send(200, f.read(), types.get(os.path.splitext(full)[1], 'application/octet-stream'))
            self.send(404, 'not found', 'text/plain')

        def do_POST(self):
            path = urlparse(self.path).path
            if self.headers.get('Origin') not in (None, f'http://127.0.0.1:{self.server.server_port}',
                                                  f'http://localhost:{self.server.server_port}'):
                return self.send(403, json.dumps({'error': 'bad origin'}))
            try:
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
                if path == '/api/start':
                    ws.start(body)
                elif path == '/api/save':
                    ws.save(body)
                elif path == '/api/draw':
                    ws.redraw(body)
                elif path == '/api/categories':
                    return self.send(200, json.dumps({'ok': True, 'categories': ws.categories(body)}, ensure_ascii=False))
                elif path == '/api/pin':
                    return self.send(200, json.dumps({'ok': True, 'pins': ws.pin(body)}))
                elif path == '/api/finish':
                    with ws.lock:
                        if ws.busy():
                            raise ValueError('Wait for the drawing batch to finish.')
                        ws.finished.set()
                else:
                    return self.send(404, json.dumps({'error': 'unknown endpoint'}))
                return self.send(200, json.dumps({'ok': True}))
            except ValueError as e:
                return self.send(400, json.dumps({'error': str(e)}))
            except Exception as e:
                return self.send(500, json.dumps({'error': str(e)}))
    return H


def serve(out, R, port=0, open_page=True, auto_start=False):
    ws = Workspace(out, R)
    srv = ThreadingHTTPServer(('127.0.0.1', port), make_handler(ws))
    url = f'http://127.0.0.1:{srv.server_port}/'
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f'Rethink sketchbook: {url}  (out: {ws.out})', flush=True)
    names = R.M.names(R.Q)
    print(f"Models: brainstorm on {names['main']}; ratings on {names['judge']}; drawings on {names['draw']}", flush=True)
    if open_page:                            # as soon as the server listens, before the run starts
        open_browser(url)
    if auto_start:                           # the run starts at once, no Start click
        try:
            ws.start({})
        except ValueError as e:
            print(f'[sketchbook] could not start: {e}', flush=True)
    while not ws.finished.wait(30):
        if not ws.busy() and time.time() - ws.last_seen > IDLE_HOURS * 3600:
            break
    srv.shutdown()
    srv.server_close()
    print(f"Sketchbook closed. Gallery: {os.path.join(ws.out, 'gallery.html')}", flush=True)
    spent = R.M.run_spend(R.Q, ws.out)['by_model']
    if spent:
        print(f'Usage: {R.M.cost_line(spent)}')
    rows = {r['id']: r for r in ws.results()['rows']}
    short = [rows[x['id']] for x in ws.pins() if x.get('id') in rows]
    if short:                                # what the user marked as worth keeping, in the order they pinned
        print('Shortlist (pinned by the user, in pin order):')
        for i, r in enumerate(short, 1):
            print(f"  {i}. [{r['id']}] {r['label']}: {r['question']}")
    top = [r for r in ws.results()['rows'] if r['rank'] is not None][:5]
    if top:                                  # for Claude's wrap-up: the best rated designs, in order
        print('Best rated:')
        for r in top:
            print(f"  {r['rank']}. [{r['total']} · {r['id']}] {r['label']}" + ('' if r['svg'] else ' (not drawn)'))
