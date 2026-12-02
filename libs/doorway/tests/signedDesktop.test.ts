import { existsSync, mkdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import * as net from 'node:net';
import { join } from 'node:path';

import { beforeEach, describe, expect, it, vi } from 'vitest';

import { readDesktopConfiguration } from '../src/configuration.js';
import { DOORWAY_HOST_HEADER, type MachineSnapshot } from '../src/operations/types.js';
import type { RunningDesktopDoorway } from '../src/running.js';
import { publicKeyLineOf, readPrivateKeyFile } from '../src/signed/sshKeys.js';
import {
  audienceOf,
  REFUSAL_CONTENT_TYPE,
  SIGNED_KEY_PATH,
  type InnerRequest,
  type SignedListenerStatus,
  type SignedRefusal,
} from '../src/signed/types.js';
import type { DoorwayStatus } from '../src/status.js';
import {
  carryOperation,
  exchangeSigned,
  makeSigner,
  readSignedKey,
  readSshFixture,
  type SignedTarget,
  type TestSigner,
} from './signedClient.js';
import {
  DESKTOP_GATEWAY_PASSWORD,
  GATEWAY_PASSWORD_HEADER_NAME,
  GATEWAY_TOKEN_HEADER_NAME,
  listenOnLoopback,
  makeDesktopLayout,
  makeTemporaryDirectory,
  pastRetryWait,
  requestOverTcp,
  sendOperation,
  setDesktopExtensionEnvironmentForTest,
  startDesktop,
  storeBearerToken,
  type DesktopLayout,
  type OperationAnswer,
} from './support.js';

const HOST_ID = 'host-0a41c7';
const OTHER_HOST_ID = 'host-93be02';
const ACCOUNT = 'alice@example.com';
const SNAPSHOT: InnerRequest = { method: 'GET', path: '/doorway/v1/snapshot', body: null };

beforeEach(() => {
  setDesktopExtensionEnvironmentForTest();
});

interface SignedDesktop {
  readonly layout: DesktopLayout;
  readonly doorway: RunningDesktopDoorway;
  readonly answerKeyPath: string;
  /** The 32 bytes of the public half of the key the doorway signs its answers with. */
  readonly answerKey: Buffer;
  /** Send an operation on the owner socket about the host named, or about none when `hostId` is null. */
  operate(hostId: string | null, operationPath: string, body?: unknown): Promise<OperationAnswer>;
  /** Give a host web access for the keys of these owners. */
  open(hostId: string, owners: readonly TestSigner[]): Promise<OperationAnswer>;
  /** How a web client reaches the signed listener for a host, as one of its owners. */
  target(hostId: string, signer: TestSigner, overrides?: Partial<SignedTarget>): SignedTarget;
  status(): Promise<DoorwayStatus>;
}

interface SignedDesktopOptions {
  readonly layout?: DesktopLayout;
  readonly answerKeyPath?: string;
  readonly port?: number;
}

/** A computer's doorway with a signed listener, as its backend starts one. */
async function startSignedDesktop(options: SignedDesktopOptions = {}): Promise<SignedDesktop> {
  const base = options.layout ?? (await makeDesktopLayout());
  const answerKeyPath = options.answerKeyPath ?? join(makeTemporaryDirectory(), 'data', 'doorway_answer_key');
  const layout: DesktopLayout = {
    ...base,
    configuration: { ...base.configuration, signedListener: { port: options.port ?? 0, answerKeyPath } },
  };
  const doorway = await startDesktop(layout.configuration);
  const operate = (hostId: string | null, operationPath: string, body?: unknown): Promise<OperationAnswer> =>
    sendOperation(
      layout.configuration.ownerSocketPath,
      operationPath,
      body,
      hostId === null ? undefined : { [DOORWAY_HOST_HEADER]: hostId }
    );
  // The key of a doorway that has none is one no answer is held to.
  const answerKey: Buffer = readPrivateKeyFile(answerKeyPath)?.publicKey ?? Buffer.alloc(32);
  return {
    layout,
    doorway,
    answerKeyPath,
    answerKey,
    operate,
    open: (hostId, owners) =>
      operate(hostId, 'machine/web-access', {
        is_open: true,
        owner_public_keys: owners.map((owner) => owner.publicKeyLine),
      }),
    target: (hostId, signer, overrides = {}) => {
      const address = doorway.signedListenerAddress();
      if (address === null) {
        throw new Error('The signed listener is not bound.');
      }
      return { port: address.port, audience: audienceOf(hostId), signer, answerKey, ...overrides };
    },
    status: async () => (await operate(null, 'status')).body as DoorwayStatus,
  };
}

function hostDirectoryOf(desktop: SignedDesktop, hostId: string): string {
  return join(desktop.layout.configuration.hostsDirectory, hostId);
}

function statePathOf(desktop: SignedDesktop, hostId: string): string {
  return join(hostDirectoryOf(desktop, hostId), 'web_access.json');
}

async function refusalFor(
  target: SignedTarget
): Promise<{ status: number; fault: string | null; refusal: SignedRefusal }> {
  const exchange = await exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '');
  expect(exchange.answer.headers['content-type']).toBe(REFUSAL_CONTENT_TYPE);
  return {
    status: exchange.answer.status,
    fault: exchange.fault,
    refusal: JSON.parse(exchange.answer.body) as SignedRefusal,
  };
}

