"""只读、定长的目标证据。始终以真实执行目录解析；不调用 Shell 或项目工具。"""
import ast
from collections import Counter
import ctypes
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import subprocess
import sys
from typing import NamedTuple
import threading
import time
import tomllib


def digest(value):
    return hashlib.sha256(json.dumps(value, separators=(',', ':')).encode()).hexdigest()


class Scope(NamedTuple):
    category: str
    activity: str
    source: str
    definition: str
    hint: tuple = ()
    readiness: str = ''
    wrapped: tuple = ()
    plugin: str = ''
    checked_config: str = ''
    features: tuple = ()
    metered: bool = False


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


def _single_config(name, *, require_no_emit=False):
    # 只接受项目内单个独立配置；不递归加载继承树，不展开通配符。
    if not re.fullmatch(r'(?:\./)?[\w.-]+\.json', name):
        raise ValueError('目标不明确')
    obj, stamp = _config(name)
    opts = obj.get('compilerOptions', {})
    if ('extends' in obj or 'references' in obj or not isinstance(opts, dict) or
            (require_no_emit and opts.get('noEmit') is not True) or
            any(k in opts for k in ('generateTrace', 'generateCpuProfile', 'declarationDir')) or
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

# 键是唯一可发送的新增线索；值只用于本地显示用途，不表示任务范围。
INFER_SIGNALS = {
    ('go', 'test'): 'test', ('go', 'vet'): 'check',
    ('cargo', 'test'): 'test', ('cargo', 'check'): 'check', ('cargo', 'clippy'): 'check',
    ('dotnet', 'test'): 'test', ('pytest', 'run'): 'test', ('vitest', 'run'): 'test', ('jest', 'run'): 'test',
    **dict.fromkeys(CHECKS, 'check'),
    ('node', 'test'): 'test',
    ('esbuild', 'bundle'): 'build', ('eslint', 'check'): 'check', ('prettier', 'check'): 'check',
}
PYTHONS = ('python', 'python3', 'py')
POWERSHELL = ('pwsh', 'powershell')
INTERPRETER_FLAGS = {
    'node': ('--no-warnings',),
    **dict.fromkeys(PYTHONS, ('-B', '-u', '-Xutf8')),
    **dict.fromkeys(POWERSHELL, ('-nologo', '-noprofile', '-noninteractive')),
}
LAUNCHERS = {
    'node': (re.compile(r'\b(?:exec(?:File)?(?:Sync)?|spawn(?:Sync)?)\s*\('), r'\bprocess\.argv\b'),
    'python': (re.compile(r'\b(?:subprocess\.(?:run|call|Popen|check_call|check_output)|os\.system)\s*\('), r'\bsys\.argv\b'),
    'powershell': (re.compile(r'(?im)(?:^|[;\n{|])[ \t]*&\s+|\bStart-Process(?:\s+-FilePath)?\s+'), r'\$args\b'),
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
    if tool == 'wsl':
        if call == ('compiler', 'build'):
            return 'build'
        if call in INFER_SIGNALS:
            return 'infer'
    if tool in SCRIPTS:
        if call in SIGNALS:
            return SIGNALS[call][0]
        if call in INFER_SIGNALS:
            return 'infer'


def _local_path(name):
    path = Path(name)
    parts = path.parts[bool(path.anchor):]
    if (not name or len(name) > 4096 or name.startswith(('//', '\\\\')) or (path.anchor and not path.is_absolute())
            or (os.name != 'nt' and '\\' in name) or name.endswith(('/', '\\', '/.', '\\.'))
            or any(p.rstrip(' .') != p or re.search(r'[<>:"|?*\x00-\x1f]', p) or PureWindowsPath(p).is_reserved()
                   for p in parts)):
        raise ValueError('路径不明确')
    if not path.is_absolute():
        path = Path.cwd() / path
    if os.name == 'nt' and (not re.fullmatch(r'[a-zA-Z]:\\', path.anchor)
                            or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) != 3):
        raise ValueError('路径不在本机固定磁盘')
    return path


def local_file(name, *, shared_tool=False):
    path = _local_path(name)
    # 逐级从盘根检查，不先 resolve，避免主动跟随链接或挂载点。
    for directory in reversed(path.parents):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('脚本父目录不明确')
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or (not shared_tool and info.st_nlink != 1)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('不是独立的普通文件')
    return path, info


def _read_local_bytes(name, *, shared_tool=False):
    path, info = local_file(name, shared_tool=shared_tool)
    if info.st_size > 131072:
        raise ValueError('超出定长读取范围')
    with path.open('rb') as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError('文件发生变更')
        raw = stream.read(131073)
    if len(raw) > 131072:
        raise ValueError('超出定长读取范围')
    return raw


def _read_script(name):
    raw = _read_local_bytes(name)
    if b'\0' in raw:
        raise ValueError('脚本不是定长 UTF-8 文本')
    return raw.decode('utf-8-sig'), hashlib.sha256(raw).hexdigest()


def _non_json_constant(value):
    raise ValueError('清单包含非 JSON 常量')


def _ts_input(value, directory, *, pattern=False):
    # 只检查固定目录前缀，不展开通配符或遍历源码树。配置变量和上级跳转不作猜测。
    if (not isinstance(value, str) or not value or '$' in value or '..' in Path(value).parts
            or (Path(value).anchor and not Path(value).is_absolute())):
        raise ValueError('类型检查路径不明确')
    prefix, star, suffix = value.replace('\\', '/').partition('*')
    if star and (not pattern or not prefix.endswith('/') or not re.fullmatch(r'(?:\*/\*)?[\w.-]*', suffix)):
        raise ValueError('不支持的匹配模式')
    path = _local_path(str(directory / Path(prefix)))
    here = Path.cwd()
    if not path.is_relative_to(here):
        raise ValueError('配置目标跨出工作目录')
    current = here
    for part in path.relative_to(here).parts:
        current /= part
        info = current.lstat()
        if (part.lower() == '.git' or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)
                or (stat.S_ISDIR(info.st_mode) and (current / '.git').exists())):
            raise ValueError('目标是链接或嵌套仓库')
    if star and not path.is_dir():
        raise ValueError('通配符前缀不是目录')
    return path


def _ts_config(path):
    content, stamp = _read_script(str(path))
    obj = json.loads(content, object_pairs_hook=_unique, parse_constant=_non_json_constant)
    if not isinstance(obj, dict) or set(obj) - {'extends', 'include', 'files', 'exclude', 'compilerOptions'}:
        raise ValueError('不支持的项目配置')
    if not isinstance(obj.get('compilerOptions', {}), dict):
        raise ValueError('编译选项不明确')
    return obj, stamp


