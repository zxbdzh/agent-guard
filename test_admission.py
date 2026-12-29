"""双名额的隔离回放；只用临时队列和模拟采样，不启动真实项目。"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir
from datetime import date
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import agent_guard as g
import guard_cli as cli


class Admission(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'guard.db'
        self.t, self.free, self.cpu, self.disk = 0, 18, 45, 60
        self.sender = g.identity(os.getpid())
        self.enterContext(patch('agent_guard.sample', lambda: [self.t, (100-self.cpu)*self.t, 100*self.t, self.free]))
        self.enterContext(patch('agent_guard.disks', lambda: {} if self.disk is None else
                                {'0': [self.t*(100-self.disk), self.t*100]}))

    def ticket(self, name, kind='medium:go'):
        item = g.Ticket(kind, path=self.db, project=[name] if name else None, requester=self.sender)
        item.source = '命令范围'
        return item

    def advance(self, item, until):
        while self.t < until:
            self.t += 5
            if not item.poll():
                return self.t

    def start(self, kind='go'):
        first = self.ticket('A', kind)
        self.assertTrue(first.poll())
        self.assertEqual(self.advance(first, 15), 15)
        return first

    def decide(self, item, active, action='allow'):
        g.pair_request('ask', item.id, active.id, self.sender, self.db)
        self.assertIn('原对话', item.poll())
        g.pair_request(action, item.id, active.id, self.sender, self.db)

    def test_first_only_after_five_minutes_despite_short_cpu_spike(self):
        # 从 15 秒起均值为 58%，中间有恰好 10 秒为 63%，末尾已连续稳定 15 秒。
        first, other = self.ticket('A', 'avd'), self.ticket('B')
        first.started = -245
        with g.transaction(self.db) as state:
            state['held'] = True
        with patch('agent_guard.time.monotonic', lambda: self.t):
            idle = {0: 0, 5: 210, 10: 420}
            for t in range(0, 56, 5):
                self.t = t
                # 由上一窗口起点反算累积空闲时间，模拟同一个 15 秒计数器。
                if t >= 15:
                    idle[t] = idle[t-15] + (555 if t in (30,35) else 630)
                with patch('agent_guard.sample', return_value=[t,idle[t],t*100,16]):
                    self.assertTrue(other.poll() if t else first.poll())
                    if t < 55:
                        self.assertTrue(first.poll())
                    if t == 50:
                        row = g.status(self.db)['tasks'][0]
                        self.assertEqual(row['recovery']['goodSeconds'], 25)
                        self.assertIn('CPU', row['lastBreak'])
            self.assertFalse(first.poll())
            self.assertIn('单独运行', other.poll())
            self.assertEqual(sum(q['state']=='running' for q in g.status(self.db)['tasks']), 1)

    def test_recovery_window_is_not_a_timeout_or_a_second_slot(self):
        def replay(bad=None):
            head = dict(since=0, frontAt=260, running=False, kind='avd')
            for t in range(260, 301, 5):
                if bad == 'gap' and t == 275:
                    continue
                cpu, free, disk = (65 if t in (275,280) else 60), 14, 80
                if t == 275 and isinstance(bad, tuple):
                    cpu, free, disk = bad
                g.recovery_sample(head, t, cpu, free, disk)
            return head

        head = replay()
        self.assertTrue(g.recovery_progress(head, 300)['ready'])
        self.assertIsNone(g.recovery_progress(head, 301))
        head['since'] = 0.1
        self.assertFalse(g.recovery_progress(head, 300)['ready'])
        for bad in ('gap', (70,14,80), (60,13.99,80), (60,14,80.1), (60,14,None), (None,14,80)):
            self.assertFalse(g.recovery_progress(replay(bad), 300)['ready'], bad)
        g.recovery_sample(head, 301, 63, 14, 80)
        g.recovery_sample(head, 306, 60, 14, 80)
        self.assertFalse(g.recovery_progress(head, 306)['ready'])
        # 同一时刻不同申请复用 CPU 点，但新读到的内存不足仍要取消防堵资格。
        head = replay()
        state = dict(held=True, reason='保护中', queue=[head], samples=[[300,0,0,15,{'0':[1,2]}]])
        g.observe(state,[300.1,0,0,13,{'0':[1,2]}])
        self.assertTrue(g.waiting_reason(state, head))

    def test_recovery_uses_elapsed_time_not_number_of_polls(self):
        # 同样 40 秒：过线 11 秒、结尾只稳定 9 秒都不能提前放行。
        for start, end, ready in [(10,21,False), (22,31,False), (20,30,True)]:
            head = dict(since=0)
            for offset in sorted({*range(0,41,4), start, end}):
                g.recovery_sample(head, 260+offset, 61 if start <= offset < end else 59, 14, 80)
            result = g.recovery_progress(head,300)
            self.assertEqual((result['goodSeconds'], result['tailSeconds'], result['ready']),
                             (40-(end-start),40-end,ready))

    def test_wait_split_starts_when_previous_command_leaves(self):
        with patch('agent_guard.time.monotonic', lambda: self.t):
            first = self.start()
            second = self.ticket('B', 'avd')
            self.assertTrue(second.poll())
            self.t = 35
            first.close()
            self.t, self.free = 40, 11
            self.assertTrue(second.poll())
            row = g.status(self.db)['tasks'][0]
            self.assertEqual((row['aheadSeconds'], row['resourceSeconds'], row['waitSeconds']), (20,5,25))
            self.assertIsNone(self.advance(second, 45))
            self.free = 18
            self.assertEqual(self.advance(second, 90), 85)
            row = g.status(self.db)['tasks'][0]
            self.assertEqual((row['aheadSeconds'], row['resourceSeconds']), (20,50))

    def test_ordinary_head_uses_eight_gib_after_normal_sampling(self):
        # 未识别项目的重任务曾把后面的所有检查堵在 14 GiB 线前。
        with patch('agent_guard.time.monotonic', lambda: self.t), patch('guard_argus.latest', return_value=None), \
                patch('guard_panel.avd_status', return_value=None):
            self.free = 9.7
            head, check = self.ticket(None, 'build'), self.ticket('B')
            self.assertTrue(head.poll())
            self.assertTrue(check.poll())
            self.assertIsNone(self.advance(check, 15))
            panel = g.status(self.db, panel=True)
            self.assertEqual([panel['limits'][key] for key in ('memoryLow', 'memoryHigh', 'pairFree')], [8, 8, 18])
            self.assertEqual([not row['waitReason'] for row in panel['tasks']], [True, False])
            self.assertFalse(head.poll())
            head.close()
            self.free = 8
            self.assertFalse(check.poll())

    def test_dense_polling_and_subsecond_dip_below_eight(self):
        head = dict(kind='go', running=False, since=-600, frontAt=-600, project=['A'])
        state = dict(queue=[head])
        for i in range(151):
            t = i / 10
            g.observe(state, [t, 60*t, 100*t, 8, {'0': [50*t, 100*t]}])
            self.assertEqual(bool(g.waiting_reason(state, head)), t < 15)
        g.observe(state, [15.1, 906, 1510, 7.99, {'0': [755, 1510]}])
        self.assertIn('低于 8 GiB', g.waiting_reason(state, head))
        for t in range(20, 51, 5):
            g.observe(state, [t, 60*t, 100*t, 8, {'0': [50*t, 100*t]}])
            self.assertEqual(bool(g.waiting_reason(state, head)), t < 50)

    def test_startups_never_inherit_the_ordinary_recovery_window(self):
        for kind, service in (('avd', False), ('virtualbox', False), ('medium:build', True)):
            with self.subTest(kind=kind), patch('agent_guard.time.monotonic', lambda: self.t), \
                    patch('guard_argus.latest', return_value=None), patch('guard_panel.avd_status', return_value=None):
                self.db = self.db.with_name(kind.replace(':', '-') + '.db')
                self.t, self.free = 0, 9.7
                task = self.ticket('A', 'build')
                startup = g.Ticket(kind, path=self.db, service=service)
                self.assertTrue(task.poll())
                self.assertTrue(startup.poll())
                self.assertEqual(self.advance(task, 15), 15)
                task.close()
                self.assertTrue(startup.poll())  # 同一采样点换队首也必须使用启动保护线。
                self.free = 13.99
                self.assertIsNone(self.advance(startup, 365))
                panel = g.status(self.db, panel=True)
                self.assertEqual(panel['limits']['memoryHigh'], 14)
                self.assertIn('14 GiB', panel['tasks'][0]['waitReason'])
                self.free = 14
                self.assertEqual(self.advance(startup, 405), 400)
                startup.close()

    def test_idle_startup_leaves_one_serial_slot_between_rechecks(self):
        with patch('agent_guard.time.monotonic', lambda: self.t):
            self.free = 12.1
            head, large = self.ticket(None, 'avd'), self.ticket('A', 'build')
            same, small, later = self.ticket('A'), self.ticket('B'), self.ticket('C')
            for job in (same, small, later):
                job.activity = 'test'
            for job in (head, large, same, small, later):
                self.assertTrue(job.poll())
            self.assertIsNone(self.advance(small, 25))
            self.t = 30
            self.assertTrue(later.poll())
            view = g.status(self.db)
            self.assertEqual([i for i, row in enumerate(view['tasks']) if not row['waitReason']], [3])
            self.assertEqual(view['readyTasks'], 1)
            self.assertFalse(small.poll())
            self.assertTrue(g.status(self.db)['tasks'][0]['soloMedium'])
            self.assertFalse(any('pairWith' in q for q in g.status(self.db)['tasks']))
            self.assertTrue(head.poll())
            self.t = 35
            small.close()
            self.assertIsNone(self.advance(later, 60))
            self.assertFalse(large.admitted)
            self.assertEqual(self.advance(later, 65), 65)
            later.close()
            rows = g.status(self.db)['tasks']
            self.assertEqual([row['ref'] for row in rows], [head.id, large.id, same.id])
            self.assertEqual((rows[0]['resourceSeconds'], rows[0]['aheadSeconds']), (60, 5))
            self.free = 14
            self.assertIsNone(self.advance(same, 100))
            self.assertFalse(head.poll())

    def test_startup_backfill_requires_safe_load_and_a_verified_medium(self):
        for kind in ('virtualbox', 'medium:build'):
            head = dict(kind=kind, service=kind.startswith('medium:'), running=False, since=0, frontAt=0)
            small = dict(kind='medium:go', project=['B'], source='命令范围', activity='test', running=False)
            state = dict(queue=[head, small])
            for t in range(0, 31, 5):
                g.observe(state, [t, 60*t, 100*t, 8, {'0': [50*t, 100*t]}])
            self.assertFalse(g.waiting_reason(state, small))
            self.assertTrue(g.waiting_reason(state, small, recent=False))
            with patch.dict(small, activity='command', source='指定包检查'):
                self.assertFalse(g.waiting_reason(state, small))
            for change in (dict(kind='build'), dict(service=True), dict(kind='avd'), dict(source='范围未知'),
                           dict(project=None), dict(activity='package'), dict(activity='rebuild')):
                with patch.dict(small, change):
                    self.assertTrue(g.waiting_reason(state, small), change)
            for cpu, disk, free in ((61, 40, 9), (40, 81, 9), (40, None, 9), (40, 50, 14), (40, 50, 7.99)):
                blocked = dict(queue=[head, small])
                for t in range(0, 31, 5):
                    counters = {} if disk is None else {'0': [(100-disk)*t, 100*t]}
                    g.observe(blocked, [t, (100-cpu)*t, 100*t, free, counters])
                self.assertTrue(g.waiting_reason(blocked, small), (cpu, disk, free))
            g.observe(state, [30.05, 1803, 3005, 14, {'0': [1502, 3005]}])
            self.assertTrue(g.waiting_reason(state, small))
            g.observe(state, [30.1, 1806, 3010, 7.99, {'0': [1505, 3010]}])
            self.assertTrue(g.waiting_reason(state, small))

    def test_cancelled_startup_only_keeps_shared_load_blockers(self):
        for cpu in (45, 70):
            startup = dict(kind='avd', running=False, since=0, frontAt=0)
            ordinary = dict(kind='build', running=False, since=0, frontAt=None)
            state = dict(queue=[startup, ordinary])
            for t in range(0, 16, 5):
                g.observe(state, [t, (100-cpu)*t, 100*t, 9.7, {'0': [60*t, 100*t]}])
            self.assertTrue(g.waiting_reason(state, startup))
            state['queue'].pop(0)
            # 换队首不必等到下一次采样。开机专属的内存保护不挡普通任务，CPU 保护仍然有效。
            self.assertEqual(bool(g.waiting_reason(state, ordinary)), cpu == 70)

    def test_first_task_at_eight_keeps_cpu_disk_and_flex_guards(self):
        for cpu, busy in ((70, 30), (30, 95)):
            head = dict(kind='build', running=False, since=-600, frontAt=-600)
            state = dict(queue=[head])
            for t in range(0, 81, 5):
                g.observe(state, [t, (100-cpu)*t, 100*t, 9.7, {'0': [(100-busy)*t, 100*t]}])
                self.assertTrue(g.waiting_reason(state, head))
        head = dict(kind='build', running=False, since=0, frontAt=0)
        for t in range(260, 301, 5):
            g.recovery_sample(head, t, 62 if t == 285 else 40, 8, 40)
        self.assertTrue(g.recovery_progress(head, 300)['ready'])
        g.recovery_sample(head, 301, 40, 7.99, 40)
        self.assertIsNone(g.recovery_progress(head, 301))

    def test_only_this_pair_gets_two_slots(self):
        a, b, c = self.start(), self.ticket('B'), self.ticket('C')
        self.assertTrue(b.poll())
        self.assertNotIn('pairWith', g.status(self.db)['tasks'][1])
        with self.assertRaisesRegex(ValueError, '尚未达标'):
            self.decide(b, a)
        self.assertIsNone(self.advance(b, 50))
        self.decide(b, a)
        self.assertFalse(b.poll())
        self.assertIn('历史低负载', c.poll())
        with patch('guard_panel.avd_status'), patch('guard_panel.job_usage', return_value={'processes': 1}):
            rows = g.status(self.db, panel=True)['tasks']
        self.assertEqual([r['state'] for r in rows], ['running','running','queued'])
        self.assertEqual(['job' in r for r in rows], [True,True,False])
        self.assertTrue(all('project' not in r and 'ref' not in r and 'requester' not in r for r in rows))
        self.free = 10
        self.assertIsNone(self.advance(c, 65))
        self.assertEqual(sum(r['state']=='running' for r in g.status(self.db)['tasks']), 2)
        a.close()
        self.assertIn('18 GiB', c.poll())
        self.assertIsNone(self.advance(c, 90))
        self.free = 19
        self.assertIsNone(self.advance(c, 145))
        self.assertIsNone(self.advance(c, 155))
        self.decide(c, b)
        self.assertFalse(c.poll())

    def test_one_yield_and_no_repeated_allow(self):
        a, b, c, d = self.start(), self.ticket('B','go'), self.ticket('C'), self.ticket('D')
        self.assertIn('大任务', b.poll())
        self.assertTrue(c.poll())
        self.assertTrue(d.poll())
        self.assertIsNone(self.advance(c, 50))
        self.decide(c, a)
        with self.assertRaises(ValueError):
            g.pair_request('allow', c.id, a.id, self.sender, self.db)
        self.assertFalse(c.poll())
        self.assertEqual([q['ref'] for q in g.status(self.db)['tasks']], [a.id,c.id,b.id,d.id])
        c.close()
        self.assertIn('让过一次', d.poll())
        with self.assertRaises(ValueError):
            self.decide(d, a)
        a.close()
        self.assertFalse(b.poll())

    def test_multi_yield_only_consumed_on_admission_and_never_crosses_a_barrier(self):
        a = self.start()
        b, c, d = self.ticket('B', 'go'), self.ticket('C', 'go'), self.ticket('D')
        for task in (b, c, d):
            self.assertTrue(task.poll())
        self.assertIsNone(self.advance(d, 50))
        with g.transaction(self.db) as s:
            self.assertFalse(any(q.get('yielded') for q in s['queue']))
            for changes in (dict(project=None), dict(kind='avd'), dict(yielded=True),
                            dict(kind='medium:go'), dict(service=True), dict(source=None), dict(source='范围未知')):
                queue = [x.copy() for x in s['queue']]
                queue[2].update(changes)
                # C 自身是合格中量时应选 C；无论哪种情况都不能跳过 C 直接选 D。
                expected = 2 if changes.get('kind') == 'medium:go' else 1
                self.assertIs(g.candidate(queue)[0], queue[expected])
        self.decide(d, a)
        self.free = 17
        self.assertIn('18 GiB', d.poll())
        self.free = 18
        self.assertEqual(self.advance(d, 85), 85)
        with g.transaction(self.db) as s:
            self.assertEqual([q['id'] for q in s['queue'] if q.get('yielded')], [b.id, c.id])
        d.close()
        e = self.ticket('E')
        self.assertIn('已让过', e.poll())
        b.close()
        self.assertIn('已让过', e.poll())

    def test_ambiguous_peer_and_stale_readings_do_not_prompt(self):
        a, b = self.start(), self.ticket('B')
        self.assertIsNone(self.advance(b, 50))
        self.t = 57
        self.assertNotIn('pairWith', g.status(self.db)['tasks'][1])
        with self.assertRaises(ValueError):
            self.decide(b, a)
        with g.transaction(self.db) as s:
            s['queue'][0]['project'] = None
        self.assertIn('运行项归属不明', b.poll())
        self.assertTrue(g.status(self.db)['tasks'][1]['projectKnown'])

    def test_no_answer_denial_or_stale_answer_keeps_one_request(self):
        a, b = self.start(), self.ticket('B')
        self.assertTrue(b.poll())
        for action, sender in [('ask',[5,6]), ('allow', self.sender), ('ask', None)]:
            with self.assertRaises(ValueError):
                g.pair_request(action, b.id, a.id, sender, self.db)
        self.assertIsNone(self.advance(b, 65))
        self.decide(b, a, 'deny')
        self.assertIsNone(self.advance(b, 75))
        a.close()
        self.assertFalse(b.poll())
        with self.assertRaises(ValueError):
            g.pair_request('allow', b.id, a.id, self.sender, self.db)
        self.assertEqual([q['ref'] for q in g.status(self.db)['tasks']], [b.id])

    def test_load_gaps_or_incomplete_disks_restart_stability(self):
        a, b = self.start('medium:go'), self.ticket('B','cargo')
        b.poll()
        self.assertIsNone(self.advance(b, 40))
        self.t = 60
        self.assertTrue(b.poll())
        self.assertIsNone(self.advance(b, 95))
        self.disk = None
        self.assertIsNone(self.advance(b, 100))
        self.disk = 60
        self.assertIsNone(self.advance(b, 140))
        self.free = 17.99
        self.assertTrue(b.poll())
        self.free = 18
        self.assertIsNone(self.advance(b, 170))
        with self.assertRaisesRegex(ValueError, '尚未达标'):
            self.decide(b, a)
        self.assertIsNone(self.advance(b, 175))
        self.decide(b, a)
        self.assertFalse(b.poll())

    def test_high_cpu_or_disk_cannot_fill_second_slot(self):
        for cpu, disk in ((45.1, 60), (45, 60.1)):
            self.t, self.cpu, self.disk = 0, cpu, disk
            a, b = self.start(), self.ticket('B')
            b.poll()
            self.assertIsNone(self.advance(b, 85))
            with self.assertRaisesRegex(ValueError, '尚未达标'):
                self.decide(b, a)
            a.close()
            self.assertFalse(b.poll())
            b.close()

    def review_ticket(self, suggest, *, project='B', verify=lambda: True):
        with chdir(self.db.parent):
            Path('package.json').write_text('{"scripts":{"private-name":"svelte-check --tsconfig tsconfig.json"}}')
            Path('tsconfig.json').write_text('{}')
            evidence = cli.identify(['npm', 'run', 'private-name'])
        self.assertEqual(evidence.category, 'heavy')
        item = self.ticket(project, 'build')
        item.source = evidence.source
        item.review = cli.scope.Review(evidence, verify, suggest)
        return item

    def test_review_completed_before_launch_waits_without_polling(self):
        from unittest.mock import Mock
        ticket = self.review_ticket(lambda *_: None)
        ticket.review.finished = True
        child = Mock()
        child.wait.return_value = 7
        self.assertEqual(cli.guard_usage.measure(child, None, None, ticket), 7)
        child.wait.assert_called_once_with()

    def test_running_custom_check_rechecks_when_blocking_the_front(self):
        from subprocess import TimeoutExpired
        from unittest.mock import Mock
        calls = []
        def suggest(summary, timeout):
            with g.transaction(self.db) as state:
                calls.append((summary['candidates'], len(state['queue'])))
            return {'candidate': 'single-check'}
        a = self.review_ticket(suggest, project='A')
        a.poll()
        self.assertEqual(self.advance(a, 15), 15)
        a.review_running()
        self.assertFalse(calls)
        b = self.ticket('B', 'go')
        self.assertIn('运行项范围未知', b.poll())
        child = Mock()
        def wait(timeout=None):
            if timeout is None:
                return 7
            self.assertFalse(a.review.finished, '识别结束后应停止轮询')
            raise TimeoutExpired('fixture', timeout)
        child.wait.side_effect = wait
        with patch('guard_scope.threading.Thread', side_effect=lambda target, daemon: type('Inline', (), {'start': staticmethod(target)})()):
            self.assertEqual(cli.guard_usage.measure(child, None, None, a), 7)
        self.assertEqual(calls, [(['single-check', 'unknown'], 2)])
        active, queued = g.status(self.db)['tasks']
        self.assertEqual((active['category'], active['activity']), ('medium', 'check'))
        self.assertNotIn('pairWith', queued)
        self.assertTrue(b.poll())

    def test_script_interpreter_options_stay_local(self):
        with chdir(self.db.parent):
            Path('private.py').write_text('from zipfile import ZipFile')
            Path('private.ps1').write_text('Compress-Archive private.zip')
            for command in ('python -B -X utf8 private.py', 'py -Xutf8 -u private.py',
                            'pwsh -NoLogo -NoProfile -NonInteractive -File private.ps1'):
                entry = cli.identify(command.split())
                self.assertEqual((entry.category, entry.activity), ('heavy', 'package'))
                self.assertEqual(entry.hint, (command.split()[0], 'archive', 'zip'))
                self.assertFalse(cli.scope.standalone_keys(entry))
            for command in ('python -B -c private.py', 'python -X utf8 -m private.py',
                            'pwsh -NoProfile -Command private.ps1', 'python -B private.py extra'):
                self.assertFalse(cli.identify(command.split()).hint)

    def test_signal_features_are_fixed_and_do_not_grant_scope(self):
        with chdir(self.db.parent):
            script = Path('private.mjs')
            script.write_text("import {build} from 'esbuild'; await build({entryPoints: ['private.ts']}); "
                              "fs.writeFileSync('private.js', process.argv[1])")
            entry = cli.identify(['node', str(script)])
            self.assertEqual((entry.activity, entry.category, entry.hint), ('build', 'heavy', ('node', 'esbuild', 'bundle')))
            self.assertFalse(g.known_scope(entry._asdict()))
            sent = []
            def suggest(data, timeout):
                sent.append(data)
                return {'candidate':'single-check'}
            with patch('guard_scope.threading.Thread') as thread:
                review = cli.scope.Review(entry, lambda: True, suggest)
                review.start('peer')
                thread.call_args.kwargs['target']()
                self.assertFalse(review.result())
                self.assertEqual(sent[0]['features'], ['writes', 'arguments', 'entryPoints'])
                self.assertNotIn('private', str(sent))
                forged = cli.scope.Review(entry._replace(features=('private-file',)), lambda: True, suggest)
                forged.start('peer')
                self.assertFalse(forged.result())
                thread.assert_called_once()
            script.write_text('const value = process.argv[1]')
            self.assertFalse(cli.identify(['node', str(script)]).hint)

    def test_signal_media_stays_local_and_serial(self):
        script = self.db.parent / 'work.py'
        for body, expected in [('import wave\nwave.open(dest)', 'audio'),
                               ('import soundfile as sf\nsf.write(dest, samples, rate)', 'audio'),
                               ('from PIL import Image\nImage.open(src)', 'image'),
                               ('# import wave\nprint("wave.open()")', 'command')]:
            script.write_text(body)
            result = cli.identify(['python', '-B', str(script), 'input', 'output'])
            self.assertEqual((result.activity, result.category, result.hint), (expected, 'heavy', ()))
            self.assertTrue(result.metered)
            self.assertFalse(g.known_scope(result._asdict()))

    def test_script_signals_are_bounded_and_cannot_authorize_a_release(self):
        with chdir(self.db.parent):
            script = Path('private.mjs')
            for body, expected in [
                    ("execFileSync('powershell.exe',['-Command','Compress-Archive -Path private'])", 'package'),
                    ("execFileSync('go', ['build','private'])", 'build'),
                    ("const server = await vite.createServer({root:'private'})", 'dev')]:
                script.write_text(body)
                argv = ['node', str(script)]
                evidence = cli.identify(argv)
                self.assertEqual(evidence.category, 'heavy')
                self.assertEqual(evidence.activity, expected)
                self.assertNotIn('private', str(evidence.hint))
                self.assertIsNone(cli.scope.standalone_keys(evidence))
                calls = []
                def suggest(data, timeout):
                    calls.append(data)
                    return {'candidate': expected}
                a = self.ticket('A', 'build')
                a.source, a.activity = evidence.source, evidence.activity
                a.review = cli.scope.Review(evidence, lambda: cli.identify(argv) == evidence, suggest)
                with patch('guard_scope.threading.Thread') as t:
                    a.poll()
                    t.call_args.kwargs['target']()
                    self.assertIsNotNone(self.advance(a, self.t + 25))
                    b = self.ticket('B')
                    b.poll()
                    a.review_running()
                    t.assert_called_once()
                self.assertEqual(calls[0]['candidates'], [expected, 'unknown'])
                self.assertNotIn('private', str(calls))
                row, waiting = g.status(self.db)['tasks']
                self.assertEqual((row['activity'], row['category']), (expected, 'heavy'))
                self.assertIn('模型建议', row['scope'])
                self.assertIn('服务启动' if expected == 'dev' else '范围未知', waiting['waitReason'])
                b.close()
                a.close()
            script.write_text('x' * 131073 + body)
            self.assertFalse(cli.identify(argv).hint)
            self.assertFalse(cli.identify(['node', '-e', body]).hint)
            self.assertFalse(cli.identify(['node', '../private.mjs']).hint)

    def test_script_review_does_not_need_a_peer_or_project(self):
        evidence = cli.scope.Scope('heavy', 'package', '脚本用途待核实', 'stamp', ('node', 'archive', 'zip'))
        for result, valid, reason in [({'candidate': 'package'}, True, '建议为打包'),
                                      ({'candidate': 'package'}, False, '已变化'),
                                      ({'candidate': 'single-check'}, True, '未能确定'),
                                      ('disabled', True, '未开启')]:
            with self.subTest(result=result, valid=valid), patch('guard_scope.threading.Thread') as thread:
                item = self.ticket(None, 'build')
                item.source, item.activity = evidence.source, 'command'
                item.review = cli.scope.Review(evidence, lambda: valid, lambda *_: result)
                item.poll()
                status = g.status(self.db)['tasks'][0]
                self.assertEqual(status['displayCategory'], 'unknown')
                self.assertIn('正在识别', status['aiReason'])
                thread.call_args.kwargs['target']()
                if item.admitted:
                    item.review_running()
                else:
                    item.poll()
                row = g.status(self.db)['tasks'][0]
                self.assertIn(reason, row['aiReason'])
                self.assertEqual(row['activity'], 'command')
                self.assertFalse(row['projectKnown'])
                self.assertNotIn('pairWith', row)
                self.assertEqual((row['category'], row['displayCategory']), ('heavy', 'unknown'))
                thread.assert_called_once()
                item.close()

    def test_display_distinguishes_unknown_from_verified_heavy(self):
        self.start()
        other = self.ticket('B', 'build')
        other.source = '范围未知'
        other.poll()
        first, second = g.status(self.db)['tasks']
        self.assertNotIn('displayCategory', first)
        self.assertIn('本地规则', first['aiReason'])
        self.assertEqual(second['displayCategory'], 'unknown')
        self.assertIn('无可安全发送', second['aiReason'])

    def test_suggested_service_cannot_release_a_build_slot(self):
        evidence = cli.scope.Scope('heavy', 'command', '脚本用途待核实', 'v1', ('python', 'go', 'test'))
        item = self.ticket('A', 'build')
        item.source, item.activity = evidence.source, evidence.activity
        item.review = cli.scope.Review(evidence, lambda: True, lambda *_: {'candidate': 'dev'})
        with patch('guard_scope.threading.Thread') as thread:
            item.poll()
            thread.call_args.kwargs['target']()
            self.assertIsNotNone(self.advance(item, self.t + 25))
            item.review_running()
        status = g.status(self.db)
        row, = status['tasks']
        self.assertIn('建议为开发服务', row['aiReason'])
        self.assertEqual((row['state'], row['activity'], row['category']), ('running', 'command', 'heavy'))
        self.assertFalse(status.get('listeners'))
        item.close()

    def test_custom_build_review_does_not_turn_into_a_check_or_take_a_stale_peer(self):
        with chdir(self.db.parent):
            manifest = Path('package.json')
            manifest.write_text('{"scripts":{"custom":"vite build","ship":"electron-builder --win"}}')
            for name, expected in [('custom', 'build'), ('ship', 'package')]:
                a = self.start()
                evidence = cli.identify(['npm', 'run', name])
                self.assertEqual((evidence.category, evidence.activity), ('heavy', expected))
                for answer, stale in [(expected, False), ('single-check', False), (expected, True)]:
                    b = self.ticket('B', 'build')
                    b.source, b.activity = evidence.source, evidence.activity
                    b.review = cli.scope.Review(evidence, lambda: True, lambda *_: {'candidate':answer})
                    with patch('guard_scope.threading.Thread') as t:
                        b.poll()
                        t.call_args.kwargs['target']()
                        if stale:
                            a.close()
                        b.poll()
                    row = g.status(self.db)['tasks'][-1]
                    self.assertEqual(row['category'], 'heavy')
                    self.assertEqual(g.known_scope({'source': row['scope']}), answer == expected and not stale)
                    b.close()
                self.t = 0
                with g.transaction(self.db) as state:
                    state.clear()
                    state.update(queue=[])

    def test_startup_requests_one_useful_hint_and_rechecks_the_front(self):
        for change in ('none', 'head', 'memory', 'evidence'):
            with self.subTest(change=change), patch('agent_guard.time.monotonic', lambda: self.t), \
                    patch('guard_scope.threading.Thread') as thread:
                self.db = self.db.with_name(change + '.db')
                self.t, self.free = 0, 12
                head = self.ticket(None, 'avd')
                self.assertTrue(head.poll())
                calls = []
                def suggest(summary, timeout):
                    with g.transaction(self.db):
                        calls.append(summary)
                    return {'candidate': 'single-check'}
                check = self.review_ticket(suggest, verify=lambda: change != 'evidence')
                later = self.review_ticket(suggest, project='C')
                self.assertIsNone(self.advance(check, 25))
                thread.assert_not_called()
                self.t = 30
                self.assertTrue(check.poll())
                self.assertTrue(later.poll())
                self.assertTrue(check.poll())
                thread.assert_called_once()
                thread.call_args.kwargs['target']()
                self.assertNotIn('private-name', str(calls))
                if change == 'head':
                    head.close()
                if change == 'memory':
                    self.free, self.t = 14, 35
                check.poll()
                row = next(r for r in g.status(self.db)['tasks'] if r['ref'] == check.id)
                self.assertEqual(row['category'], 'medium' if change == 'none' else 'heavy')
                self.assertEqual(bool(row.get('soloMedium')), change == 'none')
                self.assertNotIn('pairWith', row)
                self.assertEqual(len(calls), 1)

    def test_startup_review_never_blocks_a_verified_solo_or_grants_a_pair(self):
        with patch('agent_guard.time.monotonic', lambda: self.t), patch('guard_scope.threading.Thread') as thread:
            self.free = 12
            head = self.ticket(None, 'avd')
            head.poll()
            check = self.review_ticket(lambda *_: {'candidate': 'single-check'})
            test = self.ticket('C')
            test.activity = 'test'
            self.assertIsNone(self.advance(check, 30))
            thread.assert_called_once()
            self.assertFalse(test.poll())
            thread.call_args.kwargs['target']()
            self.assertTrue(check.poll())
            rows = g.status(self.db)['tasks']
            self.assertTrue(rows[0]['soloMedium'])
            self.assertEqual(rows[-1]['category'], 'heavy')
            self.assertFalse(any('pairWith' in row for row in rows))

    def test_model_rechecks_without_queue_lock_cannot_grant_or_leak(self):
        self.free = 15
        a = self.start()
        calls = []
        def suggest(summary, timeout):
            with g.transaction(self.db) as state:
                calls.append((summary, timeout, len(state['queue'])))
            return {'candidate': 'single-check'}
        b = self.review_ticket(suggest)
        with patch('guard_scope.threading.Thread', side_effect=lambda target, daemon: type('Inline', (), {'start': staticmethod(target)})()):
            for _ in range(3):
                self.assertTrue(b.poll())
        self.assertEqual(calls, [(dict(tool='npm', invocation=['svelte-check', '--tsconfig'], targets=1,
                                       candidates=['single-check', 'unknown']), 5, 2)])
        entry = g.status(self.db)['tasks'][1]
        self.assertEqual(entry['category'], 'medium')
        self.assertNotIn('pairWith', entry)
        self.assertIn('18 GiB', entry['waitReason'])
        self.free = 19
        self.assertIsNone(self.advance(b, 55))
        with g.transaction(self.db) as state:
            self.assertNotIn('private-name', json.dumps(state))
            self.assertNotIn('decision', state['queue'][1])
        self.assertEqual(g.status(self.db)['tasks'][1]['pairWith'], a.id)

    def test_model_hard_conflict_and_serial_turn_do_not_wait(self):
        from threading import Event
        started, release = Event(), Event()
        def slow(summary, timeout):
            started.set()
            release.wait(2)
            return {'candidate': 'single-check'}
        a = self.start()
        for project in (None, 'A'):
            b = self.review_ticket(slow, project=project)
            self.assertTrue(b.poll())
            self.assertIsNone(b.review.peer)
            b.close()
        b = self.review_ticket(slow)
        try:
            self.assertTrue(b.poll())
            self.assertTrue(started.wait(1))
            a.close()
            self.assertFalse(b.poll())
            self.assertIsNone(b.review.reply)
            self.assertEqual(g.status(self.db)['tasks'][0]['category'], 'heavy')
        finally:
            release.set()

    def test_forged_late_or_unverified_hint_never_changes_scope(self):
        a = self.start()
        def offline(*_):
            raise OSError('private-text')
        ok = {'candidate': 'single-check'}
        for answer, valid, late in [(dict(ok, project='X'), True, False), (dict(ok, allow=True), True, False),
                                    ('run this command', True, False), (None, True, False),
                                    (ok, False, False), (ok, True, True), (offline, True, False)]:
            b = self.review_ticket(offline if answer is offline else lambda *_: answer, verify=lambda: valid)
            with patch('guard_scope.threading.Thread') as thread:
                self.assertTrue(b.poll())
                if late:
                    b.review.deadline = 0
                thread.call_args.kwargs['target']()
                self.assertTrue(b.poll())
                self.assertTrue(b.poll())
                self.assertEqual(thread.call_count, 1)
            row = g.status(self.db)['tasks'][1]
            self.assertEqual((row['category'], row['scope']), ('heavy', '范围未知'))
            b.close()
        a.close()

    def test_custom_check_normalizes_display_flags_without_sending_config_names(self):
        with chdir(self.db.parent):
            Path('private.json').write_text('{}')
            def identify(body):
                Path('package.json').write_text(json.dumps({'scripts': {'audit-local': body}}))
                return cli.identify(['pnpm', 'run', 'audit-local'])
            for tool in ('tsc', 'vue-tsc'):
                first = identify(f'{tool} -p private.json --noEmit --pretty false')
                other = identify(f'{tool} --noEmit --project private.json')
                self.assertEqual(first.hint, ('pnpm', tool, '--noEmit'))
                self.assertEqual(first.hint, other.hint)
                self.assertNotEqual(first.definition, other.definition)
            for body in ('tsc --project ../private.json --noEmit', 'tsc --noEmit -b --pretty false',
                         'tsc -p private.json --noEmit --watch', 'tsc -p private.json --noEmit false',
                         'tsc --pretty false', 'tsc --noEmit --pretty false && vite build'):
                check = identify(body)
                self.assertEqual((check.category, check.hint), ('heavy', ()), body)
            Path('private.json').write_text('{"references":[]}')
            unproven = identify('tsc --project private.json --noEmit')
            self.assertEqual((unproven.activity, unproven.category, unproven.source, unproven.hint),
                             ('check', 'heavy', '范围未知', ()))

    def test_next_ruff_explicit_files_and_python_flags(self):
        with chdir(self.db.parent):
            Path('src').mkdir()
            Path('src/one.py').write_text('pass')
            Path('pyproject.toml').write_text('[tool.ruff]')
            for exe in (['ruff'], ['python', '-IB', '-m', 'ruff'], ['py', '-uB', '-X', 'utf8', '-m', 'ruff']):
                cmd = [*exe, 'check', 'src/one.py']
                result = cli.identify(cmd)
                self.assertEqual((result.category, result.activity, result.source), ('medium', 'check', '指定文件检查'))
                self.assertTrue(g.known_scope(result._asdict()))
                self.assertEqual(cli.command_label(cmd), 'ruff check' if exe == ['ruff'] else 'python -m ruff')
                for flag in ('--fix', '--fix-only', '--watch', '--output-file=out', '--config=x', '--unsafe-fixes'):
                    bad = cli.identify([*cmd, flag], True)
                    self.assertEqual(bad.category, 'heavy')
                    self.assertFalse(g.known_scope(bad._asdict()))
                for target in ('notfound.py', '.', 'src', '../other.py', '*.py', '@list'):
                    bad = cli.identify([*cmd[:-1], target], True)
                    self.assertEqual((bad.category, bad.activity), ('heavy', 'check'))
                    self.assertFalse(g.known_scope(bad._asdict()))
            missing = cli.identify(['python','-m','ruff','check','src/notfound.py'])
            self.assertIn('不存在', g.recognition_reason(missing._asdict(), True))
            state = {}
            g._record_recognition(state, dict(kind='build', activity='check', source=missing.source,
                                              admittedAt=1700000000, historyCommand='python -m ruff'))
            row = g.unknown_records(state['unknownTasks'])[0]
            self.assertEqual(row['command'], 'python -m ruff')
            self.assertIn('不存在', row['reason'])
            self.assertNotIn('notfound', str(row))
            Path('ruff.toml').write_text('fix = true')
            self.assertEqual(cli.identify(['ruff', 'check', 'src/one.py']).category, 'heavy')
            self.assertEqual(cli.identify(['ruff','check','--isolated','--no-cache','src/one.py']).category, 'medium')
            Path('ruff.toml').write_text('line-length = 90')
            before = cli.identify(['ruff','check','src/one.py'])
            self.assertEqual(before.category, 'medium')
            Path('ruff.toml').write_text('line-length = 80')
            self.assertNotEqual(before.definition, cli.identify(['ruff','check','src/one.py']).definition)

    def test_next_python_combined_flags_preserve_arguments_and_archive_protection(self):
        with chdir(self.db.parent):
            file = Path('release.py')
            file.write_text("import zipfile\nwith zipfile.ZipFile(output, 'w') as archive: pass")
            for flags in (['-IB'], ['-BIu'], ['-I', '-B', '-Xutf8']):
                cmd = ['python', *flags, 'release.py', '--output', 'dir']
                entry = cli.identify(cmd, True)
                self.assertEqual((entry.category, entry.activity), ('heavy', 'package'))
                self.assertEqual(cli.command_label(cmd), 'python <脚本>.py')
                self.assertEqual(cli.plan(cmd, {})[1], cmd)
                self.assertIsNone(cli.project_keys(cmd, entry))
                self.assertFalse(g.known_scope(entry._asdict()))
            for flag in ('-iB', '-cB', '-mB', '-Xfoo', '--'):
                entry = cli.identify(['python', flag, 'release.py', '--output', 'dir'])
                self.assertFalse(entry.hint, flag)
            file.write_text('print("zipfile.ZipFile(output)")')
            self.assertEqual(cli.identify(['python','-IB','release.py','--output','dir']).activity, 'command')

    def test_next_package_chain_uses_heaviest_step_and_rechecks_nested_entry(self):
        with chdir(self.db.parent):
            Path('tests').mkdir()
            Path('tests/one.test.ts').write_text('')
            Path('src.js').write_text('')
            build = Path('build.ts')
            build.write_text("import {build} from 'esbuild'; build({entryPoints:['src.js']})")
            def probe(body, sub='node build.ts', **scripts):
                Path('package.json').write_text(json.dumps({'scripts': {'test':body, 'build':sub, **scripts}}))
                return cli.identify(['npm','test'], True)
            chain = 'npm run build && node --experimental-vm-modules --test --test-force-exit tests/*.test.ts'
            initial = probe(chain)
            self.assertEqual((initial.category, initial.activity, initial.source), ('heavy','build','多步构建与测试'))
            self.assertFalse(g.known_scope(initial._asdict()))
            self.assertFalse(initial.hint)
            build.write_text("import {build} from 'esbuild'; build({entryPoints:['other.js']})")
            self.assertNotEqual(initial.definition, probe(chain).definition)
            self.assertEqual(probe('node --test tests/one.test.ts && vite build').activity, 'build')
            self.assertEqual(probe('vite build && electron-builder --win').activity, 'package')
            small = probe('eslint src.js && prettier --check src.js')
            self.assertEqual((small.category, small.activity), ('medium', 'check'))
            self.assertTrue(g.known_scope(small._asdict()))
            Path('tsconfig.json').write_text('{}')
            self.assertEqual(probe('tsc --noEmit && eslint src.js').category, 'medium')
            self.assertEqual(probe('npm run build && eslint src.js', sub='eslint src.js').category, 'heavy')
            for item in (probe(chain, prebuild='other'), probe(chain, posttest='other'),
                         probe(chain, sub='npm run test'), probe(chain, sub='node ../other.ts'),
                         probe('eslint src.js && node unknown.js'), probe('eslint src.js || prettier --check src.js'),
                         probe('eslint src.js && prettier --write src.js'), probe('eslint src.js && cd other'),
                         probe('eslint src.js && eslint ../other.js'), probe('eslint src.js && eslint $FILES'),
                         probe(' && '.join(['eslint src.js'] * 6))):
                self.assertEqual((item.category, item.source, item.readiness), ('heavy','范围未知',''))
                self.assertFalse(item.hint)

    def test_next_local_media_imports_are_bounded_and_never_executed(self):
        root = self.db.parent
        entry, helper, leaf = (root / name for name in ('entry.py','helper.py','leaf.py'))
        body = 'import wave\nwave.open(dest)\nraise RuntimeError()'
        entry.write_text('from helper import *\nrender()')
        helper.write_text(body)
        cmd = ['python', '-X', 'utf8', '-B', '-u', str(entry)]
        with patch.dict(os.environ, PYTHONSAFEPATH=''):
            first = cli.identify(cmd)
            self.assertEqual((first.category, first.activity, first.hint), ('heavy','audio',()))
            self.assertFalse(g.known_scope(first._asdict()))
            self.assertTrue(first.metered)
            helper.write_text(body + '\n# changed')
            self.assertNotEqual(cli.identify(cmd).definition, first.definition)
            self.assertEqual(cli.identify(['python','-IB',str(entry)]).activity, 'command')
            self.assertEqual(cli.identify(['python','-c',entry.read_text()]).activity, 'command')
            helper.write_text('import leaf\nimport entry')
            leaf.write_text('from PIL import Image\nImage.open(src)')
            self.assertEqual(cli.identify(cmd).activity, 'image')
            leaf.write_text('import deeper')
            (root / 'deeper.py').write_text(body)
            self.assertEqual(cli.identify(cmd).activity, 'command')
            helper.write_text(body)
            (root / 'second.py').hardlink_to(helper)
            self.assertEqual(cli.identify(cmd).activity, 'command')
            entry.write_text('import a,b,c,d,e,f,g,h,i,j')
            with patch('guard_scope._read_script', wraps=cli.scope._read_script) as reads:
                self.assertEqual(cli.identify(cmd).activity, 'command')
                self.assertLessEqual(reads.call_count, 5)

    def test_next_batch_validation_requires_literal_loops_and_local_export(self):
        root = self.db.parent
        driver, helper = root / 'driver.mjs', root / 'verify.mjs'
        body = ("import {checkBundle} from './verify.mjs'\n"
                "for (const cpu of ['x','y']) for(const variant of ['', '-check']) {\n"
                "  const result = await checkBundle(cpu + variant);\n}")
        driver.write_text(body)
        helper.write_text('export async function checkBundle(dir) { if (!await readFile(dir)) throw new Error() }')
        argv = ['node', str(driver)]
        result = cli.identify(argv, True)
        self.assertEqual((result.category, result.activity, result.source), ('heavy','check','多目标验收'))
        self.assertFalse(result.hint or result.readiness or result.wrapped)
        self.assertFalse(g.known_scope(result._asdict()))
        helper.write_text(helper.read_text() + '\n// change')
        self.assertNotEqual(cli.identify(argv).definition, result.definition)
        for invalid in (body.replace('./verify','../verify'), body.replace("['x','y']", 'getTargets()'),
                        body.replace('await checkBundle','await runOther'), body.replace('./verify', './missing')):
            driver.write_text(invalid)
            self.assertNotEqual(cli.identify(argv).source, '多目标验收')
        driver.write_text(body)
        helper.write_text('export function different() { throw new Error() }')
        self.assertNotEqual(cli.identify(argv).source, '多目标验收')

    def test_scoped_tools_only_accept_explicit_local_files(self):
        with chdir(self.db.parent):
            for name in ('one.js', 'two.ts', 'a.test.mjs', 'b.test.mjs', 'node_modules/eslint/bin/eslint.js',
                         'node_modules/prettier/bin/prettier.cjs'):
                Path(name).parent.mkdir(exist_ok=True, parents=True)
                Path(name).write_text('')
            for cmd in ('eslint one.js two.ts', 'prettier --check one.js', 'node node_modules/eslint/bin/eslint.js one.js',
                        'node node_modules/prettier/bin/prettier.cjs --check two.ts'):
                e = cli.identify(cmd.split())
                self.assertEqual((e.category, e.activity), ('medium', 'check'), cmd)
                self.assertTrue(g.known_scope(e._asdict()))
            for cmd in ('eslint --fix one.js', 'eslint --cache one.js', 'eslint .', 'eslint ../one.js',
                        'prettier --write one.js', 'prettier one.js', 'eslint --output-file result one.js',
                        'node fake/eslint.js one.js', 'eslint one.js missing.js'):
                self.assertEqual(cli.identify(cmd.split(), True).category, 'heavy', cmd)
            self.assertEqual(cli.identify('node --experimental-vm-modules --test a.test.mjs'.split()).category, 'medium')
            for cmd in ('node --test --watch a.test.mjs', 'node --test --test-reporter-destination=out a.test.mjs'):
                self.assertEqual(cli.identify(cmd.split(), True).category, 'heavy', cmd)

    def test_scoped_tools_pnpm_only_accepts_same_package_in_local_store(self):
        import stat
        from types import SimpleNamespace
        with chdir(self.db.parent):
            package = Path.cwd() / 'node_modules/eslint'
            store = package.parent / '.pnpm/eslint@9/node_modules/eslint'
            package.mkdir(parents=True)
            (store / 'bin').mkdir(parents=True)
            tool = store / 'bin/eslint.js'
            tool.write_text('first')
            (store / 'linked.js').hardlink_to(tool)
            Path('source.js').write_text('')
            argv = ['node', './node_modules/eslint/bin/eslint.js', 'source.js']
            original = Path.lstat
            def lstat(p):
                if p == package:
                    return SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return original(p)
            with patch.object(Path, 'lstat', lstat), patch('os.readlink', return_value=str(store)) as link:
                initial = cli.identify(argv)
                self.assertEqual(initial.category, 'medium')
                tool.write_text('second')
                self.assertNotEqual(cli.identify(argv).definition, initial.definition)
                for target in (store.parent / 'other', Path.cwd().parent / 'eslint'):
                    link.return_value = str(target)
                    self.assertEqual(cli.identify(argv).category, 'heavy')

    def test_scoped_tools_package_targets_and_hooks(self):
        with chdir(self.db.parent):
            for f in ('a.mjs','b.mjs'):
                Path(f).write_text('')
            config = Path('tsconfig.json')
            config.write_text('{"compilerOptions":{"noEmit":true}}')
            manifest = Path('package.json')
            def probe(body, name='test', extra=None):
                manifest.write_text(json.dumps({'scripts': {name: body, **(extra or {})}}))
                return cli.identify(['bun', 'run', name], True)
            self.assertEqual(probe('prettier --check a.mjs', 'lint').activity, 'check')
            self.assertEqual(probe('tsc -p tsconfig.json', 'typecheck').category, 'medium')
            config.write_text('{"compilerOptions":{"noEmit":true,"incremental":true}}')
            self.assertEqual(probe('tsc -p tsconfig.json', 'typecheck').category, 'heavy')
            self.assertEqual(probe('node --test a.mjs').category, 'medium')
            many = probe('node --test a.mjs b.mjs')
            self.assertEqual((many.activity, many.category), ('test', 'heavy'))
            self.assertTrue(g.known_scope(many._asdict()))
            npm = cli.identify(['npm', 'test'])
            self.assertEqual((npm.activity, npm.category, npm.source), ('test', 'heavy', many.source))
            for body in ('node --test *.mjs', 'node --test ../a.mjs', 'node --test a.mjs && node other.js',
                         'node --test a.mjs --watch', 'eslint --fix a.mjs'):
                self.assertFalse(g.known_scope(probe(body)._asdict()), body)
            self.assertFalse(g.known_scope(probe('node --test a.mjs', extra={'posttest':'other'})._asdict()))
            with patch.dict(os.environ, NODE_OPTIONS='--require other'):
                self.assertFalse(g.known_scope(probe('node --test a.mjs')._asdict()))

    def test_scoped_tools_git_commit_never_pairs_or_executes_hooks(self):
        import subprocess
        with chdir(self.db.parent):
            git = cli.resolve('git')
            subprocess.run([git, 'init', '-q'], check=True)
            hooks = Path('custom-hooks')
            hooks.mkdir()
            subprocess.run([git, 'config', 'core.hooksPath', 'custom-hooks'], check=True)
            cmd = ['git', 'commit', '-m', 'private']
            clean = cli.identify(cmd, True)
            self.assertEqual((clean.category, clean.activity), ('heavy', 'git-commit'))
            self.assertTrue(g.known_scope(clean._asdict()))
            self.assertEqual(cli.command_label(cmd), 'git commit')
            (hooks / 'pre-commit').write_text('#!/bin/sh\ntouch should-not-run')
            guarded = cli.identify(cmd, True)
            self.assertFalse(g.known_scope(guarded._asdict()))
            self.assertNotEqual(guarded, clean)
            self.assertFalse(Path('should-not-run').exists())
            self.assertIn('Git', g.conflict(dict(kind='build', activity='git-commit'), dict(kind='medium:go')))
            self.assertEqual(cli.identify(['git', 'status', '--short']).category, 'medium')
            self.assertEqual(cli.identify(['git', 'diff', '--output=file']).category, 'heavy')

    def test_single_config_checks_need_evidence_not_a_script_label(self):
        command = ['npm.cmd', 'run', 'check']
        with chdir(self.db.parent), patch('guard_cli.subprocess.Popen') as spawn:
            config = Path('tsconfig.json')
            config.write_text('{"include":["src/**/*.ts"]}')
            file = Path('package.json')
            scripts = {'check': 'svelte-check --tsconfig ./tsconfig.json'}
            def save():
                file.write_text(json.dumps(dict(name='local', scripts=scripts)))
            save()
            first = cli.identify(command)
            self.assertEqual((first.category, first.activity), ('medium', 'check'))
            # 临时目录上级可能已有用户自己的 package.json，不能让测试依赖宿主项目布局。
            with patch('guard_scope.nested_package', return_value=False):
                self.assertTrue(cli.project_keys(command, first))
            with patch('guard_scope.nested_package', return_value=True):
                self.assertIsNone(cli.project_keys(command, first))
            self.assertEqual(cli.identify(['svelte-check','--tsconfig','tsconfig.json']).category, 'medium')
            config.write_text('{"references":[{"path":"../shared"}]}')
            self.assertEqual(cli.identify(command).category, 'heavy')
            config.write_text('{}')
            self.assertNotEqual(cli.identify(command).definition, first.definition)
            for key, body in [('precheck','npm run build'), ('postcheck','tsc -b'),
                              ('check','tsc --noEmit && exit'), ('check','svelte-check --tsconfig ../tsconfig.json'),
                              ('check','tsc --noEmit -b')]:
                scripts[key] = body
                save()
                self.assertEqual(cli.identify(command, True).category, 'heavy')
                scripts.pop(key)
            spawn.assert_not_called()

    def test_shorthands_need_the_same_proof_and_scoped_native_checks_stay_known(self):
        with chdir(self.db.parent):
            Path('tsconfig.json').write_text('{}')
            Path('package.json').write_text(json.dumps({'scripts': {
                'test': 'npm run build', 'typecheck': 'tsc --noEmit', 'lint': 'run-all'}}))
            for command in ('npm test', 'pnpm lint', 'yarn test', 'npm run-script test', 'npm TEST', 'pnpm LINT'):
                evidence = cli.identify(command.split(), True)
                self.assertEqual((evidence.category, evidence.source), ('heavy', '范围未知'), command)
            for command in ('pnpm typecheck', 'npm run-script typecheck'):
                self.assertEqual(cli.identify(command.split()).source, '单项目类型检查')
            Path('pnpm-workspace.yaml').touch()
            self.assertEqual(cli.identify(['pnpm', 'typecheck'], True).source, '范围未知')
            for command in ('go vet ./pkg', 'cargo check -p core'):
                evidence = cli.identify(command.split())
                self.assertEqual(evidence.category, 'medium')
                self.assertNotEqual(evidence.source, '范围未知')

    def test_explicit_git_target_common_worktree_and_same_origin(self):
        import subprocess
        root = self.db.parent
        project, copy, worktree = (root / name for name in ('src', 'copy', 'linked'))
        def git(*args):
            subprocess.run([cli.resolve('git'), '-c', 'core.hooksPath=' + str(root / 'no-hooks'),
                            *args], cwd=root, check=True, timeout=10)
        for path, remote in ((project, 'https://example.invalid/team/demo.git'),
                             (copy, 'git@example.invalid:team/demo.git')):
            git('init', '-q', str(path))
            git('-C', str(path), 'remote', 'add', 'origin', remote)
        git('-C', str(project), '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
            'commit', '--allow-empty', '--no-gpg-sign', '-qm', 'fixture')
        git('-C', str(project), 'worktree', 'add', '-q', '--detach', str(worktree))
        target = project / 'Tests.csproj'
        target.write_text('<Project/>')
        with chdir(root):
            test = ['dotnet', 'test', str(target), '--filter', 'Name=One']
            keys = cli.project_keys(test)
            self.assertTrue(keys)
            self.assertIsNone(cli.project_keys(test + ['--results-directory', 'shared']))
        nested = project / 'nested'
        nested.mkdir()
        with chdir(nested):
            labels = []
            self.assertEqual(cli.project_keys(['python', 'hidden.py'], label=labels.append), keys)
            self.assertEqual(labels, ['src'])
            labels.clear()
            self.assertEqual(cli.project_keys(['wsl', '--exec', 'bash', 'hidden.sh'], label=labels.append), keys)
            self.assertEqual(labels, [])
        with chdir(worktree):
            self.assertEqual(cli.project_keys(['go', 'test', '.']), keys)
        with chdir(copy):
            other = cli.project_keys(['go', 'test', '.'])
            self.assertNotEqual(keys[0], other[0])
            self.assertTrue(set(keys).intersection(other))
            self.assertIsNone(cli.project_keys(['node', '--test', '../src/smoke.test.js']))

    def test_metered_wrapper_recovers_target_not_scratch_directory(self):
        root = self.db.parent
        repo = root / 'repo'
        (repo / '.git').mkdir(parents=True)
        for name in ('one.test.mjs', 'test_one.py'):
            (repo / name).write_text('')
        cases = [('python', 'run.py', 'import pytest\nraise SystemExit(pytest.main(["test_one.py"]))'),
                 ('node', 'run.cjs', 'const {execFileSync} = require("node:child_process");\n'
                  'execFileSync(process.execPath, ["--test", "one.test.mjs"]);')]
        with chdir(repo), patch('guard_cli.repository_keys', return_value=['real']):
            for tool, name, body in cases:
                script = root / name
                argv = [tool, str(script)]
                script.write_text(body)
                entry = cli.identify(argv)
                self.assertEqual((entry.activity, entry.category), ('test', 'medium'))
                self.assertEqual(cli.project_keys(argv, entry), ['real'])
                self.assertFalse(entry.hint)
                for changed in (body + '\nother()', body.replace('one.', '../one.'),
                                body.replace('one.', 'missing.'), body.replace('one.', '*/one.')):
                    script.write_text(changed)
                    self.assertEqual(cli.identify(argv).category, 'heavy', changed)
                script.write_text(body)
                self.assertEqual(cli.identify([*argv, '--watch']).category, 'heavy')
                with patch.dict(os.environ, NODE_OPTIONS='--require unknown', PYTEST_ADDOPTS='--collect-only'):
                    self.assertEqual(cli.identify(argv).category, 'heavy')

    def test_metered_isolated_pytest_needs_project_inputs_and_private_output(self):
        repo = self.db.parent / 'repo'
        (repo / '.git').mkdir(parents=True)
        (repo / 'test_one.py').write_text('')
        (repo / 'pyproject.toml').write_text('[tool.pytest.ini_options]')
        script = self.db.parent / 'wrapper.py'
        argv = ['python', str(script)]
        body = ("from pathlib import Path\nimport os\nimport sys\nimport pytest\n"
                "scratch = Path(__file__).resolve().parent\nroot = Path(" + repr(str(repo)) + ")\n"
                "os.chdir(scratch)\nargs = sys.argv[1:] or [str(root / 'test_one.py') + '::test_one']\n"
                "raise SystemExit(pytest.main(['-c', str(root / 'pyproject.toml'), '--basetemp', "
                "str(scratch / f'run-{os.getpid()}'), '-q', *args]))")
        with chdir(repo), patch('guard_cli.repository_keys', return_value=['real']):
            script.write_text(body)
            first = cli.identify(argv)
            self.assertEqual((first.category, first.activity, first.source), ('heavy','test','指定文件测试'))
            self.assertEqual(cli.project_keys(argv, first), ['real'])
            (repo / 'pyproject.toml').write_text('')
            self.assertNotEqual(first.definition, cli.identify(argv).definition)
            self.assertFalse(cli.identify([*argv, 'other.py']).wrapped)
            for changed in (body.replace('test_one.py', '../other.py'), body.replace('scratch /', 'root /'),
                            body.replace('run-{os.getpid()}', 'shared'), body.replace('os.chdir(scratch)', 'other()'),
                            body.replace('sys.argv[1:]', 'extra()'), body.replace('pyproject.toml', '../other.toml')):
                script.write_text(changed)
                result = cli.identify(argv)
                self.assertFalse(result.wrapped)
                self.assertFalse(g.known_scope(result._asdict()))

    def test_metered_opaque_script_history_is_versioned_and_never_authorizes_parallelism(self):
        script = self.db.parent / 'work.py'
        argv = [sys.executable, str(script)]
        seen = []
        def capture(ticket, parent):
            seen.append(ticket)
            raise InterruptedError
        with (patch('guard_cli.caller', return_value=self.sender), patch('guard_cli.inherited_slot', return_value=False),
              patch('guard_cli.project_keys', return_value=None), patch('guard_cli.workspace', return_value=(Path.cwd().stat(),None)),
              patch('guard_cli.wait_for_turn', side_effect=capture), patch.object(g.Ticket, 'close')):
            for body in ('run_task()', 'run_task()', 'other_task()'):
                script.write_text(body)
                with self.assertRaises(InterruptedError):
                    cli.run(argv)
        a, b, c = seen
        self.assertTrue(a.profile)
        self.assertEqual(a.profile, b.profile)
        self.assertNotEqual(a.profile, c.profile)
        self.assertNotIn('work.py', a.profile)
        self.assertIsNone(a.project)
        self.assertFalse(g.known_scope(vars(a)))
        self.adaptive_samples()
        self.free = 11
        heavy = self.ticket(None, 'build')
        heavy.source, heavy.profile = a.source, a.profile
        for _ in range(5):
            cli.guard_usage.record(self.db.with_suffix('.usage.db'), a.profile, 4096, 12, True, int(g.time.time()), 4)
        self.assertTrue(heavy.poll())
        self.assertIsNone(self.advance(heavy, 35))
        row = g.status(self.db)['tasks'][0]
        self.assertEqual(row['soloBudget']['requiredGiB'], 12)
        self.assertFalse(row['projectKnown'])
        self.free = 18
        self.assertEqual(self.advance(heavy, 40), 40)
        self.assertIsNone(self.advance(self.ticket('B'), 90))
        self.assertNotIn('pairWith', g.status(self.db)['tasks'][1])

    def test_external_tsconfig_uses_owning_repo_and_rechecks_both_files(self):
        import subprocess
        root = self.db.parent
        repo, temp = root / 'project', root / 'scratch'
        subprocess.run([cli.resolve('git'), 'init', '-q', str(repo)], check=True, timeout=10)
        temp.mkdir()
        src = repo / 'src'
        src.mkdir()
        (src / 'one.ts').write_text('export {}')
        (repo / 'types').mkdir()
        base, config = repo / 'tsconfig.json', temp / 'tsconfig.check.json'
        base.write_text(json.dumps({'compilerOptions': {'incremental': True, 'paths': {'@/*': ['./src/*']}}}))
        options = {'noEmit': True, 'incremental': False, 'types': ['node'],
                   'paths': {'@/*': [src.as_posix() + '/*']}, 'typeRoots': [str(repo / 'types')]}
        data = {'extends': base.as_posix(), 'compilerOptions': options,
                'include': [str(src / 'one.ts'), src.as_posix() + '/**/*.d.ts']}
        config.write_text(json.dumps(data))
        with chdir(repo):
            keys = cli.project_keys(['tsc', '--noEmit'])
            self.assertTrue(keys)
            for cmd in (['node_modules/.bin/tsc.cmd', '--noEmit', '--project', config.as_posix()],
                        ['tsc', '-p', str(config), '--noEmit']):
                first = cli.identify(cmd, True)
                self.assertEqual((first.category, first.activity), ('medium', 'check'))
                self.assertEqual(cli.project_keys(cmd, first), keys)
            active = self.start()
            check = self.ticket('B', 'medium:build')
            check.activity, check.source = first.activity, first.source
            check.project = cli.project_keys(cmd, first)
            self.assertIsNone(self.advance(check, 55))
            row = g.status(self.db)['tasks'][1]
            self.assertEqual(row['pairWith'], active.id)
            self.assertIn('未确认', row['waitReason'])
            self.assertFalse(check.admitted)
            active.close()
            self.assertFalse(check.poll())
            same = self.ticket('C')
            same.project = keys
            self.assertIn('同一项目', same.poll())
            # 即使修改后仍属同仓，排队前采集的两份配置也不能继续沿用。
            base.write_text('{}')
            second = cli.identify(cmd, True)
            self.assertNotEqual(first.definition, second.definition)
            config.write_text(json.dumps({**data, 'include': [str(src / 'one.ts')]}))
            self.assertNotEqual(second.definition, cli.identify(cmd, True).definition)
            self.assertIsNone(cli.project_keys(cmd))  # 无核验证据时不能忽略仓库外的路径。

    def test_external_tsconfig_rejects_writes_ambiguous_inputs_and_cross_repo_paths(self):
        root = self.db.parent
        repo, other = root / 'app', root / 'sibling'
        for p in (repo, other, repo / 'nested'):
            (p / '.git').mkdir(parents=True)
            (p / 'index.ts').write_text('export {}')
        config, base = root / 'tsconfig.temp.json', repo / 'tsconfig.json'
        base.write_text('{}')
        data = {'extends': str(base), 'files': [str(repo / 'index.ts')]}
        cmd = ['tsc', '--noEmit', '-p', str(config)]
        def check(argv):
            return cli.project_keys(argv, cli.identify(argv, True))
        with chdir(repo), patch('guard_cli.repository_keys', return_value=['app']):
            config.write_text(json.dumps(data))
            self.assertEqual(check(cmd), ['app'])
            for args in (['--incremental'], ['--watch'], ['--noEmit', 'false'], ['-b'], ['--outDir', 'out'],
                         ['--generateTrace', 'trace'], ['--project', str(base)], ['--build']):
                self.assertIsNone(check(cmd + args), args)
            self.assertIsNone(check(['vue-tsc', *cmd[1:]]))
            self.assertIsNone(check(['node', *cmd[1:]]))
            self.assertIsNone(check([str(other / 'tsc.cmd'), *cmd[1:]]))
            with patch.dict(os.environ, GIT_WORK_TREE=str(repo)):
                self.assertIsNone(check(cmd))
            for patch_data in ({'extends': str(other / 'tsconfig.json')}, {'references': [{'path': str(other)}]},
                               {'include': [other.as_posix() + '/**/*.ts']}, {'include': ['src/**/*.ts']},
                               {'files': [str(repo / 'nested' / 'index.ts')]}, {'files': [str(other / 'index.ts')]},
                               {'files': []}, {'include': [False]}, {'extends': [str(base)]},
                               {'include': [str(repo / 'src' / '..' / 'index.ts')]}):
                config.write_text(json.dumps({**data, **patch_data}))
                self.assertIsNone(check(cmd), patch_data)
            for options in ({'incremental': True}, {'composite': True}, {'outDir': 'out'}, {'noEmit': False},
                            {'tsBuildInfoFile': 'cache'}, {'generateCpuProfile': 'profile'}, {'baseUrl': str(other)},
                            {'paths': {'@/*': [other.as_posix() + '/*']}}, {'typeRoots': [str(other)]},
                            {'types': ['../other']}, {'plugins': [{'name': str(other)}]}):
                config.write_text(json.dumps({**data, 'compilerOptions': options}))
                self.assertIsNone(check(cmd), options)
            config.write_text(json.dumps(data))
            for inherited in ({'compilerOptions': {'incremental': True}}, {'include': [str(other / 'index.ts')]},
                              {'extends': str(config)}, {'references': []}):
                base.write_text(json.dumps(inherited))
                self.assertIsNone(check(cmd), inherited)
            base.write_text('{}')
            for raw in ('{', '[]', '{"files": [], "files": []}', ' ' * 131073 + json.dumps(data)):
                config.write_text(raw)
                self.assertIsNone(check(cmd))
            config.write_text(json.dumps(data))
            # 即使外部文件通过链接解析回仓库，未核验的配置也不能取得项目身份。
            resolve = Path.resolve
            with patch.object(Path, 'resolve', lambda p, *a, **k: base if p == config else resolve(p, *a, **k)):
                self.assertIsNone(check([*cmd, '--incremental']))
            (root / 'second.json').hardlink_to(config)
            self.assertIsNone(check(cmd))

    def test_external_tsconfig_changed_during_wait_cannot_launch(self):
        root = self.db.parent
        repo = root / 'app'
        (repo / '.git').mkdir(parents=True)
        (repo / 'index.ts').write_text('export {}')
        config = root / 'tsconfig.temp.json'
        config.write_text(json.dumps({'files': [str(repo / 'index.ts')]}))
        def wait(ticket, parent):
            self.assertEqual(ticket.project, ['app'])
            config.write_text(json.dumps({'files': [str(repo / 'index.ts')], 'compilerOptions': {'strict': True}}))
        with (chdir(repo), patch('guard_cli.repository_keys', return_value=['app']),
              patch('guard_cli.inherited_slot', return_value=False), patch('guard_cli.caller', return_value=self.sender),
              patch('guard_cli.requester', return_value=None), patch('guard_cli.resolve', return_value=sys.executable),
              patch('guard_cli.workspace', return_value=(repo.stat(), None)), patch.object(g.Ticket, 'close'),
              patch('guard_cli.wait_for_turn', side_effect=wait), patch('guard_cli.subprocess.Popen') as spawn,
              self.assertRaisesRegex(ValueError, '任务定义')):
            cli.run(['tsc', '--noEmit', '-p', str(config)], medium=True)
        spawn.assert_not_called()

    def test_single_test_file_from_generic_directory_uses_the_target_repo(self):
        import subprocess
        from types import SimpleNamespace
        root = self.db.parent
        session = root / 'session'
        session.mkdir()
        def git(*args):
            subprocess.run([cli.resolve('git'), '-c', 'core.hooksPath=' + str(root / 'no-hooks'), *args],
                           cwd=root, check=True, timeout=10)
        repos = {}
        for name in ('alpha', 'beta'):
            repo = root / name
            git('init', '-q', str(repo))
            git('-C', str(repo), 'remote', 'add', 'origin', f'https://example.invalid/team/{name}.git')
            (repo / 'tests').mkdir()
            target = repo / 'tests' / 'test_one.py'
            target.write_text('def test_one():\n    assert True\n', encoding='utf-8')
            repos[name] = target
        command = ['pytest', str(repos['alpha'])]
        with chdir(session):
            keys = cli.project_keys(command, cli.identify(command))
            self.assertTrue(keys)
            module = ['python', '-m', 'pytest', str(repos['alpha'])]
            self.assertEqual(cli.project_keys(module, cli.identify(module)), keys)
            beta = ['pytest', str(repos['beta'])]
            self.assertTrue(set(keys).isdisjoint(cli.project_keys(beta, cli.identify(beta))))
            original = cli.target_state(command, cli.identify(command))
            repos['alpha'].write_text('def test_changed(): pass', encoding='utf-8')
            self.assertNotEqual(cli.target_state(command, cli.identify(command)), original)
            with patch.dict(os.environ, PYTEST_ADDOPTS='--collect-only'):
                self.assertIsNone(cli.project_keys(command, cli.identify(command)))
            with chdir(root / 'alpha'):
                self.assertEqual(cli.project_keys(['go', 'test', '.']), keys)
            for extra in ([*command, '-q'], ['pytest', str(repos['alpha']), str(repos['beta'])],
                          ['pytest', str(root / 'alpha' / 'tests' / '..' / 'tests' / 'test_one.py')],
                          ['pytest', str(session / 'test_missing.py')]):
                self.assertIsNone(cli.project_keys(extra, cli.identify(extra, True)), extra)
            loose = session / 'test_loose.py'
            loose.write_text('def test_loose():\n    assert True\n', encoding='utf-8')
            self.assertIsNone(cli.project_keys(['pytest', str(loose)], cli.identify(['pytest', str(loose)])))
        outer = root / 'outer'
        git('init', '-q', str(outer))
        with chdir(outer):
            self.assertIsNone(cli.project_keys(command, cli.identify(command)))
        real_lstat = Path.lstat
        def lstat(path):
            info = real_lstat(path)
            if path == repos['alpha']:
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink, st_file_attributes=0x400)
            return info
        with chdir(session), patch.object(Path, 'lstat', lstat):
            self.assertIsNone(cli.project_keys(command, cli.identify(command)))

    def test_unknown_temp_project_and_changed_script(self):
        with chdir(self.db.parent):
            Path('Probe.csproj').write_text('<Project/>')
            dotnet = ['dotnet', 'run', '--project', 'Probe.csproj']
            self.assertIsNone(cli.project_keys(dotnet, cli.identify(dotnet)))
            self.assertIsNone(cli.project_keys(['pwsh','-File','opaque.ps1']))
            file = Path('package.json')
            file.write_text('{"name":"probe","scripts":{"check":"tsc --noEmit"}}')
            Path('tsconfig.json').write_text('{}')
            with (patch('guard_cli.inherited_slot', return_value=False), patch('guard_cli.caller', return_value=self.sender),
                  patch('guard_cli.Ticket'),
                  patch('guard_cli.requester', return_value=None), patch('guard_cli.resolve', return_value=sys.executable),
                  patch('guard_cli.wait_for_turn', side_effect=lambda *_: file.write_text('{}')),
                  patch('guard_cli.subprocess.Popen') as spawn, self.assertRaisesRegex(ValueError, '任务定义')):
                cli.run(['npm', 'run', 'check'])
            spawn.assert_not_called()

    def test_service_and_unverified_legacy_entries_keep_their_turn_without_pairing(self):
        for service, running in [(True, True), (True, False), (False, True), (False, False)]:
            with self.subTest(service=service, running=running):
                a, b = self.ticket('A'), self.ticket('B')
                blocked = a if running else b
                blocked.service = service
                if not service:  # 升级前没有范围依据的申请
                    blocked.source = None
                self.assertIsNotNone(self.advance(a, self.t + 20))
                self.assertIsNone(self.advance(b, self.t + 40))
                entry = g.status(self.db)['tasks'][1]
                self.assertIn('服务' if service else '范围未知', entry['waitReason'])
                self.assertNotIn('pairWith', entry)
                with self.assertRaises(ValueError):
                    g.pair_request('ask', b.id, a.id, self.sender, self.db)
                a.close()
                self.assertFalse(b.poll())
                b.close()

    def test_no_overlap_same_repository_unknown_large_or_vm(self):
        a = self.start()
        for item in [self.ticket('A'), self.ticket(None), self.ticket('B','go'), self.ticket('C','avd'),
                     self.ticket('D','virtualbox')]:
            self.assertTrue(item.poll())
            with self.assertRaises(ValueError):
                self.decide(item, a)
            item.close()
        with g.transaction(self.db) as state:
            state['queue'][0].pop('project')  # 升级前的记录
        b = self.ticket('B')
        self.assertIn('归属', b.poll())
        with self.assertRaises(ValueError):
            self.decide(b, a)

    def test_watch_script_needs_local_evidence_even_with_service_flag(self):
        with chdir(self.db.parent):
            Path('server.py').write_text('server.serve_forever()')
            Path('server.mjs').write_text('http.createServer().listen(0)')
            Path('files.js').write_text('fs.watch("."); open(process.env.AGENT_GUARD_READY_FILE)')
            Path('package.json').write_text('{"scripts":{"dev":"node server.mjs"}}')
            for command in ('node server.mjs', 'node --watch server.mjs', 'python -B -u server.py',
                            'npm run dev', 'node files.js'):
                for service in (False, True):
                    evidence = cli.identify(command.split(), service=service)
                    self.assertEqual((evidence.activity, evidence.category), ('dev', 'heavy'))
                    self.assertEqual(evidence.readiness, 'file' if command.endswith('files.js') else 'tcp')
                    self.assertNotIn('server.mjs', str(evidence.hint))
            self.assertEqual(cli.identify(['npm', 'run', 'dev'], medium=True).readiness, 'tcp')
            Path('files.py').write_text("Path(os.environ['AGENT_GUARD_READY_FILE']).touch()")
            self.assertEqual(cli.identify(['python', 'files.py'], service=True).readiness, 'file')
            for body in ('zipSync(); http.createServer()', 'vite.build(); server.listen()',
                         'exec("npm run build"); server.listen()', 'console.log("ready")'):
                Path('server.mjs').write_text(body)
                self.assertFalse(cli.identify(['node', 'server.mjs']).readiness)
                with self.assertRaises(ValueError):
                    cli.identify(['node', 'server.mjs', '--watch'], service=True)
                with self.assertRaises(ValueError):
                    cli.identify(['npm', 'run', 'dev'], service=True)
                self.assertEqual(cli.identify(['npm', 'run', 'dev'], medium=True).category, 'heavy')
            with self.assertRaises(ValueError):
                cli.identify(['node', 'server.mjs'], service=True)

    def test_package_listener_cannot_fall_back_to_a_timer_by_name(self):
        with chdir(self.db.parent):
            Path('server.mjs').write_text('http.createServer().listen(0)')
            manifest = Path('package.json')
            manifest.write_text(json.dumps({'scripts': {
                'watch': 'node server.mjs', 'start': 'node server.mjs && npm run build',
                'dev': 'node server.mjs', 'predev': 'npm run build', 'serve': 'vite --host',
                'preview': 'python -m http.server', 'custom': 'node server.mjs'}}))
            for command in ('npm start', 'npm run dev', 'pnpm dev'):
                with self.assertRaises(ValueError):
                    cli.identify(command.split(), service=True)
                self.assertEqual(cli.identify(command.split(), medium=True).category, 'heavy')
            for command in ('pnpm watch', 'npm run watch', 'npm run custom'):
                self.assertEqual(cli.identify(command.split(), service=True).readiness, 'tcp')
            for command in ('npm run serve', 'pnpm preview'):
                self.assertEqual(cli.identify(command.split(), service=True).category, 'service')

    def test_listener_protects_startup_and_stays_out_of_slots_afterwards(self):
        self.free = 13
        dev = self.ticket('dev', 'build')
        dev.activity, dev.source = 'dev', '脚本用途待核实'
        self.assertTrue(dev.poll())
        self.assertIsNone(self.advance(dev, 30))
        self.free = 18
        self.assertIsNotNone(self.advance(dev, 80))
        b = self.ticket('B')
        self.assertTrue(b.poll())
        dev.close(listening=True)
        self.assertFalse(dev.admitted)
        self.assertFalse(b.poll())
        self.assertFalse(g.inherited_slot(dev.id, False, self.db))
        c = self.ticket('C')
        dev.listener_load(True)
        self.assertIn('监听', c.poll())
        self.assertIsNone(self.advance(c, self.t + 60))
        self.assertNotIn('pairWith', g.status(self.db)['tasks'][1])
        b.close()
        self.assertIn('监听', c.poll())
        status = g.status(self.db)
        self.assertEqual(status['listeners'], [dict(owner=dev.owner, busy=True)])
        self.assertEqual(status['readyTasks'], 0)
        self.assertEqual(len(status['tasks']), 1)
        dev.listener_load(False)
        self.assertFalse(c.poll())
        dev.listener_load(True)
        with g.transaction(self.db) as state:
            state['listeners'][dev.id]['launcher'][1] -= 1
        self.assertNotIn('listeners', g.status(self.db))
        self.assertTrue(c.admitted)

    def test_listener_releases_after_stable_signal_then_restricts_new_starts(self):
        from subprocess import TimeoutExpired
        from unittest.mock import Mock
        watch = cli.guard_watch
        dev = self.ticket('dev', 'build')
        dev.activity = 'dev'
        self.assertTrue(dev.poll())
        self.assertEqual(self.advance(dev, 15), 15)
        child = Mock()
        child.poll.return_value = None
        def wait(timeout):
            elapsed = self.t - 15
            self.assertEqual(dev.admitted, elapsed < 39, elapsed)
            if elapsed >= 39:
                status = g.status(self.db)
                self.assertFalse(status['tasks'])
                self.assertEqual(status['listeners'][0]['busy'], 41 <= elapsed < 47)
            if elapsed >= 49:
                return 7
            self.t += timeout
            raise TimeoutExpired('watch', timeout)
        child.wait.side_effect = wait

        def sample(job):
            s = self.t - 15
            if s == 5:
                return None
            return watch.Sample(self.t, 10**7 if s >= 15 else 0, 20 * 2**20 if s >= 41 else 0,
                                15, 2 + int(s >= 24), frozenset({8}))
        def ready(*_):
            s = self.t - 15
            return None if s < 4 else {1 if s < 13 else 2}
        with (patch.object(watch, 'sample', sample), patch.object(watch, 'readiness', ready),
              patch('agent_guard.time.monotonic', lambda: self.t), redirect_stderr(io.StringIO())):
            self.assertEqual(watch.supervise(child, dev, None, None, lambda: True), 7)
        dev.close()
        self.assertNotIn('listeners', g.status(self.db))
        child.kill.assert_not_called()

    def test_listener_requires_unchanged_entry_and_signal_at_handoff(self):
        from subprocess import TimeoutExpired
        from unittest.mock import Mock
        watch = cli.guard_watch
        for changed in ('script', 'port'):
            ticket, child = self.ticket('dev', 'build'), Mock()
            ticket.activity = 'dev'
            self.assertIsNotNone(self.advance(ticket, self.t + 20))
            child.poll.return_value = None
            child.wait.side_effect = [TimeoutExpired('watch', 1)] * 16 + [9]
            samples = [watch.Sample(i, 0, 0, 50, 1, frozenset({2})) for i in range(16)]
            with (patch.object(watch, 'sample', side_effect=samples),
                  patch.object(watch, 'readiness', side_effect=[{80}] * 16 + [set()]),
                  patch('agent_guard.time.monotonic', return_value=15), redirect_stderr(io.StringIO())):
                self.assertEqual(watch.supervise(child, ticket, None, None, lambda: changed != 'script'), 9)
            self.assertTrue(ticket.admitted)
            ticket.close()
            self.assertNotIn('listeners', g.status(self.db))

    def test_watch_sampling_cannot_substitute_for_readiness(self):
        watch = cli.guard_watch
        point = watch.Sample(0, 0, 0, 20, 1, frozenset({123}))
        marker = self.db.parent / 'ready'
        self.assertFalse(watch.readiness(point, marker))
        marker.touch()
        self.assertTrue(watch.readiness(point, marker))
        with patch.object(watch, 'endpoints', return_value=set()):
            self.assertFalse(watch.readiness(point, None))
        self.assertIsNone(watch.load(point, point._replace(at=4)))
        self.assertIsNone(watch.load(point, point._replace(at=1, cpu=-1)))
        self.assertEqual(watch.load(point, point._replace(at=1, memory=84)), 'busy')
        self.assertEqual(watch.load(point, point._replace(at=1, cpu=5_000_000)), 'busy')
        self.assertEqual(watch.load(point, point._replace(at=1, io=2**23)), 'busy')
        self.assertEqual(watch.load(point, point._replace(at=1, cpu=3_000_000)), 'active')

    def test_human_wait_yields_only_after_signal_and_quiet_and_requeues_before_resume(self):
        from subprocess import TimeoutExpired
        from unittest.mock import Mock
        folder = self.db.parent
        script = folder / 'probe.mjs'
        script.write_text('const turn = process.env.AGENT_GUARD_TURN')
        args = ['node', str(script)]
        first = g.Ticket('build', path=self.db, command=cli.command_label(args))
        first.source = '范围未知'
        first.activity = cli.identify(args).activity
        self.assertEqual(first.activity, 'interactive')
        script.write_text('console.log("WAIT")')
        self.assertNotEqual(cli.identify(args).activity, 'interactive')
        self.assertTrue(first.poll())
        self.assertEqual(self.advance(first, 15), 15)
        child = Mock(pid=os.getpid())
        child.poll.return_value = None
        active, idle, request, permit = (folder / n for n in ('active', 'idle', 'request', 'permit'))
        active.touch()
        other = self.ticket('B')
        self.assertTrue(other.poll())
        turns = []

        def acquire(ticket, proc):
            self.assertEqual(ticket.activity, 'interactive')
            self.assertNotEqual(ticket.id, first.id)
            self.assertTrue(ticket.poll())
            self.assertFalse(permit.exists())
            other.close()
            self.assertFalse(ticket.poll())
            turns.append(ticket.id)

        def wait(timeout):
            if self.t < 36:
                self.assertTrue(other.poll())  # 等待者持续采样，不能提前拿到名额。
            if self.t == 15:
                active.rename(idle)
                idle.rename(request)  # 立即答复时不释放，更不重复入队。
            elif self.t == 16:
                permit.rename(active)
                self.assertTrue(first.admitted)
                active.rename(idle)
            elif self.t == 35:
                self.assertTrue(first.admitted)  # 20 秒时的负载尖峰让静默重新计时。
            elif self.t == 37:
                self.assertFalse(first.admitted)
                self.assertFalse(other.poll())
                idle.rename(request)
            elif self.t == 38:
                permit.rename(active)
                self.assertEqual(len(turns), 1)
                child.poll.return_value = 7
                return 7
            self.t += 1
            raise TimeoutExpired('fixture', timeout)

        def sample(job):
            return cli.guard_watch.Sample(self.t, 0, 8 * 2**20 if self.t >= 21 else 0, 100, 2, frozenset({1}))

        child.wait.side_effect = wait
        with patch('guard_watch.sample', sample), redirect_stderr(io.StringIO()):
            code = cli.guard_mygo.supervise(child, first, folder, acquire, quiet=cli.guard_watch.quiet_wait(1))
        self.assertEqual(code, 7)
        self.assertEqual(g.status(self.db)['tasks'], [])
        with g.transaction(self.db) as state:
            self.assertEqual([(row['project'], row['command']) for row in state['unknownTasks']],
                             [('项目未核实', 'node <脚本>.js')] * 2)

    def test_dev_build_releases_and_requeues_every_round(self):
        from subprocess import TimeoutExpired
        from unittest.mock import Mock
        dev = cli.guard_mygo
        command = ['go', 'tool', 'mygo', 'dev', '-background']
        evidence = cli.identify(command, True)
        self.assertEqual((evidence.category, evidence.activity), ('heavy', 'dev-build'))
        with self.assertRaises(ValueError):
            cli.identify(command, False, True)
        self.assertFalse(dev.desktop(command + ['-web']))
        first = self.ticket('A', 'go')
        first.activity = evidence.activity
        self.assertTrue(first.poll())
        self.assertEqual(self.advance(first, 15), 15)
        folder = self.db.parent
        (folder / 'active').touch()
        child = Mock(pid=os.getpid())
        child.poll.return_value = None
        queued = self.ticket('B')
        self.assertIn('开发编译', queued.poll())
        rounds = []

        def acquire(ticket, proc):
            self.assertIs(proc, child)
            self.assertFalse((folder / 'permit').exists())
            self.assertEqual(ticket.activity, 'rebuild')
            self.assertEqual(ticket.project, first.project)
            if not rounds:
                self.assertFalse(queued.poll())  # 首轮即使编译失败，其他任务也能在监听时启动。
                self.assertTrue(ticket.poll())
                self.assertEqual([x['ref'] for x in g.status(self.db)['tasks']], [queued.id, ticket.id])
                queued.close()
            self.assertFalse(ticket.poll())
            rounds.append(ticket.id)

        def wait(timeout):
            if rounds:
                (folder / 'permit').rename(folder / 'active')
                with g.transaction(self.db) as state:
                    current, = state['queue']
                    self.assertEqual((current['id'], current['job']), (rounds[-1], first.id))
                with patch('guard_panel.win.OpenJobObjectW', return_value=0) as opened:
                    cli_panel.job_usage(current)
                    self.assertEqual(opened.call_args.args[2], g.job_name(first.id))
            (folder / 'active').rename(folder / 'idle')
            if len(rounds) < 2:
                (folder / 'idle').rename(folder / 'request')  # 连续保存，启动器可能看不到中间的 idle。
            else:
                child.wait.side_effect = None
                child.wait.return_value = 7
            raise TimeoutExpired('fixture', timeout)

        import guard_panel as cli_panel
        child.wait.side_effect = wait
        with redirect_stderr(io.StringIO()):
            self.assertEqual(dev.supervise(child, first, folder, acquire), 7)
        self.assertEqual(len(set([first.id, *rounds])), 3)
        self.assertEqual(g.status(self.db)['tasks'], [])

    def test_rebuild_wait_stops_on_exit_without_launching_or_yielding(self):
        from subprocess import TimeoutExpired
        from unittest.mock import Mock
        first = self.start()
        self.db.with_name('request').touch()
        child = Mock()
        child.poll.return_value = None
        child.wait.side_effect = [TimeoutExpired('fixture', 1), 0]
        other = self.ticket('B', 'go')
        other.poll()
        def acquire(next_ticket, proc):
            self.assertFalse(other.poll())
            self.assertTrue(next_ticket.poll())
            later = self.ticket('C')
            later.poll()
            self.advance(later, 60)
            self.assertNotIn('pairWith', g.status(self.db)['tasks'][-1])
            later.close()
            proc.poll.return_value = 0
            with patch.object(next_ticket, 'poll', side_effect=AssertionError):
                cli.wait_for_turn(next_ticket, None, proc)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.guard_mygo.supervise(child, first, self.db.parent, acquire), 0)
        self.assertEqual([q['ref'] for q in g.status(self.db)['tasks']], [other.id])
        self.assertFalse(self.db.with_name('permit').exists())

    def test_dev_overlay_is_local_and_requires_a_known_loop(self):
        dev = cli.guard_mygo
        root = self.db.parent
        src = root / 'tool' / 'dev.go'
        src.parent.mkdir()
        code = '\n'.join((dev._INIT, 'func (s *devSession) run(', 'building, pending, restart, changed = true',
                          dev._BEGIN, dev._END, 'case r := <-results:', 'if pending {'))
        src.write_text(code)
        argv = ['go', 'tool', 'mygo', 'dev']
        env = {}
        entry = f'github.com/egoist/mygo/cmd/mygo true {src.parent}'
        self.assertIsNone(dev.instrument(code + '\n' + dev._BEGIN))
        self.assertIsNone(dev.instrument(code.replace(dev._END, 'different')))
        for bad in (entry.replace('true', 'false'), entry + '\nx/mygo true other'):
            with patch.object(dev.subprocess, 'check_output', side_effect=['-overlay', '', bad]):
                self.assertFalse(dev.prepare(argv, env, root))
        with patch.object(dev.subprocess, 'check_output', side_effect=['-overlay', '-overlay=user.json']):
            self.assertFalse(dev.prepare(argv, env, root))
        self.assertEqual((argv, env), (['go', 'tool', 'mygo', 'dev'], {}))
        with patch.object(dev.subprocess, 'check_output', side_effect=['-overlay', '', entry]):
            self.assertTrue(dev.prepare(argv, env, root))
        self.assertEqual(src.read_text(), code)
        self.assertTrue(argv[2].startswith('-overlay='))
        self.assertEqual(json.loads((root / 'overlay.json').read_text())['Replace'], {str(src): str(root / 'dev.go')})
        self.assertTrue((root / 'permit').is_file())

    def test_command_scope_and_service_boundary(self):
        for command, medium, expected in [(['go','test','./pkg'],False,'medium'),
                (['npm','run','dev'],True,'service'), (['python','-m','pytest','test_a.py'],False,'medium'),
                (['pnpm','exec','vitest','run','a.test.ts'],False,'medium'),
                (['node','--test','test/resources.test.mjs'],False,'medium'),
                (['python','-B','-m','unittest','test_guard.Guard.test_queue'],False,'medium'),
                (['python','-m','unittest','test_guard','test_avd.ColdStart.test_cancel'],True,'medium'),
                (['python','-m','unittest','discover'],True,'heavy'),
                (['node','--test'],True,'heavy'), (['node','build.js','test_util.js'],True,'heavy'),
                (['python','build.py','test_guard.py'],True,'heavy'),
                (['python','-B','-m','pytest','test_guard.py'],False,'medium'),
                (['node','test_hooks.mjs'],True,'medium'), (['python','test_guard.py'],True,'medium'),
                (['npm','run','build:prod'],True,'heavy'), (['vite','--host'],True,'service'),
                (['python','-m','http.server','8000'],False,'service'),
                (['go','test','./...'],True,'heavy'), (['gradlew.bat',':app:assembleDebug'],True,'heavy'),
                (['npm','run','build'],True,'heavy'), (['mystery','short'],True,'heavy'),
                (['cargo','test','--workspace'],True,'heavy'), (['go','test','./a'],True,'medium')]:
            self.assertEqual(cli.workload(command, medium, False), expected, command)
        with self.assertRaises(ValueError):
            cli.workload(['npm','run','build'], False, True)
        self.assertIsNone(cli.project_keys(['go','-C','another','test']))

    def test_gradle_main_scoped_tests_keep_worker_limit(self):
        java = ['java.exe', '-classpath', 'gradle-gradle-cli-main-8.11.1.jar', 'org.gradle.launcher.GradleMain']
        args = ['--offline','--no-daemon','--max-workers=8','-p','app',':app:testDebugUnitTest',
                '--tests','example.First','--tests','example.Second.method']
        for prefix in (java, ['gradlew.bat']):
            command = prefix + args
            self.assertEqual(cli.workload(command, False, False), 'medium')
            self.assertEqual(cli.activity(command, 'medium'), 'test')
            self.assertIsNone(cli.project_keys(command))
            kind, planned, _ = cli.plan(command, {})
            self.assertEqual((kind, planned), ('gradle', prefix + args[:2] + ['--max-workers=4'] + args[3:]))
            for extra in (['clean'], ['assembleDebug'], ['--tests'], ['--tests','*']):
                self.assertEqual(cli.workload(command + extra, True, False), 'heavy')
        for command in (java + args[:6], java[:3] + ['other.Main'] + args, ['java','-jar','tests.jar'] + args):
            self.assertEqual(cli.workload(command, True, False), 'heavy')

    def test_preflight_matches_real_scope_without_submitting(self):
        cases = [
            ('dotnet test Core.Tests.csproj --no-restore --filter FullyQualifiedName~Smoke -m:1 --verbosity quiet', 'medium','test'),
            ('dotnet test Core.fsproj --filter=Name=One', 'medium','test'),
            ('cargo test --locked -p example --lib parse', 'medium','test'),
            ('cargo test --locked -- -p fake', 'heavy','test'),
            ('cargo test --locked', 'heavy','test'),
            ('cargo test --workspace -p core', 'heavy','test'),
            ('go test .', 'medium','test'),
            ('dotnet test All.sln --filter Name=One', 'heavy','test'),
            ('dotnet test Core.csproj --filter Name!=One', 'heavy','test'),
            ('dotnet test Core.csproj', 'heavy','test'),
            ('npx tsc --noEmit', 'medium','check'),
            ('npx tsc --noEmit false', 'heavy','build'),
            ('pnpm exec vue-tsc --noEmit -p tsconfig.json', 'medium','check'),
            ('npm exec -- tsc -b --noEmit', 'heavy','build'),
            ('node --test --test-concurrency=1 test/resources.test.mjs', 'medium','test'),
            ('python -B -X utf8 -m pytest -q test_guard.py::test_memory', 'medium','test'),
            ('python -B -X utf8 -m unittest -v test_guard', 'medium','test'),
            ('pytest -q', 'heavy','test'), ('vitest run', 'heavy','test'),
            ('python -B -X utf8 verify.py tests', 'heavy','command'),
            ('pwsh -File verify.ps1', 'heavy','command'),
        ]
        with patch('guard_cli.run') as run, patch('guard_cli.Ticket') as ticket:
            for command, category, activity in cases:
                out = io.StringIO()
                with self.subTest(command=command), redirect_stdout(out):
                    args = command.split()
                    self.assertEqual(cli.main(['classify','--medium','--',*args]), 0)
                    self.assertEqual(json.loads(out.getvalue()), dict(category=category, activity=activity))
                    if category == 'medium':
                        self.assertEqual(cli.workload(args, False, False), 'medium')
            run.assert_not_called()
            ticket.assert_not_called()

    def test_two_medium_and_stale_partner(self):
        a, b, c = self.start('medium:go'), self.ticket('B'), self.ticket('C')
        b.poll()
        self.assertIsNone(self.advance(b, 50))
        self.decide(b, a)
        self.assertFalse(b.poll())
        self.assertIn('历史低负载', c.poll())
        a.close()
        self.assertIsNone(self.advance(c, 85))
        g.pair_request('ask', c.id, b.id, self.sender, self.db)
        b.close()
        with self.assertRaises(ValueError):
            g.pair_request('allow', c.id, b.id, self.sender, self.db)
        self.assertFalse(c.poll())

    def test_requester_must_belong_to_original_terminal(self):
        with (patch.dict(os.environ, HC_TERMINAL_ID='t12'), patch('guard_cli.parent_pid', return_value=None),
              patch('guard_cli.subprocess.check_output', return_value=b'{"address":"t12","state":"live","pid":0}')):
            self.assertIsNone(cli.requester())

    def test_project_root_is_execution_directory_not_an_alias(self):
        with patch('guard_cli.os.chdir') as cd, patch('guard_cli.run', return_value=0) as start:
            cli.main(['run','--project',str(Path.cwd()),'--medium','--','go','test','./pkg'])
            cd.assert_called_once_with(str(Path.cwd()))
            start.assert_called_once_with(['go','test','./pkg'],medium=True)
            with self.assertRaises(ValueError):
                cli.main(['run','--project','other','--','go','test','./pkg'])

    def test_two_waiters_cannot_claim_same_slot(self):
        from concurrent.futures import ThreadPoolExecutor
        a = self.start()
        b, c = self.ticket('B'), self.ticket('C')
        b.poll()
        c.poll()
        self.assertIsNone(self.advance(b, 50))
        self.assertEqual(g.status(self.db)['tasks'][1]['pairWith'], a.id)
        self.decide(b, a)
        with ThreadPoolExecutor(max_workers=2) as workers:
            reasons = list(workers.map(lambda q: q.poll(), (b, c)))
        self.assertFalse(reasons[0])
        self.assertTrue(reasons[1])
        self.assertEqual([q['state'] for q in g.status(self.db)['tasks']], ['running','running','queued'])

    def history(self, ticket, *, peak=1024, cpu=10, seconds=60, count=5, age=0):
        usage = cli.guard_usage
        ticket.profile = ticket.id
        now = int(usage.time.time()) - age
        for _ in range(count):
            usage.record(self.db.with_suffix('.usage.db'), ticket.profile, peak, seconds, True, now, cpu)

    def test_history_prioritizes_one_verified_short_check_without_a_pair(self):
        with patch('agent_guard.time.monotonic', lambda: self.t):
            a, b = self.ticket('A', 'build'), self.ticket('B', 'build')
            c, d = self.ticket('C'), self.ticket('D')
            c.activity, d.activity = 'test', 'check'
            self.history(c)
            self.history(d)
            self.free = 9
            for q in (a, b, c, d):
                self.assertTrue(q.poll())
            self.assertIsNone(self.advance(a, 15))
            rows = g.status(self.db)['tasks']
            self.assertIn('历史', rows[0]['waitReason'])
            self.assertEqual([r['ref'] for r in rows if not r['waitReason']], [c.id])
            self.assertFalse(c.poll())
            self.free = 22
            self.assertIsNone(self.advance(d, 55))
            rows = g.status(self.db)['tasks']
            self.assertTrue(rows[0]['historyFirst'])
            self.assertFalse(any('pairWith' in r for r in rows))
            with g.transaction(self.db) as state:
                self.assertNotIn('_history', state)
                self.assertNotIn('_growth', state)
                self.assertEqual([q['id'] for q in state['queue'] if q.get('yielded')], [a.id, b.id])
            c.close()
            self.assertFalse(a.poll())
            a.close()
            self.assertFalse(b.poll())
            self.assertTrue(d.poll())

    def test_history_priority_requires_fresh_matching_light_samples_and_spare_memory(self):
        for change in (dict(peak=1025), dict(cpu=10.1), dict(seconds=61), dict(count=4),
                       dict(cpu=None), dict(age=cli.guard_usage.TTL+1), dict(cpu=102),
                       dict(peak=0), dict(seconds=1), 'changed', 'tight', 'locked'):
            with self.subTest(change=change), patch('agent_guard.time.monotonic', lambda: self.t):
                self.db = self.db.with_name(g.uuid.uuid4().hex + '.db')
                self.t, self.free = 0, 8.999 if change == 'tight' else 18
                a, b = self.ticket('A', 'go'), self.ticket('B')
                b.activity = 'test'
                self.history(b, **(change if isinstance(change, dict) else {}))
                if change == 'changed':
                    b.profile = 'different'
                self.assertTrue(a.poll())
                self.assertTrue(b.poll())
                self.assertIsNone(self.advance(a, 10))
                self.t = 15
                if change == 'locked':
                    with g.closing(g.sqlite3.connect(self.db.with_suffix('.usage.db'))) as db:
                        db.execute('BEGIN EXCLUSIVE')
                        self.assertFalse(a.poll())
                else:
                    self.assertFalse(a.poll())

    def test_history_priority_stops_at_conflicts_and_does_not_reserve_a_slot(self):
        with patch('agent_guard.time.monotonic', lambda: self.t):
            a, b = self.ticket('A', 'go'), self.ticket('B')
            b.activity = 'check'
            self.history(b)
            self.assertTrue(a.poll())
            self.assertTrue(b.poll())
            self.assertIsNone(self.advance(a, 15))
            with g.transaction(self.db, schedule=True) as state:
                head, check = state['queue']
                self.assertIs(g.history_first(state), check)
                # 两次轮询相隔不足半秒，普通队首不能误用启动项的 14 GiB 恢复规则。
                g.observe(state, [15.1, 831, 1510, 18, {'0': [604, 1510]}])
                self.assertIs(g.history_first(state), check)
                self.assertTrue(g.waiting_reason(state, check, recent=False))
                for change in (dict(project=None), dict(source='范围未知'), dict(activity='dev-build'),
                               dict(kind='avd'), dict(service=True), dict(peer='old'), dict(yielded=True),
                               dict(kind='medium:build'), dict(profile=b.profile)):
                    with patch.dict(head, change):
                        self.assertIsNone(g.history_first(state), change)
                for change in (dict(project=['A']), dict(source='范围未知'), dict(activity='build'),
                               dict(kind='build'), dict(service=True), dict(project=[])):
                    with patch.dict(check, change):
                        self.assertIsNone(g.history_first(state), change)
                self.assertFalse(head.get('yielded'))
            # 优先项没有响应，队首仍能按时启动。
            self.assertEqual(self.advance(a, 30), 30)
            self.assertFalse(b.admitted)

    def adaptive_samples(self, *, total=64, page_rate=0):
        self.enterContext(patch('agent_guard.time.monotonic', lambda: self.t))
        self.enterContext(patch('agent_guard.sample', lambda: [self.t, (100-self.cpu)*self.t,
            100*self.t, self.free, 1000+self.t, total]))
        self.enterContext(patch('agent_guard.paging', lambda: [self.t*page_rate, self.t*page_rate, 0]))

    def test_budget_runs_light_checks_repeatedly_while_heavy_waits(self):
        self.adaptive_samples()
        self.free = 6
        head = self.ticket('A', 'build')
        self.history(head, peak=4096)
        same, other, last = [self.ticket(name) for name in 'ABC']
        for item in (same, other, last):
            item.activity = 'test'
            self.history(item, peak=512)
        for item in (head, same, other, last):
            self.assertTrue(item.poll())
        self.assertIsNone(self.advance(other, 25))
        self.t = 30
        self.assertTrue(same.poll())
        self.assertFalse(other.poll())
        self.assertEqual(other.workers, 1)
        self.assertTrue(g.status(self.db)['tasks'][0]['soloMedium'])
        self.assertTrue(last.poll())
        other.close()
        self.assertEqual(self.advance(last, 65), 60)
        last.close()
        self.assertFalse(head.admitted)
        self.free = 12.5
        self.assertIsNotNone(self.advance(head, 110))
        self.assertEqual(head.workers, 2)

    def test_budget_light_lane_rechecks_pressure_history_and_reserve(self):
        self.adaptive_samples()
        self.free = 5
        task = self.ticket('A')
        task.activity = 'check'
        self.history(task, peak=1024)
        self.assertTrue(task.poll())
        self.assertIsNone(self.advance(task, 25))
        self.t = 30
        self.assertFalse(task.poll())
        row = g.status(self.db)['tasks'][0]
        self.assertEqual((row['workers'], row['lowMemoryTest']), (1, True))
        task.close()
        for name, changes in [('unverified', {'source':'范围未知'}), ('heavy', {'kind':'build'}),
                              ('no-history', {'profile':None}), ('startup', {'service':True}),
                              ('no-project', {'project':None}), ('build', {'activity':'build'})]:
            q = self.ticket('B')
            q.activity = 'test'
            self.history(q)
            vars(q).update(changes)
            self.assertTrue(q.poll(), name)
            self.assertIsNone(self.advance(q, self.t + 40), name)
            q.close()
        self.free = 4.99
        low = self.ticket('C')
        low.activity = 'test'
        self.history(low)
        self.assertTrue(low.poll())
        self.assertIsNone(self.advance(low, self.t + 40))

    def test_budget_paging_blocks_even_when_memory_is_plentiful(self):
        self.adaptive_samples(page_rate=4096)
        job = self.ticket('A')
        self.free = 16
        self.assertTrue(job.poll())
        self.assertIsNone(self.advance(job, 35))
        self.assertIn('换页', job.poll())
        with patch('agent_guard.paging', return_value=[35*4096,35*4096,0]):
            self.assertIsNone(self.advance(job, 55))
            self.assertIsNotNone(self.advance(job, 90))

    def test_budget_service_and_direct_wsl_relax_only_after_safe_wait(self):
        self.adaptive_samples()
        self.free = 12.5
        service = self.ticket('A', 'build')
        service.service, service.activity, service.tracked_service = True, 'service', True
        self.assertTrue(service.poll())
        self.assertIsNone(self.advance(service, 115))
        self.assertEqual(self.advance(service, 120), 120)
        self.assertEqual(service.workers, 2)
        service.close()
        wsl = self.ticket('B', 'wsl')
        wsl.activity, wsl.bounded_wsl = 'build', True
        self.assertTrue(wsl.poll())
        self.assertIsNone(self.advance(wsl, 415))
        self.assertEqual(self.advance(wsl, 420), 420)
        self.assertEqual(wsl.workers, 1)

    def test_budget_high_pressure_cannot_take_pair_or_bypass_busy_listener(self):
        self.adaptive_samples()
        self.free = 6.3
        head = self.ticket('A')
        head.activity = 'test'
        self.history(head)
        self.assertTrue(head.poll())
        with patch('agent_guard.paging', return_value=None):
            self.assertIsNone(self.advance(head, 80))
        with patch('agent_guard.listener_busy', return_value=True):
            self.assertIsNone(self.advance(head, 130))
        self.assertTrue(head.poll())
        self.assertIsNotNone(self.advance(head, 170))
        self.free = 24
        other = self.ticket('B')
        self.assertIsNone(self.advance(other, 235))
        self.assertNotIn('pairWith', g.status(self.db)['tasks'][1])

    def test_budget_eighty_percent_still_runs_known_build_and_keeps_peak(self):
        self.adaptive_samples()
        self.free = 12.8
        job = self.ticket('A', 'go')
        self.history(job, peak=4096)
        self.assertTrue(job.poll())
        self.assertEqual(self.advance(job, 15), 15)
        self.assertEqual(job.workers, 2)
        job.close()
        large = self.ticket('B', 'go')
        self.history(large, peak=6144)
        self.assertTrue(large.poll())
        self.assertIsNone(self.advance(large, 615))
        self.assertIn('1.20 GiB', large.diagnostic)
        row = g.status(self.db)['tasks'][0]
        self.assertEqual(row['workers'], 1)
        self.assertEqual(row['soloBudget']['shortGiB'], 1.2)
        self.assertEqual(row['soloBudget']['requiredGiB'], 14)
        self.free = 14
        self.assertEqual(self.advance(large, 620), 620)
        self.assertEqual(large.workers, 1)

    def test_budget_service_measures_startup_not_lifetime(self):
        from subprocess import TimeoutExpired
        from unittest.mock import Mock
        self.adaptive_samples()
        self.free = 11
        service = self.ticket('A', 'medium:build')
        service.service, service.activity, service.profile = True, 'service', 'startup'
        service.tracked_service = True
        child = Mock()
        child.poll.return_value = None
        def wait(timeout):
            self.t += timeout
            raise TimeoutExpired('dev', timeout)
        child.wait.side_effect = wait
        with patch('guard_usage.resident_mib', return_value=1024) as measure:
            for _ in range(5):
                with self.assertRaises(TimeoutExpired):
                    cli.guard_usage.service_start(child, g.win, True, service)
            self.assertEqual(measure.call_count, 75)
        self.assertTrue(service.poll())
        self.assertEqual(self.advance(service, 110), 105)
        self.assertEqual(service.workers, 2)
        service.close()
        bigger = self.ticket('B', 'build')
        bigger.service, bigger.activity, bigger.tracked_service = True, 'service', True
        self.history(bigger, peak=8192)
        self.free = 15
        self.assertIsNone(self.advance(bigger, 430))
        self.free = 16
        self.assertEqual(self.advance(bigger, 435), 435)

    def test_budget_no_relaxation_for_vm_unknown_service_or_opaque_wsl(self):
        self.adaptive_samples()
        self.free = 12.8
        for kind in ('avd', 'virtualbox', 'build', 'wsl'):
            job = self.ticket('A', kind)
            job.activity = 'build' if kind == 'wsl' else 'service'
            job.service = kind == 'build'
            job.source = '范围未知'
            self.assertTrue(job.poll())
            self.assertIsNone(self.advance(job, self.t + 320))
            job.close()

    def test_budget_paging_requires_more_than_file_reads_and_rechecks_dips(self):
        self.adaptive_samples()
        self.free = 6
        small = self.ticket('A')
        small.activity = 'test'
        self.history(small, peak=512)
        self.assertTrue(small.poll())
        with patch('agent_guard.paging', lambda: [self.t*4000, 0, self.t*20*2**20]):
            self.assertIsNone(self.advance(small, 30))
            self.assertTrue(g.status(self.db)['pagingHeld'])
        with patch('agent_guard.paging', lambda: [self.t*4000, 0, 600*2**20]):
            self.assertIsNone(self.advance(small, 55))
            self.assertEqual(self.advance(small, 80), 70)

    def test_budget_no_new_slots_under_pressure_on_large_hosts(self):
        self.adaptive_samples(total=128)
        self.free = 25
        a = self.start()
        b = self.ticket('B')
        self.assertIsNone(self.advance(b, 55))
        self.assertNotIn('pairWith', g.status(self.db)['tasks'][1])
        self.free = 26
        self.assertIsNone(self.advance(b, 85))
        self.assertNotIn('pairWith', g.status(self.db)['tasks'][1])
        self.assertIsNone(self.advance(b, 90))
        self.assertEqual(g.status(self.db)['tasks'][1]['pairWith'], a.id)
        a.close()
        self.free = 6.4
        self.assertIn('95%', b.poll())
        self.free = 12
        self.t += 5
        self.assertIn('90%', b.poll())

    def test_budget_old_queue_and_samples_preserve_order_and_default_protection(self):
        self.adaptive_samples()
        self.free = 12.5
        old, small = self.ticket('A', 'wsl'), self.ticket('B')
        old.activity, small.activity = 'build', 'check'
        self.assertTrue(old.poll())
        with g.transaction(self.db) as state:
            for key in ('boundedWsl', 'trackedService'):
                state['queue'][0].pop(key)
            state['samples'][0] = state['samples'][0][:6]
            state.pop('totalGiB')
        self.assertTrue(small.poll())
        self.assertEqual(self.advance(small, 35), 30)
        small.close()
        self.assertIsNone(self.advance(old, 305))
        with patch('guard_argus.latest', return_value=None), patch('guard_panel.avd_status', return_value=None):
            panel = g.status(self.db, panel=True)
        self.assertEqual(panel['tasks'][0]['taskId'], old.task_id)
        self.assertEqual(panel['limits']['memoryHigh'], 18)
        self.assertIn('18 GiB', panel['samplingReason'])
        self.free = 18
        self.assertEqual(self.advance(old, 310), 310)

    def test_budget_recovered_head_runs_before_another_short_check(self):
        self.adaptive_samples()
        self.free = 11
        head = self.ticket('A', 'go')
        self.history(head, peak=4096)
        small, another = self.ticket('B'), self.ticket('C')
        self.assertTrue(head.poll())
        for job in (small, another):
            job.activity = 'check'
            self.history(job, peak=512)
            self.assertTrue(job.poll())
        self.assertEqual(self.advance(small, 30), 30)
        small.close()
        self.free = 12
        self.t += 5
        self.assertTrue(another.poll())
        self.assertFalse(head.poll())

    def test_wsl_cold_build_waits_and_lends_only_one_serial_slot(self):
        with patch('agent_guard.time.monotonic', lambda: self.t), patch('agent_guard.memory', return_value=(64, 11)):
            self.free = 11.16
            head, same, other = self.ticket('A', 'wsl'), self.ticket('A'), self.ticket('B')
            head.activity, head.source = 'build', '脚本用途待核实'
            same.activity = other.activity = 'test'
            self.history(head, count=4, peak=1024)
            for q in (head, same, other):
                self.assertTrue(q.poll())
            self.assertIsNone(self.advance(other, 25))
            self.assertIn('18 GiB', head.poll())
            self.t = 30
            self.assertTrue(same.poll())
            self.assertFalse(other.poll())
            row = g.status(self.db)['tasks'][0]
            self.assertTrue(row['soloMedium'])
            self.assertNotIn('historyFirst', row)
            self.free = 18
            self.assertIsNone(self.advance(head, 65))
            other.close()
            self.assertFalse(head.poll())
            self.assertTrue(same.poll())

    def test_serial_peak_reserve_for_wsl_and_other_commands(self):
        for kind in ('wsl', 'build', 'medium:go'):
            with self.subTest(kind=kind), patch('agent_guard.time.monotonic', lambda: self.t):
                self.db = self.db.with_name(g.uuid.uuid4().hex + '.db')
                self.t, self.free = 0, 11.16
                head = self.ticket('A', kind)
                head.activity = 'build'
                self.history(head, peak=9728, cpu=None)
                self.assertTrue(head.poll())
                self.assertIsNone(self.advance(head, 15))
                row = g.status(self.db)['tasks'][0]
                self.assertEqual(row['waitReason'], '历史估算剩 1.7 GiB，暂不启动')
                self.assertNotIn('trial', row)
                self.free = 17.499
                self.assertIsNone(self.advance(head, 20))
                self.assertIn('不足 8 GiB', head.poll())
                self.free = 17.5
                self.assertEqual(self.advance(head, 25), 25)

    def test_cold_wsl_budget_fits_smaller_hosts_and_never_applies_to_an_opaque_command(self):
        item = dict(kind='wsl', activity='build')
        with patch('agent_guard.memory', return_value=(16, 12)):
            self.assertIn('12 GiB', g.solo_blocker({}, item, 11))
            self.assertFalse(g.solo_blocker({}, item, 12))
            item['activity'] = 'command'
            self.assertFalse(g.solo_blocker({}, item, 10))

    def test_solo_estimate_applies_after_recovery_and_expires(self):
        head = self.ticket('A', 'build')
        self.history(head, peak=4096)
        self.free = 7
        self.assertTrue(head.poll())
        self.free = 11
        self.assertIsNone(self.advance(head, 330))
        self.assertIn('暂不启动', head.poll())
        with patch('guard_usage.time.time', return_value=g.time.time()+cli.guard_usage.TTL+1):
            self.assertFalse(head.poll())

    def test_missing_active_history_cannot_bypass_an_over_budget_pending_job(self):
        a = self.start('build')
        b = self.ticket('B')
        self.history(b, peak=11*1024)
        self.assertIsNone(self.advance(b, 55))
        row = g.status(self.db)['tasks'][1]
        self.assertNotIn('pairWith', row)
        self.assertIn('不足 8 GiB', row['waitReason'])
        a.close()
        self.assertIn('暂不启动', b.poll())
        self.free = 19
        self.assertEqual(self.advance(b, 60), 60)

    def test_history_leaves_room_when_a_startup_waits(self):
        with patch('agent_guard.time.monotonic', lambda: self.t):
            head, costly, small = self.ticket(None, 'avd'), self.ticket('A'), self.ticket('B')
            costly.activity = small.activity = 'test'
            self.free = 12
            self.history(costly, peak=4097)
            self.history(small, peak=4096)
            for q in (head, costly, small):
                self.assertTrue(q.poll())
            self.assertIsNone(self.advance(costly, 30))
            self.assertFalse(small.poll())
            running = g.status(self.db)['tasks'][0]
            self.assertTrue(running['soloMedium'])
            self.assertNotIn('historyFirst', running)

    def test_light_pair_has_separate_window_and_needs_current_evidence_and_consent(self):
        self.free = 14
        a, b = self.ticket('A'), self.ticket('B')
        a.activity, b.activity = 'test', 'check'
        self.history(a)
        self.history(b, count=4)
        self.assertTrue(a.poll())
        self.assertEqual(self.advance(a, 15), 15)
        with (patch.object(g.win, 'OpenJobObjectW', return_value=1), patch.object(g.win, 'CloseHandle'),
              patch('guard_usage.resident_mib', return_value=500) as current):
            self.assertIsNone(self.advance(b, 50))
            self.assertIn('18 GiB', b.poll())
            self.history(b, count=1)
            info = g.status(self.db)
            self.assertEqual((info['pairFree'], info['pairWait']), (14, 0))
            self.assertEqual(info['tasks'][1]['pairWith'], a.id)
            self.assertIn('未确认', b.poll())
            self.decide(b, a)
            current.return_value = None
            self.assertIn('18 GiB', b.poll())
            current.return_value = 500
            self.free = 13.99
            self.assertIn('14 GiB', b.poll())
            self.free = 14
            self.assertIsNone(self.advance(b, 80))
            self.assertEqual(self.advance(b, 85), 85)
            self.assertIn('历史低负载', self.ticket('C').poll())

    def test_light_pair_does_not_lend_time_or_limits_to_heavy_or_unverified_work(self):
        a = dict(id='a', kind='medium:go', project=['A'], profile='a', running=True, activity='test', source='命令范围')
        b = dict(a, id='b', project=['B'], profile='b', running=False)
        light = dict(peakMiB=1024, peakCpuPct=10, maxSeconds=60, samples=5)
        state = dict(queue=[a, b], _growth={'a': 0}, _history=dict(a=light, b=light),
                     samples=[[60, 0, 0, 18]], lightPairSince=20, pairSince=55, cpu=45, disk=60)
        self.assertEqual(g.pair_minimum(state, b), 14)
        for change in (dict(project=['A']), dict(project=None), dict(kind='go'), dict(source='范围未知'),
                       dict(activity='build'), dict(profile=None), dict(service=True)):
            self.assertEqual(g.pair_minimum(state, dict(b, **change)), 18, change)
        for change in (dict(peakMiB=1025), dict(peakCpuPct=10.1), dict(maxSeconds=61)):
            state['_history']['a'] = dict(light, **change)
            self.assertIn('25 秒', g.pair_blocker(state, b))

    def test_add_one_at_a_time_recheck_group_and_keep_panel_private(self):
        from concurrent.futures import ThreadPoolExecutor
        self.free = 20
        a, b, c, d, e = [self.ticket(name) for name in 'ABCDE']
        for task in (a, b, c, d, e):
            task.activity = 'test'
            self.history(task)
        with (patch.object(g.win, 'OpenJobObjectW', return_value=1), patch.object(g.win, 'CloseHandle'),
              patch('guard_usage.resident_mib', return_value=500), patch('guard_panel.avd_status'),
              patch('guard_panel.job_usage', return_value={}), patch('guard_argus.latest', return_value=None)):
            self.assertTrue(a.poll())
            self.assertEqual(self.advance(a, 15), 15)
            self.assertIsNone(self.advance(b, 50))
            self.decide(b, a)
            self.assertFalse(b.poll())
            for item, refs, until in ((c, [a.id, b.id], 70), (d, [a.id, b.id, c.id], 90)):
                self.assertIsNone(self.advance(item, until - 5))
                self.assertNotIn('groupWith', g.status(self.db)['tasks'][-1])
                self.assertIsNone(self.advance(item, until))
                row = g.status(self.db)['tasks'][-1]
                self.assertEqual(row['groupWith'], refs)
                self.assertNotIn('pairWith', row)
                panel = g.status(self.db, panel=True)
                self.assertEqual(panel['maxTasks'], 4)
                self.assertFalse(any({'ref', 'pairWith', 'groupWith', 'peer'} & q.keys() for q in panel['tasks']))
                for invalid in (refs[:-1], refs[::-1], [refs[0]] * len(refs)):
                    with self.assertRaises(ValueError):
                        g.pair_request('ask', item.id, invalid, self.sender, self.db)
                g.pair_request('ask', item.id, refs, self.sender, self.db)
                self.assertIn('原对话', item.poll())
                g.pair_request('allow', item.id, refs, self.sender, self.db)
                if item is c:
                    self.assertFalse(item.poll())
            self.free = 19.99
            self.assertIn('20 GiB', d.poll())
            self.free = 20
            self.assertIsNone(self.advance(d, 105))
            self.t = 110
            with ThreadPoolExecutor(max_workers=2) as workers:
                admitted, waiting = list(workers.map(lambda task: task.poll(), (d, e)))
            self.assertFalse(admitted)
            self.assertTrue(waiting)
            self.free = 7
            self.assertTrue(e.poll())
            self.assertEqual([q['state'] for q in g.status(self.db)['tasks']], ['running'] * 4 + ['queued'])

    def test_group_consent_does_not_survive_one_member_leaving(self):
        a, b, c = [self.ticket(name) for name in 'ABC']
        for task in (a, b, c):
            task.activity = 'check'
            self.history(task)
        with (patch.object(g.win, 'OpenJobObjectW', return_value=1), patch.object(g.win, 'CloseHandle'),
              patch('guard_usage.resident_mib', return_value=500)):
            self.assertTrue(a.poll())
            self.assertEqual(self.advance(a, 15), 15)
            self.advance(b, 50)
            self.decide(b, a)
            self.assertFalse(b.poll())
            self.assertIsNone(self.advance(c, 70))
            for action in ('ask', 'allow'):
                g.pair_request(action, c.id, [a.id, b.id], self.sender, self.db)
            b.close()
            self.assertIsNone(self.advance(c, 90))
            self.assertEqual(g.status(self.db)['tasks'][1]['pairWith'], a.id)
            self.decide(c, a)
            self.assertFalse(c.poll())

    def test_conflicting_medium_yields_only_once_on_actual_start(self):
        a = self.start('medium:go')
        blocked, b, c = [self.ticket(name) for name in 'ABC']
        self.assertTrue(blocked.poll())
        self.assertIsNone(self.advance(b, 50))
        self.decide(b, a)
        with g.transaction(self.db) as state:
            self.assertNotIn('yielded', state['queue'][1])
        self.assertFalse(b.poll())
        b.close()
        self.assertIn('已让过', c.poll())
        a.close()
        self.assertFalse(blocked.poll())

    def test_four_slot_groups_require_light_history_and_budget_every_running_task(self):
        light = dict(samples=5, peakMiB=1024, peakCpuPct=10, maxSeconds=60)

        def task(ref, project, running=True, kind='medium:go', activity='test'):
            return dict(id=ref, kind=kind, project=[project], profile=ref, running=running,
                        activity=activity, source='命令范围')

        a, b, c = (task(ref, ref) for ref in 'ABC')
        d = task('D', 'D', running=False)
        history = {ref: dict(light) for ref in 'ABCD'}
        state = dict(queue=[a, b, c, d], _history=history,
                     _growth={ref: 512 for ref in 'ABC'}, samples=[[15, 0, 0, 22]],
                     cpu=45, disk=60, reason='', pairSince=0, slotSince20=0)
        self.assertTrue(g.group_compatible(state, d, [a, b, c]))
        self.assertEqual(g.pair_minimum(state, d), 20)
        self.assertEqual(g.estimate(state, d, 22)['remainingGiB'], 19.5)
        self.assertEqual(g.pair_blocker(state, d), '')
        history[b['profile']]['peakCpuPct'] = 10.1
        self.assertFalse(g.group_compatible(state, d, [a, b, c]))
        self.assertIn('任务组合', g.pair_blocker(state, d))
        history[b['profile']] = dict(light)
        state['_growth'].pop(b['id'])
        self.assertIn('完整历史', g.pair_blocker(state, d))

        heavy = task('H', 'H', kind='build', activity='build')
        mixed = dict(queue=[heavy, a, d], _history=history, _growth={'H': 0, 'A': 0},
                     samples=[[15, 0, 0, 22]], cpu=45, disk=60, reason='', pairSince=0)
        mixed['_history']['H'] = dict(light)
        self.assertTrue(g.group_compatible(mixed, d, [heavy, a]))
        self.assertEqual(g.pair_blocker(mixed, d), '')
        mixed['_growth']['H'] = 14 * 1024
        self.assertIn('剩 3.0 GiB', g.pair_blocker(mixed, d, free=18))
        second_heavy = task('J', 'J', kind='build', activity='build')
        self.assertFalse(g.group_compatible(mixed, second_heavy, [heavy, a]))

    def test_runtime_yield_crosses_only_known_conflict_tasks_and_never_same_project_or_unknown(self):
        active = dict(id='run', kind='build', project=['A'], running=True, source='完整构建或打包')
        conflict = dict(id='blocked', kind='medium:go', project=['A'], running=False,
                        activity='test', source='命令范围')
        independent = dict(id='next', kind='medium:go', project=['B'], running=False,
                           activity='test', source='命令范围')
        chosen, skipped = g.candidate([active, conflict, independent])
        self.assertIs(chosen, independent)
        self.assertEqual(skipped, [conflict])
        same_project = dict(independent, project=['A'])
        chosen, skipped = g.candidate([active, conflict, same_project])
        self.assertIs(chosen, conflict)
        self.assertEqual(skipped, [])
        unknown = dict(conflict, source='范围未知')
        chosen, skipped = g.candidate([active, unknown, independent])
        self.assertIs(chosen, unknown)
        self.assertEqual(skipped, [])
        paired = dict(conflict, peer='running-ref')
        self.assertIs(g.candidate([active, paired, independent])[0], paired)

    def test_snapshot_collects_growth_for_each_running_job(self):
        usage = cli.guard_usage
        active = [dict(id=ref, kind='build', running=True, profile=ref, job=ref,
                       owners=[g.identity(os.getpid())]) for ref in ('one', 'two')]
        for ref, peak in (('one', 4096), ('two', 8192)):
            for _ in range(usage.MINIMUM):
                usage.record(self.db.with_suffix('.usage.db'), ref, peak, 20, True, int(usage.time.time()), 5)
        with g.transaction(self.db) as state:
            state['queue'] = active
        with (patch.object(g.win, 'OpenJobObjectW', return_value=1), patch.object(g.win, 'CloseHandle'),
              patch('guard_usage.resident_mib', side_effect=[1024, 2048]),
              g.closing(g.sqlite3.connect(self.db)) as db):
            history, growth = usage.snapshot(self.db, db, None, g.win, lambda ref: ref)
        self.assertEqual(set(growth), {'one', 'two'})
        self.assertEqual(growth, {'one': 3072, 'two': 6144})
        self.assertEqual(history['one']['peakMiB'], 4096)

    def test_group_confirmation_requires_sender_and_exact_running_order(self):
        light = dict(samples=5, peakMiB=1024, peakCpuPct=10, maxSeconds=60)
        active = [dict(id=ref, kind='medium:go', project=[ref], profile=ref, running=True,
                       activity='test', source='命令范围', owners=[g.identity(os.getpid())])
                  for ref in ('a', 'b')]
        waiting = dict(id='c', kind='medium:go', project=['c'], profile='c', running=False,
                       activity='test', source='命令范围', requester=self.sender,
                       owners=[g.identity(os.getpid())])
        with g.transaction(self.db) as state:
            state.update(queue=[*active, waiting], samples=[[20, 0, 0, 20]], cpu=40, disk=50,
                         pairSince=0)
        history = {ref: dict(light) for ref in ('a', 'b', 'c')}
        growth = {'a': 0, 'b': 0}
        with patch('agent_guard.guard_usage.snapshot', return_value=(history, growth)), \
             patch('agent_guard.sample', return_value=[20, 0, 0, 20]):
            g.pair_request('ask', 'c', ['a', 'b'], self.sender, self.db)
            with self.assertRaises(ValueError):
                g.pair_request('allow', 'c', ['a'], self.sender, self.db)
            with self.assertRaises(ValueError):
                g.pair_request('allow', 'c', ['a', 'b'], 'other-sender', self.db)
            g.pair_request('allow', 'c', ['a', 'b'], self.sender, self.db)
            with g.transaction(self.db) as state:
                state['queue'][1]['id'] = 'changed'
            with self.assertRaises(ValueError):
                g.pair_request('allow', 'c', ['a', 'b'], self.sender, self.db)

    def test_cli_pair_keeps_one_ref_and_accepts_a_complete_group(self):
        with patch('guard_cli.pair_request') as request, patch('guard_cli.requester', return_value='sender'):
            self.assertEqual(cli.main(['pair', 'ask', 'wait', 'run']), 0)
            request.assert_called_with('ask', 'wait', 'run', 'sender')
            self.assertEqual(cli.main(['pair', 'allow', 'wait', 'run-a', 'run-b']), 0)
            request.assert_called_with('allow', 'wait', ['run-a', 'run-b'], 'sender')

    def test_history_rechecks_growth_at_ask_and_admission_then_runs_if_it_fits_alone(self):
        a, b = self.ticket('A', 'build'), self.ticket('B')
        self.history(a, peak=10 * 1024)
        self.history(b, peak=1024)
        self.assertTrue(a.poll())
        self.assertEqual(self.advance(a, 15), 15)
        with (patch.object(g.win, 'OpenJobObjectW', return_value=1), patch.object(g.win, 'CloseHandle'),
              patch('guard_usage.resident_mib', return_value=1023) as current):
            self.assertIsNone(self.advance(b, 50))
            row = g.status(self.db)['tasks'][1]
            self.assertNotIn('pairWith', row)
            self.assertFalse(row['trial']['meetsReserve'])
            self.assertEqual(row['waitReason'], '历史估算不足 8 GiB，暂不并行')
            self.assertEqual(row['trial']['blocker'], row['waitReason'])
            with self.assertRaisesRegex(ValueError, '尚未达标'):
                g.pair_request('ask', b.id, a.id, self.sender, self.db)
            current.return_value = 1024
            row = g.status(self.db)['tasks'][1]
            self.assertEqual(row['pairWith'], a.id)
            self.assertTrue(row['trial']['meetsReserve'])
            self.assertIn('未确认', b.poll())
            self.decide(b, a)
            current.return_value = 1023
            self.assertIn('历史估算', b.poll())
            a.close()
            self.assertFalse(b.poll())

    def test_history_still_budgets_pending_peak_when_active_exceeds_its_peak(self):
        a, b = self.ticket('A', 'build'), self.ticket('B')
        self.history(a, peak=1024)
        self.history(b, peak=11 * 1024)
        self.assertTrue(a.poll())
        self.assertEqual(self.advance(a, 15), 15)
        with (patch.object(g.win, 'OpenJobObjectW', return_value=1), patch.object(g.win, 'CloseHandle'),
              patch('guard_usage.resident_mib', return_value=2048)):
            self.assertIsNone(self.advance(b, 50))
            row = g.status(self.db)['tasks'][1]
            self.assertNotIn('pairWith', row)
            self.assertEqual(row['waitReason'], '历史估算剩 7.0 GiB，暂不并行')
            self.assertEqual(row['trial']['growthMiB'], 0)
            with self.assertRaisesRegex(ValueError, '尚未达标'):
                g.pair_request('ask', b.id, a.id, self.sender, self.db)

    def test_trial_needs_both_profiles_and_never_lowers_live_limits(self):
        usage = cli.guard_usage
        a, b = self.ticket('A', 'build'), self.ticket('B')
        a.profile, b.profile = 'one', 'two'
        self.free = 11
        self.assertTrue(a.poll())
        self.assertEqual(self.advance(a, 15), 15)
        self.assertIsNone(self.advance(b, 55))
        path = self.db.with_suffix('.usage.db')
        now = int(usage.time.time())
        self.assertEqual(g.status(self.db)['tasks'][1]['trial']['note'], '样本不足')
        for i in range(5):
            usage.record(path, a.profile, 2048, 20, True, now)
            usage.record(path, b.profile, 1024, 15, i != 0, now)
        row = g.status(self.db)['tasks'][1]
        self.assertEqual(row['usage'], dict(samples=4, minimum=5))
        self.assertNotIn('remainingGiB', row['trial'])
        usage.record(path, b.profile, 1024, 20, True, now)
        with (patch.object(g.win, 'OpenJobObjectW', return_value=1), patch.object(g.win, 'CloseHandle'),
              patch('guard_usage.resident_mib', side_effect=[1024, 3000, None])):
            row = g.status(self.db)['tasks'][1]
            self.assertEqual(row['trial']['remainingGiB'], 9)
            self.assertTrue(row['trial']['meetsReserve'])
            self.assertNotIn('pairWith', row)
            self.assertIn('18 GiB', row['waitReason'])
            above = g.status(self.db)['tasks'][1]['trial']
            self.assertEqual((above['growthMiB'], above['remainingGiB']), (0, 10))
            self.assertNotIn('remainingGiB', g.status(self.db)['tasks'][1]['trial'])
        with self.assertRaises(ValueError):
            self.decide(b, a)
        self.assertTrue(b.poll())

    def test_usage_rollover_expiry_and_definition_change(self):
        from contextlib import closing
        u = cli.guard_usage
        path = self.db.with_suffix('.usage.db')
        for i in range(22):
            u.record(path, 'opaque', 99-i, 12, True, 100+i)
        with closing(u.sqlite3.connect(path)) as db:
            self.assertEqual(u.summary(db, 'opaque', 130), dict(samples=20, minimum=5, peakMiB=97, maxSeconds=12))
            self.assertEqual(u.summary(db, 'changed', 130)['samples'], 0)
            self.assertEqual(u.summary(db, 'opaque', 122 + u.TTL)['samples'], 0)
            u.record(path, 'changed', 12, 7, True, 122 + u.TTL)
            self.assertEqual(db.execute('SELECT count(*) FROM usage').fetchone()[0], 1)

    def test_cpu_history_migrates_without_guessing_old_or_bad_samples(self):
        from contextlib import closing
        u = cli.guard_usage
        path = self.db.with_suffix('.usage.db')
        with closing(u.sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE usage(profile TEXT, stamp INTEGER, peak INTEGER, seconds INTEGER, good INTEGER)')
            db.executemany("INSERT INTO usage VALUES ('a', ?, 100, 3, 1)", [(i,) for i in range(5)])
            db.commit()
            self.assertEqual(u.summary(db, 'a', 12), dict(samples=5, minimum=5, peakMiB=100, maxSeconds=3))
            for i in range(4):
                u.record(path, 'a', 1024, 60, True, 5+i, 7.5)
            u.record(path, 'a', 5000, 700, False, 9, 90)
            self.assertNotIn('peakCpuPct', u.summary(db, 'a', 12))
            u.record(path, 'a', 1024, 60, True, 10, 10)
            self.assertEqual(u.summary(db, 'a', 12), dict(samples=10, minimum=5, peakMiB=1024, maxSeconds=60,
                                                           peakCpuPct=10, assessment='历史负载较低'))
            u.record(path, 'a', 350, 10, True, 11, 12)
            self.assertEqual(u.summary(db, 'a', 12)['assessment'], '历史负载需留意')
            # 旧版启动器与新版交错结束，仍能按五列写入，且不会借用其他样本的 CPU。
            db.execute("INSERT INTO usage VALUES ('b', 12, 101, 4, 1)")
            self.assertEqual(u.summary(db, 'b', 12), dict(samples=1, minimum=5))
            db.execute("DELETE FROM usage WHERE profile='a'")
            self.assertEqual(db.execute('SELECT count(*) FROM usage_cpu').fetchone()[0], 0)

    def test_cpu_peak_is_normalized_to_machine_capacity(self):
        from unittest.mock import Mock
        from subprocess import TimeoutExpired
        u = cli.guard_usage
        ticket = self.ticket('A')
        ticket.profile = 'opaque'
        for samples, expected in [([5, 5.5, 5.75, 6, 6], 12.5), ([5, 5.5, None, 6, 6], None),
                                  ([5, 5, 5, 5, 6], 50), ([5, 5, 5, 5, None], None)]:
            child = Mock()
            child.wait.side_effect = [TimeoutExpired('fixture', 1)] * 3 + [0]
            with (patch('guard_usage.resident_mib', side_effect=[12, 13, 14, 0]),
                  patch('guard_usage.time.monotonic', side_effect=[1, 2, 3, 4, 4.5]),
                  patch('guard_usage.os.cpu_count', return_value=4),
                  patch('guard_usage.cpu_seconds', side_effect=samples), patch('guard_usage.record') as save):
                self.assertEqual(u.measure(child, g.win, 1, ticket), 0)
                self.assertTrue(save.call_args.args[4])
                self.assertEqual(save.call_args.args[6], expected)

    def test_physical_measurement_skips_bad_samples_and_returns_child_code(self):
        from unittest.mock import Mock
        from subprocess import TimeoutExpired
        u = cli.guard_usage
        t = self.ticket('A')
        t.profile = 'opaque'
        for values, code, good in [([11, 33, 15, 0], 0, True), ([11, None, 15, 0], 0, False),
                                   ([11, 22, 15, 0], 7, False), ([11, 22, 15, 1], 0, False)]:
            child = Mock()
            child.wait.side_effect = [TimeoutExpired('fixture', 1)] * 3 + [code]
            with patch('guard_usage.resident_mib', side_effect=values), patch('guard_usage.record') as save:
                self.assertEqual(u.measure(child, g.win, 1, t), code)
                self.assertEqual(save.call_args.args[4], good)
                self.assertEqual(save.call_args.args[2], max(v or 0 for v in values))

    def test_wsl_peak_counts_host_and_only_growth_of_the_same_vm(self):
        from unittest.mock import Mock
        from subprocess import TimeoutExpired
        usage = cli.guard_usage
        ticket = self.ticket(None, 'wsl')
        ticket.profile = 'opaque'
        mib = 2**20
        for base, samples, expected in [
                ((7, 2000), [(7, 1500), (7, 11728), (7, 2500), (7, 2000)], 9740),
                ((0, 0), [(0, 0), (9, 3000), (9, 3010), (9, 4500)], 4500),
                ((7, 2000), [(7, 1500)] * 4, 12),
                ((7, 2000), [(8, 5000)] * 4, None),
                ((0, 0), [(0, 0)] * 4, None),
                ((7, 2000), [(7, 3000), (None, None), (7, 3100), (7, 3200)], None),
                ((None, None), [(7, 3000)] * 4, None)]:
            child = Mock()
            child.wait.side_effect = [TimeoutExpired('fixture', 1)] * 3 + [0]
            meter = usage.WslMemory.__new__(usage.WslMemory)
            meter.counters = [1, 2]
            meter.read = Mock(side_effect=[(pid, size * mib if pid is not None else None) for pid, size in [base, *samples]])
            meter.begin()
            with (self.subTest(base=base, samples=samples),
                  patch('guard_usage.resident_mib', side_effect=[12, 12, 12, 0]),
                  patch('guard_usage.time.monotonic', side_effect=[1, 2, 3, 4, 4.5]),
                  patch('guard_usage.record') as save):
                self.assertEqual(usage.measure(child, g.win, 1, ticket, meter), 0)
                args = save.call_args.args
                self.assertEqual(args[4], expected is not None)
                if expected is not None:
                    self.assertEqual(args[2], expected)
                self.assertIsNone(args[6])

    def test_wsl_missing_instance_is_distinct_from_a_failed_counter(self):
        from unittest.mock import Mock
        meter = cli.guard_usage.WslMemory.__new__(cli.guard_usage.WslMemory)
        meter.query, meter.counters, meter.pdh = 1, [1, 2], Mock()
        meter.pdh.PdhCollectQueryData.return_value = -2147481643  # PDH_NO_DATA
        def absent(counter, kind, raw):
            raw._obj.status = 0x800007D1
            return 0
        meter.pdh.PdhGetRawCounterValue.side_effect = absent
        self.assertEqual(meter.read(), (0, 0))
        meter.pdh.PdhCollectQueryData.return_value = -1
        self.assertEqual(meter.read(), (None, None))

    def test_host_job_is_queryable_when_managed(self):
        ref = os.environ.get('AGENT_GUARD_RUNNING')
        if not ref:
            self.skipTest('仅在受管入口检查当前作业的只读计数')
        job = g.c.c_void_p(g.win.OpenJobObjectW(4, False, g.job_name(ref)))
        self.assertTrue(job)
        try:
            self.assertGreater(cli.guard_usage.resident_mib(g.win, job, os.getppid()), 0)
            self.assertIsNotNone(cli.guard_usage.cpu_seconds(g.win, job))
        finally:
            g.win.CloseHandle(job)

    def test_medium_waits_for_exit(self):
        with (patch('guard_cli.Ticket') as ticket, patch('guard_cli.wait_for_turn'),
              patch('guard_cli.inherited_slot', return_value=False),
              patch('guard_cli.cap_job', return_value=(None,1250)), patch('guard_cli.workspace', return_value=(Path.cwd().stat(),None)),
              patch('guard_cli.project_keys', return_value=None), patch('guard_cli.subprocess.Popen') as spawn,
              redirect_stderr(io.StringIO())):
            ticket.return_value.review = None
            spawn.return_value.wait.return_value = 7
            self.assertEqual(cli.run([sys.executable,'-m','pytest','test_a.py'], medium=True), 7)
            spawn.return_value.wait.assert_called_once_with()
            self.assertTrue(ticket.call_args.args[0].startswith('medium:'))
            self.assertEqual(ticket.call_args.kwargs['activity'], 'test')
            ticket.return_value.close.assert_called_once()

    def test_recognition_summary_ignores_expired_future_and_malformed_days(self):
        today = date(2026, 1, 15)
        days = {
            today.isoformat(): {'local': 2, 'ai': 3, 'unknown': 4},
            '2026-01-02': {'local': 1, 'ai': 0, 'unknown': 0},
            '2026-01-01': {'local': 9, 'ai': 0, 'unknown': 0},
            '2025-12-31': {'local': 99, 'ai': 99, 'unknown': 99},
            '2026-01-16': {'local': 99, 'ai': 99, 'unknown': 99},
            'bad-date': {'local': 99},
            '2026-01-14': {'local': True, 'ai': 'bad', 'unknown': -1},
        }
        self.assertEqual(g.recognition_summary(days, today),
                         {'total': 10, 'local': 3, 'ai': 3, 'unknown': 4})

    def test_recognition_counts_only_returned_admitted_commands(self):
        local = self.start('medium:go')
        self.assertFalse(local.poll())
        self.assertEqual(g.status(self.db)['tasks'][0]['state'], 'running')
        local.close()
        local.close()
        for kind, source in [('build', '模型建议，已核实单项目检查'), ('build', '模型建议，已核实构建入口'),
                             ('build', '模型建议，范围未核实'), ('wsl', '命令范围'), ('build', '脚本用途待核实'),
                             ('avd', '命令范围'), ('virtualbox', '命令范围'), ('build', None)]:
            ticket = self.ticket('B', kind)
            ticket.source = source
            self.assertFalse(ticket.poll())
            ticket.close()

        self.free = 7
        cancelled = self.ticket('G')
        self.assertTrue(cancelled.poll())
        cancelled.close()

        with g.transaction(self.db) as state:
            self.assertEqual(g.recognition_summary(state.get('recognitionDays'), date.today()),
                             {'total': 6, 'local': 1, 'ai': 2, 'unknown': 3})
            self.assertEqual([row['reason'] for row in state['unknownTasks']],
                             ['脚本线索不足以核实执行范围', 'WSL 或其包装入口的执行范围未核实',
                              '用途建议不足以核实执行范围'])

    def test_recognition_counts_service_handoff_and_dead_admitted_transaction_once(self):
        service = self.ticket('service', 'build')
        service.service = True
        service.activity = 'dev'
        self.assertTrue(service.poll())
        self.assertEqual(self.advance(service, 15), 15)
        service.close(listening=True)
        service.close()

        dead = dict(id='dead', kind='build', owner='pid:dead', owners=[[999999, 1]],
                    running=True, source='命令范围')
        with g.transaction(self.db) as state:
            state['queue'] = [dead]
        with patch('agent_guard.identity', return_value=None):
            with g.transaction(self.db):
                pass
            with g.transaction(self.db):
                pass

        with g.transaction(self.db) as state:
            self.assertEqual(g.recognition_summary(state.get('recognitionDays'), date.today()),
                             {'total': 2, 'local': 2, 'ai': 0, 'unknown': 0})

    def test_unknown_history_keeps_last_100_by_return_order_without_day_limit(self):
        state = {}
        times = list(range(946684900, 946684799, -1))
        for at in times:
            g._record_recognition(state, dict(kind='build', source='范围未知', admittedAt=at))
        self.assertEqual([row['at'] for row in state['unknownTasks']], times[::-1][:100])

    def test_unknown_history_records_admission_utc_once_on_close_or_reap(self):
        from datetime import UTC, datetime

        with g.transaction(self.db) as state:
            state['unknownTasks'] = {'bad': ['legacy']}
        first = g.Ticket('build', path=self.db, project=['verified-key'], project_name='demo',
                         command=cli.command_label(['python', 'hidden.py', '--key=opaque']))
        first.source = '范围未知'
        self.assertTrue(first.poll())
        with patch('guard_argus.latest', return_value=None), patch('guard_panel.avd_status', return_value=None):
            panel = g.status(self.db, panel=True)['tasks'][0]
            self.assertRegex(panel['taskId'], r'^[a-f0-9]{12}$')
            self.assertEqual(panel['taskId'], first.task_id)
            self.assertNotIn('ref', panel)
        with patch('agent_guard.time.time', return_value=1767225600.875):
            self.assertEqual(self.advance(first, 15), 15)
        # 只模拟放行时间，不改变归还时用于 14 天计数的本机日期。
        first.close()
        first.close()
        with patch('agent_guard.time.time', return_value=1767225601.25):
            recovered = g.Ticket('build', path=self.db)
            recovered.source = '范围未知'
            self.assertFalse(recovered.poll())
        with g.transaction(self.db) as state:
            state['queue'].append(dict(id='legacy', kind='build', running=True, owners=[[999999, 1]],
                                       source='范围未知', runAt=1767225602))
        with patch('agent_guard.identity', return_value=None):
            with g.transaction(self.db):
                pass
            recovered.close()
        with g.transaction(self.db) as state:
            newest, oldest = state['unknownTasks']
            self.assertEqual(newest['at'], 1767225601)
            self.assertEqual(newest['project'], '项目未核实')
            self.assertEqual(newest['taskId'], recovered.task_id)
            self.assertNotEqual(newest['taskId'], oldest['taskId'])
            self.assertEqual(oldest, {'taskId': first.task_id, 'project': 'demo', 'at': 1767225600, 'command': 'python <脚本>.py',
                                      'reason': '本地规则无法核实执行范围，且无安全复核线索', 'ai': '无安全线索，未调用'})
            self.assertEqual(datetime.fromtimestamp(oldest['at'], UTC).isoformat(), '2026-01-01T00:00:00+00:00')
            self.assertEqual(g.recognition_summary(state['recognitionDays'])['unknown'], 3)
        self.assertNotIn('unknownTasks', g.status(self.db))
        with (patch('guard_argus.latest', return_value={'availableGiB': 18}),
              patch('guard_panel.avd_status', return_value=None)):
            self.assertNotIn('unknownTasks', g.status(self.db, panel=True))

    def test_unknown_records_reject_bad_rows_and_command_labels_exclude_inputs(self):
        row = {'project': 'demo', 'at': 1767225600, 'command': 'python <脚本>.py',
               'reason': '脚本线索不足以核实执行范围', 'ai': '识别超时'}
        bad = [None, [], {}, dict(row, extra='meta'), dict(row, at=True), dict(row, at='1767225600'),
               dict(row, taskId='private-text'), dict(row, taskId='a'*32), dict(row, taskId=None),
               dict(row, at=1.0), dict(row, at=253402300800), dict(row, project='test@example.invalid'),
               dict(row, project='C:/repo'), dict(row, project='Abc123Def456Ghi789Jkl012'),
               dict(row, project=['demo']), dict(row, command='python hidden.py'), dict(row, command={}),
               dict(row, reason=['范围未知']), dict(row, ai='exception: private'), dict(row, ai=[])]
        self.assertEqual(g.unknown_records(bad + [row] * 101), [row] * 100)
        self.assertIsNot(g.unknown_records([row])[0], row)
        self.assertEqual(g.unknown_records({'rows': [row]}), [])
        for argv, label in [(['python', 'C:/private/hidden.py', '--secret=not-for-storage'], 'python <脚本>.py'),
                            (['python', '-B', '-X', 'utf8', '-u', 'hidden.py'], 'python <脚本>.py'),
                            (['npm', 'run', 'internal-task', 'https://example.invalid/x'], 'npm run'),
                            (['wsl', '--exec', 'bash', 'hidden.sh'], 'wsl'),
                            (['not-a-tool@example.invalid.exe', 'Abc123Def456Ghi789Jkl012'], '命令未识别')]:
            self.assertEqual(cli.command_label(argv), label)

    def test_unknown_history_keeps_only_fixed_review_statuses(self):
        evidence = cli.scope.Scope('heavy', 'command', '脚本用途待核实', 'stamp', ('node', 'archive', 'zip'))
        for index, (reply, status) in enumerate([({'candidate': 'package'}, '仅建议用途：打包'),
                                               ('disabled', '未启用或配置未核实，未调用模型'),
                                               (None, '识别超时')]):
            with self.subTest(status=status), patch('guard_scope.threading.Thread') as thread, \
                    patch('guard_scope.time.monotonic', lambda: self.t):
                self.db = self.db.with_name(f'review-{index}.db')
                self.t = 0
                item = self.ticket('demo', 'build')
                item.source = evidence.source
                item.review = cli.scope.Review(evidence, lambda: True, lambda *_: reply)
                self.assertTrue(item.poll())
                if reply is not None:
                    thread.call_args.kwargs['target']()
                self.assertEqual(self.advance(item, 15), 15)
                item.close()
                with g.transaction(self.db) as state:
                    row, = state['unknownTasks']
                    self.assertEqual(row['ai'], status)
                    self.assertIn('执行范围', row['reason'])
        with patch('guard_scope.threading.Thread') as thread:
            item = self.review_ticket(lambda *_: self.fail('无复核条件时不得调用'))
            self.assertFalse(item.poll())
            item.close()
            thread.assert_not_called()
        with g.transaction(self.db) as state:
            self.assertEqual(state['unknownTasks'][0]['ai'], '等待复核条件，未调用')


class InterpreterEvidence(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_wsl_nested_build_is_versioned_and_only_sends_fixed_signals(self):
        self.enterContext(chdir(self.root))
        drive = self.root.drive.rstrip(':').lower()
        mounted = '/mnt/' + drive + self.root.as_posix()[2:]
        (self.root / 'outer.sh').write_text(f'cd {mounted}\nbash inner.sh\n', encoding='utf-8')
        inner = self.root / 'inner.sh'
        inner.write_text('cargo test --locked\ncargo rustc -p private', encoding='utf-8')
        args = ['wsl.exe', '-d', 'private', '--exec', 'bash', mounted + '/outer.sh']
        entry = cli.identify(args, medium=True)
        self.assertEqual((entry.category, entry.activity, entry.hint, entry.readiness),
                         ('heavy', 'build', ('wsl', 'compiler', 'build'), ''))
        self.assertEqual(cli.scope.intent('wsl', entry.hint[1:]), 'build')
        self.assertIsNone(cli.project_keys(args, entry))
        self.assertEqual(cli.identify(['wsl', '-e', mounted + '/outer.sh']).hint, entry.hint)
        self.assertNotIn('private', str(entry))
        self.assertEqual(cli.plan(args, {})[:2], ('wsl', args))
        inner.write_text('cargo build', encoding='utf-8')
        self.assertNotEqual(cli.identify(args).definition, entry.definition)
        with self.assertRaises(ValueError):
            cli.identify([*args, '--watch'], service=True)

    def test_batch_wsl_keeps_shell_paths_local_and_budgets_nested_build(self):
        self.enterContext(chdir(self.root))
        mounted = '/mnt/' + self.root.drive[0].lower() + self.root.as_posix()[2:]
        cmd = self.root / 'build.cmd'
        cmd.write_text(f'@echo off\nwsl.exe -d Linux --exec bash {mounted}/stage.sh || exit /b 1')
        Path('stage.sh').write_text(f'cd {mounted}\nexec bash switch.sh')
        Path('switch.sh').write_text('bash native.sh')
        Path('native.sh').write_text('cargo rustc --lib')
        argv = ['cmd.exe', '/D', '/C', str(cmd)]
        entry = cli.identify(argv, medium=True)
        self.assertEqual((entry.category, entry.activity, entry.hint),
                         ('heavy', 'build', ('wsl', 'compiler', 'build')))
        self.assertEqual(cli.identify([str(cmd)]).hint, entry.hint)
        Path('native.sh').write_text('cargo build --release')
        self.assertNotEqual(cli.identify(argv).definition, entry.definition)
        cmd.write_text('echo wsl.exe -e cargo build\nwsl.exe -e bash %DIR%/stage.sh')
        self.assertFalse(cli.identify(argv).hint)
        cmd.write_text('@wsl.exe -e cargo test\nwsl --exec cargo build --release')
        self.assertEqual(cli.identify(argv).hint, entry.hint)

    def test_wsl_wrapper_chain_resolves_power_shell_batch_and_shell_variables(self):
        self.enterContext(chdir(self.root))
        mounted = '/mnt/' + self.root.drive[0].lower() + self.root.as_posix()[2:]
        full = self.root / 'full'
        full.mkdir()
        cmd = self.root / 'build.cmd'
        cmd.write_text(f'@wsl.exe -d Linux --exec bash {mounted}/stage.sh\n', encoding='utf-8')
        (self.root / 'stage.sh').write_text(
            f'repo={mounted}\ncd "$repo"\nbash full/native.sh\n', encoding='utf-8')
        (full / 'native.sh').write_text('cargo rustc --lib\n', encoding='utf-8')
        wrapper = self.root / 'run.ps1'
        args = ['powershell.exe', '-NoProfile', '-File', str(wrapper)]
        for invocation in (f"& '{cmd}'", f"Start-Process -FilePath '{cmd}'"):
            with self.subTest(invocation=invocation):
                wrapper.write_text(invocation + '\n', encoding='utf-8')
                entry = cli.identify(args, medium=True)
                self.assertEqual((entry.category, entry.activity, entry.hint),
                                 ('heavy', 'build', ('wsl', 'compiler', 'build')))


    def test_wsl_variable_paths_do_not_follow_unknown_values(self):
        self.enterContext(chdir(self.root))
        mounted = '/mnt/' + self.root.drive[0].lower() + self.root.as_posix()[2:]
        script = self.root / 'stage.sh'
        script.write_text('repo=$UNKNOWN\ncd "$repo"\nbash full/native.sh\n', encoding='utf-8')
        (self.root / 'full').mkdir()
        (self.root / 'full' / 'native.sh').write_text('cargo build\n', encoding='utf-8')
        entry = cli.identify(['wsl', '-e', 'bash', mounted + '/stage.sh'], medium=True)
        self.assertEqual((entry.activity, entry.hint), ('command', ()))

    def test_wsl_direct_inline_and_opaque_commands_stay_serial(self):
        for args, purpose in [(['-e', 'cargo', 'test', '-p', 'private'], 'test'),
                              (['--', 'bash', '-lc', 'cd /tmp && cargo build --release'], 'build'),
                              (['--cd', '/home/private', 'sh', 'x.sh'], 'command'),
                              (['bash', '/home/private/build.sh'], 'command'),
                              (['bash', '/mnt/c/../outer.sh'], 'command'),
                              (['--shutdown'], 'command')]:
            with self.subTest(args=args), patch('guard_scope._read_script') as read:
                entry = cli.identify(['wsl', *args], medium=True)
                self.assertEqual((entry.category, entry.activity), ('heavy', purpose))
                self.assertEqual(bool(entry.hint), purpose != 'command')
                self.assertFalse(g.known_scope(dict(kind='wsl', source=entry.source)))
                read.assert_not_called()

    def test_known_command_ignores_inferred_script_purpose(self):
        with chdir(self.root):
            args = ['pwsh', '-File', 'wrapper.ps1', 'build']
            Path('wrapper.ps1').write_text('Write-Host ok')
            original = cli.identify(args)
            self.assertEqual(original.source, '命令范围')
            Path('wrapper.ps1').write_text('go test ./pkg')
            self.assertEqual(cli.identify(args), original)

    def test_inline_and_absolute_script_hints_never_grant_listener_readiness(self):
        script = self.root / 'external.py'
        body = 'server.serve_forever()'
        script.write_text(body)
        for argv in (['python', '-c', body], ['python', str(script)]):
            with self.subTest(argv=argv):
                evidence = cli.identify(argv)
                self.assertEqual(evidence.hint, ('python', 'server', 'watch'))
                self.assertEqual((evidence.activity, evidence.readiness), ('command', ''))
                with self.assertRaises(ValueError):
                    cli.identify(argv, service=True)

    def test_absolute_node_script_outside_project_has_a_content_stamp(self):
        project = self.root / 'project'
        project.mkdir()
        script = self.root / 'temporary wrapper.mjs'
        script.write_text("spawnSync('go', ['test', './fixture'])", encoding='utf-8')
        with chdir(project):
            argv = ['node', '--no-warnings', str(script)]
            initial = cli.identify(argv, medium=True)
            script.write_text("execSync('go test ./other')", encoding='utf-8')
            updated = cli.identify(argv)
        self.assertEqual(initial.hint, ('node', 'go', 'test'))
        self.assertEqual((initial.category, initial.activity, initial.source), ('heavy', 'test', '脚本用途待核实'))
        self.assertEqual(initial.hint, updated.hint)
        self.assertNotEqual(initial.definition, updated.definition)

    def test_script_load_uses_verified_operation_not_file_name(self):
        script = self.root / 'check.sh'
        args = ['bash', script.as_posix()]
        with patch.dict(os.environ, dict(BASH_ENV='', ENV='', GOFLAGS='', NODE_OPTIONS='', PYTEST_ADDOPTS='')):
            script.write_text('#!/bin/bash\nexec go test ./pkg\n')
            entry = cli.identify(args)
            self.assertEqual((entry.category, entry.activity, entry.wrapped), ('medium', 'test', ('go', 'test', './pkg')))
            self.assertTrue(g.known_scope(dict(source=entry.source)))
            self.assertEqual(cli.project_keys(args, entry), cli.project_keys(['go', 'test', './pkg']))
            self.assertEqual(cli.identify(args + ['other']).category, 'heavy')
            with patch.dict(os.environ, BASH_ENV='init'):
                self.assertEqual(cli.identify(args).category, 'heavy')
            for body in ('go test ./...', 'go test ../outside', 'cd other\ngo test .', 'go test .; make',
                         'node --test --config.js', 'go test $pkg', 'go test .\n./gradlew :app:assembleDebug'):
                script.write_text(body)
                changed = cli.identify(args, medium=True)
                self.assertEqual(changed.category, 'heavy', body)
                self.assertNotEqual(changed.definition, entry.definition)
                self.assertFalse(changed.wrapped)
            self.assertEqual(changed.activity, 'package')
        bench = self.root / 'probe.cjs'
        bench.write_text('const start=Date.now();spawnSync(process.execPath,args);report(Date.now()-start)')
        entry = cli.identify(['node', str(bench)])
        self.assertEqual((entry.activity, entry.category, entry.readiness), ('benchmark', 'heavy', ''))

    def test_node_test_driver_uses_fixed_evidence_only(self):
        script = self.root / 'wrapper.mjs'
        script.write_text("import assert from 'node:assert'; execFileSync(process.execPath, ['private.test.mjs'])")
        self.assertEqual(cli.identify(['node', str(script)]).hint, ('node', 'node', 'test'))

    def test_inline_and_file_wrappers_only_offer_fixed_signals(self):
        script = self.root / 'wrapper.ps1'
        script.write_text(r"Start-Process -FilePath 'C:\Tools\cargo.exe' -ArgumentList @('check', 'fixture')",
                          encoding='utf-8')
        cases = (
            (['python', '-c', 'import sys, subprocess; subprocess.call(sys.argv[2:])',
              'opaque', 'go', 'test', '-overlay', 'fixture.json'], ('python', 'go', 'test'), 'test'),
            (['python', '-X', 'utf8', '-c', 'import sys, subprocess; subprocess.run(sys.argv[1:])',
              'go', 'test', '-overlay', 'fixture.json', './fixture'], ('python', 'go', 'test'), 'test'),
            (['pwsh', '-NoProfile', '-Command', '&', 'go.exe', 'vet', './fixture'], ('pwsh', 'go', 'vet'), 'check'),
            (['powershell', '-ExecutionPolicy', 'Bypass', '-File', str(script), 'fixture'],
             ('powershell', 'cargo', 'check'), 'check'),
        )
        for argv, hint, activity in cases:
            with self.subTest(hint=hint):
                evidence = cli.identify(argv, medium=True)
                self.assertEqual((evidence.category, evidence.activity, evidence.hint), ('heavy', activity, hint))
                self.assertIsNone(cli.scope.standalone_keys(evidence))
                self.assertIn(hint[1:], cli.scope.INFER_SIGNALS)
                self.assertEqual(cli.scope.intent(hint[0], hint[1:]), 'infer')
        for call in cli.scope.INFER_SIGNALS:
            self.assertIsNone(cli.scope.intent('unknown', call))
            for tool in cli.scope.SCRIPTS:
                self.assertEqual(cli.scope.intent(tool, call), 'infer')
        # 只能看到泛化调用时没有可发送的线索，保留范围未知且不发起识别。
        opaque = cli.identify(['python', '-c', 'import subprocess; subprocess.run(resolve_command())'], True)
        self.assertEqual((opaque.category, opaque.activity, opaque.source, opaque.hint),
                         ('heavy', 'command', '范围未知', ()))
        self.assertNotIn(('subprocess', 'run'), cli.scope.INFER_SIGNALS)
        self.assertIsNone(cli.scope.intent('python', ('subprocess', 'run')))

    def test_constant_command_arrays_only_offer_fixed_signals(self):
        script = self.root / 'arrays.py'
        cases = (
            ("import subprocess\ncommand = ['go', 'test', './fixture']\nsubprocess.run(command)\n",
             ('python', 'go', 'test'), 'test'),
            ("import subprocess\nargs = ('cargo', 'check')\nsubprocess.call(args)\n",
             ('python', 'cargo', 'check'), 'check'),
        )
        for body, hint, purpose in cases:
            script.write_text(body)
            evidence = cli.identify(['python', str(script)])
            self.assertEqual((evidence.category, evidence.activity, evidence.source, evidence.hint),
                             ('heavy', purpose, '脚本用途待核实', hint))
            self.assertNotIn('fixture', str(evidence.hint))
            self.assertNotIn('command', str(evidence.hint))
            self.assertIsNone(cli.scope.standalone_keys(evidence))
        inline = cli.identify(['python', '-c', "import subprocess; command = ['go', 'vet']; subprocess.run(command)"])
        self.assertEqual((inline.activity, inline.hint), ('check', ('python', 'go', 'vet')))
        # 重赋值、动态元素、拼接、额外参数、其他引用和无法静态确认的调用都不猜。
        for body in (
                "import subprocess\ncommand = ['go', 'test']\ncommand = ['cargo', 'check']\nsubprocess.run(command)\n",
                "import subprocess\nsubprocess.run(command)\ncommand = ['go', 'test']\n",
                "import subprocess\ncommand = ['go', get_action()]\nsubprocess.run(command)\n",
                "import subprocess\ncommand = ['go', 'test', 'x' * 300]\nsubprocess.run(command)\n",
                "import subprocess\ncommand = ['go', 'test']\nprint(command)\nsubprocess.run(command)\n",
                "import subprocess\ncommand = ['go', 'test']\nsubprocess.run(command, shell=True)\n",
                "import subprocess\nsubprocess.run(resolve_command())\n"):
            script.write_text(body)
            evidence = cli.identify(['python', str(script)], True)
            self.assertEqual((evidence.category, evidence.activity, evidence.source, evidence.hint),
                             ('heavy', 'command', '范围未知', ()), body)
        script.write_text('import subprocess; subprocess.run(other_command())')
        self.assertNotEqual(cli.identify(['python', str(script)], True).definition, evidence.definition)

    def test_broker_requires_local_evidence_and_never_claims_a_light_slot(self):
        argv = ['node', 'checks/broker.mjs', 'request.json', '0'*64]
        for invalid in (None, ('arbitrary', 'build', '1'*64), ('btw', 'invalid', '1'*64)):
            with patch('guard_scope._local_broker', return_value=invalid):
                self.assertFalse(g.known_scope(cli.identify(argv, True)._asdict()))
        with patch('guard_scope._local_broker', return_value=('refine', 'staged', '1'*64)):
            entry = cli.identify(argv, True)
            self.assertEqual((entry.plugin, entry.activity, entry.category), ('refine', 'pi-staged', 'heavy'))
            self.assertTrue(g.known_scope(entry._asdict()))
            self.assertFalse(entry.hint)
            with self.assertRaises(ValueError):
                cli.identify(argv, service=True)

    def test_herdr_single_plugin_requires_current_local_files(self):
        with chdir(self.root), patch('guard_cli.subprocess.Popen') as spawn:
            plugin = Path('test-plugin')
            plugin.mkdir()
            manifest, main = plugin / 'mod.json', plugin / 'main.js'
            manifest.write_text('{"place":"none"}', encoding='utf-8')
            main.write_text('export {};', encoding='utf-8')
            argv = ['herdr-app', 'check', str(plugin)]
            first = cli.identify(argv)
            self.assertEqual((first.category, first.activity, first.source, first.hint),
                             ('medium', 'plugin-check', '单插件加载检查', ()))
            self.assertEqual(cli.identify(['herdr-app.exe', *argv[1:]]).activity, first.activity)
            self.assertIsNone(cli.scope.standalone_keys(first))
            main.write_text('export { load };', encoding='utf-8')
            self.assertNotEqual(cli.identify(argv).definition, first.definition)
            second = cli.identify(argv)
            manifest.write_text('{}', encoding='utf-8')
            self.assertNotEqual(cli.identify(argv).definition, second.definition)
            for command in (argv + ['build'], ['herdr-app', 'build', str(plugin)],
                            ['herdr-app', 'check', 'test-missing'], ['herdr-app.cmd', *argv[1:]],
                            ['herdr-app', 'check', '--watch'], ['herdr-app', 'check']):
                with self.subTest(command=command):
                    entry = cli.identify(command, medium=True)
                    self.assertEqual((entry.category, entry.activity, entry.source), ('heavy', 'command', '范围未知'))
            with patch.object(Path, 'lstat') as inspect_path:
                for target in (r'\\server\share\test-plugin', r'\\?\C:\test-plugin', r'C:test-plugin', '../test-plugin'):
                    self.assertEqual(cli.identify(['herdr-app', 'check', target]).category, 'heavy')
                inspect_path.assert_not_called()
            for text in ('[1]', '{', '{"value":NaN}', ' ' * 131073):
                manifest.write_text(text, encoding='utf-8')
                self.assertEqual(cli.identify(argv).category, 'heavy')
            manifest.write_text('{}', encoding='utf-8')
            main.write_bytes(b' ' * 131073)
            self.assertEqual(cli.identify(argv).category, 'heavy')
            main.unlink()
            main.mkdir()
            self.assertEqual(cli.identify(argv).category, 'heavy')
            spawn.assert_not_called()

    def test_herdr_plugin_check_rejects_links_and_rechecks_before_launch(self):
        from types import SimpleNamespace

        with chdir(self.root):
            plugin = self.root / 'plugin'
            plugin.mkdir()
            manifest, main = plugin / 'mod.json', plugin / 'main.js'
            manifest.write_text('{}', encoding='utf-8')
            main.touch()
            exe = self.root / 'herdr-app.exe'
            exe.touch()
            argv = ['herdr-app', 'check', str(plugin)]
            real_lstat = Path.lstat
            for target, attributes, links in ((plugin, 0x400, 1), (manifest, 0x400, 1), (main, 0, 2)):
                def lstat(path):
                    info = real_lstat(path)
                    if path == target:
                        return SimpleNamespace(st_mode=info.st_mode, st_nlink=links, st_file_attributes=attributes)
                    return info

                with patch.object(Path, 'lstat', lstat):
                    self.assertEqual(cli.identify(argv).category, 'heavy')
            repo = self.root / 'repo'
            repo.mkdir()
            (repo / '.git').mkdir()
            with chdir(repo), patch('guard_cli.repository_keys') as keys:
                self.assertIsNone(cli.project_keys(argv, cli.identify(argv)))
                keys.assert_not_called()
            with (patch('guard_cli.resolve', return_value=str(exe)), patch('guard_cli.caller', return_value=(1, 2)),
                  patch('guard_cli.inherited_slot', return_value=False), patch('guard_cli.Ticket') as ticket,
                  patch('guard_cli.project_keys', return_value=None),
                  patch('guard_cli.wait_for_turn', side_effect=lambda *_: main.write_text('changed', encoding='utf-8')),
                  patch('guard_cli.subprocess.Popen') as spawn, self.assertRaisesRegex(ValueError, '任务定义')):
                cli.run(argv)
            self.assertEqual(ticket.call_args.args, ('medium:build',))
            spawn.assert_not_called()

    def test_python_ffmpeg_wrapper_only_labels_local_purpose(self):
        with chdir(self.root), patch('guard_cli.subprocess.Popen') as spawn:
            script = Path('test_wrapper.py')
            argv = ['python', str(script)]
            cases = (
                ("import subprocess as sp\nsp.check_output(['ffmpeg', '-i', p, '-ar', '16000'])", 'audio'),
                ("import subprocess as sp; ff = ['ffmpeg', '-nostdin']; sp.run(ff + ['-i', str(p), output])", 'ffmpeg'),
                ("import subprocess as sp\noutput = 'private.MP3'\nff = ['ffmpeg']; sp.run(ff + ['-i', p, output])", 'audio'),
                ("import subprocess\nsubprocess.call(['ffmpeg.exe', 'input.wav'])", 'audio'),
                ("import subprocess as sp\ndef render(p):\n    ff = ['ffmpeg']; return sp.run(ff + ['-i', str(p), 'out.mp4'])", 'ffmpeg'),
            )
            for body, expected in cases:
                with self.subTest(body=body):
                    script.write_text(body, encoding='utf-8')
                    evidence = cli.identify(argv, medium=True)
                    self.assertEqual((evidence.category, evidence.activity, evidence.source, evidence.hint, evidence.readiness),
                                     ('heavy', expected, '范围未知', (), ''))
                    script.write_text(body + '\n# changed', encoding='utf-8')
                    self.assertNotEqual(cli.identify(argv).definition, evidence.definition)
            for body in (
                    '# import subprocess as sp; sp.run(["ffmpeg", "out.wav"])',
                    'print(\'import subprocess as sp; sp.run(["ffmpeg", "out.mp3"])\')',
                    'import fake as sp; sp.run(["ffmpeg"])',
                    'import subprocess as sp; sp = fake; sp.run(["ffmpeg"])',
                    'import subprocess as sp; sp.run = fake; sp.run(["ffmpeg"])',
                    'import subprocess as sp\ndef work(sp):\n    sp.run(["ffmpeg"])',
                    'import subprocess as sp; ff = ["ffmpeg"]; ff[0] = "other"; sp.run(ff + ["-i", p])',
                    'import subprocess as sp; ff = ["other"]; sp.run(ff + ["ffmpeg", "out.mp3"])',
                    'import subprocess as sp; sp.run(["ffmpeg"], executable="other")',
                    ' ' * 131073 + cases[0][0]):
                script.write_text(body, encoding='utf-8')
                entry = cli.identify(argv)
                self.assertEqual((entry.activity, entry.source, entry.hint), ('command', '范围未知', ()), body[:100])
            # 内联脚本同样只标注用途，不能降级或触发外发；交互让位协议优先。
            inline = cli.identify(['python', '-c', cases[0][0]], medium=True)
            self.assertEqual((inline.activity, inline.category, inline.source, inline.hint),
                             ('audio', 'heavy', '范围未知', ()))
            script.write_text(cases[0][0] + '\nturn = "AGENT_GUARD_TURN"', encoding='utf-8')
            self.assertEqual(cli.identify(argv).activity, 'interactive')
            spawn.assert_not_called()

    def test_model_summary_omits_wrapper_content_and_arguments(self):
        evidence = cli.identify(['python', '-c', 'import subprocess; subprocess.run(["go", "test", "opaque-value"])'])
        calls = []
        review = cli.scope.Review(evidence, lambda: True, lambda summary, _: calls.append(summary))
        with patch('guard_scope.threading.Thread') as thread:
            review.start('fixture-peer')
            thread.call_args.kwargs['target']()
        self.assertEqual(calls, [dict(tool='python', invocation=['go', 'test'], targets=1,
                                      candidates=[*cli.scope.PURPOSES, 'unknown'])])

    def test_unsafe_paths_are_rejected_before_stat(self):
        paths = (r'\\server\share\tool.mjs', r'\\?\C:\tool.mjs', r'\\.\C:\tool.mjs', r'C:tool.mjs',
                 r'\tool.mjs', r'a\..\tool.mjs', r'CON.mjs', r'folder. \tool.mjs', r'tool.mjs:stream.mjs')
        with patch.object(Path, 'lstat') as inspect_path:
            for path in paths:
                self.assertFalse(cli.identify(['node', '--no-warnings', path]).hint, path)
            inspect_path.assert_not_called()
        with (patch.object(cli.scope.ctypes.windll.kernel32, 'GetDriveTypeW', return_value=4),
              patch.object(Path, 'lstat') as inspect_path):
            self.assertFalse(cli.identify(['node', str(self.root / 'tool.mjs')]).hint)
            inspect_path.assert_not_called()

    def test_reparse_points_and_hard_links_are_not_opened(self):
        from types import SimpleNamespace

        directory = self.root / 'subdir'
        directory.mkdir()
        script = directory / 'wrapper.mjs'
        script.write_text("spawnSync('go', ['test'])", encoding='utf-8')
        real_lstat = Path.lstat
        for target, attributes, links in ((directory, 0x400, 1), (script, 0x400, 1), (script, 0, 2)):
            def lstat(path):
                info = real_lstat(path)
                if path == target:
                    return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size, st_nlink=links,
                                           st_file_attributes=attributes)
                return info

            with patch.object(Path, 'lstat', lstat), patch.object(Path, 'open') as open_path:
                self.assertFalse(cli.identify(['node', str(script)]).hint)
                open_path.assert_not_called()

    def test_empty_unsupported_or_oversized_entries_have_no_hint(self):
        script = self.root / 'too-large.mjs'
        script.write_bytes(b' ' * 131073)
        with chdir(self.root):
            for argv in (
                ['node', '--no-warnings'], ['node', '-e', "spawnSync('go', ['test'])"],
                ['node', '--no-warnings', str(script)], ['python', '-m', 'unsupported'],
                ['python', '-c', '  ', 'go', 'test'], ['python', '-c', 'subprocess.run([])', 'go', 'test'],
                ['python', '-c', '# subprocess.run(["go", "test"])'], ['python', '-c', 'subprocess.run(sys.argv[1:])'],
                ['python', '-c', 'print("go test")', 'go', 'test'], ['pwsh', '-EncodedCommand', 'fixture'],
                ['pwsh', '-Command', ''], ['pwsh', '-Command', 'Start-Process -FilePath ""'],
            ):
                self.assertFalse(cli.identify(argv).hint, argv)


if __name__ == '__main__':
    unittest.main()
