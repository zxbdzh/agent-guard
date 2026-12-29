"""仅操作独立的临时队列，不改实际资源用量。"""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

import agent_guard as g
import guard_cli as cli
import guard_panel as panel


def point(t, load=20, free=20):
    return [t, t * (100 - load), t * 100, free]


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'guard.db'
        self.enterContext(patch('agent_guard.disks', return_value={}))
        self.argus = self.enterContext(patch('guard_argus.overview', side_effect=FileNotFoundError))
        self.enterContext(patch('guard_cli.project_keys', return_value=None))
        # 被正式门禁启动时也要模拟独立申请，不能借用测试进程本身的真实名额。
        self.enterContext(patch('guard_cli.inherited_slot', return_value=False))

    def test_only_continuous_healthy_samples_resume(self):
        state = {}
        for t in range(0, 16, 5):
            self.assertTrue(g.observe(state, point(t, 70)))
        self.assertEqual(state['cpu'], 70)
        for t in range(20, 50, 5):
            self.assertTrue(g.observe(state, [t, 450 + (t-15)*80, t*100, 16]))
        self.assertTrue(g.observe(state, [50, 3250, 5000, 7.99]))
        for t in range(55, 85, 5):
            self.assertTrue(g.observe(state, [t, 450 + (t-15)*80, t*100, 14]))
        self.assertFalse(g.observe(state, [85, 6050, 8500, 14]))
        self.assertTrue(g.observe(state, [85.1, 6058, 8510, 7.99]))
        self.assertTrue(g.observe(state, point(160)))
        self.assertNotIn('coolSince', state)

    def test_one_saturated_disk_and_continuous_recovery(self):
        state = {}
        for t in range(0, 51, 5):
            disks = {'0':[t*95, t*100], '1':[max(t-15, 0)*90, t*100]}
            reason = g.observe(state, point(t) + [disks])
            if t == 15:
                self.assertIn('磁盘', reason)
                self.assertEqual(state['disk'], 100)
            if t < 50:
                self.assertTrue(reason)
        self.assertFalse(reason)

    def test_memory_is_checked_even_when_cpu_is_cold(self):
        state = {}
        self.assertIn('内存', g.observe(state, point(0, free=7)))
        for t in range(5, 80, 5):
            self.assertTrue(g.observe(state, point(t, free=7.99)))
        for t in range(80, 110, 5):
            self.assertTrue(g.observe(state, point(t, free=15)))
        self.assertFalse(g.observe(state, point(110)))

    def test_out_of_order_sample_does_not_reset_recovery(self):
        def stamped(t, load=20, free=16, wall=None):
            idle = t * (100 - load) if t <= 15 else 80 * t - 750
            return [t, idle, t * 100, free, {}, t if wall is None else wall]
        state = {}
        for t in range(0, 20, 5):
            self.assertTrue(g.observe(state, stamped(t, load=70)))
        for t in range(20, 46, 5):
            self.assertTrue(g.observe(state, stamped(t)))
        self.assertEqual(state['coolSince'], 20)
        self.assertTrue(g.observe(state, stamped(44.99, wall=45)))
        self.assertEqual(state['samples'][-1][0], 45)
        self.assertEqual(state['coolSince'], 20)
        self.assertFalse(g.observe(state, stamped(50)))

    def test_wait_reason_lists_current_memory_and_disk_blockers(self):
        def stamped(t):
            return point(t, free=13) + [{'0': [t * 98.5, t * 100]}, t]

        state = {'held': True, 'diskHeld': True, 'queue': [dict(kind='avd', running=False)]}
        for t in range(0, 21, 5):
            reason = g.observe(state, stamped(t))
        self.assertIn('可用内存 13.0 GiB', reason)
        self.assertIn('磁盘已回落', reason)
        self.assertIn('连续稳定 30 秒', reason)

    def test_panel_reuses_only_fresh_argus_readings_outside_the_queue(self):
        def read():
            # 外部读取不占队列锁；普通 status 不再请求 Argus。
            self.assertEqual(g.status(self.db)['tasks'], [])
            return dict(cpu=dict(usagePercent=31), memory=dict(totalMiB=65536, availableMiB=21504),
                        sampleAgeSeconds=1, disks=[dict(activePercent=3), dict(activePercent=52)],
                        networkAdapters=['private'])

        self.argus.side_effect = read
        with patch('guard_panel.avd_status', return_value=None), patch('agent_guard.sample', return_value=point(20)) as sample:
            data = g.status(self.db, panel=True)
        self.assertEqual(sample.call_count, 1)  # 仅上面嵌套的普通 status 读取 Windows。
        g.disks.assert_not_called()
        self.assertEqual((data['source'], data['cpu'], data['disk']), ('Argus', 31, 52))
        self.assertEqual((data['totalGiB'], data['availableGiB']), (64, 21))
        self.assertNotIn('networkAdapters', data)
        self.assertIsNone(data['cpu15s'])
        self.assertIsNone(data['gate'])

    def test_panel_falls_back_when_argus_is_stale_incomplete_or_offline(self):
        base = dict(cpu=dict(usagePercent=30), memory=dict(totalMiB=65536, availableMiB=22000),
                    sampleAgeSeconds=1, disks=[dict(activePercent=19)])
        for bad in [dict(base, sampleAgeSeconds=7), dict(base, cpu=dict(usagePercent=True)),
                    dict(base, disks=[dict(activePercent=None)]), dict(base, disks=[]),
                    dict(base, disks=[dict(activePercent=float('nan'))]), {}, PermissionError(), TimeoutError()]:
            with self.subTest(bad=bad), patch('guard_panel.avd_status', return_value=None), \
                    patch('agent_guard.sample', return_value=point(8)):
                self.argus.side_effect = [bad]
                data = g.status(self.db, panel=True)
                self.assertEqual((data['source'], data['availableGiB']), ('Windows', 20))
                self.assertNotIn('cpu', data)
                self.assertNotIn('disk', data)

    def test_panel_does_not_advance_or_refresh_the_gate(self):
        with g.transaction(self.db) as state:
            state.update(samples=[point(0), point(15), point(20)], coolSince=15, cpu=20,
                         held=True, reason='等待恢复')
        with patch('agent_guard.sample', return_value=point(24)), \
             patch('guard_panel.avd_status', return_value=None) as avd:
            self.assertNotIn('gate', g.status(self.db))
            avd.assert_not_called()
            data = g.status(self.db, panel=True)
        self.assertEqual(data['gate'], dict(held=True, stableSeconds=5, sampleSeconds=15))
        self.assertEqual(data['limits']['cpuHigh'], 70)
        self.assertIsNone(data['avd'])
        with patch('agent_guard.sample', return_value=point(27)), patch('guard_panel.avd_status', return_value=None):
            stale = g.status(self.db, panel=True)
        self.assertIsNone(stale['gate'])
        self.assertIsNone(stale['cpu15s'])
        with g.transaction(self.db) as stored:
            self.assertEqual(stored, state)

    def test_panel_shows_app_label_not_device_or_package(self):
        item = dict(owner='t2', state='human', exclusive=False, display='12', queueSeconds=3, window=False)
        data = dict(avd='Agent35', running=True, tasks=[dict(item, packageName='private.app', appName='文件', device='private')])
        with patch.dict(os.environ, AGENT_GUARD_AVD='Agent35'), \
             patch('guard_panel.subprocess.check_output', return_value=json.dumps(data).encode()) as read:
            self.assertEqual(panel.avd_status()['tasks'], [dict(item, display=12, appName='文件')])
            self.assertEqual(read.call_args.args[0][-1], 'status')
            task = data['tasks'][0]
            task.update(state='queued', reason='等待本机资源：private.app')
            read.return_value = json.dumps(data).encode()
            self.assertEqual(panel.avd_status()['tasks'][0]['reason'], '等待本机资源')
            task.update(state='failed', reason='private.app')
            read.return_value = json.dumps(data).encode()
            self.assertNotIn('reason', panel.avd_status()['tasks'][0])
            task.update(reason='模拟器已退出，未知细节 private.app')
            data['tasks'].append(dict(item, packageName='private.app', state='queued', reason='应用已被占用'))
            read.return_value = json.dumps(data).encode()
            rows = panel.avd_status()['tasks']
            self.assertEqual(rows[1]['appName'], '文件')
            self.assertIn('模拟器已退出', rows[0]['reason'])
            self.assertNotIn('private', str(rows))
            task.update(appName='非法\n换行', packageName='com.android.settings')
            read.return_value = json.dumps(data).encode()
            self.assertEqual(panel.avd_status()['tasks'][0]['appName'], '设置')
            read.return_value = b'{"avd":"Agent35","running":false,"offline":true,"tasks":[]}'
            self.assertFalse(panel.avd_status()['running'])
            read.side_effect = subprocess.TimeoutExpired('status', 1.2)
            self.assertIsNone(panel.avd_status())

        with patch.dict(os.environ, clear=True):
            self.assertIsNone(panel.avd_status())
    def test_panel_reads_only_the_active_job_after_unlock(self):
        a, b = g.Ticket('go', path=self.db), g.Ticket('cargo', path=self.db)
        with patch('agent_guard.observe', return_value=''):
            self.assertEqual(a.poll(), '等待新的负载读数')
        with patch('agent_guard.sample', side_effect=[point(t) for t in (0, 5, 10, 15, 16)]):
            for _ in range(3):
                self.assertTrue(a.poll())
            self.assertFalse(a.poll())
            self.assertTrue(b.poll())

        def read_job(entry):
            # 补充数据源即使再次读队列也不应死锁。
            self.assertEqual(len(g.status(self.db)['tasks']), 2)
            self.assertEqual(entry['id'], a.id)
            return {'processes': 4}

        with patch('guard_panel.avd_status', return_value=None), patch('guard_panel.job_usage', read_job):
            running, waiting = g.status(self.db, panel=True)['tasks']
        self.assertEqual(running['job']['processes'], 4)
        self.assertNotIn('job', waiting)
        self.assertNotIn('job', g.status(self.db)['tasks'][0])

    def test_queue_and_cancel(self):
        a, b, c = [g.Ticket(k, path=self.db) for k in ('go', 'ninja', 'avd')]
        with patch('agent_guard.sample', side_effect=[point(t) for t in (0, 5, 10, 15, 16, 17, 18)]):
            self.assertTrue(a.poll())
            self.assertTrue(b.poll())
            self.assertTrue(c.poll())
            self.assertTrue(c.poll())
            self.assertFalse(a.poll())
            b.close()
            self.assertTrue(c.poll())
            a.close()
            self.assertFalse(c.poll())
        self.assertEqual([t['kind'] for t in g.status(self.db)['tasks']], ['avd'])
        c.close()
        self.assertFalse(g.status(self.db)['tasks'])

    def test_exited_launcher_and_pid_reuse(self):
        proc = subprocess.run([sys.executable, '-B', '-S', '-c',
            'import agent_guard as g,sys;g.Ticket("go",path=g.Path(sys.argv[1])).poll()',
            str(self.db)], cwd=Path(__file__).resolve().parent)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(g.status(self.db)['tasks'], [])
        t = g.Ticket('go', path=self.db)
        t.poll()
        with g.transaction(self.db) as s:
            s['queue'][0]['owners'][0][1] -= 1
        self.assertFalse(g.status(self.db)['tasks'])

    def test_wait_retries_only_transient_queue_lock(self):
        ticket = g.Ticket('go', path=self.db)
        # 让第二个连接真的遇到写锁，避免把其他 OperationalError 当成排队冲突。
        with g.transaction(self.db), self.assertRaises(cli.sqlite3.OperationalError) as busy:
            with g.transaction(self.db):
                self.fail('不应取得第二把写锁')
        with patch('guard_cli.time.sleep') as pause, patch.object(ticket, 'poll') as poll:
            poll.side_effect = [busy.exception, '']
            cli.wait_for_turn(ticket, None)
            pause.assert_called_once_with(2)
            for error, attempts in ((busy.exception, 3), (cli.sqlite3.OperationalError('other'), 1)):
                poll.reset_mock()
                poll.side_effect = error
                with self.assertRaises(cli.sqlite3.OperationalError):
                    cli.wait_for_turn(ticket, None)
                self.assertEqual(poll.call_count, attempts)

    def test_wait_retains_ticket_and_notifies_once(self):
        buf = io.StringIO()
        ticket = g.Ticket('go', path=self.db)
        ticket.started = 0
        ticket.diagnostic = '单跑预算 14.00 GiB，尚差 1.20 GiB'
        with (patch.object(ticket, 'poll', side_effect=['slot', 'slot', 'ram', 'ram', 'ram', '']),
              patch('guard_cli.time.monotonic', side_effect=[0, 300, 420, 600, 620]),
              patch('guard_cli.time.sleep'), redirect_stderr(buf)):
            cli.wait_for_turn(ticket, None)
        self.assertEqual(buf.getvalue().count('已满 5 分钟'), 1)
        self.assertEqual(buf.getvalue().count('已满 10 分钟'), 1)
        self.assertEqual(buf.getvalue().count(ticket.diagnostic), 1)
        with self.assertRaisesRegex(ValueError, '发起'):
            cli.wait_for_turn(ticket, [os.getpid(), 1])

    def test_service_returns_startup_slot_without_killing_service(self):
        self.enterContext(patch('guard_cli.workspace', return_value=(Path.cwd().stat(), None)))
        ticket = self.enterContext(patch('guard_cli.Ticket')).return_value
        ticket.review = None
        proc = self.enterContext(patch('guard_cli.subprocess.Popen')).return_value
        self.enterContext(patch('guard_cli.cap_job', return_value=(None, 1250)))
        self.enterContext(patch('guard_cli.wait_for_turn'))
        proc.poll.return_value = None
        def wait(timeout=None):
            if timeout is not None:
                self.assertEqual(timeout, 15)
                raise subprocess.TimeoutExpired('dev', 15)
            ticket.close.assert_called_once()
            return 9
        proc.wait.side_effect = wait
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(['run', '--service', '--', sys.executable, 'serve']), 9)
        proc.kill.assert_not_called()
        proc.terminate.assert_not_called()

    def test_recheck_parent_before_launch(self):
        self.enterContext(patch('guard_cli.workspace', return_value=(Path.cwd().stat(), None)))
        with patch('guard_cli.identity', side_effect=[[42, 12], None]), patch('guard_cli.Ticket') as ticket, \
             patch('guard_cli.wait_for_turn'), patch('guard_cli.subprocess.Popen') as spawn:
            with self.assertRaisesRegex(ValueError, '变化'):
                cli.run([sys.executable, '-V'])
            spawn.assert_not_called()
            ticket.return_value.close.assert_called_once()

    def test_workspace_change_never_spawns(self):
        here = Path.cwd().stat()
        with (patch('guard_cli.workspace', side_effect=[(here, b'original'), (here, b'new')]),
              patch('guard_cli.Ticket'), patch('guard_cli.wait_for_turn'),
              patch('guard_cli.subprocess.Popen') as spawn):
            with self.assertRaisesRegex(ValueError, 'HEAD'):
                cli.run([sys.executable, '-V'])
            spawn.assert_not_called()

    def test_detached_task_and_reconnect(self):
        t = g.Ticket('go', path=self.db)
        t.poll()
        with g.transaction(self.db) as s:
            q = s['queue'][0]
            q.update(running=True, runAt=t.started)
            q['owners'].append(g.identity(os.getpid()))
            q['owners'][0][1] -= 1
        self.assertTrue(g.status(self.db)['tasks'][0]['detached'])
        # 重查状态不重复下单；最后一个执行进程退出才释放。
        self.assertEqual(len(g.status(self.db)['tasks']), 1)
        with g.transaction(self.db) as s:
            s['queue'][0]['owners'][1][1] -= 1
        self.assertFalse(g.status(self.db)['tasks'])
        self.assertFalse(g.inherited_slot(t.id, False, path=self.db))

    def test_budget_worker_limits_preserve_smaller_values_and_opaque_arguments(self):
        self.assertEqual([g.worker_limit(free, 100, 0) for free in (31, 30, 20, 15)], [4, 3, 2, 1])
        self.assertEqual([g.worker_limit(48, 64, t) for t in (119, 120, 299, 300)], [4, 2, 2, 1])
        for command, count, expected in [
            ('go test -p=8 ./one -args -p=30', 2, 'go test -p=2 ./one -args -p=30'),
            ('cargo build --jobs=1', 2, 'cargo build --jobs=1'),
            ('cmake --build out --parallel 8', 3, 'cmake --build out --parallel 3'),
            ('ninja -j8', 1, 'ninja -j1'),
            ('gradle assemble', 2, 'gradle --no-daemon --max-workers=2 assemble'),
            ('pnpm exec vitest run', 1, 'pnpm exec vitest --maxWorkers=1 run'),
            ('wsl.exe -d Linux --exec cargo build', 1, 'wsl.exe -d Linux --exec cargo build --jobs 1'),
            ('wsl -e go build ./pkg', 2, 'wsl -e go build -p 2 ./pkg'),
        ]:
            with self.subTest(command=command):
                _, args, env = cli.plan(command.split(), {'RAYON_NUM_THREADS':'1'}, count)
                self.assertEqual(args, expected.split())
                self.assertEqual(env['GOMAXPROCS'], str(count))
                self.assertEqual(env['RAYON_NUM_THREADS'], '1')
        for cmd in (['wsl', '-e', 'bash', '-lc', 'cargo build'], ['wsl', 'go', 'build'],
                    ['wsl', '-e', 'cargo', 'build', '--jobs=8'], ['wsl', '-e', 'go', 'build', '-p', '8']):
            self.assertIsNone(cli.wsl_build(cmd))
            self.assertEqual(cli.plan(cmd, {}, 1)[1], cmd)

    def test_budget_launch_uses_admitted_cap_and_resolved_program(self):
        ticket = g.Ticket('go', path=self.db)
        def admit(item, parent):
            item.workers = 2
        with (patch('guard_cli.Ticket', return_value=ticket), patch('guard_cli.wait_for_turn', admit),
              patch('guard_cli.workspace', return_value=(Path.cwd().stat(), None)),
              patch('guard_cli.project_keys', return_value=None), patch('guard_cli.resolve', return_value=sys.executable),
              patch('guard_cli.inherited_slot', return_value=False), patch('guard_cli.cap_job', return_value=(None, 625)) as cap,
              patch('guard_cli.subprocess.Popen') as spawn, patch.object(ticket, 'track'),
              patch.dict(os.environ, GOMAXPROCS='8'), redirect_stderr(io.StringIO())):
            spawn.return_value.wait.return_value = 0
            self.assertEqual(cli.run(['go', 'build', '-p=6', './pkg']), 0)
            cap.assert_called_once_with(ticket.id, 2)
            self.assertEqual(spawn.call_args.args[0], [sys.executable, 'build', '-p=2', './pkg'])
            self.assertEqual(spawn.call_args.kwargs['env']['GOMAXPROCS'], '2')
        with patch('guard_cli.win') as win:
            win.GetActiveProcessorCount.return_value = 32
            win.CreateJobObjectW.return_value = 42
            self.assertEqual(cli.cap_job(ticket.id, 2)[1], 625)

    def test_limits_and_argument_boundaries(self):
        for command, expected in [
            (['go','test','-p=20','./one','-args','-p=50'], ['go','test','-p=4','./one','-args','-p=50']),
            (['go','build','./tool'], ['go','build','-p','4','./tool']),
            (['cargo','test','-j9','--','-j7'], ['cargo','test','-j4','--','-j7']),
            (['cargo','build','--jobs=1'], ['cargo','build','--jobs=1']),
            (['cmake','--build','out','--parallel','12'], ['cmake','--build','out','--parallel','4']),
            (['ninja','-j0'], ['ninja','-j4']),
            (['gradlew.bat','assemble'], ['gradlew.bat','--no-daemon','--max-workers=4','assemble']),
            (['vitest','run'], ['vitest','--maxWorkers=2','run']),
            (['pnpm','exec','vitest','run'], ['pnpm','exec','vitest','--maxWorkers=2','run']),
            (['npm','exec','--','jest','--maxWorkers=8'], ['npm','exec','--','jest','--maxWorkers=2']),
            (['pnpm','run','test'], ['pnpm','run','test']),
            (['jest','--runInBand'], ['jest','--runInBand']),
            (['node','build.js','a b'], ['node','build.js','a b'])]:
            with self.subTest(command=command):
                _, args, env = cli.plan(command, {'RAYON_NUM_THREADS':'1'})
                self.assertEqual(args, expected)
                self.assertEqual(env['RAYON_NUM_THREADS'], '1')
                self.assertEqual(env['CARGO_BUILD_JOBS'], '4')
        with self.assertRaises(ValueError):
            cli.plan(['cargo','build'], {'AGENT_GUARD_RUNNING':'1'})
        with self.assertRaises(ValueError):
            cli.validate(['npm.cmd', 'test & echo other'])


if __name__ == '__main__':
    unittest.main()