def _external_ts_check(args, base):
    # 只接受直接 tsc 的单配置只读调用。额外参数可能写缓存、输出诊断文件或切换项目。
    if len(args) != 3:
        return base
    if args[0].lower() == '--noemit':
        flag, name = args[1:]
    elif args[-1].lower() == '--noemit':
        flag, name = args[:2]
    else:
        return base
    config = Path(name)
    if (flag.lower() not in ('-p', '--project') or not config.is_absolute()
            or config.is_relative_to(Path.cwd()) or not re.fullmatch(r'tsconfig(?:[.-][\w.-]+)?\.json', config.name, re.I)):
        return base
    try:
        here = Path.cwd()
        root = next((p for p in (here, *here.parents) if (p / '.git').exists()), None)
        if not root or config.is_relative_to(root):
            return base
        child, stamp = _ts_config(config)
        parent, parent_stamp, directory = {}, None, config.parent
        if 'extends' in child:
            inherited = _ts_input(child['extends'], config.parent)
            if inherited.suffix.lower() != '.json':
                return base
            parent, parent_stamp = _ts_config(inherited)
            if 'extends' in parent:
                return base
            directory = inherited.parent
        if not (child.get('include') or child.get('files')):
            return base
        # 每个字段独立覆盖，相对路径按声明它的配置解析。父配置仍可能额外引入 files。
        for field in ('files', 'include', 'exclude'):
            paths = child.get(field, parent.get(field, []))
            if not isinstance(paths, list) or len(paths) > 128:
                return base
            for value in paths:
                _ts_input(value, config.parent if field in child else directory, pattern=field != 'files')
        overrides = child.get('compilerOptions', {})
        options = {**parent.get('compilerOptions', {}), **overrides}
        # --noEmit 仍可能产生 .tsbuildinfo。仅接受可静态核对的选项，不运行项目工具。
        allowed = {'noEmit', 'incremental', 'composite', 'target', 'module', 'moduleResolution', 'jsx',
                   'strict', 'skipLibCheck', 'allowJs', 'checkJs', 'esModuleInterop', 'resolveJsonModule',
                   'isolatedModules', 'lib', 'types', 'typeRoots', 'paths', 'plugins'}
        if (set(options) - allowed or 'plugins' in overrides or options.get('noEmit', True) is not True
                or any(options.get(k, False) is not False for k in ('incremental', 'composite'))):
            return base
        types = options.get('types', [])
        aliases = options.get('paths', {})
        # tsc 不加载编辑器插件，仅允许项目原有的简单包名，不接受路径或插件参数。
        plugins = options.get('plugins', [])
        package = r'(?:@[\w-]+/)?[\w-]+'
        if (not isinstance(plugins, list)
                or any(not isinstance(p, dict) or set(p) != {'name'} or not isinstance(p['name'], str)
                       or not re.fullmatch(package, p['name']) for p in plugins)):
            return base
        if (not isinstance(types, list) or not isinstance(aliases, dict) or len(aliases) > 64
                or any(not isinstance(t, str) or not re.fullmatch(package, t) for t in types)):
            return base
        remaining = 128
        for key, paths in [('typeRoots', options.get('typeRoots', [])), *(('paths', v) for v in aliases.values())]:
            if not isinstance(paths, list) or len(paths) > remaining:
                return base
            remaining -= len(paths)
            for value in paths:
                _ts_input(value, config.parent if key in overrides else directory, pattern=key == 'paths')
        # 现有启动前复核会重读两份文件。队列只保存摘要，不保存路径或配置原文。
        return base._replace(source='单项目类型检查', definition=digest([base.definition, stamp, parent_stamp]),
                             checked_config=name)
    except (OSError, ValueError, RuntimeError, OverflowError):
        return base


def plugin_check(argv):
    unknown = Scope('heavy', 'command', '范围未知', digest(argv))
    if (Path(argv[0]).name.lower() not in ('herdr-app', 'herdr-app.exe')
            or len(argv) != 3 or argv[1] != 'check' or argv[2].startswith(('-', '@'))):
        return unknown
    try:
        if os.path.dirname(argv[0]):
            local_file(argv[0])
        target = _local_path(argv[2])
        manifest, stamp = _read_script(str(target / 'mod.json'))
        if not isinstance(json.loads(manifest, object_pairs_hook=_unique, parse_constant=_non_json_constant), dict):
            return unknown
        main = _read_local_bytes(str(target / 'main.js'))
    except (OSError, ValueError, RuntimeError):
        return unknown
    definition = digest([unknown.definition, os.path.normcase(str(target)), stamp, hashlib.sha256(main).hexdigest()])
    return Scope('medium', 'plugin-check', '单插件加载检查', definition)


def _invocation_signal(tool, option):
    option = option.lower()
    if tool == 'eslint' and option not in ('--fix', '--fix-dry-run'):
        return 'eslint', 'check'
    if tool == 'prettier' and option in ('--check', '-c'):
        return 'prettier', 'check'
    if tool == 'node' and option == '--test':
        return 'node', 'test'
    call = tool, '--noEmit' if option == '--noemit' else option
    if tool in ('pytest', 'vitest', 'jest'):
        return tool, 'run'
    if call in INFER_SIGNALS:
        return call
    if call in BUILDS or call in (('dotnet', 'build'), ('cmake', '--build')):
        return 'compiler', 'build'


def _literal_signal(target):
    word = re.match(r'''(?:['"`](?:[^'"`\r\n]*[/\\])??)?([a-z][a-z0-9-]*)(?:\.(?:exe|cmd))?['"`]?(?=$|[\s,)\]])''',
                    target, re.I)
    if word:
        option = re.match(r'''(?:\s*,\s*\[?\s*|\s+(?:-ArgumentList\s+(?:@\(\s*)?)?)['"`]?([\w-]+)''',
                          target[word.end():], re.I)
        return _invocation_signal(word[1].lower(), option[1] if option else '')


def _array_signal(content):
    # 只解析简单的 Python 包装器。单次赋值必须在调用之前，不能有其他代码改写命令。
    if len(content) > 4096:
        return None
    try:
        body = ast.parse(content).body
    except (SyntaxError, ValueError, RecursionError):
        return None
    if any(not isinstance(stmt, (ast.Import, ast.ImportFrom)) for stmt in body[:-2]):
        return None
    match body[-2:]:
        case [ast.Assign(targets=[ast.Name(id=name)], value=ast.List(elts=parts) | ast.Tuple(elts=parts)),
              ast.Expr(value=ast.Call(func=ast.Attribute(value=ast.Name(id='subprocess'), attr=method),
                                      args=[ast.Name(id=arg)], keywords=[]))]:
            if name != arg or method not in ('run', 'call', 'Popen', 'check_call', 'check_output'):
                return None
        case _:
            return None
    if not 1 <= len(parts) <= 32 or not all(isinstance(p, ast.Constant) and isinstance(p.value, str)
                                            and len(p.value) <= 256 for p in parts):
        return None
    entry = parts[0].value.lower().removesuffix('.exe').removesuffix('.cmd')
    return _invocation_signal(entry, parts[1].value if len(parts) > 1 else '')


def _writes_archive(content):
    # 带脚本参数时只作本地用途判断。区分读取已有 ZIP 和创建或追加归档。
    if 'ZipFile' not in content and 'make_archive' not in content:
        return False
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError, RecursionError):
        return False
    modules = {a.asname or a.name: a.name for n in tree.body if isinstance(n, ast.Import) for a in n.names}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or not isinstance(node.func.value, ast.Name):
            continue
        call = modules.get(node.func.value.id), node.func.attr
        if call == ('shutil', 'make_archive'):
            return True
        if call == ('zipfile', 'ZipFile'):
            mode = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == 'mode'), None)
            if isinstance(mode, ast.Constant) and mode.value in ('w', 'x', 'a'):
                return True
    return False


