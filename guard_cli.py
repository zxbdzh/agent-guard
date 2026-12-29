"""agent-guard status [--panel] | run [--project DIR] [--medium|--service] -- PROGRAM ARG...
agent-guard classify [--medium|--service] -- PROGRAM ARG...
agent-guard pair ask|allow|deny WAITING_REF RUNNING_REF [RUNNING_REF ...]"""
import hashlib
import ctypes as c
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_guard import (DIAGNOSE, NOTICE, UNKNOWN_COMMAND, UNKNOWN_COMMAND_ACTIONS, Ticket, check, identity,
                         inherited_slot, job_name, known_scope, pair_request, status, win)
import guard_scope as scope
import guard_usage
import guard_mygo
import guard_watch

def cap_job(ticket_id, workers=4):
    # 只把本次启动器和它新建的进程树放进 Windows 作业，不修改终端、Agent 或全机环境。
    # 即使 npm 脚本等间接启动了不识别并行参数的编译器，也限制总 CPU 时间。
    job = c.c_void_p(win.CreateJobObjectW(None, job_name(ticket_id)))
    check(job)
    try:
        processors = win.GetActiveProcessorCount(0xffff)
        check(processors)
        rate = min(10000, 10000 * workers // processors)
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


def gradle_main(argv):
    # Windows 上有项目直接用 Java 运行 Gradle。只认官方主类和单个启动包，不猜任意 Java 脚本。
    return (len(argv) >= 4 and Path(argv[0]).stem.lower() == 'java'
            and argv[1] in ('-cp', '-classpath', '--class-path') and ';' not in argv[2]
            and re.fullmatch(r'gradle-(?:gradle-cli-main|cli-main|launcher)-[\d.]+\.jar', Path(argv[2]).name)
            and argv[3] == 'org.gradle.launcher.GradleMain')


def wsl_build(argv):
    """只调整明确指定 --exec 的直接编译；不改 shell、包装脚本和用户自定义 jobs。"""
    if Path(argv[0]).stem.lower() != 'wsl':
        return None
    i = 1
    while i + 1 < len(argv) and argv[i] in ('-d', '--distribution', '-u', '--user', '--cd'):
        i += 2
    if argv[i:i+1] not in (['-e'], ['--exec']):
        return None
    cmd = argv[i+1:]
    if cmd[:2] not in (['go', 'build'], ['cargo', 'build']):
        return None
    if any(arg.startswith(('-j', '--jobs', '--config=', '-p=', '--p=')) or arg in ('-p', '--p', '--', '--config', '--build-plan')
           for arg in cmd[2:]):
        return None
    return i + 3


def plan(argv, environ, workers=4):
    if not argv or not argv[0]:
        raise ValueError('缺少可执行程序')
    if environ.get('AGENT_GUARD_RUNNING') and not re.fullmatch('[a-f0-9]{32}', environ['AGENT_GUARD_RUNNING']):
        raise ValueError('未知的嵌套标记，请在原启动入口重试')
    args = list(argv)
    env = dict(environ)
    for name in ('GOMAXPROCS', 'CARGO_BUILD_JOBS', 'CMAKE_BUILD_PARALLEL_LEVEL', 'RAYON_NUM_THREADS'):
        env[name] = bound(env.get(name), workers)
    tool = Path(args[0]).stem.lower()
    if gradle_main(args):
        kind, inner, env = plan(['gradle', *args[4:]], environ, workers)
        return kind, args[:4] + inner[1:], env
    # 只认明确指名测试器的调用；不能给未知的 package.json 脚本乱加选项。
    if tool in ('pnpm', 'yarn', 'npx', 'npm'):
        offset = 3 if args[1:3] == ['exec', '--'] else 2 if args[1:2] == ['exec'] else 1
        if len(args) > offset and args[offset] in ('jest', 'vitest') and (offset > 1 or tool != 'npm'):
            name, inner, _ = plan(args[offset:], environ, workers)
            return name, args[:offset] + inner, env
    kind = 'wsl' if tool == 'wsl' else 'build'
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
            bounded_args(args, ('-j',), workers, ['-j', str(workers)])
    elif tool in ('gradle', 'gradlew'):
        kind = 'gradle'
        bounded_args(args, ('--max-workers',), workers, [f'--max-workers={workers}'])
        if '--daemon' in args:
            raise ValueError('受管 Gradle 请移除 --daemon，使用单次构建')
        if '--no-daemon' not in args:
            args.insert(1, '--no-daemon')
    elif tool in ('vitest', 'jest'):
        kind = tool
        single = ('--runInBand', '-i') if tool == 'jest' else ('--no-file-parallelism',)
        flags = ('--maxWorkers', '--max-workers', '-w') if tool == 'jest' else ('--maxWorkers', '--max-workers')
        if not any(x in args for x in single):
            maximum = min(workers, 2)
            bounded_args(args, flags, maximum, [f'--maxWorkers={maximum}'])
    elif tool == 'wsl' and workers < 4:
        pos = wsl_build(args)
        if pos is not None:
            args[pos:pos] = ['-p' if args[pos-2] == 'go' else '--jobs', str(workers)]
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


def wait_for_turn(ticket, parent, child=None):
    announced = reminded = diagnosed = False
    lock_retries = 0
    while True:
        if child is not None and child.poll() is not None:
            return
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
                print('[agent-guard] 本申请 ' + ticket.id + '，仅在 status 出现 pairWith 或 groupWith 时可由原 Agent 询问并行',
                      file=sys.stderr, flush=True)
            print(f'[agent-guard] #{ticket.task_id} 排队：{why}', file=sys.stderr, flush=True)
            announced = True
        elapsed = time.monotonic() - ticket.started
        if not reminded and elapsed >= NOTICE:
            print(f'[agent-guard] 等待已满 5 分钟：{why}。已保留位置，可先做独立工作。', file=sys.stderr, flush=True)
            reminded = True
        if not diagnosed and elapsed >= DIAGNOSE:
            print(f'[agent-guard] #{ticket.task_id} 等待已满 10 分钟：{why}。{ticket.diagnostic}，'
                  '保留排队位置，不强停其他任务。', file=sys.stderr, flush=True)
            diagnosed = True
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
    if tool == 'wsl':
        if service:
            raise ValueError('WSL 内的服务无法核实就绪状态，请按普通任务执行')
        return 'heavy'
    heavy = any(re.search(r'(?:^|:)(?:build|assemble\w*|bundle\w*|package\w*|publish\w*|dist|pack|release|e2e|test:all|--release|--all|--workspace|--all-targets)(?:$|:)', a)
                or '...' in a or '*' in a for a in args)
    if tool in ('electron-builder', 'pyinstaller') or heavy:
        if service:
            raise ValueError('完整构建或打包不能作为常驻服务')
        return 'heavy'
    start = args[0] if args else ''
    if tool in scope.MANAGERS and start in ('run', 'run-script'):
        start = args[1] if len(args) > 1 else ''
    package = tool in scope.MANAGERS
    if tool in ('pnpm','npm','yarn','npx'):
        inner = args[2:] if args[:2] == ['exec','--'] else args[1:] if start == 'exec' else args
        if inner and inner[0] in ('vitest', 'jest', 'vite', 'tsc', 'vue-tsc') and (tool != 'npm' or start == 'exec'):
            return workload(inner, medium, service)
    server = (package and start in scope.SERVER_NAMES) or scope.builtin_server(tool, args)
    if service or (server and (medium or not package)):
        if not server and not (start in ('dev','serve','watch','preview') or '--watch' in args):
            raise ValueError('未识别出常驻服务入口，按普通任务执行')
        return 'service'
    # 只认测试器自己的目标；其他脚本可能仅把测试文件当作输入。
    if gradle_main(argv):
        tool, args = 'gradle', args[3:]
        if '--tests' not in args:
            return 'heavy'
    if tool in ('gradle', 'gradlew') and '--tests' in args:
        # 只允许一次单元测试任务和明确的类或方法，不能夹带其他构建目标。
        task = has_filter = False
        options = iter(args)
        for arg in options:
            if arg in ('--offline', '--no-daemon', '--stacktrace') or re.fullmatch(r'--max-workers=\d+', arg):
                continue
            if arg in ('-p', '--project-dir', '--max-workers'):
                value = next(options, '')
                if not value or value.startswith('-') or (arg == '--max-workers' and not value.isdecimal()):
                    return 'heavy'
            elif not task and re.fullmatch(r':?(?:[\w.-]+:)*test(?:\w*unittest)?', arg):
                task = True
            elif task and arg == '--tests' and re.fullmatch(r'[\w$]+(?:\.[\w$]+)*', next(options, '')):
                has_filter = True
            else:
                return 'heavy'
        return 'medium' if has_filter else 'heavy'
    if tool in ('tsc', 'vue-tsc'):
        # 只读类型检查与构建项目引用不同；-b 即使带 --noEmit 也可能遍历整个工作区。
        if any(a in ('-b', '--build', '--watch', '-w', '--noemit=false') or a.startswith('@') for a in args):
            return 'heavy'
        if args.count('--noemit') == 1 and args[args.index('--noemit')+1:][:1] != ['false']:
            return 'medium'
    if tool == 'dotnet' and start == 'test':
        # 必须同时锁定一个测试项目和正向筛选条件，不能只凭 --medium 给整个解决方案降级。
        projects = [a for a in args if a.endswith(('.csproj', '.fsproj', '.vbproj', '.sln', '.slnx'))]
        filters = [a.split('=', 1)[1] if a.startswith('--filter=') else args[i+1] if i+1 < len(args) else ''
                   for i, a in enumerate(args) if a == '--filter' or a.startswith('--filter=')]
        if (len(projects) == 1 and projects[0].endswith('proj') and len(filters) == 1
                and re.fullmatch(r'(?:(?:fullyqualifiedname|name|classname|displayname)[~=])?[\w.:-]+', filters[0])
                and '--' not in args and not any(a.startswith('@') for a in args)):
            return 'medium'
        return 'heavy'
    runner = args
    if tool in ('python','python3','py'):
        while runner and runner[0] in ('-b','-u','-x','-xutf8'):
            if runner[0] == '-x' and runner[1:2] != ['utf8']:
                break
            runner = runner[2:] if runner[0] == '-x' else runner[1:]
    if tool in ('python','python3','py') and runner[:2] == ['-m','unittest']:
        targets = [a for a in runner[2:] if a not in ('-q','-v','--verbose','--quiet','-f','--failfast')]
        scoped = targets and all(re.fullmatch(r'(?:\w+\.)*test_\w+(?:\.\w+)*', t) for t in targets)
        return 'medium' if scoped and (medium or len(targets) == 1) else 'heavy'
    if tool == 'node' and start == '--test':
        targets = [a for a in args[1:] if not a.startswith(('--test-name-pattern=', '--test-reporter=', '--test-concurrency='))]
        scoped = targets and all(not t.startswith('-') and t.endswith(('.js','.mjs','.cjs','.ts')) for t in targets)
        return 'medium' if scoped and (medium or len(targets) == 1) else 'heavy'
    if tool in ('python','python3','py') and runner[:2] == ['-m','pytest']:
        return workload(['pytest', *runner[2:]], medium, service)
    if tool in ('pytest','jest','vitest'):
        targets = [a for a in args if a not in ('-q','-v','-x','--quiet','--verbose','--runinband','--run')]
        if tool == 'vitest' and targets[:1] == ['run']:
            targets = targets[1:]
        suffix = ('.py',) if tool == 'pytest' else ('.ts','.tsx','.js','.jsx','.mjs','.cjs')
        if (targets and (medium or len(targets) == 1) and all(not a.startswith('-')
                and a.split('::', 1)[0].endswith(suffix) for a in targets)):
            return 'medium'
        return 'heavy'
    # 只看测试器自己的参数，分隔符后给测试程序的 -p 不代表选中了 Cargo 包。
    target_args = args[:args.index('--')] if '--' in args else args
    go_package = tool == 'go' and start in ('test', 'vet') and any(a == '.' or a.startswith('./') for a in target_args)
    cargo_targets = [a for i,a in enumerate(target_args) if (a.startswith('--package=') or
                     (i and target_args[i-1] in ('-p','--package','--test') and not a.startswith('-')))]
    cargo_scoped = tool == 'cargo' and start in ('test','check','clippy') and bool(cargo_targets)
    single_test = (go_package and len(target_args) == 2) or (cargo_scoped and len(cargo_targets) == 1)
    # 未知脚本仅凭 --medium 不能获得并发资格；明确的局部子命令才接受范围补充。
    limited = (go_package or cargo_scoped
               or (tool in ('gradle', 'gradlew') and any(re.search(r'(^|:)(test|check|compile|lint)', a) for a in args))
               or (tool == 'ninja' and bool(args))
               or (tool in ('node','python','python3','py') and len(runner) == 1
                   and re.fullmatch(r'(?:test_[\w.-]+|[\w.-]+[._]test)\.(?:py|[cm]?js|ts)', Path(runner[0]).name))
               or (package and start in ('test','typecheck','type-check','lint')))
    return 'medium' if single_test or (medium and limited) else 'heavy'




def activity(argv, group):
    if group == 'service':
        return 'service'
    words = [Path(argv[0]).stem.lower(), *(a.lower() for a in argv[1:])]
    if guard_mygo.desktop(argv):
        return 'dev-build'
    if group == 'medium' and any(a in ('tsc','vue-tsc','typecheck','type-check') for a in words) and '--noemit' in words:
        return 'check'
    if any(re.fullmatch(r'(?:.*:)?(?:package\w*|assemble\w*|bundle\w*|dist|pack|electron-builder|pyinstaller)', a) for a in words):
        return 'package'
    if words[0] in ('python','python3','py','node') and group == 'heavy' and not any(
            a in ('--test','-m') for a in words):
        return 'command'
    if any(a in ('test', 'vitest', 'jest', 'pytest', 'unittest', '--test') or a.startswith('test:')
           or a.rsplit(':', 1)[-1].startswith('test') for a in words):
        return 'test'
    if any(a in ('build', '--build', 'compile', 'ninja', 'tsc', 'typecheck') or a.rsplit(':', 1)[-1].startswith('compile') for a in words):
        return 'build'
    return 'command'


def git_scope(argv):
    # 只查询 Git 自己解析的钩子目录；不执行钩子、提交命令或阅读提交消息。
    args = argv[1:]
    stamp = scope.digest(argv)
    unknown = scope.Scope('heavy', 'command', '范围未知', stamp)
    if not args or argv[0].lower() not in ('git', 'git.exe'):
        return unknown
    readonly = {'status': {'--short', '-s', '--porcelain', '--branch', '-b'},
                'diff': {'--check', '--stat', '--name-only', '--cached', '--staged'}}
    if args[0] in readonly and args[1:] and all(a in readonly[args[0]] for a in args[1:]):
        return scope.Scope('medium', 'git-read', '已核实 Git 操作', stamp)
    if args[0] != 'commit':
        return unknown
    guarded = scope.Scope('heavy', 'git-commit', 'Git 钩子待核实', stamp)
    if any(os.getenv(k) for k in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE')):
        return guarded
    try:
        git = [resolve('git'), '--no-optional-locks']
        result = subprocess.check_output([*git, 'rev-parse', '--path-format=absolute', '--git-path', 'hooks'],
                                         timeout=4, stderr=subprocess.DEVNULL).decode().strip()
        if not Path(result).is_absolute():
            return guarded
        directory = scope._local_path(result)
        for parent in [*reversed(directory.parents), directory]:
            if not parent.is_dir() or parent.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return guarded
        # 自定义钩子目录内除示例外的条目也保守处理，不按可执行位猜测 Windows 行为。
        if any(not item.name.endswith('.sample') for item in directory.iterdir()):
            return guarded
        configured = subprocess.run([*git, 'config', '--get-regexp', r'^hook\.'], timeout=4, capture_output=True)
        if configured.returncode != 1:
            return guarded
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return guarded
    return scope.Scope('heavy', 'git-commit', '已核实 Git 操作', scope.digest([stamp, result]))


def identify(argv, medium=False, service=False):
    tool = Path(argv[0]).stem.lower() if argv else ''
    if tool == 'git':
        if service:
            raise ValueError('Git 命令不是常驻服务')
        return git_scope(argv)
    if tool == 'node' and len(argv) >= 2 and Path(argv[1]).parts[-2:] == ('checks', 'broker.mjs'):
        if service:
            raise ValueError('插件验收不能当作服务启动')
        return scope.broker_scope(argv)
    if tool == 'herdr-app':
        if service:
            raise ValueError('插件加载检查不是常驻服务，请按普通任务执行')
        return scope.plugin_check(argv)
    if service and tool in scope.MANAGERS:
        # 和 --medium 共用脚本核对，另允许名称自定义、有就绪信号的单步脚本。
        group = workload(argv, True, False)
        entry = scope.inspect(argv, group, activity(argv, group))
        if entry.category != 'service' and not entry.readiness:
            raise ValueError('未核实常驻服务，按普通任务执行')
        return entry
    if service and tool in scope.SCRIPTS:
        normal = workload(argv, False, False)
        entry = scope.inspect(argv, normal, activity(argv, normal))
        if entry.readiness:
            return entry
        if entry.activity in ('build', 'package') or any(arg.lower() == '--watch' for arg in argv):
            raise ValueError('未核实监听脚本，按普通任务执行')
    category = workload(argv, medium, service)
    return scope.inspect(argv, category, activity(argv, category))


def command_label(argv):
    # 只取固定工具及动作；脚本模式识别扩展名，绝不拼入用户文件名或参数。
    tool = Path(argv[0]).stem.lower()
    tool = {'python3': 'python', 'py': 'python', 'powershell': 'pwsh', 'gradlew': 'gradle'}.get(tool, tool)
    if tool not in UNKNOWN_COMMAND_ACTIONS:
        return UNKNOWN_COMMAND
    offset = 1
    while offset < len(argv):
        if argv[offset] in scope.INTERPRETER_FLAGS.get(tool, ()):
            offset += 1
        elif tool == 'python' and argv[offset:offset+2] == ['-X', 'utf8']:
            offset += 2
        else:
            break
    args = argv[offset:]
    action = args[0] if args else ''
    if tool == 'python' and args[:1] == ['-m'] and len(args) >= 2:
        action = '-m ' + args[1]
    elif tool == 'go' and args[:3] == ['tool', 'mygo', 'dev']:
        action = 'tool mygo dev'
    elif tool in scope.SCRIPTS:
        filename = args[1] if tool == 'pwsh' and action.lower() == '-file' and len(args) > 1 else action
        if not filename.startswith('-') and filename.lower().endswith(scope.SCRIPTS[tool]):
            action = {'python': '<脚本>.py', 'node': '<脚本>.js', 'pwsh': '<脚本>.ps1'}[tool]
    if tool in scope.MANAGERS and action == 'run-script':
        action = 'run'
    return f'{tool} {action}' if action in UNKNOWN_COMMAND_ACTIONS[tool] else tool


def dotnet_target(argv):
    # 通用目录中运行的 .NET 工具可能显式指向另一个仓库，不能把目录标签当成实际项目。
    if Path(argv[0]).stem.lower() != 'dotnet' or argv[1:2] not in (['test'], ['build'], ['run']):
        return None
    files = [x.removeprefix('--project=') for x in argv[2:] if x.lower().endswith(('.csproj', '.fsproj', '.vbproj'))]
    if len(files) == 1 and (argv[1] != 'run' or argv[2:4] == ['--project', files[0]]):
        path = Path(files[0])
        if path.is_file():
            return path.resolve()
    return None


def project_dir(argv):
    target = dotnet_target(argv)
    return target.parent if target else Path.cwd()


def local_test_target(argv, evidence):
    # 从通用目录直接运行 pytest 时，只接受唯一一个现存测试文件；选项、转发和链接都不归属。
    if not evidence or evidence.category != 'medium' or evidence.activity != 'test':
        return None
    tool = Path(argv[0]).stem.lower()
    if tool == 'pytest':
        args = argv[1:]
    elif tool in ('python', 'python3', 'py') and argv[1:3] == ['-m', 'pytest']:
        args = argv[3:]
    else:
        return None
    if len(args) != 1:
        return None
    path = Path(args[0])
    if not path.is_absolute() or '..' in path.parts or path.suffix.lower() != '.py':
        return None
    try:
        scope.local_file(args[0])
        # 不能让启动目录的配置或环境变量把单文件命令扩成另一批测试。
        if os.getenv('PYTEST_ADDOPTS') or os.getenv('PYTEST_PLUGINS'):
            return None
        if any((parent / name).exists() for parent in (Path.cwd(), *Path.cwd().parents)
               for name in ('.git', 'pytest.ini', '.pytest.ini', 'pytest.toml', '.pytest.toml',
                            'pyproject.toml', 'tox.ini', 'setup.cfg', 'conftest.py')):
            return None
        if any((p / '.git').exists() for p in path.parents):
            return path
    except (OSError, ValueError):
        return None


def repository_keys(directory):
    # 键只由仓库自身决定；从通用目录运行与在仓库内运行必须得到同一组值。
    git = [resolve('git'), '--no-optional-locks', '-C', str(directory)]
    root = subprocess.check_output([*git, 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                                   timeout=6, stderr=subprocess.DEVNULL).decode().strip()
    origin = subprocess.run([*git, 'config', '--get', 'remote.origin.url'], timeout=6, capture_output=True)
    if origin.returncode not in (0, 1):
        return None
    keys = [os.path.normcase(str(Path(root).resolve(strict=True)))]
    if origin.stdout.strip():
        remote = origin.stdout.decode().strip().lower().replace('\\', '/').rstrip('/').removesuffix('.git')
        remote = re.sub(r'^(?:\w+://)?(?:[^/@]+@)?', '', remote).replace(':', '/')
        keys.append(remote)
    return [hashlib.sha256(key.encode()).hexdigest() for key in keys]


def project_keys(argv, evidence=None, *, label=None):
    if evidence and evidence.wrapped:
        # 固定测试包装器按已核实的输入项目检查冲突，不把临时启动脚本当作另一个仓库。
        argv = evidence.wrapped
    if evidence and evidence.activity == 'git-commit' and argv[1:3] == ['commit', '-F'] and argv[4:5] == ['--']:
        # 消息文件只作输入，不代表 Git 工作树；仍核对 -- 之后的实际路径。
        try:
            scope.local_file(argv[3])
        except (ValueError, OSError):
            return None
        argv = [argv[0], *argv[4:]]
    if evidence and evidence.plugin:
        # 请求文件在验收工作区外；只有核验器已绑定本机工作区时才采用该仓库的冲突键。
        argv = argv[:1]
    if Path(argv[0]).stem.lower() == 'wsl' or (evidence and evidence.hint[:1] == ('wsl',)):
        # 只用发起仓库维护同项目排队顺序。Linux 路径不能证明执行范围或获得并行资格。
        argv = argv[:1]
        label = None  # 发起仓库不代表 WSL 里的实际项目。
    # 不记录项目路径或仓库地址。工作树的公共目录相同；另一个副本尽量按同源合并。
    if any(os.getenv(key) for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR')):
        return None
    cwd = project_dir(argv)
    top = next((p for p in (cwd, *cwd.parents) if (p / '.git').exists()), None)
    if top is None:
        if (os.path.dirname(argv[0]) and Path(argv[0]).suffix.lower() != '.exe'
                and not Path(argv[0]).resolve().is_relative_to(cwd.resolve())):
            return None
        target = local_test_target(argv, evidence)
        if target:
            try:
                return repository_keys(target.parent)
            except (OSError, ValueError, subprocess.SubprocessError):
                return None
        keys = scope.standalone_keys(evidence) if evidence else None
        if keys and label is not None:
            label(cwd.name)  # 仅采用 standalone_keys 已核实的项目根目录名。
        return keys
    if any(x in ('-C','-f','-S','--cwd','--dir','--project-dir','--manifest-path','--prefix','--chdir')
           or (x == '-p' and (Path(argv[0]).stem.lower() in ('gradle','gradlew','pnpm') or gradle_main(argv)))
           or x.startswith(('-C','--cwd=', '--dir=', '--project-dir=', '--prefix=', '--manifest-path=', '--chdir='))
           for x in argv[1:]):
        return None
    # 明显跨出当前仓库的脚本或目标不能算作当前项目。
    top = top.resolve()
    if os.path.dirname(argv[0]) and not Path(argv[0]).resolve().is_relative_to(top):
        # 解释器和工具链可以来自外部；仓库外的入口脚本不能借用当前项目身份。
        if Path(argv[0]).suffix.lower() != '.exe':
            return None
    for arg in argv[1:]:
        if evidence and evidence.checked_config and arg == evidence.checked_config:
            continue  # 只跳过已核实的只读配置，工具入口和其他参数仍按原规则校验。
        value = arg.split('=', 1)[-1] if arg.startswith('-') else arg
        if re.match(r'(?i)^(?:[-/]p:|--property:|--output(?:=|$)|--(?:outdir|artifacts-path|results-directory|test-data|port)(?:=|$)|-o$|@)', arg):
            return None
        path = Path(value)
        # 外部配置若被拒绝，不能再通过指向仓库内的链接取得同一项目身份。
        if path.is_absolute() and not path.is_relative_to(top) and Path(argv[0]).stem.lower() == 'tsc':
            return None
        if path.is_absolute() or '..' in path.parts or '/' in value or '\\' in value:
            if not path.resolve().is_relative_to(top):
                return None
    keys = repository_keys(cwd)
    if keys and label is not None:
        # 复用已核对的工作树根名，不额外调用 Git，也不从远程地址提取显示名。
        label(top.name)
    return keys


def workspace(here=None):
    # 仅检查已有仓库，不执行项目脚本，不把路径、分支名或提交信息写入队列。
    here = here or Path.cwd()
    git = None
    if any((p / '.git').exists() for p in (here, *here.parents)):
        cmd = [resolve('git'), '--no-optional-locks', '-C', str(here)]
        git = subprocess.run([*cmd, 'rev-parse', '--verify', '--quiet', 'HEAD'],
                             timeout=6, capture_output=True)
        if git.returncode == 1:  # 新建仓库尚无首个提交。
            git = subprocess.check_output([*cmd, 'symbolic-ref', 'HEAD'], timeout=6)
        else:
            git.check_returncode()
            git = subprocess.check_output([*cmd, 'rev-parse', 'HEAD', '--symbolic-full-name', 'HEAD'],
                                          timeout=6, stderr=subprocess.DEVNULL)
    return here.stat(), git


def target_state(argv, evidence=None):
    target = dotnet_target(argv) or local_test_target(argv, evidence)
    if target is not None:
        stat = target.stat()
        directory, head = workspace(target.parent)
        return target, directory.st_ino, head, stat.st_ino, stat.st_size, stat.st_mtime_ns

def run(argv, medium=False, service=False):
    # PATH 也能把无后缀命令解析为 .cmd/.com；只有实际直启的 .exe 进入单插件检查。
    resolved = resolve(argv[0]) if argv and Path(argv[0]).name.lower() in ('herdr-app', 'herdr-app.exe') else None
    if resolved:
        argv = [resolved, *argv[1:]]
    evidence = identify(argv, medium, service)
    group = evidence.category
    if medium and group == 'heavy' and not evidence.readiness:
        reason = '已确认完整任务' if evidence.source in ('命令范围', '完整构建或打包') else '执行范围未核实'
        print(f'[agent-guard] {reason}，按大任务排队。局部检查请直接指定测试器和目标。',
              file=sys.stderr, flush=True)
    requested_medium = medium
    medium = group != 'heavy'
    kind, args, env = plan(argv, os.environ)
    if evidence.hint[:1] == ('wsl',):
        kind = 'wsl'
    args[0] = resolved or resolve(args[0])
    validate(args)
    slot = env.get('AGENT_GUARD_RUNNING')
    if slot and inherited_slot(slot, medium):
        if evidence.activity == 'plugin-check' and identify(argv, requested_medium, service) != evidence:
            raise ValueError('插件检查目标已变化，核实后重新申请')
        print('[agent-guard] 复用外层任务名额和 CPU 配额', file=sys.stderr, flush=True)
        return subprocess.call(args, env=env)
    parent = caller()
    if not parent:
        raise ValueError('没有存活的发起进程')
    # 只接受下单时的程序，排队期间被替换后需重新核对再发起。
    executable = Path(args[0]).stat()
    directory, head = workspace()
    target = target_state(argv, evidence)
    project_label = []
    unknown = not known_scope(dict(kind=kind, source=evidence.source)) or bool(evidence.hint)
    project = project_keys(argv, evidence, label=project_label.append if unknown else None)
    ticket = Ticket('medium:' + kind if medium else kind, project=project, activity=evidence.activity,
                    service=group == 'service', requester=requester(parent=True) if project and evidence.activity != 'dev-build' else None,
                    project_name=project_label[0] if project_label else None, command=command_label(argv) if unknown else None)
    ticket.source = evidence.source
    ticket.plugin = evidence.plugin
    ticket.bounded_wsl = kind == 'wsl' and wsl_build(argv) is not None
    tool = Path(argv[0]).stem.lower()
    # 单凭 --service / --watch 不降门槛；包管理器的服务在 identify 中已核对实际脚本。
    builtin = group == 'service' and (tool in scope.MANAGERS or scope.builtin_server(tool, argv[1:]))
    ticket.tracked_service = bool(project and (evidence.readiness or builtin))
    # 按已核实的启动入口区分服务历史，避免混用普通任务的全程峰值。
    if ticket.tracked_service:
        ticket.profile = scope.digest(['startup', project, str(Path.cwd()), evidence.definition,
                                       executable.st_mtime_ns, str(target), head.hex() if head else None])
    # 外部守护进程的运行用量不能按单个作业归因。
    # 版本确定但用途未知的脚本也学习峰值；预算只能更保守，不赋予项目身份或并行资格。
    elif ((evidence.metered or ((project or evidence.hint) and evidence.source != '范围未知'))
            and group != 'service' and evidence.activity not in ('dev-build', 'dev', 'interactive', 'git-commit')
            and kind != 'gradle' and Path(argv[0]).stem.lower() not in ('dotnet', 'msbuild')):
        ticket.profile = scope.digest([project, str(Path.cwd()), evidence.activity, evidence.definition,
                                       executable.st_mtime_ns, str(target), head.hex() if head else None])
    def verify():
        return (identify(argv, requested_medium, service) == evidence and project_keys(argv, evidence) == project
                and os.path.samestat(directory, Path.cwd().stat()) and target_state(argv, evidence) == target
                and workspace()[1] == head)

    if evidence.hint:
        # 没有项目身份也可辨认用途，但不能据此建立项目身份或申请并行。
        if not project:
            ticket.source = '脚本用途待核实'
        ticket.review = scope.Review(evidence, verify)

    interactive = evidence.activity == 'interactive'
    def reacquire(next_ticket, proc):
        # 监听期间允许正常提交，排队期间仍要确认目录、版本和入口没有被换掉。
        before, version = workspace()
        wait_for_turn(next_ticket, parent, proc)
        if proc.poll() is not None:
            return
        after, latest = workspace()
        current = Path(args[0]).stat()
        if (not os.path.samestat(directory, before) or not os.path.samestat(directory, after)
                or version != latest or project_keys(argv, evidence) != project
                or not os.path.samestat(current, executable) or current.st_mtime_ns != executable.st_mtime_ns
                or current.st_size != executable.st_size or identity(parent[0]) != parent):
            raise ValueError('重新排队期间项目、入口或发起进程变化，请重新启动任务')
        if interactive and not verify():
            raise ValueError('等待期间脚本或项目已变化，未恢复执行')
        print(f'[agent-guard] #{next_ticket.task_id} 已重新放行', file=sys.stderr, flush=True)

    child = job = session = ready_file = wsl = None
    try:
        if kind == 'wsl' and ticket.profile:
            wsl = guard_usage.WslMemory()
        wait_for_turn(ticket, parent)
        current = Path(args[0]).stat()
        latest, current_head = workspace()
        if (not os.path.samestat(directory, latest) or head != current_head or target_state(argv, evidence) != target
                or identify(argv, requested_medium, service) != evidence or project_keys(argv, evidence) != project):
            raise ValueError('排队期间工作目录、分支、HEAD 或任务定义已变化，核实后重新申请')
        if (not os.path.samestat(executable, current) or current.st_mtime_ns != executable.st_mtime_ns
                or current.st_size != executable.st_size or identity(parent[0]) != parent):
            raise ValueError('排队期间发起进程或执行入口已变化，核实任务后再运行')
        # 排队期间余量可能改变。只重算并行参数，保留已核实的可执行文件和命令边界。
        workers = ticket.workers
        if workers in (1, 2, 3):
            _, limited, env = plan(argv, os.environ, workers)
            args[1:] = limited[1:]
            validate(args)
        else:
            workers = 4
        job, rate = cap_job(ticket.id, workers)
        env['AGENT_GUARD_RUNNING'] = ticket.id
        detail = f'{evidence.plugin} {evidence.activity}' if evidence.plugin else evidence.activity
        print(f'[agent-guard] #{ticket.task_id} 已放行 {kind} · {detail}，限 {workers} 路，新进程树 CPU 上限 {rate/100:g}%',
              file=sys.stderr, flush=True)
        if evidence.activity == 'dev-build':
            session = tempfile.TemporaryDirectory(prefix='agent-guard-', ignore_cleanup_errors=True)
            if not guard_mygo.prepare(args, env, Path(session.name)):
                print('[agent-guard] 无法核实开发编译入口，保留名额至进程结束', file=sys.stderr)
                session.cleanup()
                session = None
        elif interactive:
            session = tempfile.TemporaryDirectory(prefix='agent-guard-', ignore_cleanup_errors=True)
            (Path(session.name) / 'active').touch(exist_ok=False)
            env['AGENT_GUARD_TURN'] = session.name
        elif evidence.readiness == 'file':
            session = tempfile.TemporaryDirectory(prefix='agent-guard-', ignore_cleanup_errors=True)
            ready_file = Path(session.name) / 'ready'
            env['AGENT_GUARD_READY_FILE'] = str(ready_file)
        if wsl:
            wsl.begin()
        child = subprocess.Popen(args, env=env)
        ticket.track(child.pid)
        if evidence.readiness:
            return guard_watch.supervise(child, ticket, job, ready_file, verify)
        if session:
            quiet = guard_watch.quiet_wait(job) if interactive else None
            return guard_mygo.supervise(child, ticket, Path(session.name), reacquire, quiet=quiet)
        if group == 'service':
            # 开发服务不能终身占有重任务名额；错开启动高峰，CPU 限制仍随进程树生效。
            try:
                return guard_usage.service_start(child, win, job, ticket)
            except subprocess.TimeoutExpired:
                ticket.close()
                return child.wait()  # 已归还启动名额，不把常驻阶段再记作启动峰值。
        return guard_usage.measure(child, win, job, ticket, wsl)
    finally:
        if wsl:
            wsl.close()
        if session:
            session.cleanup()
        if job:
            win.CloseHandle(job)
        # Ctrl+C 时让子进程按自身规则退出，不强杀，不为仍在运行的构建提前释放名额。
        if child is None or ((ticket.admitted or evidence.readiness) and child.poll() is not None):
            ticket.close()


def main(args):
    # 与实际入队共用判定，不解析可执行路径、不运行命令，也不把参数写入队列。
    if args[:1] == ['classify']:
        flags = args[1:2]
        rest = args[2:] if flags in (['--medium'], ['--service']) else args[1:]
        if rest[:1] != ['--']:
            raise ValueError('请用 -- 分隔程序和参数')
        evidence = identify(rest[1:], flags == ['--medium'], flags == ['--service'])
        result = dict(category=evidence.category, activity=evidence.activity)
        if evidence.plugin:
            result['plugin'] = evidence.plugin
        print(json.dumps(result))
        return 0
    if args in (['status'], ['status', '--panel']):
        print(json.dumps(status(panel=len(args) > 1), ensure_ascii=False))
        return 0
    if len(args) >= 4 and args[0] == 'pair' and args[1] in ('ask', 'allow', 'deny'):
        action, waiting, *running = args[1:]
        peer = running[0] if len(running) == 1 else running
        pair_request(action, waiting, peer, requester())
        print({'ask':'请在原对话询问；未确认按原顺序单独跑',
               'allow':'已登记这组任务的单次同意，仍须满足负载条件',
               'deny':'保留原顺序单独运行'}[action])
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
