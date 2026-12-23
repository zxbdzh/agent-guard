"""Windows 本机任务队列。仅等待者采样，不保存命令、参数、设备凭据或工作目录。"""
import ctypes as c
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager

DB = Path(__file__).resolve().with_name('state') / 'guard.db'
WINDOW, RECOVERY, NOTICE = 15, 30, 300
FLEX_WINDOW, FLEX_TAIL = 40, 10
LOW, HIGH = 12, 14  # GiB，留给桌面和已有工作负载
BUSY, COOL = 70, 60
PAIR_CPU, PAIR_DISK, PAIR_FREE = 45, 60, 18
TEST_FREE, TEST_WINDOW = 10, 60  # 低内存只允许明确的局部测试独占，CPU / 磁盘沿用双名额的保守标准。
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


def sample():
    # 同一张采样票据同时记录单调时钟和墙上时间：前者算窗口，后者区分重启与并发旧票据。
    now, wall = time.monotonic(), time.time()
    _, free = memory()
    idle, kernel, user = c.c_uint64(), c.c_uint64(), c.c_uint64()
    check(win.GetSystemTimes(c.byref(idle), c.byref(kernel), c.byref(user)))
    return [now, idle.value, kernel.value + user.value, free, wall]


def head_waiter(state):
    queue = state.get('queue')
    if queue and not queue[0]['running'] and 'frontAt' in queue[0]:
        return queue[0]


