import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import * as http from 'node:http';
import * as net from 'node:net';
import { dirname, join } from 'node:path';

import { generateKey } from 'latchkey';
import { describe, expect, it, vi } from 'vitest';

import { readMachineConfiguration } from '../src/configuration.js';
import { BROWSER_STATE_TAKE_BACK_LIMIT_BYTES, OPERATION_BODY_LIMIT_BYTES } from '../src/operations/types.js';
import type { Logger } from '../src/logging.js';
import type { RunningDoorway } from '../src/running.js';
import { EnvelopeKey } from '../src/signed/envelope.js';
import { createSignedRequestListener } from '../src/signed/listener.js';
import { NonceCache } from '../src/signed/profile.js';
import { generatePrivateKeyText, parsePrivateKey, publicKeyLineOf, readPrivateKeyFile } from '../src/signed/sshKeys.js';
import {
  audienceOf,
  ENVELOPE_CONTENT_TYPE,
  KEY_CONTENT_TYPE,
  PADDING_STEP_BYTES,
  REFUSAL_CONTENT_TYPE,
  SIGNED_BODY_LIMIT_BYTES,
  SIGNED_ENVELOPE_PATH,
  SIGNED_KEY_PATH,
  SIGNED_LARGE_BODY_LIMIT_BYTES,
  SIGNED_OPERATION_PATHS,
  type InnerRequest,
  type SignedKeyAnswer,
  type SignedListenerStatus,
  type SignedRefusal,
} from '../src/signed/types.js';
import type { DoorwayStatus } from '../src/status.js';
import {
  answerHeadersOf,
  carryOperation,
  describeAnswerFault,
  exchangeSigned,
  makeSigner,
  readSignedKey,
  readSshFixture,
  sealRequest,
  signRequest,
  signRequestNow,
  type SealedRequest,
  type SignedExchange,
  type SignedRequestHeaders,
  type SignedTarget,
  type TestSigner,
} from './signedClient.js';
import {
  closeAfterTest,
  createRecordingLogger,
  GATEWAY_PASSWORD_HEADER_NAME,
  listenOnLoopback,
  MACHINE_ENVIRONMENT,
  MACHINE_GATEWAY_PASSWORD,
  makeMachineLayout,
  openUnderKey,
  pastRetryWait,
  provisionMachine,
  requestOverTcp,
  sealUnderKey,
  sendDocument,
  sendOperation,
  startMachine,
  writeMachineFile,
  writeStandInSystemctl,
  type HttpAnswer,
  type MachineLayout,
  type OperationAnswer,
} from './support.js';

const HOST_ID = 'host-0d0e5d8344bc4b019948c3c6266c573e';
const GATEWAY_PASSWORD = 'bWFjaGluZS1wYXNzd29yZC1vZi0zMi1ieXRlcy0wMDE=';
const OTHER_GATEWAY_PASSWORD = 'YW5vdGhlci1wYXNzd29yZC1vZi0zMi1ieXRlcy0wMDI=';
const CLOSED_STATUS: SignedListenerStatus = { state: 'CLOSED', reason: null, host_id: null, answer_key: null };

interface SignedMachine {
  readonly layout: MachineLayout;
  readonly doorway: RunningDoorway;
  /** The key of the workspace's owner, which is in the machine's authorized keys. */
  readonly owner: TestSigner;
  /** The 32 bytes of the public half of the key the doorway signs its answers with. */
  readonly answerKey: Buffer;
  /** Send an operation on the owner socket. */
  operate(operationPath: string, body?: unknown): Promise<OperationAnswer>;
  /** How a web client reaches the signed listener as it is bound now, as `signer` and for `audience` when they are given. */
  target(overrides?: Partial<SignedTarget>): SignedTarget;
  status(): Promise<DoorwayStatus>;
}

/** Write a key of the test's own where the doorway keeps its answer key, and answer its public half. */
function writeAnswerKey(layout: MachineLayout): Buffer {
  const text = generatePrivateKeyText();
  writeAnswerKeyFile(layout, text);
  return parsePrivateKey(text).publicKey;
}

function writeAnswerKeyFile(layout: MachineLayout, text: string): void {
  writeFileSync(layout.configuration.answerKeyPath, text, { mode: 0o600 });
}

function writeAuthorizedKeys(layout: MachineLayout, lines: readonly string[]): void {
  mkdirSync(dirname(layout.configuration.authorizedKeysPath), { recursive: true });
  writeFileSync(layout.configuration.authorizedKeysPath, `${lines.join('\n')}\n`, { mode: 0o600 });
}

interface SignedMachineOptions {
  readonly layout?: MachineLayout;
  /** Whether the machine is given an address and a password before anything else. */
  readonly isProvisioned?: boolean;
  /** Whether the workspace is given web access once the machine runs. */
  readonly isOpened?: boolean;
  readonly owner?: TestSigner;
  /** What the answer key's file holds before the doorway starts. Without it, a new machine's doorway makes the key. */
  readonly answerKeyText?: string;
  /** What the doorway logs to, for a test of what it logged. */
  readonly logger?: Logger;
}

/** A machine whose doorway runs over files of the test's own, as one a workspace with web access runs on. */
async function startSignedMachine(options: SignedMachineOptions = {}): Promise<SignedMachine> {
  const layout = options.layout ?? makeMachineLayout();
  const owner = options.owner ?? makeSigner();
  if (!existsSync(layout.configuration.authorizedKeysPath)) {
    writeAuthorizedKeys(layout, [`${owner.publicKeyLine} the owner's key`]);
  }
  if (options.answerKeyText !== undefined) {
    writeAnswerKeyFile(layout, options.answerKeyText);
  }
  const doorway = await startMachine(layout, options.logger);
  // The key of a machine whose file holds none is one no answer is held to.
  const answerKey: Buffer = readPrivateKeyFile(layout.configuration.answerKeyPath)?.publicKey ?? Buffer.alloc(32);
  const operate = (operationPath: string, body?: unknown): Promise<OperationAnswer> =>
    sendOperation(layout.configuration.ownerSocketPath, operationPath, body);
  if (options.isProvisioned ?? true) {
    await provisionMachine(layout, doorway);
  }
  if (options.isOpened ?? true) {
    const opened = await operate('machine/web-access', { is_open: true, host_id: HOST_ID });
    expect(opened.status).toBe(200);
  }
  return {
    layout,
    doorway,
    owner,
    answerKey,
    operate,
    target: (overrides = {}) => {
      const address = doorway.signedListenerAddress();
      if (address === null) {
        throw new Error('The signed listener is not bound.');
      }
      return { port: address.port, audience: audienceOf(HOST_ID), signer: owner, answerKey, ...overrides };
    },
    status: async () => (await operate('status')).body as DoorwayStatus,
  };
}

async function readSignedListenerStatus(machine: SignedMachine): Promise<SignedListenerStatus> {
  return (await machine.status()).signed_listener;
}

function refusalOf(exchange: SignedExchange): SignedRefusal {
  return JSON.parse(exchange.answer.body) as SignedRefusal;
}

/** Whether anything accepts a connection on a loopback port. */
function isPortOpen(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = net.connect({ host: '127.0.0.1', port });
    socket.once('connect', () => {
      socket.destroy();
      resolve(true);
    });
    socket.once('error', () => {
      resolve(false);
    });
  });
}

const SNAPSHOT: InnerRequest = { method: 'GET', path: '/doorway/v1/snapshot', body: null };

describe('the configuration of a machine’s doorway', () => {
  it('names the port of the signed listener, the keys that may sign and the key answers are signed with', () => {
    expect(readMachineConfiguration(MACHINE_ENVIRONMENT)).toMatchObject({
      signedListenPort: 1990,
      authorizedKeysPath: '/root/.ssh/authorized_keys',
      answerKeyPath: '/root/.latchkey/doorway_answer_key',
    });
  });

  it.each([
    ['DOORWAY_SIGNED_LISTEN_PORT', undefined, 'DOORWAY_SIGNED_LISTEN_PORT'],
    ['DOORWAY_SIGNED_LISTEN_PORT', '70000', 'must hold a port'],
    ['DOORWAY_AUTHORIZED_KEYS_PATH', undefined, 'DOORWAY_AUTHORIZED_KEYS_PATH'],
    ['DOORWAY_AUTHORIZED_KEYS_PATH', 'authorized_keys', 'absolute path'],
    ['DOORWAY_ANSWER_KEY_PATH', undefined, 'DOORWAY_ANSWER_KEY_PATH'],
    ['DOORWAY_ANSWER_KEY_PATH', 'doorway_answer_key', 'absolute path'],
  ])('is refused when %s is %j', (name, value, message) => {
    expect(() => readMachineConfiguration({ ...MACHINE_ENVIRONMENT, [name]: value })).toThrow(message);
  });
});

