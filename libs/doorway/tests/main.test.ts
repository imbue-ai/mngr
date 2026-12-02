import { spawn, type ChildProcess } from 'node:child_process';
import { existsSync } from 'node:fs';
import * as http from 'node:http';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { generateKey } from 'latchkey';
import { afterEach, describe, expect, it } from 'vitest';

import { audienceOf } from '../src/signed/types.js';
import type { DoorwayStatus } from '../src/status.js';
import { carryOperation, makeSigner, publicKeyOfLine } from './signedClient.js';
import {
  EXTENSION_DATA_FIXTURE_DIRECTORY,
  makeDesktopDirectories,
  makeTemporaryDirectory,
  requestOverSocket,
  sendOperation,
} from './support.js';

const PROJECT_DIRECTORY = join(dirname(fileURLToPath(import.meta.url)), '..');
const PROGRAM = join(PROJECT_DIRECTORY, 'bin', 'doorway.mjs');
const OWNER_SIDE_LINE_PATTERN = /serving its owner side on (\S+)/;
const AGENTS_LINE_PATTERN = /and agents on 127\.0\.0\.1:([0-9]+)/;
const SIGNED_LINE_PATTERN = /Serving signed requests on 127\.0\.0\.1:([0-9]+)/;
const STOPPING_LINE_PATTERN = /Stopping: received SIGTERM/;
const PASSWORD = 'desktop-password-60342';

const children: ChildProcess[] = [];

afterEach(() => {
  for (const child of children.splice(0)) {
    child.kill('SIGKILL');
  }
});

interface StartedProgram {
  readonly child: ChildProcess;
  readonly exited: Promise<number | null>;
  readonly standardError: () => string;
}

function startProgram(args: readonly string[], environment: Readonly<Record<string, string>>): StartedProgram {
  expect(existsSync(join(PROJECT_DIRECTORY, 'dist', 'main.js')), 'run `pnpm build` before these tests').toBe(true);
  const child = spawn('node', [PROGRAM, ...args], {
    env: { PATH: process.env.PATH ?? '', ...environment },
    stdio: ['ignore', 'ignore', 'pipe'],
  });
  children.push(child);
  let collected = '';
  child.stderr.on('data', (chunk: Buffer) => {
    collected += chunk.toString('utf-8');
  });
  const exited = new Promise<number | null>((resolve) => {
    child.once('exit', (code) => {
      resolve(code);
    });
  });
  return { child, exited, standardError: () => collected };
}

function desktopEnvironment(parentProcessId: number | null): Record<string, string> {
  const { latchkeyDirectory, defaultPermissionsPath } = makeDesktopDirectories();
  return {
    LATCHKEY_DIRECTORY: latchkeyDirectory,
    LATCHKEY_ENCRYPTION_KEY: generateKey(),
    LATCHKEY_GATEWAY_LISTEN_PASSWORD: PASSWORD,
    LATCHKEY_GATEWAY_LISTEN_HOST: '127.0.0.1',
    LATCHKEY_GATEWAY_LISTEN_PORT: '0',
    DOORWAY_OWNER_SOCKET_PATH: join(makeTemporaryDirectory(), 'owner.sock'),
    DOORWAY_HOSTS_DIRECTORY: join(latchkeyDirectory, 'mngr_latchkey', 'hosts'),
    LATCHKEY_PERMISSIONS_CONFIG: defaultPermissionsPath,
    DOORWAY_EXTENSION_DATA_DIRECTORY: EXTENSION_DATA_FIXTURE_DIRECTORY,
    ...(parentProcessId === null ? {} : { DOORWAY_PARENT_PID: String(parentProcessId) }),
  };
}