def _python_media(content):
    if not any(word in content.lower() for word in ('ffmpeg', 'wave', 'pil', 'soundfile')):
        return None
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError, RecursionError):
        return None
    nodes = list(ast.walk(tree))
    # 音频和图片只在本机标注。需要真实导入与对应调用，不能从文件名或注释推断。
    modules = {a.asname or a.name: a.name for n in nodes if isinstance(n, ast.Import) for a in n.names}
    images = {a.asname or a.name for n in nodes if isinstance(n, ast.ImportFrom) and n.module == 'PIL'
              for a in n.names if a.name == 'Image'}
    for n in nodes:
        if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute) or not isinstance(n.func.value, ast.Name):
            continue
        owner, method = n.func.value.id, n.func.attr
        if ((modules.get(owner) == 'wave' and method == 'open')
                or (modules.get(owner) == 'soundfile' and method in ('read', 'write'))):
            return 'audio'
        if owner in images and method in ('open', 'new', 'fromarray'):
            return 'image'
    if 'ffmpeg' not in content.lower():
        return None
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    bindings, reads, assignments = Counter(), Counter(), {}
    for node in nodes:
        match node:
            case ast.alias(name='*'):
                return None
            case ast.alias(name=name, asname=alias):
                bindings[alias or name.split('.')[0]] += 1
            case ast.Name(id=name, ctx=ast.Load()):
                reads[name] += 1
            case (ast.Name(id=name) | ast.arg(arg=name) | ast.ExceptHandler(name=name) | ast.MatchAs(name=name)
                  | ast.MatchStar(name=name) | ast.MatchMapping(rest=name) | ast.FunctionDef(name=name)
                  | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name)):
                bindings[name] += 1
            case ast.Assign(targets=[ast.Name(id=name)], value=value):
                assignments[name] = node, value
    imports = {name.asname or name.name: stmt for stmt in tree.body if isinstance(stmt, ast.Import)
               for name in stmt.names if name.name == 'subprocess'}
    # 唯一绑定且只读模块属性，排除重赋值、参数遮蔽及直接替换 subprocess 方法。
    attrs = Counter(node.value.id for node in nodes if isinstance(node, ast.Attribute)
                    and isinstance(node.ctx, ast.Load) and isinstance(node.value, ast.Name))

    def earlier(stmt, node):
        owner = parents[stmt]
        while node in parents and parents[node] is not owner:
            node = parents[node]
        return (stmt in getattr(owner, 'body', ()) and node in owner.body
                and (stmt.lineno, stmt.col_offset) < (node.lineno, node.col_offset))

    commands = []
    for node in nodes:
        match node:
            case ast.Call(func=ast.Attribute(value=ast.Name(id=alias), attr=method), args=[command], keywords=options):
                if (alias in imports and bindings[alias] == 1 and attrs[alias] == reads[alias]
                        and method in ('run', 'call', 'Popen', 'check_call', 'check_output') and earlier(imports[alias], node)
                        and all(opt.arg not in (None, 'executable') and (opt.arg != 'shell'
                                or isinstance(opt.value, ast.Constant) and opt.value.value is False) for opt in options)):
                    commands.append(command)
    prefix_reads = Counter(left.id for command in commands if isinstance(command, ast.BinOp)
                           and isinstance(command.op, ast.Add) and isinstance(left := command.left, ast.Name)
                           and isinstance(command.right, (ast.List, ast.Tuple)))

    def fixed(name):
        binding = assignments.get(name.id)
        if binding and bindings[name.id] == 1 and earlier(binding[0], name):
            return binding[1]
        return name

    def literal(node):
        if isinstance(node, ast.Name):
            node = fixed(node)
        return node.value.lower() if isinstance(node, ast.Constant) and isinstance(node.value, str) else ''

    media = None
    for command in commands:
        if isinstance(command, ast.BinOp) and isinstance(command.op, ast.Add):
            left, right = command.left, command.right
            if (not isinstance(left, ast.Name) or prefix_reads[left.id] != reads[left.id]
                    or not isinstance(prefix := fixed(left), (ast.List, ast.Tuple))
                    or type(prefix) is not type(right) or not all(literal(p) for p in prefix.elts)):
                continue
            parts = prefix.elts + right.elts
        elif isinstance(command, (ast.List, ast.Tuple)):
            parts = command.elts
        else:
            continue
        if parts and isinstance(parts[0], ast.Constant) and PureWindowsPath(literal(parts[0])).name in ('ffmpeg', 'ffmpeg.exe'):
            media = 'ffmpeg'
            args = list(map(literal, parts[1:]))
            if any(arg.endswith(('.wav', '.mp3')) or re.fullmatch(r'-(?:ar|ac|af|acodec|sample_fmt|(?:c|codec|b|filter):a)(?::[\w:]+)?', arg)
                   for arg in args):
                return 'audio'
    return media


# 特征只说明出现过哪些操作；不把匹配文本、参数、路径、文件数量或脚本名交给模型。
SCRIPT_FEATURES = {
    'reads': r'\b(?:readFile(?:Sync)?|read_text|read_bytes)\s*\(',
    'writes': r'\b(?:writeFile(?:Sync)?|write_text|write_bytes|copyfile|mkdirSync)\s*\(|--basetemp\b|\b(?:outfile|outdir)\s*:',
    'launches': r'\b(?:subprocess\.\w+|spawn(?:Sync)?|execFile(?:Sync)?)\s*\(',
    'arguments': r'\b(?:sys|process)\.argv\b',
    'changesDirectory': r'\b(?:os|process)\.chdir\s*\(',
    'entryPoints': r'\bentryPoints\s*:',
}


def _script_signal(tool, content, forwarded, legacy):
    # 只取有操作的固定词法线索，不执行或完整解析解释器语言。
    content = re.sub(r'(?m)^[ \t]*(?:#|//).*', '', content)
    if tool == 'node' and re.search(r'''['"]esbuild['"]''', content) and re.search(
            r'''\bbuild(?:Sync)?\s*\(\s*\{''', content) and re.search(r'\bentryPoints\s*:', content):
        return 'esbuild', 'bundle'
    if legacy:
        for call, (_, pattern) in SIGNALS.items():
            if re.search(pattern, content, re.I):
                return call
    if tool in POWERSHELL:
        for statement in re.finditer(r'(?:^|[;\n{|])[ \t]*', content):
            call = _literal_signal(content[statement.end():statement.end() + 512])
            if call:
                return call
    elif tool in PYTHONS and re.search(r'\bpytest\.main\s*\(', content):
        return 'pytest', 'run'
    family = 'powershell' if tool in POWERSHELL else 'python' if tool in PYTHONS else 'node'
    launcher, argv_marker = LAUNCHERS[family]
    launched = False
    for launch in launcher.finditer(content):
        target = content[launch.end():launch.end() + 512].lstrip()
        if target.startswith(('[', '(')):
            target = target[1:].lstrip()
        if not target or target[0] in '])},;' or re.match(r'''(['"`])\s*\1(?=$|[\s,)\]])''', target):
            continue
        call = _literal_signal(target)
        if call:
            return call
        if re.search(argv_marker, target):
            if not forwarded and re.match(argv_marker, target):
                continue
            # Python -c 占 sys.argv[0]，包装器有时先消费目录等参数再转交余下命令。
            start = re.match(r'sys\.argv\[\s*([1-9]\d{0,3})\s*:\s*\]', target) if tool in PYTHONS else None
            offset = int(start[1]) - 1 if start else 0
            if offset < len(forwarded):
                entry = PureWindowsPath(forwarded[offset]).name.lower().removesuffix('.exe').removesuffix('.cmd')
                call = _invocation_signal(entry, forwarded[offset + 1] if len(forwarded) > offset + 1 else '')
                if call:
                    return call
        launched = True
    if (tool == 'node' and launched and re.search(r'\b(?:node:assert|assert\.\w+\()', content)
            and re.search(r'\.test\.[cm]?js\b|[\'"]--test[\'"]', content)):
        return 'node', 'test'
    # 无法核实工具和操作时不再只凭 subprocess.run 请求模型猜用途。
    if launched and tool in PYTHONS:
        return _array_signal(content)