describe('the signed listener of a machine', () => {
  it('answers its encryption key to a request its owner signed, in an answer its answer key signed', async () => {
    const machine = await startSignedMachine();
    const before = Math.floor(Date.now() / 1000);

    const exchange = await exchangeSigned(machine.target(), 'GET', SIGNED_KEY_PATH, '');

    const key = JSON.parse(exchange.answer.body) as SignedKeyAnswer;
    expect(exchange.answer.status).toBe(200);
    expect(exchange.fault).toBeNull();
    expect(exchange.answer.headers['content-type']).toBe(KEY_CONTENT_TYPE);
    expect(exchange.answer.headers['cache-control']).toBe('no-store');
    expect(Object.keys(key).sort()).toEqual(['key_id', 'now', 'public_key', 'suite']);
    expect(key.key_id).toMatch(/^[0-9a-f]{16}$/);
    expect(Buffer.from(key.public_key, 'base64')).toHaveLength(32);
    expect(key.suite).toBe('DHKEM-X25519-HKDF-SHA256/HKDF-SHA256/AES-256-GCM');
    expect(key.now).toBeGreaterThanOrEqual(before);
    expect(key.now).toBeLessThanOrEqual(before + 60);
  });

  it('carries an operation out and answers it inside an envelope, with a status of 200 outside', async () => {
    const machine = await startSignedMachine();

    const carried = await carryOperation(machine.target(), SNAPSHOT);

    expect(carried.outerStatus).toBe(200);
    expect(carried.fault).toBeNull();
    expect(carried.contentType).toBe(ENVELOPE_CONTENT_TYPE);
    expect(carried.inner).toEqual(await machine.operate('snapshot'));
    expect(carried.paddedAnswerBytes).toBe(1024);
  });

  it('answers each read it carries as the owner socket answers it', async () => {
    const machine = await startSignedMachine();
    const key = await readSignedKey(machine.target());

    for (const operationPath of ['status', 'snapshot', 'catalog', 'requests']) {
      const carried = await carryOperation(
        machine.target(),
        { method: 'GET', path: `/doorway/v1/${operationPath}`, body: null },
        key
      );

      expect(carried.fault, operationPath).toBeNull();
      expect(carried.inner, operationPath).toEqual(await machine.operate(operationPath));
      expect(carried.inner?.status, operationPath).toBe(200);
    }
  });

  it('carries a write, which the owner socket then answers as done', async () => {
    const machine = await startSignedMachine();
    const key = await readSignedKey(machine.target());
    const send = (operationPath: string, body: Record<string, unknown>) =>
      carryOperation(machine.target(), { method: 'POST', path: `/doorway/v1/${operationPath}`, body }, key);

    const registered = await send('services/register', {
      domain: 'api.example.com',
      scheme: 'https',
      header: 'Authorization: Bearer {token}',
    });
    const routed = await send('policy/route', { service: 'slack', route: ['host-3f9c', 'self'] });
    const removed = await send('services/remove', { service: 'custom_https_api_example_com' });

    expect([registered.inner?.status, routed.inner?.status, removed.inner?.status]).toEqual([200, 200, 200]);
    expect(registered.inner?.body).toMatchObject({ service: 'custom_https_api_example_com' });
    expect((await machine.operate('snapshot')).body).toMatchObject({
      routes: [{ service: 'slack', route: ['host-3f9c', 'self'] }],
    });
    expect(routed.inner?.body).toEqual({ snapshot: expect.objectContaining({ routes: expect.any(Array) }) });
  });

  it('carries the read of the update of the machine’s doorway, answered as the owner socket answers it, and starts none', async () => {
    const layout = makeMachineLayout();
    const systemctl = writeStandInSystemctl(layout.configuration.systemctlPath);
    const machine = await startSignedMachine({ layout });
    const key = await readSignedKey(machine.target());

    const read = await carryOperation(machine.target(), { method: 'GET', path: '/doorway/v1/update', body: null }, key);

    expect(read.inner).toEqual(await machine.operate('update'));
    expect(read.inner).toEqual({
      status: 200,
      body: { installed_version: '0.0.0+vectors', activity: 'IDLE', last_run: null },
    });
    expect(systemctl.readCalls()).toEqual([]);
    expect(existsSync(layout.configuration.updateRequestDirectory)).toBe(false);
  });

  it('answers a refusal of an operation inside the envelope, as the owner socket answers it', async () => {
    const machine = await startSignedMachine();
    const key = await readSignedKey(machine.target());
    const attempts: readonly (readonly [string, InnerRequest])[] = [
      [
        'credentials/add',
        {
          method: 'POST',
          path: '/doorway/v1/credentials/add',
          body: { service: 'no-such-service', account: '', values: {} },
        },
      ],
      [
        'policy/grant',
        {
          method: 'POST',
          path: '/doorway/v1/policy/grant',
          body: { scope: 'no-such-scope', account: '', permissions: ['any'] },
        },
      ],
      [
        'requests/resolve',
        { method: 'POST', path: '/doorway/v1/requests/resolve', body: { request_id: 'none', verdict: 'DENIED' } },
      ],
      ['services/remove', { method: 'POST', path: '/doorway/v1/services/remove', body: { service: 'slack', more: 1 } }],
    ];

    for (const [operationPath, inner] of attempts) {
      const carried = await carryOperation(machine.target(), inner, key);
      const overSocket = await machine.operate(operationPath, inner.body);

      expect(carried.outerStatus, operationPath).toBe(200);
      expect(carried.fault, operationPath).toBeNull();
      expect(overSocket.status, operationPath).toBeGreaterThanOrEqual(400);
      expect(carried.inner, operationPath).toEqual(overSocket);
    }
  });

  it('refuses an inner request as the owner socket refuses one sent the same way', async () => {
    const machine = await startSignedMachine();
    const key = await readSignedKey(machine.target());
    const socketPath = machine.layout.configuration.ownerSocketPath;
    const tooLarge = { service: 'slack', account: 'a'.repeat(OPERATION_BODY_LIMIT_BYTES) };

    const wrongMethod = await carryOperation(
      machine.target(),
      { method: 'POST', path: '/doorway/v1/snapshot', body: {} },
      key
    );
    const statusByPost = await carryOperation(
      machine.target(),
      { method: 'POST', path: '/doorway/v1/status', body: {} },
      key
    );
    const noBody = await carryOperation(
      machine.target(),
      { method: 'POST', path: '/doorway/v1/credentials/clear', body: null },
      key
    );
    const largeBody = await carryOperation(
      machine.target(),
      { method: 'POST', path: '/doorway/v1/credentials/clear', body: tooLarge },
      key
    );

    expect(wrongMethod.inner).toEqual(await sendOperation(socketPath, 'snapshot', {}));
    expect(statusByPost.inner).toEqual(await sendOperation(socketPath, 'status', {}));
    expect(statusByPost.inner?.status).toBe(405);
    expect(noBody.inner).toEqual(await sendOperation(socketPath, 'credentials/clear', null));
    expect(noBody.inner?.status).toBe(400);
    expect(largeBody.inner).toEqual(await sendOperation(socketPath, 'credentials/clear', tooLarge));
    expect(largeBody.inner).toMatchObject({ status: 400, body: { code: 'BAD_REQUEST' } });
  });

  it('pads an answer to the size that holds it', async () => {
    const machine = await startSignedMachine();

    const catalog = await carryOperation(machine.target(), { method: 'GET', path: '/doorway/v1/catalog', body: null });

    // A catalog is above 64 KiB, where the size that holds an answer is the next multiple of 64 KiB.
    const answerBytes = Buffer.byteLength(JSON.stringify(catalog.inner), 'utf-8') + 4;
    expect(answerBytes).toBeGreaterThan(PADDING_STEP_BYTES);
    expect(catalog.paddedAnswerBytes).toBeGreaterThanOrEqual(answerBytes);
    expect(catalog.paddedAnswerBytes! - PADDING_STEP_BYTES).toBeLessThan(answerBytes);
    expect(catalog.paddedAnswerBytes! % PADDING_STEP_BYTES).toBe(0);
  });

  it('takes a browser state of the size a machine takes back, and hands it out again in an answer of its own size', async () => {
    const machine = await startSignedMachine();
    const key = generateKey();
    const state = {
      cookies: [],
      origins: [{ origin: 'https://app.example.com', localStorage: [{ name: 'kept', value: 's'.repeat(3_100_000) }] }],
    };
    const sealedState = sealUnderKey(key, JSON.stringify(state));

    const taken = await carryOperation(machine.target(), {
      method: 'POST',
      path: '/doorway/v1/browser-state/import',
      body: { key, browser_state: sealedState },
    });
    const handedOut = await carryOperation(machine.target(), {
      method: 'POST',
      path: '/doorway/v1/browser-state/export',
      body: { key },
    });

    expect(Buffer.from(sealedState, 'base64').length).toBeGreaterThan(BROWSER_STATE_TAKE_BACK_LIMIT_BYTES - 100_000);
    expect(Buffer.from(sealedState, 'base64').length).toBeLessThanOrEqual(BROWSER_STATE_TAKE_BACK_LIMIT_BYTES);
    expect(taken.fault).toBeNull();
    expect(taken.inner).toMatchObject({ status: 200, body: { choice: 'KEEP' } });
    // The state is over the size a sign-in is given, so what its one origin stored is left behind.
    const answer = handedOut.inner?.body as { browser_state: string; is_trimmed: boolean };
    expect(handedOut.fault).toBeNull();
    expect(answer.is_trimmed).toBe(true);
    expect(JSON.parse(openUnderKey(key, answer.browser_state))).toEqual({ cookies: [], origins: [] });
  });

  it('hands a browser state out in an answer padded to the next multiple of 64 KiB', async () => {
    const machine = await startSignedMachine();
    const key = generateKey();
    const state = {
      cookies: [],
      origins: [{ origin: 'https://app.example.com', localStorage: [{ name: 'kept', value: 's'.repeat(300_000) }] }],
    };
    const taken = await machine.operate('browser-state/import', {
      key,
      browser_state: sealUnderKey(key, JSON.stringify(state)),
    });

    const handedOut = await carryOperation(machine.target(), {
      method: 'POST',
      path: '/doorway/v1/browser-state/export',
      body: { key },
    });

    const answer = handedOut.inner?.body as { browser_state: string; is_trimmed: boolean };
    const answerBytes = Buffer.byteLength(JSON.stringify(handedOut.inner), 'utf-8') + 4;
    expect(taken.status).toBe(200);
    expect(answer.is_trimmed).toBe(false);
    expect(JSON.parse(openUnderKey(key, answer.browser_state))).toEqual(state);
    expect(handedOut.paddedAnswerBytes).toBe(Math.ceil(answerBytes / PADDING_STEP_BYTES) * PADDING_STEP_BYTES);
    expect(Number.isInteger(Math.log2(handedOut.paddedAnswerBytes!))).toBe(false);
  });

  it.each(SIGNED_OPERATION_PATHS)('carries %s', async (path) => {
    const machine = await startSignedMachine();
    const isRead = ['status', 'snapshot', 'catalog', 'requests', 'update'].some(
      (name) => path === `/doorway/v1/${name}`
    );

    const carried = await carryOperation(
      machine.target(),
      isRead ? { method: 'GET', path, body: null } : { method: 'POST', path, body: {} }
    );

    // An empty body is refused by the operation itself, which is what tells an operation that is carried from
    // a path the listener serves nothing at.
    expect(carried.outerStatus).toBe(200);
    expect(carried.inner?.status).toBe(isRead ? 200 : 400);
    if (!isRead) {
      expect(carried.inner?.body).toMatchObject({ code: 'BAD_REQUEST' });
    }
  });

  it.each([
    ['a document', 'POST', '/doorway/v1/legacy/read-state'],
    ['the document that changes a machine', 'POST', '/doorway/v1/legacy/apply-state'],
    ['the document that announces a desktop', 'POST', '/doorway/v1/legacy/announce-device'],
    ['the document that lists requests', 'POST', '/doorway/v1/legacy/list-requests'],
    ['the document that forgets a request', 'POST', '/doorway/v1/legacy/forget-request'],
    ['the announcement of a desktop', 'POST', '/doorway/v1/devices/announce'],
    ['the list of desktops', 'GET', '/doorway/v1/devices'],
    ['the closing of web access', 'POST', '/doorway/v1/machine/web-access'],
    ['the gateway’s password', 'POST', '/doorway/v1/machine/gateway-password'],
    ['the stream of request changes', 'GET', '/doorway/v1/requests/follow'],
    ['the start of an update, which the owner side serves none of', 'POST', '/doorway/v1/update/start'],
    ['a path with a query', 'GET', '/doorway/v1/snapshot?host=another'],
    ['a path that is not the owner side’s', 'GET', '/permissions/self'],
    ['the signed listener’s own path', 'GET', '/doorway/v1/signed/key'],
    ['no path', 'GET', ''],
  ] as const)('carries no inner request for %s, and answers a 404 inside the envelope', async (_name, method, path) => {
    const machine = await startSignedMachine();
    const bodyByPath: Readonly<Record<string, Record<string, unknown>>> = {
      '/doorway/v1/machine/web-access': { is_open: false, host_id: HOST_ID },
      '/doorway/v1/machine/gateway-password': { password: OTHER_GATEWAY_PASSWORD },
      '/doorway/v1/devices/announce': {
        device_id: 'host-3f9c',
        hostname: 'laptop.local',
        port: 4000,
        gateway_password: 'a-password',
        permissions_override: 'a-token',
      },
    };

    const carried = await carryOperation(machine.target(), {
      method,
      path,
      body: method === 'POST' ? (bodyByPath[path] ?? {}) : null,
    });

    expect(carried.outerStatus).toBe(200);
    expect(carried.fault).toBeNull();
    expect(carried.inner).toEqual({
      status: 404,
      body: { code: 'NOT_FOUND', error: `The doorway serves nothing at ${path}.`, detail: null },
    });
    expect(await readSignedListenerStatus(machine)).toMatchObject({ state: 'OPEN', host_id: HOST_ID });
    expect((await machine.operate('devices')).body).toEqual({ devices: [] });
    expect(readFileSync(join(machine.layout.latchkeyDirectory, 'machine_gateway_password'), 'utf-8')).toBe(
      MACHINE_GATEWAY_PASSWORD
    );
  });

  it.each([
    ['GET', '/'],
    ['GET', '/doorway/v1/status'],
    ['GET', '/doorway/v1/snapshot'],
    ['POST', '/doorway/v1/policy/grant'],
    ['POST', '/doorway/v1/machine/web-access'],
    ['POST', '/doorway/v1/machine/gateway-password'],
    ['POST', '/doorway/v1/legacy/read-state'],
    ['GET', '/doorway/v1/requests/follow'],
    ['GET', '/doorway/v1/signed'],
    ['POST', '/doorway/v1/signed/key'],
    ['PUT', '/doorway/v1/signed'],
    ['POST', '/doorway/v1/signed/'],
    ['GET', '/doorway/v1/signed/key/'],
    ['GET', '/doorway/v1/signed/key?again=1'],
    ['POST', '/doorway/v1/signed?again=1'],
    ['GET', '/doorway/v1/signed/key/more'],
    ['POST', '/permission-requests'],
    ['GET', '/permissions/self'],
    ['GET', '/latchkey/'],
  ])('serves nothing to a signed %s of %s', async (method, target) => {
    const machine = await startSignedMachine();
    const path = target.split('?')[0]!;
    const headers = signRequestNow(machine.owner, { method, path, audience: audienceOf(HOST_ID) });

    const answer = await requestOverTcp('127.0.0.1', machine.target().port, {
      method,
      path: target,
      headers: { ...headers, [GATEWAY_PASSWORD_HEADER_NAME]: MACHINE_GATEWAY_PASSWORD },
    });

    expect(answer.status).toBe(404);
    expect(answer.headers['content-type']).toBe(REFUSAL_CONTENT_TYPE);
    expect(JSON.parse(answer.body)).toEqual({
      code: 'NOT_FOUND',
      error: 'The signed listener serves nothing there.',
      detail: null,
    });
    expect((await machine.operate('snapshot')).status).toBe(200);
  });

  it('signs a refusal for a request that carried a signature to bind it to, and no other', async () => {
    const machine = await startSignedMachine();
    const target = machine.target();

    const signed = await exchangeSigned(target, 'GET', '/doorway/v1/status', '');
    const unsigned = await requestOverTcp('127.0.0.1', target.port, { method: 'GET', path: '/doorway/v1/status' });
    const keyUnsigned = await requestOverTcp('127.0.0.1', target.port, { method: 'GET', path: SIGNED_KEY_PATH });

    expect(signed.answer.status).toBe(404);
    expect(signed.fault).toBeNull();
    expect(unsigned.status).toBe(404);
    expect(keyUnsigned.status).toBe(401);
    for (const answer of [unsigned, keyUnsigned]) {
      expect(answer.headers['content-type']).toBe(REFUSAL_CONTENT_TYPE);
      expect(answer.headers['signature']).toBeUndefined();
      expect(answer.headers['signature-input']).toBeUndefined();
    }
    expect(JSON.parse(keyUnsigned.body)).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'WRONG_AUDIENCE' });
  });

  it('answers no agent, and the agent listener answers no signed request', async () => {
    const layout = makeMachineLayout();
    // A policy that lets an agent call anything, so that what the agent listener refuses is what it does not serve.
    writeMachineFile(layout, 'permissions.json', JSON.stringify({ rules: [{ any: ['any'] }] }));
    const machine = await startSignedMachine({ layout });
    const agentPort = machine.doorway.agentListenerAddress()!.port;
    const headers = { [GATEWAY_PASSWORD_HEADER_NAME]: MACHINE_GATEWAY_PASSWORD };

    const gatewayOnSigned = await requestOverTcp('127.0.0.1', machine.target().port, {
      method: 'GET',
      path: '/',
      headers,
    });
    const gatewayOnAgent = await requestOverTcp('127.0.0.1', agentPort, { method: 'GET', path: '/', headers });
    const keyOnAgent = await exchangeSigned(machine.target({ port: agentPort }), 'GET', SIGNED_KEY_PATH, '', {
      headers,
    });
    const envelopeOnAgent = await exchangeSigned(
      machine.target({ port: agentPort }),
      'POST',
      SIGNED_ENVELOPE_PATH,
      '{}',
      {
        headers,
      }
    );

    expect(gatewayOnSigned.status).toBe(404);
    expect(gatewayOnAgent.status).toBe(200);
    expect([keyOnAgent.answer.status, envelopeOnAgent.answer.status]).toEqual([404, 404]);
    expect(keyOnAgent.fault).not.toBeNull();
    expect(keyOnAgent.answer.body).not.toContain('public_key');
  });

  it('answers neither operation of the machine group on its agent listener', async () => {
    const layout = makeMachineLayout();
    // A policy that lets an agent call anything, so that what the agent listener refuses is what it does not serve.
    writeMachineFile(layout, 'permissions.json', JSON.stringify({ rules: [{ any: ['any'] }] }));
    const machine = await startSignedMachine({ layout });
    const agentPort = machine.doorway.agentListenerAddress()!.port;
    const passwordPath = join(layout.configuration.latchkeyDirectory, 'machine_gateway_password');
    const passwordBefore = readFileSync(passwordPath, 'utf-8');
    const send = (operationPath: string, body: unknown) =>
      requestOverTcp('127.0.0.1', agentPort, {
        method: 'POST',
        path: `/doorway/v1/${operationPath}`,
        headers: { [GATEWAY_PASSWORD_HEADER_NAME]: MACHINE_GATEWAY_PASSWORD, 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });

    const webAccess = await send('machine/web-access', { is_open: false, host_id: HOST_ID });
    const gatewayPassword = await send('machine/gateway-password', { password: OTHER_GATEWAY_PASSWORD });

    expect([webAccess.status, gatewayPassword.status]).toEqual([404, 404]);
    expect((await machine.status()).signed_listener.state).toBe('OPEN');
    expect(readFileSync(passwordPath, 'utf-8')).toBe(passwordBefore);
  });
});