/** What the program wrote to its standard error that matches `pattern`, once it has. */
async function waitForStandardError(program: StartedProgram, pattern: RegExp): Promise<RegExpExecArray> {
  const deadline = Date.now() + 20_000;
  while (Date.now() < deadline) {
    const match = pattern.exec(program.standardError());
    if (match !== null) {
      return match;
    }
    if (program.child.exitCode !== null) {
      break;
    }
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  throw new Error(`The doorway never wrote ${String(pattern)}: ${program.standardError()}`);
}

async function waitForListenerPort(program: StartedProgram, linePattern: RegExp): Promise<number> {
  return Number((await waitForStandardError(program, linePattern))[1]);
}

/**
 * Send the head of a request whose body never arrives, and resolve once the
 * gateway has taken it: a request in flight for as long as the test holds it.
 */
function holdRequestInFlight(port: number): Promise<http.ClientRequest> {
  return new Promise((resolve, reject) => {
    const request = http.request({
      host: '127.0.0.1',
      port,
      method: 'POST',
      path: '/latchkey/',
      headers: {
        'X-Latchkey-Gateway-Password': PASSWORD,
        'Content-Type': 'application/json',
        'Content-Length': '64',
        Expect: '100-continue',
      },
    });
    request.once('continue', () => {
      // The doorway's exit cuts the connection, which is no failure of the test's.
      request.on('error', () => undefined);
      resolve(request);
    });
    request.once('error', reject);
    request.flushHeaders();
  });
}

describe('the doorway as a program', () => {
  it('exits with what is wrong when it is given no role', async () => {
    const program = startProgram([], {});

    expect(await program.exited).toBe(1);
    expect(program.standardError()).toContain('The doorway takes one argument, its role: one of desktop, machine.');
  });

  it('exits with the variable it lacks', async () => {
    const program = startProgram(['desktop'], {});

    expect(await program.exited).toBe(1);
    expect(program.standardError()).toContain('The environment variable LATCHKEY_DIRECTORY is required');
  });

  it('serves until it is told to stop, and then exits cleanly', async () => {
    const program = startProgram(['desktop'], desktopEnvironment(null));
    const ownerSocketPath = (await waitForStandardError(program, OWNER_SIDE_LINE_PATTERN))[1] ?? '';
    const beforeStop = await requestOverSocket(ownerSocketPath, { method: 'GET', path: '/doorway/v1/status' });

    program.child.kill('SIGTERM');

    expect(beforeStop.status).toBe(200);
    expect(await program.exited).toBe(0);
    await expect(requestOverSocket(ownerSocketPath, { method: 'GET', path: '/doorway/v1/status' })).rejects.toThrow();
  });

  it('answers its catalog from the files its build carries', async () => {
    const program = startProgram(['desktop'], { ...desktopEnvironment(null), LATCHKEY_DISABLE_COUNTING: '1' });
    const ownerSocketPath = (await waitForStandardError(program, OWNER_SIDE_LINE_PATTERN))[1] ?? '';

    const answer = await requestOverSocket(ownerSocketPath, {
      method: 'GET',
      path: '/doorway/v1/catalog',
      headers: { 'X-Doorway-Host': 'host-5c1e07' },
    });

    expect(answer.status).toBe(200);
    const catalog = JSON.parse(answer.body) as { services: { name: string; kind: string }[] };
    expect(catalog.services[0]).toMatchObject({ name: 'slack', kind: 'BUILT_IN' });
  });

  it('carries a signed operation with the packages its build imports', async () => {
    const hostId = 'host-5c1e07';
    const owner = makeSigner();
    const program = startProgram(['desktop'], {
      ...desktopEnvironment(null),
      LATCHKEY_DISABLE_COUNTING: '1',
      DOORWAY_SIGNED_LISTEN_PORT: '0',
      DOORWAY_ANSWER_KEY_PATH: join(makeTemporaryDirectory(), 'doorway_answer_key'),
    });
    const ownerSocketPath = (await waitForStandardError(program, OWNER_SIDE_LINE_PATTERN))[1] ?? '';
    const port = await waitForListenerPort(program, SIGNED_LINE_PATTERN);
    const status = (await sendOperation(ownerSocketPath, 'status')).body as DoorwayStatus;
    await sendOperation(
      ownerSocketPath,
      'machine/web-access',
      { is_open: true, owner_public_keys: [owner.publicKeyLine] },
      { 'X-Doorway-Host': hostId }
    );

    const carried = await carryOperation(
      { port, audience: audienceOf(hostId), signer: owner, answerKey: publicKeyOfLine(status.signed_listener.answer_key ?? '') },
      { method: 'GET', path: '/doorway/v1/snapshot', body: null }
    );

    expect(carried.fault).toBeNull();
    expect(carried.inner).toMatchObject({ status: 200, body: { is_store_shared: true } });
  });

  it('exits at once on a second signal, without waiting for a request in flight', async () => {
    const program = startProgram(['desktop'], desktopEnvironment(null));
    const heldRequest = await holdRequestInFlight(await waitForListenerPort(program, AGENTS_LINE_PATTERN));

    program.child.kill('SIGTERM');
    await waitForStandardError(program, STOPPING_LINE_PATTERN);
    program.child.kill('SIGTERM');

    // A stop that ran to its end exits 0, at the deadline it gives the request, and one that failed says so.
    expect(await program.exited).toBe(1);
    expect(program.standardError()).not.toContain('Failed to stop cleanly');
    heldRequest.destroy();
  });

  it('exits once the process that started it is gone', async () => {
    const parent = spawn('sleep', ['71386']);
    children.push(parent);
    const program = startProgram(['desktop'], desktopEnvironment(parent.pid ?? null));
    await waitForStandardError(program, OWNER_SIDE_LINE_PATTERN);

    parent.kill('SIGKILL');

    expect(await program.exited).toBe(0);
    expect(program.standardError()).toContain('that started this doorway is gone');
  });
});
