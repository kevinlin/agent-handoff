from __future__ import annotations

import concurrent.futures
import contextlib
import copy
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests/fixtures/session-view'
SESSION_ENV = 'CLAUDE_CODE_SESSION_ID'
CODEX_SESSION_ENV = 'CODEX_THREAD_ID'
SPEC = importlib.util.spec_from_file_location('session_ui', ROOT / 'scripts/handoff-session-ui.py')
ui = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ui)


class SessionTests(unittest.TestCase):
    def test_cursor_denials_are_reported_and_an_unknown_backend_is_not_read(self):
        job = self.repo / '.handoff/jobs/job-a'
        rejected = {'type': 'tool_call', 'subtype': 'completed', 'call_id': 'c\nf',
                    'tool_call': {'shellToolCall': {'result': {'rejected': {
                        'command': 'curl https://example.com', 'reason': ''}}}}}
        (job / 'log.jsonl').write_text(json.dumps(rejected) + '\n' + json.dumps(rejected) + '\n')
        found = ui.denials(job, 'cursor')
        self.assertEqual('reported', found['state'])
        self.assertEqual(2, len(found['items']))
        self.assertEqual({'tool': 'shellToolCall', 'command': 'curl https://example.com'},
                         found['items'][0])
        self.assertEqual({'state': 'not reported (gemini)', 'items': []}, ui.denials(job, 'gemini'))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name).resolve()
        # Inside Claude Code the variable is set and in CI it is not; the suite
        # must give one answer, so it is removed unless a test sets it. The
        # Codex pair goes too: a sandboxed Codex worker runs this suite.
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in (SESSION_ENV, CODEX_SESSION_ENV, 'CODEX_SESSION_ID'):
            os.environ.pop(name, None)
        # The fixture receipt says `claude_session: none`, so its folder is none.
        receipts = self.repo / '.handoff/sessions/none'
        receipts.mkdir(parents=True)
        self.receipt = receipts / 'receipt-20260910T003000Z.md'
        shutil.copyfile(FIXTURES / self.receipt.name, self.receipt)
        for name, backend, start, finish in (
                ('job-a', 'codex', '2026-09-10T00:05:00Z', '2026-09-10T00:25:00Z'),
                ('job-b', 'claude', '2026-09-10T00:01:00Z', '2026-09-10T00:03:00Z')):
            job = self.repo / '.handoff/jobs' / name
            job.mkdir(parents=True)
            (job / 'meta').write_text(f'backend={backend}\nsubmitted_at={start}\nmodel=fixture\nrole=fast_worker\neffort=high\n')
            (job / 'exit_code').write_text('0')
            os.utime(job / 'exit_code', (ui.timestamp(finish), ui.timestamp(finish)))
            (job / 'log.jsonl').write_text('')
            (job / 'prompt.md').write_text('fixture prompt')
        shutil.copyfile(FIXTURES / 'goal.md', self.repo / '.handoff/goal.md')
        self.session = ui.Session(self.repo, str(self.receipt))
        self.svg = (FIXTURES / 'annotated-timeline.svg').read_text()
        self.map = ui.parse_map(self.svg)

    def diagram(self, svg=None):
        folder = self.receipt.parent / 'diagram'
        folder.mkdir(exist_ok=True)
        path = folder / 'session-timeline-20260910T003000Z.svg'
        path.write_text(self.svg if svg is None else svg)
        return path

    def payload(self):
        with patch.object(ui.transcript, '_is_ignored', return_value=True):
            return self.session.payload('fixture-token')

    def test_piecewise_boundary_gap_and_nonzero_origin(self):
        rects = ui.rectangles(self.map['lanes'][1], self.map)
        self.assertEqual(rects, [dict(left=30, top=25, width=20, height=12.5),
                                 dict(left=60, top=25, width=20, height=12.5)])
        lane = dict(self.map['lanes'][1], t0=ui.timestamp('2026-09-10T00:11:00Z'),
                    t1=ui.timestamp('2026-09-10T00:19:00Z'))
        self.assertEqual(ui.rectangles(lane, self.map), [])
        contiguous = copy.deepcopy(self.map)
        contiguous['axis'][1]['t0'] = contiguous['axis'][0]['t1']
        rects = ui.rectangles(self.map['lanes'][1], contiguous)
        self.assertEqual(len(rects), 2)
        self.assertEqual(rects[0]['width'], 20)
        self.assertEqual(rects[1]['width'], 30)
        lane['t0'], lane['t1'] = self.map['axis'][0]['t1'], self.map['axis'][1]['t0']
        self.assertEqual(ui.rectangles(lane, self.map), [])

    def test_reconciliation_tolerance_and_per_lane_failure(self):
        jobs = self.session.jobs()
        result = ui.reconcile(self.map, jobs)
        self.assertEqual(result['banner'], 'Lane map matches the 2 indexed jobs')
        self.assertEqual(len(result['hotspots']), 5)
        for key in ('t0', 't1'):
            for delta in (-60, 60):
                changed = copy.deepcopy(self.map)
                changed['lanes'][1][key] += delta
                self.assertNotIn('differs', ui.reconcile(changed, jobs)['banner'])
            for delta in (-61, 61):
                changed = copy.deepcopy(self.map)
                changed['lanes'][1][key] += delta
                result = ui.reconcile(changed, jobs)
                self.assertIn('job-a: declared window differs', result['banner'])
                self.assertEqual({r['job'] for r in result['hotspots']}, {None, 'job-b'})

    def test_unknown_missing_running_and_unmeasured_lanes(self):
        changed = copy.deepcopy(self.map)
        changed['lanes'][1]['job'] = 'unknown'
        result = ui.reconcile(changed, self.session.jobs())
        self.assertIn('unknown: unknown lane', result['banner'])
        self.assertIn('job-a: missing lane', result['banner'])
        self.session.receipt['jobs'][0]['running'] = True
        jobs = self.session.jobs()
        self.assertEqual(jobs[0]['state'], 'running')
        self.assertIsNone(jobs[0]['t1'])
        self.assertEqual(jobs[0]['duration'], 'not recorded')
        result = ui.reconcile(self.map, jobs)
        self.assertIn('job-a: unverifiable (job running)', result['banner'])
        self.assertEqual({r['job'] for r in result['hotspots']}, {None, 'job-b'})
        jobs[0]['state'], jobs[0]['t0'] = 'failed', None
        self.assertIn('window not recorded', ui.reconcile(self.map, jobs)['banner'])

    def test_reconciled_window_in_gap_is_named_not_clamped(self):
        lane = dict(self.map['lanes'][1], t0=ui.timestamp('2026-09-10T00:11:00Z'),
                    t1=ui.timestamp('2026-09-10T00:19:00Z'))
        self.map['lanes'][1] = lane
        jobs = self.session.jobs()
        jobs[0].update(t0=lane['t0'], t1=lane['t1'])
        result = ui.reconcile(self.map, jobs)
        self.assertIn('job-a: outside the drawn axis', result['banner'])
        self.assertNotIn('job-a', {rect['job'] for rect in result['hotspots']})

    def test_all_map_validity_rules_drop_whole_map_to_second_rung(self):
        root = ET.fromstring(self.svg)
        axis = json.loads(root.attrib['data-axis'])
        lanes = json.loads(root.attrib['data-lanes'])
        mutations = [
            ('unordered time', 'axis', lambda a: a.reverse()),
            ('overlapping time', 'axis', lambda a: a[1].update(t0='2026-09-10T00:09:00Z')),
            ('unordered x', 'axis', lambda a: a[1].update(x0=0, x1=100)),
            ('overlapping x', 'axis', lambda a: a[1].update(x0=599)),
            ('zero x', 'axis', lambda a: a[0].update(x1=200)),
            ('negative x', 'axis', lambda a: a[0].update(x1=199)),
            ('zero time', 'axis', lambda a: a[0].update(t1=a[0]['t0'])),
            ('reversed time', 'axis', lambda a: a[0].update(t1='2026-09-09T23:00:00Z')),
            ('infinite x', 'axis', lambda a: a[0].update(x0=float('inf'))),
            ('nan x', 'axis', lambda a: a[0].update(x1=float('nan'))),
            ('naive axis', 'axis', lambda a: a[0].update(t0='2026-09-10T00:00:00')),
            ('duplicate job', 'lanes', lambda a: a[2].update(job='job-a')),
            ('overlapping bands', 'lanes', lambda a: a[2].update(y0=199)),
            ('zero band', 'lanes', lambda a: a[2].update(y1=250)),
            ('nonfinite y', 'lanes', lambda a: a[2].update(y1=float('inf'))),
            ('naive lane', 'lanes', lambda a: a[1].update(t1='2026-09-10T00:25:00')),
            ('missing window', 'lanes', lambda a: a[1].pop('t0')),
            ('reversed lane window', 'lanes', lambda a: a[1].update(t1=a[1]['t0'])),
            ('driver start window', 'lanes', lambda a: a[0].update(t0='2026-09-10T00:00:00Z')),
            ('driver end window', 'lanes', lambda a: a[0].update(t1='2026-09-10T00:00:00Z')),
            ('duplicate driver', 'lanes', lambda a: a.append(dict(lane='driver', y0=350, y1=400))),
            ('driver job', 'lanes', lambda a: a[0].update(job='job-c')),
            ('unknown lane kind', 'lanes', lambda a: a[0].update(lane='other')),
        ]
        for name, target, mutate in mutations:
            with self.subTest(name=name):
                current = copy.deepcopy(root)
                value = copy.deepcopy(axis if target == 'axis' else lanes)
                mutate(value)
                current.set('data-' + target, json.dumps(value))
                self.diagram(ET.tostring(current, encoding='unicode'))
                self.assertIsNone(ui.parse_map(ET.tostring(current)))
                payload = self.payload()
                self.assertFalse(payload['overview']['mapped'])
                self.assertEqual(payload['overview']['hotspots'], [])
                self.assertIn('declares no lane map', payload['overview']['banner'])
                self.assertIsNotNone(payload['overview']['image'])
        for box in ('0 0 0 100', '0 0 100 -1', '0 0 inf 100', '0 0 100', 'nan 0 100 100'):
            with self.subTest(box=box):
                root.set('viewBox', box)
                self.assertIsNone(ui.parse_map(ET.tostring(root)))
                self.diagram(ET.tostring(root, encoding='unicode'))
                self.assertFalse(self.payload()['overview']['mapped'])
                self.assertIn('declares no lane map', self.payload()['overview']['banner'])

    def test_svg_parsing_and_all_fallback_rungs(self):
        self.assertIsNotNone(self.map)
        for svg in ('<svg/>', '<svg', '<svg data-axis="oops"/>'):
            self.assertIsNone(ui.parse_map(svg))
        payload = self.payload()
        self.assertIsNone(payload['overview']['image'])
        for expected in (str(self.receipt), 'baoyu-diagram', 'data-axis', 'data-lanes', 'viewBox', 'exit_code', '60 seconds'):
            self.assertIn(expected, payload['prompt'])
        self.diagram('<svg xmlns="http://www.w3.org/2000/svg"/>')
        self.assertFalse(self.payload()['overview']['mapped'])
        self.diagram()
        self.assertTrue(self.payload()['overview']['mapped'])

    def test_job_guard_and_same_named_cwd_never_wins(self):
        for job_id in ('../job-a', '.', '..', '/job-a', 'job-a/x', 'job-a\\x', 'last', 'a', 'unknown'):
            with self.subTest(job_id=job_id), self.assertRaises(ValueError):
                self.session.job_dir(job_id)
        outside = self.repo / 'outside'
        outside.mkdir()
        sibling = outside / 'job-a'
        sibling.mkdir()
        (sibling / 'prompt.md').write_text('WRONG CWD JOB')
        old_cwd = Path.cwd()
        try:
            os.chdir(outside)
            with patch.object(ui.transcript, 'render', wraps=ui.transcript.render) as render, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                body = self.session.render_transcript('job-a')
            argument = render.call_args.args[0]
            self.assertTrue(argument.is_absolute())
            self.assertEqual(argument, self.repo / '.handoff/jobs/job-a')
            self.assertIn(b'fixture prompt', body)
            self.assertNotIn(b'WRONG CWD JOB', body)
        finally:
            os.chdir(old_cwd)
        job = self.repo / '.handoff/jobs/job-a'
        job.rename(job.with_name('original'))
        job.symlink_to(sibling, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.session.render_transcript('job-a')

    def test_cost_renderer_receives_absolute_validated_receipt(self):
        with patch.object(ui.cost, 'main', wraps=ui.cost.main) as render, contextlib.redirect_stdout(io.StringIO()):
            self.assertIn(b'Handoff', self.session.render_cost())
        self.assertEqual(render.call_args.args[0][0], str(self.receipt.resolve()))

    def serve(self):
        server = ui.ThreadingHTTPServer(('127.0.0.1', 0), ui.make_handler(self.session, 'fixture-token'))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def close():
            server.shutdown()
            server.server_close()
            thread.join()
        self.addCleanup(close)
        return server

    def request(self, server, path, host=None):
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port)
        connection.request('GET', path, headers={'Host': host} if host else {})
        response = connection.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        connection.close()
        return result

    def test_actual_route_headers_and_authentication(self):
        self.diagram()
        server = self.serve()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for path, policy in (('/', 'shell'), ('/diagram.svg', 'svg'), ('/transcript/job-a', 'frame'), ('/cost-receipt', 'frame')):
                with self.subTest(path=path):
                    status, headers, _ = self.request(server, path + '?token=fixture-token')
                    self.assertEqual(status, 200)
                    self.assertEqual(headers['Content-Security-Policy'], ui.CSP[policy])
                    self.assertEqual(headers['Cache-Control'], 'no-store')
                    self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                    directives = headers['Content-Security-Policy'].split('; ')
                    if policy == 'svg':
                        self.assertFalse(any(d.startswith('script-src') for d in directives))
                    elif policy == 'frame':
                        self.assertIn("img-src 'self' data:", directives)
                        self.assertIn("frame-ancestors 'self'", directives)
                        self.assertNotEqual(headers.get('X-Frame-Options'), 'DENY')
                    else:
                        self.assertIn("frame-src 'self'", directives)
                        self.assertIn("img-src 'self'", directives)
            for path in ('/', '/diagram.svg', '/transcript/job-a', '/cost-receipt'):
                self.assertEqual(self.request(server, path)[0], 403)
                self.assertEqual(self.request(server, path + '?token=wrong')[0], 403)
                for host in ('evil.example', '127.0.0.1:1', 'localhost:123.evil'):
                    self.assertEqual(self.request(server, path + '?token=fixture-token', host)[0], 403)
            for path in ('/transcript/unknown', '/transcript/%2E%2E', '/transcript/job-a%2Fx'):
                self.assertEqual(self.request(server, path + '?token=fixture-token')[0], 400)

    def _main(self, *extra):
        """Run main() without ever letting it bind a port or open a browser."""
        out, err = io.StringIO(), io.StringIO()
        argv = [str(self.receipt), '--repo', str(self.repo), '--no-open', *extra]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with patch.object(ui, 'ThreadingHTTPServer', side_effect=OSError('bind blocked')):
                with patch.object(ui.transcript, '_is_ignored', return_value=True):
                    code = ui.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_missing_diagram_refuses_to_open_and_hands_over_the_prompt(self):
        # No diagram written: the gate must stop before any server or browser.
        code, out, err = self._main()
        self.assertEqual(code, 3)
        self.assertIn('no timeline diagram', err)
        self.assertIn(str(self.session.diagram_target()), err)
        self.assertIn('--allow-missing-diagram', err)
        # The prompt is handed over whole, carrying the requirements a generated
        # diagram has to satisfy for the lane map to reconcile.
        for requirement in ('data-axis', 'data-lanes', 'light theme', 'minimum font size of 12px',
                            'local timezone', 'sub-timeline', 'within 60 seconds'):
            self.assertIn(requirement, err)
        self.assertNotIn('Handoff session: http', out)
        # Nothing was opened, so nothing was rendered either.
        self.assertEqual([], sorted(self.receipt.parent.glob('cost-receipt-*')))

    def test_allow_missing_diagram_opens_on_the_job_table_rung(self):
        code, out, err = self._main('--allow-missing-diagram')
        # Reaches the bind, which the patch refuses: the gate let it through.
        self.assertEqual(code, 2)
        self.assertIn('bind blocked', err)
        self.assertIn('timeline diagram: none', out)
        self.assertIn('cost receipt: rendered', out)

    def test_cost_receipt_is_rendered_before_the_page_is_served(self):
        self.diagram()
        code, out, err = self._main()
        self.assertEqual(code, 2)
        self.assertIn('bind blocked', err)
        self.assertIn('timeline diagram:', out)
        self.assertIn('cost receipt: rendered', out)
        # On disk before any request, not on first click of the tab.
        written = sorted(p.name for p in self.receipt.parent.glob('cost-receipt-*'))
        self.assertEqual(written, ['cost-receipt-20260910T003000Z.html',
                                   'cost-receipt-20260910T003000Z.md'])
        # Ordering matters: the assets are reported before the URL would be.
        self.assertLess(out.index('cost receipt: rendered'), len(out))

    def test_a_cost_receipt_that_cannot_render_blocks_the_page(self):
        self.diagram()
        with patch.object(ui.Session, 'render_cost', side_effect=OSError('log unreadable')):
            code, out, err = self._main()
        self.assertEqual(code, 2)
        self.assertIn('cannot render the cost receipt', err)
        self.assertIn('log unreadable', err)
        self.assertNotIn('cost receipt: rendered', out)

    def test_favicon_is_a_no_content_route_that_needs_no_token(self):
        self.diagram()
        server = self.serve()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for path in ('/favicon.ico', '/favicon.ico?token=wrong'):
                status, headers, body = self.request(server, path)
                self.assertEqual(status, 204)
                self.assertEqual(body, b'')
                self.assertEqual(headers['Content-Security-Policy'], ui.CSP['shell'])
            # The exemption is this one path and nothing near it.
            for path in ('/favicon.ico/../', '/favicon.icox', '/FAVICON.ICO'):
                self.assertEqual(self.request(server, path)[0], 403)

    def test_every_emitted_subresource_has_token_and_payload_is_safe(self):
        self.diagram()
        (self.repo / '.handoff/goal.md').write_text((FIXTURES / 'goal.md').read_text() + '\n</script><img onerror=bad>')
        payload = self.payload()
        urls = [payload['cost_url'], payload['overview']['image'], *(j['url'] for j in payload['jobs'])]
        self.assertTrue(all('?token=fixture-token' in url for url in urls))
        html = ui.inject(ui.shell_template(), payload)
        self.assertNotIn('</script><img onerror=bad>', html)
        self.assertIn('\\u003c/script>', html)
        # All network sinks in the shell use these authenticated payload fields.
        script = ui.TEMPLATE.read_text()
        sources = [line.strip() for line in script.splitlines() if '.src =' in line]
        self.assertEqual(len(sources), 3)
        self.assertTrue(any('data.cost_url' in line for line in sources))
        self.assertTrue(any('job.url' in line for line in sources))
        self.assertTrue(any('data.overview.image' in line for line in sources))
        for forbidden in ('outerHTML', 'insertAdjacentHTML', 'document.write', '<object', '<embed', 'src="/'):
            self.assertNotIn(forbidden, script)
        # One HTML sink, fed only by the shared renderer. renderMarkdown escapes raw
        # HTML and drops unsafe URL schemes; any other assignment would skip that.
        sinks = [line.strip() for line in script.splitlines() if 'innerHTML' in line]
        self.assertEqual(['node.innerHTML = inline ? HandoffViewer.renderInline(text) : '
                          'HandoffViewer.renderMarkdown(text, {breaks: true});'], sinks)

    HOSTILE_GOAL = (
        '## Goal\nReview. <img src=x onerror=bad>\n\n[x](javascript:alert(1)) and ![a](javascript:x)\n'
        '## Checkpoint Rule\n- stop\n- <img src=x onerror=bad>\n'
        '## Tasks\n| id | task | jobId |\n| --- | --- | --- |\n'
        '| T1 | <img src=x onerror=bad> [x](javascript:alert(1)) ![a](javascript:x) | job-a |\n'
        '| T2 | - | job-b |\n\nstatus: pending | done\n'
        '## Spec Review\nstatus: consensus\nround 1: job-x \u2014 ok\n'
        '## Notes\nlast\n')

    def run_shell(self, payload, hostile=False):
        page = ui.inject(ui.shell_template(), payload)
        return subprocess.run(['node', str(FIXTURES / 'check-shell.cjs')],
                              input=json.dumps({'html': page, 'payload': payload, 'hostile': hostile}),
                              text=True, capture_output=True)

    def test_shipped_shell_behavior_with_real_payloads(self):
        self.session.receipt['fields']['checks'] = '<img onerror=bad>'
        goal = self.repo / '.handoff/goal.md'
        for rung in ('missing', 'unmapped', 'mapped'):
            if rung == 'unmapped':
                self.diagram('<svg/>')
            elif rung == 'mapped':
                self.diagram()
            for matched in (True, False):
                # Hostile text in a section and in a task cell, for a matched goal and for
                # the working-tree disclosure of an unmatched one (a task cell that is not
                # an exact job id, so nothing matches and nothing turns into a button).
                text = self.HOSTILE_GOAL if matched else self.HOSTILE_GOAL.replace('| job-a |', '| old-1 |').replace('| job-b |', '| old-2 |')
                goal.write_text(text)
                with self.subTest(rung=rung, matched=matched):
                    payload = self.payload()
                    self.assertEqual(matched, payload['goal']['matched'])
                    result = self.run_shell(payload, hostile=True)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn('text-only evidence: OK', result.stdout)

    def test_the_shell_shows_a_snapshot_goal_and_the_fixture_goal(self):
        self.session.receipt['fields']['checks'] = '<img onerror=bad>'
        for snapshot in (False, True):
            with self.subTest(snapshot=snapshot):
                if snapshot:
                    self.snapshot().write_text((FIXTURES / 'goal.md').read_text())
                    (self.repo / '.handoff/goal.md').unlink()
                result = self.run_shell(self.payload())
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_the_shell_rejects_a_missing_markdown_block(self):
        # The same page without the blocks the Goal tab needs must fail the check, not pass it.
        payload = self.payload()
        page = ui.inject(ui.shell_template(), payload)
        for block in ui.MARKDOWN_BLOCKS:
            with self.subTest(block=block):
                broken = page.replace(f'<script id="{block}">', '<script id="x" type="text/plain">')
                result = subprocess.run(['node', str(FIXTURES / 'check-shell.cjs')],
                                        input=json.dumps({'html': broken, 'payload': payload}),
                                        text=True, capture_output=True)
                self.assertNotEqual(0, result.returncode)

    def snapshot(self):
        path = self.receipt.parent / 'goal-20260910T003000Z.md'
        return path

    def test_goal_matched_unmatched_and_unparseable(self):
        goal = self.repo / '.handoff/goal.md'
        result = ui.read_goal(goal, {'job-a'})
        self.assertTrue(result['matched'])
        self.assertEqual(result['tasks']['rows'][0][-1], 'job-a')
        self.assertEqual(['Goal', 'Checkpoint Rule', 'Spec Review', 'Delivery', 'Tasks'],
                         [section['heading'] for section in result['sections']])
        result = ui.read_goal(goal, {'old-job'})
        self.assertFalse(result['matched'])
        self.assertIn('Review the fixture run.', result['sections'][0]['text'])
        goal.write_text('## Goal\njob-a mentioned in prose only\n## Tasks\nnot a table with job-a')
        result = ui.read_goal(goal, {'job-a'})
        self.assertFalse(result['matched'])
        self.assertIsNone(result['tasks'])
        self.assertEqual(result['sections'][1], {'heading': 'Tasks', 'text': 'not a table with job-a'})
        template = ui.TEMPLATE.read_text()
        self.assertIn('no goal file matches this receipt', template)
        self.assertIn('Current working-tree goal', template)
        self.assertIn("add($('goal-body'), 'details')", template)

    def test_a_goal_that_names_an_id_only_in_prose_is_unmatched(self):
        (self.repo / '.handoff/goal.md').write_text(
            '## Goal\njob-a\n## Spec Review\nround 1: job-x \u2014 job-a was declined\n## Notes\njob-b\n')
        path, result, source = self.session.goal()
        self.assertFalse(result['matched'])
        self.assertEqual(('working tree', self.repo / '.handoff/goal.md'), (source, path))

    def test_a_matched_snapshot_beats_the_working_tree(self):
        self.snapshot().write_text('## Goal\nfrom the snapshot\n## Tasks\n| id | jobId |\n| --- | --- |\n| T1 | job-b |\n')
        path, result, source = self.session.goal()
        self.assertEqual((self.snapshot(), 'snapshot'), (path, source))
        self.assertTrue(result['matched'])
        self.assertEqual('from the snapshot', result['sections'][0]['text'])
        self.assertEqual('snapshot', self.payload()['goal']['source'])
        self.assertEqual('from the snapshot', self.payload()['goal']['sections'][0]['text'])

    def test_the_goal_falls_back_to_the_working_tree_when_the_snapshot_is_absent_or_unmatched(self):
        path, result, source = self.session.goal()
        self.assertEqual((self.repo / '.handoff/goal.md', 'working tree'), (path, source))
        self.assertTrue(result['matched'])
        self.assertEqual('working tree', self.payload()['goal']['source'])
        # Present, but it names a job this receipt does not index.
        self.snapshot().write_text('## Goal\nan older run\n## Tasks\n| id | jobId |\n| --- | --- |\n| T1 | job-old |\n')
        path, result, source = self.session.goal()
        self.assertEqual((self.repo / '.handoff/goal.md', 'working tree'), (path, source))
        self.assertEqual('Review the fixture run.', result['sections'][0]['text'])

    def test_with_nothing_matching_the_working_tree_is_returned_unmatched(self):
        self.snapshot().write_text('## Tasks\n| id | jobId |\n| --- | --- |\n| T1 | job-old |\n')
        (self.repo / '.handoff/goal.md').write_text('## Tasks\n| id | jobId |\n| --- | --- |\n| T1 | job-newer |\n')
        payload = self.payload()
        self.assertFalse(payload['goal']['matched'])
        self.assertEqual('working tree', payload['goal']['source'])
        self.assertIn('job-newer', payload['goal']['raw'])

    def test_a_symlinked_snapshot_is_not_read_through(self):
        outside = self.repo / 'outside.md'
        outside.write_text('## Tasks\n| id | jobId |\n| --- | --- |\n| T1 | job-b |\n')
        self.snapshot().symlink_to(outside)
        path, _, source = self.session.goal()
        self.assertEqual((self.repo / '.handoff/goal.md', 'working tree'), (path, source))

    def test_the_diagram_prompt_names_the_goal_the_payload_uses(self):
        # An unmatched snapshot beside a matching working-tree goal: both must say the working tree.
        self.snapshot().write_text('## Tasks\n| id | jobId |\n| --- | --- |\n| T1 | job-old |\n')
        payload = self.payload()
        working = self.repo / '.handoff/goal.md'
        self.assertEqual('working tree', payload['goal']['source'])
        self.assertEqual(working, self.session.goal()[0])
        self.assertIn(f'the matching goal at {working}', payload['prompt'])
        self.assertIn(f'the matching goal at {working}', self.session.diagram_prompt())
        self.assertNotIn(str(self.snapshot()), payload['prompt'])
        # A matching snapshot is the one named.
        self.snapshot().write_text((FIXTURES / 'goal.md').read_text())
        self.assertIn(f'the matching goal at {self.snapshot()}', self.payload()['prompt'])
        self.assertIn(f'the matching goal at {self.snapshot()}', self.session.diagram_prompt())

    def test_the_diagram_prompt_names_no_goal_path_when_none_matches(self):
        (self.repo / '.handoff/goal.md').write_text('## Goal\nunrelated\n')
        for prompt in (self.payload()['prompt'], self.session.diagram_prompt()):
            self.assertIn('no goal file matches this receipt, so read none', prompt)
            self.assertNotIn('goal.md', prompt)
        code, out, err = self._main()
        self.assertEqual(3, code)
        self.assertIn('no goal file matches this receipt', err)
        self.assertNotIn('goal.md', err)
        code, out, err = self._main('--allow-missing-diagram')
        self.assertNotIn('goal.md', out)

    def test_the_served_page_carries_each_injected_block_once_and_the_payload(self):
        self.diagram()
        server = self.serve()
        with self.quiet():
            status, headers, body = self.request(server, '/?token=fixture-token')
        self.assertEqual(200, status)
        page = body.decode()
        for block in ui.MARKDOWN_BLOCKS:
            self.assertEqual(1, page.count(f'<script id="{block}">'), block)
        self.assertEqual(1, page.count('<script id="handoff-payload" '))
        self.assertLess(page.index('<script id="vendor-marked">'), page.index('<script id="viewer-markdown">'))
        self.assertLess(page.index('<script id="viewer-markdown">'), page.index("'use strict';"))
        self.assertNotIn(ui.MARKDOWN_MARKER, page)
        # Copied verbatim from the transcript viewer, not rewritten.
        viewer = ui.transcript.DEFAULT_TEMPLATE.read_text()
        for block in ui.MARKDOWN_BLOCKS:
            found = re.search(rf'<script id="{block}"[^>]*>.*?</script>', viewer, re.S).group(0)
            self.assertIn(found, page)
        embedded = re.search(r'<script id="handoff-payload" type="application/json">(.*?)</script>', page, re.S).group(1)
        self.assertEqual(self.payload()['goal'], json.loads(embedded)['goal'])
        self.assertIn('id="tab-goal"', page)
        self.assertLess(page.index('id="tab-overview"'), page.index('id="tab-goal"'))
        self.assertLess(page.index('id="tab-goal"'), page.index('id="tab-transcript"'))
        self.assertIn("img-src 'self'", headers['Content-Security-Policy'])

    def test_a_viewer_missing_a_markdown_block_is_a_400_naming_the_block(self):
        server = self.serve()
        for block in ui.MARKDOWN_BLOCKS:
            with self.subTest(block=block):
                viewer = self.repo / 'viewer.html'
                viewer.write_text(ui.transcript.DEFAULT_TEMPLATE.read_text().replace(f'<script id="{block}">', '<script>'))
                with patch.object(ui.transcript, 'DEFAULT_TEMPLATE', viewer):
                    with self.assertRaises(ValueError) as caught:
                        ui.shell_template()
                    self.assertEqual(f'transcript viewer has no {block} script block', str(caught.exception))
                    with self.quiet():
                        status, _, body = self.request(server, '/?token=fixture-token')
                self.assertEqual(400, status)
                self.assertIn(f'has no {block} script block', body.decode())

    def test_a_shell_without_the_markdown_slot_is_refused(self):
        template = self.repo / 'shell.html'
        template.write_text(ui.TEMPLATE.read_text().replace(ui.MARKDOWN_MARKER, ''))
        with patch.object(ui, 'TEMPLATE', template):
            with self.assertRaises(ValueError) as caught:
                ui.shell_template()
        self.assertEqual('session shell has no markdown slot', str(caught.exception))

    def test_every_receipt_of_a_session_keeps_its_own_goal_after_later_runs(self):
        """Two runs in one session folder, each saved by make-receipt.py with its own
        goal; the working goal.md then moves on to a third run's."""
        repo = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, repo)
        base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=3)
        def stamped(moment):
            return moment.strftime('%Y-%m-%dT%H:%M:%SZ')
        def goal_for(job, text):
            return (f'# Handoff Goal\n\n## Goal\n{text}\n\n## Tasks\n| id | task | jobId |\n'
                    f'| --- | --- | --- |\n| T1 | build | {job} |\n')
        receipts = {}
        for number in (1, 2):
            started = base + timedelta(hours=number - 1)
            ended = started + timedelta(minutes=5)
            job = repo / '.handoff/jobs' / f'job-run{number}'
            job.mkdir(parents=True)
            (job / 'meta').write_text(f'backend=codex\nsubmitted_at={stamped(started + timedelta(minutes=1))}\n'
                                      'model=fixture\nrole=fast_worker\neffort=high\n')
            (job / 'exit_code').write_text('0')
            os.utime(job / 'exit_code', ((started + timedelta(minutes=2)).timestamp(),) * 2)
            (job / 'log.jsonl').write_text('')
            (job / 'prompt.md').write_text('prompt')
            (repo / '.handoff/goal.md').write_text(goal_for(f'job-run{number}', f'goal of run {number}'))
            made = subprocess.run(
                [sys.executable, str(ROOT / 'scripts/make-receipt.py'), '--repo', str(repo),
                 '--phase', 'review', '--claude-session', 'multi-run', '--checks', 'unittest',
                 '--codex-jobs', '1', '--scope', 'project', '--config-source', 'project',
                 '--roles-used', '[]', '--started-at', stamped(started), '--ended-at', stamped(ended)],
                capture_output=True, text=True,
                env={k: v for k, v in os.environ.items()
                     if k not in (SESSION_ENV, CODEX_SESSION_ENV, 'CODEX_SESSION_ID')})
            self.assertEqual(0, made.returncode, made.stderr)
            self.assertIn('goal: ', made.stderr)
            receipts[number] = ended.strftime('%Y%m%dT%H%M%SZ')
        # The run that is now under way has a third goal, and no receipt yet.
        (repo / '.handoff/goal.md').write_text(goal_for('job-run3', 'goal of run 3'))
        folders = list((repo / '.handoff/sessions').iterdir())
        self.assertEqual(1, len(folders), folders)
        for number, run in receipts.items():
            with self.subTest(run=number):
                session = ui.Session(repo, str(folders[0] / f'receipt-{run}.md'))
                with patch.object(ui.transcript, '_is_ignored', return_value=True):
                    payload = session.payload('fixture-token')
                self.assertTrue(payload['goal']['matched'])
                self.assertEqual('snapshot', payload['goal']['source'])
                self.assertEqual(f'goal of run {number}', payload['goal']['sections'][0]['text'])
                self.assertEqual(folders[0] / f'goal-{run}.md', session.goal()[0])
                self.assertIn(f'the matching goal at {folders[0] / f"goal-{run}.md"}', payload['prompt'])

    def test_denials_all_backends_join_missing_start_and_terminal_result(self):
        job = self.session.job_dir('job-a')
        shutil.copyfile(FIXTURES / 'copilot.jsonl', job / 'log.jsonl')
        result = ui.denials(job, 'copilot')
        self.assertEqual(len(result['items']), 2)
        self.assertEqual(result['items'][0]['tool'], 'shell')
        self.assertEqual(result['items'][0]['command'], {'command': 'echo fixture'})
        self.assertEqual(result['items'][1]['command'], 'details unavailable')
        self.assertEqual(result['items'][1]['toolCallId'], 'missing')
        self.assertEqual(ui.denials(job, 'claude')['state'], 'not yet available')
        self.assertEqual(ui.denials(job, 'codex'), {'state': 'not reported (codex)', 'items': []})
        events = [{'type': 'result', 'permission_denials': [{'tool_name': 'wrong'}]},
                  {'type': 'result', 'permission_denials': [{'tool_name': 'Bash', 'tool_input': {'command': 'echo fixture'}}]}]
        (job / 'log.jsonl').write_text('\n'.join(json.dumps(e) for e in events))
        self.assertEqual(ui.denials(job, 'claude')['items'], [{'tool': 'Bash', 'command': {'command': 'echo fixture'}}])
        (job / 'log.jsonl').write_text('{"type":"result","permission_denials":[]}\n')
        self.assertEqual(ui.denials(job, 'claude'), {'state': 'reported', 'items': []})

    def test_antigravity_denials_come_from_the_result_list(self):
        """P0 and P1: both denied tool steps ended DONE with no error, so only the
        result's list, with two actions, can say two."""
        job = self.session.job_dir('job-a')
        shutil.copyfile(FIXTURES / 'antigravity.jsonl', job / 'log.jsonl')
        found = ui.denials(job, 'antigravity')
        self.assertEqual('reported', found['state'])
        self.assertEqual([{'tool': 'WriteToFile', 'action': 'write_file'},
                          {'tool': 'RunCommand', 'action': 'command'}], found['items'])
        # No fall-through in either direction: no other backend's parser counts
        # an antigravity log, and the antigravity branch reads no other log.
        self.assertEqual('not yet available', ui.denials(job, 'claude')['state'])
        for other in ('cursor', 'copilot'):
            self.assertEqual([], ui.denials(job, other)['items'])
        (job / 'log.jsonl').write_text(json.dumps(
            {'type': 'result', 'permission_denials': [{'tool_name': 'Bash'}]}) + '\n')
        self.assertEqual({'state': 'not reported (antigravity)', 'items': []},
                         ui.denials(job, 'antigravity'))

    def test_an_antigravity_log_with_no_result_event_is_not_reported(self):
        job = self.session.job_dir('job-a')
        lines = (FIXTURES / 'antigravity.jsonl').read_text().splitlines()
        self.assertEqual('result', json.loads(lines[-1])['event'])
        (job / 'log.jsonl').write_text('\n'.join(lines[:-1]) + '\n')
        self.assertEqual({'state': 'not reported (antigravity)', 'items': []},
                         ui.denials(job, 'antigravity'))
        (job / 'log.jsonl').write_text('')
        self.assertEqual({'state': 'not reported (antigravity)', 'items': []},
                         ui.denials(job, 'antigravity'))

    def test_an_unexpected_antigravity_shape_is_skipped_not_fatal(self):
        job = self.session.job_dir('job-a')
        log = job / 'log.jsonl'
        junk = ['null', '"text"', '[]', '{"event": "step_update", "step_update": null}']
        # A result with no denied_actions key is a clean run, and so is a result
        # whose payload is not an object or whose list is not a list.
        for result in ({'status': 'SUCCESS'}, None, {'denied_actions': 'WriteToFile'}):
            log.write_text('\n'.join(junk + [json.dumps({'event': 'result', 'result': result})]) + '\n')
            self.assertEqual({'state': 'reported', 'items': []}, ui.denials(job, 'antigravity'))
        log.write_text(json.dumps({'event': 'result', 'result': {
            'denied_actions': [None, 3, {'display_name': 'WriteToFile'}]}}) + '\n')
        self.assertEqual({'state': 'reported', 'items': [
            {'tool': 'WriteToFile', 'action': 'details unavailable'}]}, ui.denials(job, 'antigravity'))

    def test_an_antigravity_job_reports_its_denials_in_the_session_payload(self):
        job = self.repo / '.handoff/jobs/job-c'
        job.mkdir(parents=True)
        (job / 'meta').write_text('backend=antigravity\nsubmitted_at=2026-09-10T00:05:00Z\n'
                                  'model=gemini-3.8-flash-low\nrole=fast_worker\neffort=model\n')
        (job / 'exit_code').write_text('0')
        (job / 'prompt.md').write_text('fixture prompt')
        shutil.copyfile(FIXTURES / 'antigravity.jsonl', job / 'log.jsonl')
        receipt = self.repo / '.handoff/sessions/none/receipt-20260910T010000Z.md'
        receipt.write_text(
            '[Handoff session receipt]\nphase: review\nclaude_session: none\nduration: 30min 00sec\n'
            'codex_jobs: 0\ncodex_job_durations: none\ncc_jobs: 0\ncc_job_durations: none\n'
            'copilot_jobs: 0\ncopilot_job_durations: none\ncursor_jobs: 0\ncursor_job_durations: none\n'
            'antigravity_jobs: 1\nantigravity_job_durations: job-c=5min 00sec\n'
            'checks: fixture checks\nanomalies: none\nscope: project\nconfig_source: project\n'
            'roles_used: none\nreceipt_schema_version: 8\n')
        session = ui.Session(self.repo, str(receipt))
        with patch.object(ui.transcript, '_is_ignored', return_value=True):
            payload = session.payload('fixture-token')
        self.assertEqual(['antigravity'], [row['backend'] for row in payload['jobs']])
        self.assertEqual(
            [{'job': 'job-c', 'state': 'reported', 'items': [
                {'tool': 'WriteToFile', 'action': 'write_file'},
                {'tool': 'RunCommand', 'action': 'command'}]}], payload['denials'])

    def test_a_codex_receipt_names_its_session_in_the_page_facts(self):
        # CDX-13: the page's payload must carry the Codex session, and no other.
        session = ui.Session(self.repo, str(self.codex_receipt()))
        with patch.object(ui.transcript, '_is_ignored', return_value=True):
            payload = session.payload('fixture-token')
        self.assertEqual('thread-1', payload['facts'].get('codex_session'))

    def test_a_receipt_without_a_codex_session_shows_the_same_facts_as_before(self):
        # Compatibility: a stored 4.1.1 receipt must not grow a fact.
        payload = self.payload()
        self.assertNotIn('codex_session', payload['facts'])
        self.assertEqual(
            ['anomalies', 'checks', 'config_source', 'duration', 'phase',
             'receipt_schema_version', 'roles_used', 'scope'],
            sorted(payload['facts']))

    def test_malformed_roles_and_derived_anomalies(self):
        for raw in (None, 'oops', '{}', 'null'):
            self.assertEqual(ui.roles_used(raw), 'not recorded')
        valid = {'role': 'r', 'host': 'codex', 'model': 'm', 'effort': 'high', 'verified': False}
        self.assertEqual(ui.roles_used(json.dumps([valid, {'verified': 'yes'}])), [valid, 'not recorded'])
        self.session.receipt['fields']['roles_used'] = 'oops'
        job = self.session.job_dir('job-a')
        (job / 'exit_code').write_text('9')
        (job / 'stderr.log').write_text('fixture error')
        (job / 'cancelled').touch()
        payload = self.payload()
        self.assertEqual(payload['facts']['roles_used'], 'not recorded')
        self.assertEqual(payload['anomalies'], ['job-a: cancelled', 'job-a: exit code 9', 'job-a: non-empty stderr.log'])
        with patch.object(ui.transcript, '_is_ignored', return_value=False):
            self.assertEqual(len(self.session.payload('token')['warnings']), 2)

    def test_transcript_cache_invalidates_every_input_creation_deletion_and_mtime(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), patch.object(ui.transcript, 'render', wraps=ui.transcript.render) as render:
            self.session.render_transcript('job-a')
            self.session.render_transcript('job-a')
            self.assertEqual(render.call_count, 1)
            job = self.session.job_dir('job-a')
            for name in ui.JOB_INPUTS:
                path = job / name
                if not path.exists():
                    path.write_text('0' if name == 'pid' else '')
                before = render.call_count
                os.utime(path, ns=(time.time_ns(), time.time_ns()))
                self.session.render_transcript('job-a')
                self.assertEqual(render.call_count, before + 1, name)
                self.session.render_transcript('job-a')
                self.assertEqual(render.call_count, before + 1, name)
            (job / 'prompt.md').unlink()
            before = render.call_count
            self.session.render_transcript('job-a')
            self.assertEqual(render.call_count, before + 1)

    def test_cost_cache_invalidates_all_inputs_including_driver_and_usage(self):
        projects = self.repo / 'projects'
        driver = projects / 'project' / 'session.jsonl'
        driver.parent.mkdir(parents=True)
        driver.write_text('')
        # Outputs follow the receipt's own claude_session, so a receipt that
        # says `session` lives in, and writes into, sessions/<date>_session/.
        moved = self.repo / '.handoff/sessions/20260910_session'
        moved.mkdir()
        shutil.move(self.receipt, moved / self.receipt.name)
        self.receipt = moved / self.receipt.name
        self.receipt.write_text(self.receipt.read_text().replace('claude_session: none', 'claude_session: session'))
        self.session = ui.Session(self.repo, str(self.receipt))
        output = ui.session_path(self.repo, 'session', 'cost-receipt-20260910T003000Z.html')
        def render(_argv):
            output.parent.mkdir(exist_ok=True)
            output.write_text('complete page')
            return 0
        with patch.object(ui.cost, 'DEFAULT_PROJECTS', projects), patch.object(ui.cost, 'main', side_effect=render) as renderer:
            self.session.render_cost()
            self.session.render_cost()
            self.assertEqual(renderer.call_count, 1)
            paths = self.session.cost_inputs()
            self.assertIn(driver, paths)
            self.assertIn(self.receipt, paths)
            for path in paths:
                if path == ui.cost.DEFAULT_TEMPLATE:
                    continue
                if not path.is_file():
                    path.write_text('')
                before = renderer.call_count
                os.utime(path, ns=(time.time_ns(), time.time_ns()))
                self.session.render_cost()
                self.assertEqual(renderer.call_count, before + 1, path.name)
            usage = self.session.job_dir('job-a') / 'usage.json'
            usage.unlink()
            before = renderer.call_count
            self.session.render_cost()
            self.assertEqual(renderer.call_count, before + 1)

    def test_template_mtime_and_output_age_invalidate_cache(self):
        template = self.repo / 'template.html'
        template.write_text(ui.transcript.DEFAULT_TEMPLATE.read_text())
        with patch.object(ui.transcript, 'DEFAULT_TEMPLATE', template), patch.object(ui.transcript, 'render', wraps=ui.transcript.render) as render, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.session.render_transcript('job-a')
            template.write_text(template.read_text() + '\n<!-- updated -->')
            self.assertIn(b'<!-- updated -->', self.session.render_transcript('job-a'))
            self.assertEqual(render.call_count, 2)
            output = ui.transcript_path(self.repo, 'job-a')
            os.utime(output, (1, 1))
            self.session.render_transcript('job-a')
            self.assertEqual(render.call_count, 3)
        template.write_text(ui.cost.DEFAULT_TEMPLATE.read_text())
        with patch.object(ui.cost, 'DEFAULT_TEMPLATE', template), patch.object(ui.cost, 'main', wraps=ui.cost.main) as render, contextlib.redirect_stdout(io.StringIO()):
            self.session.render_cost()
            template.write_text(template.read_text() + '\n<!-- updated -->')
            self.assertIn(b'<!-- updated -->', self.session.render_cost())
            self.assertEqual(render.call_count, 2)

    def test_one_lock_per_output_held_through_render_and_read(self):
        output = self.repo / 'cache.html'
        other = self.repo / 'other.html'
        entered = threading.Event()
        release = threading.Event()
        def render():
            output.write_text('half')
            entered.set()
            self.assertTrue(release.wait(5))
            output.write_text('whole')
            return 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(self.session.cached, output, lambda: [], render)
            self.assertTrue(entered.wait(5))
            second = pool.submit(self.session.cached, output, lambda: [], render)
            other_result = pool.submit(self.session.cached, other, lambda: [], lambda: (other.write_text('other') and 0))
            self.assertEqual(other_result.result(5), b'other')
            self.assertFalse(second.done())
            release.set()
            self.assertEqual(first.result(5), b'whole')
            self.assertEqual(second.result(5), b'whole')
        # A read must still own the same lock, not merely follow a locked render.
        original = Path.read_bytes
        def read(path):
            if path == output:
                self.assertFalse(self.session.locks[output].acquire(blocking=False))
            return original(path)
        with patch.object(Path, 'read_bytes', read):
            self.assertEqual(self.session.cached(output, lambda: [], render), b'whole')

    def add_receipt(self, session, stamp):
        """A second receipt of the fixture run, filed under another session."""
        folder = self.repo / '.handoff/sessions' / f'{stamp[:8]}_{session}'
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'receipt-{stamp}.md'
        path.write_text((FIXTURES / 'receipt-20260910T003000Z.md').read_text()
                        .replace('claude_session: none', f'claude_session: {session}'))
        return path

    def quiet(self):
        stack = contextlib.ExitStack()
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        return stack

    def test_the_diagram_is_the_stamped_name_in_the_session_folder(self):
        target = self.repo / '.handoff/sessions/none/diagram/session-timeline-20260910T003000Z.svg'
        self.assertEqual(target, self.session.diagram_target())
        self.assertIsNone(self.session.diagram())
        self.assertIn(f'at {target}.', self.session.diagram_prompt())
        # A folder in its place is not a diagram.
        target.mkdir(parents=True)
        self.assertIsNone(self.session.diagram())
        target.rmdir()
        self.diagram()
        self.assertEqual(target, self.session.diagram())
        self.assertEqual(self.session.diagram_target(), self.session.diagram())

    def test_the_old_diagram_names_and_folder_are_no_longer_read(self):
        stem = self.receipt.stem
        legacy = self.repo / '.handoff/receipts/diagram'
        legacy.mkdir(parents=True)
        current = self.receipt.parent / 'diagram'
        current.mkdir()
        for folder in (legacy, current):
            for name in (f'{stem}_handoff-session-timeline.svg', f'{stem}-handoff-session-timeline.svg',
                         f'{stem}.svg'):
                (folder / name).write_text(self.svg)
        self.assertIsNone(self.session.diagram())

    def test_cost_and_transcript_pages_are_cached_in_the_session_folder(self):
        with self.quiet():
            self.session.render_cost()
            self.session.render_transcript('job-a')
        self.assertEqual(['cost-receipt-20260910T003000Z.html', 'cost-receipt-20260910T003000Z.md',
                          'receipt-20260910T003000Z.md', 'transcript-job-a.html'],
                         sorted(p.name for p in self.receipt.parent.iterdir()))
        for legacy in ('receipts', 'cost-receipts', 'transcripts'):
            self.assertFalse((self.repo / '.handoff' / legacy).exists())

    def test_the_banner_inspects_the_path_that_is_written(self):
        checked = []
        def spy(path):
            checked.append(Path(path))
            return False
        with patch.object(ui.transcript, '_is_ignored', side_effect=spy):
            payload = self.session.payload('fixture-token')
        self.assertEqual(2, len(payload['warnings']))
        with self.quiet():
            self.session.render_transcript('job-a')
            self.session.render_transcript('job-b')
        self.assertEqual([self.receipt.parent / 'transcript-job-a.html',
                          self.receipt.parent / 'transcript-job-b.html'], checked)
        self.assertTrue(all(path.is_file() for path in checked))

    def test_a_job_in_two_sessions_goes_to_the_newer_one_and_the_cost_receipt_stays_with_the_receipt(self):
        older = self.receipt.parent
        newer = self.add_receipt('newer-sid', '20260911T003000Z').parent
        checked = []
        def spy(path):
            checked.append(Path(path))
            return False
        # The session is the one viewing the older receipt, filed under `none`.
        with patch.object(ui.transcript, '_is_ignored', side_effect=spy):
            self.session.payload('fixture-token')
        self.assertEqual([newer / 'transcript-job-a.html', newer / 'transcript-job-b.html'], checked)
        with self.quiet():
            self.session.render_transcript('job-a')
            self.session.render_cost()
        self.assertTrue((newer / 'transcript-job-a.html').is_file())
        self.assertFalse((older / 'transcript-job-a.html').exists())
        self.assertTrue((older / 'cost-receipt-20260910T003000Z.html').is_file())
        self.assertTrue((older / 'cost-receipt-20260910T003000Z.md').is_file())
        self.assertEqual([], sorted(newer.glob('cost-receipt-*')))
        # The standalone renderer writes the same file.
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(io.StringIO()):
            code = ui.transcript.main([str(self.session.job_dir('job-a')), '--repo', str(self.repo), '--no-open'])
        self.assertEqual(0, code)
        self.assertEqual((newer / 'transcript-job-a.html').resolve(), Path(printed.getvalue().strip()).resolve())

    def test_one_render_computes_its_destination_once_and_never_calls_main(self):
        older = self.receipt.parent
        newer = self.repo / '.handoff/sessions/20260911_newer-sid'
        computed = []
        real_path, real_render = ui.transcript_path, ui.transcript.render
        def spy(*args, **kwargs):
            computed.append(real_path(*args, **kwargs))
            return computed[-1]
        def newer_receipt_appears_halfway(job, output, template):
            self.add_receipt('newer-sid', '20260911T003000Z')
            return real_render(job, output, template)
        with patch.object(ui, 'transcript_path', side_effect=spy), \
                patch.object(ui.transcript, 'main') as main, \
                patch.object(ui.transcript, 'render', side_effect=newer_receipt_appears_halfway) as render, \
                self.quiet():
            self.session.render_transcript('job-a')
        main.assert_not_called()
        self.assertEqual(1, len(computed))
        self.assertEqual(computed[0], render.call_args.args[1])
        self.assertTrue((older / 'transcript-job-a.html').is_file())
        self.assertFalse((newer / 'transcript-job-a.html').exists())

    def test_a_symlink_named_input_gives_the_names_the_standalone_renderer_gives(self):
        link = self.repo / 'notes.md'
        link.symlink_to(self.receipt)
        session = ui.Session(self.repo, str(link))
        self.assertEqual(self.receipt.resolve(), session.receipt_path)
        self.assertEqual(self.receipt.parent / 'diagram/session-timeline-20260910T003000Z.svg',
                         session.diagram_target())
        with self.quiet():
            session.render_cost()
        written = sorted(p.name for p in self.receipt.parent.glob('cost-receipt-*'))
        self.assertEqual(['cost-receipt-20260910T003000Z.html', 'cost-receipt-20260910T003000Z.md'], written)
        for page in self.receipt.parent.glob('cost-receipt-*'):
            page.unlink()
        with self.quiet():
            self.assertEqual(0, ui.cost.main([str(link), '--repo', str(self.repo), '--no-open']))
        self.assertEqual(written, sorted(p.name for p in self.receipt.parent.glob('cost-receipt-*')))

    def foreign_receipt(self, session):
        """A fixture receipt outside every session folder, claiming `session`."""
        elsewhere = self.repo / 'elsewhere'
        elsewhere.mkdir(exist_ok=True)
        path = elsewhere / 'receipt-20260910T003000Z.md'
        path.write_text(self.receipt.read_text().replace('claude_session: none', f'claude_session: {session}'))
        return path

    def render_cost_quietly(self, session):
        unavailable = {'state': 'unavailable', 'usage': ui.cost._blank_usage(), 'models': [], 'cost_usd': None}
        # Neither the driver row nor the cache inputs may read the real ~/.claude/projects
        # or ~/.codex/sessions.
        codex_home = self.repo / 'codex-home'
        with patch.object(ui.cost, 'driver_row', return_value=unavailable), \
                patch.object(ui.cost, 'codex_driver_row', return_value=unavailable), \
                patch.object(ui.cost, 'DEFAULT_PROJECTS', self.repo / 'projects'), \
                patch.dict(os.environ, {'CODEX_HOME': str(codex_home)}), self.quiet():
            session.render_cost()

    def test_a_session_with_no_folder_yet_takes_the_receipts_stamp_date_on_the_page_and_in_cost_main(self):
        session = ui.Session(self.repo, str(self.foreign_receipt('fresh-sid')))
        folder = self.repo / '.handoff/sessions/20260910_fresh-sid'
        self.assertEqual(folder / 'diagram/session-timeline-20260910T003000Z.svg', session.diagram_target())
        self.assertIn(f'at {folder}/diagram/', session.diagram_prompt())
        # The real cost.main writes where the page looked, so there is one folder, not two.
        self.render_cost_quietly(session)
        self.assertEqual(['cost-receipt-20260910T003000Z.html', 'cost-receipt-20260910T003000Z.md'],
                         sorted(p.name for p in folder.iterdir()))
        self.assertEqual(['20260910_fresh-sid', 'none'],
                         sorted(p.name for p in (self.repo / '.handoff/sessions').iterdir()))

    def test_a_session_with_a_folder_keeps_it_whatever_date_the_receipt_has(self):
        existing = self.repo / '.handoff/sessions/20260101_fresh-sid'
        existing.mkdir()
        session = ui.Session(self.repo, str(self.foreign_receipt('fresh-sid')))
        self.assertEqual(existing / 'diagram/session-timeline-20260910T003000Z.svg', session.diagram_target())
        self.render_cost_quietly(session)
        self.assertEqual(['cost-receipt-20260910T003000Z.html', 'cost-receipt-20260910T003000Z.md'],
                         sorted(p.name for p in existing.iterdir()))
        self.assertEqual(['20260101_fresh-sid', 'none'],
                         sorted(p.name for p in (self.repo / '.handoff/sessions').iterdir()))

    def test_an_unsafe_session_id_in_the_receipt_stops_the_page_at_startup(self):
        for session in ('../x', 'a/b', '..', '-x'):
            with self.subTest(session=session):
                path = self.receipt.parent / 'receipt-20260912T000000Z.md'
                path.write_text(self.receipt.read_text().replace('claude_session: none', f'claude_session: {session}'))
                with self.assertRaises(ValueError):
                    ui.Session(self.repo, str(path))
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = ui.main([str(path), '--repo', str(self.repo), '--no-open'])
                self.assertEqual(2, code)
                self.assertIn('ERROR: ', err.getvalue())
                self.assertFalse((self.repo / '.handoff/x').exists())

    def test_a_symlinked_sessions_folder_stops_the_page_at_startup(self):
        sessions = self.repo / '.handoff/sessions'
        moved = self.repo / 'moved'
        sessions.rename(moved)
        sessions.symlink_to(moved, target_is_directory=True)
        path = moved / 'none' / self.receipt.name
        with self.assertRaises(ValueError):
            ui.Session(self.repo, str(path))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(2, ui.main([str(path), '--repo', str(self.repo), '--no-open']))
        self.assertIn('ERROR: ', err.getvalue())

    def test_a_symlinked_diagram_folder_or_file_is_refused(self):
        outside = self.repo / 'outside'
        outside.mkdir()
        (outside / 'real.svg').write_text(self.svg)
        folder = self.receipt.parent / 'diagram'
        folder.symlink_to(outside, target_is_directory=True)
        for call in (self.session.diagram, self.session.diagram_target):
            with self.assertRaises(ValueError):
                call()
        folder.unlink()
        folder.mkdir()
        (folder / 'session-timeline-20260910T003000Z.svg').symlink_to(outside / 'real.svg')
        with self.assertRaises(ValueError):
            self.session.diagram()
        code, out, err = self._main()
        self.assertEqual(2, code)
        self.assertIn('ERROR: ', err)

    def test_a_symlink_at_an_output_is_refused_before_anything_renders(self):
        victim = self.repo / 'victim.txt'
        victim.write_text('keep')
        for name in ('cost-receipt-20260910T003000Z.md', 'cost-receipt-20260910T003000Z.html'):
            link = self.receipt.parent / name
            link.symlink_to(victim)
            with patch.object(ui.cost, 'main') as renderer, self.assertRaises(ValueError):
                self.session.render_cost()
            renderer.assert_not_called()
            link.unlink()
        link = self.receipt.parent / 'transcript-job-a.html'
        link.symlink_to(victim)
        with patch.object(ui.transcript, 'render') as renderer, self.assertRaises(ValueError):
            self.session.render_transcript('job-a')
        renderer.assert_not_called()
        self.assertEqual('keep', victim.read_text())

    def test_a_receipt_whose_session_changes_after_startup_is_refused(self):
        self.receipt.write_text(self.receipt.read_text().replace('claude_session: none', 'claude_session: moved-on'))
        with patch.object(ui.cost, 'main') as renderer, self.assertRaises(ValueError) as caught:
            self.session.render_cost()
        self.assertIn('restart the session viewer', str(caught.exception))
        renderer.assert_not_called()

    def test_a_reload_whose_driver_changed_and_whose_id_did_not_is_refused(self):
        # Start from a Claude session called thread-1, then rewrite the receipt
        # as a Codex run of the same thread: the id is unchanged and only the
        # driver moves, so a comparison that looked at the id alone would pass.
        path = self.codex_receipt(session='thread-1', claude_session='thread-1')
        session = ui.Session(self.repo, str(path))
        self.assertEqual(('claude', 'thread-1'), session.session)
        path.write_text(path.read_text().replace(
            'claude_session: thread-1', 'claude_session: none\ncodex_session: thread-1'))
        self.assertEqual(('codex', 'thread-1'), ui.receipt_session(
            ui.cost.load_receipt(path.read_text(encoding='utf-8'), self.repo)['fields']))
        with patch.object(ui.cost, 'main') as renderer, self.assertRaises(ValueError) as caught:
            session.render_cost()
        self.assertIn('restart the session viewer', str(caught.exception))
        renderer.assert_not_called()

    def codex_receipt(self, session='thread-1', *, claude_session='none'):
        """A saved receipt rewritten as a Codex-driven one.

        It lives under `sessions/`, where a real receipt does: `job_owner` reads
        only there, and a transcript's owner comes from a receipt that indexes
        the job.
        """
        folder = self.repo / '.handoff/sessions' / f'20260910_{session}'
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'receipt-20260910T003000Z.md'
        path.write_text(self.receipt.read_text().replace(
            'claude_session: none',
            f'claude_session: {claude_session}' + ('' if claude_session != 'none'
                                                   else f'\ncodex_session: {session}')))
        return path

    def test_a_codex_receipt_puts_the_page_and_the_cost_outputs_in_the_threads_folder(self):
        path = self.codex_receipt()
        session = ui.Session(self.repo, str(path))
        folder = self.repo / '.handoff/sessions/20260910_thread-1'
        self.assertEqual(('codex', 'thread-1'), session.session)
        self.assertEqual(folder / 'diagram/session-timeline-20260910T003000Z.svg',
                         session.diagram_target())
        self.render_cost_quietly(session)
        self.assertEqual(['cost-receipt-20260910T003000Z.html', 'cost-receipt-20260910T003000Z.md'],
                         sorted(p.name for p in folder.glob('cost-receipt-*')))
        # The receipt indexes job-a, so its transcript follows the same pair
        # rather than the bare `none` folder the run started in.
        self.assertEqual(folder / 'transcript-job-a.html',
                         ui.transcript_path(self.repo, 'job-a'))

    def test_a_receipt_naming_two_sessions_stops_the_page_at_startup(self):
        path = self.receipt.parent / 'receipt-20260912T000000Z.md'
        path.write_text(self.receipt.read_text().replace(
            'claude_session: none', 'claude_session: sid-1\ncodex_session: thread-1'))
        # load_receipt() is the one reader that refuses the pair, so both the
        # page and the standalone renderer stop on its error type.
        with self.assertRaises(ui.cost.ReceiptError) as caught:
            ui.Session(self.repo, str(path))
        self.assertIn('two sessions', str(caught.exception))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(2, ui.main([str(path), '--repo', str(self.repo), '--no-open']))
        self.assertIn('ERROR: ', err.getvalue())

    def test_the_cost_inputs_are_the_rollout_the_codex_driver_row_reads(self):
        codex_home = self.repo / 'codex-home'
        rollout = (codex_home / 'sessions/2026/09/10'
                   / 'rollout-2026-09-10T00-00-00-thread-1.jsonl')
        rollout.parent.mkdir(parents=True)
        rollout.write_text('')
        with patch.dict(os.environ, {'CODEX_HOME': str(codex_home)}):
            session = ui.Session(self.repo, str(self.codex_receipt()))
            self.assertIn(rollout, session.cost_inputs())
            # Growth re-renders: the rollout is a watched input, not a one-off read.
            with patch.object(ui.cost, 'main', side_effect=lambda argv: 0) as renderer:
                output = ui.session_path(self.repo, 'thread-1',
                                         'cost-receipt-20260910T003000Z.html')
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text('page')
                session.render_cost()
                self.assertEqual(1, renderer.call_count)
                before = renderer.call_count
                os.utime(rollout, ns=(time.time_ns(), time.time_ns()))
                session.render_cost()
                self.assertEqual(before + 1, renderer.call_count)

    def test_a_rollout_that_turns_from_plain_to_compressed_re_renders(self):
        codex_home = self.repo / 'codex-home'
        plain = (codex_home / 'sessions/2026/09/10'
                 / 'rollout-2026-09-10T00-00-00-thread-1.jsonl')
        plain.parent.mkdir(parents=True)
        plain.write_text('')
        with patch.dict(os.environ, {'CODEX_HOME': str(codex_home)}):
            session = ui.Session(self.repo, str(self.codex_receipt()))
            with patch.object(ui.cost, 'main', side_effect=lambda argv: 0) as renderer:
                output = ui.session_path(self.repo, 'thread-1',
                                         'cost-receipt-20260910T003000Z.html')
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text('page')
                session.render_cost()
                self.assertEqual(1, renderer.call_count)
                # Codex compresses the rollout: the plain copy goes and a .zst appears.
                plain.unlink()
                compressed = plain.with_name(plain.name + '.zst')
                compressed.write_bytes(b'\x28\xb5\x2f\xfd')
                session.render_cost()
                self.assertEqual(2, renderer.call_count)
                self.assertIn(compressed, session.cost_inputs())


if __name__ == '__main__':
    unittest.main()
