"""Windows 本机任务队列。仅等待者采样，不保存命令原文、参数、设备凭据或工作目录。"""
import ctypes as c
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from datetime import date
import uuid
from contextlib import closing, contextmanager

import guard_usage

DB = Path(__file__).resolve().with_name('state') / 'guard.db'
WINDOW, RECOVERY, NOTICE = 15, 30, 300
FLEX_WINDOW, FLEX_TAIL = 40, 10
FIRST_FREE = 8  # 普通单跑和追加名额的预留；低内存特例只允许已验证的短检查。
LIGHT_RESERVE, SLOW_AFTER, DIAGNOSE = 4, 120, 600
STARTUP_HOLD, STARTUP_FREE = 12, 14
BUSY, COOL = 70, 60
PAIR_CPU, PAIR_DISK, PAIR_FREE = 45, 60, 18
LIGHT_PAIR_FREE, FOURTH_FREE = 14, 20
MAX_TASKS = 4
DISK_BUSY, DISK_COOL = 95, 80
win = c.WinDLL('kernel32', use_last_error=True)
win.OpenProcess.restype = c.c_void_p
win.CreateJobObjectW.restype = c.c_void_p
win.OpenJobObjectW.restype = c.c_void_p


def check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


def identity(pid):
    # PID 会复用；不能把上轮启动留下的占位算到新进程头上。
    handle = c.c_void_p(win.OpenProcess(0x1000 | 0x100000, False, pid))
    if not handle:
        if c.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: 进程已不存在
            return None
        raise c.WinError(c.get_last_error())
    try:
        if win.WaitForSingleObject(handle, 0) == 0:
            return None
        times = [c.c_uint64() for _ in range(4)]
        check(win.GetProcessTimes(handle, *(c.byref(t) for t in times)))
        return [pid, times[0].value]
    finally:
        win.CloseHandle(handle)


class DiskCounter(c.Structure):
    # PDH_RAW_COUNTER_ITEM_W（64 位）：按磁盘读取空闲时间，不能用多块盘的平均值掩盖单盘繁忙。
    _fields_ = [('name', c.c_wchar_p), ('status', c.c_uint32), ('stamp', c.c_uint32 * 2),
                ('idle', c.c_longlong), ('total', c.c_longlong), ('count', c.c_uint32)]


def disks():
    pdh = c.WinDLL('pdh')
    query, counter = c.c_void_p(), c.c_void_p()
    if pdh.PdhOpenQueryW(None, None, c.byref(query)):
        return {}
    try:
        if (pdh.PdhAddEnglishCounterW(query, r'\PhysicalDisk(*)\% Idle Time', None, c.byref(counter))
                or pdh.PdhCollectQueryData(query)):
            return {}
        buf = (DiskCounter * 128)()
        size, count = c.c_uint32(c.sizeof(buf)), c.c_uint32()
        if pdh.PdhGetRawCounterArrayW(counter, c.byref(size), c.byref(count), buf):
            return {}
        return {d.name.split()[0]: [d.idle, d.total] for d in buf[:count.value]
                if d.name and d.name[0].isdigit() and d.status in (0, 1)}
    finally:
        pdh.PdhCloseQuery(query)


def memory():
    # MEMORYSTATUSEX 前两个 DWORD 之后是总量和可用物理内存。
    mem = (c.c_uint64 * 8)()
    mem[0] = c.sizeof(mem)
    check(win.GlobalMemoryStatusEx(c.byref(mem)))
    return mem[1] / 2**30, mem[2] / 2**30


def paging():
    """页读写是累计页数，压缩进程是字节。不可用时禁止走放宽路径，不用零补缺。"""
    query = c.c_void_p()
    try:
        pdh = c.WinDLL('pdh')
        if pdh.PdhOpenQueryW(None, None, c.byref(query)):
            return None
        counters = []
        for path in (r'\Memory\Pages Input/sec', r'\Memory\Pages Output/sec',
                     r'\Process(Memory Compression)\Working Set - Private'):
            handle = c.c_void_p()
            if pdh.PdhAddEnglishCounterW(query, path, None, c.byref(handle)):
                break
            counters.append(handle)
        if len(counters) < 2 or pdh.PdhCollectQueryData(query):
            return None
        values = []
        for handle in counters:
            raw = guard_usage.RawCounter()
            if pdh.PdhGetRawCounterValue(handle, None, c.byref(raw)) or raw.status not in (0, 1) or raw.value < 0:
                break
            values.append(raw.value)
        return values if len(values) >= 2 else None
    except (AttributeError, OSError):
        return None
    finally:
        if query:
            pdh.PdhCloseQuery(query)


def update_pressure(state, history, complete):
    """普通程序加载 DLL 也会读页；结合写出或压缩增长判定压力。"""
    now = history[-1][0]
    pages = [p[7] if len(p) > 7 else None for p in history]
    measurable = complete and all(pages) and all(
        a[0] <= b[0] and a[1] <= b[1] for a, b in zip(pages, pages[1:]))
    state.pop('paging', None)
    if not measurable:
        state.pop('calmSince', None)
        return
    dt = now - history[0][0]
    start, end = pages[0], pages[-1]
    reads, writes = [(end[i]-start[i])/dt for i in range(2)]
    growth = ((end[2]-start[2])/2**20/dt if all(len(p) > 2 for p in pages) else None)
    state['paging'] = dict(inputPagesPerSec=round(reads), outputPagesPerSec=round(writes),
                           compressedMiBPerSec=round(growth, 1) if growth is not None else None)
    if reads >= 1024 and (writes >= 1024 or (growth is not None and growth >= 16)):
        state['pagingHeld'] = True
    if (not state['backfillLoad'] or listener_busy(state) or reads >= 1024 and writes >= 256
            or writes >= 1024 or (growth is not None and growth >= 8)):
        state.pop('calmSince', None)
    elif now - state.setdefault('calmSince', now) >= RECOVERY:
        state.pop('pagingHeld', None)
        state.pop('loadRecovery', None)


def sample():
    # 同一张采样票据同时记录单调时钟和墙上时间：前者算窗口，后者区分重启与并发旧票据。
    now, wall = time.monotonic(), time.time()
    physical, free = memory()
    idle, kernel, user = c.c_uint64(), c.c_uint64(), c.c_uint64()
    check(win.GetSystemTimes(c.byref(idle), c.byref(kernel), c.byref(user)))
    return [now, idle.value, kernel.value + user.value, free, wall, physical]


def head_waiter(state):
    queue = state.get('queue')
    if queue and not queue[0]['running'] and 'frontAt' in queue[0]:
        return queue[0]


def is_startup(item):
    return item.get('service') or item.get('activity') == 'dev' or item.get('kind') in EXCLUSIVE


def first_gate(state):
    queue = state.get('queue')
    if queue and is_startup(queue[0]):
        return state, STARTUP_HOLD, STARTUP_FREE
    return state.get('ordinary', state), FIRST_FREE, FIRST_FREE


def recovery_sample(head, now, cpu, free, disk):
    # 只给没有运行项时的队首记时，不向下一项或第二名额传递恢复资格。
    points = head.setdefault('recoveryPoints', [])
    if points and not 0 < now - points[-1][0] <= 6:
        points.clear()
        head['lastBreak'] = '采样中断'
    minimum = STARTUP_FREE if is_startup(head) else FIRST_FREE
    if free < minimum or cpu is None or disk is None or disk > DISK_COOL or cpu >= BUSY:
        if points:
            head['lastBreak'] = (f'内存低于 {minimum} GB' if free < minimum else
                                 '读数不全' if cpu is None or disk is None else
                                 f'磁盘 {disk:.1f}%' if disk > DISK_COOL else f'CPU {cpu:.1f}%')
        points.clear()
        return
    if points and points[-1][1] and cpu > COOL:
        head['lastBreak'] = f'CPU {cpu:.1f}%'
    points.append([now, cpu <= COOL])
    while len(points) > 1 and points[1][0] <= now - FLEX_WINDOW:
        points.pop(0)


