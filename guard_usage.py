"""本机作业工作集的抽样记录，只用于展示；不参与申请、让行或审批。"""
from contextlib import closing
import ctypes as c
import os
import sqlite3
import subprocess
import time


TTL = 14 * 86400
WINDOW = 20
MINIMUM = 5


class ProcessList(c.Structure):
    # JOBOBJECT_BASIC_PROCESS_ID_LIST：溢出时整次观测作废，不拿部分进程代替整棵树。
    _fields_ = [('assigned', c.c_uint32), ('count', c.c_uint32), ('ids', c.c_size_t * 256)]


class Counters(c.Structure):
    # PROCESS_MEMORY_COUNTERS.WorkingSetSize，不是 PeakJobMemoryUsed（提交量）。
    _fields_ = [('size', c.c_uint32), ('faults', c.c_uint32), ('peak', c.c_size_t),
                ('resident', c.c_size_t), ('rest', c.c_size_t * 6)]


def resident_mib(win, job, launcher):
    pids = ProcessList()
    if (not win.QueryInformationJobObject(job, 3, c.byref(pids), c.sizeof(pids), None)
            or pids.count != pids.assigned or pids.count > len(pids.ids)):
        return None
    total = 0
    for pid in pids.ids[:pids.count]:
        if pid == launcher:
            continue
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
    return (total + 2**20 - 1) // 2**20


def record(path, key, peak, duration, good, now):
    with closing(sqlite3.connect(path, timeout=0.1)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS usage(profile TEXT, stamp INTEGER, peak INTEGER, seconds INTEGER, good INTEGER)')
        db.execute('CREATE INDEX IF NOT EXISTS by_task ON usage(profile, stamp)')
        db.execute('DELETE FROM usage WHERE stamp < ? OR stamp > ?', (now - TTL, now))
        db.execute('INSERT INTO usage VALUES (?,?,?,?,?)', (key, now, peak, duration, int(good)))
        db.execute('DELETE FROM usage WHERE rowid IN (SELECT rowid FROM usage WHERE profile=? '
                   'ORDER BY stamp DESC, rowid DESC LIMIT -1 OFFSET ?)', (key, WINDOW))


def measure(child, win, job, ticket):
    measuring = job and ticket.profile
    if not measuring and not ticket.review:
        return child.wait()
    peak = count = 0
    good = True
    start = last = time.monotonic()
    while True:
        try:
            code = child.wait(timeout=1)
            break
        except subprocess.TimeoutExpired:
            ticket.review_running()
            if not measuring:
                if not ticket.review or ticket.review.finished:
                    return child.wait()
                continue
            now = time.monotonic()
            try:
                value = resident_mib(win, job, os.getpid())
            except (AttributeError, OSError):
                measuring = False
                if not ticket.review or ticket.review.finished:
                    return child.wait()
                continue
            good = good and bool(value) and now - last <= 3
            peak = max(peak, value or 0)
            count += 1
            last = now
    if not measuring:
        return code
    try:
        end = time.monotonic()
        # 退出失败、测量断档、仍有子进程或过短均只记质量，不进入估值。
        valid = (good and not code and count >= 3 and end - last <= 3
                 and resident_mib(win, job, os.getpid()) == 0)
        record(ticket.path.with_suffix('.usage.db'), ticket.profile, peak, int(end-start), valid, int(time.time()))
    except (AttributeError, OSError, sqlite3.Error):
        pass  # 统计不可用不能吞掉实际工作退出码，也不能影响队列回收。
    return code


def summary(db, key, now):
    n, peak, seconds = db.execute('SELECT count(*),max(peak),max(seconds) FROM usage '
                                  'WHERE profile=? AND good=1 AND stamp BETWEEN ? AND ?',
                                  (key, now - TTL, now)).fetchone()
    result = dict(samples=n, minimum=MINIMUM)
    if n >= MINIMUM:
        result.update(peakMiB=peak, maxSeconds=seconds)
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
