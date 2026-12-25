"use strict";

// 只识别可见的命令入口，不执行脚本文本、不写日志、不替用户批准操作。
const ordinary = "请先读 agent-guard 并核实授权。局部测试、类型检查或增量编译先用 agent-guard classify --medium -- 程序 参数 核对，按中量用 run --medium --；完整构建或未知范围用 agent-guard run --，常驻服务用 run --service --。";
const vm = "虚拟机请通过受管入口申请；不要直接启动模拟器或 VBoxManage。";
const exe = s => (s || "").split(/[\\/]/).pop().toLowerCase().replace(/\.(exe|cmd|bat|com|ps1|sh)$/, "");

function classify(words, depth) {
  while (words.length && (/^[A-Za-z_]\w*=/.test(words[0]) || /^(env|command|exec|call|time|rtk|proxy|nohup|then|do|else|try|\(|\{)$/i.test(words[0]))) words.shift();
  const bin = exe(words.shift());
  const args = words.map(v => v.toLowerCase());
  if (!bin || bin === 'agent-guard' || args.includes('--help') || args.includes('--version') ||
      (args.length === 1 && /^-[hv]$/.test(args[0]))) return;
  if (bin === 'node' && (args.includes('--check') || args.includes('-c'))) return;
  if (bin === 'wsl' && depth < 4) {
    let i = 0;
    while (['-d','--distribution','-u','--user','--cd'].includes(args[i])) i += 2;
    if (['-e','--exec','--'].includes(args[i])) i++;
    if (i < args.length && !args[i].startsWith('-')) return classify(words.slice(i), depth+1);
    return;
  }
  if (bin === "hc" && args[0] === "run") {
    const n = args.indexOf("--");
    if (n >= 0 && !args.slice(1,n).includes("--on")) return classify(words.slice(n+1), depth);
    return;
  }
  if (/^(bash|sh|zsh|cmd|pwsh|powershell)$/.test(bin)) {
    const n = args.findIndex(v => /^(-[a-z]*c|-command|\/c)$/i.test(v));
    return n >= 0 && depth < 4 ? check(words.slice(n+1).join(" "), depth+1) : undefined;
  }
  if ((bin === 'vboxmanage' && args.some(v=>v==='startvm'||v==='resume')) ||
      (bin === 'emulator' && args.some(v=>v==='-avd'||v.startsWith('@'))) ||
      (bin === 'virtualboxvm' && args.includes('--startvm'))) return vm;
  const has = pattern => args.some(v => pattern.test(v));
  if (bin === 'go' && args[0] === 'tool' && args[1] === 'mygo' && args[2] === 'dev') return ordinary;
  if (bin === 'go' && has(/^(build|test|install|generate|vet)$/)) return ordinary;
  if (bin === 'cargo' && has(/^(build|b|test|t|run|r|check|c|bench|clippy|rustc|ndk|install|doc|nextest|tauri)$/)) return ordinary;
  if (bin === 'cmake' && has(/^(--build|--install|--workflow)$/)) return ordinary;
  if (bin === 'java' && /^(?:-cp|-classpath|--class-path)$/.test(args[0]) && args[2] === 'org.gradle.launcher.gradlemain') return ordinary;
  if (/^(gradle|gradlew|mvn|mvnw)$/.test(bin) && has(/^(?!help$|tasks$|properties$|projects$|dependencies$|--|-)./)) return ordinary;
  if (/^(ninja|make|gmake|msbuild|ctest|pytest|vitest|jest|vue-tsc|tsc|webpack|vite|electron-builder|rollup|rspack|turbo|nx)$/.test(bin)) return ordinary;
  if (/^(dotnet|flutter|dart|xcodebuild|swift|docker|podman|bazel|wails|tauri|next|nuxt|ng)$/.test(bin) && has(/^(build|test|publish|pack|run|dev|watch|serve|archive|buildx)$/)) return ordinary;
  if (/^(python([23](\.\d+)?)?|py|uv|poetry|pipenv|tox)$/.test(bin) && has(/^(pytest|unittest|tox|build|pyinstaller|hatch)$/)) return ordinary;
  if (bin === 'node' && (args.includes('--test') || args.some(x=>/^(vite|vitest|jest|tsc|webpack|build|test)(\.[mc]?js)?$/.test(exe(x))))) return ordinary;
  if (/^(npm|npx|pnpm|pnpx|bun|bunx|yarn|corepack|cnpm)$/.test(bin)) {
    if (/^(list|ls|info|view|why|help|show|config|pkg|outdated|which)$/.test(args[0])) return;
    if (has(/^(build|dev|develop|test|tests|e2e|start|serve|watch|pack|package|dist|typecheck|type-check|compile|bundle|tauri|electron-builder|jest|vitest|vite|nuxt|tsc|webpack|turbo|playwright|cypress|next|vue-tsc)([:.-].*)?$/)) return ordinary;
  }
}

function check(command, depth = 0) {
  if (typeof command !== 'string' || !command.trim()) return;
  let words = [], word = '', quote = '';
  // 分段看命令头；不能因首段已有包装就放过后段，也不能误拦 echo / git 中引用的命令。
  for (let i=0; i<=command.length; i++) {
    const ch = command[i] || '\n';
    if (ch === quote) { quote=''; continue; }
    if (!quote && (ch === "'" || ch === '"')) { quote=ch; continue; }
    if (ch === '\\' && quote !== "'" && ['"',"'",'\n',' '].includes(command[i+1])) {
      if (command[++i] !== '\n') word += command[i];
      continue;
    }
    if (!quote && ch === '#' && !word) {
      const end = command.indexOf('\n',i);
      i = end < 0 ? command.length-1 : end-1;
      continue;
    }
    if (quote || !/[\s;|&]/.test(ch)) { word+=ch; continue; }
    if (word) { words.push(word); word=''; }
    if (/[;\n|&]/.test(ch) && words.length) {
      const reason = classify(words, depth);
      if (reason) return reason;
      words=[];
    }
  }
}

function guard(name, input) {
  if (/^(bash|sh|pwsh|powershell|shell|shell_command|exec_command|execute_command|run_command|run_shell_command|terminal|execute_bash|run_terminal_cmd)$/i.test(name)) {
    return check(input?.command ?? input?.cmd ?? input?.script);
  }
}
module.exports = guard;

if (require.main === module) {
  try {
    const data = JSON.parse(require('node:fs').readFileSync(0, 'utf8').replace(/^\uFEFF/, ''));
    const reason = guard(data.tool_name, data.tool_input);
    if (reason) { console.error(reason); process.exitCode = 2; }
  } catch {
    console.error('agent-guard 无法判读工具输入，请核查 Hook 配置。');
    process.exitCode = 2;
  }
}
