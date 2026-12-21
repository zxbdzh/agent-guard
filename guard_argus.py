"""只读取同一用户已启用的 Argus 概览；不启动进程、不改设置、不访问历史文件。"""
import _winapi as io
import ctypes as c
import json
import os
import time

from agent_guard import check, win

# Argus v0.9.1: crates/argus-service/src/user_pipe.rs 与 argus-app/src/automation/protocol.rs。
# 这是展示用的可选来源。对端升级、拒绝、忙碌或断开时，不重试，不影响任务放行。
QUERY = b'{"protocol":1,"query":{"kind":"overview"}}'
security = c.WinDLL('advapi32', use_last_error=True)


def user_sid(process):
    token = c.c_void_p()
    check(security.OpenProcessToken(process, 8, c.byref(token)))  # TOKEN_QUERY
    try:
        def field(kind):
            data, size = c.create_string_buffer(512), c.c_uint32()
            check(security.GetTokenInformation(token, kind, data, len(data), c.byref(size)))
            return data

        def sid(kind):
            data, value = field(kind), c.c_wchar_p()
            check(security.ConvertSidToStringSidW(c.c_void_p.from_buffer(data), c.byref(value)))
            try:
                return value.value
            finally:
                win.LocalFree(value)

        # 和 Argus 官方客户端一样，不信任受限、应用容器或低完整性进程。
        if (security.IsTokenRestricted(token) or c.c_uint32.from_buffer(field(29)).value
                or int(sid(25).rsplit('-', 1)[1]) < 0x2000):
            raise PermissionError('Argus 身份不符')
        return sid(1)
    finally:
        win.CloseHandle(token)


def session(pid):
    result = c.c_uint32()
    check(win.ProcessIdToSessionId(pid, c.byref(result)))
    return result.value


def verify_server(pipe, owner, desktop):
    pid = c.c_uint32()
    check(win.GetNamedPipeServerProcessId(c.c_void_p(pipe), c.byref(pid)))
    process = c.c_void_p(win.OpenProcess(0x1000, False, pid.value))
    check(process)
    try:
        if session(pid.value) != desktop or user_sid(process) != owner:
            raise PermissionError('Argus 不在当前桌面')
    finally:
        win.CloseHandle(process)


def overview():
    owner, desktop = user_sid(c.c_void_p(-1)), session(os.getpid())
    name = rf'\\.\pipe\Argus.Automation.dev.argus.taskmanager.{desktop}.{owner}'
    # 仅允许识别调用方。连接繁忙就放弃，不能为侧栏占住 Argus 的唯一通道。
    pipe = io.CreateFile(name, 3, 0, 0, io.OPEN_EXISTING, io.FILE_FLAG_OVERLAPPED | 0x110000, 0)
    try:
        verify_server(pipe, owner, desktop)
        deadline = time.monotonic() + 0.25

        def finish(op, error):
            if error == io.ERROR_IO_PENDING:
                left = max(0, int((deadline - time.monotonic()) * 1000))
                if io.WaitForSingleObject(op.event, left) != io.WAIT_OBJECT_0:
                    op.cancel()
                    op.GetOverlappedResult(True)
                    raise TimeoutError()
            count, error = op.GetOverlappedResult(True)
            if error or not count:
                raise OSError('Argus 连接中断')
            return count

        def read(size):
            data = bytearray()
            while len(data) < size:
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                op, error = io.ReadFile(pipe, size - len(data), overlapped=True)
                finish(op, error)
                data.extend(op.getbuffer())
            return data

        frame = len(QUERY).to_bytes(4, 'little') + QUERY
        if finish(*io.WriteFile(pipe, frame, overlapped=True)) != len(frame):
            raise OSError('Argus 请求不完整')
        size = int.from_bytes(read(4), 'little')
        if not 0 < size <= 1024 * 1024:
            raise ValueError('Argus 响应长度异常')
        return json.loads(read(size))['answer']
    finally:
        io.CloseHandle(pipe)


def latest():
    try:
        data = overview()
        age = data['sampleAgeSeconds']
        cpu = data['cpu']['usagePercent']
        total, free = (data['memory'][k] for k in ('totalMiB', 'availableMiB'))
        disks = [d['activePercent'] for d in data['disks']]
        if (any(type(x) not in (int, float) for x in (age, cpu, total, free, *disks))
                or not 0 <= age <= 6 or not 0 <= free <= total or not 0 < total < 2**40
                or not disks or not all(0 <= n <= 100 for n in (cpu, *disks))):
            return None
        return dict(source='Argus', cpu=cpu, disk=max(disks), ageSeconds=age,
                    totalGiB=round(total / 1024, 2), availableGiB=round(free / 1024, 2))
    except (OSError, ValueError, TypeError, KeyError, IndexError, RecursionError, OverflowError):
        return None
