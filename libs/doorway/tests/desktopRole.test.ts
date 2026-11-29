import { mkdirSync, statSync, writeFileSync } from 'node:fs';
import * as http from 'node:http';
import { join } from 'node:path';

import { beforeEach, describe, expect, it } from 'vitest';

import type { DoorwayStatus } from '../src/status.js';
import {
  createRecordingLogger,
  DESKTOP_DEVICE_ID,
  DESKTOP_GATEWAY_PASSWORD,
  listenOnLoopback,
  makeDesktopLayout,
  openStreamOverTcp,
  requestOverSocket,
  requestOverTcp,
  setDesktopExtensionEnvironmentForTest,
  setEnvironmentForTest,
  startDesktop,
} from './support.js';

const PASSWORD = DESKTOP_GATEWAY_PASSWORD;
const DEVICE_ID = DESKTOP_DEVICE_ID;
const PASSWORD_HEADER = 'X-Latchkey-Gateway-Password';
const TOKEN_HEADER = 'X-Latchkey-Gateway-Permissions-Override';

/** The status, as the owner side answers it to whoever can open its socket. */
async function readStatusAsOwner(ownerSocketPath: string): Promise<DoorwayStatus> {
  const answer = await requestOverSocket(ownerSocketPath, { method: 'GET', path: '/doorway/v1/status' });
  expect(answer.status).toBe(200);
  return JSON.parse(answer.body) as DoorwayStatus;
}

interface ReceivedRequest {
  readonly target: string | undefined;
  readonly authorization: string | undefined;
}

/** A loopback server that answers every request with `body`, for as long as `use` runs. */
async function withStandInServer(
  body: string,
  use: (port: number, received: readonly ReceivedRequest[]) => Promise<void>
): Promise<void> {
  const received: ReceivedRequest[] = [];
  const server = http.createServer((request, response) => {
    received.push({ target: request.url, authorization: request.headers.authorization });
    response.writeHead(200, { 'Content-Type': 'application/json' });
    response.end(body);
  });
  const port = await listenOnLoopback(server);
  try {
    await use(port, received);
  } finally {
    server.closeAllConnections();
    await new Promise<void>((resolve) => {
      server.close(() => {
        resolve();
      });
    });
  }
}

beforeEach(() => {
  setDesktopExtensionEnvironmentForTest();
});

