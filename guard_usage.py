"""受管进程树的用量采样、历史负载和并行余量估算。"""
from contextlib import closing
import ctypes as c
import json
import os
import sqlite3
import subprocess
import time


TTL = 14 * 86400
WINDOW = 20
MINIMUM = 5


class Accounting(c.Structure):
    # Windows SDK: JOBOBJECT_BASIC_ACCOUNTING_INFORMATION，时间单位与 GetSystemTimes 相同。
    _fields_ = [('user', c.c_int64), ('kernel', c.c_int64), ('period', c.c_int64 * 2),
                ('faults', c.c_uint32), ('total', c.c_uint32), ('active', c.c_uint32), ('ended', c.c_uint32)]


class ProcessList(c.Structure):
    # JOBOBJECT_BASIC_PROCESS_ID_LIST：溢出时整次观测作废，不拿部分进程代替整棵树。
    _fields_ = [('assigned', c.c_uint32), ('count', c.c_uint32), ('ids', c.c_size_t * 256)]


class Counters(c.Structure):
    # PROCESS_MEMORY_COUNTERS.WorkingSetSize，不是 PeakJobMemoryUsed（提交量）。
    _fields_ = [('size', c.c_uint32), ('faults', c.c_uint32), ('peak', c.c_size_t),
                ('resident', c.c_size_t), ('rest', c.c_size_t * 6)]


def job_memory(win, job, launcher):
    pids = ProcessList()
    if (not win.QueryInformationJobObject(job, 3, c.byref(pids), c.sizeof(pids), None)
            or pids.count != pids.assigned or pids.count > len(pids.ids)):
        return None
    total = 0
    members = frozenset(pids.ids[:pids.count]) - {launcher}
    for pid in members:
        handle = c.c_void_p(win.OpenProcess(0x1000, False, pid))
        if not handle:
            return None
        try:
            member, counters = c.c_int(), Counters()
            counters.size = c.sizeof(counters)
            if (not win.IsProcessInJob(handle, job, c.byref(member)) or not member.value
                    or not win.K32GetProcessMemoryInfo(handle, c.byref(counters), counters.size)):
                return None
            total += counters.resident
        finally:
            win.CloseHandle(handle)
    # 共享页可能重复计入，短命子进程可能漏采，不能据此降低实时门槛。
    return (total + 2**20 - 1) // 2**20, members


def resident_mib(win, job, launcher):
    sample = job_memory(win, job, launcher)
    return sample[0] if sample else None


def cpu_seconds(win, job):
    # 用整个作业的累计时间，短命子进程退出后仍能计入相邻两次采样。
    data = Accounting()
    try:
        if win.QueryInformationJobObject(job, 1, c.byref(data), c.sizeof(data), None):
            return (data.user + data.kernel) / 10_000_000
    except (AttributeError, OSError):
        return None  # CPU 不可读时仍可记录内存，不干扰实际任务。