def recovery_progress(item, end):
    points = item.get('recoveryPoints')
    if not points or points[-1][0] != end:
        return None
    # 按相邻采样的真实时间差计时，不能按轮询次数累加；最后一段必须仍在恢复线内。
    start = max(points[0][0], end - FLEX_WINDOW)
    good = tail = 0
    for (t, ok), (until, _) in zip(points, points[1:]):
        if ok:
            seconds = until - max(t, start)
            good += seconds
            tail += seconds
        else:
            tail = 0
    if not points[-1][1]:
        tail = 0
    eligible = end - item['since'] >= NOTICE
    return dict(windowSeconds=int(end-start), goodSeconds=int(good), tailSeconds=int(tail),
                eligible=eligible, ready=eligible and end-start >= FLEX_WINDOW and good >= RECOVERY and tail >= FLEX_TAIL)


def memory_reason(free, high):
    if free < FIRST_FREE:
        return f'可用内存低于 {FIRST_FREE} GiB，普通任务等待，轻量检查需单独核验'
    if round(free, 1) >= high:  # 不能把 13.99 显示成已经达到 14。
        return f'可用内存低于 {high} GiB'
    return f'可用内存 {free:.1f} GiB，需 ≥ {high} GiB'


def update_gate(gate, low, high, elapsed, now, cpu, free, disk):
    if disk is not None and disk >= DISK_BUSY:
        gate['diskHeld'] = True
    if free < low or (cpu is not None and cpu >= BUSY) or gate.get('diskHeld'):
        gate['held'] = True
    stable_disk = not gate.get('diskHeld') or (disk is not None and disk <= DISK_COOL)
    if cpu is None or free < high or cpu > COOL or not stable_disk:
        gate.pop('coolSince', None)
    elif gate.get('held'):
        if now - gate.setdefault('coolSince', now) >= RECOVERY:
            gate['held'] = False
            gate['diskHeld'] = False
            gate.pop('coolSince', None)
    reason = ''
    if free < low or (free < high and not gate.get('held')):
        reason = memory_reason(free, high)
    elif cpu is None:
        reason = f'正在采样 CPU（{int(elapsed)}/{WINDOW} 秒）'
    elif cpu >= BUSY:
        reason = f'CPU {WINDOW} 秒均值 {cpu:.1f}%'
    elif gate.get('held') or gate.get('diskHeld'):
        blockers = []
        if free < high:
            blockers.append(memory_reason(free, high))
        if cpu > COOL:
            blockers.append(f'CPU {cpu:.1f}%，需 ≤{COOL}%')
        if gate.get('diskHeld'):
            if disk is None:
                blockers.append('磁盘计数暂不可用')
            elif disk > DISK_COOL:
                blockers.append(f'磁盘忙碌 {disk:.1f}%，需 ≤{DISK_COOL}%')
            else:
                blockers.append('磁盘已回落')
        if blockers:
            reason = '；'.join(blockers) + f'，连续稳定 {RECOVERY} 秒后恢复'
        else:
            reason = f'等待可用内存 ≥ {high} GiB 且 CPU ≤ {COOL}% 连续稳定 {RECOVERY} 秒'
    gate['reason'] = reason


def observe(state, point):
    now, idle, total, free = point[:4]
    history = state.setdefault('samples', [])
    head = head_waiter(state)
    # 原状态仍供启动和第二名额使用。两套保护共用读数，换队首时不互借恢复时间。
    if 'ordinary' not in state:
        state['ordinary'] = {k: state[k] for k in ('held', 'diskHeld', 'reason') if k in state}
    gates = ((state, STARTUP_HOLD, STARTUP_FREE), (state['ordinary'], FIRST_FREE, FIRST_FREE))
    active, _, minimum = first_gate(state)
    if history:
        delta = now - history[-1][0]
        if delta < 0:
            # 单调时钟倒退且墙上时间未前进，说明是并发旧票据；只丢弃它，保留恢复窗口。
            previous_wall = history[-1][5] if len(history[-1]) > 5 else None
            current_wall = point[5] if len(point) > 5 else None
            if current_wall is not None and previous_wall is not None and current_wall <= previous_wall:
                return active.get('reason', '')
        if not 0 <= delta <= 6:
            # 重启、睡眠或采样中断都不能沿用旧窗口。
            history.clear()
            state.pop('pairSince', None)
            state.pop('lightPairSince', None)
            state.pop('slotSince20', None)
            for gate, _, _ in gates:
                gate.pop('coolSince', None)
    if history and now - history[-1][0] < 0.5:
        # 多人轮询时复用采样点；反复替换最后一点会让整个队列始终攒不够 15 秒。
        # 不挪动时间窗，但保留合并期间的最低余量，否则已暂停的第二名额还在显示旧读数。
        history[-1][3] = min(history[-1][3], free)
        missing = (len(point) < 5 or not point[4] or len(history[-1]) < 5
                   or point[4].keys() != history[-1][4].keys())
        # 只有启动项等内存时，任一次回到启动线都应停止让行。普通队首不受启动线影响。
        if missing or listener_busy(state) or (len(point) > 7 and not point[7]):
            state.pop('calmSince', None)
        if missing or (head and is_startup(head) and free >= STARTUP_FREE):
            state['backfillLoad'] = False
        pressure = free <= .20 * state.get('totalGiB', 0)
        if missing or pressure or free < PAIR_FREE:
            state.pop('pairSince', None)
        if missing or pressure or free < LIGHT_PAIR_FREE:
            state.pop('lightPairSince', None)
        if missing or pressure or free < FOURTH_FREE:
            state.pop('slotSince20', None)
        if head and head.get('recoveryPoints') and (missing or free < minimum):
            head.pop('recoveryPoints')
            head['lastBreak'] = f'内存低于 {minimum} GB' if free < minimum else '磁盘读数不全'
        for gate, low, high in gates:
            if free < high:
                gate.pop('coolSince', None)
                if free < low:
                    gate['held'] = True
                gate['reason'] = memory_reason(free, high)
        return active['reason']
    history.append(point)
    if len(point) > 6:
        state['totalGiB'] = point[6]
    while len(history) > 1 and now - history[1][0] >= WINDOW:
        history.pop(0)
    start, old_idle, old_total, _ = history[0][:4]
    disk = None
    complete = False
    if now - start >= WINDOW and len(point) > 4 and len(history[0]) > 4:
        previous = history[0][4]
        complete = bool(previous) and all(len(p) > 4 and p[4].keys() == previous.keys() for p in history)
        for key, (rest, ticks) in point[4].items():
            if key in previous:
                a, b = previous[key]
                if ticks > b and 0 <= rest - a <= ticks - b:
                    disk = max(disk or 0, 100 * (1 - (rest-a) / (ticks-b)))
                else:
                    complete = False
    state['disk'] = round(disk, 1) if disk is not None else None
    cpu = None
    if now - start >= WINDOW and total > old_total:
        # GetSystemTimes 的 kernel 已含 idle。
        cpu = 100 * (1 - (idle - old_idle) / (total - old_total))
        if not 0 <= cpu <= 100:
            cpu = None
    state['cpu'] = round(cpu, 1) if cpu is not None else None
    # 用未取整的负载判断单跑，避免把刚越线的值当成达标。
    state['backfillLoad'] = (complete and disk is not None and disk <= DISK_COOL
                             and cpu is not None and cpu <= COOL)
    # 内存特例不能缩短已触发的 CPU、磁盘恢复窗口。
    if (cpu is not None and cpu >= BUSY) or (disk is not None and disk >= DISK_BUSY):
        state['loadRecovery'] = True
    update_pressure(state, history, complete and now - start >= WINDOW)
    for gate, low, high in gates:
        update_gate(gate, low, high, now - start, now, cpu, free, disk)
    if head and active.get('held'):
        recovery_sample(head, now, cpu, free, disk if complete else None)
    # 放行与展示分开：缺盘、计数回退、超线都不能沿用上一段的稳定时间。
    stable = (not listener_busy(state) and not state.get('pagingHeld') and not state['reason']
              and free > .20 * state.get('totalGiB', 0) and complete and disk is not None
              and disk <= PAIR_DISK and cpu is not None and cpu <= PAIR_CPU)
    for key, minimum in (('pairSince', PAIR_FREE), ('lightPairSince', LIGHT_PAIR_FREE),
                         ('slotSince20', FOURTH_FREE)):
        if stable and free >= minimum:
            state.setdefault(key, now)
        else:
            state.pop(key, None)
    return active['reason']