describe('a request the signed listener of a machine refuses', () => {
  interface Refused {
    readonly exchange: SignedExchange;
    readonly refusal: SignedRefusal;
  }

  async function refusedKeyRequest(
    target: SignedTarget,
    overrides: Parameters<typeof exchangeSigned>[4] = {}
  ): Promise<Refused> {
    const exchange = await exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '', overrides);
    expect(exchange.answer.headers['content-type']).toBe(REFUSAL_CONTENT_TYPE);
    expect(exchange.answer.body).not.toContain('public_key');
    // A refusal is signed with the machine's own key for the request it answers, whatever key that request was held to.
    expect(exchange.fault).toBeNull();
    return { exchange, refusal: refusalOf(exchange) };
  }

  it('is one for another audience', async () => {
    const machine = await startSignedMachine();

    const { exchange, refusal } = await refusedKeyRequest(machine.target({ audience: audienceOf('host-another') }));
    const forTheContainer = await refusedKeyRequest(machine.target({ audience: `container:${HOST_ID}` }));

    expect(exchange.answer.status).toBe(401);
    expect(exchange.fault).toBeNull();
    expect(refusal).toEqual({
      code: 'SIGNATURE_REFUSED',
      error: 'The request is not one its owner signed for this doorway.',
      detail: 'WRONG_AUDIENCE',
    });
    expect(forTheContainer.refusal.detail).toBe('WRONG_AUDIENCE');
  });

  it('is one signed by a key that is not in the machine’s authorized keys', async () => {
    const machine = await startSignedMachine();

    const { exchange, refusal } = await refusedKeyRequest(machine.target({ signer: makeSigner() }));

    expect(exchange.answer.status).toBe(401);
    expect(exchange.fault).toBeNull();
    expect(refusal).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'UNKNOWN_KEY' });
  });

  it.each([
    ['restrict'],
    ['command="/usr/bin/true"'],
    ['from="10.0.0.0/8"'],
    ['no-pty,no-port-forwarding'],
    ['cert-authority'],
  ])('is one signed by a key whose line in the authorized keys has the option %s', async (option) => {
    const confined = makeSigner();
    const layout = makeMachineLayout();
    const owner = makeSigner();
    writeAuthorizedKeys(layout, [owner.publicKeyLine, `${option} ${confined.publicKeyLine} a confined key`]);
    const machine = await startSignedMachine({ layout, owner });

    const { exchange, refusal } = await refusedKeyRequest(machine.target({ signer: confined }));
    const byTheOwner = await exchangeSigned(machine.target(), 'GET', SIGNED_KEY_PATH, '');

    expect(exchange.answer.status).toBe(401);
    expect(exchange.fault).toBeNull();
    expect(refusal).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'UNKNOWN_KEY' });
    expect(byTheOwner.answer.status).toBe(200);
  });

  it('is one that presents an RSA key, though the key is in the authorized keys', async () => {
    const layout = makeMachineLayout();
    const owner = makeSigner();
    const rsaLine = readSshFixture('host_rsa_key.pub').trim();
    writeAuthorizedKeys(layout, [owner.publicKeyLine, rsaLine]);
    const machine = await startSignedMachine({ layout, owner });

    const { exchange, refusal } = await refusedKeyRequest(machine.target(), {
      headers: { 'X-Exec-Public-Key': rsaLine },
    });

    expect(exchange.answer.status).toBe(401);
    expect(exchange.fault).toBeNull();
    expect(refusal).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'UNKNOWN_KEY' });
  });

  it('is one of a machine with no authorized keys, or with a file of them it cannot read as one', async () => {
    const machine = await startSignedMachine();

    rmSync(machine.layout.configuration.authorizedKeysPath);
    const withNone = await refusedKeyRequest(machine.target());
    rmSync(machine.layout.configuration.authorizedKeysPath, { force: true });
    mkdirSync(machine.layout.configuration.authorizedKeysPath);
    const withADirectory = await refusedKeyRequest(machine.target());

    expect(withNone.refusal).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'UNKNOWN_KEY' });
    expect(withADirectory.refusal).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'UNKNOWN_KEY' });
  });

  it('is one signed by a key that was taken out of the authorized keys since the last request, and one put in is accepted', async () => {
    const machine = await startSignedMachine();
    const later = makeSigner();

    const before = await exchangeSigned(machine.target(), 'GET', SIGNED_KEY_PATH, '');
    writeAuthorizedKeys(machine.layout, [later.publicKeyLine]);
    const afterRemoval = await exchangeSigned(machine.target(), 'GET', SIGNED_KEY_PATH, '');
    const byTheLaterKey = await exchangeSigned(machine.target({ signer: later }), 'GET', SIGNED_KEY_PATH, '');

    expect(before.answer.status).toBe(200);
    expect(refusalOf(afterRemoval)).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'UNKNOWN_KEY' });
    expect(byTheLaterKey.answer.status).toBe(200);
    expect(byTheLaterKey.fault).toBeNull();
  });

  it.each<[string, Parameters<typeof exchangeSigned>[4], string]>([
    [
      'whose signature input is not the profile’s',
      { headers: { 'Signature-Input': 'sig1=("@method");created=1' } },
      'MALFORMED',
    ],
    ['with a nonce too short', { sign: { nonce: 'short' } }, 'MALFORMED'],
    [
      'whose digest is another body’s',
      { headers: { 'Content-Digest': 'sha-256=:47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU:' } },
      'BAD_DIGEST',
    ],
    [
      'whose signature is another’s',
      { headers: { Signature: `sig1=:${Buffer.alloc(64, 5).toString('base64')}:` } },
      'BAD_SIGNATURE',
    ],
  ])('is one %s', async (_name, overrides, detail) => {
    const machine = await startSignedMachine();

    const { exchange, refusal } = await refusedKeyRequest(machine.target(), overrides);

    expect(exchange.answer.status).toBe(401);
    expect(refusal).toMatchObject({ code: 'SIGNATURE_REFUSED', detail });
    // The answer is bound to the signature the request carried, which the client checks it against.
    expect(exchange.fault).toBeNull();
  });

  it('is one signed for another path or another method than it was sent to', async () => {
    const machine = await startSignedMachine();
    const target = machine.target();

    const exchanges = [
      await exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '', { sign: { path: SIGNED_ENVELOPE_PATH } }),
      await exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '', { sign: { method: 'POST' } }),
    ];

    for (const exchange of exchanges) {
      expect(exchange.answer.status).toBe(401);
      expect(JSON.parse(exchange.answer.body)).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'BAD_SIGNATURE' });
      expect(exchange.fault).toBeNull();
    }
  });

  it('is one that carries a header of its signature twice', async () => {
    const machine = await startSignedMachine();
    const target = machine.target();
    const headers = signRequestNow(machine.owner, { method: 'GET', path: SIGNED_KEY_PATH, audience: target.audience });
    const send = (name: keyof typeof headers) =>
      new Promise<number>((resolve, reject) => {
        const socket = net.connect({ host: '127.0.0.1', port: target.port });
        const lines = [
          `GET ${SIGNED_KEY_PATH} HTTP/1.1`,
          'Host: doorway',
          'Connection: close',
          ...Object.entries(headers).map(([headerName, value]) => `${headerName}: ${value}`),
          `${name}: ${headers[name]}`,
          '',
          '',
        ];
        let received = '';
        socket.on('data', (chunk: Buffer) => {
          received += chunk.toString('utf-8');
        });
        socket.once('close', () => {
          resolve(Number(/^HTTP\/1\.1 ([0-9]{3})/.exec(received)?.[1] ?? 0));
        });
        socket.once('error', reject);
        socket.end(lines.join('\r\n'));
      });

    expect(await send('X-Exec-Audience')).toBe(401);
    expect(await send('X-Exec-Public-Key')).toBe(401);
    expect(await send('Signature-Input')).toBe(401);
    expect(await send('Signature')).toBe(401);
    expect(await send('Content-Digest')).toBe(401);
  });

  it('is the same request sent a second time', async () => {
    const machine = await startSignedMachine();
    const target = machine.target();

    const first = await exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '');
    const again = await exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '', { headers: { ...first.requestHeaders } });

    expect(first.answer.status).toBe(200);
    expect(again.answer.status).toBe(401);
    expect(again.answer.headers['content-type']).toBe(REFUSAL_CONTENT_TYPE);
    expect(JSON.parse(again.answer.body)).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'REPLAYED' });
    expect(again.fault).toBeNull();
  });

  it('carries an operation once when its envelope is sent twice', async () => {
    const machine = await startSignedMachine();
    const target = machine.target();
    const key = await readSignedKey(target);
    const sealed = await sealRequest(
      {
        method: 'POST',
        path: '/doorway/v1/services/register',
        body: { domain: 'api.example.com', scheme: 'https', header: 'X-Key: {token}' },
      },
      { publicKey: key.public_key, keyId: key.key_id, audience: target.audience, signerKeyId: machine.owner.keyId }
    );
    const body = JSON.stringify(sealed.envelope);

    const first = await exchangeSigned(target, 'POST', SIGNED_ENVELOPE_PATH, body);
    await machine.operate('services/remove', { service: 'custom_https_api_example_com' });
    const again = await exchangeSigned(target, 'POST', SIGNED_ENVELOPE_PATH, body, {
      headers: { ...first.requestHeaders },
    });

    expect(first.answer.status).toBe(200);
    expect(JSON.parse(again.answer.body)).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'REPLAYED' });
    expect(JSON.stringify((await machine.operate('catalog')).body)).not.toContain('custom_https_api_example_com');
  });

  it('is one signed by a clock that is far from the machine’s, which it is told', async () => {
    const machine = await startSignedMachine();
    const now = Math.floor(Date.now() / 1000);

    const behind = await exchangeSigned(machine.target({ now: () => now - 3600 }), 'GET', SIGNED_KEY_PATH, '');
    const ahead = await exchangeSigned(machine.target({ now: () => now + 3600 }), 'GET', SIGNED_KEY_PATH, '');
    // The clock the tab then signs by is the machine's own, as the refusal told it.
    const corrected = await exchangeSigned(
      machine.target({ now: () => refusalOf(behind).now ?? 0 }),
      'GET',
      SIGNED_KEY_PATH,
      ''
    );

    for (const exchange of [behind, ahead]) {
      const refusal = refusalOf(exchange);
      expect(exchange.answer.status).toBe(401);
      expect(exchange.answer.headers['content-type']).toBe(REFUSAL_CONTENT_TYPE);
      expect(refusal).toMatchObject({ code: 'CLOCK_REFUSED', detail: null });
      expect(Math.abs((refusal.now ?? 0) - now)).toBeLessThanOrEqual(60);
      // The refusal is signed at the machine's time, which is the time it tells.
      expect(
        describeAnswerFault(
          { status: 401, body: exchange.bodyBytes, headers: answerHeadersOf(exchange.answer) },
          { method: 'GET', path: SIGNED_KEY_PATH, signatureHeader: exchange.requestHeaders.Signature },
          machine.answerKey,
          refusal.now ?? 0
        )
      ).toBeNull();
    }
    expect(corrected.answer.status).toBe(200);
  });

  it('is one whose envelope names a key the machine does not hold, which is answered the key it does', async () => {
    const machine = await startSignedMachine();
    const target = machine.target();
    const key = await readSignedKey(target);

    const carried = await carryOperation(target, SNAPSHOT, { ...key, key_id: '0011223344556677' });
    const again = await carryOperation(target, SNAPSHOT, carried.refusal?.key);

    expect(carried.outerStatus).toBe(409);
    expect(carried.fault).toBeNull();
    expect(carried.contentType).toBe(REFUSAL_CONTENT_TYPE);
    expect(carried.refusal).toMatchObject({ code: 'KEY_UNKNOWN', detail: null });
    expect(carried.refusal?.key).toEqual({ ...key, now: expect.any(Number) });
    expect(again.inner?.status).toBe(200);
  });

  it('holds another encryption key once it has been started again, and says so', async () => {
    const layout = makeMachineLayout();
    const owner = makeSigner();
    const first = await startSignedMachine({ layout, owner });
    const firstKey = await readSignedKey(first.target());
    await first.doorway.stop();

    const second = await startSignedMachine({ layout, owner, isProvisioned: false, isOpened: false });
    const carried = await carryOperation(second.target(), SNAPSHOT, firstKey);

    expect(carried.outerStatus).toBe(409);
    expect(carried.refusal?.code).toBe('KEY_UNKNOWN');
    expect(carried.refusal?.key?.key_id).not.toBe(firstKey.key_id);
    expect((await carryOperation(second.target(), SNAPSHOT, carried.refusal?.key)).inner?.status).toBe(200);
  });

  it.each<[string, (key: SignedKeyAnswer, machine: SignedMachine) => Promise<string>]>([
    ['is not JSON', () => Promise.resolve('not json')],
    ['is empty', () => Promise.resolve('')],
    ['is a list', () => Promise.resolve('[]')],
    ['lacks a member', (key) => Promise.resolve(JSON.stringify({ key_id: key.key_id, enc: 'AAAA' }))],
    [
      'has a member too many',
      async (key, machine) => {
        const sealed = await sealRequest(SNAPSHOT, {
          publicKey: key.public_key,
          keyId: key.key_id,
          audience: audienceOf(HOST_ID),
          signerKeyId: machine.owner.keyId,
        });
        return JSON.stringify({ ...sealed.envelope, path: '/doorway/v1/snapshot' });
      },
    ],
    [
      'holds a ciphertext that does not open',
      (key) =>
        Promise.resolve(
          JSON.stringify({
            key_id: key.key_id,
            enc: Buffer.alloc(32, 9).toString('base64'),
            ciphertext: Buffer.alloc(1040, 9).toString('base64'),
          })
        ),
    ],
    [
      'was sealed for another audience',
      async (key, machine) =>
        JSON.stringify(
          (
            await sealRequest(SNAPSHOT, {
              publicKey: key.public_key,
              keyId: key.key_id,
              audience: audienceOf('host-another'),
              signerKeyId: machine.owner.keyId,
            })
          ).envelope
        ),
    ],
    [
      'was sealed for another signer',
      async (key) =>
        JSON.stringify(
          (
            await sealRequest(SNAPSHOT, {
              publicKey: key.public_key,
              keyId: key.key_id,
              audience: audienceOf(HOST_ID),
              signerKeyId: makeSigner().keyId,
            })
          ).envelope
        ),
    ],
    [
      'holds a plaintext that is not padded',
      async (key, machine) =>
        JSON.stringify(
          (
            await sealRequest(SNAPSHOT, {
              publicKey: key.public_key,
              keyId: key.key_id,
              audience: audienceOf(HOST_ID),
              signerKeyId: machine.owner.keyId,
              plaintext: Buffer.from(JSON.stringify(SNAPSHOT)),
            })
          ).envelope
        ),
    ],
  ])('is one whose body %s', async (_name, bodyOf) => {
    const machine = await startSignedMachine();
    const target = machine.target();
    const key = await readSignedKey(target);

    const exchange = await exchangeSigned(target, 'POST', SIGNED_ENVELOPE_PATH, await bodyOf(key, machine));

    expect(exchange.answer.status).toBe(400);
    expect(exchange.fault).toBeNull();
    expect(exchange.answer.headers['content-type']).toBe(REFUSAL_CONTENT_TYPE);
    expect(refusalOf(exchange)).toEqual({
      code: 'BAD_ENVELOPE',
      error: 'The request’s body is not an envelope this doorway can open.',
      detail: null,
    });
  });

  it('is one whose body is larger than the listener reads at all, and one at that limit is read', async () => {
    const machine = await startSignedMachine();
    const target = machine.target();

    const atTheLimit = await exchangeSigned(
      target,
      'POST',
      SIGNED_ENVELOPE_PATH,
      'a'.repeat(SIGNED_LARGE_BODY_LIMIT_BYTES)
    );
    const overIt = await exchangeSigned(
      target,
      'POST',
      SIGNED_ENVELOPE_PATH,
      'a'.repeat(SIGNED_LARGE_BODY_LIMIT_BYTES + 1)
    );
    const farOverIt = await exchangeSigned(target, 'POST', SIGNED_ENVELOPE_PATH, 'a'.repeat(64 * 1024 * 1024));
    const afterwards = await exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '');

    expect(atTheLimit.answer.status).toBe(400);
    expect(refusalOf(atTheLimit).code).toBe('BAD_ENVELOPE');
    expect(overIt.answer.status).toBe(413);
    expect(overIt.fault).toBeNull();
    expect(overIt.answer.headers['content-type']).toBe(REFUSAL_CONTENT_TYPE);
    expect(refusalOf(overIt)).toMatchObject({ code: 'BODY_TOO_LARGE', detail: null });
    expect(farOverIt.answer.status).toBe(413);
    expect(farOverIt.fault).toBeNull();
    expect(afterwards.answer.status).toBe(200);
  });

  it('is one whose body states no length and is larger than the listener reads unchecked', async () => {
    const machine = await startSignedMachine();
    const target = machine.target();
    const chunked = { headers: { 'Transfer-Encoding': 'chunked' } };

    const atTheLimit = await exchangeSigned(
      target,
      'POST',
      SIGNED_ENVELOPE_PATH,
      'a'.repeat(SIGNED_BODY_LIMIT_BYTES),
      chunked
    );
    const overIt = await exchangeSigned(
      target,
      'POST',
      SIGNED_ENVELOPE_PATH,
      'a'.repeat(SIGNED_BODY_LIMIT_BYTES + 1),
      chunked
    );
    // The same body is read when the request states its length: its owner signed the request's headers.
    const overItWithItsLength = await exchangeSigned(
      target,
      'POST',
      SIGNED_ENVELOPE_PATH,
      'a'.repeat(SIGNED_BODY_LIMIT_BYTES + 1)
    );

    expect(refusalOf(atTheLimit).code).toBe('BAD_ENVELOPE');
    expect(overIt.answer.status).toBe(413);
    expect(overIt.fault).toBeNull();
    expect(refusalOf(overIt)).toMatchObject({ code: 'BODY_TOO_LARGE', detail: null });
    expect(overItWithItsLength.answer.status).toBe(400);
    expect(refusalOf(overItWithItsLength).code).toBe('BAD_ENVELOPE');
  });

  it('is not logged as a fault of the doorway when its sender hangs up before its body has arrived', async () => {
    const logger = createRecordingLogger();
    const machine = await startSignedMachine({ logger });
    const target = machine.target();

    await new Promise<void>((resolve, reject) => {
      const socket = net.connect({ host: '127.0.0.1', port: target.port });
      socket.once('error', reject);
      socket.once('close', () => {
        resolve();
      });
      const head = [`POST ${SIGNED_ENVELOPE_PATH} HTTP/1.1`, 'Host: doorway', 'Content-Length: 1000', '', 'abc'];
      socket.write(head.join('\r\n'), () => {
        socket.destroy();
      });
    });
    const afterwards = await exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '');

    expect(afterwards.answer.status).toBe(200);
    expect(logger.lines.filter((line) => line.startsWith('ERROR'))).toEqual([]);
  });
});

