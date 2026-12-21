import guard from './preflight.cjs';

export const name = 'agent-guard';
export const inject = ['tools'];
export function apply(ctx) {
  const check = exec => guard(exec.name, exec.arguments);
  if (typeof ctx.tools.guard === 'function') ctx.tools.guard(check);
  else ctx.on('tools/pre-execute', async (exec, next) => {
    const reason = check(exec);
    return reason ? { kind: 'deny', reason } : next();
  });
}