def _pytest_targets(content, script):
    # 只匹配完整语法树，不执行脚本。遇到额外语句、动态参数或未知输出就退回用途提示。
    if 'pytest.main' not in content or len(content) > 8192 or any(os.getenv(key) for key in (
            'PYTEST_ADDOPTS', 'PYTEST_PLUGINS', 'PYTHONPATH')):
        return None
    nodes = ast.parse(content).body
    if not nodes:
        return None
    imports = []
    while nodes and isinstance(nodes[0], (ast.Import, ast.ImportFrom)):
        imports.append(ast.unparse(nodes.pop(0)))
    if 'import pytest' not in imports or set(imports) - {'import pytest', 'import sys', 'import os', 'from pathlib import Path'}:
        return None
    match nodes:
        case [*setup, ast.Raise(exc=ast.Call(func=ast.Name(id='SystemExit'), keywords=[], args=[
                ast.Call(func=ast.Attribute(value=ast.Name(id='pytest'), attr='main'), keywords=[],
                         args=[ast.List(elts=options)])]), cause=None)]:
            pass
        case _:
            return None
    if not setup:
        return [o.value for o in options] if all(isinstance(o, ast.Constant) and isinstance(o.value, str) for o in options) else None
    # 隔离测试可切换到脚本目录，但输入和配置必须来自当前项目，临时输出必须按进程分开。
    if len(setup) not in (4, 5) or not Path(script).is_absolute():
        return None
    scratch, project, change, *rest = setup
    if (ast.unparse(scratch) != 'scratch = Path(__file__).resolve().parent' or ast.unparse(change) != 'os.chdir(scratch)'
            or not {'import sys', 'import os', 'from pathlib import Path'} <= set(imports)):
        return None
    match project:
        case ast.Assign(targets=[ast.Name(id='root')], value=ast.Call(func=ast.Name(id='Path'),
                        args=[ast.Constant(value=str(path))], keywords=[])) if Path(path) == Path.cwd():
            pass
        case _:
            return None
    if len(rest) == 2 and not re.fullmatch(r"os\.environ\.pop\('[A-Z_]+', None\)", ast.unparse(rest[0])):
        return None
    match rest[-1]:
        case ast.Assign(targets=[ast.Name(id='args')], value=ast.BoolOp(op=ast.Or(), values=[source, ast.List(elts=targets)])) if ast.unparse(source) == 'sys.argv[1:]':
            pass
        case _:
            return None
    flags = [ast.unparse(o) for o in options]
    if (len(flags) < 5 or flags[:3] != ["'-c'", "str(root / 'pyproject.toml')", "'--basetemp'"]
            or not re.fullmatch(r"str\(scratch / f'[\w-]+\{os\.getpid\(\)\}'\)", flags[3])
            or set(flags[4:-1]) - {"'--tb=short'", "'-q'"} or flags[-1] != '*args'):
        return None
    local_file('pyproject.toml')
    names = []
    for target in targets:
        match = re.fullmatch(r"str\(root / '([\w./-]+\.py)'\)(?: \+ '((?:::\w+)+)')?", ast.unparse(target))
        if not match:
            return None
        names.append(match[1] + (match[2] or ''))
    return names


def _wrapped_test(tool, script, content, definition):
    # 只有完整的、无转发的单步测试可以借用目标项目；不能只凭脚本名或命令片段。
    try:
        if tool in PYTHONS:
            names = _pytest_targets(content, script)
            if not names or len(names) > 16:
                return None
            stamps = []
            for name in names:
                if not re.fullmatch(r'[\w./-]+\.py(?:::\w+)*', name) or name.startswith('-'):
                    return None
                path = _ts_input(name.split('::', 1)[0], Path.cwd())
                _, info = local_file(str(path))
                stamps.append((info.st_ino, info.st_size, info.st_mtime_ns))
            if 'os.chdir' in content:
                stamps.append(_read_script('pyproject.toml')[1])
            return Scope('medium' if len(names) == 1 and 'os.chdir' not in content else 'heavy',
                         'test', '指定文件测试', digest([definition, stamps]), wrapped=('pytest', *names))
        if tool == 'node' and len(content) <= 4096:
            match = re.fullmatch(r'''\s*const\s*\{\s*execFileSync\s*\}\s*=\s*require\(['"]node:child_process['"]\);\s*'''
                                 r'''execFileSync\(process\.execPath,\s*\[['"]--test['"],\s*['"]([\w./-]+\.[cm]?js)['"]\]\);?\s*''', content)
            if match:
                words = ['node', '--test', match[1]]
                return _file_check(words, definition)._replace(wrapped=tuple(words))
    except (SyntaxError, OSError, ValueError, RuntimeError, OverflowError):
        return None


def _local_media(script, content):
    # 只取入口同目录内的静态导入，最多两层、四次读取；不查包目录，也不导入用户代码。
    entry = Path(script).absolute()
    seen, stamps = {entry}, []
    pending = [(content, 0)]
    for source, depth in pending:
        try:
            statements = ast.parse(source).body
        except (SyntaxError, ValueError, RecursionError):
            continue
        for stmt in statements:
            if isinstance(stmt, ast.ImportFrom) and not stmt.level:
                names = [stmt.module]
            elif isinstance(stmt, ast.Import):
                names = [alias.name for alias in stmt.names]
            else:
                continue
            for name in names:
                if not name or not name.isidentifier() or name in sys.stdlib_module_names:
                    continue
                path = entry.with_name(name + '.py')
                if path in seen:
                    continue
                if len(seen) >= 5:
                    return None, stamps
                seen.add(path)
                try:
                    module, stamp = _read_script(str(path))
                except (OSError, ValueError, RuntimeError):
                    continue
                stamps.append(stamp)
                media = _python_media(module)
                if media:
                    return media, stamps
                if depth == 0:
                    pending.append((module, 1))
    return None, stamps


def _batch_validation(script, content):
    # 只标用途，不执行 JS，也不把循环的次数当作实际文件数或并行依据。
    if len(content) > 16384 or 'for' not in content:
        return None
    imported = re.search(r'''(?m)^\s*import\s*\{\s*((?:check|validate|verify|assert)\w*)\s*\}\s*'''
                         r'''from\s*['"]\./([\w./-]+\.[cm]?js)['"]''', content)
    loop = re.search(r'\bfor\s*\(', content)
    if not imported or not loop or imported.end() > loop.start():
        return None
    name, relative = imported.groups()
    path = Path(relative)
    if path.anchor or '..' in path.parts or len(path.parts) > 6:
        return None
    header = re.compile(r'''for\s*\(\s*const\s+\w+\s+of\s+\[([^\]\r\n]{1,256})\]\s*\)\s*\{?\s*''')
    pos, targets = loop.start(), 1
    for _ in range(2):
        match = header.match(content, pos)
        if not match:
            break
        values = match[1].split(',')
        if not all(re.fullmatch(r'''\s*(['"])[\w.-]{0,40}\1\s*''', v) for v in values):
            return None
        targets *= len(values)
        pos = match.end()
    if not 2 <= targets <= 32 or not re.match(r'(?:const\s+[\w{}, ]+\s*=\s*)?await\s+' + re.escape(name) + r'\s*\(', content[pos:]):
        return None
    try:
        helper, stamp = _read_script(str(Path(script).absolute().parent / path))
    except (OSError, ValueError, RuntimeError):
        return None
    if (re.search(r'\bexport\s+(?:async\s+)?function\s+' + re.escape(name) + r'\s*\(', helper)
            and re.search(r'\bthrow\s+new\s+\w+|\bassert\s*[(.]', helper)):
        return stamp


