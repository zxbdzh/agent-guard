"""只读、定长的目标证据。始终以真实执行目录解析；不调用 Shell 或项目工具。"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import NamedTuple
import threading
import time


def digest(value):
    return hashlib.sha256(json.dumps(value, separators=(',', ':')).encode()).hexdigest()


class Scope(NamedTuple):
    category: str
    activity: str
    source: str
    definition: str
    hint: tuple = ()
    readiness: str = ''


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('配置项重复')
    return obj


def _read(name):
    here = Path.cwd().resolve()
    path = (here / name).resolve(strict=True)
    if not path.is_relative_to(here) or not path.is_file():
        raise ValueError('目标不在项目内')
    with path.open('rb') as stream:
        raw = stream.read(131073)
    if len(raw) > 131072:
        raise ValueError('超出单项配置识别范围')
    return raw.decode('utf-8-sig'), hashlib.sha256(raw).hexdigest()


def _config(name):
    content, stamp = _read(name)
    obj = json.loads(content, object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise ValueError('非项目配置')
    return obj, stamp


def _single_config(name):
    # 只接受项目内单个独立配置；不递归加载继承树，不展开通配符。
    if not re.fullmatch(r'(?:\./)?[\w.-]+\.json', name):
        raise ValueError('目标不明确')
    obj, stamp = _config(name)
    opts = obj.get('compilerOptions', {})
    if ('extends' in obj or 'references' in obj or not isinstance(opts, dict) or
            any(k in opts for k in ('outDir', 'outFile', 'tsBuildInfoFile', 'incremental', 'composite',
                                    'plugins', 'paths', 'rootDirs', 'typeRoots', 'baseUrl', 'rootDir'))):
        raise ValueError('目标或产物可能跨项目')
    for field in ('files', 'include', 'exclude'):
        paths = obj.get(field, [])
        if not isinstance(paths, list) or not all(isinstance(p, str) and not Path(p).anchor and
                '..' not in Path(p).parts and ':' not in p for p in paths):
            raise ValueError('输入范围不明确')
    return stamp


MANAGERS = ('npm', 'pnpm', 'yarn', 'bun')
SERVER_NAMES = ('dev', 'serve', 'watch', 'preview', 'start')
SCRIPTS = {'node': ('.js', '.cjs', '.mjs'), 'python': ('.py',), 'python3': ('.py',),
           'py': ('.py',), 'pwsh': ('.ps1',), 'powershell': ('.ps1',)}
# 仅发送固定词表。完整脚本即便匹配也只有用途线索，不能据此证明工作范围。
CHECKS = {('svelte-check', '--tsconfig'), ('tsc', '--noEmit'), ('vue-tsc', '--noEmit')}
BUILDS = {('vite', 'build'), ('tsc', '-b'), ('go', 'build'), ('cargo', 'build'),
          ('next', 'build'), ('webpack', 'build')}
PACKS = {('electron-builder', flag) for flag in ('--win', '--mac', '--linux', '--dir')}
SIGNALS = {
    ('archive', 'zip'): ('package', r'\b(?:Compress-Archive|ZipFile|make_archive|zipSync)\b'),
    ('compiler', 'build'): ('build', r"""\b(?:(?:go|cargo|vite|next|dotnet)(?:[.]exe)?(?:['"]\s*,\s*\[?['" ]{1,8}|\s+)build\b|(?:esbuild|vite)\.build\()"""),
    ('server', 'watch'): ('dev', r'\b(?:createServer|serve_forever|(?:Threading)?HTTPServer|uvicorn\.run|listen|'
                                r'watchFiles|(?:fs|chokidar|watchfiles)\.watch)\s*\(|\bAGENT_GUARD_READY_FILE\b'),
}


def builtin_server(tool, args):
    start = args[0] if args else ''
    return ((tool in ('next', 'nuxt') and start in ('dev', 'start', 'preview'))
            or (tool in ('python', 'python3', 'py') and args[:2] == ['-m', 'http.server'])
            or (tool == 'vite' and 'build' not in args and
                (start in ('', 'dev', 'serve', 'preview') or start.startswith('-'))))


def intent(tool, call):
    if tool in MANAGERS:
        if call in CHECKS:
            return 'single-check'
        if call in BUILDS:
            return 'build'
        if call in PACKS:
            return 'package'
    if tool in SCRIPTS and call in SIGNALS:
        return SIGNALS[call][0]


def script_hint(tool, args, base):
    # 只越过不改变脚本入口的解释器选项。内联命令、模块和脚本参数仍不展开。
    if tool in ('python', 'python3', 'py'):
        while args:
            if args[0] in ('-B', '-u', '-Xutf8'):
                args = args[1:]
            elif args[:2] == ['-X', 'utf8']:
                args = args[2:]
            else:
                break
    if tool == 'node' and args[:1] == ['--watch']:
        args = args[1:]
    # 只接受明确的监听参数，不能靠附加 --watch 把多步脚本改成服务。
    if len(args) > 1 and args[1:] == ['--watch']:
        args = args[:1]
    if tool in ('pwsh', 'powershell'):
        while args and args[0].lower() in ('-nologo', '-noprofile', '-noninteractive'):
            args = args[1:]
        if args and args[0].lower() == '-file':
            args = args[1:]
    if (len(args) != 1 or Path(args[0]).anchor or '..' in Path(args[0]).parts or ':' in args[0]
            or Path(args[0]).suffix.lower() not in SCRIPTS[tool]):
        return base
    try:
        content, stamp = _read(args[0])
    except (OSError, ValueError, RuntimeError):
        return base
    for call, (purpose, pattern) in SIGNALS.items():
        if re.search(pattern, content, re.I):
            readiness = ''
            if purpose == 'dev':
                # 构建和打包优先。仅监视文件的脚本需要在完成初始化后显式报到。
                if re.search(r'\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:build|pack|test)\b', content, re.I):
                    return Scope('heavy', 'build', '脚本包含其他步骤', digest([base.definition, stamp]))
                tcp = re.search(r'\b(?:createServer|serve_forever|(?:Threading)?HTTPServer|uvicorn\.run|listen)\s*\(',
                                content, re.I)
                readiness = 'tcp' if tcp and 'AGENT_GUARD_READY_FILE' not in content else 'file'
            return Scope('heavy', purpose, '脚本用途待核实', digest([base.definition, stamp]), (tool, *call), readiness)
    return base

def inspect(argv, category, activity):
    """普通命令沿用 CLI 判定；只把能独立核对的包装命令作为单项目检查。"""
    tool = Path(argv[0]).stem.lower()
    args = argv[1:]
    source = '命令范围' if activity != 'command' else '范围未知'
    if category == 'medium' and tool in ('go', 'cargo') and activity == 'command':
        source = '指定包检查'
    base = Scope(category, activity, source, digest(argv))
    if category == 'service' and tool not in MANAGERS:
        return base
    if tool in SCRIPTS and category == 'heavy' and activity == 'command':
        return script_hint(tool, args, base)
    manager = tool in MANAGERS
    # 简写也会执行项目脚本，不能比 run 入口少检查一次前后置任务。
    if manager and args and args[0].lower() in (*SERVER_NAMES, 'test', 'lint', 'check', 'typecheck', 'type-check'):
        args = ['run', *args]
    package = manager and bool(args) and args[0].lower() in ('run', 'run-script')
    if not package and tool != 'svelte-check':
        return base
    if category == 'service':
        # dev、start 等只是脚本名。只有核实内置入口后才能沿用固定的启动时间。
        activity = 'command'
    stamps = []
    try:
        if package:
            if len(args) != 2 or not re.fullmatch(r'[\w:-]+', args[1]):
                return Scope('heavy', activity, '范围未知', base.definition)
            name = args[1]
            obj, stamp = _config('package.json')
            stamps.append(stamp)
            scripts = obj.get('scripts')
            if (not isinstance(scripts, dict) or 'workspaces' in obj or Path('pnpm-workspace.yaml').exists() or any(
                    os.getenv(k) for k in ('npm_config_workspace', 'npm_config_workspaces',
                                           'npm_config_script_shell', 'npm_config_prefix'))):
                raise ValueError('脚本入口不明确')
            if re.search(r'(^|:)(build|pack|package|dist|publish|release|e2e|test:all)(:|$)', name, re.I):
                return Scope('heavy', activity, '完整构建或打包', digest([argv, stamps]))
            if any(k + name in scripts for k in ('pre', 'post')):
                raise ValueError('还有其他步骤')
            script = scripts.get(name)
            if not isinstance(script, str) or not re.fullmatch(r'[a-zA-Z0-9_. /-]{1,256}', script):
                raise ValueError('非单条静态调用')
            words = script.split()
            if category == 'service' and words and builtin_server(words[0], words[1:]):
                return base._replace(definition=digest([argv, stamps]))
            if words and words[0] in SCRIPTS:
                return script_hint(words[0], words[1:], Scope('heavy', activity, '范围未知', digest([argv, stamps])))
            purpose = intent(tool, tuple(words))
            if purpose in ('build', 'package'):
                return Scope('heavy', purpose, '自定义构建待识别',
                             digest([argv, stamps]), (tool, *words))
        else:
            words = [tool, *args]
        # 仅归一化不改变目标的参数顺序和显示选项。保留未知参数，让下方的精确匹配拒绝它们。
        if package and words[:1] in (['tsc'], ['vue-tsc']):
            if words[-2:] == ['--pretty', 'false']:
                words = words[:-2]
            if len(words) == 4 and words[1] in ('--project', '-p') and words[3] == '--noEmit':
                words = [words[0], '--noEmit', words[1], words[2]]
        if len(words) == 3 and words[:2] == ['svelte-check', '--tsconfig']:
            config = words[2]
        elif (len(words) in (2, 4) and words[0] in ('tsc', 'vue-tsc') and words[1] == '--noEmit'
              and (len(words) == 2 or words[2] in ('-p', '--project'))):
            config = words[3] if len(words) == 4 else 'tsconfig.json'
        else:
            raise ValueError('无法核实检查范围')
        try:
            stamps.append(_single_config(config))
        except (ValueError, OSError, RuntimeError):
            # 能认出检查用途，不代表插件、增量产物和跨目录引用都可隔离。
            return Scope('heavy', 'check', '范围未知', digest([argv, stamps]))
        definition = digest([argv, stamps])
        if package and name not in ('check', 'typecheck', 'type-check'):
            # 自定义脚本名本身不能证明意图。候选只能来自已核实的单条调用，无路径、原文或自定义名称。
            return Scope('heavy', 'command', '自定义检查待识别', definition, (tool, words[0], words[1]))
        return Scope('medium', 'check', '单项目类型检查', definition)
    except (ValueError, OSError, RuntimeError):
        # 声明 --medium 也不能把真实存在但无法验证的包装脚本降级。
        return Scope('heavy', activity, '范围未知', digest([argv, stamps]))


def nested_package(here):
    return any((p / 'package.json').exists() or (p / 'pnpm-workspace.yaml').exists() for p in here.parents)

def standalone_keys(scope):
    # 没有 Git 时只接收可验证的只读单项目检查。父项目、共享工具链输出或链接工程不猜测隔离。
    if scope.source not in ('单项目类型检查', '自定义检查待识别'):
        return None
    here = Path.cwd().resolve()
    if not (here / 'package.json').is_file() or nested_package(here):
        return None
    try:
        obj, _ = _config('package.json')
        if any(k in obj for k in ('workspaces', 'repository')) or (here / 'pnpm-workspace.yaml').exists():
            return None
        # 同名副本保守视为同一项目；只有临时目录名，没有项目声明时保持串行。
        name = obj.get('name')
        if not isinstance(name, str) or not re.fullmatch(r'(?:@[\w.-]+/)?[\w.-]+', name):
            return None
        return [digest(['directory', os.path.normcase(str(here))]), digest(['package', name.lower()])]
    except (ValueError, OSError, RuntimeError):
        return None


def local_advisor(summary, timeout):
    # 通用版没有联网默认值；只加载安装目录里的适配器，不搜索任务目录的插件。
    adapter = Path(__file__).resolve().with_name('guard_local_model.py')
    if not adapter.is_file() or adapter.is_symlink():
        return None
    import guard_local_model
    if Path(guard_local_model.__file__).resolve() == adapter:
        return guard_local_model.suggest(summary, timeout)


class Review:
    """每份申请只发一次。后台线程只能提交一条线索，没有票据、队列或授权入口。"""
    def __init__(self, evidence, verify, suggest=local_advisor):
        self.evidence, self.verify, self.suggest = evidence, verify, suggest
        self.peer = self.reply = None
        self.finished = False
        tool, *call = evidence.hint
        self.candidate = intent(tool, tuple(call))

    def start(self, peer):
        if not peer or self.peer:
            return
        self.peer, self.deadline = peer, time.monotonic() + 5
        tool, checker, option = self.evidence.hint
        if not self.candidate:
            self.finished = True
            return
        summary = dict(tool=tool, invocation=[checker, option], targets=1, candidates=[self.candidate, 'unknown'])

        def ask():
            try:
                result = self.suggest(summary, 5)
                accepted = bool(self.candidate) and result == {'candidate': self.candidate}
            except Exception:
                # 不把网关异常原文带进队列或终端。
                accepted = False
            self.reply = time.monotonic(), accepted

        try:
            threading.Thread(target=ask, daemon=True).start()
        except RuntimeError:
            self.finished = True

    def result(self):
        if not self.peer or self.finished:
            return None
        reply = self.reply
        if reply is None and time.monotonic() < self.deadline:
            return None
        self.finished = True
        if not reply or reply[0] > self.deadline or not reply[1]:
            return False
        # 只凭识别结果不能降级；用实际目标重新读取本地配置和归属。
        try:
            return self.verify()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return False
