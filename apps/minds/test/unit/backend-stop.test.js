// Unit tests for stopping the backend process tree.
//
// Run with: pnpm --dir apps/minds test:unit   (or: node --test test/unit/)
//
// The backend is `uv run` with the Python backend under it. These run a real
// stand-in for that pair: a wrapper that forwards SIGTERM to its child the way
// uv does and cannot forward SIGKILL, and a child that plays the backend.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { backendSpawnOptions, stopBackendProcessTree } = require('../../electron/backend-stop');

// The backend stand-in: counts the SIGTERMs it gets into a file, and either
// exits on the first one or keeps running, as a backend whose teardown hangs does.
const BACKEND_SOURCE = `
const fs = require('node:fs');
const [countPath, mode] = process.argv.slice(1);
let count = 0;
process.on('SIGTERM', () => {
  count += 1;
  fs.writeFileSync(countPath, String(count));
  if (mode === 'exits') process.exit(0);
});
setInterval(() => {}, 1000);
process.stdout.write('ready\\n');
`;

// The uv stand-in: runs the backend, forwards SIGTERM to it, prints its pid once
// the backend is handling SIGTERM, and exits with the backend's status once the backend exits.
const WRAPPER_SOURCE = `
const { spawn } = require('node:child_process');
const [backendSource, countPath, mode] = process.argv.slice(1);
const backend = spawn(process.execPath, ['-e', backendSource, countPath, mode], { stdio: ['ignore', 'pipe', 'inherit'] });
process.on('SIGTERM', () => backend.kill('SIGTERM'));
backend.on('exit', (code) => process.exit(code === null ? 1 : code));
backend.stdout.once('data', () => process.stdout.write(String(backend.pid) + '\\n'));
`;

function isProcessAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    if (err.code === 'ESRCH') return false;
    throw err;
  }
}

async function waitUntil(predicate, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  return predicate();
}

const TEMP_ROOT = fs.mkdtempSync(path.join(os.tmpdir(), 'backend-stop-'));
after(() => fs.rmSync(TEMP_ROOT, { recursive: true, force: true }));

async function startWrappedBackend(mode) {
  const countPath = path.join(fs.mkdtempSync(path.join(TEMP_ROOT, 'test-')), 'sigterm-count');
  const wrapper = spawn(process.execPath, ['-e', WRAPPER_SOURCE, BACKEND_SOURCE, countPath, mode], {
    stdio: ['ignore', 'pipe', 'inherit'],
    ...backendSpawnOptions(),
  });
  const backendPid = await new Promise((resolve, reject) => {
    wrapper.stdout.once('data', (data) => resolve(Number(data.toString().trim())));
    wrapper.once('error', reject);
  });
  return { wrapper, backendPid, countPath };
}

const SKIP_REASON = process.platform === 'win32' ? 'process groups are POSIX-only' : false;

test('a backend that ignores SIGTERM is killed along with the wrapper', { skip: SKIP_REASON }, async () => {
  const { wrapper, backendPid } = await startWrappedBackend('hangs');
  try {
    await stopBackendProcessTree(wrapper, { graceMs: 300, log: () => {} });

    assert.equal(wrapper.exitCode, null);
    assert.equal(wrapper.signalCode, 'SIGKILL');
    assert.equal(await waitUntil(() => !isProcessAlive(backendPid), 3000), true, 'the backend outlived the stop');
  } finally {
    if (isProcessAlive(backendPid)) process.kill(backendPid, 'SIGKILL');
  }
});

test('a backend that stops on SIGTERM gets exactly one, and the stop does not escalate', { skip: SKIP_REASON }, async () => {
  const { wrapper, backendPid, countPath } = await startWrappedBackend('exits');
  const startedAt = Date.now();

  await stopBackendProcessTree(wrapper, { graceMs: 5000, log: () => {} });

  assert.ok(Date.now() - startedAt < 5000, 'the stop waited out its grace');
  assert.equal(wrapper.exitCode, 0);
  assert.equal(isProcessAlive(backendPid), false);
  assert.equal(fs.readFileSync(countPath, 'utf8'), '1');
});

test('stopping a backend whose spawn failed resolves at once', async () => {
  const child = spawn(path.join(TEMP_ROOT, 'missing-uv'), [], {
    stdio: ['ignore', 'pipe', 'pipe'],
    ...backendSpawnOptions(),
  });
  child.on('error', () => {});
  await new Promise((resolve) => child.once('close', resolve));
  const startedAt = Date.now();

  await stopBackendProcessTree(child, { graceMs: 5000, log: () => {} });

  assert.ok(Date.now() - startedAt < 5000, 'the stop waited out its grace for a backend that never ran');
});
