import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import guard from './preflight.cjs';
import { apply } from './dsh.mjs';
import pi from './agent-guard.ts';

const block = [
  'go test ./pkg/...', 'cargo build -j20', 'cd dir && npm run build:prod',
  'go tool mygo dev -background', 'hc run --bg --name demo -- go.exe tool mygo dev',
  'java -classpath gradle-gradle-cli-main-8.11.1.jar org.gradle.launcher.GradleMain :app:testDebugUnitTest --tests example.One',
  'rtk go build ./cmd/app', 'agent-guard status; pnpm test', 'pnpm exec vitest run a.test.ts',
  'hc run --bg --name app -- npm run dev', 'cmd /c "gradlew.bat assembleDebug"',
  'pwsh -NoProfile -Command "dotnet publish"', 'bash -lc "cargo check"',
  'wsl.exe -d Linux --exec cargo rustc --lib', 'wsl -e bash -lc "cd /tmp && cargo build"',
  'wsl --cd /tmp -- go test ./pkg',
  'GOMAXPROCS=2 go test .', 'cmake --build out', 'ninja -C out',
  'python -m pytest -k case', 'npm run typecheck', 'npm run dev | tee out',
  'agent-guard run -- go build; npm run build', 'node --test a.js',
  'VBoxManage.exe startvm example', 'emulator -avd Example', 'gradlew.bat :app:test',
  'echo hi\npnpm run test:ci', '& "C:\\Program Files\\Go\\bin\\go.exe" test ./pkg',
];
const pass = [
  'git status', 'rg "pnpm run build" file', 'agent-guard status', 'go version',
  'agent-guard run -- go tool mygo dev -background', 'go tool mygo version',
  'wsl --list --running', 'wsl -d Linux --exec bash -lc "free -h"', 'wsl --status',
  'agent-guard run -- wsl -e cargo build',
  'cargo --version', 'npm ls vite', 'npm run', 'ninja --version', 'cmake -S . -B build',
  'agent-guard run -- go test .', 'hc run --bg -- agent-guard run --medium -- npm run dev',
  'agent-guard classify --medium -- dotnet test Core.csproj --filter Name=Smoke', 'agent-guard classify -- npx tsc --noEmit',
  'hc run --bg -- agent-guard run --service -- npm run dev', 'agent-guard pair ask first second',
  'git commit -m "feat: tests; npm run build"', 'echo "go test ."', 'python -c "print(1)"',
  'VBoxManage list runningvms', 'agent-avd status', '# go build ./cmd', 'go env GOROOT',
  'node --check build.js', 'go test --help', 'pnpm --version', 'cargo build --help',
];
for (const command of block) assert.ok(guard('Bash', {command}), command);
for (const command of pass) assert.equal(guard('Bash', {command}), undefined, command);
assert.equal(guard('Write', {command:'cargo build'}), undefined);
let piHandler, dshGuard, waterfall;
process.env.AGENT_GUARD_HOME ??= fileURLToPath(new URL('.', import.meta.url));
pi({on(event, cb) { assert.equal(event,'tool_call'); piHandler=cb; }});
apply({tools: {guard(cb){ dshGuard=cb; }}});
apply({tools: {}, on(event, cb){ assert.equal(event,'tools/pre-execute'); waterfall=cb; }});
for (const [command, denied] of [['pnpm run build',true],['agent-guard status',false]]) {
  const evt = {name:'pwsh', arguments:{command}};
  assert.equal(!!dshGuard(evt), denied);
  assert.equal((await waterfall(evt,()=>({kind:'allow'}))).kind, denied?'deny':'allow');
  assert.equal(!!piHandler({toolName:'bash',input:{command}})?.block, denied);
  const res = spawnSync(process.execPath,[fileURLToPath(new URL('./preflight.cjs',import.meta.url))],{
    input: JSON.stringify({tool_name:'Bash',tool_input:{command}}), encoding:'utf8', windowsHide:true,
  });
  assert.equal(res.status,denied?2:0);
  assert.equal(res.stdout,'');
  assert.equal(res.stderr.includes('agent-guard'),denied);
}
console.log(block.length, 'blocked,', pass.length, 'allowed; Pi, DSH and stdin hooks OK');
