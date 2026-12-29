<div align="center">

<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/banner-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/brand/banner-light.svg">
    <img alt="agent-guard" src="assets/brand/banner-light.svg" width="600">
  </picture>
</h1>

**Windows 本机资源保护** · 让多个 Agent 的重任务排队启动，给桌面留出余量。

[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-397A58)](LICENSE) ![Platform: Windows](https://img.shields.io/badge/Platform-Windows-0078D4) ![Python: 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)
[![GitHub stars](https://img.shields.io/github/stars/zxbdzh/agent-guard?color=397A58)](https://github.com/zxbdzh/agent-guard/stargazers)

简体中文 | [English](README.md)

[安装](#安装) · [查看等待原因](#常见问题) · [反馈与贡献](#反馈与贡献)

</div>

## 目录

- **上手** · [它解决什么问题](#它解决什么问题) · [演示](#演示) · [安装](#安装) · [快速开始](#快速开始) · [用法](#用法)
- **调度与接入** · [规则](#规则) · [接入 Agent](#接入-agent) · [可选接入](#可选接入) · [状态与数据](#状态与数据)
- **查阅** · [测试](#测试) · [已知边界](#已知边界) · [文档](#文档) · [许可](#许可)

## 它解决什么问题

一个 Agent 正在完整编译，另一个又要打包、跑批量测试或启动开发服务。这些任务同时启动，可能让桌面也跟着卡顿。agent-guard 让它们共用一条本机队列，等电脑有余量再开始。**负载高时只暂缓新任务，不打断已经在跑的工作。**

```mermaid
flowchart TD
    A[命令] --> B[排队] --> C[采样负载]
    C -->|满足条件| D[放行] --> E[运行] --> F[释放名额]
    C -->|暂不满足| G[暂缓] --> C
```

只管这台 Windows 电脑上接入队列的任务。不装服务、不监听端口、不改系统或用户的构建环境。

**资源放行不等于用户授权**：它只决定“现在适不适合开始”，不替你批准任何操作。

## 演示

<img src="assets/brand/agent-guard-enter-18s.gif" alt="三个 AI 抢一颗按不下去的回车键，任务排队过闸后同一颗键落下" width="480">

18 秒：三个 AI 同时要开工，同一颗回车键怎么都按不下去。任务通过 `agent-guard run --` 接入后依次过闸，这颗键终于落下。[带声音的 1080P 版在 B 站](https://www.bilibili.com/video/BV1dDUyzdELb/)。

## 安装

需要 **Windows 10/11** 和 **Python 3.11 以上**（开发和测试所用版本）。运行只用标准库，安装命令需要本机 pip。

```powershell
git clone https://github.com/zxbdzh/agent-guard.git
cd agent-guard
python install_cli.py
```

- **默认位置**：[install_cli.py](install_cli.py) 用本机 pip 自带的启动器生成 `%USERPROFILE%\.local\bin\agent-guard.exe`，不改 `PATH`，也不覆盖已有的同名命令。
- **指定目录**：改用 `python install_cli.py D:\tools\bin`。
- **换 Python 或移动仓库**：生成的 exe 绑定安装时的 Python，并写入仓库的绝对路径。变更后要重新运行安装脚本。

## 快速开始

**先核对阈值。** 这些阈值是按一台 32 核、内存较大的开发机定的。内存更小的机器请先改 [agent_guard.py](agent_guard.py) 顶部的常量。具体数值见[规则](#规则)。

**1. 查看队列和资源。** 在 PowerShell 中用安装脚本输出的路径调用。默认位置如下：

```powershell
$guard = "$env:USERPROFILE\.local\bin\agent-guard.exe"
& $guard status
```

**2. 把已获准的命令交给队列。** 例如，在使用 Cargo 的 Rust 项目目录中，执行一次发布模式构建：

```powershell
& $guard run -- cargo build --release
```

排队期间会自动复查负载。保留原申请，不要重复提交。可在另一个终端查看[状态与数据](#状态与数据)。

## 用法

下表假设安装目录已在 `PATH` 中。否则，在 PowerShell 中把 `agent-guard` 换成上面的 `& $guard`。

| 目的 | 命令 | 说明 |
| --- | --- | --- |
| 查状态 | `agent-guard status` | 查看队列和资源，输出 JSON |
| 取面板数据 | `agent-guard status --panel` | 附带面板用的补充读数，不提供配对引用 |
| 预查类别 | `agent-guard classify [--medium\|--service] -- 程序 参数…` | 只返回 `category` 和 `activity`，不执行、不入队 |
| 重任务 | `agent-guard run -- 程序 参数…` | 完整编译、打包、批量测试 |
| 中量任务 | `agent-guard run --medium -- 程序 参数…` | 已核实的局部测试、增量编译 |
| 常驻开发服务 | `agent-guard run --service -- 程序 参数…` | 内置服务最多占位 15 秒，自定义监听脚本等就绪并稳定后归还 |
| 指定项目 | `agent-guard run --project 绝对目录 [--medium\|--service] -- 程序 参数…` | 切到实际项目目录执行 |
| 申请或答复并行 | `agent-guard pair ask\|allow\|deny 等待ref 运行ref…` | 仅限本次指定的整组任务，见[接入 Agent](#接入-agent) |

直接传可执行文件和独立参数，不传整段 Shell。项目内脚本带明确路径，如 `.\gradlew.bat`。

例如 `agent-guard classify --medium -- npx tsc --noEmit` 返回 `medium` / `check`。指定单个项目并带正向筛选条件的 .NET 测试、指定类的 Gradle 单元测试也可以按中量识别。整个解决方案的测试、项目引用构建（`tsc -b`）和范围不明的脚本，即使传 `--medium` 仍算重任务。预查不占名额，也不代表获准并行。

`npm run check` 这类命令要核对 `package.json` 及实际配置。只有单条、单项目的类型检查才按中量处理；有前后置脚本、跨项目引用或串联命令时不降级。非 Git 目录还要能核实独立项目清单，不能只凭目录名认定项目不同。

在仓库外用 `pytest` 或 `python -m pytest` 直接测试一个本机 `.py` 文件时，可按目标文件的 Git 仓库判断项目冲突。只接受绝对路径；链接、多目标、额外参数或启动目录配置不明确时不据此认定项目。

## 规则

| 情况 | 条件 |
| --- | --- |
| 普通任务首项 | 至少 8 GiB 可用内存。已有 5 条有效内存观测时，扣除历史峰值后仍需 8 GiB。样本不足的 WSL 构建另有启动预算。低于 8 GiB 暂停所有新任务并触发恢复保护。 |
| 服务和虚拟机启动 | 仍需 ≥14 GiB，低于 12 GiB 触发恢复保护。与普通任务分别计时。 |
| 负载保护 | 近 15 秒 CPU 均值 ≥70%，或最忙的一块物理盘近 15 秒忙碌均值 ≥95% 时进入恢复保护。 |
| 恢复 | CPU ≤60%、内存达到该类任务的启动线；若触发过磁盘保护，还要最忙盘 ≤80%。连续 30 秒才恢复。 |
| 首项备用恢复 | 无任务运行且队首已等满 5 分钟时，最近 40 秒内 CPU ≤60% 累计满 30 秒，且最后 10 秒连续达标也可放行。全程要求 CPU <70%、内存达到该类任务的启动线、最忙盘 ≤80%、采样完整。此规则不开放第二个名额。 |
| 开第二个名额 | 近 15 秒 CPU ≤45%、最忙盘 ≤60%、可用内存一般 ≥18 GiB（双轻量测试或检查 ≥14 GiB），连续 30 秒；只允许一重一中或两中，且必须是不同项目并得到当次同意 |
| 开第 3、4 个名额 | 可用内存分别 ≥18、20 GiB；沿用第 2 项的 CPU、磁盘上限，每次放行后重新稳定 15 秒。整组最多 1 重，其余都须是历史低负载的中量测试或检查；每次新增都须整组确认 |

- **保护范围**：只保护新启动的任务，不结束已有负载。系统暂停或采样中断不计入稳定时间。
- 重任务和中量任务一般在**命令结束后归还名额**。内置服务入口（如 `python -m http.server`）最多占启动名额 15 秒。
- **单步脚本**：`bash ./check.sh` 或 `sh ./check.sh` 仅包含一条可核实的局部 Go、Python 或 Node 测试命令时按目标判定。脚本用 UTF-8、路径使用 `/`。动态参数、切换目录、多步打包和启动性能计时不会按局部测试放行。
- **等人工输入**：用 `agent-guard run -- node probe.mjs` 或 `agent-guard run -- python probe.py` 启动接入交接协议的单文件脚本。脚本从 `AGENT_GUARD_TURN` 获取本轮目录；所有工作暂停后把 `active` 原子改名为 `idle`，作业树连续平稳 15 秒才归还名额。收到回答后把 `idle` 改名为 `request`，等 `permit` 出现并成功改名为 `active` 才能继续。已归还时会重新排队、核对入口和项目。目录消失或交接失败须中止，不可自行创建许可。未接入的脚本不会仅因输出 WAIT、安静或父会话提问就释放名额。
- **自定义监听服务**用项目内的相对脚本路径启动，例如 `agent-guard run --service -- node server.mjs`。识别出监听入口的脚本按服务启动条件单独排队。确认受管进程组有稳定的 TCP 监听端口，且进程、CPU、读写和内存连续平稳 15 秒，复核入口后才归还名额。服务继续运行。负载回升时暂停启动新任务，连续平稳至少 5 秒后再按原条件放行。
- **无端口的文件监听**可在初始化完成后创建环境变量 `AGENT_GUARD_READY_FILE` 指向的文件。脚本显式使用该变量时以文件为准，同样要等负载稳定。没有就绪信号就继续占用名额。识别到构建或打包步骤的脚本仍按重任务处理。后续需要构建时单独走受管入口。
- 使用 **MyGo 开发桌面应用**时，在项目目录执行 `agent-guard run -- go tool mygo dev -background`，也可省略 `-background`。能核实 Go 工作区内本地 MyGo 工具的编译入口时，首次编译占位，监听时释放。保存或手动重启会重新排队，每轮编译都单独运行，失败后也归还名额。临时 Go 配置不会改写项目源码。Go 不支持临时覆盖、已有自定义覆盖或入口无法核实时，占位到退出。升级前启动的会话下次重启后才适用。
- **队首等内存时单跑**。服务、模拟器或虚拟机启动等待 14 GiB，或有项目归属的普通任务因预算不足等待时，队首保留原位。独自等满 30 秒、可用内存至少 8 GiB、普通任务已解除保护、CPU 均值 ≤60%、最忙盘 ≤80% 时，首个符合预算且项目和范围已核实的中量检查、测试或编译可先单跑。同项目顺序不变。单跑期间不开第二个名额，结束后再给队首留 30 秒。内存够用后优先等队首恢复。
- **历史负载较低时优先单跑一次**。没有任务运行、普通队首可启动且到队首不足 30 秒时，若 CPU ≤60%、最忙盘 ≤80%，首个中量测试或检查可以越过前面连续的已核实大任务。它必须与前项分属不同项目，符合下方低负载条件，扣除历史内存峰值后仍有 8 GiB。不能越过历史负载也低的任务、未知项、启动项、开发编译或已配对项。单跑时不开第二个名额。每个被越过的任务最多让一次，与第二名额共用次数。启动项等内存时，前一条规则中的中量任务若有足够内存样本，也要在扣除历史峰值后保留 8 GiB。
- **冲突让行**。连续的已核实中量或重任务因项目或类别与运行项冲突时，后面最早合格的独立中量任务可先跑。同项目不越序；不跨过未知、已询问、已让过、服务或虚拟机启动、开发编译任务。等答复或暂时缺资源不能作为让行理由。每个被越过的任务保留原位，和历史优先单跑共用一次让行机会，实际放行才计数。
- **启动前复核**：再次核对发起进程、工作目录、Git 分支和 HEAD、执行入口、项目归属和识别时用到的任务定义。有变化就拒绝执行，不自动重做。
- **队列占锁**：放行前遇到数据库忙或被锁定，命令行每隔 2 秒重试原申请，最多连续重试两次。已启动的命令不重放。
- **进程与工具限额**：受管进程树设置 Windows CPU 配额（40000 ÷ 逻辑处理器数，上限 100%）。直接调用 Go、Cargo、Gradle、CMake、Ninja 最多 4 路，Vitest、Jest 最多 2 个 Worker。通过脚本间接调用时，另行核对内部并行参数。

## 接入 Agent

### 命令检查

[preflight.cjs](preflight.cjs) 识别可见的构建、测试、开发服务和裸虚拟机启动命令，提示改走受管入口，不改写参数，也不代替用户授权。

各客户端的 Hook 配置字段不同，按其文档把命令指向 `node <仓库>\preflight.cjs`。脚本从标准输入读取以下格式的 JSON，需要拦截时以退出码 `2` 结束并把原因写到标准错误。

```json
{"tool_name":"Bash","tool_input":{"command":"…"}}
```

**命令检查不是通用的 Shell 解析器**：脚本内部、别名、跨端派发、动态生成的命令不保证拦截。

### 客户端与技能

| 入口 | 接入方式 |
| --- | --- |
| Pi 扩展 | 将 [agent-guard.ts](agent-guard.ts) 复制到 Pi 的扩展目录，并设置环境变量 `AGENT_GUARD_HOME` 为本仓库目录。 |
| DSH 守卫 | 从仓库根目录加载 [dsh.mjs](dsh.mjs)。 |
| Agent 技能 | [skill/SKILL.md](skill/SKILL.md) 说明 Agent 该怎么选入口、等待和申请并行。 |

### 申请并行

1. 在原 Agent 查 `agent-guard status`。等待项的 `pairWith` 指向唯一运行项；`groupWith` 按队列顺序列出多个运行项的 `ref`。核对全部项目和任务。没有引用、项目不明、同仓或共用产物、端口、测试数据时保持串行。
2. 执行 `agent-guard pair ask 等待ref 运行ref…`，按返回顺序逐个传入全部运行项引用。成功后在原对话列出整组任务，询问是否同意本次并行。
3. 明确同意才用 `pair allow`，拒绝用 `pair deny`，引用和顺序保持不变。成员变化后旧答复失效。未回复不并行，轮到时照常单跑；同意后仍要满足[负载条件](#规则)。

## 可选接入

- **[Argus](https://github.com/Ray-lea/Argus)**：`status --panel` 的读数优先取 Argus 的只读通道；没装、通道忙或版本不符时自动改用 Windows。读数只用于展示，不参与放行判断。
- **Herdr**：跨会话配对需要 Herdr 的 `hc` 提供终端身份（环境变量 `HC_TERMINAL_ID`）。没有 Herdr 时不会出现 `pairWith` 或 `groupWith`，只串行运行。
- **agent-avd**：把 agent-avd 放在本仓库的同级目录，并设置 `AGENT_GUARD_AVD` 为设备名，`status --panel` 才会附带该模拟器的占屏和开机排队。未设置时不读取。

## 状态与数据

**面板界面不在本仓库。** `agent-guard status --panel` 输出 JSON，可以自建界面。

### 如何读 `status`

| 字段 | 含义 |
| --- | --- |
| `tasks` | 按先后列出受管任务。**空队列不代表机器没有负载。** |
| `listeners` | 已归还名额的自定义服务，按 `owner` 标识。`busy` 表示暂缓新任务。没有此类服务时省略。 |
| `state` | `running` 表示占住名额，`queued` 表示排队。 |
| `projectKnown` / `scope` / `waitReason` | 项目归属是否已核实、范围判定依据、当前等待原因。 |
| `displayCategory` / `aiReason` | `unknown` 表示范围未知，仍按 `category` 保护。可查看未触发、未采纳或采用建议的原因。 |
| `usage.samples` / `trial` | 有效样本数与并行余量估算。预计不足 8 GiB 时不追加名额。 |
| `maxTasks` / `readyTasks` | 并发上限 4 / 当前可立即再开 0 或 1 项，不代表还有多少空位。 |
| `waitSeconds` / `runSeconds` | 入场前累计等待秒数 / 当前运行秒数。 |
| `aheadSeconds` / `resourceSeconds` | 等前面任务 / 到队首后等资源的秒数。旧申请可能没有这两个字段。 |
| `recovery` / `lastBreak` | 保护期间，队首可显示恢复窗口、累计达标秒数、末尾连续达标秒数及上次中断原因。 |
| `soloMedium`、`historyFirst` | `soloMedium` 表示中量任务单独运行。若因历史负载较低而优先，还会标注 `historyFirst`。旧版局部测试可能带 `lowMemoryTest`。 |
| `owner` | 终端或进程标签，**不是操作凭证**。 |
| `availableGiB` | 当前可用物理内存，单位为 GiB。 |
| `cpu15s` / `disk15s` | 近 15 秒的 CPU 均值 / 最忙物理盘的忙碌均值。没有有效采样时为空。 |

### 队列存在哪里

所有入口共用仓库目录下的 `state/guard.db`，保存队列、负载采样及项目和任务定义的摘要，不保存原始命令、参数、路径、账号或对话。

`state/guard.usage.db` 按项目和任务定义保留近 14 天内最近 20 次观测。每项至少 5 次有效内存观测后才使用其最高用量。短暂峰值可能漏采，共享内存可能重复计入。只有跨项目的两项中量测试或检查，双方各有至少 5 次有效 CPU 和内存观测、峰值均不超过 1 GiB 和 10% CPU、最长均不超过 60 秒，且当前运行项用量可读时，才用 14 GiB 并行线。其他双任务组合仍需 18 GiB，两条线分别连续计时 30 秒，均须当次同意。

**WSL 构建**使用 `agent-guard run -- wsl.exe -d Ubuntu --exec cargo build`。支持直接命令、简单的 shell 命令、挂载盘上的脚本及明确调用这些脚本的本地批处理。只读固定磁盘文件，最多继续查两层脚本。识别到的构建在样本不足时要求 18 GiB 可用内存（小内存机器按物理内存的 75% 向下取整封顶，保留 8 GiB 底线）。只用发起仓库维持排队顺序，不能确认 Linux 写入范围，始终单跑。无法解析的动态命令可能无法识别构建。

用量取 Windows 作业工作集加同一 `vmmemWSL` 实例相对启动前的正增量。计数缺失或实例切换时舍弃观测。其他发行版和缓存也会影响增量。Windows 启动器的 CPU 无法代表 Linux，故不参与低负载优先。

历史按工作目录、命令、可识别的脚本版本和 Git 版本分组。有固定操作线索的包装脚本即使无法确认项目，也能统计历史。至少 5 次有效 CPU 观测才显示 `peakCpuPct` 和 `assessment`。每秒按作业累计 CPU 时间差折算整机占比。采样峰值不超过 1 GiB 和 10% CPU，最长耗时不超过 60 秒时，判为“历史负载较低”。

- 先扣候选项的内存峰值，再扣每个运行项到历史峰值的可能增长量（最低为零）。`trial.remainingGiB` 报告预计余量，未取整值不足 8 GiB 时暂缓。第 2 项数据不全时只扣已知部分；第 3、4 项要求所有任务有有效内存峰值，且每个运行项的当前用量可读。负载升高不强停已运行的任务。
- `historyFirst` 标明本次任务因历史负载较低而优先单跑。每次判断都重新读取历史，失败、过期、过短或不完整的观测不能提供优先资格。

通用版不附带模型服务，默认不外发。配置本机适配器后，Python、Node、PowerShell 和 WSL 命令有可用操作线索时，入队即可识别用途，无需先确认所属项目。可改变并行资格的自定义检查仍在排队发生冲突时复核。每份申请最多一次，5 秒超时，串行启动不等结果。只发送预设的工具、操作和目标数量，路径、项目名和脚本原文留在本机。只有本机核实的单项目检查可改为中量任务。包装脚本即使识别出测试用途，范围未核实仍按重任务处理。模型不能批准并行。归还监听服务的名额只依据本机就绪信号和负载检查。

简单 Python 包装脚本把常量列表或元组赋给变量，再交给 `subprocess` 时，守卫只提取支持的工具和操作。若只知道脚本启动了子进程，不再请求模型猜测用途。

- 直接运行 `herdr-app check <插件目录>` 时，只有本机单个目录的 `mod.json` 是有效对象、`main.js` 可安全读取，才按中量插件加载检查处理。放行前复核文件，检查范围不代表加载一定成功。
- 支持本机安装目录内的可选 Pi 验收适配器 `guard_local_broker.py`。核实的请求显示插件和阶段，仍为重任务。没有适配器或证据不符时按未知重任务保护。
- Python 包装脚本中的 FFmpeg 调用可标注为音频或媒体处理。用途线索不能证明工作量，仍按未知重任务保护，不因此发起模型调用。

**任务识别统计**：每次已放行的命令归还名额时，按最终执行范围计一次。近 14 个本机自然日的匿名日计数在队列中保存，按本机规则核实、AI 建议经本机核实、未知三类互斥分类。综合识别率是前两类合计占全部样本的比例。只看出用途仍算未知，项目归属、能否并行和命令成败不参与判断。未放行取消、虚拟机启动和无来源旧申请不计；原有模型调用记录不补算。

**未知任务记录**按归还顺序保留最近 100 条，独立于 14 天统计。每条仅含放行时间、通过校验的项目短名（无法确认则标记未核实）、预设工具和动作、范围未核实的原因及 AI 复核状态。脚本名、原始参数、完整路径和模型回复不会写入记录。记录只保存在任务所在主机的队列库，供该主机的识别面板按需查询，普通 `status` 和 `status --panel` 不返回明细。旧计数无法还原明细。

**关联编号**：新申请在终端、队列详情和未知记录中共用 12 位随机十六进制编号 `taskId`。编号只用于查对，不是并行确认所需的 `ref`。重入重新申请名额时会生成新编号。旧记录不补造编号。

当队首等待内存、没有任务运行时，若最早有机会单跑的是待核实的自定义类型检查，它也可以触发一次识别。只传已核实的工具和选项，不传脚本名、配置名或路径。答复返回时，队首、负载和本地证据都要重新核实。排在后面的已核实任务无须等候答复。

**队列库不可用时不放行；不要手工清库。**

## 测试

```powershell
python -m unittest test_guard test_admission   # 调度与动态并发，用临时队列和模拟负载
node test_hooks.mjs                            # 命令检查与 Pi、DSH 回调
```

已安装命令的端到端冒烟测试**需要空队列**：

```powershell
python -B check_cli.py agent-guard.exe
```

## 已知边界

- **平台**：只支持 Windows。
- **CPU 配额**：只作用于受管进程树；外部守护进程和远端执行器不保证受限。
- **面板读数**：面板读数和放行判断不是同一个来源。面板可能显示此刻空闲，而放行看的是排队期间的采样。
- **追加名额**：依赖 Herdr 的终端身份核对，目前没有通用替代。

## 常见问题

<details>
<summary>面板看起来很空闲，为什么还在排队？</summary>

另开终端查 `agent-guard status`。`aheadSeconds` 是等前面任务的时间，`resourceSeconds` 是到队首后等资源的时间。瞬时空闲不代表已达到连续恢复条件。保留原请求，不要重复提交。

</details>

<details>
<summary>安装后 PowerShell 找不到命令？</summary>

安装器不修改 PATH。默认位置可直接运行 `& "$HOME\.local\bin\agent-guard.exe" status`。如果移动了仓库或更换 Python，请按[安装说明](#安装)更新入口。

</details>

<details>
<summary>它会停掉已经跑起来的构建吗？</summary>

不会。只有启动时接入的任务才归它管。队列为空时，也可能有别的程序正在占用资源。

</details>

## 反馈与贡献

[反馈问题](https://github.com/zxbdzh/agent-guard/issues/new?template=bug_report.yml) · [提出建议](https://github.com/zxbdzh/agent-guard/issues/new?template=feature_request.yml) · [贡献指南](CONTRIBUTING.md)

请摘录等待原因和时长，不要直接贴完整队列、命令行或本机路径。

## 文档

- [术语表](GLOSSARY.md)

## 许可

Copyright (C) 2026 zxbdzh

本项目按 [GNU General Public License v3.0](LICENSE) 发布，不提供任何担保。
