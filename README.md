<div align="center">

<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/banner-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/brand/banner-light.svg">
    <img alt="agent-guard" src="assets/brand/banner-light.svg" width="600">
  </picture>
</h1>

**Local resource protection for Windows** · Queue your Agents' heavy tasks and start them when the machine has room.

[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-397A58)](LICENSE) ![Platform: Windows](https://img.shields.io/badge/Platform-Windows-0078D4) ![Python: 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)
[![GitHub stars](https://img.shields.io/github/stars/zxbdzh/agent-guard?color=397A58)](https://github.com/zxbdzh/agent-guard/stargazers)

English | [简体中文](README.zh-CN.md)

[Install](#install) · [Why am I waiting?](#faq) · [Get involved](#get-involved)

</div>

## Contents

- **Getting started** · [What it solves](#what-it-solves) · [Demo](#demo) · [Install](#install) · [Quick start](#quick-start) · [Usage](#usage)
- **Scheduling and integration** · [Rules](#rules) · [Agent integration](#agent-integration) · [Optional integrations](#optional-integrations) · [Status and data](#status-and-data)
- **Reference** · [Tests](#tests) · [Known limits](#known-limits) · [Docs](#docs) · [License](#license)

## What it solves

One Agent is running a full build while another wants to package, run a batch of tests or start a dev server. Started together, they can make the whole desktop stutter. agent-guard puts them in one local queue and starts each when the machine has room. **When load is high it only holds back new tasks; it never interrupts work that is already running.**

```mermaid
flowchart TD
    A[Command] --> B[Queue] --> C[Sample load]
    C -->|Conditions met| D[Admit] --> E[Run] --> F[Release slot]
    C -->|Not yet| G[Hold] --> C
```

It only governs tasks that join the queue on this Windows machine. It installs no service, listens on no port, and changes neither the system nor your build environment.

**Resource admission is not user authorization**: it only decides whether now is a good time to start; it does not approve any action for you.

## Demo

<img src="assets/brand/agent-guard-enter-18s.gif" alt="Three assistants crowd one Enter key; queued jobs take the gate in order and the key finally presses" width="480">

18 seconds: three assistants all want the machine at once, so one Enter key will not press. Once the jobs join through `agent-guard run --`, they take the gate in order and that same key goes down. [1080p with sound on bilibili](https://www.bilibili.com/video/BV1dDUyzdELb/).

## Install

Requires **Windows 10/11** and **Python 3.11 or newer** (the versions used for development and testing). Running it uses the standard library only; the install command needs the machine's pip.

```powershell
git clone https://github.com/zxbdzh/agent-guard.git
cd agent-guard
python install_cli.py
```

- **Default location**: [install_cli.py](install_cli.py) uses the launcher that ships with your pip to create `%USERPROFILE%\.local\bin\agent-guard.exe`. It does not change `PATH` and does not overwrite an existing command of the same name.
- **Custom directory**: use `python install_cli.py D:\tools\bin` instead.
- **Switching Python or moving the repo**: the generated exe is bound to the Python it was installed with and stores the repo's absolute path. Run the install script again after either changes.

## Quick start

**Check the thresholds first.** They were tuned on a 32-core developer machine with a lot of memory. On a machine with less memory, change the constants at the top of [agent_guard.py](agent_guard.py) first. The values are in [Rules](#rules).

**1. Look at the queue and the resources.** In PowerShell, call the path the install script printed. With the default location:

```powershell
$guard = "$env:USERPROFILE\.local\bin\agent-guard.exe"
& $guard status
```

**2. Hand an already-approved command to the queue.** For example, run a release build in a Rust project that uses Cargo:

```powershell
& $guard run -- cargo build --release
```

Load is re-checked automatically while you wait. Keep the original request; do not submit it again. You can look at [Status and data](#status-and-data) from another terminal.

## Usage

The table assumes the install directory is on `PATH`. Otherwise, replace `agent-guard` in PowerShell with `& $guard` above.

| Goal | Command | Notes |
| --- | --- | --- |
| Check status | `agent-guard status` | Shows the queue and resources as JSON |
| Get panel data | `agent-guard status --panel` | Adds supplementary readings for a panel; no pairing references |
| Preview a task | `agent-guard classify [--medium\|--service] -- program args…` | Returns `category` and `activity` without starting or queuing the command |
| Heavy task | `agent-guard run -- program args…` | Full builds, packaging, batch tests |
| Medium task | `agent-guard run --medium -- program args…` | Verified partial tests, incremental builds |
| Long-running dev server | `agent-guard run --service -- program args…` | Up to 15 seconds for built-in servers. Custom listeners wait for readiness and low load. |
| Specific project | `agent-guard run --project absolute\dir [--medium\|--service] -- program args…` | Runs in the actual project directory |
| Request or answer parallelism | `agent-guard pair ask\|allow\|deny waitingRef runningRef…` | Only for this exact group; see [Agent integration](#agent-integration) |

Pass the executable and its arguments directly, not a whole shell line. Scripts inside a project need an explicit path, such as `.\gradlew.bat`.

For example, `agent-guard classify --medium -- npx tsc --noEmit` returns `medium` / `check`. A .NET test with one project and a positive filter, or a Gradle unit test with named classes, can also qualify. A solution-wide test, a project-reference build (`tsc -b`) or an unknown script stays heavy even with `--medium`. A preview does not reserve a slot or approve parallel execution.

For `npm`, `pnpm`, `yarn` and `bun run`, the guard checks `package.json` and the actual targets. Extra lifecycle scripts, workspaces and project references prevent a downgrade. A `tsc -p tsconfig.json` check requires explicit `noEmit: true`, no incremental writes and a verified single-project config.

- A package script can contain up to four literal `&&` steps, including one level of same-manager `run` scripts. A later check cannot downgrade a build or packaging step. Wildcard tests, unsupported steps and unresolved output paths stay heavy. No shell is invoked to classify the chain.
- `ruff check` and `python -m ruff check` can qualify for a medium slot with up to eight existing Python files and a verified local configuration or `--isolated`. Missing targets, watch, fix or output options keep the job heavy. Combined Python flags such as `-IB` are parsed without rewriting the command.

- ESLint and Prettier checks must name individual files. Fix, cache and output options do not qualify. Single-step package scripts can specify up to 32 files. Checking more than eight files or testing multiple files with Node in a package script stays heavy. Standard in-project pnpm tool links do not relax source or script link checks.
- Simple direct pytest and Node test wrappers use verified test targets for project identity. Forwarding arguments, additional steps or unknown outputs prevent a downgrade. A supported isolated pytest wrapper must bind to the current project, list its test files and isolate temporary output by process. It stays heavy.
- A small set of Git checks such as `git status --short` and `git diff --check` are recognized. `git commit` always runs alone. The guard checks hook locations and configuration without running hooks; hooks or missing evidence leave the scope unknown.

Outside a repository, `pytest` or `python -m pytest` with one absolute local `.py` file and no extra arguments can use the target Git repository for conflict checks. Links, multiple targets and ambiguous launch settings do not qualify.

From a Git project directory, direct `tsc --noEmit --project <absolute path outside the repository>` (or `-p`) can use a local `tsconfig*.json` with one optional in-project base. The temporary config must specify `files` or `include`. Inputs, path mappings and type roots must stay under the working directory. The guard checks fixed glob prefixes without scanning the tree. Only a statically verifiable subset of strict JSON qualifies. Incremental writes, output settings, project references and extra flags keep the job serial. The guard rechecks both configs before launch. Parallel execution still requires consent.

## Rules

| Situation | Condition |
| --- | --- |
| Ordinary first slot | Reserve 8 GiB after subtracting the historical peak when five valid observations exist. WSL builds have a fallback budget. |
| Memory pressure | At 80% used, do not add parallel slots. At 90% only verified light checks and tests may start alone. At 95% pause all new starts. |
| Service and VM startup | Normally 14 GiB, with a hold below 12 GiB. Only verified services in known projects can adjust under stable load: after five valid startups, use the larger of 10 GiB or 8 GiB plus the startup peak. Without enough history, allow 12 GiB after two minutes. VMs keep the original threshold. |
| Load protection | Pause starts when 15-second CPU reaches 70%, the busiest physical disk averages at least 95% busy, or high page input coincides with high page output or rapid growth in compressed memory. Paging holds require 30 seconds of stable, complete readings to clear. |
| Recover | CPU ≤ 60% and memory at or above the applicable start threshold for 30 consecutive seconds. If disk protection was triggered, the busiest disk must also be ≤ 80%. |
| Alternative for the first slot | If no task is running and the queue head has waited at least 5 minutes, its last 40 seconds must include 30 seconds at CPU ≤ 60%, including the last 10 uninterrupted. Throughout: CPU < 70%, memory at or above the applicable start threshold, busiest disk ≤ 80%, no missing samples. This never opens a second slot. |
| Open a second slot | 15-second CPU ≤ 45%, busiest disk ≤ 60%, available memory ≥ 18 GiB (14 GiB for two verified light tests or checks) for 30 consecutive seconds; only one heavy plus one medium, or two medium, in different projects and with approval for this run |
| Open slots 3 and 4 | At least 18 and 20 GiB free respectively. The same CPU and disk limits must hold for a fresh 15 seconds after each start. At most one heavy task; all others must be historically light medium tests or checks. Each addition needs approval for the whole group. |

- **What is protected**: only newly started tasks; existing load is never ended. System suspend or interrupted sampling does not count toward the stability time.
- **Heavy and medium tasks** normally hold their slot until exit. Built-in servers such as `python -m http.server` hold a startup slot for up to 15 seconds.
- **Single-step scripts.** `bash ./check.sh` and `sh ./check.sh` can qualify by target for a single literal, scoped Go, Python or Node test. Use UTF-8 and forward slashes. Dynamic arguments, directory changes, multi-step packaging and startup benchmarks don't qualify.
- **Waiting for a person.** Use `agent-guard run -- node probe.mjs` or `agent-guard run -- python probe.py` with a cooperating script. In the directory provided by `AGENT_GUARD_TURN`, atomically rename `active` to `idle` once all work is paused. The slot is returned after 15 quiet seconds across the job tree. On input, rename `idle` to `request`, wait for `permit` and rename it to `active` before doing any work. A returned slot requires a new queue turn and validation of the original entry and workspace. Abort if the directory disappears or handoff fails. Never create a permit. Silence, printed prompts and a blocked parent alone cannot release a slot.
- **Custom listeners** use a project-relative path, for example `agent-guard run --service -- node server.mjs`. Recognized scripts start alone under the service limits. The managed process tree must own a stable TCP listener and stay quiet for 15 seconds across process changes, CPU, I/O and memory. The guard checks the entry point again, releases the slot and leaves the service running. A load spike blocks new starts until at least five quiet seconds have passed. All other admission rules still apply.
- **File watchers without a port** can create the file named by `AGENT_GUARD_READY_FILE` after initialization. Scripts that reference this variable use the file as their readiness signal and must also stay quiet. Without a signal the slot stays occupied. Detected build and packaging steps keep the script heavy. Queue later builds through the managed entry point.
- For **MyGo desktop development**, run `agent-guard run -- go tool mygo dev -background` (or omit `-background`). With a supported local MyGo tool in the Go workspace, the first build holds a slot. Watching between builds uses no slot. Saving or requesting a restart queues another build, even after a failed build. Each build runs alone. A temporary Go overlay leaves project sources intact. If Go lacks overlay support, an existing overlay is in use, or the build loop cannot be verified, the slot stays occupied until exit. Restart previously launched sessions to use this behavior.
- **One task while the head waits for memory.** When a startup or ordinary job with a known project lacks memory for 30 seconds alone at the front, the earliest verified medium check, test or compilation from another project that fits may run alone. Ordinary admission must be clear, CPU at most 60% and the busiest disk at most 80%. Preserve same-project order. The head keeps its place and gets another 30 seconds after each run. Stop lending the slot when the budget is met.
- **Low-memory exception.** After 30 seconds of waiting under stable load, a verified medium check or test with a known project and low-load history can instead reserve the larger of 4 GiB or 5% of physical RAM plus its peak. It runs alone with one worker. Lower budgets require complete CPU, disk and paging samples. Compression growth is optional.
- **One turn for a short task.** With no job running and an ordinary head ready for its first 30 seconds at the front, the first medium test or check with low historical load can run alone ahead of consecutive verified heavy tasks in other projects. CPU must be at most 60%, the busiest disk at most 80%, and at least 8 GiB must remain after subtracting the task’s historical peak. Another low-load task, an unknown scope or project, a startup, development build or paired request stops the search. Each skipped task yields only once across both slots. A task filling in for a waiting startup also needs 8 GiB left after its peak when sufficient memory samples exist.
- **Yield on conflict.** When consecutive verified medium or heavy jobs conflict with running jobs by project or category, the first eligible independent medium job behind them may start first. Preserve project order. Never skip an unknown job, a pending or answered request, a previous yield, a service or VM startup, or a development build. Waiting for resources or approval alone does not justify a skip. Each skipped job keeps its place and yields once across this rule and historical priority, counted only at admission.
- **Re-check before launch**: the CLI verifies the launching process, working directory, Git branch and HEAD, executable, project identity and any task definitions used for classification. If any changed while queued, the task is refused and not retried automatically.
- **Queue contention**: before admission, the CLI retries the same request on a busy or locked database up to twice in a row, 2 seconds apart. It never replays a launched command.
- **Process and tool limits.** Start with up to four workers below 70% memory use, dropping to three, two and one at 70%, 80% and 85%. After two minutes cap starts at two workers, after five at one. At ten minutes report the blocking job or memory shortfall. Waiting never overrides resource checks.
- Windows caps the new process tree at workers divided by logical processors (at most 100%). Direct Go, Cargo, Gradle, CMake and Ninja calls follow this limit. Vitest and Jest use at most two workers. Lower user limits are kept. Check scripts’ own settings separately.

## Agent integration

### Command check

[preflight.cjs](preflight.cjs) recognizes visible build, test, dev-server and bare virtual-machine start commands and suggests the managed entry instead. It does not rewrite arguments and does not stand in for user authorization.

Hook configuration fields differ between clients; point the command to `node <repo>\preflight.cjs` as their docs describe. The script reads JSON in this shape from standard input and, when it needs to block, exits with code `2` and writes the reason to standard error.

```json
{"tool_name":"Bash","tool_input":{"command":"…"}}
```

**The command check is not a general shell parser**: commands inside scripts, aliases, cross-client dispatch and dynamically generated commands are not guaranteed to be caught.

### Clients and skills

| Entry | How to integrate |
| --- | --- |
| Pi extension | Copy [agent-guard.ts](agent-guard.ts) into Pi's extension directory and set the environment variable `AGENT_GUARD_HOME` to this repo's directory. |
| DSH guard | Load [dsh.mjs](dsh.mjs) from the repo root. |
| Agent skill | [skill/SKILL.md](skill/SKILL.md) explains how an Agent should pick an entry point, wait, and ask for parallelism. |

### Requesting parallel execution

1. Check `agent-guard status` from the original Agent. The waiting row shows `pairWith` for a single running task or `groupWith` for multiple running task IDs in queue order. Check every project and task. Stay serial if any ID is missing, ownership is unclear, or any tasks share a repository, output, port or test data.
2. Run `agent-guard pair ask waitingRef runningRef…` with every running ID as a separate argument in the returned order. On success, list the whole group in the original conversation and ask the user whether to allow this overlap.
3. Use `pair allow` only with explicit consent or `pair deny` on refusal. Keep the same references and order. A membership change invalidates the answer. No reply means serial execution, not cancellation. The [load conditions](#rules) still apply.

## Optional integrations

- **[Argus](https://github.com/Ray-lea/Argus)**: `status --panel` prefers Argus's read-only channel for its readings; when Argus is not installed, the channel is busy or the version does not match, it falls back to Windows automatically. The readings are for display only and never take part in admission decisions.
- **Herdr**: cross-session pairing needs Herdr's `hc` to provide the terminal identity (environment variable `HC_TERMINAL_ID`). Without Herdr there is no `pairWith` or `groupWith`, and tasks run one at a time.
- **agent-avd**: put agent-avd in a sibling directory of this repo and set `AGENT_GUARD_AVD` to the device name; only then does `status --panel` include that emulator's screen occupancy and boot queue. Nothing is read when it is not set.

## Status and data

**The panel UI is not in this repo.** `agent-guard status --panel` prints JSON, so you can build your own.

### How to read `status`

| Field | Meaning |
| --- | --- |
| `tasks` | Managed tasks in order. **An empty queue does not mean the machine has no load.** |
| `listeners` | Custom services running without a slot, identified by `owner`. A `busy` service delays new starts. Omitted when empty. |
| `state` | `running` means holding a slot, `queued` means waiting. |
| `projectKnown` / `scope` / `waitReason` | Whether the project was identified, the basis for classification and the current reason for waiting. |
| `displayCategory` / `aiReason` | `unknown` marks unverified scope. Admission still uses `category`. The reason describes skipped reviews, failures or accepted suggestions. |
| `usage.samples` / `trial` | Valid samples and projected free memory. Less than 8 GiB blocks an additional slot. |
| `workers` / `soloBudget` | Worker cap and solo budget (`requiredGiB`, `shortGiB`) with recent samples. A zero shortfall does not clear other blockers. |
| `paging` / `pagingHeld` | Page input/output rates, optional compressed memory growth and the paging hold flag. |
| `maxTasks` / `readyTasks` | Upper bound of four / zero or one job immediately admissible, not a count of spare slots. |
| `waitSeconds` / `runSeconds` | Seconds waited before entry / seconds run so far. |
| `aheadSeconds` / `resourceSeconds` | Time waiting behind other tasks / time waiting at the front for resources. Older requests may omit these fields. |
| `recovery` / `lastBreak` | When held, the queue head can report its recovery window, total qualifying seconds, consecutive seconds at the end, and the last interruption. |
| `soloMedium`, `historyFirst` | A medium task running alone while the queue head waits for memory or because its low historical load earned priority (`historyFirst`). Older local tests may carry `lowMemoryTest`. |
| `owner` | Terminal or process label, **not a credential**. |
| `availableGiB` | Available physical memory right now, in GiB. |
| `cpu15s` / `disk15s` | 15-second average CPU / average busy time of the busiest physical disk. Empty when there is no valid sample. |

### Where the queue lives

Every entry point shares `state/guard.db` under the repo directory. It stores the queue, load samples and digests of projects and task definitions, not raw commands, arguments, paths, accounts or conversations.

`state/guard.usage.db` keeps the last 20 observations per project and task definition within 14 days. Each job needs five valid memory samples before its peak is used. Sampling can miss short peaks and count shared pages more than once. Two medium tests or checks in separate projects qualify for the 14 GiB threshold only with current job usage and at least five valid CPU and memory observations each, peaks at or below 1 GiB and 10% CPU, and durations up to 60 seconds. All other pairs require 18 GiB. The two 30-second windows are independent. Both require approval for this pair.

**WSL builds** run through `agent-guard run -- wsl.exe -d Ubuntu --exec cargo build`. The guard recognizes direct commands, simple shell commands, scripts on mounted drives and local batch files that invoke them explicitly. It reads only local fixed disks and follows up to two more script levels. Without sufficient history, recognized builds require 18 GiB available, capped at 75% of physical RAM rounded down with an 8 GiB floor. The launching repository preserves queue order. WSL jobs run alone because Linux writes cannot be verified. Dynamic commands may hide a build.

For known launching projects, direct `--exec` or `-e` calls to `go build` and `cargo build` can be throttled when it is safe to add a jobs flag. Without enough history, five minutes of waiting and stable load allow a single-worker start with the fallback budget capped at 12 GiB. This excludes shell wrappers and commands with custom parallelism flags.

Memory includes the Windows job working set plus positive growth of the same `vmmemWSL` instance since launch. Missing counters and instance changes invalidate the sample. Other distributions and file caches may affect growth. Launcher CPU excludes Linux work, so WSL jobs cannot receive low-load priority.

History separates working directories, commands, recognized script versions and Git revisions when available. A wrapper with a fixed operation signal can have history even without a verified project. After five valid CPU observations, `peakCpuPct` reports the highest sampled share of machine capacity from one-second job CPU deltas. A low `assessment` requires sampled maxima of at most 1 GiB, 10% CPU and 60 seconds.

- Subtract the candidate’s peak and each active job’s remaining growth to its peak (at least zero). `trial.remainingGiB` reports the estimate; wait if the unrounded result falls below 8 GiB. The second slot uses known costs if data is incomplete. Slots 3 and 4 require valid memory peaks for every job and current readings for all running jobs. Rising load does not stop running jobs.
- `historyFirst` marks a low-load job running alone ahead of heavy jobs. A fresh estimate is used for each decision. A failed, expired, short or incomplete observation cannot earn priority.

No model service is included and no data is sent by default. With a local adapter configured, Python, Node, PowerShell and WSL commands with supported operation hints can be reviewed on entry even without a verified project. Reviews that can affect eligibility still require a queue conflict. Each request gets at most one review with a five-second timeout. Serial execution does not wait. Reviews use fixed tool and operation names, the target count and optional fixed indicators for file reads/writes, process launches, argument access, directory changes and build entry points. Paths, script text and project names stay local. Only a locally verified single-project check can become medium. An unverified wrapper stays heavy even if the suggested purpose is testing. Only local readiness and load checks can release a listener’s slot. The model cannot approve parallel execution.

For a simple Python wrapper that assigns a constant command list or tuple and passes it to `subprocess`, the guard extracts only a supported tool and operation. It skips model review if the only clue is a generic subprocess call.

- A direct `herdr-app check <plugin-directory>` qualifies as a medium plugin check only for one local plugin with a valid JSON object in `mod.json` and a readable `main.js`. The guard rechecks both files before launch. Classification does not guarantee a successful load.
- An optional installed `guard_local_broker.py` adapter can verify a Pi plugin request and its stage. The task remains heavy. Missing or invalid evidence leaves its scope unknown.
- Local purpose hints cover Python media and archive writes, and Node validation loops calling a locally exported function over literal targets. Python media detection follows up to two levels of static imports in the same directory, with at most four module reads. Node checks one relative validation module. These hints neither execute modules nor scan directories, trigger model requests or grant parallel execution. Versioned scripts can accumulate load history keyed by the entry point and inspected dependencies. An unknown job’s peak can increase its memory budget.

**Task recognition** counts an admitted command once when its slot is released. The queue keeps anonymous daily counts for the last 14 local calendar days: scope verified by local rules, scope verified locally with model assistance, or unknown. Overall coverage is the first two counts divided by all samples. A purpose hint alone is unknown. Project identity, permission to overlap and exit status do not determine scope. Exclude cancellations before admission, VM startups and legacy requests without a source. Model call logs are not backfilled.

**Unknown tasks** retain the last 100 entries in slot release order, independently of the 14-day totals. Each entry contains admission time, a validated short project name when available, a fixed tool and action label, a scope reason and a model review status. Script names, raw arguments, full paths and model replies are excluded. Records stay in the originating machine’s queue database for on-demand access by its recognition panel. Neither `status` nor `status --panel` exposes this history. Previous totals cannot be converted into individual records.

**Task IDs** are random 12-digit hexadecimal labels shared by the terminal, queue details and unknown-task records. Use `taskId` to match records. Only the separate `ref` is accepted for parallel approval. Re-entry uses a new ID and older records remain unlabeled.

When the first task is waiting for memory and no task is running, a custom type check can also trigger a review if it is first in line for a solo run. Only known tool and option names are sent. Script names, configuration names and paths stay local. The scheduler rechecks the queue head, load and local evidence on reply. A verified task can start without waiting for the reply.

**Nothing is admitted while the queue database is unavailable; do not clear it by hand.**

## Tests

```powershell
python -m unittest test_guard test_admission   # scheduling and dynamic concurrency, with a temporary queue and simulated load
node test_hooks.mjs                            # command check and the Pi and DSH callbacks
```

The end-to-end smoke test of the installed command **needs an empty queue**:

```powershell
python -B check_cli.py agent-guard.exe
```

## Known limits

- **Platform**: Windows only.
- **CPU rate limit**: applies to managed process trees only; external daemons and remote executors are not guaranteed to be limited.
- **Panel readings**: panel readings and admission decisions come from different sources. The panel may show idle right now while admission looks at the samples taken while the task was queued.
- **Additional slots**: depend on Herdr's terminal identity check; there is no general alternative yet.

## FAQ

<details>
<summary>Why is a task still queued when the panel looks idle?</summary>

Run `agent-guard status` from a second terminal. `aheadSeconds` counts time behind other work; `resourceSeconds` counts time waiting for capacity at the front. A quiet instant need not meet the recovery window. Keep the original request.

</details>

<details>
<summary>Why can’t PowerShell find the command after installation?</summary>

The installer leaves PATH alone. Try `& "$HOME\.local\bin\agent-guard.exe" status` for the default location. If you moved the repository or changed Python, revisit [Install](#install).

</details>

<details>
<summary>Will this stop a build that is already running?</summary>

No. Wrap new tasks when starting them. A process started outside the queue does not become managed just because the queue is empty.

</details>

## Get involved

[Report a bug](https://github.com/zxbdzh/agent-guard/issues/new?template=bug_report.yml) · [Request a feature](https://github.com/zxbdzh/agent-guard/issues/new?template=feature_request.yml) · [Contributing](CONTRIBUTING.md)

Share only the wait reason and time. Omit full queue dumps, command lines and local paths.

## Docs

- [Glossary](GLOSSARY.md)

## License

Copyright (C) 2026 zxbdzh

Released under the [GNU General Public License v3.0](LICENSE), with no warranty of any kind.