describe('the key a machine signs its answers with', () => {
  it('is one the doorway makes on its first start, for root alone, and keeps across a restart', async () => {
    const layout = makeMachineLayout();
    const owner = makeSigner();
    const logger = createRecordingLogger();
    const answerKeyPath = layout.configuration.answerKeyPath;

    const first = await startSignedMachine({ layout, owner, logger });
    const firstStatus = await readSignedListenerStatus(first);
    const madeText = readFileSync(answerKeyPath, 'utf-8');
    await first.doorway.stop();
    const second = await startSignedMachine({ layout, owner, isProvisioned: false, isOpened: false });
    const exchange = await exchangeSigned(second.target(), 'GET', SIGNED_KEY_PATH, '');

    expect(logger.lines).toContain(`INFO Created the key answers are signed with at ${answerKeyPath}`);
    expect(madeText).toMatch(/^-----BEGIN OPENSSH PRIVATE KEY-----\n/);
    expect(statSync(answerKeyPath).mode & 0o777).toBe(0o600);
    // Written whole under another name and renamed, which leaves nothing beside it.
    expect(readdirSync(layout.latchkeyDirectory).filter((name) => name.startsWith('doorway_answer_key'))).toEqual([
      'doorway_answer_key',
    ]);
    expect(firstStatus.answer_key).toMatch(/^ssh-ed25519 [A-Za-z0-9+/]+=*$/);
    expect(firstStatus.answer_key).toBe(publicKeyLineOf(first.answerKey));
    expect(readFileSync(answerKeyPath, 'utf-8')).toBe(madeText);
    expect((await readSignedListenerStatus(second)).answer_key).toBe(firstStatus.answer_key);
    expect(exchange.answer.status).toBe(200);
    expect(exchange.fault).toBeNull();
  });

  it('is made in a directory the doorway makes for it, for root alone, when there is none', async () => {
    const base = makeMachineLayout();
    const answerKeyPath = join(base.root, 'keys', 'doorway_answer_key');

    const machine = await startSignedMachine({
      layout: { ...base, configuration: { ...base.configuration, answerKeyPath } },
    });

    expect(statSync(dirname(answerKeyPath)).mode & 0o777).toBe(0o700);
    expect(statSync(answerKeyPath).mode & 0o777).toBe(0o600);
    expect((await exchangeSigned(machine.target(), 'GET', SIGNED_KEY_PATH, '')).fault).toBeNull();
  });

  it('is the key of a file that is already there, which the doorway leaves as it is', async () => {
    const logger = createRecordingLogger();
    const machine = await startSignedMachine({ answerKeyText: readSshFixture('host_ed25519_key'), logger });

    const exchange = await exchangeSigned(machine.target(), 'GET', SIGNED_KEY_PATH, '');

    expect(exchange.fault).toBeNull();
    expect((await readSignedListenerStatus(machine)).answer_key).toBe(
      readSshFixture('host_ed25519_key.pub').split(' ').slice(0, 2).join(' ')
    );
    expect(readFileSync(machine.layout.configuration.answerKeyPath, 'utf-8')).toBe(readSshFixture('host_ed25519_key'));
    expect(logger.lines.filter((line) => line.includes('Created the key answers are signed with'))).toEqual([]);
  });

  it('is the key as its file holds it when an answer is signed, so one that was replaced is used at once', async () => {
    const machine = await startSignedMachine();
    const target = machine.target();

    const before = await exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '');
    const replaced = writeAnswerKey(machine.layout);
    const heldToTheOldKey = await exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '');
    const heldToTheNewKey = await exchangeSigned({ ...target, answerKey: replaced }, 'GET', SIGNED_KEY_PATH, '');
    const carried = await carryOperation({ ...target, answerKey: replaced }, SNAPSHOT);

    expect(before.fault).toBeNull();
    expect(heldToTheOldKey.answer.status).toBe(200);
    expect(heldToTheOldKey.fault).not.toBeNull();
    expect(heldToTheNewKey.fault).toBeNull();
    expect(carried.fault).toBeNull();
    expect(carried.inner?.status).toBe(200);
    expect((await readSignedListenerStatus(machine)).answer_key).toBe(publicKeyLineOf(replaced));
    // The encryption key is another key of the doorway's, which a new answer key leaves as it was.
    expect(JSON.parse(heldToTheNewKey.answer.body)).toMatchObject({
      key_id: (JSON.parse(before.answer.body) as SignedKeyAnswer).key_id,
    });
  });

  it.each([
    ['an RSA key', readSshFixture('host_rsa_key'), 'The private key is not an Ed25519 key.'],
    ['a key under a passphrase', readSshFixture('encrypted_ed25519_key'), 'The private key is under a passphrase.'],
    ['no key', 'not a key\n', 'The file is not a private key in the OpenSSH format.'],
  ])(
    'is not written over when its file holds %s, and the listener does not serve, which the status and the log say',
    async (_name, answerKeyText, cause) => {
      const logger = createRecordingLogger();
      const machine = await startSignedMachine({ answerKeyText, logger });

      const status = await readSignedListenerStatus(machine);

      const answerKeyPath = machine.layout.configuration.answerKeyPath;
      expect(readFileSync(answerKeyPath, 'utf-8')).toBe(answerKeyText);
      expect(logger.lines.filter((line) => line.startsWith('WARNING The signed listener is not serving'))).toEqual([
        expect.stringContaining(`the key its answers are signed with cannot be used: ${answerKeyPath}`),
      ]);
      expect(logger.lines.join('\n')).toContain(cause);
      expect(status).toEqual({
        state: 'NOT_SERVING',
        reason: 'ANSWER_KEY_UNREADABLE',
        host_id: HOST_ID,
        answer_key: null,
      });
      expect(machine.doorway.signedListenerAddress()).toBeNull();
      expect((await machine.status()).agent_listener).toEqual({ state: 'SERVING', reason: null });
    }
  );

  it('keeps the listener from serving when it cannot be made, which the status and the log say', async () => {
    const base = makeMachineLayout();
    // A file stands where the key's directory would be, so nothing can be made under it.
    writeFileSync(join(base.root, 'keys'), '');
    const answerKeyPath = join(base.root, 'keys', 'doorway_answer_key');
    const logger = createRecordingLogger();

    const machine = await startSignedMachine({
      layout: { ...base, configuration: { ...base.configuration, answerKeyPath } },
      logger,
    });

    expect(logger.lines.filter((line) => line.startsWith('ERROR The key answers are signed with'))).toEqual([
      expect.stringContaining(`could not be created at ${answerKeyPath}: `),
    ]);
    expect(await readSignedListenerStatus(machine)).toEqual({
      state: 'NOT_SERVING',
      reason: 'ANSWER_KEY_UNREADABLE',
      host_id: HOST_ID,
      answer_key: null,
    });
    expect(machine.doorway.signedListenerAddress()).toBeNull();
    expect((await machine.status()).agent_listener).toEqual({ state: 'SERVING', reason: null });
  });

  it('is looked for again shortly, and the listener serves once it can be read', async () => {
    // Only the wait before the retry is faked: every request below is a real one.
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const machine = await startSignedMachine({ answerKeyText: 'not a key\n' });
      expect((await readSignedListenerStatus(machine)).reason).toBe('ANSWER_KEY_UNREADABLE');

      const answerKey = writeAnswerKey(machine.layout);
      await pastRetryWait(async () => {
        expect((await readSignedListenerStatus(machine)).state).toBe('OPEN');
      });

      expect((await exchangeSigned(machine.target({ answerKey }), 'GET', SIGNED_KEY_PATH, '')).fault).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('answers nothing once it can no longer be read, and the listener stops serving', async () => {
    const machine = await startSignedMachine();
    const target = machine.target();
    rmSync(machine.layout.configuration.answerKeyPath);

    const answer = await requestOverTcp('127.0.0.1', target.port, {
      method: 'GET',
      path: SIGNED_KEY_PATH,
      headers: {
        ...signRequestNow(machine.owner, { method: 'GET', path: SIGNED_KEY_PATH, audience: target.audience }),
      },
    });

    expect(answer.status).toBe(503);
    expect(answer.body).toBe('');
    await vi.waitFor(
      async () => {
        expect(await readSignedListenerStatus(machine)).toMatchObject({
          state: 'NOT_SERVING',
          reason: 'ANSWER_KEY_UNREADABLE',
        });
      },
      { timeout: 10_000, interval: 20 }
    );
    expect(machine.doorway.signedListenerAddress()).toBeNull();
  });

  it('is said to keep the listener from serving as soon as it cannot be read, before any request meets it', async () => {
    const machine = await startSignedMachine();
    const port = machine.target().port;
    rmSync(machine.layout.configuration.answerKeyPath);

    expect(await readSignedListenerStatus(machine)).toEqual({
      state: 'NOT_SERVING',
      reason: 'ANSWER_KEY_UNREADABLE',
      host_id: HOST_ID,
      answer_key: null,
    });
    await vi.waitFor(
      async () => {
        expect(await isPortOpen(port)).toBe(false);
      },
      { timeout: 10_000, interval: 20 }
    );
    expect(machine.doorway.signedListenerAddress()).toBeNull();
  });

  it('carries out no operation while it cannot be read, since the answer could not be signed', async () => {
    const machine = await startSignedMachine();
    const target = machine.target();
    const key = await readSignedKey(target);
    const sealed = await sealRequest(
      { method: 'POST', path: '/doorway/v1/policy/route', body: { service: 'slack', route: ['host-3f9c', 'self'] } },
      { publicKey: key.public_key, keyId: key.key_id, audience: target.audience, signerKeyId: target.signer.keyId }
    );
    rmSync(machine.layout.configuration.answerKeyPath);

    const exchange = await exchangeSigned(target, 'POST', SIGNED_ENVELOPE_PATH, JSON.stringify(sealed.envelope));

    expect(exchange.answer.status).toBe(503);
    expect(exchange.answer.body).toBe('');
    expect((await machine.operate('snapshot')).body).toMatchObject({ routes: [] });
  });

  it('signs the answer of an operation with the key it read before it carried the operation out', async () => {
    const owner = makeSigner();
    const answerKey = parsePrivateKey(generatePrivateKeyText());
    let isAnswerKeyReadable = true;
    const carriedPaths: string[] = [];
    const server = closeAfterTest(
      http.createServer(
        createSignedRequestListener({
          logger: createRecordingLogger(),
          envelopeKey: await EnvelopeKey.generate(),
          nonces: new NonceCache(),
          resolveAudience: () => ({ kind: 'ACCEPTED', authorizedKeys: [owner.publicKey], hostId: undefined }),
          readAnswerKey: () => (isAnswerKeyReadable ? answerKey : null),
          reportAnswerKeyUnreadable: () => undefined,
          // The key stops reading while the operation runs, as one does that is replaced under it.
          carryOut: (call) => {
            carriedPaths.push(call.pathname);
            isAnswerKeyReadable = false;
            return Promise.resolve({ status: 200, body: { routes: [] } });
          },
        })
      )
    );
    const target: SignedTarget = {
      port: await listenOnLoopback(server),
      audience: audienceOf(HOST_ID),
      signer: owner,
      answerKey: answerKey.publicKey,
    };
    const key = await readSignedKey(target);

    const carried = await carryOperation(target, SNAPSHOT, key);

    expect(carriedPaths).toEqual([SNAPSHOT.path]);
    expect(carried.outerStatus).toBe(200);
    expect(carried.fault).toBeNull();
    expect(carried.inner).toEqual({ status: 200, body: { routes: [] } });
  });
});