def interpreter_args(tool, args):
    # 只越过不改入口的选项；不展开模块、预加载、编码命令或响应文件。
    flags = INTERPRETER_FLAGS.get(tool, ())
    offset = 0
    while offset < len(args):
        flag = args[offset].lower() if tool in POWERSHELL else args[offset]
        # Python 区分 -I（隔离）和 -i（交互）；不能按小写归一化或跨越 -m、-c。
        if flag in flags or (tool in PYTHONS and re.fullmatch(r'-[IBuEs]{1,8}', flag)):
            offset += 1
        elif tool in PYTHONS and tuple(args[offset:offset + 2]) == ('-X', 'utf8'):
            offset += 2
        elif (tool in POWERSHELL and flag == '-executionpolicy' and offset + 1 < len(args)
              and args[offset + 1].lower() in ('bypass', 'remotesigned', 'restricted', 'allsigned', 'unrestricted', 'default')):
            offset += 2
        else:
            break
    return args[offset:]


def script_hint(tool, args, base, *, media_only=False):
    original = args
    args = interpreter_args(tool, args)
    direct = len(args) == 1 and not args[0].startswith('-')
    if tool == 'node' and args[:1] == ['--watch']:
        args = args[1:]
    # 只接受明确的监听参数，不能靠附加 --watch 把多步脚本改成服务。
    if len(args) > 1 and args[1:] == ['--watch']:
        args = args[:1]
    if not args:
        return base
    entry = args[0].lower() if tool in POWERSHELL else args[0]
    forwarded = args[1:]
    try:
        if (tool in PYTHONS and entry == '-c') or (tool in POWERSHELL and entry in ('-command', '-c')):
            command = forwarded if tool in POWERSHELL else forwarded[:1]
            if not command or sum(map(len, command)) + len(command) - 1 > 131072:
                return base
            content = ' '.join(command)
            if not content.strip() or '\0' in content:
                return base
            stamp = digest(content)
            forwarded = forwarded[1:]
            legacy = True
            local_entry = False
        else:
            if (tool in POWERSHELL and entry in ('-file', '-f')) or (tool not in POWERSHELL and entry == '--'):
                args = forwarded
            if not args or args[0].startswith('-') or Path(args[0]).suffix.lower() not in SCRIPTS[tool]:
                return base
            content, stamp = _read_script(args[0])
            forwarded = args[1:]
            legacy = not forwarded
            local_entry = not forwarded and not Path(args[0]).anchor and '..' not in Path(args[0]).parts
    except (OSError, ValueError, RuntimeError):
        return base
    if tool in PYTHONS and not (direct and 'AGENT_GUARD_TURN' in content) and (media := _python_media(content)):
        return Scope('heavy', media, '范围未知', digest([base.definition, stamp]), metered=True)
    if tool in PYTHONS and forwarded and entry != '-c' and _writes_archive(content):
        return Scope('heavy', 'package', '脚本打包', digest([base.definition, stamp]), metered=True)
    if media_only:
        return base
    if tool in POWERSHELL:
        wrapped = _powershell_wsl(content, base, stamp)
        if wrapped:
            return wrapped
    # 协作式交互脚本仍按重任务启动。只有本次进程实际交回许可、持续空闲才能释放。
    if (direct and tool in ('node', *PYTHONS)
            and 'AGENT_GUARD_TURN' in content):
        return Scope('heavy', 'interactive', '范围未知', digest([base.definition, stamp]))
    # 启动计时不是局部单测；只标出用途，动态派发的工作量仍按未知处理。
    if (tool == 'node' and re.search(r'\bspawnSync\s*\(', content)
            and len(re.findall(r'\b(?:Date|performance)\.now\(\)', content)) >= 2
            and not any(re.search(p, content, re.I) for _, p in SIGNALS.values())):
        return Scope('heavy', 'benchmark', '范围未知', digest([base.definition, stamp]), metered=True)
    if direct and tool in (*PYTHONS, 'node'):
        checked = _wrapped_test(tool, args[0], content, digest([base.definition, stamp]))
        if checked:
            return checked
    if direct and tool == 'node':
        validator = _batch_validation(args[0], content)
        if validator:
            return Scope('heavy', 'check', '多目标验收', digest([base.definition, stamp, validator]), metered=True)
    if direct and tool in PYTHONS and not os.getenv('PYTHONSAFEPATH') and not any('I' in f for f in original[:-1]):
        media, dependencies = _local_media(args[0], content)
        if dependencies:
            stamp = digest([stamp, dependencies])
        if media:
            return Scope('heavy', media, '范围未知', digest([base.definition, stamp]), metered=True)
    call = _script_signal(tool, content, forwarded, legacy)
    if call:
        purpose = INFER_SIGNALS[call] if call in INFER_SIGNALS else SIGNALS[call][0]
        readiness = ''
        # 外部脚本和内联命令可以提示用途，不能借此启动监听、提前归还名额。
        if purpose == 'dev' and not local_entry:
            purpose = 'command'
        elif purpose == 'dev':
            # 构建和打包优先。仅监视文件的脚本需要在完成初始化后显式报到。
            if re.search(r'\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:build|pack|test)\b', content, re.I):
                return Scope('heavy', 'build', '脚本包含其他步骤', digest([base.definition, stamp]))
            tcp = re.search(r'\b(?:createServer|serve_forever|(?:Threading)?HTTPServer|uvicorn\.run|listen)\s*\(',
                            content, re.I)
            readiness = 'tcp' if tcp and 'AGENT_GUARD_READY_FILE' not in content else 'file'
        features = ()
        if tool in (*PYTHONS, 'node') and entry != '-c':
            features = tuple(key for key, pattern in SCRIPT_FEATURES.items() if re.search(pattern, content))
        return Scope('heavy', purpose, '脚本用途待核实', digest([base.definition, stamp]), (tool, *call), readiness,
                     features=features)
    # 不提交模型不等于不核对入口；动态脚本在排队期间也可能被替换。
    return base._replace(definition=digest([base.definition, stamp]), metered=tool in (*PYTHONS, 'node'))


def shell_scope(args, base):
    # 只给无参数、单条字面测试命令核定范围。多步脚本只标用途，即使其中有测试也不降级。
    if (len(args) != 1 or args[0].startswith('-') or not args[0].endswith('.sh')
            or '/' not in args[0] or '\\' in args[0]):
        return base
    try:
        content, stamp = _read_script(args[0])
    except (ValueError, OSError, RuntimeError):
        return base
    definition = digest([base.definition, stamp])
    body = re.sub(r'(?m)^[ \t]*#[^\n]*', '', content).strip(' \t\r\n')
    if (not any(os.getenv(k) for k in ('BASH_ENV', 'ENV', 'GOFLAGS', 'NODE_OPTIONS', 'PYTEST_ADDOPTS'))
            and re.fullmatch(r'[a-zA-Z0-9_./ \t-]{1,512}', body) and '..' not in body):
        words = body.removeprefix('exec ').split()
        command = ' '.join(words)
        if words and not words[-1].startswith('-') and re.fullmatch(r'(?:go (?:test|vet) \.(?:/[\w.-]+)*|python3? -m unittest (?:\w+\.)*test_\w+(?:\.\w+)*|'
                        r'(?:python3? -m )?pytest (?:\./)?[\w.-]+(?:/[\w.-]+)*\.py|'
                        r'node --test (?:\./)?[\w.-]+(?:/[\w.-]+)*\.[cm]?js)', command):
            purpose = 'check' if words[1] == 'vet' else 'test'
            return Scope('medium', purpose, '单步局部测试', definition, wrapped=tuple(words))
    purpose = 'command'
    if re.search(r'\b(?:assemble\w*|bundle\w*|package\w*|publish\w*)\b', body, re.I):
        purpose = 'package'
    elif re.search(r'\b(?:build|compile\w*)\b', body):
        purpose = 'build'
    elif re.search(r'\b(?:go test|pytest|unittest|node --test)\b', body):
        purpose = 'test'
    return Scope('heavy', purpose, '范围未知', definition)


