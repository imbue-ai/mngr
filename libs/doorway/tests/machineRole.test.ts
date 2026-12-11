import { execFileSync } from 'node:child_process';
import {
  chmodSync,
  existsSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import * as http from 'node:http';
import * as net from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { EncryptedStorage, generateKey } from 'latchkey';
import { describe, expect, it, vi } from 'vitest';

import { GATEWAY_STOP_DEADLINE_MILLISECONDS } from '../src/gateway.js';
import type { Logger } from '../src/logging.js';
import { readPolicyFingerprint } from '../src/machine/files.js';
import { OPERATION_NAMES } from '../src/operations/types.js';
import { SerialQueue } from '../src/serialQueue.js';
import { publicKeyLineOf, readPrivateKeyFile } from '../src/signed/sshKeys.js';
import type { DoorwayStatus } from '../src/status.js';
import {
  createRecordingLogger,
  holdLatchkeyCommands,
  installStandInPlugin,
  listenOnLoopback,
  makeMachineLayout,
  makeTemporaryDirectory,
  pastRetryWait,
  requestOverSocket,
  requestOverTcp,
  sendDocument,
  sendOperation,
  startMachine,
  storeBearerToken,
  writeMachineFile,
  type MachineLayout,
} from './support.js';

const PASSWORD = 'machine-password-83617';
const PASSWORD_HEADER = 'X-Latchkey-Gateway-Password';

async function readStatus(layout: MachineLayout): Promise<DoorwayStatus> {
  const answer = await requestOverSocket(layout.configuration.ownerSocketPath, {
    method: 'GET',
    path: '/doorway/v1/status',
  });
  expect(answer.status).toBe(200);
  return JSON.parse(answer.body) as DoorwayStatus;
}

/** A machine that a desktop's first pass has reached: it has its password and an address to bind. */
async function startProvisionedMachine(layout: MachineLayout, logger: Logger = createRecordingLogger()) {
  const doorway = await startMachine(layout, logger);
  const answer = await sendDocument(layout, 'apply-state', {
    listen_password: PASSWORD,
    gateway_listen_host: '127.0.0.1',
    restart_gateway: '1',
  });
  expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
  return doorway;
}

function readMachineFile(layout: MachineLayout, name: string): string {
  return readFileSync(join(layout.latchkeyDirectory, name), 'utf-8');
}

/**
 * Announce a desktop to a machine that takes whatever the machine forwards to
 * it and answers only when the test says so. The caller closes it.
 */
async function announceDesktopThatHoldsItsAnswers(layout: MachineLayout) {
  const heldAnswers: http.ServerResponse[] = [];
  let reportHeld: () => void = () => undefined;
  const isRequestHeld = new Promise<void>((resolve) => {
    reportHeld = resolve;
  });
  const desktop = http.createServer((_request, response) => {
    heldAnswers.push(response);
    reportHeld();
  });
  const close = (): void => {
    desktop.close();
    desktop.closeAllConnections();
  };
  const desktopPort = await listenOnLoopback(desktop);
  try {
    await sendDocument(layout, 'announce-device', {
      device_id: 'host-3f9c',
      device_record_json: JSON.stringify({
        device_id: 'host-3f9c',
        hostname: 'laptop.local',
        port: desktopPort,
        gateway_password: 'desktop-password-40172',
        permissions_override: 'desktop-token',
      }),
    });
  } catch (error) {
    close();
    throw error;
  }
  return {
    /** Resolves once the desktop holds a request. */
    isRequestHeld,
    answerHeldRequests: (): void => {
      for (const heldAnswer of heldAnswers.splice(0)) {
        heldAnswer.writeHead(204).end();
      }
    },
    close,
  };
}

describe('a machine that is new', () => {
  it('creates its key and the key it signs answers with, and serves no agent until it has a password', async () => {
    const layout = makeMachineLayout();

    await startMachine(layout);

    expect(readMachineFile(layout, 'machine_encryption_key').trim()).toMatch(/^[A-Za-z0-9+/]{43}=$/);
    expect(statSync(join(layout.latchkeyDirectory, 'machine_encryption_key')).mode & 0o777).toBe(0o600);
    const status = await readStatus(layout);
    expect(status.role).toBe('machine');
    expect(status.agent_listener).toEqual({ state: 'NOT_SERVING', reason: 'PASSWORD_MISSING' });
    expect(status.credential_store).toBe('ABSENT');
    expect(status.operations).toEqual([...OPERATION_NAMES]);
    expect(status.signed_listener).toEqual({
      state: 'CLOSED',
      reason: null,
      host_id: null,
      answer_key: publicKeyLineOf(readPrivateKeyFile(layout.configuration.answerKeyPath)!.publicKey),
    });
  });

  it('keeps the key it has across a restart', async () => {
    const layout = makeMachineLayout();
    const first = await startMachine(layout);
    const key = readMachineFile(layout, 'machine_encryption_key');
    await first.stop();

    await startMachine(layout);

    expect(readMachineFile(layout, 'machine_encryption_key')).toBe(key);
  });

  it('writes what this package keeps in latchkey’s config as it starts, beside what the config held', async () => {
    const fresh = makeMachineLayout();
    const kept = makeMachineLayout();
    writeMachineFile(
      kept,
      'config.json',
      JSON.stringify({
        browser: { kept: true },
        settings: { hideBuiltinServices: ['linear'] },
        registeredServices: { 'my-gitlab': { baseApiUrl: 'https://gitlab.internal/' } },
      })
    );

    await startMachine(fresh);
    await startMachine(kept);

    const freshConfig = JSON.parse(readMachineFile(fresh, 'config.json')) as Record<string, unknown>;
    expect(freshConfig).toEqual({
      settings: { hideBuiltinServices: ['notion', 'google-chat'] },
      registeredServices: { 'claude-ai': expect.objectContaining({ baseApiUrl: 'https://claude.ai/' }) as unknown },
    });
    expect(JSON.parse(readMachineFile(kept, 'config.json'))).toEqual({
      browser: { kept: true },
      settings: { hideBuiltinServices: ['linear', 'notion', 'google-chat'] },
      registeredServices: {
        'my-gitlab': { baseApiUrl: 'https://gitlab.internal/' },
        ...(freshConfig['registeredServices'] as Record<string, unknown>),
      },
    });
  });

  it('starts over a config it cannot read as one, and leaves it as it is', async () => {
    const layout = makeMachineLayout();
    writeMachineFile(layout, 'config.json', '{ not a config');

    await startMachine(layout);

    expect(readMachineFile(layout, 'config.json')).toBe('{ not a config');
    expect((await readStatus(layout)).role).toBe('machine');
  });

  it('creates no key on a machine that holds a credential store without one', async () => {
    const layout = makeMachineLayout();
    writeMachineFile(layout, 'credentials.json.enc', 'a store whose key was lost');

    await startMachine(layout);

    expect(existsSync(join(layout.latchkeyDirectory, 'machine_encryption_key'))).toBe(false);
    const status = await readStatus(layout);
    expect(status.agent_listener).toEqual({ state: 'NOT_SERVING', reason: 'KEY_MISSING' });
    expect(status.credential_store).toBe('KEY_MISSING');
  });

  it('opens its owner socket to its owner only', async () => {
    const layout = makeMachineLayout();

    await startMachine(layout);

    expect(statSync(layout.configuration.ownerSocketPath).mode & 0o777).toBe(0o600);
  });

  it('reports the generation its file holds', async () => {
    const layout = makeMachineLayout();
    writeFileSync(layout.configuration.generationFilePath, '2\n');

    await startMachine(layout);

    expect((await readStatus(layout)).generation).toBe(2);
  });
});

/**
 * Whether the temporary directory is kept in memory, asked of the system and not of the doorway, so that a doorway
 * which took every directory for a RAM-backed one fails the test of the refusal and does not skip it.
 */
function isTemporaryDirectoryKeptInMemory(): boolean {
  if (process.platform !== 'linux') {
    return false;
  }
  const filesystemType = execFileSync('stat', ['-f', '-c', '%T', tmpdir()]).toString('utf-8').trim();
  return filesystemType === 'tmpfs' || filesystemType === 'ramfs';
}

describe('a machine whose runtime directory would outlive a boot', () => {
  // The machines of these tests live under the temporary directory, which on some computers is itself kept in
  // memory: there the refusal cannot be produced.
  it.skipIf(isTemporaryDirectoryKeptInMemory())('does not start, and says the directory is not RAM-backed', async () => {
    const layout = makeMachineLayout();
    const configuration = { ...layout.configuration, isRamBackedRuntimeDirectoryRequired: true };

    await expect(startMachine({ ...layout, configuration })).rejects.toThrow(
      `Refusing to keep the connected desktops' secrets in ${configuration.runtimeDirectory}`
    );
    expect(existsSync(configuration.ownerSocketPath)).toBe(false);
  });
});

describe('a machine whose runtime directory does not outlive a boot', () => {
  // Linux keeps this directory in memory. The condition does not ask the doorway whether it is, so that a
  // doorway which stopped telling fails the test and does not skip it.
  const ramBackedDirectory = '/dev/shm';

  it.skipIf(process.platform !== 'linux' || !existsSync(ramBackedDirectory))(
    'starts as its unit starts it, with both of its directories required to be RAM-backed',
    async () => {
      const layout = makeMachineLayout();
      const runtimeDirectory = join(makeTemporaryDirectory(ramBackedDirectory), 'run');
      const configuration = {
        ...layout.configuration,
        runtimeDirectory,
        devicesDirectory: join(runtimeDirectory, 'devices'),
        isRamBackedRuntimeDirectoryRequired: true,
      };

      await startMachine({ ...layout, configuration });

      expect((await readStatus({ ...layout, configuration })).role).toBe('machine');
      expect(statSync(configuration.runtimeDirectory).isDirectory()).toBe(true);
      expect(statSync(configuration.devicesDirectory).isDirectory()).toBe(true);
    }
  );
});

describe('a machine whose gateway cannot be built', () => {
  it('goes on serving its owner side when a file it needs cannot be written, and says so in its status', async () => {
    const layout = makeProvisionedLayout();
    // The rules file the doorway creates for a machine that has none, where it cannot be created.
    symlinkSync(join(layout.root, 'no-such-directory', 'rules.json'), join(layout.latchkeyDirectory, 'proxyRules.json'));

    await startMachine(layout);

    expect((await readStatus(layout)).agent_listener).toEqual({ state: 'NOT_SERVING', reason: 'UNEXPECTED_ERROR' });
  });

  it('applies a document all the same, and fails only one that asks for the gateway to be rebuilt', async () => {
    const layout = makeProvisionedLayout();
    symlinkSync(join(layout.root, 'no-such-directory', 'rules.json'), join(layout.latchkeyDirectory, 'proxyRules.json'));
    await startMachine(layout);

    const applied = await sendDocument(layout, 'apply-state', { gateway_listen_host: '127.0.0.2' });

    expect(applied.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    expect(readMachineFile(layout, 'gateway.conf')).toBe("LK_GATEWAY_LISTEN_HOST='127.0.0.2'\n");
    expect((await readStatus(layout)).agent_listener).toEqual({ state: 'NOT_SERVING', reason: 'UNEXPECTED_ERROR' });

    const rebuilt = await sendDocument(layout, 'apply-state', { restart_gateway: '1' });

    expect(rebuilt.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect(rebuilt.explanation.join('\n')).toContain('the gateway could not be rebuilt');
  });

  it('answers its status when its plugins cannot be listed', async () => {
    const layout = makeProvisionedLayout();
    // Where latchkey keeps its plugins, as a file: it cannot be listed.
    writeMachineFile(layout, 'plugins', 'not a directory');

    await startMachine(layout);

    const status = await readStatus(layout);
    expect(status.agent_listener).toEqual({ state: 'NOT_SERVING', reason: 'UNEXPECTED_ERROR' });
    expect(status.plugins).toEqual([]);
  });
});

/** A machine that holds a password and an address to bind before its doorway starts. */
function makeProvisionedLayout(): MachineLayout {
  const layout = makeMachineLayout();
  writeMachineFile(layout, 'machine_gateway_password', `${PASSWORD}\n`);
  writeMachineFile(layout, 'gateway.conf', "LK_GATEWAY_LISTEN_HOST='127.0.0.1'\n");
  return layout;
}

describe('what keeps a machine from serving agents', () => {
  it.each([
    {
      name: 'no address to bind',
      prepare: (layout: MachineLayout) => {
        rmSync(join(layout.latchkeyDirectory, 'gateway.conf'));
        return layout;
      },
      reason: 'LISTEN_ADDRESS_MISSING',
      credentialStore: 'ABSENT',
    },
    {
      name: 'a credential store readable by others',
      prepare: (layout: MachineLayout) => {
        writeMachineFile(layout, 'machine_encryption_key', `${generateKey()}\n`);
        writeMachineFile(layout, 'credentials.json.enc', 'a store');
        chmodSync(join(layout.latchkeyDirectory, 'credentials.json.enc'), 0o644);
        return layout;
      },
      reason: 'INSECURE_FILE_PERMISSIONS',
      credentialStore: 'UNREADABLE',
    },
    {
      name: 'a credential store latchkey cannot read',
      prepare: (layout: MachineLayout) => {
        writeMachineFile(layout, 'machine_encryption_key', `${generateKey()}\n`);
        writeMachineFile(layout, 'credentials.json.enc', 'not a store');
        return layout;
      },
      reason: 'STORE_UNREADABLE',
      credentialStore: 'UNREADABLE',
    },
    {
      name: 'a directory in a data format newer than this latchkey reads',
      prepare: (layout: MachineLayout) => {
        writeMachineFile(layout, 'machine_encryption_key', `${generateKey()}\n`);
        // Latchkey reads the stamp only of a directory that holds a store, and stamps one that holds none itself.
        writeMachineFile(layout, 'credentials.json.enc', 'a store');
        writeMachineFile(layout, 'data-format-version', '999');
        return layout;
      },
      reason: 'DATA_FORMAT_UNSUPPORTED',
      credentialStore: 'UNREADABLE',
    },
    {
      name: 'a curl that is not there',
      prepare: (layout: MachineLayout) => ({
        ...layout,
        configuration: {
          ...layout.configuration,
          latchkeyVariables: { LATCHKEY_CURL: join(layout.root, 'no-such-curl') },
        },
      }),
      reason: 'CURL_NOT_FOUND',
      credentialStore: 'ABSENT',
    },
  ])('$name: the owner side serves, and the status names $reason', async ({ prepare, reason, credentialStore }) => {
    const layout = prepare(makeProvisionedLayout());

    await startMachine(layout);

    const status = await readStatus(layout);
    expect(status.agent_listener).toEqual({ state: 'NOT_SERVING', reason });
    expect(status.credential_store).toBe(credentialStore);
  });

  it('tries its agent listener again when its port was taken, and binds it once the port is free', async () => {
    const occupier = net.createServer();
    const port = await listenOnLoopback(occupier);
    const base = makeProvisionedLayout();
    const layout = { ...base, configuration: { ...base.configuration, agentListenPort: port } };
    // Only the wait before the retry is faked: every request below is a real one.
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const doorway = await startMachine(layout);
      expect((await readStatus(layout)).agent_listener).toEqual({ state: 'NOT_SERVING', reason: 'LISTEN_FAILED' });

      await new Promise<void>((resolve) => occupier.close(() => resolve()));
      await pastRetryWait(async () => {
        expect((await readStatus(layout)).agent_listener).toEqual({ state: 'SERVING', reason: null });
      });

      expect(doorway.agentListenerAddress()).toEqual({ host: '127.0.0.1', port });
    } finally {
      vi.useRealTimers();
      occupier.close();
    }
  });
});

describe('a machine a desktop has provisioned', () => {
  it('serves agents under its password, and refuses a request without it', async () => {
    const layout = makeMachineLayout();
    const doorway = await startProvisionedMachine(layout);
    const address = doorway.agentListenerAddress();
    expect(address).not.toBeNull();

    const admitted = await requestOverTcp('127.0.0.1', address!.port, {
      method: 'GET',
      path: '/',
      headers: { [PASSWORD_HEADER]: PASSWORD },
    });
    const refused = await requestOverTcp('127.0.0.1', address!.port, { method: 'GET', path: '/' });

    expect(admitted.status).toBe(200);
    expect(refused.status).toBe(401);
    expect((await readStatus(layout)).agent_listener).toEqual({ state: 'SERVING', reason: null });
    expect(readMachineFile(layout, 'gateway.conf')).toBe("LK_GATEWAY_LISTEN_HOST='127.0.0.1'\n");
    expect(readMachineFile(layout, 'proxyRules.json')).toBe('{}\n');
  });

  it('reports a store its key opens as readable, whatever plugin a credential in it needs', async () => {
    const layout = makeMachineLayout();
    await startProvisionedMachine(layout);
    const machineKey = readMachineFile(layout, 'machine_encryption_key').trim();
    await storeBearerToken(layout.latchkeyDirectory, machineKey, 'slack', 'work', 'xoxb-kept-60233');
    // A credential of a type only a plugin defines, as the store holds it once that plugin is set aside.
    const storePath = join(layout.latchkeyDirectory, 'credentials.json.enc');
    const storage = new EncryptedStorage(machineKey);
    const stored = JSON.parse(storage.readFile(storePath) ?? '') as { credentials: Record<string, unknown> };
    stored.credentials['garmin'] = { default: { objectType: 'credentialsOfAPlugin51873' } };
    storage.writeFile(storePath, JSON.stringify(stored));

    expect((await readStatus(layout)).credential_store).toBe('READABLE');
  });

  it('serves agents under a key that does not open its store, and says the store is unreadable', async () => {
    const layout = makeProvisionedLayout();
    await storeBearerToken(layout.latchkeyDirectory, generateKey(), 'slack', 'work', 'xoxb-sealed-28461');
    writeMachineFile(layout, 'machine_encryption_key', `${generateKey()}\n`);

    await startMachine(layout);

    const status = await readStatus(layout);
    expect(status.agent_listener).toEqual({ state: 'SERVING', reason: null });
    expect(status.credential_store).toBe('UNREADABLE');
  });

  it('answers no owner route on its agent listener', async () => {
    const layout = makeMachineLayout();
    writeMachineFile(layout, 'permissions.json', JSON.stringify({ rules: [{ any: ['any'] }] }));
    const doorway = await startProvisionedMachine(layout);
    const address = doorway.agentListenerAddress()!;

    const status = await requestOverTcp('127.0.0.1', address.port, {
      method: 'GET',
      path: '/doorway/v1/status',
      headers: { [PASSWORD_HEADER]: PASSWORD },
    });
    const document = await requestOverTcp('127.0.0.1', address.port, {
      method: 'POST',
      path: '/doorway/v1/legacy/read-state',
      headers: { [PASSWORD_HEADER]: PASSWORD },
      body: '',
    });

    expect(status.status).toBe(404);
    expect(document.status).toBe(404);
    expect(document.body).not.toContain('MNGR_LATCHKEY_');
  });

  it('serves under a new password once its gateway is rebuilt, with its owner side open throughout', async () => {
    const layout = makeMachineLayout();
    const doorway = await startProvisionedMachine(layout);
    const newPassword = 'machine-password-29504';
    writeMachineFile(layout, 'machine_gateway_password', newPassword);

    const answer = await sendDocument(layout, 'apply-state', { restart_gateway: '1' });

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    const address = doorway.agentListenerAddress()!;
    const withNew = await requestOverTcp('127.0.0.1', address.port, {
      method: 'GET',
      path: '/',
      headers: { [PASSWORD_HEADER]: newPassword },
    });
    const withOld = await requestOverTcp('127.0.0.1', address.port, {
      method: 'GET',
      path: '/',
      headers: { [PASSWORD_HEADER]: PASSWORD },
    });
    expect(withNew.status).toBe(200);
    expect(withOld.status).toBe(401);
    expect((await readStatus(layout)).agent_listener.state).toBe('SERVING');
  });

  it('builds no gateway in place of the one that was serving once it is stopped', async () => {
    const layout = makeMachineLayout();
    writeMachineFile(layout, 'permissions.json', JSON.stringify({ rules: [{ any: ['any'] }] }));
    const logger = createRecordingLogger();
    const doorway = await startProvisionedMachine(layout, logger);
    const address = doorway.agentListenerAddress()!;
    const desktop = await announceDesktopThatHoldsItsAnswers(layout);
    try {
      // An agent's request in flight, which the gateway that is serving waits for before it gives way.
      const inFlight = requestOverTcp('127.0.0.1', address.port, {
        method: 'GET',
        path: '/minds-api-proxy/api/v1/workspaces',
        headers: { [PASSWORD_HEADER]: PASSWORD, 'X-Latchkey-Device': '*' },
      }).catch(() => undefined);
      await desktop.isRequestHeld;
      // Its connection ends without an answer when the doorway closes its owner side.
      const rebuilt = sendDocument(layout, 'apply-state', { restart_gateway: '1' }).catch(() => undefined);
      await vi.waitFor(async () => {
        await expect(requestOverTcp('127.0.0.1', address.port, { method: 'GET', path: '/' })).rejects.toThrow();
      });

      const stopped = doorway.stop();
      await rebuilt;
      desktop.answerHeldRequests();
      await stopped;
      await inFlight;

      expect(logger.lines.filter((line) => line.includes('Serving agents on'))).toHaveLength(1);
    } finally {
      desktop.close();
    }
  });

  it('stops serving agents when it is stopped', async () => {
    const layout = makeMachineLayout();
    const doorway = await startProvisionedMachine(layout);
    const address = doorway.agentListenerAddress()!;

    await doorway.stop();

    await expect(requestOverTcp('127.0.0.1', address.port, { method: 'GET', path: '/' })).rejects.toThrow();
    expect(existsSync(layout.configuration.ownerSocketPath)).toBe(false);
  });

  it('gives a request in flight its deadline when it is stopped, and ends it there', async () => {
    const layout = makeMachineLayout();
    writeMachineFile(layout, 'permissions.json', JSON.stringify({ rules: [{ any: ['any'] }] }));
    const doorway = await startProvisionedMachine(layout);
    const address = doorway.agentListenerAddress()!;
    const desktop = await announceDesktopThatHoldsItsAnswers(layout);
    try {
      let inFlightEnding: 'ANSWERED' | 'CUT_OFF' | null = null;
      const inFlight = requestOverTcp('127.0.0.1', address.port, {
        method: 'GET',
        path: '/minds-api-proxy/api/v1/workspaces',
        headers: { [PASSWORD_HEADER]: PASSWORD, 'X-Latchkey-Device': '*' },
      }).then(
        () => {
          inFlightEnding = 'ANSWERED';
        },
        () => {
          inFlightEnding = 'CUT_OFF';
        }
      );
      await desktop.isRequestHeld;
      // Only the waits of the stop are faked: the request and its connections are real ones.
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
      let isStopped = false;
      const stopped = doorway.stop().then(() => {
        isStopped = true;
      });

      await vi.advanceTimersByTimeAsync(GATEWAY_STOP_DEADLINE_MILLISECONDS - 1);
      await new Promise((resolve) => setImmediate(resolve));
      expect(isStopped).toBe(false);
      expect(inFlightEnding).toBeNull();

      await vi.advanceTimersByTimeAsync(1);
      await inFlight;
      // The desktop never answered it.
      expect(inFlightEnding).toBe('CUT_OFF');
      vi.useRealTimers();
      await stopped;
    } finally {
      vi.useRealTimers();
      desktop.close();
    }
  });
});

describe('apply-state', () => {
  it('writes what it is sent as files only their owner reads', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);

    const answer = await sendDocument(layout, 'apply-state', {
      listen_password: PASSWORD,
      gateway_listen_host: '127.0.0.1',
    });

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    for (const name of ['machine_gateway_password', 'gateway.conf']) {
      expect(statSync(join(layout.latchkeyDirectory, name)).mode & 0o777, name).toBe(0o600);
    }
  });

  it.each<{ name: string; entries: Readonly<Record<string, string>>; written: string }>([
    { name: 'a policy', entries: { permissions_json: '{"rules":[{"any":["any"]}]}' }, written: 'permissions.json' },
    { name: 'the format of a policy', entries: { permissions_format_version: '1' }, written: 'permissions.json' },
    { name: 'a rules file', entries: { desktop_egress_rules_json: '{"slack":["host-3f9c"]}' }, written: 'proxyRules.json' },
    { name: 'a config', entries: { config_json: '{"registeredServices":{}}' }, written: 'config.json' },
    {
      name: 'a credential',
      entries: { credential_bundle: 'sealed', credential_data_format_version: '3', credential_service: 'slack' },
      written: 'credentials.json.enc',
    },
    {
      name: 'the clearing of a credential',
      entries: { clear_service: 'slack', clear_account: 'work' },
      written: 'credentials.json.enc',
    },
  ])('refuses $name, which an operation changes, and applies nothing of the document', async ({ entries, written }) => {
    const layout = makeMachineLayout();
    await startMachine(layout);
    const before = existsSync(join(layout.latchkeyDirectory, written)) ? readMachineFile(layout, written) : null;
    const stampBefore = readMachineFile(layout, 'permissions-format-version');

    const answer = await sendDocument(layout, 'apply-state', { listen_password: PASSWORD, ...entries });

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect(answer.explanation).toEqual([
      "Error: this machine's state is changed through its operations, and no longer by sending it whole; " +
        'update Imbue Studio on the computer that sent this',
    ]);
    expect(existsSync(join(layout.latchkeyDirectory, 'machine_gateway_password'))).toBe(false);
    expect(existsSync(join(layout.latchkeyDirectory, written)) ? readMachineFile(layout, written) : null).toBe(before);
    expect(readMachineFile(layout, 'permissions-format-version')).toBe(stampBefore);
  });

  it('refuses a listen address with a character an address cannot carry', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);

    const answer = await sendDocument(layout, 'apply-state', { gateway_listen_host: "127.0.0.1'; rm -rf /" });

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect(existsSync(join(layout.latchkeyDirectory, 'gateway.conf'))).toBe(false);
  });

  it('refuses an entry it does not know, applying nothing', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);

    const answer = await sendDocument(layout, 'apply-state', {
      listen_password: PASSWORD,
      brand_new_entry: '1',
    });

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect(answer.explanation[0]).toContain('does not know the brand_new_entry entry of apply-state');
    expect(existsSync(join(layout.latchkeyDirectory, 'machine_gateway_password'))).toBe(false);
  });

  it('says why when the gateway it was asked to rebuild is not serving', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);

    const answer = await sendDocument(layout, 'apply-state', { restart_gateway: '1' });

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect(answer.explanation).toEqual(['Error: the gateway is not serving agents after being rebuilt: PASSWORD_MISSING']);
  });

  it('serves agents from what a document applied before it failed', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);
    await sendDocument(layout, 'apply-state', { gateway_listen_host: '127.0.0.1' });
    expect((await readStatus(layout)).agent_listener).toEqual({ state: 'NOT_SERVING', reason: 'PASSWORD_MISSING' });

    // The password is applied before the address, which is refused.
    const answer = await sendDocument(layout, 'apply-state', {
      listen_password: PASSWORD,
      gateway_listen_host: "127.0.0.1'; rm -rf /",
    });

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect((await readStatus(layout)).agent_listener).toEqual({ state: 'SERVING', reason: null });
  });

  it('rebuilds the gateway once its turn is over, so a filing that waits for a turn is answered and not cut off', async () => {
    const layout = makeMachineLayout();
    installStandInPlugin(layout.latchkeyDirectory, 'strava', 'Strava');
    const doorway = await startProvisionedMachine(layout);
    const port = doorway.agentListenerAddress()?.port ?? 0;
    // Each of the three asks the doorway's queue for a turn as it arrives, so the turns asked for say which have.
    const turnsAsked = vi.spyOn(SerialQueue.prototype, 'run');
    const waitForTurnsAsked = (count: number): Promise<void> =>
      vi.waitFor(
        () => {
          expect(turnsAsked).toHaveBeenCalledTimes(count);
        },
        { timeout: 20_000, interval: 10 }
      );

    try {
      // The operation runs a latchkey command in its turn, which is held while the document and the filing arrive.
      const release = holdLatchkeyCommands(layout.latchkeyDirectory, 'strava');
      const holding = sendOperation(layout.configuration.ownerSocketPath, 'credentials/clear', {
        service: 'slack',
        account: 'alice@example.com',
      });
      await waitForTurnsAsked(1);
      const rebuilding = sendDocument(layout, 'apply-state', { restart_gateway: '1' });
      await waitForTurnsAsked(2);
      const filing = requestOverTcp('127.0.0.1', port, {
        method: 'POST',
        path: '/permission-requests',
        headers: { [PASSWORD_HEADER]: PASSWORD },
        body: JSON.stringify({
          agent_id: 'agent-0123456789abcdef0123456789abcdef',
          rationale: 'To read the accounts.',
          type: 'accounts',
          payload: {},
        }),
      });
      await waitForTurnsAsked(3);
      release();
      // A gateway rebuilt inside the document's turn waits out its deadline for the filing, and then cuts it off.
      const [held, rebuilt, filed] = await Promise.all([holding, rebuilding, filing]);

      expect([held.status, filed.status]).toEqual([200, 201]);
      expect(rebuilt.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
      expect(readdirSync(join(layout.latchkeyDirectory, 'permission_requests', 'v3'))).toHaveLength(1);
      expect((await readStatus(layout)).agent_listener).toEqual({ state: 'SERVING', reason: null });
    } finally {
      turnsAsked.mockRestore();
    }
  });
});