describe('the web access of a machine’s workspace', () => {
  function statePathOf(layout: MachineLayout): string {
    return join(layout.latchkeyDirectory, 'web_access.json');
  }

  it('is closed on a machine nobody opened, which binds no port and names both operations', async () => {
    const machine = await startSignedMachine({ isOpened: false });

    const status = await machine.status();

    expect(status.signed_listener).toEqual({
      ...CLOSED_STATUS,
      answer_key: publicKeyLineOf(machine.answerKey),
    });
    expect(status.operations).toContain('machine.web-access');
    expect(status.operations).toContain('machine.gateway-password');
    expect(machine.doorway.signedListenerAddress()).toBeNull();
    expect(existsSync(statePathOf(machine.layout))).toBe(false);
  });

  it('opens the listener on the address the agent listener binds, and keeps the state in a file only its owner reads', async () => {
    const machine = await startSignedMachine({ isOpened: false });

    const opened = await machine.operate('machine/web-access', { is_open: true, host_id: HOST_ID });

    const expected: SignedListenerStatus = {
      state: 'OPEN',
      reason: null,
      host_id: HOST_ID,
      answer_key: publicKeyLineOf(machine.answerKey),
    };
    const address = machine.doorway.signedListenerAddress();
    expect(opened).toEqual({ status: 200, body: { signed_listener: expected } });
    expect(await readSignedListenerStatus(machine)).toEqual(expected);
    expect(address?.host).toBe(machine.doorway.agentListenerAddress()?.host);
    expect(address?.port).not.toBe(machine.doorway.agentListenerAddress()?.port);
    expect(await isPortOpen(address!.port)).toBe(true);
    expect(JSON.parse(readFileSync(statePathOf(machine.layout), 'utf-8'))).toEqual({ is_open: true, host_id: HOST_ID });
    expect(statSync(statePathOf(machine.layout)).mode & 0o777).toBe(0o600);
    expect((await carryOperation(machine.target(), SNAPSHOT)).inner?.status).toBe(200);
  });

  it('changes nothing when it is opened a second time', async () => {
    const machine = await startSignedMachine();
    const address = machine.doorway.signedListenerAddress();
    const key = await readSignedKey(machine.target());
    const writtenAt = statSync(statePathOf(machine.layout)).mtimeMs;
    const inode = statSync(statePathOf(machine.layout)).ino;

    const again = await machine.operate('machine/web-access', { is_open: true, host_id: HOST_ID });

    expect(again.status).toBe(200);
    expect(again.body).toEqual({ signed_listener: await readSignedListenerStatus(machine) });
    // A listener that was bound again would have been given another port.
    expect(machine.doorway.signedListenerAddress()).toEqual(address);
    expect(statSync(statePathOf(machine.layout)).mtimeMs).toBe(writtenAt);
    expect(statSync(statePathOf(machine.layout)).ino).toBe(inode);
    expect((await carryOperation(machine.target(), SNAPSHOT, key)).inner?.status).toBe(200);
  });

  it('closes the listener, which then accepts no connection, and changes nothing when it is closed a second time', async () => {
    const machine = await startSignedMachine();
    const port = machine.target().port;

    const closed = await machine.operate('machine/web-access', { is_open: false, host_id: HOST_ID });
    const again = await machine.operate('machine/web-access', { is_open: false, host_id: HOST_ID });

    const expected = {
      signed_listener: {
        state: 'CLOSED',
        reason: null,
        host_id: HOST_ID,
        answer_key: publicKeyLineOf(machine.answerKey),
      },
    };
    expect(closed).toEqual({ status: 200, body: expected });
    expect(again).toEqual({ status: 200, body: expected });
    expect(machine.doorway.signedListenerAddress()).toBeNull();
    expect(await isPortOpen(port)).toBe(false);
    expect(JSON.parse(readFileSync(statePathOf(machine.layout), 'utf-8'))).toEqual({
      is_open: false,
      host_id: HOST_ID,
    });
    expect((await machine.status()).agent_listener).toEqual({ state: 'SERVING', reason: null });
  });

  it('stays as it was across a restart of the doorway, open or closed', async () => {
    const layout = makeMachineLayout();
    const owner = makeSigner();
    const first = await startSignedMachine({ layout, owner });
    await first.doorway.stop();

    const reopened = await startSignedMachine({ layout, owner, isProvisioned: false, isOpened: false });
    const carried = await carryOperation(reopened.target(), SNAPSHOT);
    await reopened.operate('machine/web-access', { is_open: false, host_id: HOST_ID });
    await reopened.doorway.stop();
    const closed = await startSignedMachine({ layout, owner, isProvisioned: false, isOpened: false });

    expect(carried.inner?.status).toBe(200);
    expect(carried.fault).toBeNull();
    expect(await readSignedListenerStatus(closed)).toMatchObject({ state: 'CLOSED', host_id: HOST_ID });
    expect(closed.doorway.signedListenerAddress()).toBeNull();
  });

  it('accepts a request for the host it was last opened for, and for no other', async () => {
    const machine = await startSignedMachine();
    const otherHostId = 'host-93be02';

    await machine.operate('machine/web-access', { is_open: true, host_id: otherHostId });
    const forTheFirst = await exchangeSigned(machine.target(), 'GET', SIGNED_KEY_PATH, '');
    const forTheSecond = await exchangeSigned(
      machine.target({ audience: audienceOf(otherHostId) }),
      'GET',
      SIGNED_KEY_PATH,
      ''
    );

    expect(refusalOf(forTheFirst)).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'WRONG_AUDIENCE' });
    expect(forTheSecond.answer.status).toBe(200);
    expect((await readSignedListenerStatus(machine)).host_id).toBe(otherHostId);
  });

  it('stops the listener from serving when the doorway is stopped', async () => {
    const machine = await startSignedMachine();
    const port = machine.target().port;

    await machine.doorway.stop();

    expect(await isPortOpen(port)).toBe(false);
    expect(machine.doorway.signedListenerAddress()).toBeNull();
  });

  it('waits for an address on a machine that has none, and binds the listener once a document names one', async () => {
    const machine = await startSignedMachine({ isProvisioned: false });

    const waiting = await readSignedListenerStatus(machine);
    await provisionMachine(machine.layout, machine.doorway);

    expect(waiting).toEqual({
      state: 'NOT_SERVING',
      reason: 'LISTEN_ADDRESS_MISSING',
      host_id: HOST_ID,
      answer_key: publicKeyLineOf(machine.answerKey),
    });
    expect(await readSignedListenerStatus(machine)).toMatchObject({ state: 'OPEN', reason: null });
    expect((await carryOperation(machine.target(), SNAPSHOT)).inner?.status).toBe(200);
  });

  it.skipIf(process.platform !== 'linux')(
    'binds the listener again when a document changes the address the machine’s listeners bind',
    async () => {
      const machine = await startSignedMachine();
      const before = machine.doorway.signedListenerAddress();

      await provisionMachine(machine.layout, machine.doorway, '127.0.0.2');

      const after = machine.doorway.signedListenerAddress();
      expect(before?.host).toBe('127.0.0.1');
      expect(after?.host).toBe('127.0.0.2');
      expect(machine.doorway.agentListenerAddress()?.host).toBe('127.0.0.2');
      expect(await readSignedListenerStatus(machine)).toMatchObject({ state: 'OPEN' });
      expect(await isPortOpen(before!.port)).toBe(false);
    }
  );

  it('tries its listener again when its port was taken, and binds it once the port is free', async () => {
    const occupier = net.createServer();
    const port = await listenOnLoopback(occupier);
    const base = makeMachineLayout();
    const layout = { ...base, configuration: { ...base.configuration, signedListenPort: port } };
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const machine = await startSignedMachine({ layout });
      expect(await readSignedListenerStatus(machine)).toMatchObject({ state: 'NOT_SERVING', reason: 'LISTEN_FAILED' });

      await new Promise<void>((resolve) => occupier.close(() => resolve()));
      await pastRetryWait(async () => {
        expect(await readSignedListenerStatus(machine)).toMatchObject({ state: 'OPEN', reason: null });
      });

      expect(machine.doorway.signedListenerAddress()).toEqual({ host: '127.0.0.1', port });
      expect((await carryOperation(machine.target(), SNAPSHOT)).inner?.status).toBe(200);
    } finally {
      vi.useRealTimers();
      occupier.close();
    }
  });

  it.each<[string, unknown, string]>([
    ['with no host', { is_open: true }, 'host_id'],
    ['with a host that is no id', { is_open: true, host_id: '../another' }, 'host_id'],
    ['with an empty host', { is_open: true, host_id: '' }, 'host_id'],
    ['that does not say whether it is open', { host_id: HOST_ID }, 'is_open'],
    ['that says so with a word', { is_open: 'yes', host_id: HOST_ID }, 'is_open'],
    ['with the keys of an owner', { is_open: true, host_id: HOST_ID, owner_public_keys: [] }, 'owner_public_keys'],
    ['with a member it does not take', { is_open: true, host_id: HOST_ID, port: 1990 }, 'port'],
    ['that is a list', [], 'one JSON object'],
  ])('is refused a body %s, and stays as it was', async (_name, body, message) => {
    const machine = await startSignedMachine({ isOpened: false });

    const answer = await machine.operate('machine/web-access', body);

    expect(answer.status).toBe(400);
    expect(answer.body).toMatchObject({ code: 'BAD_REQUEST', detail: null });
    expect((answer.body as { error: string }).error).toContain(message);
    expect(existsSync(statePathOf(machine.layout))).toBe(false);
    expect((await readSignedListenerStatus(machine)).state).toBe('CLOSED');
  });

  it('is changed with POST alone', async () => {
    const machine = await startSignedMachine();

    const answer = await machine.operate('machine/web-access');

    expect(answer).toMatchObject({ status: 400, body: { code: 'BAD_REQUEST' } });
    expect((await readSignedListenerStatus(machine)).state).toBe('OPEN');
  });

  it('reads as closed from a state file that is not one', async () => {
    const layout = makeMachineLayout();
    writeFileSync(statePathOf(layout), '{ not a state');

    const machine = await startSignedMachine({ layout, isOpened: false });

    expect(await readSignedListenerStatus(machine)).toMatchObject({ state: 'CLOSED', host_id: null });
    expect(machine.doorway.signedListenerAddress()).toBeNull();
  });
});

