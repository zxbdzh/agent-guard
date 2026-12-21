import { createRequire } from "node:module";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

// 扩展会被复制到别处：设置 AGENT_GUARD_HOME 为本仓库目录后才会启用命令检查。
export default function (pi: ExtensionAPI) {
  const home = process.env.AGENT_GUARD_HOME;
  if (!home) {
    console.warn("agent-guard: 未设置 AGENT_GUARD_HOME，已跳过命令检查。");
    return;
  }
  const guard = createRequire(home + "/preflight.cjs")("./preflight.cjs");
  pi.on("tool_call", (event) => {
    const reason = guard(event.toolName, event.input);
    if (reason) return { block: true, reason };
  });
}
