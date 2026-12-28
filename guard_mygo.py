"""仅在可核实的 MyGo 桌面开发循环上，按轮次占用编译名额。"""
import json
from pathlib import Path
import subprocess
import sys

from agent_guard import Ticket


def desktop(argv):
    return (Path(argv[0]).name.lower() in ('go', 'go.exe') and argv[1:4] == ['tool', 'mygo', 'dev']
            and argv[4:] in ([], ['-background'], ['--background']))


# 只改 go tool 本次编译的视图。状态文件在本次启动的私有临时目录中，子应用看不到目录变量。
# 同一轮只有一个文件，重命名交接。即使合并了多次保存，下一轮也必须消耗新的许可。
_BEGIN = 'p, sum, err := s.buildAndLaunch(builds, t, running)'
_END = 'results <- result{p, sum, err, inputs}'
_INIT = 'func runDev(args []string) error {'
_WAIT = r"""
			dir := agentGuardDir
			if dir == "" {
				results <- result{err: errors.New("agent-guard: missing session")}
				return
			}
			file := func(name string) string { return filepath.Join(dir, name) }
			if err := os.Rename(file("idle"), file("request")); err != nil && !os.IsNotExist(err) {
				results <- result{err: err}
				return
			}
			for {
				if _, err := os.Stat(file("request")); os.IsNotExist(err) {
					if err = os.Rename(file("permit"), file("active")); err != nil {
						results <- result{err: err}
						return
					}
					break
				} else if err != nil {
					results <- result{err: err}
					return
				}
				select {
				case <-builds.Done():
					results <- result{err: builds.Err()}
					return
				case <-time.After(200 * time.Millisecond):
				}
			}
			"""
_IDLE = r"""if e := os.Rename(file("active"), file("idle")); e != nil {
				warnf("agent-guard: %v", e)
			}
			"""


def instrument(source):
    # 入口、完成通知或串行循环有变化时，不推测新版本的阶段，也不匹配控制台文本。
    markers = (_INIT, 'func (s *devSession) run(', 'building, pending, restart, changed = true',
               _BEGIN, _END, 'case r := <-results:', 'if pending {')
    if (any(source.count(x) != 1 for x in markers) or source.count('s.buildAndLaunch(') != 1
            or 'agentGuardDir' in source or not all(source.index(a) < source.index(b)
                                                   for a, b in zip(markers, markers[1:]))):
        return None
    start = 'var agentGuardDir string\n\n' + _INIT + '''
	agentGuardDir = os.Getenv("AGENT_GUARD_MYGO")
	os.Unsetenv("AGENT_GUARD_MYGO")'''
    return source.replace(_INIT, start).replace(_BEGIN, _WAIT + _BEGIN).replace(_END, _IDLE + _END)


def prepare(args, env, folder):
    def go(*flags):
        return subprocess.check_output([args[0], *flags], env=env, stderr=subprocess.DEVNULL,
                                       timeout=8, encoding='utf-8')
    try:
        if '-overlay' not in go('help', 'tool') or '-overlay' in go('env', 'GOFLAGS'):
            return False
        # Go 禁止覆盖模块缓存。只接入工作区中无歧义、直接声明的本地工具。
        tools = go('list', '-mod=readonly', '-find', '-f', '{{.ImportPath}} {{.Module.Main}} {{.Dir}}', 'tool')
        entries = [s.split(' ', 2) for s in tools.splitlines() if s.split(' ', 1)[0].endswith('/mygo')]
        if (len(entries) != 1 or len(entries[0]) != 3
                or entries[0][:2] != ['github.com/egoist/mygo/cmd/mygo', 'true']):
            return False
        original = Path(entries[0][2]) / 'dev.go'
        if not original.is_absolute() or original.is_symlink() or original.stat().st_size > 256 * 1024:
            return False
        patched = instrument(original.read_text(encoding='utf-8'))
        if not patched:
            return False
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    view, config = folder / 'dev.go', folder / 'overlay.json'
    view.write_text(patched, encoding='utf-8')
    config.write_text(json.dumps({'Replace': {str(original): str(view)}}), encoding='utf-8')
    (folder / 'permit').touch(exist_ok=False)
    env['AGENT_GUARD_MYGO'] = str(folder)
    args.insert(2, '-overlay=' + str(config))
    return True


def supervise(child, first, folder, acquire, *, quiet=None):
    # 首次构建沿用启动名额。重新编译有新申请，保留进程树原来的 CPU 配额。
    ticket = first
    try:
        while child.poll() is None:
            try:
                return child.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                pass
            request = folder / 'request'
            idle = folder / 'idle'
            if quiet and ticket.admitted:
                # 短暂停顿还没归还名额，直接交回许可；归还后只能通过新申请恢复。
                stable = quiet(idle.is_file() and not idle.is_symlink())
                if request.exists():
                    quiet(False)
                    request.rename(folder / 'permit')
                    continue
                if not stable:
                    continue
            if ticket.admitted and (idle.exists() or request.exists()):
                ticket.close()
                reason = '等待人工输入' if quiet else '本轮开发编译结束'
                print(f'[agent-guard] {reason}，已归还名额', file=sys.stderr, flush=True)
            if not ticket.admitted and request.exists():
                ticket = Ticket(first.kind, first.owner, first.path, project=first.project,
                                activity='interactive' if quiet else 'rebuild',
                                project_name=first.project_name, command=first.command)
                ticket.source = first.source
                acquire(ticket, child)
                if child.poll() is not None:
                    break
                ticket.track(child.pid, job=first.id)
                request.rename(folder / 'permit')
                if quiet:
                    quiet(False)
                message = '已重新放行交互任务' if quiet else '已放行开发重编译'
                print(f'[agent-guard] {message}', file=sys.stderr, flush=True)
        return child.wait()
    finally:
        if ticket is not first and (not ticket.admitted or child.poll() is not None or (folder / 'request').exists()):
            ticket.close()