describe('the gateway’s password of a machine no desktop set up', () => {
  function passwordPathOf(layout: MachineLayout): string {
    return join(layout.latchkeyDirectory, 'machine_gateway_password');
  }

  /** A machine as a bake leaves one: it has an address to bind, and no password. */
  async function startBakedMachine(): Promise<SignedMachine> {
    const machine = await startSignedMachine({ isProvisioned: false, isOpened: false });
    const answer = await sendDocument(machine.layout, 'apply-state', { gateway_listen_host: '127.0.0.1' });
    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    expect((await machine.status()).agent_listener).toEqual({ state: 'NOT_SERVING', reason: 'PASSWORD_MISSING' });
    return machine;
  }

  it('is stored on a machine that holds none, whose gateway then serves agents under it', async () => {
    const machine = await startBakedMachine();

    const answer = await machine.operate('machine/gateway-password', { password: GATEWAY_PASSWORD });

    const address = machine.doorway.agentListenerAddress();
    expect(answer).toEqual({ status: 200, body: { agent_listener: { state: 'SERVING', reason: null } } });
    expect(readFileSync(passwordPathOf(machine.layout), 'utf-8').trim()).toBe(GATEWAY_PASSWORD);
    expect(statSync(passwordPathOf(machine.layout)).mode & 0o777).toBe(0o600);
    expect(address).not.toBeNull();
    const admitted = await requestOverTcp('127.0.0.1', address!.port, {
      method: 'GET',
      path: '/',
      headers: { [GATEWAY_PASSWORD_HEADER_NAME]: GATEWAY_PASSWORD },
    });
    const refused = await requestOverTcp('127.0.0.1', address!.port, {
      method: 'GET',
      path: '/',
      headers: { [GATEWAY_PASSWORD_HEADER_NAME]: OTHER_GATEWAY_PASSWORD },
    });
    expect([admitted.status, refused.status]).toEqual([200, 401]);
    expect((await machine.status()).agent_listener).toEqual({ state: 'SERVING', reason: null });
  });

  it('is answered the same when the same password arrives again, and nothing changes', async () => {
    const machine = await startBakedMachine();
    const first = await machine.operate('machine/gateway-password', { password: GATEWAY_PASSWORD });
    const address = machine.doorway.agentListenerAddress();
    const { mtimeMs, ino } = statSync(passwordPathOf(machine.layout));

    const again = await machine.operate('machine/gateway-password', { password: GATEWAY_PASSWORD });

    expect(again).toEqual(first);
    // A gateway that was built again would have been given another port.
    expect(machine.doorway.agentListenerAddress()).toEqual(address);
    expect(statSync(passwordPathOf(machine.layout))).toMatchObject({ mtimeMs, ino });
  });

  it('is refused when the machine holds another, which it keeps', async () => {
    const machine = await startBakedMachine();
    await machine.operate('machine/gateway-password', { password: GATEWAY_PASSWORD });
    const address = machine.doorway.agentListenerAddress();

    const another = await machine.operate('machine/gateway-password', { password: OTHER_GATEWAY_PASSWORD });

    expect(another.status).toBe(409);
    expect(another.body).toEqual({
      code: 'PASSWORD_ALREADY_SET',
      error: "The machine's gateway holds its callers to another password, which is not replaced.",
      detail: null,
    });
    expect(JSON.stringify(another.body)).not.toContain(GATEWAY_PASSWORD);
    expect(readFileSync(passwordPathOf(machine.layout), 'utf-8').trim()).toBe(GATEWAY_PASSWORD);
    expect(machine.doorway.agentListenerAddress()).toEqual(address);
  });

  it('is refused on a machine a desktop gave its password, which the machine keeps', async () => {
    const machine = await startSignedMachine({ isOpened: false });
    const address = machine.doorway.agentListenerAddress();

    const another = await machine.operate('machine/gateway-password', { password: GATEWAY_PASSWORD });

    expect(another).toMatchObject({ status: 409, body: { code: 'PASSWORD_ALREADY_SET' } });
    expect(readFileSync(passwordPathOf(machine.layout), 'utf-8')).toBe(MACHINE_GATEWAY_PASSWORD);
    expect(machine.doorway.agentListenerAddress()).toEqual(address);
  });

  it('is stored on a machine with no address to bind yet, whose status says what it still lacks', async () => {
    const machine = await startSignedMachine({ isProvisioned: false, isOpened: false });

    const answer = await machine.operate('machine/gateway-password', { password: GATEWAY_PASSWORD });

    expect(answer).toEqual({
      status: 200,
      body: { agent_listener: { state: 'NOT_SERVING', reason: 'LISTEN_ADDRESS_MISSING' } },
    });
    expect(readFileSync(passwordPathOf(machine.layout), 'utf-8').trim()).toBe(GATEWAY_PASSWORD);
  });

  it.each<[string, unknown]>([
    ['one of 31 characters', { password: 'a'.repeat(31) }],
    ['one of 257 characters', { password: 'a'.repeat(257) }],
    ['one with a character that is not of the alphabet', { password: `${'a'.repeat(40)} b` }],
    ['one with a line break', { password: `${'a'.repeat(40)}\nb` }],
    ['one that is no text', { password: 12345678901234567890123456789012 }],
    ['none', {}],
    ['a member it does not take', { password: GATEWAY_PASSWORD, listen_host: '0.0.0.0' }],
  ])('is refused a body with %s, and the machine holds none', async (_name, body) => {
    const machine = await startBakedMachine();

    const answer = await machine.operate('machine/gateway-password', body);

    expect(answer).toMatchObject({ status: 400, body: { code: 'BAD_REQUEST' } });
    expect(existsSync(passwordPathOf(machine.layout))).toBe(false);
  });

  it.each([
    ['a'.repeat(32)],
    ['a'.repeat(256)],
    ['abcDEF012+/==abcDEF012+/==abcDEF012+/=='],
    ['abc-DEF_012abc-DEF_012abc-DEF_012'],
  ])('takes the password %s', async (password) => {
    const machine = await startBakedMachine();

    const answer = await machine.operate('machine/gateway-password', { password });

    expect(answer.status).toBe(200);
    expect(readFileSync(passwordPathOf(machine.layout), 'utf-8').trim()).toBe(password);
  });
});