describe('the agent listener of a computer', () => {
  it('serves the gateway and its extensions to a caller that holds the password and a token', async () => {
    const layout = await makeDesktopLayout();
    const doorway = await startDesktop(layout.configuration);
    const port = doorway.agentListenerAddress()!.port;
    const headers = { [PASSWORD_HEADER]: PASSWORD, [TOKEN_HEADER]: layout.adminToken };

    const health = await requestOverTcp('127.0.0.1', port, { method: 'GET', path: '/', headers });
    const devices = await requestOverTcp('127.0.0.1', port, { method: 'GET', path: '/devices', headers });
    const available = await requestOverTcp('127.0.0.1', port, {
      method: 'GET',
      path: '/permissions/available/slack',
      headers,
    });
    const pending = await requestOverTcp('127.0.0.1', port, { method: 'GET', path: '/permission-requests', headers });

    expect(health.status).toBe(200);
    expect(devices.status).toBe(200);
    expect((JSON.parse(devices.body) as { devices: { device_id: string }[] }).devices).toEqual([
      expect.objectContaining({ device_id: DEVICE_ID, hostname: 'laptop.local' }),
    ]);
    expect(available.status).toBe(200);
    expect((JSON.parse(available.body) as { scope: string }[])[0]?.scope).toBe('slack-api');
    expect(pending.status).toBe(200);
  });

  it('forwards the Minds API route to the server its environment names, as the key it names', async () => {
    await withStandInServer('{"answered_by":"the app"}', async (mindsApiPort, received) => {
      setEnvironmentForTest('LATCHKEY_EXTENSION_MINDS_API_URL', `http://127.0.0.1:${String(mindsApiPort)}`);
      setEnvironmentForTest('LATCHKEY_EXTENSION_MINDS_API_KEY', 'minds-api-key-55192');
      const layout = await makeDesktopLayout();
      const doorway = await startDesktop(layout.configuration);

      const answer = await requestOverTcp('127.0.0.1', doorway.agentListenerAddress()!.port, {
        method: 'GET',
        path: '/minds-api-proxy/api/v1/workspaces?limit=2',
        headers: { [PASSWORD_HEADER]: PASSWORD, [TOKEN_HEADER]: layout.adminToken },
      });

      expect(answer.status).toBe(200);
      expect(answer.body).toBe('{"answered_by":"the app"}');
      expect(received).toEqual([{ target: '/api/v1/workspaces?limit=2', authorization: 'Bearer minds-api-key-55192' }]);
    });
  });

  it('sends a request for /gateway to the server its path names, and answers with what came back', async () => {
    await withStandInServer('{"answered_by":"an upstream"}', async (upstreamPort, received) => {
      const layout = await makeDesktopLayout();
      const doorway = await startDesktop(layout.configuration);

      const answer = await requestOverTcp('127.0.0.1', doorway.agentListenerAddress()!.port, {
        method: 'GET',
        path: `/gateway/http://127.0.0.1:${String(upstreamPort)}/items?limit=2`,
        headers: { [PASSWORD_HEADER]: PASSWORD, [TOKEN_HEADER]: layout.adminToken },
      });

      expect(answer.status).toBe(200);
      expect(answer.body).toBe('{"answered_by":"an upstream"}');
      expect(received.map((request) => request.target)).toEqual(['/items?limit=2']);
    });
  });

  it('refuses a request without the password, and one the default permissions do not allow', async () => {
    const layout = await makeDesktopLayout();
    const doorway = await startDesktop(layout.configuration);
    const port = doorway.agentListenerAddress()!.port;

    const withoutPassword = await requestOverTcp('127.0.0.1', port, { method: 'GET', path: '/devices' });
    const withoutToken = await requestOverTcp('127.0.0.1', port, {
      method: 'GET',
      path: '/devices',
      headers: { [PASSWORD_HEADER]: PASSWORD },
    });

    expect(withoutPassword.status).toBe(401);
    expect(withoutToken.status).toBe(403);
  });

  it('ends a follow stream of pending requests when it is stopped', async () => {
    const layout = await makeDesktopLayout();
    const doorway = await startDesktop(layout.configuration);
    const port = doorway.agentListenerAddress()!.port;
    const stream = await openStreamOverTcp('127.0.0.1', port, {
      method: 'GET',
      path: '/permission-requests?follow=true',
      headers: { [PASSWORD_HEADER]: PASSWORD, [TOKEN_HEADER]: layout.adminToken },
    });

    await doorway.stop();

    expect(stream.status).toBe(200);
    // A stream nothing ended would be cut off at the deadline the gateway gives a stop.
    expect(await stream.ended).toBe(true);
  });

  it('answers no owner route', async () => {
    const layout = await makeDesktopLayout();
    const doorway = await startDesktop(layout.configuration);
    const port = doorway.agentListenerAddress()!.port;

    const answer = await requestOverTcp('127.0.0.1', port, {
      method: 'GET',
      path: '/doorway/v1/status',
      headers: { [PASSWORD_HEADER]: PASSWORD, [TOKEN_HEADER]: layout.adminToken },
    });

    expect(answer.status).toBe(404);
  });
});

describe('the owner side of a computer', () => {
  it('answers the status on its socket, with nothing asked of the caller', async () => {
    const layout = await makeDesktopLayout();
    const doorway = await startDesktop(layout.configuration);

    const status = await readStatusAsOwner(doorway.ownerSocketPath());

    expect(status.role).toBe('desktop');
    expect(status.generation).toBeNull();
    expect(status.agent_listener).toEqual({ state: 'SERVING', reason: null });
    expect(status.credential_store).toBe('ABSENT');
    expect(status.doorway_version).toMatch(/^[0-9]+\.[0-9]+\.[0-9]+$/);
    expect(status.latchkey_version).toMatch(/^[0-9]+\.[0-9]+\.[0-9]+/);
  });

  it('opens its socket to its owner only, in place of one an earlier run left', async () => {
    const layout = await makeDesktopLayout();
    writeFileSync(layout.configuration.ownerSocketPath, 'left by an earlier run', { mode: 0o644 });

    const doorway = await startDesktop(layout.configuration);

    expect(statSync(doorway.ownerSocketPath()).isSocket()).toBe(true);
    expect(statSync(doorway.ownerSocketPath()).mode & 0o777).toBe(0o600);
  });

  it('serves the status alone, and no document', async () => {
    const layout = await makeDesktopLayout();
    const doorway = await startDesktop(layout.configuration);

    const document = await requestOverSocket(doorway.ownerSocketPath(), {
      method: 'POST',
      path: '/doorway/v1/legacy/read-state',
      body: '',
    });

    expect(document.status).toBe(404);
  });
});