def job_name(ticket_id):
    return 'Local\\AgentGuard-' + ticket_id


def inherited_slot(ticket_id, medium, path=DB):
    # 环境变量会被转发或残留；还要核对排队记录和当前进程真实所属的 Windows 作业。
    if not re.fullmatch('[a-f0-9]{32}', ticket_id):
        raise ValueError('受管标记无效，请从原终端检查任务')
    with transaction(path) as state:
        item = next((q for q in state['queue'] if q.get('job', q['id']) == ticket_id and q['running']), None)
        if item is None:
            return False  # 中量服务早已归还名额，后续构建需要重新排队。
        job = c.c_void_p(win.OpenJobObjectW(4, False, job_name(ticket_id)))
        check(job)
        try:
            member = c.c_int()
            check(win.IsProcessInJob(c.c_void_p(-1), job, c.byref(member)))
            if not member.value:
                raise ValueError('不是原受管进程树，不得复用名额')
            if item['kind'].startswith('medium:') and not medium:
                raise ValueError('中量启动窗口不能承载重任务，请改由最外层申请重任务')
            return True
        finally:
            win.CloseHandle(job)


@contextmanager
def transaction(path, *, schedule=False, incoming=None):
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        if schedule:
            # 只在本轮决策使用，不能把历史快照或旧运行项的内存写入队列。
            history, growth = guard_usage.snapshot(path, db, incoming, win, job_name)
        # 检查、入队与放行必须在同一写事务中，防止多个会话同时看到空位。
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS guard(id INTEGER PRIMARY KEY, data TEXT NOT NULL)')
        row = db.execute('SELECT data FROM guard WHERE id=1').fetchone()
        state = json.loads(row[0]) if row else {'queue': []}
        live_queue = []
        for item in state['queue']:
            if any(identity(owner[0]) == owner for owner in item['owners'] if owner):
                live_queue.append(item)
            elif item.get('running'):
                _record_recognition(state, item)
        state['queue'] = live_queue
        # 服务归还名额后单独记载。启动器退出或 PID 被复用时清掉旧状态。
        for key, service in list(state.get('listeners', {}).items()):
            pid = service['launcher'][0]
            if identity(pid) != service['launcher']:
                del state['listeners'][key]
        if schedule:
            state.update(_history=history, _growth=growth)
        yield state
        if schedule:
            del state['_history'], state['_growth']
        data = json.dumps(state, separators=(',', ':'))
        if not row or row[0] != data:
            db.execute('INSERT OR REPLACE INTO guard VALUES (1, ?)', (data,))


def owner_label(value):
    return value if re.fullmatch(r't[a-z0-9]{1,16}|pid:[0-9]{1,10}', value or '') else f'pid:{os.getpid()}'


EXCLUSIVE = ('avd', 'virtualbox')

def listener_busy(state):
    return any(item['busy'] for item in state.get('listeners', {}).values())


def category(item):
    if item['kind'] in EXCLUSIVE:
        return 'exclusive'
    if item.get('service'):
        return 'service'
    return 'medium' if item['kind'].startswith('medium:') else 'heavy'


RECOGNITION_BUCKETS = ('local', 'ai', 'unknown')
AI_VERIFIED = ('模型建议，已核实单项目检查', '模型建议，已核实构建入口')
UNKNOWN_PROJECT = '项目未核实'
UNKNOWN_COMMAND = '命令未识别'
UNKNOWN_LIMIT = 100
UNKNOWN_COMMAND_ACTIONS = {
    'python': ('<脚本>.py', '-m pytest', '-m unittest', '-m ruff'), 'node': ('<脚本>.js', '--test'),
    'ruff': ('check',),
    'pwsh': ('<脚本>.ps1',), 'cmd': (), 'bash': (), 'sh': (), 'wsl': (),
    **dict.fromkeys(('npm', 'pnpm', 'yarn', 'bun'), ('run', 'exec', 'test')),
    'npx': (), 'go': ('build', 'test', 'vet', 'run', 'tool mygo dev'),
    'cargo': ('build', 'test', 'check', 'clippy', 'run'), 'gradle': (),
    'dotnet': ('build', 'test', 'run', 'publish'), 'cmake': ('--build',), 'ninja': (),
    'pytest': (), 'vitest': ('run',), 'jest': (), 'tsc': ('--noEmit',), 'vue-tsc': ('--noEmit',),
    'svelte-check': (), 'vite': ('build',), 'electron-builder': (), 'pyinstaller': (),
    'eslint': (), 'prettier': ('--check',), 'git': ('commit', 'status', 'diff'),
}
_UNKNOWN_COMMANDS = {UNKNOWN_COMMAND, *UNKNOWN_COMMAND_ACTIONS,
                     *(f'{tool} {action}' for tool, actions in UNKNOWN_COMMAND_ACTIONS.items() for action in actions)}
_NO_AI_HINT = '无安全线索，未调用'
_UNKNOWN_AI_STATE = '复核状态未确认'
_AI_HISTORY = {
    '正在识别用途': '尚未取得复核结果',
    '没有可复核的调度冲突': '等待复核条件，未调用',
    '排队条件已变化': '排队条件已变化，未采用结果',
    '入口或范围已变化': '入口或范围已变化，未采用结果',
    '未接入识别适配器': '未接入适配器，未调用模型',
    '识别未开启或配置未核实': '未启用或配置未核实，未调用模型',
    **{status: status for status in ('识别服务不可用', '识别服务认证失败', '未能确定用途',
                                      '回复格式无效', '识别失败', '配置已变化', '识别超时')},
    **{f'建议为{purpose}，未改变调度': f'仅建议用途：{purpose}'
       for purpose in ('测试', '检查', '构建', '打包', '开发服务')},
}
_UNKNOWN_AI = {_NO_AI_HINT, _UNKNOWN_AI_STATE, *_AI_HISTORY.values()}
_UNKNOWN_REASONS = {
    'audio': '识别到音频处理，脚本的实际工作量未核实',
    'image': '识别到图像处理，脚本的实际工作量未核实',
    'ffmpeg': '识别到媒体处理，脚本的实际工作量未核实',
    'wsl': 'WSL 或其包装入口的执行范围未核实',
    'Git 钩子待核实': 'Git 提交可能执行钩子，工作量未核实',
    '多步构建与测试': '识别到构建和测试，按重任务单跑',
    '多步脚本': '识别到串联操作，按最重步骤单跑',
    'Ruff 目标待核实': '识别到 Ruff 检查，文件、参数或配置未核实',
    'Ruff 目标不存在': '识别到 Ruff 检查，但指定的目标文件不存在',
    '脚本打包': '识别到压缩包写入，输出范围未核实',
    '多目标验收': '识别到本地验收函数和多个目标，未核实全部执行范围',
    '模型建议，范围未核实': '用途建议不足以核实执行范围',
    '自定义检查待识别': '自定义检查入口尚未复核，执行范围未核实',
    '自定义构建待识别': '自定义构建入口尚未复核，执行范围未核实',
    '脚本用途待核实': '脚本线索不足以核实执行范围',
    'no-hint': '本地规则无法核实执行范围，且无安全复核线索',
    'unverified': '本地规则及复核均未能核实执行范围',
}
_UNKNOWN_FIELDS = {'project', 'at', 'command', 'reason', 'ai'}