describe('read-state', () => {
  it('answers the home of the user the doorway runs as', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);

    const answer = await sendDocument(layout, 'read-state', {});

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    expect(answer.answers.get('HOME')).toBe(join(layout.root, 'home'));
  });

  it.each([
    { held: 'stamped as format 1', stamp: '1\n' },
    { held: 'never stamped', stamp: null },
  ])('answers a policy from before the machine kept its own, $held, as the machine holds it', async ({ stamp }) => {
    const layout = makeMachineLayout();
    await startMachine(layout);
    // Put in place once the doorway runs: one that starts on such a policy migrates it.
    const policy = '{"rules":[{"slack-api:work":["slack-read-all"]}]}';
    writeMachineFile(layout, 'permissions.json', policy);
    if (stamp === null) {
      rmSync(join(layout.latchkeyDirectory, 'permissions-format-version'));
    } else {
      writeMachineFile(layout, 'permissions-format-version', stamp);
    }

    const answer = await sendDocument(layout, 'read-state', {});

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    expect(answer.answers.get('PERMISSIONS_JSON')).toBe(policy);
    expect(answer.answers.get('PERMISSIONS_FORMAT_VERSION') ?? null).toBe(stamp);
  });

  it.each([
    { format: 'format 2', stamp: '2\n' },
    { format: 'a later format', stamp: '3\n' },
  ])('answers no policy of $format, and every other line', async ({ stamp }) => {
    const layout = makeMachineLayout();
    await startMachine(layout);
    writeMachineFile(layout, 'permissions-format-version', stamp);
    writeMachineFile(layout, 'proxyRules.json', '{"slack":["host-3f9c","self"]}');

    const answer = await sendDocument(layout, 'read-state', {});

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    // The machine holds the policy its doorway gave it as it started, and answers none of it.
    expect(JSON.parse(readMachineFile(layout, 'permissions.json'))).toMatchObject({ rules: expect.any(Array) });
    expect(answer.answers.has('PERMISSIONS_JSON')).toBe(false);
    expect(answer.answers.get('PERMISSIONS_FORMAT_VERSION')).toBe(stamp);
    expect(answer.answers.get('DESKTOP_EGRESS_RULES_JSON')).toBe('{"slack":["host-3f9c","self"]}');
    expect(answer.answers.get('OPERATIONS')).toBe(JSON.stringify(OPERATION_NAMES));
    expect(answer.answers.get('POLICY_FINGERPRINT')).toBe(readPolicyFingerprint(layout.latchkeyDirectory));
    expect(answer.answers.get('CONFIG_JSON')).toBe(readMachineFile(layout, 'config.json'));
  });

  it('answers no policy that lets agents call every forwarded route, though its stamp says format 1', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);
    // The policy the doorway gave the machine as it started, as it is when its stamp was then not written.
    writeMachineFile(layout, 'permissions-format-version', '1\n');

    const answer = await sendDocument(layout, 'read-state', {});

    expect(readMachineFile(layout, 'permissions.json')).toContain('minds-api-proxy-forward-all');
    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    expect(answer.answers.has('PERMISSIONS_JSON')).toBe(false);
    expect(answer.answers.get('PERMISSIONS_FORMAT_VERSION')).toBe('1\n');
  });

  it('answers no policy of a machine it migrated, and refuses the copy a desktop from before format 2 then sends', async () => {
    const layout = makeMachineLayout();
    const copyOfThatDesktop = '{"rules":[{"slack-api:work":["slack-read-all"]}]}';
    writeMachineFile(layout, 'permissions.json', copyOfThatDesktop);
    writeMachineFile(layout, 'permissions-format-version', '1');
    await startMachine(layout);
    const policyMigrated = readMachineFile(layout, 'permissions.json');

    const read = await sendDocument(layout, 'read-state', {});
    // What such a desktop sends a machine it read no policy from: its own copy, on the fingerprint it just read.
    const seeded = await sendDocument(layout, 'apply-state', {
      expected_policy_fingerprint: read.answers.get('POLICY_FINGERPRINT') ?? '',
      permissions_json: copyOfThatDesktop,
      permissions_format_version: '1',
    });

    expect(read.answers.has('PERMISSIONS_JSON')).toBe(false);
    expect(read.answers.get('PERMISSIONS_FORMAT_VERSION')).toBe('2\n');
    expect(seeded.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect(seeded.explanation.join('\n')).toContain('update Imbue Studio on the computer that sent this');
    expect(readMachineFile(layout, 'permissions.json')).toBe(policyMigrated);
    expect(readMachineFile(layout, 'permissions-format-version')).toBe('2\n');
  });

  it('fails where the stamp of the policy cannot be read, and answers no policy', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);
    writeMachineFile(layout, 'permissions-format-version', 'two\n');

    const answer = await sendDocument(layout, 'read-state', {});

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect(answer.answers.size).toBe(0);
    expect(answer.explanation.join('\n')).toContain('is not a whole number');
  });
});

