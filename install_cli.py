"""使用本机 pip 自带的控制台启动器；不联网、不修改 PATH、不覆盖同名命令。"""
from pathlib import Path
import sys
import tempfile

try:
    from pip._vendor.distlib.scripts import ScriptMaker
except ImportError:
    sys.exit('需要本机 Python 自带的 pip（可先运行 python -m ensurepip）')

root = Path(__file__).resolve().parent
if not (root / 'guard_cli.py').is_file():
    sys.exit('请在 agent-guard 仓库根目录运行')
target = Path(sys.argv[1]) if len(sys.argv) == 2 else Path.home() / '.local' / 'bin'
target.mkdir(parents=True, exist_ok=True)
if any((target / ('agent-guard' + ext)).exists() for ext in ('', '.exe', '.cmd', '.bat')):
    sys.exit('同名命令已存在，不覆盖')
# 生成的 exe 会内嵌这段脚本，自身位置不再是仓库；安装时写入仓库的绝对路径。
with tempfile.TemporaryDirectory() as tmp:
    (Path(tmp) / 'agent-guard').write_text(
        '#!python -I -S -B -X utf8\n'
        'import runpy\n'
        f'runpy.run_path({str(root / "guard_cli.py")!r}, run_name="__main__")\n', encoding='utf-8')
    maker = ScriptMaker(tmp, str(target))
    maker.variants = {''}
    print(maker.make('agent-guard'))