describe('the configuration of a computer’s signed listener', () => {
  const environment = {
    LATCHKEY_DIRECTORY: '/home/me/.latchkey',
    LATCHKEY_ENCRYPTION_KEY: 'a-key',
    LATCHKEY_GATEWAY_LISTEN_PASSWORD: 'a-password',
    LATCHKEY_GATEWAY_LISTEN_HOST: '127.0.0.1',
    LATCHKEY_GATEWAY_LISTEN_PORT: '0',
    LATCHKEY_PERMISSIONS_CONFIG: '/home/me/.latchkey/default.json',
    DOORWAY_OWNER_SOCKET_PATH: '/home/me/run/owner.sock',
    DOORWAY_HOSTS_DIRECTORY: '/home/me/.latchkey/hosts',
  };

  it('is absent from a doorway that was started with neither of its variables', () => {
    expect(readDesktopConfiguration(environment).signedListener).toBeNull();
    expect(
      readDesktopConfiguration({ ...environment, DOORWAY_SIGNED_LISTEN_PORT: '', DOORWAY_ANSWER_KEY_PATH: '' })
        .signedListener
    ).toBeNull();
  });

  it('names its port and the file of the key answers are signed with', () => {
    expect(
      readDesktopConfiguration({
        ...environment,
        DOORWAY_SIGNED_LISTEN_PORT: '51990',
        DOORWAY_ANSWER_KEY_PATH: '/home/me/.minds/doorway_answer_key',
      }).signedListener
    ).toEqual({ port: 51990, answerKeyPath: '/home/me/.minds/doorway_answer_key' });
  });

  it.each([
    [{ DOORWAY_SIGNED_LISTEN_PORT: '51990' }, 'together or not at all'],
    [{ DOORWAY_ANSWER_KEY_PATH: '/home/me/.minds/doorway_answer_key' }, 'together or not at all'],
    [{ DOORWAY_SIGNED_LISTEN_PORT: '70000', DOORWAY_ANSWER_KEY_PATH: '/home/me/key' }, 'must hold a port'],
    [{ DOORWAY_SIGNED_LISTEN_PORT: 'a port', DOORWAY_ANSWER_KEY_PATH: '/home/me/key' }, 'whole number'],
    [{ DOORWAY_SIGNED_LISTEN_PORT: '51990', DOORWAY_ANSWER_KEY_PATH: 'key' }, 'absolute path'],
  ])('is refused as %j', (variables, message) => {
    expect(() => readDesktopConfiguration({ ...environment, ...variables })).toThrow(message);
  });
});

describe('a computer’s doorway that was started without a signed listener', () => {
  it('binds none, says it is closed, and serves no operation of the machine group', async () => {
    const layout = await makeDesktopLayout();
    const doorway = await startDesktop(layout.configuration);
    const socketPath = layout.configuration.ownerSocketPath;

    const status = (await sendOperation(socketPath, 'status')).body as DoorwayStatus;
    const webAccess = await sendOperation(
      socketPath,
      'machine/web-access',
      { is_open: false },
      { [DOORWAY_HOST_HEADER]: HOST_ID }
    );

    expect(status.signed_listener).toEqual({ state: 'CLOSED', reason: null, host_id: null, answer_key: null });
    expect(status.operations.filter((name) => name.startsWith('machine.'))).toEqual([]);
    expect(doorway.signedListenerAddress()).toBeNull();
    expect(webAccess.status).toBe(404);
  });
});

