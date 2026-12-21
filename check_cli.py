"""两份受管 CLI 的端到端冒烟。只在队列空闲时手动跑，子进程只查询作业、短暂休眠。"""
import ctypes as c
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def probe(number, value):
    assert value == '含 空格 & 文本', value
    assert int(os.environ['GOMAXPROCS']) <= 4 and int(os.environ['CARGO_BUILD_JOBS']) <= 4
    rate = (c.c_uint32 * 2)()
    kernel = c.WinDLL('kernel32', use_last_error=True)
    # pip/venv/Herdr 也可能有自己的外层作业。核对目标作业的实际成员关系，而非默认作业。
    kernel.OpenJobObjectW.restype = c.c_void_p
    job = c.c_void_p(kernel.OpenJobObjectW(4, False, 'Local\\AgentGuard-' + os.environ['AGENT_GUARD_RUNNING']))
    assert job, c.get_last_error()
    try:
        member = c.c_int()
        assert kernel.IsProcessInJob(c.c_void_p(-1), job, c.byref(member)) and member.value
        assert kernel.QueryInformationJobObject(job, 15, c.byref(rate), c.sizeof(rate), None), c.get_last_error()
    finally:
        kernel.CloseHandle(job)
    assert rate[0] & 5 == 5 and 0 < rate[1] <= 40000 // kernel.GetActiveProcessorCount(0xffff), list(rate)
    if number == '0':
        result = subprocess.run(['agent-guard.exe', 'run', '--', sys.executable, '-I', '-S',
                                 '-c', 'import sys;sys.exit(6)'], timeout=8)
        assert result.returncode == 6, result.returncode
    start = time.monotonic()
    time.sleep(0.6)
    print(json.dumps([number, start, time.monotonic(), rate[1]]))
    return int(number)


def smoke(exe):
    def status():
        return json.loads(subprocess.check_output([exe, 'status'], timeout=6))['tasks']
    assert not status(), '先等待现有任务结束'
    children = []
    for n in ('0', '7'):
        cmd = [exe, 'run', '--', sys.executable, '-B', '-S', str(Path(__file__).resolve()), 'probe', n, '含 空格 & 文本']
        children.append(subprocess.Popen(cmd, stdout=subprocess.PIPE))
        if n == '0':
            until = time.monotonic() + 3
            while not status():
                assert time.monotonic() < until and children[0].poll() is None
                time.sleep(.04)
    outputs = [p.communicate(timeout=85)[0] for p in children]
    codes = [p.returncode for p in children]
    assert codes == [0, 7], codes
    rows = [json.loads(out) for out in outputs]
    assert rows[0][2] <= rows[1][1] and not status(), rows
    print('FIFO, exit code, inherited quota and clean release PASS', rows)


if __name__ == '__main__':
    if sys.argv[1] == 'probe':
        sys.exit(probe(*sys.argv[2:]))
    smoke(sys.argv[1])