def _mounted_script(name, directory):
    # 仅映射默认的 /mnt/<盘符>/；绝不访问 Linux 共享路径、解释变量或跟随链接。
    match = re.fullmatch(r'/mnt/([a-zA-Z])/(.+)', name)
    if match:
        directory, name = Path(match[1] + ':/'), match[2]
    if (not directory or not re.fullmatch(r'[\w./+ -]+', name) or name.startswith('/')
            or '..' in name.split('/')):
        raise ValueError('WSL 脚本路径无法在本机核实')
    return directory / name


def _shell_path(value, cwd, variables):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    variable = re.fullmatch(r'\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))((?:/.*)?)', value)
    if variable:
        base = variables.get(variable[1] or variable[2])
        if base is None:
            raise ValueError('WSL 路径变量无法核实')
        suffix = variable[3]
        return base if not suffix else _mounted_script(suffix[1:], base)
    return _mounted_script(value, cwd)


def wsl_scope(args, base, directory):
    unknown = Scope('heavy', 'command', '范围未知', base.definition)
    while len(args) >= 2 and args[0] in ('-d', '--distribution', '-u', '--user', '--cd'):
        if args[0] == '--cd':
            directory = None
            if args[1].startswith('/mnt/'):
                try:
                    directory = _mounted_script(args[1], None)
                except ValueError:
                    pass
        args = args[2:]
    if args and args[0] in ('-e', '--exec', '--'):
        args = args[1:]
    if not args:
        return unknown
    stamps = []
    shell = args[0].rsplit('/', 1)[-1] in ('bash', 'sh')
    if shell and len(args) > 2 and args[1] in ('-c', '-lc'):
        content = args[2]
    elif (shell and len(args) > 1 and args[1].endswith('.sh')) or args[0].endswith('.sh'):
        try:
            script = args[1] if shell else args[0]
            content, stamp = _read_script(str(_shell_path(script, directory, {})))
        except (OSError, ValueError, RuntimeError):
            return unknown
        stamps.append(stamp)
    elif not shell:
        tool = args[0].rsplit('/', 1)[-1]
        option = args[1] if len(args) > 1 else ''
        content = tool + ' ' + option if re.fullmatch(r'[\w-]+', tool) and re.fullmatch(r'[\w-]*', option) else ''
    else:
        return unknown
    # 最多追两层、额外读四个脚本，覆盖批处理转交给 shell 后再调用编译脚本的情况。
    if len(content) > 131072:
        return unknown
    bodies = [(content, directory, 0, {})]
    attempts = 0
    for body, cwd, depth, variables in bodies:
        if depth >= 2:
            continue
        for line in body.splitlines():
            stripped = line.strip()
            assignment = re.fullmatch(
                r'(?:export\s+)?([A-Za-z_]\w*)=(?:"([^"]*)"|\'([^\']*)\'|(\S+))', stripped)
            if assignment:
                value = next(group for group in assignment.groups()[1:] if group is not None)
                try:
                    variables[assignment[1]] = _shell_path(value, cwd, variables)
                except (OSError, ValueError, RuntimeError):
                    variables.pop(assignment[1], None)
            fields = line.split()
            if fields[:1] == ['exec']:
                fields = fields[1:]
            try:
                if fields[:1] == ['cd']:
                    if len(fields) == 2:
                        cwd = _shell_path(fields[1], cwd, variables)
                    else:
                        cwd = None
                elif (attempts < 4 and len(fields) > 1 and fields[0] in ('bash', 'sh')
                      and fields[1] not in ('-c', '-lc') and fields[1].endswith('.sh')):
                    attempts += 1
                    script_path = _shell_path(fields[1], cwd, variables)
                    nested, stamp = _read_script(str(script_path))
                    bodies.append((nested, cwd, depth + 1, variables.copy()))
                    stamps.append(stamp)
            except (OSError, ValueError, RuntimeError):
                if fields[0] == 'cd':
                    cwd = None
    call = None
    for body, _, _, _ in bodies:
        body = re.sub(r'(?m)^[ \t]*#.*', '', body)
        for command in re.finditer(r'(?m)(?:^|[;&|])[ \t]*(?:exec[ \t]+)?(?:/[\w./+-]+/)?([\w-]+)(?:[ \t]+([\w-]+))?', body):
            tool, option = command[1], command[2] or ''
            signal = _invocation_signal(tool, option)
            if (tool == 'cargo' and option in ('rustc', 'ndk', 'b', 'run', 'r')) or tool in ('make', 'ninja'):
                signal = ('compiler', 'build')
            if signal == ('compiler', 'build') or not call:
                call = signal
    if not call:
        return unknown
    purpose = INFER_SIGNALS.get(call, 'build')
    return Scope('heavy', purpose, '脚本用途待核实', digest([base.definition, stamps]), ('wsl', *call))


def batch_wsl(argv, base):
    args = argv
    if Path(argv[0]).stem.lower() == 'cmd':
        args = argv[1:]
        if args and args[0].lower() == '/d':
            args = args[1:]
        if len(args) < 2 or args[0].lower() != '/c':
            return base
        args = args[1:]
    if Path(args[0]).suffix.lower() not in ('.cmd', '.bat'):
        return base
    try:
        body, stamp = _read_script(args[0])
    except (OSError, ValueError, RuntimeError):
        return base
    # 批处理可能切目录，不推断相对路径。只核对前四条明确的 WSL 调用，优先为构建留预算。
    selected, stamps, attempts = None, [stamp], 0
    for line in body.splitlines():
        words = line.split()
        if not words or words[0].lower().removeprefix('@') not in ('wsl', 'wsl.exe'):
            continue
        attempts += 1
        nested = wsl_scope(words[1:], base, directory=None)
        if nested.hint:
            stamps.append(nested.definition)
            if selected is None or nested.activity == 'build':
                selected = nested
        if attempts >= 4:
            break
    return selected._replace(definition=digest(stamps)) if selected else base



_POWERSHELL_BATCH = re.compile(
    r'''(?im)(?:^|[;\n{|])[ \t]*(?:&[ \t]*|Start-Process(?:[ \t]+-FilePath)?[ \t]+)'''
    r'''(?:"([^"]+?\.(?:cmd|bat))"|'([^']+?\.(?:cmd|bat))'|([^\s;|]+?\.(?:cmd|bat)))''')


def _powershell_wsl(content, base, stamp):
    for match in _POWERSHELL_BATCH.finditer(content):
        name = next(value for value in match.groups() if value is not None)
        nested = batch_wsl([name], base)
        if nested.hint[:1] == ('wsl',):
            return Scope('heavy', nested.activity, '脚本用途待核实',
                         digest([base.definition, stamp, nested.definition]), nested.hint)
    return None

def _local_broker(argv):
    # 仅使用安装目录里的本机核验器。不得从待检查项目导入同名模块。
    adapter = Path(__file__).resolve().with_name('guard_local_broker.py')
    if not adapter.is_file() or adapter.is_symlink():
        return None
    import guard_local_broker
    if Path(guard_local_broker.__file__).resolve() == adapter:
        return guard_local_broker.inspect(argv)