describe('the signed listener of a computer', () => {
  it('is bound for as long as the doorway runs, on the host the agent listener binds, with a key the doorway made', async () => {
    const desktop = await startSignedDesktop();

    const status = await desktop.status();

    const expected: SignedListenerStatus = {
      state: 'OPEN',
      reason: null,
      host_id: null,
      answer_key: publicKeyLineOf(desktop.answerKey),
    };
    expect(status.signed_listener).toEqual(expected);
    expect(status.operations).toContain('machine.web-access');
    expect(status.operations).not.toContain('machine.gateway-password');
    expect(desktop.doorway.signedListenerAddress()?.host).toBe(desktop.doorway.agentListenerAddress()?.host);
    expect(desktop.doorway.signedListenerAddress()?.port).not.toBe(desktop.doorway.agentListenerAddress()?.port);
    expect(statSync(desktop.answerKeyPath).mode & 0o777).toBe(0o600);
    expect(readFileSync(desktop.answerKeyPath, 'utf-8')).toMatch(/^-----BEGIN OPENSSH PRIVATE KEY-----\n/);
  });

  it('keeps the key it made across a restart, and its answers verify by the key its status names', async () => {
    const layout = await makeDesktopLayout();
    const first = await startSignedDesktop({ layout });
    await first.doorway.stop();

    const second = await startSignedDesktop({ layout, answerKeyPath: first.answerKeyPath });
    const owner = makeSigner();
    await second.open(HOST_ID, [owner]);
    const exchange = await exchangeSigned(second.target(HOST_ID, owner), 'GET', SIGNED_KEY_PATH, '');

    expect(second.answerKey.equals(first.answerKey)).toBe(true);
    expect((await second.status()).signed_listener.answer_key).toBe(publicKeyLineOf(first.answerKey));
    expect(exchange.answer.status).toBe(200);
    expect(exchange.fault).toBeNull();
  });

  it('writes over no key file it cannot read, and serves no signed request, which its status says', async () => {
    const answerKeyPath = join(makeTemporaryDirectory(), 'doorway_answer_key');
    writeFileSync(answerKeyPath, readSshFixture('host_rsa_key'), { mode: 0o600 });

    const desktop = await startSignedDesktop({ answerKeyPath });

    const status = await desktop.status();
    expect(status.signed_listener).toEqual({
      state: 'NOT_SERVING',
      reason: 'ANSWER_KEY_UNREADABLE',
      host_id: null,
      answer_key: null,
    });
    expect(status.agent_listener).toEqual({ state: 'SERVING', reason: null });
    expect(desktop.doorway.signedListenerAddress()).toBeNull();
    expect(readFileSync(answerKeyPath, 'utf-8')).toBe(
      readSshFixture('host_rsa_key')
    );
  });

  it('says it is not serving as soon as its key can no longer be read, before any request meets it', async () => {
    const desktop = await startSignedDesktop();
    expect(desktop.doorway.signedListenerAddress()).not.toBeNull();
    rmSync(desktop.answerKeyPath);

    expect((await desktop.status()).signed_listener).toEqual({
      state: 'NOT_SERVING',
      reason: 'ANSWER_KEY_UNREADABLE',
      host_id: null,
      answer_key: null,
    });
    await vi.waitFor(
      () => {
        expect(desktop.doorway.signedListenerAddress()).toBeNull();
      },
      { timeout: 10_000, interval: 20 }
    );
  });

  it('tries its port again when it was taken, and binds it once it is free', async () => {
    const occupier = net.createServer();
    const port = await listenOnLoopback(occupier);
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const desktop = await startSignedDesktop({ port });
      expect((await desktop.status()).signed_listener).toMatchObject({ state: 'NOT_SERVING', reason: 'LISTEN_FAILED' });

      await new Promise<void>((resolve) => occupier.close(() => resolve()));
      await pastRetryWait(async () => {
        expect((await desktop.status()).signed_listener).toMatchObject({ state: 'OPEN', reason: null });
      });

      expect(desktop.doorway.signedListenerAddress()).toEqual({ host: '127.0.0.1', port });
    } finally {
      vi.useRealTimers();
      occupier.close();
    }
  });

  it('stops serving when the doorway is stopped', async () => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    await desktop.open(HOST_ID, [owner]);
    const target = desktop.target(HOST_ID, owner);

    await desktop.doorway.stop();

    await expect(exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '')).rejects.toThrow();
    expect(desktop.doorway.signedListenerAddress()).toBeNull();
  });

  it('answers no agent, and serves the two signed paths alone', async () => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    await desktop.open(HOST_ID, [owner]);
    const target = desktop.target(HOST_ID, owner);
    const agentHeaders = {
      [GATEWAY_PASSWORD_HEADER_NAME]: DESKTOP_GATEWAY_PASSWORD,
      [GATEWAY_TOKEN_HEADER_NAME]: desktop.layout.adminToken,
    };

    const asAgent = await requestOverTcp('127.0.0.1', target.port, { method: 'GET', path: '/', headers: agentHeaders });
    const status = await exchangeSigned(target, 'GET', '/doorway/v1/status', '');
    const follow = await exchangeSigned(target, 'GET', '/doorway/v1/requests/follow', '');
    const onTheAgentListener = await exchangeSigned(
      { ...target, port: desktop.doorway.agentListenerAddress()!.port },
      'GET',
      SIGNED_KEY_PATH,
      '',
      { headers: agentHeaders }
    );

    expect(asAgent.status).toBe(404);
    expect([status.answer.status, follow.answer.status]).toEqual([404, 404]);
    expect(status.fault).toBeNull();
    expect(onTheAgentListener.answer.status).toBe(404);
    expect(onTheAgentListener.answer.body).not.toContain('public_key');
  });
});