def known_scope(item):
    if item.get('kind') == 'wsl':
        return False
    # 统计与调度沿用同一份范围依据；用途建议本身不代表核实了工作量。
    return item.get('source') in ('命令范围', '指定包检查', '单项目类型检查', '完整构建或打包', '单步局部测试',
                                  '单插件加载检查', '已核实插件验收', '指定文件检查', '指定文件测试', '已核实 Git 操作', *AI_VERIFIED)


def _clean_recognition_days(days, today):
    kept = {}
    if not isinstance(days, dict):
        return kept
    for key, counts in days.items():
        if not isinstance(key, str) or not isinstance(counts, dict):
            continue
        try:
            day = date.fromisoformat(key)
        except ValueError:
            continue
        if day.isoformat() != key or not 0 <= (today - day).days < 14:
            continue
        # 不把损坏的部分计数当成有效样本，也不沿用未知字段。
        if all(type(counts.get(k)) is int and 0 <= counts[k] < 2**40 for k in RECOGNITION_BUCKETS):
            kept[key] = {k: counts[k] for k in RECOGNITION_BUCKETS}
    return kept


def recognition_summary(days, today=None):
    """近 14 个本机日历日的范围统计；today 是本机日期。"""
    valid = _clean_recognition_days(days, today or date.today())
    counts = {k: sum(row[k] for row in valid.values()) for k in RECOGNITION_BUCKETS}
    return dict(total=sum(counts.values()), **counts)


def _safe_project_name(name):
    # 只接受已核实项目传入的短名；明显像路径、账号或凭据的名字也不留存。
    return (type(name) is str and len(name) <= 48 and (name == UNKNOWN_PROJECT or (
        re.fullmatch(r'[\w-]+(?:[. ][\w-]+)*', name) and any(ch.isalpha() for ch in name)
        and not re.search(r'(?i)[a-z0-9]{20,}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}'
                          r'|(?:^|[_. -])(?:pass(?:word|wd)|secret|token|api[-_]?key)(?:$|[_. -])'
                          r'|^(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-)', name))))


def _unknown_time(value):
    return type(value) is int and 0 <= value <= 253402300799  # UTC 年份不超过 9999。


