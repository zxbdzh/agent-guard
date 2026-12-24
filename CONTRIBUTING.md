# Contributing to agent-guard / 参与贡献

[README.md](README.md) · [README.zh-CN.md](README.zh-CN.md) · [Pull Requests](https://github.com/zxbdzh/agent-guard/pulls)

Use a branch off `main`. Explain the order of arrivals, available resources and expected admission decision. Use simulated load, not a real memory spike. Report the queue state without commands or private paths.

- Scheduler: `python -m unittest test_guard test_admission`
- Hooks: `node test_hooks.mjs`
- Installed CLI: the [smoke check](README.md#tests) requires an empty queue. Never interrupt other work to run it.

调度改动请给出任务顺序、模拟负载、预期放行结果，以及不应放行的反例。说明是否影响同意并行的流程。测试只用临时队列；真实入口检查须等队列空闲。提交时列出实际运行的检查、未覆盖项，并同步两份 README。
