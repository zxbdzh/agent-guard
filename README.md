# agent-guard · Windows 本机资源保护

让多个 Agent 在重任务开始前先协调，给桌面留出余量。完整编译、打包、批量测试和开发服务先排队，等电脑有余量再开始；负载高时暂缓新任务，不打断已经在跑的工作。

- 只管这台 Windows 电脑上的任务。不装服务、不监听端口、不改系统或用户的构建环境。
- 资源放行不等于用户授权：它只决定"现在适不适合开始"，不替你批准任何操作。
- 面板界面不在本仓库。`agent-guard status --panel` 输出 JSON，可以自建界面。

## 安装

需要 Windows 10/11 和 Python 3.11 以上（开发和测试所用版本；运行只用标准库，安装命令需要本机 pip）。

```powershell
git clone https://github.com/zxbdzh/agent-guard.git
cd agent-guard
python install_cli.py
```

`install_cli.py` 用本机 pip 自带的启动器生成 `%USERPROFILE%\.local\bin\agent-guard.exe`，不改 PATH，也不覆盖已有的同名命令。换个目录就传参：`python install_cli.py D:\tools\bin`。

生成的 exe 绑定安装时的 Python，并写死了仓库的绝对路径。换 Python 或移动仓库后要重新运行安装脚本。

## 用法

```text
agent-guard status                         看队列和资源
agent-guard status --panel                 同上，附带面板用的补充读数
agent-guard run -- 程序 参数…               重任务：完整编译、打包、批量测试
agent-guard run --medium -- 程序 参数…      中量任务：已核实的局部测试、增量编译
agent-guard run --service -- 程序 参数…     常驻开发服务：只占启动名额，最长 15 秒
agent-guard run --project 绝对目录 [--medium|--service] -- 程序 参数…
agent-guard pair ask|allow|deny 等待ref 运行ref
```

- `status` 的 `tasks` 按先后列出受管任务：`running` 表示占住名额，`queued` 表示排队，`waitSeconds` 是入场前累计等待秒数，`runSeconds` 是当前运行秒数。`owner` 是终端或进程标签，不是操作凭证。空队列不代表机器没有负载。
- `availableGiB` 是当前可用物理内存；`cpu15s`、`disk15s` 是近 15 秒的均值，没有有效采样时为空。
- 直接传可执行文件和独立参数，不传整段 Shell。项目内脚本带明确路径，如 `.\gradlew.bat`。

## 规则

| 情况 | 条件 |
| --- | --- |
| 暂缓新任务 | 近 15 秒 CPU 均值 ≥70%，或可用内存 <12 GiB，或最忙的一块物理盘近 15 秒忙碌均值 ≥95% |
| 恢复 | CPU ≤60%、内存 ≥14 GiB；若触发过磁盘保护，还要最忙盘 ≤80%。连续 30 秒才恢复 |
| 开第二个名额 | 近 15 秒 CPU ≤45%、最忙盘 ≤60%、可用内存 ≥18 GiB，连续 30 秒；只允许一重一中或两中，且必须是不同项目并得到当次同意 |

- 只保护新启动的任务，不结束已有负载。系统暂停或采样中断不计入稳定时间。
- 重任务和中量任务都占位到命令结束；只有常驻服务仅占启动窗口，最长 15 秒。
- 排在前面的重任务被另一项重任务或项目冲突挡住时，可让紧随其后的一项合格中量任务先跑一次；重任务保留原位，最多让行一次。
- 放行前会再次核对发起进程、工作目录、Git 分支和 HEAD、可执行文件；排队期间这些变了就拒绝执行，不自动重做。
- 受管进程树设置 Windows CPU 配额（40000 ÷ 逻辑处理器数，上限 100%）。编译器并行参数另按工具限制：Go、Cargo、Gradle、CMake、Ninja 最多 4 路，Vitest、Jest 最多 2 个 Worker。

这些阈值是按一台 32 核、内存较大的开发机定的。内存更小的机器请先改 [agent_guard.py](agent_guard.py) 顶部的常量。

## 接入 Agent

- **命令检查**：[preflight.cjs](preflight.cjs) 识别可见的构建、测试、开发服务和裸虚拟机启动命令，提示改走受管入口，不改写参数，也不代替用户授权。从标准输入读 `{"tool_name":"Bash","tool_input":{"command":"…"}}`，需要拦截时以退出码 2 结束并把原因写到标准错误。各客户端的 Hook 配置字段不同，按其文档把命令指向 `node <仓库>\preflight.cjs`。
- **Pi 扩展**：[agent-guard.ts](agent-guard.ts) 复制到 Pi 的扩展目录，并设置环境变量 `AGENT_GUARD_HOME` 为本仓库目录。
- **DSH 守卫**：[dsh.mjs](dsh.mjs) 从仓库根目录加载。
- **技能**：[skill/SKILL.md](skill/SKILL.md) 说明 Agent 该怎么选入口、等待和申请并行。

命令检查不是通用的 Shell 解析器：脚本内部、别名、跨端派发、动态生成的命令不保证拦截。

## 可选接入

- **Argus**：装了 [Argus](https://github.com/Ray-lea/Argus) 时，`status --panel` 的读数优先取它的只读通道；没装、通道忙或版本不符时自动改用 Windows。读数只用于展示，不参与放行判断。
- **Herdr**：跨会话配对需要 Herdr 的 `hc` 提供终端身份（环境变量 `HC_TERMINAL_ID`）。没有 Herdr 时不会出现 `pairWith`，所有任务按原序单跑。
- **agent-avd**：把 agent-avd 放在本仓库的同级目录，并设置 `AGENT_GUARD_AVD` 为设备名，`status --panel` 才会附带该模拟器的占屏和开机排队。未设置时不读取。

## 状态与数据

队列保存在仓库目录下的 `state/guard.db`，所有入口共用这一份文件。里面只有队列、负载采样和项目摘要（Git 公共目录与远端地址的哈希），不保存命令、参数、路径、账号或对话。队列库不可用时不放行；不要手工清库。

## 测试

```powershell
python -m unittest test_guard test_admission   # 调度与双名额，用临时队列和模拟负载
node test_hooks.mjs                            # 命令检查与 Pi、DSH 回调
python -B check_cli.py agent-guard.exe         # 已安装命令的端到端冒烟，需要空队列
```

## 已知边界

- 只支持 Windows。
- CPU 配额只作用于受管进程树；外部守护进程和远端执行器不保证受限。
- 面板读数和放行判断不是同一个来源：面板可能显示此刻空闲，而放行看的是排队期间的采样。
- 第二个名额依赖 Herdr 的终端身份核对，目前没有通用替代。

## 文档

- [按电脑负载开放第二个任务名额](docs/superpowers/specs/2026-12-20-adaptive-admission-design.md)
- [术语表](GLOSSARY.md)

## 许可

Copyright (C) 2026 zxbdzh

本项目按 [GNU General Public License v3.0](LICENSE) 发布，不提供任何担保。