def valid_task_id(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{12}', value) is not None


def unknown_records(items):
    """校验本机设置读取的历史，只返回最多 100 条脱敏记录（保留归还顺序）。"""
    if type(items) is not list:
        return []
    records = []
    for row in items:
        if (type(row) is dict and _unknown_time(row.get('at'))
                and (row.keys() == _UNKNOWN_FIELDS or
                     (row.keys() == _UNKNOWN_FIELDS | {'taskId'} and valid_task_id(row['taskId'])))
                and _safe_project_name(row['project'])
                and type(row['command']) is str and row['command'] in _UNKNOWN_COMMANDS
                and type(row['reason']) is str and row['reason'] in _UNKNOWN_REASONS.values()
                and type(row['ai']) is str and row['ai'] in _UNKNOWN_AI):
            records.append(row.copy())
            if len(records) == UNKNOWN_LIMIT:
                break
    return records

def _record_recognition(state, item):
    # 只在移除已放行申请的同一事务计一次，轮询、未放行取消和重复关闭都不计。
    source = item.get('source')
    if not isinstance(source, str) or not source or item.get('kind') in EXCLUSIVE:
        return
    bucket = 'unknown'
    if known_scope(item):
        bucket = 'ai' if source in AI_VERIFIED else 'local'
    today = date.today()
    days = _clean_recognition_days(state.get('recognitionDays'), today)
    counts = days.setdefault(today.isoformat(), dict.fromkeys(RECOGNITION_BUCKETS, 0))
    counts[bucket] += 1
    state['recognitionDays'] = days
    at = item.get('admittedAt')
    if bucket != 'unknown' or not _unknown_time(at):
        return  # 旧票据没有墙钟放行时间；只沿用原有计数，不补造历史。
    project, command = item.get('historyProject'), item.get('historyCommand')
    ai_reason = item.get('aiReason')
    # 只报告原队列已观察到的复核状态，不能从候选线索或已排队推断模型调用成功。
    if type(ai_reason) is str:
        ai = _AI_HISTORY.get(ai_reason, _UNKNOWN_AI_STATE)
    else:
        local_only = source in ('范围未知', '多步构建与测试', '多步脚本', '脚本打包', '多目标验收',
                                'Ruff 目标待核实', 'Ruff 目标不存在', 'Git 钩子待核实')
        ai = _NO_AI_HINT if ai_reason is None and local_only else _UNKNOWN_AI_STATE
    fallback = 'no-hint' if ai == _NO_AI_HINT else 'unverified'
    activity = item.get('activity')
    key = activity if activity in ('audio', 'image', 'ffmpeg') else source
    reason = _UNKNOWN_REASONS.get('wsl' if item.get('kind') == 'wsl' else key, _UNKNOWN_REASONS[fallback])
    record = dict(project=project if _safe_project_name(project) else UNKNOWN_PROJECT, at=at,
                  command=command if type(command) is str and command in _UNKNOWN_COMMANDS else UNKNOWN_COMMAND,
                  reason=reason, ai=ai)
    if valid_task_id(item.get('taskId')):
        record['taskId'] = item['taskId']
    previous = state.get('unknownTasks')
    # 归还时最多检查一页旧记录；畸形历史不能在调度事务里拉长清理时间。
    kept = unknown_records(previous[:UNKNOWN_LIMIT]) if type(previous) is list else []
    state['unknownTasks'] = [record, *kept[:UNKNOWN_LIMIT - 1]]

def conflict(active, item):
    if active.get('historyFirst'):
        return '历史负载较低的任务正在单跑'
    if active.get('soloMedium'):
        return '队首等内存时放行的中量任务须单独运行'
    if active.get('lowMemoryTest'):
        return '低内存放行的局部测试须单独运行'
    if 'exclusive' in (category(active), category(item)):
        return '虚拟机启动期间单独运行'
    if is_startup(active) or is_startup(item):
        return '服务启动期间单独运行'
    if any(q.get('activity') in ('dev-build', 'rebuild') for q in (active, item)):
        return '开发编译期间单独运行'
    if any(q.get('activity') == 'git-commit' for q in (active, item)):
        return 'Git 提交及钩子单独运行'
    if not active.get('project'):
        return '运行项和本项归属不明，单独运行' if not item.get('project') else '运行项归属不明，单独运行'
    if not item.get('project'):
        return '本项归属不明，单独运行'
    if set(active['project']).intersection(item['project']):
        return '同一项目不能同时跑'
    for q, name in ((active, '运行项'), (item, '本项')):
        if not known_scope(q):
            return name + '范围未知，单独运行'
    if category(active) == category(item) == 'heavy':
        return '已有一个大任务在跑'
    return ''


def candidate(queue, state=None):
    running = [q for q in queue if q['running']]
    waiting = [q for q in queue if not q['running']]
    if not waiting or len(running) >= MAX_TASKS:
        return None, None
    first = waiting[0]
    if not running:
        return first, []
    # 只跳过确定有项目或重任务冲突的连续申请。资源、历史或答复不足不构成让行。
    busy = {key for q in running for key in q.get('project') or ()}
    heavy = any(category(q) == 'heavy' for q in running)
    skipped = set()
    for index, item in enumerate(waiting):
        project = item.get('project')
        if (not project or not known_scope(item) or is_startup(item)
                or item.get('activity') in ('dev-build', 'rebuild')):
            break
        if busy.intersection(project) or (heavy and category(item) == 'heavy'):
            if item.get('yielded') or item.get('peer') or item.get('decision'):
                break
            skipped.update(project)
            continue
        if (index and category(item) == 'medium' and skipped.isdisjoint(project)
                and group_compatible(state or {}, item, running)):
            return item, waiting[:index]
        break
    return first, []


def recognition_reason(item, unknown):
    if item.get('aiReason'):
        return item['aiReason']
    if unknown:
        return (_UNKNOWN_REASONS.get(item.get('activity')) or _UNKNOWN_REASONS.get(item.get('source'))
                or '无可安全发送的操作线索')
    return '启动或独占任务，无需识别' if category(item) in ('exclusive', 'service') else '本地规则已判定'


def review_peer(state, item):
    # 脚本仅补用途，入队即以自身为凭据，无需等待另一个项目或并行机会。
    if item.get('source') == '脚本用途待核实':
        return item['id']
    # 绑定实际阻塞的这对申请，队首或运行项改变后不沿用答复。
    queue = state['queue']
    if not item.get('project') or item.get('peer') or category(item) != 'heavy':
        return None
    running = [q for q in queue if q['running']]
    if not running:
        return queue[0]['id'] if backfill(state, review=True) is item else None
    if len(running) != 1 or running[0].get('soloMedium') or category(running[0]) in ('exclusive', 'service'):
        return None
    active = running[0]
    if item is active:
        peer = next((q for q in queue if not q['running']), None)
    else:
        peer = active
    if (not peer or not peer.get('project') or peer.get('peer') or category(peer) in ('exclusive', 'service')
            or set(item['project']).intersection(peer['project'])):
        return None
    if item is active and peer.get('source') in ('自定义检查待识别', '自定义构建待识别'):
        return peer['id']  # 双方都在等待识别时，先让运行项提供证据。
    probe = dict(item, kind='medium:build', source='单项目类型检查')
    chosen, _ = candidate([probe if q is item else q for q in queue])
    if item is active:
        return peer['id'] if chosen is peer and not conflict(probe, peer) else None
    return active['id'] if chosen is probe and not conflict(active, probe) else None


def light_task(state, item):
    return (category(item) == 'medium' and item.get('activity') in ('test', 'check')
            and guard_usage.light(state.get('_history', {}).get(item.get('profile'), {})))


def group_compatible(state, item, running):
    group = [*running, item]
    # 核对整组，不能只比较候选与第一项，也不能把独占任务当成普通的重任务。
    if not running or len(group) > MAX_TASKS or any(
            conflict(left, right) for i, left in enumerate(running) for right in group[i+1:]):
        return False
    return len(running) == 1 or all(category(q) == 'heavy' or light_task(state, q) for q in group)


def pair_minimum(state, item):
    running = [q for q in state.get('queue', ()) if q['running']]
    if len(running) >= 3:
        return FOURTH_FREE
    if (len(running) == 1 and item and running[0]['id'] in state.get('_growth', {})
            and group_compatible(state, item, running) and all(light_task(state, q) for q in [*running, item])):
        return LIGHT_PAIR_FREE
    return PAIR_FREE


def pair_seconds(state, minimum=PAIR_FREE, running_count=1):
    samples = state.get('samples')
    required = WINDOW if running_count >= 2 else RECOVERY
    key = {LIGHT_PAIR_FREE: 'lightPairSince', FOURTH_FREE: 'slotSince20'}.get(minimum, 'pairSince')
    if key not in state or not samples:
        return None
    return max(0, required - int(samples[-1][0] - state[key]))


def reserve_reason(left, action):
    # 不能把略低于 8 GiB 的读数四舍五入成已达标。
    label = f'剩 {left:.1f}' if 0 <= left and round(left, 1) < FIRST_FREE else f'不足 {FIRST_FREE}'
    return f'历史估算{label} GiB，暂不{action}'


def worker_limit(free, total, waited):
    # 只降启动时的上限。排队两分钟最多两路，五分钟最多一路。
    level = 1 if free <= total * .15 else 2 if free <= total * .20 else 3 if free <= total * .30 else 4
    return min(level, 1 if waited >= NOTICE else 2 if waited >= SLOW_AFTER else 4)


def calm(state):
    samples = state.get('samples')
    return (samples and state.get('backfillLoad') and not listener_busy(state)
            and not state.get('pagingHeld') and not state.get('loadRecovery') and 'calmSince' in state
            and samples[-1][0] - state['calmSince'] >= WINDOW)


def budget(state, item):
    """首项所需的可用内存。降低并行度不代表已知内存峰值也会按比例降低。"""
    usage = state.get('_history', {}).get(item.get('profile'), {})
    peak = usage.get('peakMiB', 0) / 1024
    now = state['samples'][-1][0] if state.get('samples') else 0
    waited = max(0, now - item.get('since', now))
    total = state.get('totalGiB', 0)
    safe = total > 0 and item.get('project') and calm(state)
    if is_startup(item):
        # 虚拟机、未核实服务仍走原启动门槛。开发服务按启动阶段采样，不按其整个生命周期估算。
        verified = item.get('trackedService')
        if safe and verified and item['kind'] not in EXCLUSIVE:
            if peak:
                return max(10, FIRST_FREE + peak), 'servicePeak'
            if waited >= SLOW_AFTER:
                return 12, 'serviceSlow'
        return max(STARTUP_FREE, FIRST_FREE + peak), 'startup'
    if peak:
        if safe and known_scope(item) and light_task(state, item) and waited >= RECOVERY:
            return max(LIGHT_RESERVE, total * .05) + peak, 'light'
        return FIRST_FREE + peak, 'peak'
    if item['kind'] == 'wsl' and item.get('activity') == 'build':
        # 仅明确直启且可向 Linux 编译器传入单路上限时，允许使用较小的冷启动预算。
        required = max(FIRST_FREE, min(FIRST_FREE + 10, int((total or memory()[0]) * .75)))
        if safe and item.get('boundedWsl') and waited >= NOTICE:
            return min(required, FIRST_FREE + 4), 'wslSingle'
        return required, 'wslCold'
    return FIRST_FREE, 'ordinary'


def solo_blocker(state, item, free):
    required, mode = budget(state, item)
    total = state.get('totalGiB', 0)
    if free <= .05 * total:
        return '内存使用率达到 95%，暂停新任务'
    if free <= .10 * total and mode != 'light':
        return '内存使用率达到 90%，仅允许有低负载历史的独立检查或测试'
    if free >= required:
        return ''
    if mode == 'peak':
        return reserve_reason(free - (required - FIRST_FREE), '启动')
    if mode == 'wslCold':
        return f'WSL 构建样本不足，需 {required} GiB 可用内存'
    if mode in ('light', 'servicePeak', 'serviceSlow', 'wslSingle'):
        return f'可用 {free:.2f} GiB，单跑预算需 {required:.2f} GiB'
    return memory_reason(free, required)


def special_lane(state, item, free):
    # 连续低负载才能借用首个名额，不用“等得够久”覆盖 CPU、磁盘或换页保护。
    if not calm(state) or solo_blocker(state, item, free):
        return False
    required, mode = budget(state, item)
    if mode == 'light':
        peak = state['_history'][item['profile']]['peakMiB'] / 1024
        return free < FIRST_FREE + peak or free <= .10 * state['totalGiB']
    return mode in ('servicePeak', 'serviceSlow') and required < STARTUP_FREE and free < STARTUP_FREE


def estimate(state, item, free):
    running = [q for q in state['queue'] if q['running']]
    history = state.get('_history', {})
    growth = state.get('_growth', {})
    candidate_peak = history.get(item.get('profile'), {}).get('peakMiB')
    missing_history = not candidate_peak or any(not history.get(q.get('profile'), {}).get('peakMiB') for q in running)
    missing_growth = any(q['id'] not in growth for q in running)
    if missing_history or missing_growth:
        result = dict(note='样本不足' if missing_history else '运行项用量不完整')
        known = (candidate_peak or 0) + sum(growth.get(q['id'], 0) for q in running)
        if free - known / 1024 < FIRST_FREE:
            result['blocker'] = f'已知用量扣除后不足 {FIRST_FREE} GiB，暂不并行'
        return result
    total_growth = sum(growth[q['id']] for q in running)
    left = free - (total_growth + candidate_peak) / 1024
    result = dict(note='历史估算', remainingGiB=round(left, 2), reserveGiB=FIRST_FREE,
                  growthMiB=total_growth, pendingMiB=candidate_peak, meetsReserve=left >= FIRST_FREE)
    if left < FIRST_FREE:
        result['blocker'] = reserve_reason(left, '并行')
    return result


def pair_blocker(state, item, recent=True, free=float('inf')):
    if not recent or not state.get('samples'):
        return '等待新的负载读数'
    running = [q for q in state['queue'] if q['running']]
    if not running or len(running) >= MAX_TASKS:
        return '当前并行名额不可扩展'
    if not group_compatible(state, item, running):
        return '任务组合不符合要求：第 3、4 项除一个大任务外只允许历史低负载测试或检查'
    free = min(free, state['samples'][-1][3])
    minimum = pair_minimum(state, item)
    if free < minimum:
        return f'新增名额需 {minimum} GiB，当前可用 {free:.1f} GiB'
    if state.get('pagingHeld') or free <= .20 * state.get('totalGiB', 0):
        return '换页或内存压力较高，不追加名额'
    if state.get('reason'):
        return state['reason']
    if state.get('cpu') is None or state.get('disk') is None:
        return '等待完整的 CPU 和磁盘负载读数'
    if state['cpu'] > PAIR_CPU or state['disk'] > PAIR_DISK:
        return f'新增名额需 CPU 不超过 {PAIR_CPU}%、最忙磁盘不超过 {PAIR_DISK}%'
    trial = estimate(state, item, free)
    if trial.get('blocker'):
        return trial['blocker']
    if len(running) >= 2 and 'remainingGiB' not in trial:
        return '缺少完整历史或实时用量读数，暂不并行'
    minimum_seconds = pair_seconds(state, minimum, len(running))
    if minimum_seconds is None:
        return '等电脑有足够余量再增加并行项'
    return f'再稳定约 {minimum_seconds} 秒可增加并行项' if minimum_seconds else ''


def can_ask(state, item, now, free):
    samples = state.get('samples')
    return (not listener_busy(state) and samples and 0 <= now - samples[-1][0] <= 6
            and not pair_blocker(state, item, free=free))

def history_first(state):
    """普通队首已能启动时，只允许已核实的小任务越过连续的大任务一次。"""
    head = head_waiter(state)
    if (not head or head['frontAt'] is None or not state.get('backfillLoad')
            or state.get('ordinary', {}).get('reason') != '' or not state.get('_history')):
        return None
    now, _, _, free = state['samples'][-1][:4]
    # 即使优先项的启动器停在轮询之间，也不能让队首一直等下去。
    if head.get('priorResource') or now - head['frontAt'] >= RECOVERY or solo_blocker(state, head, free):
        return None
    seen = set()
    for item in state['queue']:
        project = item.get('project')
        if (not project or not known_scope(item) or item.get('yielded') or item.get('peer')
                or is_startup(item) or item.get('activity') in ('dev-build', 'rebuild')):
            break
        usage = state['_history'].get(item.get('profile'), {})
        if category(item) == 'medium':
            if (seen and seen.isdisjoint(project)
                    and (item.get('activity') in ('test', 'check') or item.get('source') == '指定包检查')
                    and guard_usage.light(usage) and free - usage['peakMiB'] / 1024 >= FIRST_FREE):
                return item
            break
        if guard_usage.light(usage):
            break
        seen.update(project)


def backfill(state, *, review=False):
    """队首仅因内存不足等待时借出首个名额，不改变并行候选和确认规则。"""
    head = head_waiter(state)
    if (listener_busy(state) or not head or head['frontAt'] is None or not state.get('samples')
            or not state.get('backfillLoad') or state.get('pagingHeld') or any(q['running'] for q in state['queue'])):
        return None
    now, _, _, free = state['samples'][-1][:4]
    # 每次借位后重新给队首 30 秒。预算已够就不越过，保留同项目顺序。
    if now - head['frontAt'] < RECOVERY or not solo_blocker(state, head, free):
        return None
    if not is_startup(head) and not head.get('project'):
        return None
    normal = state.get('ordinary', {}).get('reason') == ''
    seen = set()
    for q in state['queue']:
        project = q.get('project') or ()
        if (q is not head and project and seen.isdisjoint(project) and not is_startup(q)
                and not q.get('peer') and not q.get('decision')):
            if normal and review and category(q) == 'heavy' and q.get('source') == '自定义检查待识别':
                return q
            if (category(q) == 'medium' and known_scope(q)
                    and (q.get('activity') in ('check', 'test', 'build') or q.get('source') == '指定包检查')
                    and not solo_blocker(state, q, free) and (normal or special_lane(state, q, free))):
                return q
        # 不把同一工程的检查移到它先前的构建或服务之前。
        seen.update(project)
    return None


def waiting_reason(state, item, recent=True, free=float('inf')):
    if state.get('pagingHeld'):
        return '换页压力保护，等待完整读数且负载稳定 30 秒'
    if listener_busy(state):
        return '监听服务负载回升，等它稳定后再启动'
    queue = state['queue']
    running = [q for q in queue if q['running']]
    if len(running) >= MAX_TASKS:
        return '4 个并行名额都在使用中'
    chosen, _ = candidate(queue, state)
    if running:
        for active in running:
            why = conflict(active, item)
            if why:
                return why
        if item is not chosen:
            return '前面的任务已让过一次' if chosen and chosen.get('yielded') else '按顺序等待前面的任务'
        blocker = pair_blocker(state, item, recent, free)
        if blocker:
            return blocker
        if (item.get('peer') != [q['id'] for q in running] or not item.get('requester')
                or item.get('pairedSender') != item['requester']):
            return '未确认这组任务并行，按顺序单独跑'
        if item.get('decision') == 'asking':
            return '等你在原对话确认'
        if item.get('decision') != 'allow':
            return '按顺序单独跑'
    else:
        if not state.get('samples'):
            return '等待新的负载读数'
        preferred = history_first(state) if recent else None
        if preferred:
            if item is preferred:
                return ''
            if item is chosen:
                return '让历史负载较低的任务先单跑一次'
        if chosen is not item:
            if (recent and backfill(state) is item and
                    not solo_blocker(state, item, min(free, state['samples'][-1][3]))):
                return ''
            return '按顺序等待前面的任务'
    if not recent:
        return '等待新的负载读数'
    gate, _, _ = first_gate(state)
    if not running:
        free = min(free, state['samples'][-1][3])
        blocker = solo_blocker(state, item, free)
        if blocker:
            return blocker
        if special_lane(state, item, free):
            return ''
    if gate.get('reason'):
        if not running and head_waiter(state) is item and gate.get('held'):
            progress = recovery_progress(item, state['samples'][-1][0])
            if progress and progress['ready']:
                return ''
        return gate['reason']
    return ''


def pair_request(action, request, peer, sender, path=DB):
    # sender 由 CLI 核对真实父子进程，不能用面板里的终端标签充当确认凭证。
    if action not in ('ask', 'allow', 'deny'):
        raise ValueError('并行确认操作无效')
    if action == 'ask':
        now, _, _, free = sample()[:4]
    with transaction(path, schedule=True) as state:
        queue = state['queue']
        item, _ = candidate(queue, state)
        running = [q for q in queue if q['running']]
        expected = [q['id'] for q in running]
        supplied = list(peer) if isinstance(peer, (list, tuple)) else [peer]
        if (not item or not running or item['id'] != request or supplied != expected
                or not sender or item.get('requester') != sender):
            raise ValueError('配对已变更或不是原申请方；保留串行，不要重发命令')
        if action == 'ask':
            if item.get('peer') == expected or not can_ask(state, item, now, free):
                raise ValueError('新增名额尚未达标或询问已登记，原申请继续排队')
            # 整组绑定原申请和全部运行引用，成员变化后必须重新询问。
            item.update(peer=expected, pairedSender=sender, decision='asking')
        elif (item.get('peer') == expected and item.get('pairedSender') == sender
              and item.get('decision') == 'asking'):
            item['decision'] = action
        else:
            raise ValueError('本次整组询问已变更或处理，不可重复确认')


class Ticket:
    def __init__(self, kind, owner=None, path=DB, *, project=None, service=False, requester=None,
                 activity=None, project_name=None, command=None):
        self.activity = activity
        self.source = None
        self.review = None
        self.profile = None
        self.project = project
        self.project_name = project_name if project and _safe_project_name(project_name) else None
        self.command = command if type(command) is str and command in _UNKNOWN_COMMANDS else None
        self.service = service
        self.requester = requester
        self.path = path
        self.id = uuid.uuid4().hex
        # 展示编号与并行确认引用独立生成，不能用它申请或批准并行。
        self.task_id = uuid.uuid4().hex[:12]
        self.plugin = ''
        self.kind = kind
        self.owner = owner_label(owner or os.getenv('HC_TERMINAL_ID'))
        self.started = time.monotonic()
        self.admitted = False
        self.workers = 4
        self.bounded_wsl = False
        self.diagnostic = ''
        self.tracked_service = False

    def poll(self):
        if self.admitted:
            return ''
        # 不在队列事务内请求模型、等网络或读取项目。正常串行放行永远优先。
        verdict = self.review.result() if self.review else None
        self.review_peer = None
        why = self._poll(verdict)
        if self.review and (why or self.review_peer == self.id):
            self.review.start(self.review_peer)
        return why

    def _review(self, state, item, verdict):
        if verdict is None:
            if self.review.peer or self.review.finished:
                return None
            peer = review_peer(state, item)
            item['aiReason'] = '正在识别用途' if peer else '没有可复核的调度冲突'
            return peer
        if not verdict or review_peer(state, item) != self.review.peer:
            item.update(source='范围未知', aiReason='排队条件已变化' if verdict else self.review.reason)
        elif self.source == '脚本用途待核实':
            # 任意脚本、未知项目的建议都不能改变类别、项目或服务生命周期。
            purpose = 'check' if self.review.purpose == 'single-check' else self.review.purpose
            label = {'test': '测试', 'check': '检查', 'build': '构建', 'package': '打包', 'dev': '开发服务'}[purpose]
            item.update(source='模型建议，范围未核实', aiReason=f'建议为{label}，未改变调度')
        elif self.review.purpose == 'single-check' and self.source == '自定义检查待识别':
            item.update(kind='medium:' + self.kind, activity='check', source='模型建议，已核实单项目检查',
                        aiReason='已复核单项目检查')
        elif self.source == '自定义构建待识别':
            item.update(source='模型建议，已核实构建入口', aiReason='已复核构建入口')

    def review_running(self):
        # 只有启动器持有原始证据。状态查询、旧申请和其他会话都不能代它发起识别。
        if not self.admitted or not self.review or self.review.finished:
            return
        try:
            verdict = self.review.result()
            if self.review.peer and verdict is None:
                return
            with transaction(self.path) as state:
                queue = state['queue']
                item = next((q for q in queue if q['id'] == self.id and q['running']), None)
                if not item:
                    return
                peer = self._review(state, item, verdict)
            self.review.start(peer)
        except (OSError, sqlite3.Error):
            pass  # 识别失败不能打断已运行的进程或释放名额。

    def _poll(self, verdict):
        # 性能计数器首次加载较慢，在进入 SQLite 写锁之前采集；墙上时间只用于识别并发乱序，不参与阈值判断。
        raw = sample()
        wall = raw[4] if len(raw) > 4 else time.time()
        counters = disks()
        point = raw[:4] + [counters, wall]
        if len(raw) > 5:
            point.extend([raw[5], paging()])
        with transaction(self.path, schedule=True, incoming=self.profile) as state:
            queue = state['queue']
            if not any(q['id'] == self.id for q in queue):
                queue.append(dict(id=self.id, kind=self.kind, owner=self.owner,
                                  taskId=self.task_id, plugin=self.plugin,
                                  owners=[identity(os.getpid())], since=self.started, running=False,
                                  frontAt=None,
                                  project=self.project, service=self.service, requester=self.requester, source=self.source,
                                  activity=self.activity, profile=self.profile, boundedWsl=self.bounded_wsl,
                                  trackedService=self.tracked_service))
            head = head_waiter(state)
            if head and head['frontAt'] is None:
                head['frontAt'] = max(head['since'], point[0])
            observe(state, point)
            item = next(q for q in queue if q['id'] == self.id)
            if self.review:
                self.review_peer = self._review(state, item, verdict)
            reason = waiting_reason(state, item)
            if reason:
                first = queue[0]
                if point[0] - self.started >= DIAGNOSE:
                    available = state['samples'][-1][3]
                    if first['running']:
                        self.diagnostic = f"前项 #{first.get('taskId', '?')} 仍在运行，当前可用 {available:.2f} GiB"
                    else:
                        required, _ = budget(state, first)
                        self.diagnostic = (f"队首 #{first.get('taskId', '?')}，当前可用 {available:.2f} GiB，"
                                           f"单跑预算 {required:.2f} GiB")
                        if required > available:
                            self.diagnostic += f'，尚差 {required-available:.2f} GiB'
                        elif first is not item:
                            self.diagnostic += '，' + (waiting_reason(state, first) or '等队首启动')
                if self.kind in EXCLUSIVE and first is not item:
                    return f'前面有 {first["kind"]} ({first["owner"]})：{reason}'
                return reason
            free = state['samples'][-1][3]
            low = special_lane(state, item, free)
            self.workers = worker_limit(free, state.get('totalGiB', 0), state['samples'][-1][0] - self.started)
            if low and not is_startup(item):
                self.workers = 1
                item['lowMemoryTest'] = True
            item['workers'] = self.workers
            _, earlier = candidate(queue, state)
            if not queue[0]['running'] and item is not queue[0]:
                earlier_priority = history_first(state) is item
                # 同一写事务内，只有通过单跑检查的任务能走到这里。暂停队首的资源等待计时。
                head = queue[0]
                head['priorResource'] = head.get('priorResource', 0) + max(0, point[0] - head['frontAt'])
                head['frontAt'] = None
                head.pop('recoveryPoints', None)
                item['soloMedium'] = True
                if earlier_priority:
                    # 与冲突让行共用一次机会，实际启动才计数。
                    for skipped in queue[:queue.index(item)]:
                        skipped['yielded'] = True
                    item['historyFirst'] = True
                queue.remove(item)
                queue.insert(0, item)
            elif earlier:
                # 只有获准的任务进入运行区，原等待项仍按原序排在运行区后。
                for skipped in earlier:
                    skipped['yielded'] = True
                queue.remove(item)
                queue.insert(queue.index(earlier[0]), item)
            # 用墙钟记放行日期；运行和等待计时仍只用单调时钟。
            item.update(running=True, runAt=time.monotonic())
            if item.get('source') and not known_scope(item) and self.kind not in EXCLUSIVE:
                item['admittedAt'] = int(time.time())
                if self.project_name:
                    item['historyProject'] = self.project_name
                if self.command:
                    item['historyCommand'] = self.command
            item.pop('recoveryPoints', None)
            state.pop('pairSince', None)
            state.pop('lightPairSince', None)
            state.pop('slotSince20', None)
        self.admitted = True
        return ''

    def track(self, pid, *, job=None):
        # 启动器意外退出后，只要实际构建进程还活着，就不把名额交给下一项。
        with transaction(self.path) as state:
            item = next(q for q in state['queue'] if q['id'] == self.id)
            if job:
                item['job'] = job  # 重编译有独立申请号，进程树仍属于启动时的 Windows 作业。
            child = identity(pid)
            if child:
                item['owners'].append(child)

    def listener_load(self, busy):
        with transaction(self.path) as state:
            listener = state.get('listeners', {}).get(self.id)
            if listener:
                listener['busy'] = busy
                if busy:
                    state.pop('calmSince', None)
                    state.pop('pairSince', None)
                    state.pop('lightPairSince', None)
                    state.pop('slotSince20', None)

    def close(self, *, listening=False):
        with transaction(self.path) as state:
            item = next((q for q in state['queue'] if q['id'] == self.id), None)
            if listening:
                # 归还和转为监听必须原子完成，且不能让旧申请或模型结果代替启动器交接。
                if (not item or not item['running'] or item.get('activity') != 'dev'
                        or item['owners'][0] != identity(os.getpid())):
                    return
                state.setdefault('listeners', {})[self.id] = dict(owner=item['owner'], launcher=item['owners'][0], busy=False)
            else:
                state.get('listeners', {}).pop(self.id, None)
            if item and item.get('running'):
                _record_recognition(state, item)
            state['queue'] = [q for q in state['queue'] if q['id'] != self.id]
            head = head_waiter(state)
            if head and head['frontAt'] is None:
                head['frontAt'] = time.monotonic()
        self.admitted = False


def status(path=DB, *, panel=False):
    live = None
    if panel:
        # Argus 只供应侧栏，不能在写锁内等它，也不能拿瞬时读数替代放行检查。
        from guard_argus import latest
        live = latest()
    if live:
        now, free = time.monotonic(), live['availableGiB']
    else:
        raw = sample()
        now, idle, total, free = raw[:4]
    with transaction(path, schedule=True) as state:
        recent = state.get('samples') and 0 <= now - state['samples'][-1][0] <= 6
        head = head_waiter(state)
        gate, low, high = first_gate(state)
        # 面板的 Argus 即时数值只作展示，不覆盖队列中实际用于放行的采样。
        checked_free = state['samples'][-1][3] if recent else free
        if not live:
            checked_free = min(checked_free, free)
        tasks = [dict(kind=q['kind'], owner=q['owner'], category=category(q),
                      activity=q.get('activity'),
                      scope=q.get('source'), projectKnown=bool(q.get('project')),
                      waitReason='' if q['running'] else waiting_reason(state, q, recent, checked_free),
                      state='running' if q['running'] else 'queued',
                      waitSeconds=max(0, int(q.get('runAt', now) - q['since'])),
                      runSeconds=max(0, int(now - q.get('runAt', now))),
                      detached=bool(q['running'] and identity(q['owners'][0][0]) != q['owners'][0]))
                 for q in state['queue']]
        # 面板不提供配对入口。只有本机 CLI 返回队列引用，回传仍须核对申请方进程。
        next_item, _ = candidate(state['queue'], state)
        active = [e for e in state['queue'] if e['running']]
        if not panel:
            for task, entry in zip(tasks, state['queue']):
                task['ref'] = entry['id']
                if (active and entry is next_item and entry.get('requester')
                        and entry.get('peer') != [q['id'] for q in active] and can_ask(state, entry, now, free)):
                    if len(active) == 1:
                        task['pairWith'] = active[0]['id']
                    else:
                        task['groupWith'] = [q['id'] for q in active]
        ready = any(task['state'] == 'queued' and not task['waitReason'] for task in tasks)
        minimum = pair_minimum(state, next_item)
        running_count = len(active)
        stable_seconds = WINDOW if running_count >= 2 else RECOVERY
        info = dict(availableGiB=round(free, 2), cpu15s=state['cpu'] if recent else None,
                    disk15s=state.get('disk') if recent else None,
                    maxTasks=MAX_TASKS, readyTasks=int(ready), pairFree=minimum,
                    pairWait=pair_seconds(state, minimum, running_count) if recent and 0 < running_count < MAX_TASKS else None,
                    pairStableSeconds=stable_seconds, samplingReason=gate.get('reason') if recent else None,
                    tasks=tasks)
        if recent:
            info['paging'] = state.get('paging')
            info['pagingHeld'] = bool(state.get('pagingHeld'))
            if info['pagingHeld']:
                info['samplingReason'] = '换页压力保护，等待完整读数且负载稳定 30 秒'
        if state.get('listeners'):
            info['listeners'] = [dict(owner=s['owner'], busy=s['busy']) for s in state['listeners'].values()]
        for row, entry in zip(tasks, state['queue']):
            if entry['running']:
                row['workers'] = entry.get('workers', 4)
            elif recent:
                need, mode = budget(state, entry)
                if entry is head:
                    info['samplingReason'] = row['waitReason']
                    high, low = need, min(low, need)
                row['soloBudget'] = dict(mode=mode, requiredGiB=round(need, 3),
                                         shortGiB=round(max(0, need - checked_free), 3))
                row['workers'] = worker_limit(checked_free, state.get('totalGiB', 0), row['waitSeconds'])
                if mode == 'light' and special_lane(state, entry, checked_free):
                    row['workers'] = 1
            if valid_task_id(entry.get('taskId')):
                row['taskId'] = entry['taskId']
            if entry.get('plugin') in ('btw', 'refine', 'subagents'):
                row['plugin'] = entry['plugin']
            if entry.get('profile'):
                row['usage'] = state['_history'].get(entry['profile'], dict(samples=0, minimum=guard_usage.MINIMUM))
            if (active and entry is next_item and entry.get('decision') != 'deny'
                    and group_compatible(state, entry, active)
                    and (entry.get('profile') or any(q.get('profile') for q in active))):
                row['trial'] = estimate(state, entry, checked_free)
            if entry.get('historyFirst'):
                row['historyFirst'] = True
            unknown = row['category'] == 'heavy' and not known_scope(entry)
            if unknown:
                # 展示范围与实际准入分开，旧客户端继续遵守 heavy 的保护条件。
                row['displayCategory'] = 'unknown'
            row['aiReason'] = recognition_reason(entry, unknown)
            if 'frontAt' not in entry:
                continue  # 旧版申请没有分段时间，不倒推。
            if entry.get('lowMemoryTest'):
                row['lowMemoryTest'] = True
            if entry.get('soloMedium'):
                row['soloMedium'] = True
            end = now if entry['frontAt'] is None else entry['frontAt']
            ahead = min(row['waitSeconds'], max(0, int(end - entry['since'] - entry.get('priorResource', 0))))
            row.update(aheadSeconds=ahead, resourceSeconds=row['waitSeconds']-ahead)
            if (entry is head and not listener_busy(state) and recent and gate.get('held')
                    and not special_lane(state, head, checked_free) and not solo_blocker(state, head, checked_free)):
                row['recovery'] = recovery_progress(head, state['samples'][-1][0])
                row['lastBreak'] = head.get('lastBreak')
    if panel:
        from guard_panel import avd_status, job_usage
        if live:
            info.update(live, ticks=[], diskTicks={})
        else:
            # 有有效的排队读数时直接复用，避免重复启动磁盘计数器。
            info.update(source='Windows', ticks=[idle, total], totalGiB=round(memory()[0], 2),
                        diskTicks=disks() if info['disk15s'] is None else {})
        info.update(gate=None,
                    limits=dict(memoryLow=high, memoryHigh=high, memoryHold=low, cpuHigh=BUSY, cpuLow=COOL,
                                pairCpu=PAIR_CPU, pairDisk=PAIR_DISK, pairFree=info['pairFree'], pairStableSeconds=info['pairStableSeconds'],
                                flexWindow=FLEX_WINDOW, flexTail=FLEX_TAIL,
                                diskHigh=DISK_BUSY, diskLow=DISK_COOL, windowSeconds=WINDOW,
                                recoverySeconds=RECOVERY))
        if recent:
            # 按最后的真实采样点计算，排队者退出后不能靠刷新面板积累稳定时间。
            samples = state['samples']
            end = samples[-1][0]
            stable = int(end - gate['coolSince']) if 'coolSince' in gate else None
            info['gate'] = dict(held=bool(gate.get('held')), stableSeconds=stable,
                                sampleSeconds=min(WINDOW, int(end - samples[0][0])))
            info['gateFreeGiB'] = round(samples[-1][3], 2)
            info['diskHeld'] = bool(gate.get('diskHeld'))
        for task, entry in zip(tasks, state['queue']):
            if entry['running'] and entry['kind'] not in ('avd', 'virtualbox'):
                task['job'] = job_usage(entry)
        info['avd'] = avd_status()
    return info