describe('the desktops and the requests a machine keeps', () => {
  it('keeps the record of a desktop readable by its owner only', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);

    const announced = await sendDocument(layout, 'announce-device', {
      device_id: 'host-3f9c',
      device_record_json: '{"device_id":"host-3f9c","hostname":"laptop.local","port":41988}',
    });

    expect(announced.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    const recordPath = join(layout.configuration.devicesDirectory, 'host-3f9c.json');
    expect(statSync(recordPath).mode & 0o777).toBe(0o600);
  });

  it('lists no request and forgets none, whatever it still keeps for the desktops of an older build', async () => {
    const layout = makeMachineLayout();
    await startProvisionedMachine(layout);
    // A copy written once the doorway runs: one it finds as it starts is turned into a request of its own.
    writeMachineFile(layout, 'filed_permission_requests/v1/request-c.json', '{"request_id":"request-c"}\n');
    writeMachineFile(layout, 'victim.json', 'kept\n');

    const listed = await sendDocument(layout, 'list-requests', {});
    const forgotten = await sendDocument(layout, 'forget-request', { request_id: 'request-c' });
    const notAFileName = await sendDocument(layout, 'forget-request', { request_id: '../../victim' });

    expect(listed.answers.get('FILED_PERMISSION_REQUESTS')).toBe('[]');
    expect([forgotten.outcome, notAFileName.outcome]).toEqual([
      'MNGR_LATCHKEY_OUTCOME=DONE',
      'MNGR_LATCHKEY_OUTCOME=DONE',
    ]);
    expect([forgotten.explanation, notAFileName.explanation]).toEqual([[], []]);
    expect(readMachineFile(layout, 'filed_permission_requests/v1/request-c.json')).toBe('{"request_id":"request-c"}\n');
    expect(readMachineFile(layout, 'victim.json')).toBe('kept\n');
  });
});

