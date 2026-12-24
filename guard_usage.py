"""受管进程树的实时工作集和历史试算。历史记录只用于展示。"""
from contextlib import closing
import ctypes as c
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
    # 不去重共享页，保守计入；短命子进程可能漏采，不能当作真实峰值或放行依据。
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


def measure(child, win, job, ticket):
    measuring = job and ticket.profile
    peak = count = 0
    good = True
    start = last = time.monotonic()
    previous_cpu = cpu_seconds(win, job) if measuring else None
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
    counters = ('count(cpu),max(cpu) FROM usage LEFT JOIN usage_cpu ON sample=usage.rowid '
                if has_cpu else '0,NULL FROM usage ')
    n, peak, seconds, measured, cpu = db.execute(
        'SELECT count(*),max(peak),max(seconds),' + counters +
        'WHERE profile=? AND good=1 AND stamp BETWEEN ? AND ?', (key, now - TTL, now)).fetchone()
    result = dict(samples=n, minimum=MINIMUM)
    if n >= MINIMUM:
        result.update(peakMiB=peak, maxSeconds=seconds)
        if measured >= MINIMUM:
            # 只描述过往负载，不能代替本次范围核验、内存保护线或用户确认。
            light = peak <= 1024 and cpu <= 10 and seconds <= 60
            result.update(peakCpuPct=cpu, assessment='历史负载较低' if light else '历史负载需留意')
    return result


def annotate(info, queue, chosen, path, win, job_name, reserve):
    """锁外试算，只读已经生成的摘要；不得更改候选、等待原因或资源计时。"""
    path = path.with_suffix('.usage.db')
    rows = info['tasks']
    profiles = [(row, item['profile']) for row, item in zip(rows, queue) if item.get('profile')]
    if not profiles:
        return
    for row, _ in profiles:
        row['usage'] = dict(samples=0, minimum=MINIMUM)
    if chosen:
        rows[queue.index(chosen)]['trial'] = dict(note='样本不足')
    if not path.is_file():
        return
    try:
        now = int(time.time())
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.1)) as db:
            for row, key in profiles:
                row['usage'] = summary(db, key, now)
        if not chosen:
            return
        active = queue[0]
        row = rows[queue.index(chosen)]
        running = rows[0].get('usage', {}).get('peakMiB')
        waiting = row.get('usage', {}).get('peakMiB')
        if not running or not waiting:
            row['trial'] = dict(note='样本不足')
            return
        row['trial'] = dict(note='运行项用量不完整')
        job = c.c_void_p(win.OpenJobObjectW(4, False, job_name(active['id'])))
        if not job:
            return
        try:
            current = resident_mib(win, job, active['owners'][0][0])
        finally:
            win.CloseHandle(job)
        if not current or current > running:
            return
        growth = running - current
        left = info['availableGiB'] - (growth + waiting) / 1024
        row['trial'] = dict(note='仅试算', remainingGiB=round(left, 2), reserveGiB=reserve,
                            growthMiB=growth, pendingMiB=waiting, meetsReserve=left >= reserve)
    except (AttributeError, OSError, sqlite3.Error):
        for row, _ in profiles:
            row.pop('usage', None)
            row.pop('trial', None)