def broker_scope(argv):
    # 文件名本身不证明用途。范围核实失败时仍是未知重任务，不把请求交给模型。
    unknown = Scope('heavy', 'command', '范围未知', digest(argv))
    try:
        result = _local_broker(argv)
        if not result:
            return unknown
        plugin, stage, stamp = result
        if (plugin not in ('btw', 'refine', 'subagents') or stage not in ('build', 'staged', 'active', 'rollback')
                or not isinstance(stamp, str) or not re.fullmatch('[0-9a-f]{64}', stamp)):
            return unknown
    except (ImportError, OSError, TypeError, ValueError, RuntimeError, OverflowError):
        return unknown
    return Scope('heavy', 'pi-' + stage, '已核实插件验收', digest([unknown.definition, stamp]), plugin=plugin)


def _tool_stamp(entry, tool):
    # pnpm 只允许项目内标准虚拟仓指向同名工具。硬链接例外只用于读取工具，不适用于源码或配置。
    modules = Path.cwd() / 'node_modules'
    package = modules / tool
    if modules.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError('依赖目录是链接')
    if package.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        target = Path(os.readlink(package).removeprefix('\\\\?\\'))
        parts = target.relative_to(modules / '.pnpm').parts
        if len(parts) != 3 or not parts[0].startswith(tool + '@') or parts[1:] != ('node_modules', tool):
            raise ValueError('工具链接目标不明确')
        entry = target / entry.absolute().relative_to(package)
    raw = _read_local_bytes(str(entry), shared_tool=True)
    return hashlib.sha256(raw).hexdigest()


def _ruff_config(target, configs):
    # 只读项目内预定位置；没找到时不能排除用户级配置自动改写文件。
    for folder in target.parents:
        if not folder.is_relative_to(Path.cwd()):
            break
        for filename in ('.ruff.toml', 'ruff.toml', 'pyproject.toml'):
            config = folder / filename
            if not config.is_file():
                continue
            if config not in configs:
                if len(configs) >= 8:
                    raise ValueError('配置过多')
                content, stamp = _read_script(str(config))
                data = tomllib.loads(content)
                if filename == 'pyproject.toml':
                    table = data.get('tool', {})
                    data = table.get('ruff') if isinstance(table, dict) else None
                configs[config] = data, stamp
            data, stamp = configs[config]
            if data is None:
                continue
            if (not isinstance(data, dict) or any(k in data for k in ('extend', 'cache-dir', 'output-file'))
                    or any(data.get(k, False) is not False for k in ('fix', 'fix-only', 'unsafe-fixes'))):
                raise ValueError('检查可能写入或继承其他配置')
            return (str(config), stamp)
    raise ValueError('未核实 Ruff 配置')


def _ruff_check(args, base):
    unknown = base._replace(category='heavy', activity='check', source='Ruff 目标待核实')
    flags = {'--isolated', '--no-cache', '--no-fix', '-q', '--quiet'}
    names = [arg for arg in args if arg not in flags]
    if not 1 <= len(names) <= 8 or os.getenv('RUFF_CACHE_DIR'):
        return unknown
    try:
        stamps, configs = [], {}
        here = Path.cwd()
        for name in names:
            if not re.fullmatch(r'(?![-@])[\w./\\: -]{1,512}\.pyi?', name):
                return unknown
            try:
                target = _ts_input(name, here)
                _, info = local_file(str(target))
            except FileNotFoundError:
                return unknown._replace(source='Ruff 目标不存在')
            stamps.append((info.st_ino, info.st_size, info.st_mtime_ns))
            if '--isolated' not in args:
                stamps.append(_ruff_config(target, configs))
        return Scope('medium', 'check', '指定文件检查', digest([base.definition, stamps]))
    except (OSError, ValueError, RuntimeError, OverflowError):
        return unknown


def _file_check(words, definition):
    """只认列明的文件，不执行工具、不展开目录或脚本。包脚本也走同一条规则。"""
    if not words:
        return None
    tool, *args = words
    stamp = None
    if tool == 'node' and args:
        # Node 启动器的首个参数是工具本身，不能把工具文件当测试目标。
        entry = Path(args[0])
        try:
            relative = entry.absolute().relative_to(Path.cwd()).as_posix()
        except ValueError:
            return None
        binary = {'node_modules/eslint/bin/eslint.js': 'eslint',
                  'node_modules/prettier/bin/prettier.cjs': 'prettier'}.get(relative)
        if binary:
            stamp = _tool_stamp(entry, binary)
            args.pop(0)
            tool = binary
        elif args[0] == '--experimental-vm-modules':
            args.pop(0)
    if tool == 'node' and args[:1] == ['--test']:
        args.pop(0)
        if args[:1] == ['--test-concurrency=1']:
            args.pop(0)
        activity = 'test'
    elif tool == 'prettier' and args[:1] in (['--check'], ['-c']):
        args.pop(0)
        activity = 'check'
    elif tool == 'eslint':
        activity = 'check'
    else:
        return None
    if not 1 <= len(args) <= 32 or os.getenv('NODE_OPTIONS') or os.getenv('NODE_V8_COVERAGE'):
        raise ValueError('目标或环境不明确')
    files = []
    for name in args:
        if (name.startswith(('-', '@', '!')) or not re.fullmatch(r'[\w./\\: -]{1,512}', name)
                or not re.search(r'\.(?:[mc]?[jt]sx?|vue|svelte|json|css|md)$', name, re.I)):
            raise ValueError('非单文件检查')
        path = _ts_input(name, Path.cwd())
        if not path.is_file():
            raise ValueError('未找到检查目标')
        info = path.stat()
        files.append((info.st_ino, info.st_size, info.st_mtime_ns))
    # 指定多份测试文件也可能是完整套件；可识别目标，不因此降低负载级别。
    category = 'heavy' if len(files) > (1 if activity == 'test' else 8) else 'medium'
    return Scope(category, activity, '指定文件检查' if activity == 'check' else '指定文件测试',
                 digest([definition, stamp, files]))


def _package_chain(tool, script, scripts, definition):
    # 只分解短小的字面 && 链；不调用 shell，不展开通配符，最多跟一层同管理器脚本。
    if len(script) > 1024:
        raise ValueError('脚本过长')
    steps = script.split('&&')
    if not 2 <= len(steps) <= 4:
        raise ValueError('步骤过多')
    actions, stamps = [], [definition]
    count = 0
    heavy = False
    for step in steps:
        step = step.strip(' ')
        nested = re.fullmatch(re.escape(tool) + r' +run +([\w][\w:-]*)', step)
        if nested:
            name = nested[1]
            if any(k + name in scripts for k in ('pre', 'post')):
                raise ValueError('嵌套脚本有附加步骤')
            if re.search(r'(^|:)(build|pack|package|dist|publish|release|e2e|test:all)(:|$)', name, re.I):
                heavy = True  # 嵌套入口不能比相同的直接调用更轻。
            step = scripts.get(name)
        if not isinstance(step, str) or not re.fullmatch(r'[a-zA-Z0-9_.* /-]{1,256}', step):
            raise ValueError('非字面步骤')
        words = step.split()
        if tuple(words) in BUILDS or tuple(words) in PACKS:
            action = 'build' if tuple(words) in BUILDS else 'package'
            heavy = True
        elif tuple(words) in (('tsc', '--noEmit'), ('vue-tsc', '--noEmit')):
            stamps.append(_single_config('tsconfig.json'))
            action = 'check'
        elif (nested and len(words) == 2 and words[0] == 'node'
              and re.fullmatch(r'(?!-)[\w./-]+\.[cm]?[jt]s', words[1])):
            path = _ts_input(words[1], Path.cwd())
            content, stamp = _read_script(str(path))
            call = _script_signal('node', content, [], True)
            action = INFER_SIGNALS.get(call) or SIGNALS.get(call, (None,))[0]
            if action not in ('build', 'package'):
                raise ValueError('嵌套入口用途不明')
            stamps.append(stamp)
            heavy = True
        elif re.fullmatch(r'node (?:--experimental-vm-modules )?--test (?:--test-force-exit )?[\w./-]+/\*\.test\.[cm]?[jt]s', step):
            # 通配测试只核对目录前缀，保留重任务及独跑保护。
            _ts_input(words[-1], Path.cwd(), pattern=True)
            action, heavy = 'test', True
        else:
            checked = _file_check(words, definition)
            if not checked:
                raise ValueError('有未核实步骤')
            action = checked.activity
            stamps.append(checked.definition)
            count += len(words) - 1
            heavy |= checked.category == 'heavy'
        actions.append(action)
    # 测试比只读检查更重，不能用最后一步覆盖前面的打包或构建。
    action = next(a for a in ('package', 'build', 'test', 'check') if a in actions)
    if heavy or count > 8 or actions.count('test') > 1:
        source = '多步构建与测试' if action == 'build' and 'test' in actions else '多步脚本'
        return Scope('heavy', action, source, digest(stamps), metered=True)
    return Scope('medium', action, '指定文件测试' if action == 'test' else '指定文件检查', digest(stamps))


