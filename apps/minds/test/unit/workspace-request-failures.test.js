// Unit tests for recording workspace requests the browser could not complete.
//
// Run with: pnpm --dir apps/minds test:unit   (or: node --test test/unit/)

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createWorkspaceRequestFailureRecorder, REPORT_INTERVAL_MS } = require('../../electron/workspace-request-failures');

const FORWARD_PORT = 8421;
const ICON_URL = `https://shell.agent-0123.localhost:${FORWARD_PORT}/api/themes/paper/icons/files.png?v=3`;

function recorderAt(clock) {
  const lines = [];
  const record = createWorkspaceRequestFailureRecorder({ write: (line) => lines.push(line), now: () => clock.now });
  return { lines, record };
}

function failure(url, error = 'net::ERR_EMPTY_RESPONSE') {
  return { url, method: 'GET', resourceType: 'image', error };
}

test('a workspace request the connection lost is written with its origin, path and error, but not its query', () => {
  const { lines, record } = recorderAt({ now: 0 });
  record(failure(ICON_URL), FORWARD_PORT);
  assert.deepStrictEqual(lines, [
    `[workspace-request] GET shell.agent-0123.localhost:${FORWARD_PORT}/api/themes/paper/icons/files.png (image) failed: net::ERR_EMPTY_RESPONSE`,
  ]);
});

test('cancelled requests, other origins, and failures before the forward reported its port are left out', () => {
  const { lines, record } = recorderAt({ now: 0 });
  record(failure(ICON_URL, 'net::ERR_ABORTED'), FORWARD_PORT);
  record(failure('https://accounts.example.com/redeem'), FORWARD_PORT);
  record(failure(`https://shell.agent-0123.localhost:9999/`), FORWARD_PORT);
  record(failure(ICON_URL), null);
  assert.deepStrictEqual(lines, []);
});

test('repeats of one error on one origin are written once per interval, with the count of those left out', () => {
  const clock = { now: 0 };
  const { lines, record } = recorderAt(clock);
  record(failure(ICON_URL), FORWARD_PORT);
  record(failure(ICON_URL), FORWARD_PORT);
  record(failure(ICON_URL.replace('files', 'notes')), FORWARD_PORT);
  record(failure(ICON_URL, 'net::ERR_CONNECTION_RESET'), FORWARD_PORT);
  assert.strictEqual(lines.length, 2);

  clock.now = REPORT_INTERVAL_MS;
  record(failure(ICON_URL), FORWARD_PORT);
  assert.strictEqual(lines.length, 3);
  assert.match(lines[2], /failed: net::ERR_EMPTY_RESPONSE \(2 more since the last report\)$/);
});