describe('the web access of a workspace on a computer', () => {
  it('is kept for its host in a file only the user reads, with the keys that may sign for it', async () => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    const second = makeSigner();

    const opened = await desktop.operate(HOST_ID, 'machine/web-access', {
      is_open: true,
      owner_public_keys: [owner.publicKeyLine, `${second.publicKeyLine} a second key`],
    });

    expect(opened).toEqual({ status: 200, body: { signed_listener: (await desktop.status()).signed_listener } });
    expect((opened.body as { signed_listener: SignedListenerStatus }).signed_listener).toMatchObject({
      state: 'OPEN',
      host_id: null,
    });
    expect(JSON.parse(readFileSync(statePathOf(desktop, HOST_ID), 'utf-8'))).toEqual({
      is_open: true,
      owner_public_keys: [owner.publicKeyLine, `${second.publicKeyLine} a second key`],
    });
    expect(statSync(statePathOf(desktop, HOST_ID)).mode & 0o777).toBe(0o600);
    expect(existsSync(statePathOf(desktop, OTHER_HOST_ID))).toBe(false);
    for (const signer of [owner, second]) {
      expect((await carryOperation(desktop.target(HOST_ID, signer), SNAPSHOT)).inner?.status).toBe(200);
    }
  });

  it('changes nothing when it is given a second time', async () => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    const first = await desktop.open(HOST_ID, [owner]);
    const address = desktop.doorway.signedListenerAddress();
    const { mtimeMs, ino } = statSync(statePathOf(desktop, HOST_ID));

    const again = await desktop.open(HOST_ID, [owner]);

    expect(again).toEqual(first);
    expect(desktop.doorway.signedListenerAddress()).toEqual(address);
    expect(statSync(statePathOf(desktop, HOST_ID))).toMatchObject({ mtimeMs, ino });
  });

  it('is taken with the keys, and the listener stays bound for the other workspaces', async () => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    const otherOwner = makeSigner();
    await desktop.open(HOST_ID, [owner]);
    await desktop.open(OTHER_HOST_ID, [otherOwner]);

    const closed = await desktop.operate(HOST_ID, 'machine/web-access', { is_open: false });
    const again = await desktop.operate(HOST_ID, 'machine/web-access', { is_open: false });

    expect(closed.status).toBe(200);
    expect(again).toEqual(closed);
    expect((closed.body as { signed_listener: SignedListenerStatus }).signed_listener.state).toBe('OPEN');
    expect(JSON.parse(readFileSync(statePathOf(desktop, HOST_ID), 'utf-8'))).toEqual({
      is_open: false,
      owner_public_keys: [],
    });
    expect((await refusalFor(desktop.target(HOST_ID, owner))).refusal.code).toBe('WEB_ACCESS_CLOSED');
    expect((await carryOperation(desktop.target(OTHER_HOST_ID, otherOwner), SNAPSHOT)).inner?.status).toBe(200);
  });

  it.each<[string, (owner: TestSigner) => unknown, string]>([
    [
      'that names a host',
      (owner) => ({ is_open: true, host_id: HOST_ID, owner_public_keys: [owner.publicKeyLine] }),
      'host_id',
    ],
    ['that is open for no key', () => ({ is_open: true }), 'owner_public_keys'],
    ['that is open for an empty list of keys', () => ({ is_open: true, owner_public_keys: [] }), 'owner_public_keys'],
    [
      'whose keys are no list',
      (owner) => ({ is_open: true, owner_public_keys: owner.publicKeyLine }),
      'owner_public_keys',
    ],
    [
      'with a key that has an option before it',
      (owner) => ({ is_open: true, owner_public_keys: [`restrict ${owner.publicKeyLine}`] }),
      'owner_public_keys',
    ],
    [
      'with an RSA key',
      () => ({
        is_open: true,
        owner_public_keys: [readSshFixture('host_rsa_key.pub').trim()],
      }),
      'owner_public_keys',
    ],
    [
      'with two keys on the lines of one',
      (owner) => ({ is_open: true, owner_public_keys: [`${owner.publicKeyLine}\n${makeSigner().publicKeyLine}`] }),
      'owner_public_keys',
    ],
    [
      'that is closed with a key that is none',
      () => ({ is_open: false, owner_public_keys: ['not a key'] }),
      'owner_public_keys',
    ],
    ['that does not say whether it is open', (owner) => ({ owner_public_keys: [owner.publicKeyLine] }), 'is_open'],
    [
      'with a member it does not take',
      (owner) => ({ is_open: true, owner_public_keys: [owner.publicKeyLine], port: 1 }),
      'port',
    ],
  ])('is refused a body %s, and nothing is written', async (_name, bodyOf, message) => {
    const desktop = await startSignedDesktop();

    const answer = await desktop.operate(HOST_ID, 'machine/web-access', bodyOf(makeSigner()));

    expect(answer.status).toBe(400);
    expect(answer.body).toMatchObject({ code: 'BAD_REQUEST', detail: null });
    expect((answer.body as { error: string }).error).toContain(message);
    expect(existsSync(statePathOf(desktop, HOST_ID))).toBe(false);
  });

  it('is refused for a request that names no host, and for a host that has a machine of its own', async () => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    mkdirSync(hostDirectoryOf(desktop, OTHER_HOST_ID), { recursive: true });
    writeFileSync(
      join(hostDirectoryOf(desktop, OTHER_HOST_ID), 'machine_encryption_key'),
      'the key of a remote machine\n'
    );
    const body = { is_open: true, owner_public_keys: [owner.publicKeyLine] };

    const withNoHost = await desktop.operate(null, 'machine/web-access', body);
    const withAMachine = await desktop.operate(OTHER_HOST_ID, 'machine/web-access', body);
    const password = await desktop.operate(HOST_ID, 'machine/gateway-password', { password: 'a'.repeat(40) });

    expect(withNoHost).toMatchObject({ status: 400, body: { code: 'BAD_REQUEST' } });
    expect(withAMachine).toMatchObject({ status: 409, body: { code: 'NOT_THIS_MACHINE' } });
    expect(existsSync(statePathOf(desktop, OTHER_HOST_ID))).toBe(false);
    expect(password.status).toBe(404);
  });
});

