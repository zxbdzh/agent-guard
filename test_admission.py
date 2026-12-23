"""双名额的隔离回放；只用临时队列和模拟采样，不启动真实项目。"""
import io
import json
import os
import sys
import tempfile
import unittest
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
        return g.Ticket(kind, path=self.db, project=[name] if name else None, requester=self.sender)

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

    def small(self, name):
        return g.Ticket('medium:build', path=self.db, project=[name], activity='test',
                        requester=self.sender, small_test=True)

    def test_backlogged_medium_head_gets_one_fresh_stable_window(self):
        with patch('agent_guard.time.monotonic', lambda: self.t):
            active = self.start()
            head = g.Ticket('medium:build', path=self.db, project=['A'], activity='build')
            other = self.small('B')
            self.assertTrue(head.poll())
            self.assertTrue(other.poll())
            self.t, self.free = 900, 13.4
            active.close()
            self.assertTrue(head.poll())
            self.assertIsNone(self.advance(head, 970))  # 断档后先积累 15 秒读数，再观察 60 秒。
            self.assertIn('55/60', g.status(self.db)['tasks'][0]['waitReason'])
            self.t = 975
            self.assertTrue(other.poll())
            self.assertEqual(g.status(self.db)['readyTasks'], 1)
            self.assertFalse(head.poll())
            self.free = 20
            self.assertIsNone(self.advance(other, 1040))
            running, waiting = g.status(self.db)['tasks']
            self.assertTrue(running['soloMedium'])
            self.assertNotIn('pairWith', waiting)
            head.close()
            self.assertFalse(other.poll())

    def test_medium_solo_guards_and_short_dips(self):
        def replay(**changes):
            head = dict(kind='medium:build', activity='check', project=['A'], running=False, since=0, frontAt=0)
            head.update(changes)
            state = dict(queue=[head])
            for t in range(285, 361, 5):
                g.observe(state, [t, 55*t, 100*t, 12, {'0': [40*t, 100*t]}])
                if t < 360:
                    self.assertTrue(g.waiting_reason(state, head))
            return state, head

        for changes in ({'kind': 'build'}, {'kind': 'avd'}, {'service': True}, {'project': None},
                        {'activity': 'command'}, {'activity': 'package'}, {'since': 61}):
            self.assertTrue(g.waiting_reason(*replay(**changes)), changes)
        state, head = replay()
        self.assertFalse(g.waiting_reason(state, head))
        g.observe(state, [360.1, 19805, 36010, 11.99, {'0': [14404, 36010]}])
        self.assertTrue(g.waiting_reason(state, head))
        for idle, disk in ((54, 40), (55, 39), (55, None)):
            state, head = replay()
            g.observe(state, [365, 55*360 + 5*idle, 36500, 13, {} if disk is None else {'0': [14400+5*disk, 36500]}])
            self.assertTrue(g.waiting_reason(state, head))
        # 卡在恢复线附近时，短暂高于 14 GiB 的好读数也能计入中量单跑时间。
        state, head = replay(activity='test', smallTest=True)
        g.observe(state, [365, 55*365, 36500, 14.1, {'0': [14600, 36500]}])
        g.observe(state, [370, 55*370, 37000, 13.5, {'0': [14800, 37000]}])
        self.assertFalse(g.waiting_reason(state, head))

    def test_low_memory_test_waits_at_front_and_keeps_the_slot_exclusive(self):
        with patch('agent_guard.time.monotonic', lambda: self.t):
            first = self.start()
            self.free = 10
            test, other = self.small('A'), self.small('B')
            self.assertTrue(test.poll())
            self.assertTrue(other.poll())
            self.t = 400  # 等前项的时间不能当作独自等资源。
            first.close()
            self.assertIsNone(self.advance(test, 755))
            self.assertEqual(g.status(self.db)['readyTasks'], 0)
            self.assertIn('55/60', g.status(self.db)['tasks'][0]['waitReason'])
            self.t = 760
            self.assertTrue(other.poll())
            self.assertEqual(g.status(self.db)['readyTasks'], 1)
            self.assertFalse(test.poll())
            self.free = 20
            self.assertIsNone(self.advance(other, 850))
            row, waiting = g.status(self.db)['tasks']
            self.assertTrue(row['lowMemoryTest'])
            self.assertNotIn('pairWith', waiting)
            with self.assertRaises(ValueError):
                self.decide(other, test)
            test.close()
            self.assertFalse(other.poll())

    def test_low_memory_crosses_heavy_backlog_only_once(self):
        with patch('agent_guard.time.monotonic', lambda: self.t):
            self.free = 11
            first, second = self.ticket('A', 'go'), self.ticket('B', 'cargo')
            small, later = self.small('C'), self.small('D')
            for item in (first, second, small, later):
                self.assertTrue(item.poll())
            self.assertIsNone(self.advance(first, 360))
            status = g.status(self.db)
            self.assertEqual(status['readyTasks'], 1)
            self.assertEqual([q['waitReason'] == '' for q in status['tasks']], [False, False, True, False])
            self.assertTrue(later.poll())
            self.assertFalse(small.poll())
            self.t = 380
            small.close()
            self.assertIsNone(self.advance(later, 750))
            head, mid, tail = g.status(self.db)['tasks']
            self.assertEqual([row['ref'] for row in (head, mid, tail)], [first.id, second.id, later.id])
            self.assertEqual((head['aheadSeconds'], head['resourceSeconds']), (20, 730))
            first.close()
            self.assertIsNone(self.advance(later, 1110))
            self.free = 14
            self.assertEqual(self.advance(second, 1150), 1145)

    def test_low_memory_restarts_on_bad_or_missing_readings(self):
        with patch('agent_guard.time.monotonic', lambda: self.t):
            self.free = 10
            test = self.small('A')
            self.assertTrue(test.poll())
            self.assertIsNone(self.advance(test, 355))
            self.free = 9.99
            self.assertTrue(test.poll())  # 同一时刻更新内存，不能沿用旧资格。
            self.free = 10
            self.assertIsNone(self.advance(test, 415))
            self.disk = None
            self.assertTrue(test.poll())
            self.disk = 60
            self.assertIsNone(self.advance(test, 475))
            self.t = 490
            self.assertTrue(test.poll())
            self.assertEqual(self.advance(test, 570), 565)

    def test_dense_polling_in_both_memory_bands_preserves_the_sampling_window(self):
        for free in (11, 13.99):
            head = dict(kind='go', running=False, since=0, frontAt=0, project=['A'])
            test = dict(kind='medium:build', activity='test', smallTest=True, running=False, project=['B'])
            state = dict(queue=[head, test])
            # 很多等待者在两次采样之间轮询，不能让首个读数一直被覆盖，也不能提前放行。
            for i in range(3601):
                t = i / 10
                g.observe(state, [t, 60*t, 100*t, free, {'0': [50*t, 100*t]}])
                self.assertTrue(g.waiting_reason(state, head))
                if i < 3600:
                    self.assertTrue(g.waiting_reason(state, test))
            self.assertFalse(g.waiting_reason(state, test))
            g.observe(state, [360.1, 21606, 36010, 9.99, {'0': [18005, 36010]}])
            self.assertTrue(g.waiting_reason(state, test))

    def test_low_memory_rechecks_cpu_and_each_disk_before_yield(self):
        for cpu, disk in ((46, 60), (45, 61)):
            head = dict(kind='go', running=False, since=0, frontAt=0, project=['A'])
            test = dict(kind='medium:build', activity='test', smallTest=True, running=False, project=['B'])
            state = dict(queue=[head, test])
            for t in range(285, 361, 5):
                g.observe(state, [t, (100-cpu)*t, 100*t, 11, {'0': [95*t, 100*t], '1': [(100-disk)*t, 100*t]}])
            self.assertTrue(g.waiting_reason(state, test))
            self.assertNotIn('yielded', head)

    def test_low_memory_never_skips_a_barrier_or_an_earlier_test(self):
        with patch('agent_guard.time.monotonic', lambda: self.t):
            self.free = 11
            for blocker in (self.ticket('A', 'avd'), self.ticket('A', 'virtualbox'),
                            self.ticket(None, 'build'), self.ticket('B', 'go'),
                            self.ticket('A'), self.ticket('A', 'medium:build'),
                            g.Ticket('medium:build', path=self.db, project=['A'], service=True)):
                with self.subTest(kind=blocker.kind, project=blocker.project):
                    test = self.small('B')
                    self.assertTrue(blocker.poll())
                    self.assertIsNone(self.advance(test, self.t + 375))
                    self.assertEqual(g.status(self.db)['readyTasks'], 0)
                    blocker.close()
                    test.close()

    def test_low_memory_needs_a_single_explicit_test_not_a_medium_hint(self):
        for command in ('python -B -m unittest test_guard.Guard.test_queue', 'python -m pytest test_x.py::test_one',
                        'pytest -q test_x.py', 'node --test a.test.js', 'vitest run a.test.ts',
                        'pnpm exec vitest run one.test.ts', 'jest --runInBand one.test.js', 'go test ./one'):
            self.assertTrue(cli.small_test(command.split(), 'medium'), command)
        for command in ('npm test', 'node test_all.js', 'python -m unittest discover', 'pytest one.py two.py',
                        'vitest a.test.ts', 'node --test a?.js', 'npx tsc --noEmit', 'go test ./...',
                        'cargo test -p large', 'gradlew test', 'unknown test'):
            self.assertFalse(cli.small_test(command.split(), 'medium'), command)
        self.assertFalse(cli.small_test(['pytest', 'test_x.py'], 'heavy'))

    def test_only_this_pair_gets_two_slots(self):
        a, b, c = self.start(), self.ticket('B'), self.ticket('C')
        self.assertTrue(b.poll())
        self.decide(b, a)
        self.assertEqual(self.advance(b, 55), 50)
        self.assertIn('两个名额', c.poll())
        with patch('guard_panel.avd_status'), patch('guard_panel.job_usage', return_value={'processes': 1}):
            rows = g.status(self.db, panel=True)['tasks']
        self.assertEqual([r['state'] for r in rows], ['running','running','queued'])
        self.assertEqual(['job' in r for r in rows], [True,True,False])
        self.assertTrue(all('project' not in r and 'ref' not in r and 'requester' not in r for r in rows))
        self.free = 10
        self.assertIsNone(self.advance(c, 65))
        self.assertEqual(sum(r['state']=='running' for r in g.status(self.db)['tasks']), 2)
        a.close()
        self.decide(c, b)
        self.assertIsNone(self.advance(c, 90))
        self.free = 19
        self.assertIsNone(self.advance(c, 145))
        self.assertEqual(self.advance(c, 160), 155)

    def test_one_yield_and_no_repeated_allow(self):
        a, b, c, d = self.start(), self.ticket('B','go'), self.ticket('C'), self.ticket('D')
        self.assertIn('大任务', b.poll())
        self.assertTrue(c.poll())
        self.assertTrue(d.poll())
        self.decide(c, a)
        with self.assertRaises(ValueError):
            g.pair_request('allow', c.id, a.id, self.sender, self.db)
        self.assertEqual(self.advance(c, 60), 50)
        self.assertEqual([q['ref'] for q in g.status(self.db)['tasks']], [a.id,c.id,b.id,d.id])
        c.close()
        self.assertIn('让过一次', d.poll())
        with self.assertRaises(ValueError):
            self.decide(d, a)
        a.close()
        self.assertFalse(b.poll())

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
        self.decide(b, a)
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
        self.assertEqual(self.advance(b, 180), 175)

    def test_high_cpu_or_disk_cannot_fill_second_slot(self):
        for cpu, disk in ((45.1, 60), (45, 60.1)):
            self.t, self.cpu, self.disk = 0, cpu, disk
            a, b = self.start(), self.ticket('B')
            b.poll()
            self.decide(b, a)
            self.assertIsNone(self.advance(b, 85))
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
        self.decide(b, a)
        self.assertEqual(self.advance(b, 55), 50)
        self.assertIn('两个名额', c.poll())
        a.close()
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
        self.assertEqual(g.status(self.db)['tasks'][1]['pairWith'], a.id)
        self.decide(b, a)
        self.assertIsNone(self.advance(b, 45))
        self.t = 50
        with ThreadPoolExecutor(max_workers=2) as workers:
            reasons = list(workers.map(lambda q: q.poll(), (b, c)))
        self.assertFalse(reasons[0])
        self.assertTrue(reasons[1])
        self.assertEqual([q['state'] for q in g.status(self.db)['tasks']], ['running','running','queued'])

    def test_medium_waits_for_exit(self):
        with (patch('guard_cli.Ticket') as ticket, patch('guard_cli.wait_for_turn'),
              patch('guard_cli.inherited_slot', return_value=False),
              patch('guard_cli.cap_job', return_value=(None,1250)), patch('guard_cli.workspace', return_value=(Path.cwd().stat(),None)),
              patch('guard_cli.project_keys', return_value=None), patch('guard_cli.subprocess.Popen') as spawn,
              redirect_stderr(io.StringIO())):
            spawn.return_value.wait.return_value = 7
            self.assertEqual(cli.run([sys.executable,'-m','pytest','test_a.py'], medium=True), 7)
            spawn.return_value.wait.assert_called_once_with()
            self.assertTrue(ticket.call_args.args[0].startswith('medium:'))
            self.assertTrue(ticket.call_args.kwargs['small_test'])
            ticket.return_value.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