describe('a request whose body is larger than the listener reads unchecked', () => {
  const AUDIENCE = audienceOf(HOST_ID);
  const LARGE_BODY_BYTES = SIGNED_BODY_LIMIT_BYTES + 1;

  interface CarriedCall {
    readonly pathname: string;
    readonly body: unknown;
  }

  /** A signed listener over stand-ins of the test's own for everything a doorway's role gives one. */
  interface StandaloneListener {
    readonly port: number;
    readonly owner: TestSigner;
    /** The 32 bytes of the public half of the key answers are signed with. */
    readonly answerKey: Buffer;
    readonly envelopeKey: EnvelopeKey;
    /** Every operation the listener had carried out, in the order it handed them over. */
    readonly carried: CarriedCall[];
    /** Resolves once the listener has begun to verify `count` requests in all, which is when it reads whose each is. */
    verifying(count: number): Promise<void>;
  }

  async function startListener(): Promise<StandaloneListener> {
    const owner = makeSigner();
    const answerKey = parsePrivateKey(generatePrivateKeyText());
    const envelopeKey = await EnvelopeKey.generate();
    const carried: CarriedCall[] = [];
    let verifiedCount = 0;
    const waiters: (() => void)[] = [];
    const server = closeAfterTest(
      http.createServer(
        createSignedRequestListener({
          logger: createRecordingLogger(),
          envelopeKey,
          nonces: new NonceCache(),
          resolveAudience: (audience) => {
            verifiedCount += 1;
            waiters.splice(0).forEach((wake) => {
              wake();
            });
            return audience === AUDIENCE
              ? { kind: 'ACCEPTED', authorizedKeys: [owner.publicKey], hostId: undefined }
              : { kind: 'WRONG_AUDIENCE' };
          },
          readAnswerKey: () => answerKey,
          reportAnswerKeyUnreadable: () => undefined,
          carryOut: async (call) => {
            const body: unknown = JSON.parse(await call.readBodyText(SIGNED_LARGE_BODY_LIMIT_BYTES));
            carried.push({ pathname: call.pathname, body });
            return { status: 200, body: { is_carried: true } };
          },
        })
      )
    );
    return {
      port: await listenOnLoopback(server),
      owner,
      answerKey: answerKey.publicKey,
      envelopeKey,
      carried,
      verifying: async (count) => {
        while (verifiedCount < count) {
          await new Promise<void>((resolve) => {
            waiters.push(resolve);
          });
        }
      },
    };
  }

  interface SealedOperation {
    readonly sealed: SealedRequest;
    /** The request's body: the envelope as it travels. */
    readonly body: Buffer;
    /** The headers that sign the request, as its owner. */
    readonly headers: SignedRequestHeaders;
  }

  /** One operation, sealed and signed by the listener's owner, whose body holds `fillerBytes` beside `name`. */
  async function sealOperation(listener: StandaloneListener, name: string, fillerBytes: number): Promise<SealedOperation> {
    const sealed = await sealRequest(
      { method: 'POST', path: '/doorway/v1/browser-state/import', body: { name, filler: 'f'.repeat(fillerBytes) } },
      {
        publicKey: listener.envelopeKey.publicKey,
        keyId: listener.envelopeKey.keyId,
        audience: AUDIENCE,
        signerKeyId: listener.owner.keyId,
      }
    );
    const body = Buffer.from(JSON.stringify(sealed.envelope), 'utf-8');
    return {
      sealed,
      body,
      headers: signRequestNow(listener.owner, { method: 'POST', path: SIGNED_ENVELOPE_PATH, audience: AUDIENCE, body }),
    };
  }

  /** An operation whose request is above what the listener reads unchecked. */
  function sealLargeOperation(listener: StandaloneListener, name: string): Promise<SealedOperation> {
    return sealOperation(listener, name, SIGNED_BODY_LIMIT_BYTES);
  }

  interface OpenedRequest {
    /** The listener's answer, once it gives one. */
    readonly answered: Promise<HttpAnswer>;
    /** Send the request's body, which ends the request. */
    sendBody(): void;
    /** Hang up, as a sender that goes away does. */
    hangUp(): void;
  }

  /**
   * Send the headers of a request to the envelope's path and nothing of its
   * body, whose length they state: whatever the listener then answers, it
   * answers with none of the body read.
   */
  function openRequest(port: number, headers: Partial<SignedRequestHeaders>, body: Buffer): OpenedRequest {
    const request = http.request({
      host: '127.0.0.1',
      port,
      agent: false,
      method: 'POST',
      path: SIGNED_ENVELOPE_PATH,
      headers: {
        // A header a test takes away is one the request does not carry.
        ...Object.fromEntries(Object.entries(headers).filter(([, value]) => value !== undefined)),
        'Content-Type': ENVELOPE_CONTENT_TYPE,
        'Content-Length': String(body.length),
      },
    });
    const answered = new Promise<HttpAnswer>((resolve, reject) => {
      request.once('response', (response) => {
        const chunks: Buffer[] = [];
        response.on('data', (chunk: Buffer) => chunks.push(chunk));
        response.once('end', () => {
          resolve({
            status: response.statusCode ?? 0,
            headers: response.headers,
            body: Buffer.concat(chunks).toString('utf-8'),
          });
        });
      });
      // A listener that refuses a request closes the connection its body would have arrived on.
      request.on('error', reject);
    });
    request.flushHeaders();
    return {
      answered,
      sendBody: () => {
        request.end(body);
      },
      hangUp: () => {
        answered.catch(() => undefined);
        request.destroy();
      },
    };
  }

  function faultOf(listener: StandaloneListener, answer: HttpAnswer, headers: Partial<SignedRequestHeaders>) {
    return describeAnswerFault(
      { status: answer.status, body: Buffer.from(answer.body, 'utf-8'), headers: answerHeadersOf(answer) },
      { method: 'POST', path: SIGNED_ENVELOPE_PATH, signatureHeader: headers.Signature ?? '' },
      listener.answerKey,
      Math.floor(Date.now() / 1000)
    );
  }

  it('is read once its headers have verified, and carried out as a smaller one is', async () => {
    const listener = await startListener();
    const operation = await sealLargeOperation(listener, 'large');

    const request = openRequest(listener.port, operation.headers, operation.body);
    await listener.verifying(1);
    const carriedBeforeItsBody = [...listener.carried];
    request.sendBody();
    const answer = await request.answered;

    expect(operation.body.length).toBeGreaterThan(SIGNED_BODY_LIMIT_BYTES);
    expect(carriedBeforeItsBody).toEqual([]);
    expect(answer.status).toBe(200);
    expect(faultOf(listener, answer, operation.headers)).toBeNull();
    expect(operation.sealed.openAnswer(JSON.parse(answer.body))).toEqual({ status: 200, body: { is_carried: true } });
    expect(listener.carried.map((call) => (call.body as { name: string }).name)).toEqual(['large']);
  });

  it('is refused as replayed with none of its body sent, when its headers arrived before on a request still unread', async () => {
    const listener = await startListener();
    const operation = await sealLargeOperation(listener, 'large');

    const first = openRequest(listener.port, operation.headers, operation.body);
    // Nothing of the first body was sent either, so its nonce was claimed from its headers alone.
    await listener.verifying(1);
    const again = await openRequest(listener.port, operation.headers, operation.body).answered;
    first.sendBody();
    const answer = await first.answered;

    expect(again.status).toBe(401);
    expect(JSON.parse(again.body)).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'REPLAYED' });
    expect(faultOf(listener, again, operation.headers)).toBeNull();
    expect(again.headers['connection']).toBe('close');
    expect(answer.status).toBe(200);
    expect(listener.carried).toHaveLength(1);
  });

  it.each<[string, (headers: SignedRequestHeaders, listener: StandaloneListener) => Partial<SignedRequestHeaders>, object]>([
    ['carries no signature', () => ({}), { code: 'SIGNATURE_REFUSED', detail: 'WRONG_AUDIENCE' }],
    [
      'is signed for another audience',
      (_headers, listener) =>
        signRequestNow(listener.owner, { method: 'POST', path: SIGNED_ENVELOPE_PATH, audience: 'vm:host-other' }),
      { code: 'SIGNATURE_REFUSED', detail: 'WRONG_AUDIENCE' },
    ],
    [
      'is signed by a key that may not sign',
      () => signRequestNow(makeSigner(), { method: 'POST', path: SIGNED_ENVELOPE_PATH, audience: AUDIENCE }),
      { code: 'SIGNATURE_REFUSED', detail: 'UNKNOWN_KEY' },
    ],
    [
      'carries a signature input that is not the profile’s',
      (headers) => ({ ...headers, 'Signature-Input': headers['Signature-Input'].replace('imbue-owner-exec', 'other') }),
      { code: 'SIGNATURE_REFUSED', detail: 'MALFORMED' },
    ],
    [
      'was signed an hour ago',
      (_headers, listener) =>
        signRequest(listener.owner, {
          method: 'POST',
          path: SIGNED_ENVELOPE_PATH,
          audience: AUDIENCE,
          body: Buffer.alloc(0),
          created: Math.floor(Date.now() / 1000) - 3600,
        }),
      { code: 'CLOCK_REFUSED' },
    ],
    [
      'names no digest',
      (headers) => ({ ...headers, 'Content-Digest': undefined }),
      { code: 'SIGNATURE_REFUSED', detail: 'BAD_DIGEST' },
    ],
    [
      'was signed for another path',
      (_headers, listener) => signRequestNow(listener.owner, { method: 'POST', path: SIGNED_KEY_PATH, audience: AUDIENCE }),
      { code: 'SIGNATURE_REFUSED', detail: 'BAD_SIGNATURE' },
    ],
  ])('is refused with none of its body sent when it %s', async (_name, change, refusal) => {
    const listener = await startListener();
    const operation = await sealLargeOperation(listener, 'large');
    const headers = change(operation.headers, listener);

    const answer = await openRequest(listener.port, headers, operation.body).answered;
    // The headers the owner did sign are as good as new: the refused request used no nonce up.
    const afterwards = openRequest(listener.port, operation.headers, operation.body);
    afterwards.sendBody();

    expect(answer.status).toBe(401);
    expect(answer.headers['content-type']).toBe(REFUSAL_CONTENT_TYPE);
    expect(answer.headers['connection']).toBe('close');
    expect(JSON.parse(answer.body)).toMatchObject(refusal);
    expect((await afterwards.answered).status).toBe(200);
    expect(listener.carried).toHaveLength(1);
  });

  it('is refused for its digest once its body has arrived, when that is not the body its headers were signed for', async () => {
    const listener = await startListener();
    const operation = await sealLargeOperation(listener, 'large');
    const another = await sealLargeOperation(listener, 'another');

    const swapped = openRequest(listener.port, operation.headers, another.body);
    swapped.sendBody();
    const answer = await swapped.answered;
    // The nonce went with the headers, so the body they were signed for is refused after them.
    const resent = openRequest(listener.port, operation.headers, operation.body);
    const afterwards = await resent.answered;

    expect(another.body.length).toBe(operation.body.length);
    expect(answer.status).toBe(401);
    expect(JSON.parse(answer.body)).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'BAD_DIGEST' });
    expect(faultOf(listener, answer, operation.headers)).toBeNull();
    expect(JSON.parse(afterwards.body)).toMatchObject({ code: 'SIGNATURE_REFUSED', detail: 'REPLAYED' });
    expect(listener.carried).toEqual([]);
  });

  it('is told from one the listener reads unchecked by the length it states, to the byte', async () => {
    const listener = await startListener();
    // Signed for another path and for another body: a request that fails both the digest and the signature.
    const headers = signRequestNow(listener.owner, { method: 'POST', path: SIGNED_KEY_PATH, audience: AUDIENCE });

    const atTheLimit = openRequest(listener.port, headers, Buffer.alloc(SIGNED_BODY_LIMIT_BYTES, 0x61));
    atTheLimit.sendBody();
    const overIt = await openRequest(listener.port, headers, Buffer.alloc(LARGE_BODY_BYTES, 0x61)).answered;

    // A body the listener reads first is held to its digest before the signature, as the profile orders the two.
    expect(JSON.parse((await atTheLimit.answered).body)).toMatchObject({ detail: 'BAD_DIGEST' });
    // A larger one is not read, so the signature is what refuses it.
    expect(JSON.parse(overIt.body)).toMatchObject({ detail: 'BAD_SIGNATURE' });
  });

  it('is refused unread above the largest size the listener reads, though its owner signed it', async () => {
    const listener = await startListener();
    const body = Buffer.alloc(SIGNED_LARGE_BODY_LIMIT_BYTES + 1, 0x61);
    const headers = signRequestNow(listener.owner, { method: 'POST', path: SIGNED_ENVELOPE_PATH, audience: AUDIENCE, body });

    const overIt = await openRequest(listener.port, headers, body).answered;
    const atTheLimit = openRequest(listener.port, headers, body.subarray(1));

    expect(overIt.status).toBe(413);
    expect(JSON.parse(overIt.body)).toMatchObject({ code: 'BODY_TOO_LARGE', detail: null });
    expect(faultOf(listener, overIt, headers)).toBeNull();
    expect(overIt.headers['connection']).toBe('close');
    // One byte less is a body the listener reads, once it has verified the headers: these were never used.
    await listener.verifying(1);
    atTheLimit.sendBody();
    expect(JSON.parse((await atTheLimit.answered).body)).toMatchObject({ detail: 'BAD_DIGEST' });
  });

  it('waits its turn while another such request is read and carried out', async () => {
    const listener = await startListener();
    const held = await sealLargeOperation(listener, 'held');
    const waiting = await sealLargeOperation(listener, 'waiting');
    const small = await sealOperation(listener, 'small', 0);

    const heldRequest = openRequest(listener.port, held.headers, held.body);
    await listener.verifying(1);
    const waitingRequest = openRequest(listener.port, waiting.headers, waiting.body);
    waitingRequest.sendBody();
    await listener.verifying(2);
    // A whole exchange after the second request arrived with all of its body: long enough for it to have been
    // carried out, were it not waiting.
    const smallRequest = openRequest(listener.port, small.headers, small.body);
    smallRequest.sendBody();
    const smallAnswer = await smallRequest.answered;
    const carriedWhileHeld = listener.carried.map((call) => (call.body as { name: string }).name);
    heldRequest.sendBody();
    const answers = await Promise.all([heldRequest.answered, waitingRequest.answered]);

    expect(small.body.length).toBeLessThan(SIGNED_BODY_LIMIT_BYTES);
    expect(smallAnswer.status).toBe(200);
    expect(carriedWhileHeld).toEqual(['small']);
    expect(answers.map((answer) => answer.status)).toEqual([200, 200]);
    expect(listener.carried.map((call) => (call.body as { name: string }).name)).toEqual(['small', 'held', 'waiting']);
  });

  it('gives its turn up when its sender hangs up before its body has arrived', async () => {
    const listener = await startListener();
    const abandoned = await sealLargeOperation(listener, 'abandoned');
    const next = await sealLargeOperation(listener, 'next');

    const abandonedRequest = openRequest(listener.port, abandoned.headers, abandoned.body);
    await listener.verifying(1);
    abandonedRequest.hangUp();
    const nextRequest = openRequest(listener.port, next.headers, next.body);
    nextRequest.sendBody();

    expect((await nextRequest.answered).status).toBe(200);
    expect(listener.carried.map((call) => (call.body as { name: string }).name)).toEqual(['next']);
  });

  it('gives its turn up when its sender hung up while it waited for it', async () => {
    const listener = await startListener();
    const held = await sealLargeOperation(listener, 'held');
    const abandoned = await sealLargeOperation(listener, 'abandoned');
    const next = await sealLargeOperation(listener, 'next');

    const heldRequest = openRequest(listener.port, held.headers, held.body);
    await listener.verifying(1);
    const abandonedRequest = openRequest(listener.port, abandoned.headers, abandoned.body);
    await listener.verifying(2);
    abandonedRequest.hangUp();
    const nextRequest = openRequest(listener.port, next.headers, next.body);
    nextRequest.sendBody();
    await listener.verifying(3);
    heldRequest.sendBody();
    const answers = await Promise.all([heldRequest.answered, nextRequest.answered]);

    expect(answers.map((answer) => answer.status)).toEqual([200, 200]);
    expect(listener.carried.map((call) => (call.body as { name: string }).name)).toEqual(['held', 'next']);
  });
});