def inspect(argv, category, activity):
    """普通命令沿用 CLI 判定；只把能独立核对的包装命令作为单项目检查。"""
    tool = Path(argv[0]).stem.lower()
    args = argv[1:]
    source = '命令范围' if activity != 'command' else '范围未知'
    if category == 'medium' and tool in ('go', 'cargo') and activity == 'command':
        source = '指定包检查'
    base = Scope(category, activity, source, digest(argv))
    runner = interpreter_args(tool, args) if tool in PYTHONS else args
    if tool == 'ruff' or (tool in PYTHONS and runner[:2] == ['-m', 'ruff']):
        command = runner if tool == 'ruff' else runner[2:]
        if category == 'service':
            raise ValueError('Ruff 不能按常驻服务放行')
        if command[:1] == ['check']:
            return _ruff_check(command[1:], base)
        return Scope('heavy', 'command', '范围未知', base.definition)
    if category != 'service' and (tool in ('eslint', 'prettier') or (tool == 'node' and args and
            (args[0] == '--experimental-vm-modules' or Path(args[0]).name.lower() in ('eslint.js', 'prettier.cjs')))):
        try:
            checked = _file_check([tool, *args], base.definition)
            if checked:
                return checked
        except (OSError, ValueError, RuntimeError):
            return Scope('heavy', 'command', '范围未知', base.definition)
        if tool != 'node':
            return Scope('heavy', 'command', '范围未知', base.definition)
    if category == 'medium' and activity == 'check' and Path(argv[0]).name.lower() in ('tsc', 'tsc.cmd', 'tsc.exe'):
        return _external_ts_check(args, base)
    if tool in ('bash', 'sh') and category == 'heavy':
        return shell_scope(args, base)
    if tool == 'wsl':
        return wsl_scope(args, base, Path.cwd())
    if category == 'heavy' and tool not in MANAGERS and (tool == 'cmd' or Path(argv[0]).suffix.lower() in ('.cmd', '.bat')):
        return batch_wsl(argv, base)
    if category == 'service' and tool not in MANAGERS:
        return base
    if tool in SCRIPTS and category == 'heavy' and activity == 'command':
        return script_hint(tool, args, base)
    if tool in PYTHONS and category != 'service':
        return script_hint(tool, args, base, media_only=True)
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
            if isinstance(script, str) and '&&' in script:
                return _package_chain(tool, script, scripts, digest([argv, stamps]))
            if not isinstance(script, str) or not re.fullmatch(r'[a-zA-Z0-9_. /-]{1,256}', script):
                raise ValueError('非单条静态调用')
            words = script.split()
            if category == 'service' and words and builtin_server(words[0], words[1:]):
                return base._replace(definition=digest([argv, stamps]))
            checked = _file_check(words, digest([argv, stamps]))
            if checked:
                return checked
            if (name in ('check', 'typecheck', 'type-check') and len(words) == 3
                    and words[0] == 'tsc' and words[1] in ('-p', '--project')):
                stamps.append(_single_config(words[2], require_no_emit=True))
                return Scope('medium', 'check', '单项目类型检查', digest([argv, stamps]))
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
        return 'unavailable'
    import guard_local_model
    if Path(guard_local_model.__file__).resolve() == adapter:
        return getattr(guard_local_model, 'advise', guard_local_model.suggest)(summary, timeout)
    return 'unavailable'


# 用途建议与可改变准入的单项目检查分开，不能由网关增添新类别。
PURPOSES = ('test', 'check', 'build', 'package', 'dev')
REVIEW_REASONS = {
    'unavailable': '未接入识别适配器', 'disabled': '识别未开启或配置未核实',
    'offline': '识别服务不可用', 'auth': '识别服务认证失败',
    'unknown': '未能确定用途', 'invalid': '回复格式无效', 'failed': '识别失败',
    'changed': '配置已变化', 'timeout': '识别超时',
}


class Review:
    """每份申请只发一次。后台线程只能提交一条线索，没有票据、队列或授权入口。"""
    def __init__(self, evidence, verify, suggest=local_advisor):
        self.evidence, self.verify, self.suggest = evidence, verify, suggest
        self.peer = self.reply = None
        self.finished = False
        tool, *call = evidence.hint
        self.candidate = intent(tool, tuple(call))
        self.reason = '等待复核条件'
        self.purpose = None

    def start(self, peer):
        if not peer or self.peer:
            return
        self.peer, self.deadline = peer, time.monotonic() + 5
        tool, checker, option = self.evidence.hint
        if not self.candidate:
            self.reply = time.monotonic(), 'invalid'
            return
        choices = PURPOSES if self.candidate == 'infer' else (self.candidate,)
        summary = dict(tool=tool, invocation=[checker, option], targets=1, candidates=[*choices, 'unknown'])
        if self.evidence.features:
            if (tool not in (*PYTHONS, 'node') or type(self.evidence.features) is not tuple
                    or any(type(key) is not str or key not in SCRIPT_FEATURES for key in self.evidence.features)):
                self.reply = time.monotonic(), 'invalid'
                return
            summary['features'] = [key for key in SCRIPT_FEATURES if key in self.evidence.features]

        def ask():
            try:
                result = self.suggest(summary, 5)
                outcome = next((k for k in choices if result == {'candidate': k}), None)
                if not outcome:
                    outcome = result if isinstance(result, str) and result in REVIEW_REASONS else 'unknown'
            except Exception:
                # 不把网关异常原文带进队列或终端。
                outcome = 'failed'
            self.reply = time.monotonic(), outcome

        try:
            threading.Thread(target=ask, daemon=True).start()
        except RuntimeError:
            self.reply = time.monotonic(), 'failed'

    def result(self):
        if not self.peer or self.finished:
            return None
        reply = self.reply
        if reply is None and time.monotonic() < self.deadline:
            return None
        self.finished = True
        outcome = reply[1] if reply and reply[0] <= self.deadline else 'timeout'
        if outcome in REVIEW_REASONS:
            self.reason = REVIEW_REASONS[outcome]
            return False
        # 始终在队列事务外重读实际目标，配置或脚本改变后拒绝旧答复。
        self.reason = '入口或范围已变化'
        try:
            if self.verify():
                self.purpose = outcome
                return True
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass
        return False
