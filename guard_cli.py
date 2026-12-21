"""agent-guard status [--panel] | run [--project DIR] [--medium|--service] -- PROGRAM ARG...
agent-guard pair ask|allow|deny WAITING_REF RUNNING_REF"""
import hashlib
import ctypes as c
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_guard import NOTICE, Ticket, check, identity, inherited_slot, job_name, pair_request, status, win


def cap_job(ticket_id):
    # 只把本次启动器和它新建的进程树放进 Windows 作业，不修改终端、Agent 或全机环境。
    # 即使 npm 脚本等间接启动了不识别并行参数的编译器，也限制总 CPU 时间。
    job = c.c_void_p(win.CreateJobObjectW(None, job_name(ticket_id)))
    check(job)
    try:
        processors = win.GetActiveProcessorCount(0xffff)
        check(processors)
        rate = min(10000, 40000 // processors)
        limits = (c.c_uint32 * 2)(0x01 | 0x04, rate)  # ENABLE | HARD_CAP
        check(win.SetInformationJobObject(job, 15, c.byref(limits), c.sizeof(limits)))
        check(win.AssignProcessToJobObject(job, c.c_void_p(-1)))
        # 保持句柄至命令退出，嵌套启动器才能按名检查归属；绝不设置 KILL_ON_JOB_CLOSE。
        return job, rate
    except BaseException:
        win.CloseHandle(job)
        raise


def bound(value, maximum):
    return str(min(int(value), maximum)) if value and value.isdecimal() and int(value) else str(maximum)


def bounded_args(args, flags, maximum, default=None):
    # 已有更小的并行度照旧；拒绝无界值或复杂冲突，不篡改测试程序自己的参数。
    end = args.index('--') if '--' in args else len(args)
    found = False
    for i in range(1, end):
        for flag in flags:
            arg = args[i]
            if arg == flag:
                if i + 1 >= end or not args[i+1].isdigit():
                    raise ValueError(f'{flag} 需要明确的并行数')
                args[i+1] = bound(args[i+1], maximum)
            elif arg.startswith(flag + '=') or (flag == '-j' and arg.startswith('-j')):
                prefix = flag + '=' if arg.startswith(flag + '=') else flag
                count = arg[len(prefix):]
                if not count.isdigit():
                    raise ValueError(f'{flag} 需要明确的并行数')
                args[i] = prefix + bound(count, maximum)
            else:
                continue
            found = True
    if not found and default:
        args[1:1] = default


def plan(argv, environ):
    if not argv or not argv[0]:
        raise ValueError('缺少可执行程序')
    if environ.get('AGENT_GUARD_RUNNING') and not re.fullmatch('[a-f0-9]{32}', environ['AGENT_GUARD_RUNNING']):
        raise ValueError('未知的嵌套标记，请在原启动入口重试')
    args = list(argv)
    env = dict(environ)
    for name in ('GOMAXPROCS', 'CARGO_BUILD_JOBS', 'CMAKE_BUILD_PARALLEL_LEVEL', 'RAYON_NUM_THREADS'):
        env[name] = bound(env.get(name), 4)
    tool = Path(args[0]).stem.lower()
    # 只认明确指名测试器的调用；不能给未知的 package.json 脚本乱加选项。
    if tool in ('pnpm', 'yarn', 'npx', 'npm'):
        offset = 3 if args[1:3] == ['exec', '--'] else 2 if args[1:2] == ['exec'] else 1
        if len(args) > offset and args[offset] in ('jest', 'vitest') and (offset > 1 or tool != 'npm'):
            name, inner, _ = plan(args[offset:], environ)
            return name, args[:offset] + inner, env
    kind = 'build'
    if tool == 'go':
        kind = 'go'
        if len(args) > 1 and args[1] in ('build', 'test', 'install', 'generate', 'vet', 'list'):
            # -p 属于 go 子命令，不能加在 go 前或传给被测试的程序。
            end = next((i for i, arg in enumerate(args) if arg in ('-args', '--')), len(args))
            head = args[1:end]
            bounded_args(head, ('-p',), int(env['GOMAXPROCS']), ['-p', env['GOMAXPROCS']])
            args = args[:1] + head + args[end:]
    elif tool in ('cargo', 'cmake', 'ninja'):
        kind = tool
        if tool == 'cargo':
            bounded_args(args, ('-j', '--jobs'), int(env['CARGO_BUILD_JOBS']))
        elif tool == 'cmake' and '--build' in args:
            bounded_args(args, ('-j', '--parallel'), int(env['CMAKE_BUILD_PARALLEL_LEVEL']))
        elif tool == 'ninja':
            bounded_args(args, ('-j',), 4, ['-j', '4'])
    elif tool in ('gradle', 'gradlew'):
        kind = 'gradle'
        bounded_args(args, ('--max-workers',), 4, ['--max-workers=4'])
        if '--daemon' in args:
            raise ValueError('受管 Gradle 请移除 --daemon，使用单次构建')
        if '--no-daemon' not in args:
            args.insert(1, '--no-daemon')
    elif tool in ('vitest', 'jest'):
        kind = tool
        single = ('--runInBand', '-i') if tool == 'jest' else ('--no-file-parallelism',)
        flags = ('--maxWorkers', '--max-workers', '-w') if tool == 'jest' else ('--maxWorkers', '--max-workers')
        if not any(x in args for x in single):
            bounded_args(args, flags, 2, ['--maxWorkers=2'])
    return kind, args, env


def resolve(program):
    # 不在工作目录隐式寻找同名程序。项目内脚本须显式带路径，如 .\gradlew.bat。
    if os.path.dirname(program):
        path = Path(program)
        if not path.is_file():
            raise ValueError('指定的程序不存在，请传完整文件名')
        return str(path.absolute())
    candidates = [program] if Path(program).suffix else [program + ext for ext in ('.exe', '.com', '.cmd', '.bat')]
    for folder in os.get_exec_path():
        if os.path.isabs(folder):
            for name in candidates:
                path = Path(folder) / name
                if path.is_file():
                    return str(path.absolute())
    raise ValueError('未找到可执行程序，请检查 PATH 或传绝对路径')


def validate(args):
    suffix = Path(args[0]).suffix.lower()
    if suffix not in ('.exe', '.com', '.bat', '.cmd'):
        raise ValueError('请显式指定解释器或 Windows 可执行程序')
    # Windows 批处理始终经 cmd 解析，含元字符的参数应改走实际的 exe 入口。
    if suffix in ('.bat', '.cmd') and any(re.search(r'[\r\n"&|<>^%!()]', a) for a in args):
        raise ValueError('批处理参数含命令解释符；请改用可执行文件直接传参')


def wait_for_turn(ticket, parent):
    announced = reminded = False
    lock_retries = 0
    while True:
        if parent is not None and identity(parent[0]) != parent:
            raise ValueError('发起任务的进程已退出，取消排队')
        try:
            why = ticket.poll()
        except sqlite3.OperationalError as exc:
            # 只重试尚未放行的原申请；持续占锁或其他数据库错误仍停止，绝不重放工作命令。
            if getattr(exc, 'sqlite_errorcode', None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or lock_retries >= 2:
                raise
            lock_retries += 1
            time.sleep(2)
            continue
        lock_retries = 0
        if not why:
            return
        if not announced:
            if ticket.requester:
                print('[agent-guard] 本申请 ' + ticket.id + '，仅在 status 出现 pairWith 时可由原 Agent 询问并行',
                      file=sys.stderr, flush=True)
            print(f'[agent-guard] 排队：{why}', file=sys.stderr, flush=True)
            announced = True
        if not reminded and time.monotonic() - ticket.started >= NOTICE:
            print(f'[agent-guard] 等待已满 5 分钟：{why}。已保留位置，可先做独立工作。', file=sys.stderr, flush=True)
            reminded = True
        time.sleep(2)


def caller():
    # pip 的 exe 会一直等待 Python；真正取消排队的是启动 exe 的终端或脚本。
    pid = os.getppid()
    handle = c.c_void_p(win.OpenProcess(0x1000, False, pid))
    check(handle)
    try:
        image, size = c.create_unicode_buffer(32768), c.c_uint32(32768)
        check(win.QueryFullProcessImageNameW(handle, 0, image, c.byref(size)))
        if Path(image.value).name.lower() == 'agent-guard.exe':
            # PROCESS_BASIC_INFORMATION 最后一项是创建者的 PID。
            info = (c.c_size_t * 6)()
            if c.WinDLL('ntdll').NtQueryInformationProcess(handle, 0, info, c.sizeof(info), None):
                raise ValueError('无法确认受管任务的发起进程')
            pid = info[5]
        return identity(pid)
    finally:
        win.CloseHandle(handle)


def parent_pid(pid):
    handle = c.c_void_p(win.OpenProcess(0x1000, False, pid))
    if not handle:
        return None
    try:
        info = (c.c_size_t * 6)()
        if c.WinDLL('ntdll').NtQueryInformationProcess(handle, 0, info, c.sizeof(info), None):
            return None
        return info[5]
    finally:
        win.CloseHandle(handle)


def requester(*, parent=False):
    # 终端编号只用于查找。校验调用进程确属该终端；同一 Agent 另开一个子终端不能代答。
    key = os.getenv('HC_TERMINAL_ID', '')
    if not re.fullmatch('t[a-z0-9]{1,16}', key):
        return None
    try:
        hc = Path(os.environ['LOCALAPPDATA']) / 'Programs/herdr-core/hc.exe'

        def terminal(address):
            data = json.loads(subprocess.check_output([str(hc), 'get', address, '--json'],
                              stderr=subprocess.DEVNULL, timeout=3))
            if data['address'] != address or data['state'] != 'live':
                raise ValueError('终端已切换')
            return data

        here = terminal(key)
        pid, child = os.getpid(), None
        for _ in range(16):
            current = identity(pid)
            if not current or (child and current[1] > child[1]):
                return None
            if pid == here['pid']:
                if not parent:
                    return current
                address = here.get('parent') or ''
                if re.fullmatch('t[a-z0-9]{1,16}', address):
                    return identity(terminal(address)['pid'])
                return None
            pid, child = parent_pid(pid), current
            if not pid:
                return None
    except (KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError):
        return None


def workload(argv, medium, service):
    if not argv or not argv[0]:
        raise ValueError('缺少可执行程序')
    # 只推断范围明确的调用；不解释用户脚本、不把完整打包降成局部测试。
    tool, args = Path(argv[0]).stem.lower(), [a.lower() for a in argv[1:]]
    heavy = any(re.search(r'(?:^|:)(?:build|assemble\w*|bundle\w*|package\w*|publish\w*|dist|pack|release|e2e|test:all|--release|--all|--workspace|--all-targets)(?:$|:)', a)
                or '...' in a or '*' in a for a in args)
    if tool in ('electron-builder', 'pyinstaller') or heavy:
        if service:
            raise ValueError('完整构建或打包不能作为常驻服务')
        return 'heavy'
    start = args[0] if args else ''
    if tool in ('npm','yarn','pnpm','bun') and start == 'run':
        start = args[1] if len(args) > 1 else ''
    package = tool in ('npm','yarn','pnpm','bun')
    if tool in ('pnpm','npm','yarn','npx'):
        inner = args[2:] if args[:2] == ['exec','--'] else args[1:] if start == 'exec' else args
        if inner and inner[0] in ('vitest', 'jest', 'vite') and (tool != 'npm' or start == 'exec'):
            return workload(inner, medium, service)
    server = ((package and start in ('dev','serve','watch','preview','start'))
              or (tool in ('next','nuxt') and start in ('dev','start','preview'))
              or (tool in ('python','python3','py') and args[:2] == ['-m','http.server'])
              or (tool == 'vite' and (start in ('', 'dev', 'serve', 'preview') or start.startswith('-'))))
    if service or (server and (medium or not package)):
        if not server and not (start in ('dev','serve','watch','preview') or '--watch' in args):
            raise ValueError('未识别出常驻服务入口，按普通任务执行')
        return 'service'
    # 只认测试器自己的目标；其他脚本可能仅把测试文件当作输入。
    runner = args[1:] if tool in ('python','python3','py') and start == '-b' else args
    if tool in ('python','python3','py') and runner[:2] == ['-m','unittest']:
        targets = runner[2:]
        scoped = targets and all(re.fullmatch(r'(?:\w+\.)*test_\w+(?:\.\w+)*', t) for t in targets)
        return 'medium' if scoped and (medium or len(targets) == 1) else 'heavy'
    if tool == 'node' and start == '--test':
        targets = args[1:]
        scoped = targets and all(not t.startswith('-') and t.endswith(('.js','.mjs','.cjs','.ts')) for t in targets)
        return 'medium' if scoped and (medium or len(targets) == 1) else 'heavy'
    single_test = ((tool == 'go' and len(args) == 2 and start == 'test' and args[1].startswith('./'))
                   or (tool == 'cargo' and len(args) == 3 and args[:2] == ['test','--test'])
                   or (tool in ('pytest','jest','vitest') and len(args) in (1,2)
                       and (len(args) == 1 or start == 'run') and not args[-1].startswith('-')
                       and args[-1].endswith(('.py','.ts','.tsx','.js','.jsx','.mjs')))
                   or (tool in ('python','python3','py') and len(runner) == 3 and runner[:2] == ['-m','pytest']
                       and not runner[2].startswith('-') and runner[2].endswith('.py')))
    # 未知脚本仅凭 --medium 不能获得并发资格；明确的局部子命令才接受范围补充。
    limited = ((tool in ('go', 'cargo') and start in ('test','check','vet','clippy') and len(args) > 1)
               or (tool in ('gradle', 'gradlew') and any(re.search(r'(^|:)(test|check|compile|lint)', a) for a in args))
               or (tool in ('ninja', 'tsc', 'vue-tsc', 'vitest', 'jest', 'pytest') and bool(args))
               or (tool in ('node','python','python3','py') and len(runner) == 1
                   and re.fullmatch(r'(?:test_[\w.-]+|[\w.-]+[._]test)\.(?:py|[cm]?js|ts)', Path(runner[0]).name))
               or (package and start in ('test','typecheck','type-check','lint')))
    return 'medium' if single_test or (medium and limited) else 'heavy'


def activity(argv, group):
    if group == 'service':
        return 'service'
    words = [Path(argv[0]).stem.lower(), *(a.lower() for a in argv[1:])]
    if any(re.fullmatch(r'(?:.*:)?(?:package\w*|assemble\w*|bundle\w*|dist|pack|electron-builder|pyinstaller)', a) for a in words):
        return 'package'
    if any(a in ('test', 'vitest', 'jest', 'pytest', 'unittest', '--test') or a.startswith('test:')
           or a.rsplit(':', 1)[-1].startswith('test') for a in words):
        return 'test'
    if any(a in ('build', '--build', 'compile', 'ninja', 'tsc', 'typecheck') or a.rsplit(':', 1)[-1].startswith('compile') for a in words):
        return 'build'
    return 'command'


def project_keys(argv):
    # 不记录项目路径或仓库地址。工作树的公共目录相同；另一个副本尽量按同源合并。
    if any(os.getenv(key) for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR')):
        return None
    top = next((p for p in (Path.cwd(), *Path.cwd().parents) if (p / '.git').exists()), None)
    if top is None:
        return None
    if any(x in ('-C','-f','-S','--cwd','--dir','--project-dir','--manifest-path','--prefix','--chdir')
           or (x == '-p' and Path(argv[0]).stem.lower() in ('gradle','gradlew','pnpm'))
           or x.startswith(('-C','--cwd=', '--dir=', '--project-dir=', '--prefix=', '--manifest-path=', '--chdir='))
           for x in argv[1:]):
        return None
    git = [resolve('git'), '--no-optional-locks']
    root = subprocess.check_output([*git, 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                                   timeout=6, stderr=subprocess.DEVNULL).decode().strip()
    # 明显跨出当前仓库的脚本或目标不能算作当前项目。
    top = top.resolve()
    if os.path.dirname(argv[0]) and not Path(argv[0]).resolve().is_relative_to(top):
        # 解释器和工具链可以来自外部；仓库外的入口脚本不能借用当前项目身份。
        if Path(argv[0]).suffix.lower() != '.exe':
            return None
    for value in argv[1:]:
        if (Path(value).is_absolute() or '..' in Path(value).parts) and not Path(value).resolve().is_relative_to(top):
            return None
    origin = subprocess.run([*git, 'config', '--get', 'remote.origin.url'], timeout=6, capture_output=True)
    if origin.returncode not in (0, 1):
        return None
    keys = [os.path.normcase(str(Path(root).resolve(strict=True)))]
    if origin.stdout.strip():
        remote = origin.stdout.decode().strip().lower().replace('\\', '/').rstrip('/').removesuffix('.git')
        remote = re.sub(r'^(?:\w+://)?(?:[^/@]+@)?', '', remote).replace(':', '/')
        keys.append(remote)
    return [hashlib.sha256(key.encode()).hexdigest() for key in keys]


def workspace():
    # 仅检查已有仓库，不执行项目脚本，不把路径、分支名或提交信息写入队列。
    here = Path.cwd()
    git = None
    if any((p / '.git').exists() for p in (here, *here.parents)):
        cmd = [resolve('git'), '--no-optional-locks']
        git = subprocess.run([*cmd, 'rev-parse', '--verify', '--quiet', 'HEAD'],
                             timeout=6, capture_output=True)
        if git.returncode == 1:  # 新建仓库尚无首个提交。
            git = subprocess.check_output([*cmd, 'symbolic-ref', 'HEAD'], timeout=6)
        else:
            git.check_returncode()
            git = subprocess.check_output([*cmd, 'rev-parse', 'HEAD', '--symbolic-full-name', 'HEAD'],
                                          timeout=6, stderr=subprocess.DEVNULL)
    return here.stat(), git


def run(argv, medium=False, service=False):
    group = workload(argv, medium, service)
    medium = group != 'heavy'
    kind, args, env = plan(argv, os.environ)
    args[0] = resolve(args[0])
    validate(args)
    slot = env.get('AGENT_GUARD_RUNNING')
    if slot and inherited_slot(slot, medium):
        print('[agent-guard] 复用外层任务名额和 CPU 配额', file=sys.stderr, flush=True)
        return subprocess.call(args, env=env)
    parent = caller()
    if not parent:
        raise ValueError('没有存活的发起进程')
    # 只接受下单时的程序，排队期间被替换后需重新核对再发起。
    executable = Path(args[0]).stat()
    directory, head = workspace()
    project = project_keys(argv)
    ticket = Ticket('medium:' + kind if medium else kind, project=project,
                    activity=activity(argv, group), service=group == 'service', requester=requester(parent=True) if project else None)
    child = job = None
    try:
        wait_for_turn(ticket, parent)
        current = Path(args[0]).stat()
        latest, current_head = workspace()
        if not os.path.samestat(directory, latest) or head != current_head or project_keys(argv) != project:
            raise ValueError('排队期间工作目录、分支或 HEAD 已变化，核实后重新申请')
        if (not os.path.samestat(executable, current) or current.st_mtime_ns != executable.st_mtime_ns
                or current.st_size != executable.st_size or identity(parent[0]) != parent):
            raise ValueError('排队期间发起进程或执行入口已变化，核实任务后再运行')
        job, rate = cap_job(ticket.id)
        env['AGENT_GUARD_RUNNING'] = ticket.id
        print(f'[agent-guard] 已放行 {kind}，新进程树 CPU 上限 {rate/100:g}%', file=sys.stderr, flush=True)
        child = subprocess.Popen(args, env=env)
        ticket.track(child.pid)
        if group == 'service':
            # 开发服务不能终身占有重任务名额；错开启动高峰，CPU 限制仍随进程树生效。
            try:
                return child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                ticket.close()
        return child.wait()
    finally:
        if job:
            win.CloseHandle(job)
        # Ctrl+C 时让子进程按自身规则退出，不强杀，不为仍在运行的构建提前释放名额。
        if child is None or (ticket.admitted and child.poll() is not None):
            ticket.close()


def main(args):
    if args in (['status'], ['status', '--panel']):
        print(json.dumps(status(panel=len(args) > 1), ensure_ascii=False))
        return 0
    if len(args) == 4 and args[0] == 'pair' and args[1] in ('ask', 'allow', 'deny'):
        pair_request(*args[1:], requester())
        print({'ask':'请在原对话询问；未确认按原位单独跑', 'allow':'已登记这两项的单次同意，仍须满足负载条件',
               'deny':'保留原位单独运行'}[args[1]])
        return 0
    if len(args) > 3 and args[:2] == ['run', '--project']:
        # 从通用会话出发也必须以实际目录执行并复验，不能只贴一个项目名。
        if not Path(args[2]).is_absolute() or args[3] not in ('--', '--service', '--medium'):
            raise ValueError('--project 需要实际工作目录的绝对路径')
        os.chdir(args[2])
        args = ['run', *args[3:]]
    if args[:3] == ['run', '--service', '--']:
        return run(args[3:], service=True)
    if args[:2] == ['run', '--']:
        return run(args[2:])
    if args[:3] == ['run', '--medium', '--']:
        return run(args[3:], medium=True)
    print(__doc__)
    return 0 if args == ['--help'] else 2


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f'[agent-guard] 受管任务异常，请核对状态：{exc}', file=sys.stderr)
        sys.exit(125)