def record(path, key, peak, duration, good, now, cpu=None):
    with closing(sqlite3.connect(path, timeout=0.1)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS usage(profile TEXT, stamp INTEGER, peak INTEGER, seconds INTEGER, good INTEGER)')
        # 保留五列，升级前启动的任务仍能按旧格式追加。旧写入器清理历史时同步清除 CPU。
        db.execute('CREATE TABLE IF NOT EXISTS usage_cpu(sample INTEGER PRIMARY KEY, cpu REAL)')
        db.execute('CREATE TRIGGER IF NOT EXISTS cleanup_cpu AFTER DELETE ON usage '
                   'BEGIN DELETE FROM usage_cpu WHERE sample=OLD.rowid; END')
        db.execute('CREATE INDEX IF NOT EXISTS by_task ON usage(profile, stamp)')
        db.execute('DELETE FROM usage WHERE stamp < ? OR stamp > ?', (now - TTL, now))
        sample = db.execute('INSERT INTO usage VALUES (?,?,?,?,?)', (key, now, peak, duration, int(good)))
        if cpu is not None and good:
            db.execute('INSERT INTO usage_cpu VALUES (?,?)', (sample.lastrowid, cpu))
        db.execute('DELETE FROM usage WHERE rowid IN (SELECT rowid FROM usage WHERE profile=? '
                   'ORDER BY stamp DESC, rowid DESC LIMIT -1 OFFSET ?)', (key, WINDOW))


def update_peak(peak, previous, current, elapsed):
    if peak is None or previous is None or current is None or current < previous or elapsed <= 0:
        return None
    pct = (current - previous) * 100 / (elapsed * (os.cpu_count() or 1))
    return max(peak, min(100, pct))


class RawCounter(c.Structure):
    # PDH_RAW_COUNTER 的时间戳由两个 DWORD 组成。
    _fields_ = [('status', c.c_uint32), ('stamp', c.c_uint32 * 2), ('value', c.c_longlong),
                ('second', c.c_longlong), ('count', c.c_uint32)]


class WslMemory:
    """从同一次 PDH 快照读 PID 和工作集，不进入发行版，也不要求能打开受保护进程。"""
    def __init__(self):
        self.query = c.c_void_p()
        self.counters = []
        self.pid = self.base = None
        try:
            self.pdh = c.WinDLL('pdh')
            if self.pdh.PdhOpenQueryW(None, None, c.byref(self.query)):
                return
            for name in ('ID Process', 'Working Set'):
                handle = c.c_void_p()
                if self.pdh.PdhAddEnglishCounterW(self.query, rf'\Process(vmmemWSL)\{name}', None, c.byref(handle)):
                    return
                self.counters.append(handle)
            self.read()  # 首次加载计数器可能耗时数秒，在排队前预热。
        except (AttributeError, OSError):
            pass  # 缺少计数器不能影响启动或将零占用记入历史。

    def begin(self):
        try:
            if len(self.counters) == 2:
                self.pid, self.base = self.read()
        except (AttributeError, OSError):
            self.pid = self.base = None

    def read(self):
        # 全部实例都未启动时，查询会返回 PDH_NO_DATA，仍需逐项核对 NO_INSTANCE。
        if self.pdh.PdhCollectQueryData(self.query) & 0xffffffff not in (0, 0x800007D5):
            return None, None
        values = []
        for counter in self.counters:
            raw = RawCounter()
            if self.pdh.PdhGetRawCounterValue(counter, None, c.byref(raw)):
                return None, None
            if raw.status == 0x800007D1:  # PDH_CSTATUS_NO_INSTANCE，允许从未启动状态开始测量。
                values.append(0)
            elif raw.status in (0, 1) and raw.value > 0:
                values.append(raw.value)
            else:
                return None, None
        pid, size = values
        return (pid, size) if bool(pid) == bool(size) else (None, None)

    def growth_mib(self):
        if self.base is None:
            return None
        pid, size = self.read()
        if pid is None or (self.pid and pid != self.pid):
            return None  # 采样中断或实例切换，不能拼接两台虚拟机的读数。
        self.pid = pid
        return (max(0, size - self.base) + 2**20 - 1) // 2**20

    def close(self):
        if self.query:
            self.pdh.PdhCloseQuery(self.query)


class StartupPeak:
    """只记启动至就绪的作业工作集；退出过早、采样失败或断档不能产生低估记录。"""
    def __init__(self):
        self.start = self.last = time.monotonic()
        self.peak = self.count = 0
        self.complete = True

    def add(self, value, now):
        self.complete &= bool(value) and 0 < now - self.last <= 3
        self.last = now
        self.count += 1
        self.peak = max(self.peak, value or 0)

    def finish(self, ticket):
        if not ticket.profile or not self.complete or self.count < 3 or self.last - self.start < 3:
            return
        try:
            record(ticket.path.with_suffix('.usage.db'), ticket.profile, self.peak,
                   int(self.last - self.start), True, int(time.time()))
        except (OSError, sqlite3.Error):
            pass  # 不让统计故障中断服务或留住启动名额。


def service_start(child, win, job, ticket):
    if not job or not ticket.profile:
        return child.wait(timeout=15)
    startup = StartupPeak()
    while True:
        remaining = 15 - (time.monotonic() - startup.start)
        if remaining <= 0:
            if child.poll() is not None:
                return child.returncode
            startup.finish(ticket)
            raise subprocess.TimeoutExpired('service', 15)
        try:
            return child.wait(timeout=min(1, remaining))
        except subprocess.TimeoutExpired:
            try:
                value = resident_mib(win, job, os.getpid())
            except (AttributeError, OSError):
                value = None
            startup.add(value, time.monotonic())


def measure(child, win, job, ticket, wsl=None):
    measuring = job and ticket.profile
    peak = count = 0
    good = True
    start = last = time.monotonic()
    # Linux 编译器不属于 Windows 启动器作业，不能把它的 CPU 误报为轻负载。
    previous_cpu = cpu_seconds(win, job) if measuring and not wsl else None
    cpu_peak = 0 if previous_cpu is not None else None
    while True:
        # 识别可能在排队时已经结束。只有采样或复核仍需进行时才定时唤醒。
        if not measuring and (not ticket.review or ticket.review.finished):
            return child.wait()
        try:
            code = child.wait(timeout=1)
            break
        except subprocess.TimeoutExpired:
            ticket.review_running()
            if not measuring:
                continue
            now = time.monotonic()
            try:
                value = resident_mib(win, job, os.getpid())
                if wsl:
                    growth = wsl.growth_mib()
                    value = value + growth if value and growth is not None else None
                else:
                    current = cpu_seconds(win, job)
                    cpu_peak = update_peak(cpu_peak, previous_cpu, current, now - last)
                    previous_cpu = current
            except (AttributeError, OSError):
                measuring = False
                continue
            good = good and bool(value) and now - last <= 3
            peak = max(peak, value or 0)
            count += 1
            last = now
    if not measuring:
        return code
    try:
        end = time.monotonic()
        # 作业计数器在进程退出后仍有效，最后不足一秒的计算也要纳入。
        if wsl:
            growth = wsl.growth_mib()
            good = good and growth is not None and bool(wsl.pid)
            peak = max(peak, growth or 0)
        else:
            cpu_peak = update_peak(cpu_peak, previous_cpu, cpu_seconds(win, job), end - last)
        # 退出失败、测量断档、仍有子进程或过短均只记质量，不进入估值。
        valid = (good and not code and count >= 3 and end - last <= 3
                 and resident_mib(win, job, os.getpid()) == 0)
        record(ticket.path.with_suffix('.usage.db'), ticket.profile, peak, int(end-start), valid, int(time.time()),
               round(cpu_peak, 1) if cpu_peak is not None else None)
    except (AttributeError, OSError, sqlite3.Error):
        pass  # 统计不可用不能吞掉实际工作退出码，也不能影响队列回收。
    return code


def summary(db, key, now):
    has_cpu = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_cpu'").fetchone()
    counters = ('count(cpu),max(cpu) FROM usage LEFT JOIN usage_cpu ON sample=usage.rowid AND cpu BETWEEN 0 AND 100 '
                if has_cpu else '0,NULL FROM usage ')
    n, peak, seconds, measured, cpu = db.execute(
        'SELECT count(*),max(peak),max(seconds),' + counters +
        'WHERE profile=? AND good=1 AND stamp BETWEEN ? AND ? '
        "AND typeof(peak)='integer' AND peak>0 AND typeof(seconds)='integer' AND seconds>=3",
        (key, now - TTL, now)).fetchone()
    result = dict(samples=n, minimum=MINIMUM)
    if n >= MINIMUM:
        result.update(peakMiB=peak, maxSeconds=seconds)
        if measured >= MINIMUM:
            result.update(peakCpuPct=cpu)
            result['assessment'] = '历史负载较低' if light(result) else '历史负载需留意'
    return result


def light(usage):
    return ('peakCpuPct' in usage and usage['peakMiB'] <= 1024
            and usage['peakCpuPct'] <= 10 and usage['maxSeconds'] <= 60)


def snapshot(path, queue_db, incoming, win, job_name):
    """写锁外读取全部运行作业的历史和当前工作集，缺一项就不提供完整余量估算。"""
    path = path.with_suffix('.usage.db')
    history, growth = {}, {}
    try:
        if not path.is_file():
            return history, growth
        row = queue_db.execute('SELECT data FROM guard WHERE id=1').fetchone()
        queue = json.loads(row[0])['queue'] if row else []
        profiles = {q.get('profile') for q in queue} | {incoming}
        profiles.discard(None)
        if profiles:
            now = int(time.time())
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.1)) as db:
                history = {key: summary(db, key, now) for key in profiles}
        for active in (q for q in queue if q['running']):
            peak = history.get(active.get('profile'), {}).get('peakMiB')
            if not peak:
                continue
            job = c.c_void_p(win.OpenJobObjectW(4, False, job_name(active.get('job', active['id']))))
            if not job:
                continue
            try:
                current = resident_mib(win, job, active['owners'][0][0])
            finally:
                win.CloseHandle(job)
            if current:
                # 超出历史峰值的部分已从系统可用内存扣除，不再重复计入剩余增长。
                growth[active['id']] = max(0, peak - current)
    except (AttributeError, OSError, sqlite3.Error, TypeError, ValueError):
        pass  # 缺失读数时仍保留已知用量；第三、四项必须有完整读数。
    return history, growth