describe('a computer whose verdicts cannot all be pruned', () => {
  it('starts all the same, and says so', async () => {
    const layout = await makeDesktopLayout();
    const requestsDirectory = join(layout.configuration.latchkeyDirectory, 'permission_requests');
    mkdirSync(join(requestsDirectory, 'resolved', 'v1'), { recursive: true });
    writeFileSync(
      join(requestsDirectory, 'resolved', 'v1', 'an-older-request.json'),
      JSON.stringify({
        request_id: 'an-older-request',
        agent_id: 'agent-0123456789abcdef0123456789abcdef',
        kind: 'accounts',
        verdict: 'DENIED',
        resolved_at: new Date().toISOString(),
      })
    );
    // A kept verdict whose pending request cannot be removed: a directory is where its file would be.
    mkdirSync(join(requestsDirectory, 'v3', 'an-older-request.json'), { recursive: true });
    const logger = createRecordingLogger();

    const doorway = await startDesktop(layout.configuration, logger);

    expect((await readStatusAsOwner(doorway.ownerSocketPath())).role).toBe('desktop');
    expect(logger.lines).toContainEqual(
      expect.stringMatching(/^ERROR The verdicts this computer no longer keeps were not all removed: /)
    );
  });
});

describe('a plugin that cannot be loaded', () => {
  it('is set aside, reported, and does not keep the gateway from serving', async () => {
    const layout = await makeDesktopLayout();
    const pluginDirectory = join(layout.configuration.latchkeyDirectory, 'plugins', 'broken-plugin-51873');
    mkdirSync(pluginDirectory, { recursive: true });
    writeFileSync(join(pluginDirectory, 'package.json'), '{ this is not json');
    const logger = createRecordingLogger();

    const doorway = await startDesktop(layout.configuration, logger);

    const status = doorway.status();
    expect(status.agent_listener).toEqual({ state: 'SERVING', reason: null });
    expect(status.plugins).toEqual([{ name: 'broken-plugin-51873', state: 'SET_ASIDE' }]);
    expect(logger.lines.some((line) => line.startsWith('WARNING Set the latchkey plugin broken-plugin-51873 aside'))).toBe(
      true
    );
  });
});

describe('a gateway that cannot be built', () => {
  it('leaves the owner side serving, with the reason in the status', async () => {
    const layout = await makeDesktopLayout();
    const configuration = {
      ...layout.configuration,
      latchkeyVariables: {
        ...layout.configuration.latchkeyVariables,
        LATCHKEY_CURL: join(layout.configuration.latchkeyDirectory, 'no-such-curl'),
      },
    };

    const doorway = await startDesktop(configuration);

    expect(doorway.agentListenerAddress()).toBeNull();
    const status = await readStatusAsOwner(doorway.ownerSocketPath());
    expect(status.agent_listener).toEqual({ state: 'NOT_SERVING', reason: 'CURL_NOT_FOUND' });
  });
});

describe('an agent port that is taken', () => {
  it('leaves the owner side serving, with the reason in the status', async () => {
    const layout = await makeDesktopLayout();

    await withStandInServer('', async (takenPort) => {
      const doorway = await startDesktop({ ...layout.configuration, agentListenPort: takenPort });

      expect(doorway.agentListenerAddress()).toBeNull();
      const status = await readStatusAsOwner(doorway.ownerSocketPath());
      expect(status.agent_listener).toEqual({ state: 'NOT_SERVING', reason: 'LISTEN_FAILED' });
    });
  });
});
