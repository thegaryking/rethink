"""Offline regression checks for the sketch pipeline (sketch.py): selection, ratings, the choice of which
designs to draw, bounded drawing work and exported SVGs. No model calls."""
import re
import argparse
from html import escape as html_escape
import importlib.util
import json
import os
import sys
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
os.environ['QUEST_BUDGET'] = 'off'      # offline: no usage-limit probe unless a test sets one up
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location('rethink_sketch', HERE / 'sketch.py')
R = importlib.util.module_from_spec(spec)
spec.loader.exec_module(R)
SVG = '<svg xmlns="http://www.w3.org/2000/svg">' + ''.join(
    f'<circle cx="{20+i*15}" cy="120" r="4"/>' for i in range(12)) + '</svg>'
REPLY = 'LABEL: Scalloped collar shirt\nFEATURES: scalloped collar; straight hem; short sleeves\n' + SVG


class DesignPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.d = {'meta': {'title': 'Interview shirts'}, 'brief': 'A shirt for an interview',
                  'home_field': 'Fashion', 'home_audience': 'Teenagers', 'current_design': '',
                  'requirements': [{'id': 'R1', 'text': 'Covered shoulders'}], 'constraints': 'No exposed midriff'}
        R.jsave(self.work / 'dossier.json', self.d)

    def candidates(self, n=30):
        cands = [{'id': f'Q{i:03}', 'question': f'A shirt with distinctive collar number {i}',
                  'label': f'Collar {i} shirt', 'label_source': 'editorial', 'priority': i} for i in range(1, n+1)]
        R.jsave(self.work / 'candidates.json', cands)
        return cands

    def draw_args(self, **kw):
        return argparse.Namespace(out=str(self.work), ids=None, top=30, redo=False,
                                  effort='low', **{'workers': 8, 'deadline': 175, **kw})

    def test_exact_30_and_short_labels_without_ratings_then_cached(self):
        self.d['current_design'] = 'Private existing design with a fishtail hem'
        texts = [f'A neat interview shirt with distinctive collar number {i}' for i in range(40)]
        R.jsave(self.work / 'quests/scope/state.json', {'od_items': texts[:10], 'items': texts[10:]})
        selected = [{'id': f'Q{i:03}', 'label': f'Collar {i} shirt'} for i in range(40, 10, -1)]
        with patch.object(R, 'model_text', return_value=json.dumps({'selected': selected})) as model:
            cands = R.build_candidates(str(self.work), self.d)
            self.assertEqual(len(cands), 31)
            self.assertEqual(cands[-1]['id'], 'ORIG')
            self.assertEqual(cands[0]['id'], 'Q040')
            self.assertTrue(all(c['label'] and 'ratings' not in c and 'prior' not in c for c in cands))
            self.assertIn('No exposed midriff', model.call_args.args[0])
            self.assertNotIn(self.d['current_design'], model.call_args.args[0])
            self.assertNotIn(self.d['current_design'], R.scope_prompt(self.d))
            R.build_candidates(str(self.work), self.d)
            self.assertEqual(model.call_count, 1)

    def test_malformed_selection_never_expands_past_30(self):
        self.candidates(40)
        with patch.object(R, 'model_text', return_value='{"selected": [{"id": "Q999"}]}'):
            cands = R.build_candidates(str(self.work), self.d)
        self.assertEqual(len(cands), 30)
        self.assertEqual(R.jload(self.work / 'selection.json')['method'], 'fallback')

    def test_parallel_workers_cap_and_full_gallery(self):
        self.candidates()
        active = peak = 0
        lock = threading.Lock()
        def reply(*args, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1; peak = max(active, peak)
            time.sleep(.02)
            with lock:
                active -= 1
            return REPLY
        with patch.object(R, 'model_text', side_effect=reply):
            R.cmd_draw(self.draw_args(workers=40))
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, 8)
        self.assertEqual(len(list((self.work / 'drawings').glob('*.svg'))), 30)
        page = (self.work / 'gallery.html').read_text()
        self.assertEqual(page.count('<article'), 30)
        self.assertEqual(page.count('data:image/svg+xml'), 30)
        for i in range(1, 31):
            self.assertIn(f'<h2>Collar {i} shirt</h2>', page)
        self.assertFalse(list((self.work / 'drawings').glob('*.pending')))
        self.assertFalse((self.work / '.drawing.lock').exists())

    def test_shared_deadline_limits_queue_and_preserves_partial_work(self):
        self.candidates()
        def reply(*args, deadline=None, **kwargs):
            remaining = deadline - time.monotonic()
            if remaining <= .04:
                raise R.ModelError('Drawing time budget reached')
            time.sleep(.04)
            return REPLY
        started = time.monotonic()
        with patch.object(R, 'model_text', side_effect=reply):
            R.cmd_draw(self.draw_args(workers=2, deadline=.11))
        self.assertLess(time.monotonic() - started, .7)
        summary = R.jload(self.work / 'drawing_run.json')
        self.assertGreater(summary['drawn'], 0)
        self.assertLess(summary['drawn'], 30)
        self.assertTrue(summary['failed_ids'])
        self.assertIn('Unfinished drawings', (self.work / 'gallery.html').read_text())

    def test_real_cli_timeout_has_no_hidden_retry(self):
        stub = self.work / 'slow-model'
        stub.write_text('#!/usr/bin/env python3\nimport time,sys\nsys.stdin.read()\ntime.sleep(20)\n')
        stub.chmod(0o700)
        started = time.monotonic()
        with patch.object(R.Q, 'CLAUDE_BIN', str(stub)):
            with self.assertRaisesRegex(R.ModelError, 'timed out'):
                R.model_text('test', deadline=time.monotonic()+.15)
        self.assertLess(time.monotonic() - started, 1)

    def test_provider_limit_stops_queued_calls_and_retries(self):
        self.candidates()
        count = 0
        lock = threading.Lock()
        def unavailable(*args, **kwargs):
            nonlocal count
            with lock:
                count += 1
            time.sleep(.01)
            raise R.ProviderUnavailable("You've hit your 5-hour limit")
        with patch.object(R, 'model_text', side_effect=unavailable):
            R.cmd_draw(self.draw_args(workers=4))
        self.assertLessEqual(count, 4)
        summary = R.jload(self.work / 'drawing_run.json')
        self.assertEqual(len(summary['failed_ids']), 30)
        self.assertEqual(summary['drawn'], 0)

    def test_failed_redraw_keeps_good_svg_and_metadata(self):
        c = self.candidates(1)[0]
        (self.work / 'drawings').mkdir()
        with patch.object(R, 'model_text', return_value=REPLY):
            self.assertTrue(R.draw_one(str(self.work), self.d, c, [], time.monotonic()+30)[0])
        before = (self.work / 'drawings/Q001.svg').read_bytes()
        with patch.object(R, 'model_text', side_effect=R.ModelError('provider unavailable')):
            self.assertFalse(R.draw_one(str(self.work), self.d, c, [], time.monotonic()+30)[0])
        self.assertEqual(before, (self.work / 'drawings/Q001.svg').read_bytes())
        art = R.read_art(str(self.work), c)
        self.assertTrue(art['features'])
        self.assertEqual(art['error'], 'provider unavailable')

    def test_lock_rejects_overlap(self):
        with R.drawing_lock(str(self.work)):
            with self.assertRaisesRegex(ValueError, 'already running'):
                with R.drawing_lock(str(self.work)):
                    self.fail('An overlapping drawing batch was allowed')

    def test_svg_active_content_removed(self):
        dirty = SVG.replace('</svg>', '<script>alert(1)</script><image href="https://example.com/a"/>'
                            '<foreignObject><p>hello</p></foreignObject></svg>')
        dirty = dirty.replace('<circle', '<circle onclick="alert(1)" fill="red"')
        svg, _ = R.clean_svg(dirty, 'A <label>')
        self.assertIsNotNone(svg)
        for forbidden in ('onclick', '<script', '<image', 'foreignObject', 'href=', 'fill="red"'):
            self.assertNotIn(forbidden, svg)
        self.assertIn('&lt;label&gt;', svg)