def recovery_sample(head, now, cpu, free, disk):
    # 只给没有运行项时的队首记时，不向下一项或第二名额传递恢复资格。
    points = head.setdefault('recoveryPoints', [])
    if points and not 0 < now - points[-1][0] <= 6:
        points.clear()
        head['lastBreak'] = '采样中断'
    if free < HIGH or cpu is None or disk is None or disk > DISK_COOL or cpu >= BUSY:
        if points:
            head['lastBreak'] = (f'内存剩 {free:.1f} GB' if free < HIGH else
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


def memory_reason(free):
    if free < TEST_FREE:
        return f'可用内存 {free:.1f} GiB，低于 {TEST_FREE} GiB，暂停新任务'
    return f'可用内存 {free:.1f} GiB，普通任务需 ≥ {HIGH} GiB'


def observe(state, point):
    now, idle, total, free = point[:4]
    history = state.setdefault('samples', [])
    head = head_waiter(state)
    if history:
        delta = now - history[-1][0]
        if delta < 0:
            # 单调时钟倒退且墙上时间未前进，说明是并发旧票据；只丢弃它，保留恢复窗口。
            previous_wall = history[-1][5] if len(history[-1]) > 5 else None
            current_wall = point[5] if len(point) > 5 else None
            if current_wall is not None and previous_wall is not None and current_wall <= previous_wall:
                return state.get('reason', '')
            # 墙上时间已前进，按重启或时钟重置处理，不能沿用旧窗口。
            history.clear()
            state.pop('pairSince', None)
            state.pop('coolSince', None)
        elif delta > 6:
            # 睡眠或采样中断不算作连续低负载。
            history.clear()
            state.pop('pairSince', None)
            state.pop('coolSince', None)
    if history and now - history[-1][0] < 0.5:
        # 多人轮询时复用采样点；反复替换最后一点会让整个队列始终攒不够 15 秒。
        missing = (len(point) < 5 or not point[4] or len(history[-1]) < 5
                   or point[4].keys() != history[-1][4].keys())
        if missing or free < PAIR_FREE:
            state.pop('pairSince', None)
        if head and (missing or not TEST_FREE <= free < HIGH):
            head.pop('testSince', None)
        if head and (missing or free < LOW):
            head.pop('mediumSince', None)
        if head and head.get('recoveryPoints') and (missing or free < HIGH):
            head.pop('recoveryPoints')
            head['lastBreak'] = f'内存剩 {free:.1f} GB' if free < HIGH else '磁盘读数不全'
        if free < HIGH:
            state.pop('coolSince', None)
            if free < LOW:
                state['held'] = True
            state['reason'] = memory_reason(free)
        return state['reason']
    history.append(point)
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
    if disk is not None and disk >= DISK_BUSY:
        state['diskHeld'] = True
    if free < LOW or (cpu is not None and cpu >= BUSY) or state.get('diskHeld'):
        state['held'] = True
    stable_disk = not state.get('diskHeld') or (disk is not None and disk <= DISK_COOL)
    if cpu is None or free < HIGH or cpu > COOL or not stable_disk:
        state.pop('coolSince', None)
    if state.get('held') and stable_disk and free >= HIGH and cpu is not None and cpu <= COOL:
        if now - state.setdefault('coolSince', now) >= RECOVERY:
            state['held'] = False
            state['diskHeld'] = False
            state.pop('coolSince', None)
    if head:
        if state.get('held'):
            recovery_sample(head, now, cpu, free, disk if complete else None)
        quiet = (cpu is not None and cpu <= PAIR_CPU and complete
                 and disk is not None and 0 <= disk <= PAIR_DISK)
        # 排了很久的中量任务只在队首重新实测。内存短暂回升不清零，也不继承前项的读数。
        if (quiet and free >= LOW and head['frontAt'] is not None and now - head['since'] >= NOTICE
                and category(head) == 'medium' and head.get('project')
                and head.get('activity') in ('build', 'check', 'test')):
            head.setdefault('mediumSince', now)
        else:
            head.pop('mediumSince', None)
        # 更低内存仍只允许原来的单目标测试，且必须先独自等资源满五分钟。
        if (quiet and head['frontAt'] is not None and now - head['frontAt'] >= NOTICE
                and TEST_FREE <= free < HIGH):
            head.setdefault('testSince', now)
        else:
            head.pop('testSince', None)
    reason = ''
    # 普通任务至少需要 14 GiB；跌破 12 GiB 后仍要走原有的连续恢复观察。
    if free < LOW or (free < HIGH and not state.get('held')):
        reason = memory_reason(free)
    elif cpu is None:
        reason = f'正在采样 CPU（{int(now-start)}/{WINDOW} 秒）'
    elif cpu >= BUSY:
        reason = f'CPU {WINDOW} 秒均值 {cpu:.1f}%'
    elif state.get('held') or state.get('diskHeld'):
        blockers = []
        if free < HIGH:
            blockers.append(f'可用内存 {free:.1f} GiB，需 ≥ {HIGH} GiB')
        if cpu > COOL:
            blockers.append(f'CPU {cpu:.1f}%，需 ≤{COOL}%')
        if state.get('diskHeld'):
            if disk is None:
                blockers.append('磁盘计数暂不可用')
            elif disk > DISK_COOL:
                blockers.append(f'磁盘忙碌 {disk:.1f}%，需 ≤{DISK_COOL}%')
            else:
                blockers.append('磁盘已回落')
        if blockers:
            reason = '；'.join(blockers) + f'，连续稳定 {RECOVERY} 秒后恢复'
        else:
            reason = f'等待可用内存 ≥ {HIGH} GiB 且 CPU ≤ {COOL}% 连续稳定 {RECOVERY} 秒'
    # 放行与展示分开：缺盘、计数回退、超线都不能沿用上一段的稳定时间。
    if (not reason and complete and disk is not None and disk <= PAIR_DISK
            and cpu <= PAIR_CPU and free >= PAIR_FREE):
        state.setdefault('pairSince', now)
    else:
        state.pop('pairSince', None)
    state['reason'] = reason
    return reason


def job_name(ticket_id):
    return 'Local\\AgentGuard-' + ticket_id


def inherited_slot(ticket_id, medium, path=DB):
    # 环境变量会被转发或残留；还要核对排队记录和当前进程真实所属的 Windows 作业。
    if not re.fullmatch('[a-f0-9]{32}', ticket_id):
        raise ValueError('受管标记无效，请从原终端检查任务')
    with transaction(path) as state:
        item = next((q for q in state['queue'] if q['id'] == ticket_id and q['running']), None)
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
def transaction(path):
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        # 检查、入队与放行必须在同一写事务中，防止多个会话同时看到空位。
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS guard(id INTEGER PRIMARY KEY, data TEXT NOT NULL)')
        row = db.execute('SELECT data FROM guard WHERE id=1').fetchone()
        state = json.loads(row[0]) if row else {'queue': []}
        state['queue'] = [q for q in state['queue'] if any(
            identity(p[0]) == p for p in q['owners'] if p)]
        yield state
        data = json.dumps(state, separators=(',', ':'))
        if not row or row[0] != data:
            db.execute('INSERT OR REPLACE INTO guard VALUES (1, ?)', (data,))


def owner_label(value):
    return value if re.fullmatch(r't[a-z0-9]{1,16}|pid:[0-9]{1,10}', value or '') else f'pid:{os.getpid()}'


EXCLUSIVE = ('avd', 'virtualbox')


def category(item):
    if item['kind'] in EXCLUSIVE:
        return 'exclusive'
    if item.get('service'):
        return 'service'
    return 'medium' if item['kind'].startswith('medium:') else 'heavy'


def conflict(active, item):
    if active.get('soloMedium'):
        return '低内存放行的中量任务须单独运行'
    if active.get('lowMemoryTest'):
        return '低内存放行的局部测试须单独运行'
    if 'exclusive' in (category(active), category(item)):
        return '虚拟机启动期间单独运行'
    if not active.get('project') or not item.get('project'):
        return '项目归属不明，单独运行'
    if set(active['project']).intersection(item['project']):
        return '同一项目不能同时跑'
    if category(active) == category(item) == 'heavy':
        return '已有一个大任务在跑'
    return ''


def medium_seconds(state, item):
    if not state.get('reason') or 'mediumSince' not in item or head_waiter(state) is not item:
        return 0
    return int(state['samples'][-1][0] - item['mediumSince'])


def low_memory_test(state):
    head = head_waiter(state)
    if not head or 'testSince' not in head:
        return None
    # 只跨过尚未让行的已知重任务；不能越过同仓库的工作、未知边界或独占请求。
    projects = set()
    for item in state['queue']:
        if not item.get('project') or item['running']:
            return None
        if category(item) == 'medium' and item.get('smallTest') and item.get('activity') == 'test':
            return item if projects.isdisjoint(item['project']) else None
        if category(item) != 'heavy' or item.get('yielded'):
            return None
        projects.update(item['project'])
    return None


def candidate(queue):
    running = [q for q in queue if q['running']]
    waiting = [q for q in queue if not q['running']]
    if not waiting or len(running) >= 2:
        return None, None
    first = waiting[0]
    # 只越过队首的一项重任务，不能连跳、跨越开机请求或牺牲未知项目的顺序。
    if (running and len(waiting) > 1 and first.get('project') and not first.get('yielded')
            and category(first) == 'heavy' and conflict(running[0], first)
            and category(waiting[1]) == 'medium' and not conflict(running[0], waiting[1])):
        return waiting[1], first
    return first, None


def pair_seconds(state):
    samples = state.get('samples')
    if 'pairSince' not in state or not samples:
        return None
    return max(0, RECOVERY - int(samples[-1][0] - state['pairSince']))


def waiting_reason(state, item, recent=True):
    queue = state['queue']
    running = [q for q in queue if q['running']]
    if len(running) >= 2:
        return '两个名额都在使用中'
    if not running and recent:
        if medium_seconds(state, item) >= TEST_WINDOW:
            return ''
        solo = low_memory_test(state)
        if solo:
            elapsed = state['samples'][-1][0] - queue[0]['testSince']
            if elapsed >= TEST_WINDOW:
                return '' if item is solo else '等待局部测试单独运行'
            if item is solo:
                return f'低内存单跑：等待负载连续稳定（{int(elapsed)}/{TEST_WINDOW} 秒）'
    chosen, _ = candidate(queue)
    if running:
        active = running[0]
        why = conflict(active, item)
        if why:
            return why
        if item is not chosen:
            return '前面的大任务已让过一次' if chosen and chosen.get('yielded') else '按顺序等待前面的任务'
        if item.get('peer') != active['id']:
            return '未确认这两项并行，按顺序单独跑'
        if item.get('decision') == 'asking':
            return '等你在原对话确认'
        if item.get('decision') != 'allow':
            return '按顺序单独跑'
    elif chosen is not item:
        return '按顺序等待前面的任务'
    if not recent:
        return '等待新的负载读数'
    if state.get('reason'):
        if not running and head_waiter(state) is item and state.get('held'):
            progress = recovery_progress(item, state['samples'][-1][0])
            if progress and progress['ready']:
                return ''
        if (elapsed := medium_seconds(state, item)) and state['samples'][-1][3] < HIGH:
            return f'中量任务单跑：等待负载连续稳定（{elapsed}/{TEST_WINDOW} 秒）'
        return state['reason']
    if running:
        seconds = pair_seconds(state)
        if seconds is None:
            return '等电脑有足够余量再开第二项'
        if seconds:
            return f'再稳定约 {seconds} 秒可开第二项'
    return ''


def pair_request(action, request, peer, sender, path=DB):
    # sender 由 CLI 核对真实父子进程，不能用面板里的终端标签充当确认凭证。
    with transaction(path) as state:
        queue = state['queue']
        item, _ = candidate(queue)
        active = next((q for q in queue if q['running']), None)
        if (not item or not active or item['id'] != request or active['id'] != peer
                or conflict(active, item) or not sender or item.get('requester') != sender):
            raise ValueError('配对已变更或不是原申请方；保留串行，不要重发命令')
        if action == 'ask' and 'peer' not in item:
            item.update(peer=peer, decision='asking')
        elif action in ('allow', 'deny') and item.get('peer') == peer and item.get('decision') == 'asking':
            item['decision'] = action
        else:
            raise ValueError('本次询问已处理或未登记，不可重复确认')


class Ticket:
    def __init__(self, kind, owner=None, path=DB, *, project=None, service=False, requester=None,
                 activity=None, small_test=False):
        self.activity = activity
        self.small_test = small_test
        self.project = project
        self.service = service
        self.requester = requester
        self.path = path
        self.id = uuid.uuid4().hex
        self.kind = kind
        self.owner = owner_label(owner or os.getenv('HC_TERMINAL_ID'))
        self.started = time.monotonic()
        self.admitted = False

    def poll(self):
        if self.admitted:
            return ''
        # 性能计数器首次加载较慢，在进入 SQLite 写锁之前采集；墙上时间只用于识别并发乱序，不参与阈值判断。
        raw = sample()
        wall = raw[4] if len(raw) > 4 else time.time()
        counters = disks()
        point = raw[:4] + [counters, wall]
        with transaction(self.path) as state:
            queue = state['queue']
            if not any(q['id'] == self.id for q in queue):
                queue.append(dict(id=self.id, kind=self.kind, owner=self.owner,
                                  owners=[identity(os.getpid())], since=self.started, running=False,
                                  frontAt=None,
                                  project=self.project, service=self.service, requester=self.requester,
                                  activity=self.activity, smallTest=self.small_test))
            head = head_waiter(state)
            if head and head['frontAt'] is None:
                head['frontAt'] = max(head['since'], point[0])
            observe(state, point)
            item = next(q for q in queue if q['id'] == self.id)
            reason = waiting_reason(state, item)
            if reason:
                first = queue[0]
                if self.kind in EXCLUSIVE and first is not item:
                    return f'前面有 {first["kind"]} ({first["owner"]})：{reason}'
                return reason
            if medium_seconds(state, item) >= TEST_WINDOW:
                item['soloMedium'] = True
                skipped = []
            elif low_memory_test(state) is item:
                item['lowMemoryTest'] = True
                # 真正取得名额才消费让行次数。被让行的队首暂停累计独自等资源的时间。
                skipped = queue[:queue.index(item)]
                if skipped:
                    head['priorResource'] = max(0, point[0] - head['frontAt'])
                    head['frontAt'] = None
                    head.pop('testSince', None)
            else:
                chosen, earlier = candidate(queue)
                if chosen is not item:
                    return '按顺序等待前面的任务'
                skipped = [earlier] if earlier else []
            if skipped:
                for earlier in skipped:
                    earlier['yielded'] = True
                # 旧入口只认识队首，运行项始终排在等待项之前。
                queue.remove(item)
                queue.insert(queue.index(skipped[0]), item)
            item.pop('testSince', None)
            item.pop('mediumSince', None)
            item.update(running=True, runAt=time.monotonic())
            item.pop('recoveryPoints', None)
            state.pop('pairSince', None)
        self.admitted = True
        return ''

    def track(self, pid):
        # 启动器意外退出后，只要实际构建进程还活着，就不把名额交给下一项。
        with transaction(self.path) as state:
            item = next(q for q in state['queue'] if q['id'] == self.id)
            child = identity(pid)
            if child:
                item['owners'].append(child)

    def close(self):
        with transaction(self.path) as state:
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
    with transaction(path) as state:
        recent = state.get('samples') and 0 <= now - state['samples'][-1][0] <= 6
        head = head_waiter(state)
        tasks = [dict(kind=q['kind'], owner=q['owner'], category=category(q), activity=q.get('activity'),
                      waitReason='' if q['running'] else waiting_reason(state, q, recent),
                      state='running' if q['running'] else 'queued',
                      waitSeconds=max(0, int(q.get('runAt', now) - q['since'])),
                      runSeconds=max(0, int(now - q.get('runAt', now))),
                      detached=bool(q['running'] and identity(q['owners'][0][0]) != q['owners'][0]))
                 for q in state['queue']]
        # 面板不提供配对入口。只有本机 CLI 返回队列引用，回传仍须核对申请方进程。
        if not panel:
            next_item, _ = candidate(state['queue'])
            active = next((e for e in state['queue'] if e['running']), None)
            for task, entry in zip(tasks, state['queue']):
                task['ref'] = entry['id']
                if (active and entry is next_item and entry.get('requester') and not entry.get('peer')
                        and not conflict(active, entry)):
                    task['pairWith'] = active['id']
        # 这是此刻已有条件放行的项数，不预测下一轮采样或用户的决定。
        ready = any(task['state'] == 'queued' and not task['waitReason'] for task in tasks)
        info = dict(availableGiB=round(free, 2), cpu15s=state['cpu'] if recent else None,
                    disk15s=state.get('disk') if recent else None,
                    maxTasks=2, readyTasks=int(ready), pairWait=pair_seconds(state) if recent else None,
                    samplingReason=state.get('reason') if recent else None, tasks=tasks)
        for row, entry in zip(tasks, state['queue']):
            if 'frontAt' not in entry:
                continue  # 旧版申请没有分段时间，不倒推。
            if entry.get('lowMemoryTest'):
                row['lowMemoryTest'] = True
            if entry.get('soloMedium'):
                row['soloMedium'] = True
            end = now if entry['frontAt'] is None else entry['frontAt']
            ahead = min(row['waitSeconds'], max(0, int(end - entry['since'] - entry.get('priorResource', 0))))
            row.update(aheadSeconds=ahead, resourceSeconds=row['waitSeconds']-ahead)
            if entry is head and recent and state.get('held'):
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
                    limits=dict(memoryLow=HIGH, memoryHigh=HIGH, memoryHold=LOW, cpuHigh=BUSY, cpuLow=COOL,
                                pairCpu=PAIR_CPU, pairDisk=PAIR_DISK, pairFree=PAIR_FREE,
                                testFree=TEST_FREE, testWindow=TEST_WINDOW,
                                flexWindow=FLEX_WINDOW, flexTail=FLEX_TAIL,
                                diskHigh=DISK_BUSY, diskLow=DISK_COOL, windowSeconds=WINDOW,
                                recoverySeconds=RECOVERY))
        if recent:
            # 按最后的真实采样点计算，排队者退出后不能靠刷新面板积累稳定时间。
            samples = state['samples']
            end = samples[-1][0]
            stable = int(end - state['coolSince']) if 'coolSince' in state else None
            info['gate'] = dict(held=bool(state.get('held')), stableSeconds=stable,
                                sampleSeconds=min(WINDOW, int(end - samples[0][0])))
            info['gateFreeGiB'] = round(samples[-1][3], 2)
            info['diskHeld'] = bool(state.get('diskHeld'))
        for task, entry in zip(tasks, state['queue']):
            if entry['running'] and entry['kind'] not in ('avd', 'virtualbox'):
                task['job'] = job_usage(entry)
        info['avd'] = avd_status()
    return info
