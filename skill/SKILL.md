---
name: agent-guard
description: Windows 本机资源保护。构建、增量编译、类型检查、局部或批量测试、打包和开发服务前，判断任务类别、排队和断线恢复时使用。
---

# 本机资源保护

先查 `agent-guard status` 与已有任务。全量检查、大范围扫描、跨会话并行构建或测试仍按原规则单独确认。资源放行不代表用户授权。只排已获准、无需临时确认的本机任务；不要预排发布、删除等操作。

## 选择入口

- 读写代码、Git、查询、短小单项断言直接做。按实际目标判断范围，不因命令含 test 或 build 就认定为重任务。
- 局部测试、单项目类型检查、已核实的增量编译或范围不明的脚本，入队前用 `agent-guard classify --medium -- 程序 参数…` 预查，不执行、不入队。返回 `medium` 才用 `run --medium --`。返回 `heavy` 先核对能否按项目约定提供明确的测试类、文件或包，不能证明范围就按重任务排队。
- 完整编译、打包、全量或高负载测试用 `agent-guard run -- 程序 参数…`。构建和测试占位到命令结束。预查不代替授权；不要拆单或换壳规避分类。
- 按项目规定的目录、入口和参数，只包最外层实际工作命令。常驻开发服务先核对能否复用，再用 `agent-guard run --service -- 程序 参数…`。不要把编译标成服务。项目脚本自行派发时，在实际子命令接入，不能只包派发器。
- 内置服务最多占启动名额 15 秒。自定义监听脚本用项目相对路径，等端口或脚本就绪信号及持续低负载。用 `status` 的 `listeners` 核对是否归还。服务标为 `busy` 时，后续申请继续等候。无端口脚本的就绪方式见 [规则](../README.zh-CN.md#规则)。
- 虚拟机不要直接启动模拟器或 VBoxManage；用你已接入的受管入口申请。本仓库不提供安卓或虚拟机调度。

## 想并行时

1. 先核对本次工作本身已获准、没有未受管的冲突任务。先按上面规则申请串行资格；预计要等待时放到后台子终端运行，保留原申请。用实际项目做工作目录；从通用目录发起可用 `run --project 绝对目录 [--medium] -- …`，会切到该目录执行。
2. 从原 Agent 查 `agent-guard status`，核对等待行的 `owner`、`ref` 和子终端。仅当有 `pairWith`，核实对应运行行、双方项目和具体任务。项目不清、同仓库、共享产物、端口或测试数据冲突，一律保留串行。没有可靠交互或身份核对入口，也只串行。
3. 确实要申请第二名额，在原 Agent 执行 `agent-guard pair ask 等待ref 运行ref`，成功后立即在原对话列明两项，问一次是否同意这对并行。只有用户本次明确同意，才在原 Agent 执行 `agent-guard pair allow 等待ref 运行ref`；拒绝用 `deny`，没回答不放行。不得提前代答、脚本自动同意或复用旧答复。若搭档变化、过期、失败，核对原申请，别重新派发。`pairWith` 需要 Herdr 的 `hc` 提供终端身份；没有时不会出现，任务按原序单跑。
4. 最多一重一中或两中。负载达标才放第二项；已获准的串行工作不等并行回复，轮到时照常单跑。等待中按原申请核对状态，状态输出和面板都不能审批。

## 运行

直接传可执行文件和独立参数，不传整段 Shell。项目内脚本带明确路径，如 `.\gradlew.bat`；批处理含特殊字符被拒时改用对应的 exe 入口和参数，不拼接 shell 字符串。先检查项目脚本实际调的工具。

```text
agent-guard run -- cargo build --release
agent-guard run -- .\gradlew.bat assembleDebug
agent-guard classify --medium -- dotnet test Core.Tests.csproj --filter FullyQualifiedName~Smoke
agent-guard classify --medium -- npx tsc --noEmit
agent-guard run --medium -- go test ./internal/example
agent-guard run --medium -- .\node_modules\.bin\vitest.cmd run src/example.test.ts
```

Go、Cargo、Gradle、CMake、Ninja 直接调用按最多 4 路，Vitest、Jest 直接调用按最多 2 个 Worker；通过包管理器或其他脚本间接调用时，另核对内部并行参数，保留更小值。CPU 限制作用于新进程树，不保证限制外部守护进程和远端执行器。

## 等待、结束和异常

- 命令被 Hook 拦截时，按提示包装实际工作命令，不换壳重试。只有同一受管进程树内的嵌套命令能复用名额；中量任务里需要重构建时，改由外层申请重任务。
- 断线后先核对原终端、`agent-guard status` 和实际执行结果；`detached` 表示执行进程仍在，不能重发。虚拟机请求超时先重连并重新列出状态，不自动重试启动。
- 长任务或预计排队时放到后台子终端运行，保留原终端。按原工作目录核实状态与最终退出码。`agent-guard status` 查看任务类别、归属、等待秒数和资源；没有近期采样时 CPU 为空，不是 0%。
- 有 `aheadSeconds`、`resourceSeconds` 时分开报告等前项和等资源的时间；没有就只报总等待时间。队首的 `recovery` 和 `lastBreak` 可解释哪段恢复被打断。
- 满 5 分钟向用户说明一次等待原因，保留原位置，先做独立的轻量工作。不重复申请。队列自动复查资源，原进程继续执行；等待中持续核实范围和授权，失效立即撤销自己的等待，不依赖自动化判定授权。
- 缺少 CLI 时核对安装脚本输出的路径（默认 `%USERPROFILE%\.local\bin\agent-guard.exe`）。调度异常先查原终端和队列，报告阻塞，不改用裸命令、不强杀其他会话。成功以实际命令退出码与产物为准。
