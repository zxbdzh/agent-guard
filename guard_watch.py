"""自定义监听服务：本机确认就绪后归还名额，后续繁忙时只暂停新申请。"""
import ctypes as c
import os
import sqlite3
import subprocess
import sys
import time
from typing import NamedTuple

from agent_guard import WINDOW, win
from guard_panel import Accounting
from guard_usage import StartupPeak, job_memory


class JobIO(c.Structure):
    # JOBOBJECT_BASIC_AND_IO_ACCOUNTING_INFORMATION，累计时间和读写量包括已退出的子进程。
    _fields_ = [('basic', Accounting), ('operations', c.c_uint64 * 3), ('bytes', c.c_uint64 * 3)]


class Sample(NamedTuple):
    at: float
    cpu: int
    io: int
    memory: int
    created: int
    members: frozenset


def sample(job):
    data = JobIO()
    memory = job_memory(win, job, os.getpid())
    if not memory or not memory[0] or not win.QueryInformationJobObject(job, 8, c.byref(data), c.sizeof(data), None):
        return None
    basic = data.basic
    if basic.active != len(memory[1]) + 1:
        return None
    return Sample(time.monotonic(), basic.user + basic.kernel, sum(data.bytes[:2]), memory[0], basic.total, memory[1])


def endpoints(members):
    # TCP_TABLE_OWNER_PID_LISTENER 只读系统监听表，不探测端口。IPv4 / IPv6 行末均为所属 PID。
    query = c.WinDLL('iphlpapi').GetExtendedTcpTable
    result = set()
    for family, width in ((2, 6), (23, 14)):
        size = c.c_uint32(16384)
        for _ in range(2):
            if not 4 <= size.value <= 2**20:
                return None
            rows = (c.c_uint32 * ((size.value + 3) // 4))()
            code = query(rows, c.byref(size), False, family, 3, 0)
            if code != 122:  # ERROR_INSUFFICIENT_BUFFER
                break
        if code or 1 + rows[0] * width > len(rows):
            return None
        for end in range(width, rows[0] * width + 1, width):
            if rows[end] in members:
                result.add(tuple(rows[end - width + 1:end + 1]))
    return result


def readiness(point, ready_file):
    if ready_file is not None:
        return ready_file.is_file() and not ready_file.is_symlink()
    # 调试端口不能作为应用就绪的证据。
    if '--inspect' in os.environ.get('NODE_OPTIONS', ''):
        return None
    return endpoints(point.members)


def load(before, now):
    # 按单核时间衡量，避免多核机器上单线程编译看起来几乎没有占用。
    seconds = now.at - before.at
    if not 0 < seconds <= 3 or now.cpu < before.cpu or now.io < before.io:
        return None
    cpu = (now.cpu - before.cpu) / 10**7 / seconds
    io = (now.io - before.io) / 2**20 / seconds
    growth = (now.memory - before.memory) / seconds
    if cpu >= .5 or io >= 8 or growth >= 64:
        return 'busy'
    if cpu <= .2 and io <= 1 and growth <= 8:
        return 'quiet'
    return 'active'


def quiet_wait(job):
    # 交回许可只是协议的一半；还要确认整棵作业树没有增员或持续工作。
    previous = since = None

    def stable(idle):
        nonlocal previous, since
        try:
            point = sample(job) if idle else None
        except (OSError, AttributeError):
            point = None
        if (not point or not previous or point.members != previous.members or point.created != previous.created
                or load(previous, point) != 'quiet'):
            since = None
        elif since is None:
            since = previous.at
        previous = point
        return since is not None and point.at - since >= WINDOW

    return stable

def supervise(child, ticket, job, ready_file, verify):
    previous = signal = quiet_since = None
    busy = False
    startup = StartupPeak()
    while True:
        try:
            return child.wait(timeout=1 if ticket.admitted else 2)
        except subprocess.TimeoutExpired:
            pass
        if ticket.admitted:
            ticket.review_running()
        try:
            point = sample(job)
            current = readiness(point, ready_file) if point and ticket.admitted else None
        except (OSError, AttributeError):
            point = current = None
        if ticket.admitted:
            startup.add(point.memory if point else None, time.monotonic())
        level = load(previous, point) if point and previous else None
        if (level != 'quiet' or (ticket.admitted and (not current or current != signal
                or point.members != previous.members or point.created != previous.created))):
            quiet_since = None
        elif quiet_since is None:
            quiet_since = previous.at
        previous, signal = point, current
        try:
            if ticket.admitted:
                if quiet_since is None or point.at - quiet_since < WINDOW:
                    continue
                # 复核脚本期间子进程仍在运行。变化、退出或采样断档均不能沿用之前的就绪信号。
                if not verify():
                    print('[agent-guard] 监听入口已变化，保留名额至退出', file=sys.stderr, flush=True)
                    return child.wait()
                if (child.poll() is not None or time.monotonic() - point.at > 1
                        or readiness(point, ready_file) != current):
                    quiet_since = None
                    continue
                ticket.close(listening=True)
                if not ticket.admitted:
                    startup.finish(ticket)
                    print('[agent-guard] 监听已就绪，已归还名额', file=sys.stderr, flush=True)
            elif level == 'busy' and not busy:
                ticket.listener_load(True)
                busy = True
            elif busy and quiet_since is not None and point.at - quiet_since >= 5:
                ticket.listener_load(False)
                busy = False
        except (OSError, AttributeError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
            # 临时占锁或读取失败不结束原服务，重新积累连续样本。
            quiet_since = None