describe('the owner side of a machine', () => {
  it('answers a document it does not know, and a path it does not serve, with a 404', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);

    const unknownDocument = await requestOverSocket(layout.configuration.ownerSocketPath, {
      method: 'POST',
      path: '/doorway/v1/legacy/run-command',
      body: '',
    });
    const elsewhere = await requestOverSocket(layout.configuration.ownerSocketPath, { method: 'GET', path: '/' });

    expect(unknownDocument.status).toBe(404);
    expect(elsewhere.status).toBe(404);
  });

  it('refuses a request whose target is not a path, without failing', async () => {
    const layout = makeMachineLayout();
    const logger = createRecordingLogger();
    await startMachine(layout, logger);

    const answer = await requestOverSocket(layout.configuration.ownerSocketPath, { method: 'GET', path: '//' });

    expect(answer.status).toBe(400);
    expect(JSON.parse(answer.body)).toMatchObject({ code: 'BAD_REQUEST' });
    expect(logger.lines.filter((line) => line.startsWith('ERROR'))).toEqual([]);
  });

  it('takes a document only by POST', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);

    const answer = await requestOverSocket(layout.configuration.ownerSocketPath, {
      method: 'GET',
      path: '/doorway/v1/legacy/read-state',
    });

    expect(answer.status).toBe(405);
  });

  it('refuses a document larger than it reads, and goes on answering', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);

    const tooLarge = await requestOverSocket(layout.configuration.ownerSocketPath, {
      method: 'POST',
      path: '/doorway/v1/legacy/apply-state',
      body: 'x'.repeat(9 * 1024 * 1024),
    });

    expect(tooLarge.status).toBe(413);
    expect(JSON.parse(tooLarge.body)).toMatchObject({ code: 'BODY_TOO_LARGE' });
    expect((await sendDocument(layout, 'read-state', {})).outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
  });

  it('gives a machine that lost its key a new one, with the removal of the store nobody can open', async () => {
    const layout = makeMachineLayout();
    writeMachineFile(layout, 'credentials.json.enc', 'a store whose key was lost');
    await startMachine(layout);
    const key = generateKey();

    const answer = await sendDocument(layout, 'apply-state', {
      abandon_credential_store: '1',
      encryption_key: key,
      listen_password: PASSWORD,
      gateway_listen_host: '127.0.0.1',
    });

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    expect(readMachineFile(layout, 'machine_encryption_key').trim()).toBe(key);
    expect(existsSync(join(layout.latchkeyDirectory, 'credentials.json.enc'))).toBe(false);
    expect((await readStatus(layout)).agent_listener).toEqual({ state: 'SERVING', reason: null });
  });

  it('answers the removal of a store the same when the document arrives a second time', async () => {
    const layout = makeMachineLayout();
    writeMachineFile(layout, 'credentials.json.enc', 'a store whose key was lost');
    await startMachine(layout);
    const entries = {
      abandon_credential_store: '1',
      encryption_key: `${generateKey()}\n`,
      listen_password: PASSWORD,
      gateway_listen_host: '127.0.0.1',
    };

    const first = await sendDocument(layout, 'apply-state', entries);
    const second = await sendDocument(layout, 'apply-state', entries);

    expect(first.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    expect(second).toEqual(first);
    expect(readMachineFile(layout, 'machine_encryption_key')).toBe(entries.encryption_key);
    expect(existsSync(join(layout.latchkeyDirectory, 'credentials.json.enc'))).toBe(false);
  });

  it('keeps a store that is there beside the key a document carries with its removal', async () => {
    const layout = makeMachineLayout();
    const key = generateKey();
    writeMachineFile(layout, 'machine_encryption_key', `${key}\n`);
    writeMachineFile(layout, 'credentials.json.enc', 'a store');
    await startMachine(layout);

    const answer = await sendDocument(layout, 'apply-state', { abandon_credential_store: '1', encryption_key: key });

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect(answer.explanation).toEqual([
      'Error: the machine holds the key its credential store is written under, so the store is not abandoned',
    ]);
    expect(readMachineFile(layout, 'credentials.json.enc')).toBe('a store');
  });

  it('keeps the store of a machine that still holds its key, and applies nothing of the document', async () => {
    const layout = makeMachineLayout();
    writeMachineFile(layout, 'machine_encryption_key', `${generateKey()}\n`);
    writeMachineFile(layout, 'credentials.json.enc', 'a store');
    await startMachine(layout);

    const answer = await sendDocument(layout, 'apply-state', {
      listen_password: PASSWORD,
      abandon_credential_store: '1',
      encryption_key: generateKey(),
    });

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect(answer.explanation).toEqual([
      'Error: the machine holds the key its credential store is written under, so the store is not abandoned',
    ]);
    expect(readMachineFile(layout, 'credentials.json.enc')).toBe('a store');
    expect(existsSync(join(layout.latchkeyDirectory, 'machine_gateway_password'))).toBe(false);
  });

  it('keeps a store that is to be abandoned with no key to run under afterwards', async () => {
    const layout = makeMachineLayout();
    writeMachineFile(layout, 'credentials.json.enc', 'a store whose key was lost');
    await startMachine(layout);

    const answer = await sendDocument(layout, 'apply-state', { abandon_credential_store: '1' });

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect(answer.explanation).toEqual([
      'Error: a credential store is abandoned only with the key the machine is to run under from then on',
    ]);
    expect(readMachineFile(layout, 'credentials.json.enc')).toBe('a store whose key was lost');
  });

  it.each<{ document: string; entries: Readonly<Record<string, string>>; missing: string }>([
    { document: 'announce-device', entries: { device_id: 'host-3f9c' }, missing: 'device_record_json' },
    { document: 'announce-device', entries: { device_record_json: '{}' }, missing: 'device_id' },
  ])('fails a $document that lacks its $missing entry, and says which', async ({ document, entries, missing }) => {
    const layout = makeMachineLayout();
    await startMachine(layout);

    const answer = await sendDocument(layout, document, entries);

    expect(answer.outcome).toBe('MNGR_LATCHKEY_OUTCOME=FAILED');
    expect(answer.explanation).toEqual([`Error: the document lacks its ${missing} entry`]);
    expect(readdirSync(layout.configuration.devicesDirectory)).toEqual([]);
    expect(existsSync(join(layout.latchkeyDirectory, 'credentials.json.enc'))).toBe(false);
  });
});
