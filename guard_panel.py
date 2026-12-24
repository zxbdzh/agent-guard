"""面板可见时才读取的补充信息；不持调度锁、不启动模拟器。"""
import ctypes as c
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from agent_guard import job_name, win


class Accounting(c.Structure):
    # Windows SDK: JOBOBJECT_BASIC_ACCOUNTING_INFORMATION，时间单位与 GetSystemTimes 相同。
    _fields_ = [('user', c.c_int64), ('kernel', c.c_int64), ('period', c.c_int64 * 2),
                ('faults', c.c_uint32), ('total', c.c_uint32), ('active', c.c_uint32), ('ended', c.c_uint32)]


class ExtendedLimits(c.Structure):
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION：前 9 项是 BasicLimitInformation，SIZE_T 随指针宽度变化。
    _fields_ = [('processTime', c.c_int64), ('jobTime', c.c_int64), ('flags', c.c_uint32),
                ('minSet', c.c_size_t), ('maxSet', c.c_size_t), ('processLimit', c.c_uint32),
                ('affinity', c.c_size_t), ('priority', c.c_uint32), ('schedule', c.c_uint32),
                ('io', c.c_uint64 * 6), ('processBytes', c.c_size_t), ('jobBytes', c.c_size_t),
                ('peakProcess', c.c_size_t), ('peakJob', c.c_size_t)]


def job_usage(ticket):
    # 启动和退出的瞬间作业可能不存在；只查询该名额的作业，不用 PID 猜归属。
    handle = c.c_void_p(win.OpenJobObjectW(4, False, job_name(ticket.get('job', ticket['id']))))
    if not handle:
        return None
    try:
        usage, limits = Accounting(), ExtendedLimits()
        if not (win.QueryInformationJobObject(handle, 1, c.byref(usage), c.sizeof(usage), None)
                and win.QueryInformationJobObject(handle, 9, c.byref(limits), c.sizeof(limits), None)):
            return None
        # PeakJobMemoryUsed 是提交量峰值，不是此刻占用的物理内存。
        # 作业 CPU 按经过的时间和逻辑处理器数折算，不再为分母额外采整机 CPU。
        return dict(started=ticket['runAt'], processes=usage.active, peakMiB=round(limits.peakJob / 2**20),
                    cpuTicks=usage.user + usage.kernel, atTicks=time.monotonic_ns() // 100,
                    processors=win.GetActiveProcessorCount(0xffff))
    finally:
        win.CloseHandle(handle)


def screen_reason(item):
    # 控制器的未知错误可能含路径和包名，只返回本地固定短语。
    reason = item.get('reason') or ''
    if item['state'] == 'queued':
        if reason.startswith('等待本机资源'):
            return '等待本机资源'
        if reason.startswith('资源调度器不可用'):
            return '调度器暂不可用'
        return {'主屏独占排队': '主屏独占排队中', '等其他任务释放后独占主屏': '等待独占主屏',
                '主屏正在独占': '其他任务正单独使用模拟器', '等待人工交还': '等待交还屏幕',
                '应用已被占用': '应用已被占用', '两块屏幕都在使用': '两块屏幕都在使用',
                '应用未在副屏就绪，排队尝试主屏': '副屏未就绪，等待主屏'}.get(reason)
    if item['state'] == 'failed':
        if reason.startswith('模拟器已退出'):
            return '模拟器已退出，请核对上次操作后重新申请'
        if reason.startswith(('ADB 请求失败', 'ADB 设备离线', 'ADB 连接已断开', 'ADB 请求超时')):
            return '连接超时，请先核对上次操作' if reason.startswith('ADB 请求超时') else '连接中断，请先核对上次操作'
        return {'目标应用未安装': '目标应用未安装', '等待设备状态超时': '等待设备超时',
                'scrcpy exit': '投屏进程已退出', 'server closed before first frame': '投屏连接已断开'}.get(reason)


def avd_status():
    # 可选接入：设置 AGENT_GUARD_AVD（设备名）后才读同级 agent-avd 的只读入口。
    # 无 device 的 status 不续租、不接管，超时只丢这一节。
    if not os.environ.get('AGENT_GUARD_AVD'):
        return None
    script = Path(__file__).resolve().parents[1] / 'agent-avd' / 'agent.py'
    try:
        raw = subprocess.check_output([sys.executable, '-E', '-S', '-B', '-X', 'utf8', str(script), 'status'],
                                      cwd=script.parent, stderr=subprocess.DEVNULL, timeout=1.2,
                                      creationflags=subprocess.CREATE_NO_WINDOW)
        data = json.loads(raw)
        if data['avd'] != os.environ['AGENT_GUARD_AVD'] or not isinstance(data['running'], bool):
            return None
        # 只在本次快照里按包名关联显示名，不返回包名、设备标识或原始错误。
        labels = {'com.android.settings': '设置', 'com.google.android.settings.intelligence': '设置',
                  'com.google.android.documentsui': '文件', 'com.android.documentsui': '文件'}
        for item in data['tasks']:
            pkg, label = item.get('packageName'), item.get('appName')
            if (pkg and isinstance(label, str) and label.isprintable() and 0 < len(label) <= 96
                    and label.strip() and label.strip() != pkg):
                labels.setdefault(pkg, label.strip())
        tasks = []
        for item in data['tasks']:
            if item['state'] not in ('queued', 'starting', 'human', 'active', 'failed'):
                return None
            screen = item['display']
            tasks.append(dict(owner=item['owner'], state=item['state'], exclusive=item['exclusive'],
                              display=int(screen) if screen is not None else None,
                              queueSeconds=item['queueSeconds'], window=item['window']))
            if name := labels.get(item.get('packageName')):
                tasks[-1]['appName'] = name
            if reason := screen_reason(item):
                tasks[-1]['reason'] = reason
        return dict(running=data['running'], idleSeconds=data.get('idleSeconds'), tasks=tasks)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        return None