describe('a request the signed listener of a computer is sent', () => {
  it('is refused for a workspace that was never given web access, in a refusal the answer key signed', async () => {
    const desktop = await startSignedDesktop();

    const { status, fault, refusal } = await refusalFor(desktop.target(HOST_ID, makeSigner()));

    expect(status).toBe(403);
    expect(fault).toBeNull();
    expect(refusal).toEqual({
      code: 'WEB_ACCESS_CLOSED',
      error: 'The workspace the request is for has no web access.',
      detail: null,
    });
    expect(existsSync(hostDirectoryOf(desktop, HOST_ID))).toBe(false);
  });

  it('is answered by the state of its host as the file holds it when the request arrives', async () => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    const later = makeSigner();
    await desktop.open(HOST_ID, [owner]);
    const statePath = statePathOf(desktop, HOST_ID);

    const whileOpen = await exchangeSigned(desktop.target(HOST_ID, owner), 'GET', SIGNED_KEY_PATH, '');
    writeFileSync(statePath, JSON.stringify({ is_open: false, owner_public_keys: [owner.publicKeyLine] }));
    const whileClosed = await refusalFor(desktop.target(HOST_ID, owner));
    writeFileSync(statePath, JSON.stringify({ is_open: true, owner_public_keys: [later.publicKeyLine] }));
    const byTheFirstKey = await refusalFor(desktop.target(HOST_ID, owner));
    const byTheLaterKey = await exchangeSigned(desktop.target(HOST_ID, later), 'GET', SIGNED_KEY_PATH, '');
    writeFileSync(statePath, '{ not a state');
    const whileUnreadable = await refusalFor(desktop.target(HOST_ID, later));

    expect(whileOpen.answer.status).toBe(200);
    expect(whileClosed).toMatchObject({ status: 403, fault: null, refusal: { code: 'WEB_ACCESS_CLOSED' } });
    expect(byTheFirstKey).toMatchObject({
      status: 401,
      fault: null,
      refusal: { code: 'SIGNATURE_REFUSED', detail: 'UNKNOWN_KEY' },
    });
    expect(byTheLaterKey.answer.status).toBe(200);
    expect(whileUnreadable.refusal.code).toBe('WEB_ACCESS_CLOSED');
  });

  it('is accepted again after the doorway is started again, from the state its host kept', async () => {
    const layout = await makeDesktopLayout();
    const first = await startSignedDesktop({ layout });
    const owner = makeSigner();
    await first.open(HOST_ID, [owner]);
    const firstKey = await readSignedKey(first.target(HOST_ID, owner));
    await first.doorway.stop();

    const second = await startSignedDesktop({ layout, answerKeyPath: first.answerKeyPath });
    const withTheOldKey = await carryOperation(second.target(HOST_ID, owner), SNAPSHOT, firstKey);
    const withTheNewKey = await carryOperation(second.target(HOST_ID, owner), SNAPSHOT, withTheOldKey.refusal?.key);

    expect(withTheOldKey.outerStatus).toBe(409);
    expect(withTheOldKey.refusal?.code).toBe('KEY_UNKNOWN');
    expect(withTheNewKey.fault).toBeNull();
    expect(withTheNewKey.inner?.status).toBe(200);
  });

  it('is refused when a key in its host’s state has an option before it, or is no Ed25519 key', async () => {
    const desktop = await startSignedDesktop();
    const confined = makeSigner();
    const owner = makeSigner();
    mkdirSync(hostDirectoryOf(desktop, HOST_ID), { recursive: true });
    writeFileSync(
      statePathOf(desktop, HOST_ID),
      JSON.stringify({
        is_open: true,
        owner_public_keys: [
          `restrict ${confined.publicKeyLine}`,
          readSshFixture('host_rsa_key.pub').trim(),
          `${owner.publicKeyLine}\n${confined.publicKeyLine}`,
        ],
      })
    );

    for (const signer of [confined, owner]) {
      expect(await refusalFor(desktop.target(HOST_ID, signer))).toMatchObject({
        status: 401,
        refusal: { code: 'SIGNATURE_REFUSED', detail: 'UNKNOWN_KEY' },
      });
    }
  });

  it('is refused when it is signed by the owner of another workspace', async () => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    const otherOwner = makeSigner();
    await desktop.open(HOST_ID, [owner]);
    await desktop.open(OTHER_HOST_ID, [otherOwner]);

    const refused = await refusalFor(desktop.target(HOST_ID, otherOwner));
    const accepted = await exchangeSigned(desktop.target(OTHER_HOST_ID, otherOwner), 'GET', SIGNED_KEY_PATH, '');

    expect(refused).toMatchObject({
      status: 401,
      fault: null,
      refusal: { code: 'SIGNATURE_REFUSED', detail: 'UNKNOWN_KEY' },
    });
    expect(accepted.answer.status).toBe(200);
  });

  it.each([
    ['names no host', 'vm:'],
    ['names a host that is no id', 'vm:../host-0a41c7'],
    ['names a host with a path in it', 'vm:hosts/host-0a41c7'],
    ['names a host no file could be named for', `vm:${'h'.repeat(256)}`],
    ['is a container’s', `container:${HOST_ID}`],
    ['is a host’s id alone', HOST_ID],
  ])('is refused when its audience %s', async (_name, audience) => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    await desktop.open(HOST_ID, [owner]);

    const refused = await refusalFor(desktop.target(HOST_ID, owner, { audience }));

    expect(refused).toMatchObject({
      status: 401,
      fault: null,
      refusal: { code: 'SIGNATURE_REFUSED', detail: 'WRONG_AUDIENCE' },
    });
  });

  it.each([
    ['the key of its machine', 'machine_encryption_key', 'the key of a remote machine\n'],
    ['the marker of a machine this computer leaves alone', 'machine_newer', ''],
  ])('is refused for a host that has a machine of its own, recorded by %s', async (_name, fileName, content) => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    await desktop.open(HOST_ID, [owner]);
    writeFileSync(join(hostDirectoryOf(desktop, HOST_ID), fileName), content);

    const refused = await refusalFor(desktop.target(HOST_ID, owner));

    expect(refused).toMatchObject({
      status: 401,
      fault: null,
      refusal: { code: 'SIGNATURE_REFUSED', detail: 'WRONG_AUDIENCE' },
    });
  });

  it('is carried out for the host its audience names, as the owner socket carries one out for the host its header names', async () => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    const otherOwner = makeSigner();
    await desktop.open(HOST_ID, [owner]);
    await desktop.open(OTHER_HOST_ID, [otherOwner]);
    const { latchkeyDirectory, encryptionKey } = desktop.layout.configuration;
    await storeBearerToken(latchkeyDirectory, encryptionKey, 'slack', ACCOUNT, 'token-27751');
    const key = await readSignedKey(desktop.target(HOST_ID, owner));

    const granted = await carryOperation(
      desktop.target(HOST_ID, owner),
      {
        method: 'POST',
        path: '/doorway/v1/policy/grant',
        body: { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] },
      },
      key
    );
    const read = await carryOperation(desktop.target(HOST_ID, owner), SNAPSHOT, key);
    const readOfTheOther = await carryOperation(desktop.target(OTHER_HOST_ID, otherOwner), SNAPSHOT, key);
    const status = await carryOperation(
      desktop.target(HOST_ID, owner),
      { method: 'GET', path: '/doorway/v1/status', body: null },
      key
    );

    const grants = [{ scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] }];
    expect(granted.inner?.status).toBe(200);
    expect((granted.inner?.body as { snapshot: MachineSnapshot }).snapshot.grants).toEqual(grants);
    expect(read.inner).toEqual(await desktop.operate(HOST_ID, 'snapshot'));
    expect((read.inner?.body as MachineSnapshot).grants).toEqual(grants);
    expect(readOfTheOther.inner).toEqual(await desktop.operate(OTHER_HOST_ID, 'snapshot'));
    expect((readOfTheOther.inner?.body as MachineSnapshot).grants).toEqual([]);
    expect(existsSync(join(hostDirectoryOf(desktop, HOST_ID), 'latchkey_permissions.json'))).toBe(true);
    expect(existsSync(join(hostDirectoryOf(desktop, OTHER_HOST_ID), 'latchkey_permissions.json'))).toBe(false);
    expect(status.inner).toEqual(await desktop.operate(null, 'status'));
    expect((status.inner?.body as DoorwayStatus).role).toBe('desktop');
  });

  it.each([
    ['the giving of web access', 'POST', '/doorway/v1/machine/web-access'],
    ['the gateway’s password', 'POST', '/doorway/v1/machine/gateway-password'],
    ['the stream of request changes', 'GET', '/doorway/v1/requests/follow'],
    ['the list of desktops', 'GET', '/doorway/v1/devices'],
    ['the update of a doorway, which no computer serves', 'GET', '/doorway/v1/update'],
  ] as const)('carries no inner request for %s', async (_name, method, path) => {
    const desktop = await startSignedDesktop();
    const owner = makeSigner();
    await desktop.open(HOST_ID, [owner]);
    const stateBefore = readFileSync(statePathOf(desktop, HOST_ID), 'utf-8');

    const carried = await carryOperation(desktop.target(HOST_ID, owner), {
      method,
      path,
      body: method === 'POST' ? { is_open: true, owner_public_keys: [makeSigner().publicKeyLine] } : null,
    });

    expect(carried.outerStatus).toBe(200);
    expect(carried.fault).toBeNull();
    expect(carried.inner).toMatchObject({ status: 404, body: { code: 'NOT_FOUND' } });
    expect(readFileSync(statePathOf(desktop, HOST_ID), 'utf-8')).toBe(stateBefore);
  });
});