def judge_reply(prompt, **kwargs):
    """A stand-in judge: every criterion asked for gets a score that depends only on the prompt."""
    import hashlib, re
    names = re.findall(r'=== TASK (\w+) ===', prompt)
    score = lambda salt: 1 + int(hashlib.sha256((salt + prompt).encode()).hexdigest(), 16) % 5
    if names:
        return json.dumps({k: {'score': score(k), 'why': f'because {k}'} for k in names})
    return json.dumps({'score': score(''), 'why': 'single'})


class RatedSketchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.d = {'meta': {'title': 'Interview shirts'}, 'brief': 'A shirt for an interview',
                  'home_field': 'Fashion', 'home_audience': 'Teenagers', 'current_design': 'A plain white shirt',
                  'requirements': [{'id': 'R1', 'text': 'Covered shoulders'}], 'constraints': 'No exposed midriff'}
        R.jsave(self.work / 'dossier.json', self.d)
        cands = [{'id': f'Q{i:03}', 'question': f'A shirt with distinctive collar number {i}', 'method': 'RD',
                  'label': f'Collar {i} shirt', 'label_source': 'editorial', 'priority': i} for i in range(1, 31)]
        cands.append({'id': 'ORIG', 'method': 'ORIG', 'question': 'A plain white shirt',
                      'label': 'Current design', 'priority': 31})
        R.jsave(self.work / 'candidates.json', cands)

    def args(self, **kw):
        return argparse.Namespace(**{'out': str(self.work), 'workers': 8, 'deadline': 90, 'effort': 'low',
                                     'redo': False, 'ids': None, 'top': R.DRAW_N, **kw})

    def scores(self, table):
        """ratings.json from {id: (appeal, relevance, surprise, novelty)}."""
        keys = R.F.keys('creative')
        R.jsave(self.work / 'ratings.json', {cid: {k: {'score': v, 'why': '', 'fw': 'creative'}
                                                   for k, v in zip(keys, vals)} for cid, vals in table.items()})

    def test_rate_scores_every_design_without_a_search_on_the_judge_tier(self):
        before = (self.work / 'candidates.json').read_text()
        with patch.object(R, 'model_text', side_effect=judge_reply) as model:
            R.cmd_rate(self.args())
        saved = R.jload(self.work / 'ratings.json')
        self.assertEqual(len(saved), 31)                                     # 30 designs and the author's own
        for rs in saved.values():
            self.assertEqual(sorted(rs), ['appeal', 'novelty', 'relevance', 'surprise'])
            self.assertTrue(all(1 <= r['score'] <= 5 and r['fw'] == 'creative' for r in rs.values()))
        self.assertEqual(model.call_count, 31)                               # all four judges in one call each
        self.assertTrue(all(c.kwargs['tier'] == 'judge' for c in model.call_args_list))
        prompt = model.call_args_list[0].args[0]
        self.assertIn('No search was run', prompt)
        self.assertIn('THE OTHER IDEAS IN THIS SET', prompt)                  # what the judge calibrates against
        mine = next(c for c in R.jload(self.work / 'candidates.json') if c['question'] in prompt.split('THE OTHER IDEAS')[0])
        self.assertNotIn(f"- {mine['label']}: ", prompt)                      # the design itself is not among its peers
        self.assertEqual(len(re.findall(r'\n- (?!\d:)', prompt.split('=== TASK relevance ===')[1].split('=== TASK')[0])), 30)
        self.assertIn('A shirt for an interview', prompt)
        self.assertIn('No exposed midriff', prompt)
        self.assertEqual(before, (self.work / 'candidates.json').read_text())  # scores live in ratings.json only
        with patch.object(R, 'model_text', side_effect=judge_reply) as model:  # nothing is asked twice
            R.cmd_rate(self.args())
        self.assertEqual(model.call_count, 0)

    def test_the_users_request_leads_the_brainstorm_the_selection_and_every_drawing(self):
        d = {**self.d, 'query': 'website design', 'brief': 'The home page of an academic site'}
        scope = R.scope_prompt(d)
        self.assertTrue(scope.startswith('User request: website design. Design brief: The home page'))
        self.assertIn('a design of exactly what was requested, never some other object standing in for it', scope)
        self.assertFalse(R.scope_prompt(self.d).startswith('User request'))        # no query: the brief alone, said once
        R.jsave(self.work / 'dossier.json', d)
        (self.work / 'drawings').mkdir()
        c = R.jload(self.work / 'candidates.json')[0]
        with patch.object(R, 'model_text', return_value=REPLY) as model:
            R.draw_one(str(self.work), d, c, [], time.monotonic() + 30)
        prompt = model.call_args.args[0]
        self.assertTrue(prompt.startswith('User request: website design\n'))
        self.assertIn('as one SVG line drawing of what the user requested (website design)', prompt)
        self.assertIn('the whole page as a wireframe', prompt)
        self.assertIn('do not draw the other object', prompt)
        with patch.object(R, 'model_text', return_value='{}') as model:
            R.jsave(self.work / 'quests/scope/state.json', {'od_items': [], 'items': [c['question'] + ' again']})
            R.build_candidates(str(self.work), d)
        self.assertIn('User request: website design', model.call_args.args[0])
        self.assertIn('is not a design of it', model.call_args.args[0])

    def test_judge_missed_by_the_combined_reply_runs_alone(self):
        def reply(prompt, **kwargs):
            body = json.loads(judge_reply(prompt))
            body.pop('novelty', None)                                        # the combined reply forgets one judge
            return json.dumps(body)
        with patch.object(R, 'model_text', side_effect=reply) as model:
            R.cmd_rate(self.args())
        saved = R.jload(self.work / 'ratings.json')
        self.assertTrue(all(rs['novelty']['score'] for rs in saved.values()))
        self.assertEqual(model.call_count, 62)

    def test_practical_brief_is_scored_on_utility(self):
        R.jsave(self.work / 'dossier.json', {**self.d, 'profile': 'practical'})
        with patch.object(R, 'model_text', side_effect=judge_reply):
            R.cmd_rate(self.args())
        self.assertIn('utility', R.jload(self.work / 'ratings.json')['Q001'])
        self.assertEqual(R.profile({**self.d, 'profile': 'scholarly'}), 'creative')   # never a search-only framework

    def test_draw_set_is_the_best_20_ties_by_criteria_then_selection_order(self):
        table = {f'Q{i:03}': (3, 3, 3, 3) for i in range(1, 31)}             # all tied at 12
        table['Q030'] = (5, 5, 5, 5)                                          # the clear best
        table['Q029'] = (4, 3, 3, 2)                                          # 12, but ahead on appeal
        table['Q028'] = (3, 4, 3, 2)                                          # 12, ahead on relevance only
        table['ORIG'] = (1, 1, 1, 1)
        self.scores(table)
        ids = [c['id'] for c in R.draw_set(str(self.work), self.d)]
        self.assertEqual(ids[:3], ['Q030', 'Q029', 'Q028'])
        self.assertEqual(ids[3:20], [f'Q{i:03}' for i in range(1, 18)])       # the rest of the tie, in selection order
        self.assertEqual(ids[20:], ['ORIG'])                                  # the author's own is always drawn
        self.assertEqual(len(ids), 21)

    def test_unrated_designs_fill_the_draw_set_in_selection_order(self):
        self.scores({'Q025': (5, 5, 5, 5), 'Q026': (4, 4, 4, 4)})
        ids = [c['id'] for c in R.draw_set(str(self.work), self.d)]
        self.assertEqual(ids[:4], ['Q025', 'Q026', 'Q001', 'Q002'])
        self.assertEqual(len(ids), 21)

    def test_only_the_best_20_are_drawn_and_the_rest_are_listed_with_scores(self):
        with patch.object(R, 'model_text', side_effect=judge_reply):
            R.cmd_rate(self.args())
        with patch.object(R, 'model_text', return_value=REPLY) as model:
            R.cmd_draw(self.args(deadline=175))
        self.assertTrue(all(c.kwargs['tier'] == 'draw' for c in model.call_args_list))
        self.assertEqual(len(list((self.work / 'drawings').glob('*.svg'))), 21)
        want = {c['id'] for c in R.draw_set(str(self.work), self.d)}
        self.assertEqual({p.stem for p in (self.work / 'drawings').glob('*.svg')}, want)
        page = (self.work / 'gallery.html').read_text()
        self.assertEqual(page.count('<article'), 21)
        self.assertEqual(page.count('<p class="scores">'), 21)
        self.assertNotIn('not drawn', page)                                   # the other ten are left off the page
        self.assertIn('<summary>Software license</summary>', page)            # the saved file carries the license
        self.assertIn(html_escape((HERE / 'LICENSE.md').read_text().strip()[:200]), page)
        self.assertNotIn('<li><b>Collar', page)
        self.assertNotIn('Unfinished drawings', page)
        self.assertIn('scored on Appeal · Relevance · Surprise · Novelty', page)
        self.assertEqual(R.jload(self.work / 'drawing_run.json')['draw_n'], 20)
        v = R.view(str(self.work), self.d)
        self.assertEqual([r['rank'] for r in v['rows']], list(range(1, 32)))  # best first
        self.assertEqual(sum(r['target'] for r in v['rows']), 21)
        with patch.object(R, 'model_text', return_value=REPLY):               # a design outside the 20, drawn on request
            other = next(r['id'] for r in v['rows'] if not r['target'])
            R.cmd_draw(self.args(ids=other, redo=True, deadline=175))
        self.assertEqual(R.jload(self.work / 'drawing_run.json')['draw_n'], 20)
        self.assertEqual((self.work / 'gallery.html').read_text().count('<article'), 22)
        R.cmd_report(self.args())
        report = (self.work / 'rethink_report.md').read_text()
        self.assertIn('Scored on appeal, relevance, surprise, novelty', report)
        self.assertIn('Rated, not drawn.', report)

    def test_provider_limit_stops_the_rating_queue(self):
        count, lock = 0, threading.Lock()
        def unavailable(*args, **kwargs):
            nonlocal count
            with lock:
                count += 1
            time.sleep(.01)
            raise R.ProviderUnavailable("You've hit your 5-hour limit")
        with patch.object(R, 'model_text', side_effect=unavailable):
            with self.assertRaisesRegex(ValueError, 'Rating stopped'):
                R.cmd_rate(self.args(workers=4))
        self.assertLessEqual(count, 4)

    def test_run_saved_before_ratings_shows_all_its_drawings_and_no_scores(self):
        (self.work / 'drawings').mkdir()
        for i in range(1, 31):
            (self.work / f'drawings/Q{i:03}.svg').write_text(SVG)
        R.write_gallery(str(self.work), self.d)
        page = (self.work / 'gallery.html').read_text()
        self.assertEqual(page.count('<article'), 30)
        self.assertNotIn('<p class="scores">', page)
        self.assertNotIn('Rated, not drawn', page)
        self.assertNotIn('scored on', page)

    def test_scores_from_another_framework_are_ignored(self):
        R.jsave(self.work / 'ratings.json', {'Q001': {k: {'score': 5, 'why': ''} for k in
                                                     ('significance', 'surprise', 'contribution', 'novelty')}})
        self.assertEqual(R.load_ratings(str(self.work), 'creative'), {'Q001': {}})   # unstamped = scholarly
        self.assertIsNone(R.view(str(self.work), self.d)['rows'][0]['total'])

    def test_saved_selection_is_reused_whatever_the_model(self):
        import hashlib
        texts = [f'A neat interview shirt with distinctive collar number {i}' for i in range(40)]
        R.jsave(self.work / 'quests/scope/state.json', {'od_items': texts[:10], 'items': texts[10:]})
        (self.work / 'candidates.json').unlink()
        selected = [{'id': f'Q{i:03}', 'label': f'Collar {i} shirt'} for i in range(1, 31)]
        with patch.object(R, 'model_text', return_value=json.dumps({'selected': selected})) as model:
            R.build_candidates(str(self.work), self.d)
            prompt = model.call_args.args[0]
        saved = R.jload(self.work / 'selection.json')
        # as a run from before model tiers stored it: the fingerprint included the model's name
        saved['fingerprint'] = hashlib.sha256(('claude-opus-5-5' + prompt).encode()).hexdigest()
        R.jsave(self.work / 'selection.json', saved)
        with patch.object(R, 'model_text', side_effect=AssertionError('selection was asked again')):
            R.build_candidates(str(self.work), self.d)

    def test_each_tier_names_its_model_and_fallback_to_the_cli(self):
        stub = self.work / 'echo-model'
        stub.write_text('#!/usr/bin/env python3\nimport json,sys\nsys.stdin.read()\n'
                        'print(json.dumps({"is_error": False, "result": " ".join(sys.argv[1:]),'
                        ' "modelUsage": {"m-answered": {"outputTokens": 3}}}))\n')
        stub.chmod(0o700)
        clean = {k: v for k, v in os.environ.items() if not k.startswith(('RETHINK_', 'QUEST_'))}
        with patch.object(R.Q, 'CLAUDE_BIN', str(stub)), patch.dict(os.environ, clean, clear=True):
            used = {}
            draw = R.model_text('x', tier='draw', meta=used)
            self.assertIn('--model claude-fable-5-2 --fallback-model claude-opus-5-5', draw)
            self.assertEqual(used['model'], 'm-answered')
            judge = R.model_text('x', tier='judge')
            self.assertIn('--model claude-haiku-5-5', judge)
            self.assertNotIn('--fallback-model', judge)                      # no main model named: nothing to fall back to
            self.assertNotIn('--model', R.model_text('x'))                   # main: the CLI's configured default
            with patch.dict(os.environ, {'RETHINK_MODEL': 'claude-sonnet-5-5'}):
                self.assertIn('--model claude-sonnet-5-5', R.model_text('x'))
                self.assertIn('--model claude-haiku-5-5 --fallback-model claude-sonnet-5-5', R.model_text('x', tier='judge'))

    def test_drawing_batch_checks_the_usage_limit_first(self):
        self.addCleanup(R.M._PICKED.clear)
        reading = lambda used, status='allowed': {'status': status, 'used': used, 'window': 'five_hour',
                                                  'windows': {'five_hour': used}, 'resets_at': 1794888000}
        with patch.dict(os.environ, {'QUEST_BUDGET': ''}):
            with patch.object(R.Q, 'usage_now', return_value=reading(1.01, 'rejected')):
                with patch.object(R, 'model_text', side_effect=AssertionError('a drawing was started')):
                    with self.assertRaisesRegex(ValueError, 'usage limit is used up'):
                        R.cmd_draw(self.args(deadline=175))
            self.assertFalse(list((self.work / 'drawings').glob('*.svg')))
            with patch.object(R.Q, 'usage_now', return_value=reading(.7)):          # some usage left: Opus draws
                with patch.object(R, 'model_text', return_value=REPLY):
                    R.cmd_draw(self.args(deadline=175))
            self.assertEqual(R.M.tier(R.Q, 'draw'), ('claude-opus-5-5', None))
            with patch.object(R.Q, 'usage_now', side_effect=AssertionError('probed for one redraw')):
                with patch.object(R, 'model_text', return_value=REPLY):               # a single redraw skips the check
                    R.cmd_draw(self.args(ids='Q001', redo=True, deadline=175))

    def test_model_the_account_lacks_stops_the_queue(self):
        stub = self.work / 'no-model'
        stub.write_text('#!/usr/bin/env python3\nimport json,sys\nsys.stdin.read()\n'
                        'print(json.dumps({"is_error": True, "result": "There\'s an issue with the selected model (x). '
                        'It may not exist or you may not have access to it."}))\nsys.exit(1)\n')
        stub.chmod(0o700)
        with patch.object(R.Q, 'CLAUDE_BIN', str(stub)):
            with self.assertRaises(R.ProviderUnavailable):
                R.model_text('x', tier='draw')

    def test_page_counts_the_designs_this_run_draws(self):
        import sketch_workspace as W
        with patch.object(R, 'model_text', side_effect=judge_reply):
            R.cmd_rate(self.args())
        with patch.object(R, 'model_text', return_value=REPLY):
            R.cmd_draw(self.args(deadline=175))
        R.cmd_report(self.args())
        ws = W.Workspace(str(self.work), R)
        res = ws.results()
        self.assertEqual((res['n'], res['n_target'], res['drawn_target'], res['rated']), (31, 21, 21, 31))
        self.assertEqual(ws.job['status'], 'done')                           # 10 undrawn designs do not make it partial
        st = ws.state()
        self.assertEqual(sorted(st['frameworks']), ['creative', 'practical'])
        self.assertEqual(st['profile'], 'creative')

    def test_own_rating_category_is_judged_counted_and_removable_from_the_page(self):
        import sketch_workspace as W
        with patch.object(R, 'model_text', side_effect=judge_reply):
            R.cmd_rate(self.args())
        ws = W.Workspace(str(self.work), R)
        with patch.object(ws, 'launch') as launch:
            ws.categories({'add': {'name': 'Comfort', 'def': 'how comfortable it is to wear'}})
            launch.assert_called_once_with(['rate', 'draw', 'report'])
            with self.assertRaises(ValueError):
                ws.categories({'add': {'name': 'comfort'}})                    # already there
        with patch.object(R, 'model_text', side_effect=judge_reply) as model:
            R.cmd_rate(self.args())
        self.assertEqual(model.call_count, 31)                               # only the new category is judged
        prompt = model.call_args_list[0].args[0]
        self.assertIn('Judge COMFORT for', prompt)
        self.assertIn('how comfortable it is to wear', prompt)
        self.assertIn('THE OTHER IDEAS IN THIS SET', prompt)
        self.assertNotIn('=== TASK', prompt)
        v = R.view(str(self.work), R.jload(self.work / 'dossier.json'))
        self.assertEqual([j['k'] for j in v['judges']], ['appeal', 'relevance', 'surprise', 'novelty', 'u_comfort'])
        self.assertEqual(v['max'], 25)
        ranked = [r for r in v['rows'] if r['rank'] is not None and r['id'] != 'ORIG']
        self.assertEqual(len(ranked), 30)
        self.assertTrue(all(r['total'] == sum(r['s'].values()) and 'u_comfort' in r['s'] for r in ranked))
        self.assertEqual([r['total'] for r in ranked], sorted((r['total'] for r in ranked), reverse=True))  # a low own score is not set apart
        with patch.object(ws, 'launch') as launch:
            ws.categories({'drop': 'surprise'})
            launch.assert_called_once_with(['draw', 'report'])
            ws.categories({'drop': 'u_comfort'})
        v = R.view(str(self.work), R.jload(self.work / 'dossier.json'))
        self.assertEqual(([j['k'] for j in v['judges']], v['max']), (['appeal', 'relevance', 'novelty'], 15))

    def test_a_category_name_is_escaped_in_the_gallery_and_one_change_runs_at_a_time(self):
        import sketch_workspace as W
        with patch.object(R, 'model_text', side_effect=judge_reply):
            R.cmd_rate(self.args())
        ws = W.Workspace(str(self.work), R)
        with patch.object(ws, 'launch'):
            ws.categories({'add': {'name': '<img src=x onerror=1>', 'def': '<b>bold</b>'}})
        with patch.object(R, 'model_text', side_effect=judge_reply):
            R.cmd_rate(self.args())
        with patch.object(R, 'model_text', return_value=REPLY):
            R.cmd_draw(self.args(deadline=175))
        R.cmd_report(self.args())
        page = (self.work / 'gallery.html').read_text()
        self.assertNotIn('<img src=x', page)
        self.assertNotIn('<b>bold</b>', page)
        self.assertIn('&lt;img src=x onerror=1&gt; ', page)                   # shown as text, in the score line
        ws.job['status'] = 'running'                                         # a pass is going: a second change is refused
        with self.assertRaisesRegex(ValueError, 'still going'):
            ws.categories({'add': {'name': 'Comfort'}})


if __name__ == '__main__':
    unittest.main()
