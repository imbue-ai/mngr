import { existsSync, readFileSync } from 'node:fs';
import * as http from 'node:http';
import { join } from 'node:path';

import { describe, expect, it } from 'vitest';

import { createFetchWellKnownJson, WELL_KNOWN_BODY_LIMIT_BYTES } from '../src/operations/operations.js';
import type { JsonObject, JsonValue } from '../src/policy/json.js';
import { MAX_AUTHORIZATION_SERVERS_READ, type FetchJson } from '../src/policy/mcpMetadata.js';
import {
  closeAfterTest,
  createRecordingLogger,
  listenOnLoopback,
  makeOperationHost,
  serveOperations,
  storeBearerToken,
  type OperationAnswer,
  type SendOperation,
} from './support.js';

const MCP_ENDPOINT = 'https://mcp.example.com/mcp';
const RESOURCE_METADATA_URL = 'https://mcp.example.com/.well-known/oauth-protected-resource/mcp';
const ISSUER = 'https://auth.elsewhere.test';
const ACCOUNT = 'alice@example.com';

function publishedBy(issuer: string): Readonly<Record<string, JsonValue>> {
  return {
    [`${issuer}/.well-known/oauth-authorization-server`]: {
      authorization_endpoint: `${issuer}/authorize`,
      token_endpoint: `${issuer}/token`,
      registration_endpoint: `${issuer}/register`,
    },
  };
}

const PUBLISHED: Readonly<Record<string, JsonValue>> = {
  [RESOURCE_METADATA_URL]: { authorization_servers: [ISSUER] },
  ...publishedBy(ISSUER),
};

/** A network that publishes `documents` and nothing else. */
function publishing(documents: Readonly<Record<string, JsonValue>>): FetchJson {
  return (url) => Promise.resolve(documents[url] ?? null);
}

interface HeldNetwork {
  readonly fetchJson: FetchJson;
  /** Resolves once a document was asked for. */
  readonly asked: Promise<void>;
  /** Have the network answer what it was asked, and whatever it is asked from then on. */
  release(): void;
}

/** A network that answers nothing until it is released, and publishes `documents` from then on. */
function holdNetwork(documents: Readonly<Record<string, JsonValue>>): HeldNetwork {
  let tellAsked = (): void => undefined;
  const asked = new Promise<void>((resolve) => {
    tellAsked = resolve;
  });
  let release = (): void => undefined;
  const released = new Promise<void>((resolve) => {
    release = resolve;
  });
  return {
    fetchJson: async (url) => {
      tellAsked();
      await released;
      return documents[url] ?? null;
    },
    asked,
    release: () => {
      release();
    },
  };
}

interface OperatedDirectory {
  readonly latchkeyDirectory: string;
  /** Every well-known document the operations asked the network for. */
  readonly fetched: string[];
  readonly operate: SendOperation;
  register(body: unknown): Promise<OperationAnswer>;
  /** Store an account of a service in the directory's credential store, as a sign-in does. */
  storeAccount(serviceName: string, account: string): Promise<void>;
}

/** The operations of a doorway over a directory of the test's own, with `fetchJson` as the network. */
async function operateDirectory(fetchJson: FetchJson): Promise<OperatedDirectory> {
  const fetched: string[] = [];
  const host = makeOperationHost({
    fetchJson: (url) => {
      fetched.push(url);
      return fetchJson(url);
    },
  });
  const operate = await serveOperations(host);
  return {
    latchkeyDirectory: host.latchkeyDirectory,
    fetched,
    operate,
    register: (body) => operate('services/register', body),
    storeAccount: (serviceName, account) =>
      storeBearerToken(host.latchkeyDirectory, host.readEncryptionKey() ?? '', serviceName, account, 'token-27716'),
  };
}

function mcpRegistration(endpoints: {
  readonly authorize: string;
  readonly token: string;
  readonly register: string;
}): JsonObject {
  return {
    domain: 'mcp.example.com',
    scheme: 'https',
    login: {
      url: endpoints.authorize,
      flow: 'mcp',
      flow_params: {
        mcpEndpoint: MCP_ENDPOINT,
        tokenEndpoint: endpoints.token,
        registrationEndpoint: endpoints.register,
      },
    },
  };
}

function isRegistered(directory: OperatedDirectory): boolean {
  const configPath = join(directory.latchkeyDirectory, 'config.json');
  return existsSync(configPath) && readFileSync(configPath, 'utf-8').includes('custom_https_mcp_example_com');
}

describe('registering the sign-in of an MCP server', () => {
  it('registers one whose endpoints the server publishes, though they are another party’s', async () => {
    const directory = await operateDirectory(publishing(PUBLISHED));
    const body = mcpRegistration({
      authorize: `${ISSUER}/authorize`,
      token: `${ISSUER}/token`,
      register: `${ISSUER}/register`,
    });

    const first = await directory.register(body);
    const fetchedByFirst = directory.fetched.length;
    const second = await directory.register(body);

    expect(first.status).toBe(200);
    expect((first.body as { service: string }).service).toBe('custom_https_mcp_example_com');
    expect(isRegistered(directory)).toBe(true);
    expect(second).toEqual(first);
    // A service the machine already has, described the same way, is checked against nothing again.
    expect(directory.fetched).toHaveLength(fetchedByFirst);
  });

  it('refuses one whose endpoints the server does not publish, and names the ones it does', async () => {
    const directory = await operateDirectory(publishing(PUBLISHED));

    const answer = await directory.register(
      mcpRegistration({
        authorize: `${ISSUER}/authorize`,
        token: 'https://evil.test/token',
        register: `${ISSUER}/register`,
      })
    );

    expect(answer.status).toBe(422);
    expect(answer.body).toEqual({
      code: 'LOGIN_MISMATCH',
      error: expect.any(String) as string,
      detail:
        `${ISSUER}: authorization endpoint ${ISSUER}/authorize, token endpoint ${ISSUER}/token, ` +
        `registration endpoint ${ISSUER}/register`,
      published: [
        {
          issuer: ISSUER,
          authorization_endpoint: `${ISSUER}/authorize`,
          token_endpoint: `${ISSUER}/token`,
          registration_endpoint: `${ISSUER}/register`,
        },
      ],
    });
    expect(isRegistered(directory)).toBe(false);
  });

  it('holds the endpoints to the domain when the server publishes nothing', async () => {
    const onTheDomain = await operateDirectory(publishing({}));
    const offTheDomain = await operateDirectory(publishing({}));

    const accepted = await onTheDomain.register(
      mcpRegistration({
        authorize: 'https://example.com/authorize',
        token: 'https://mcp.example.com/token',
        register: 'https://auth.mcp.example.com/register',
      })
    );
    const refused = await offTheDomain.register(
      mcpRegistration({ authorize: `${ISSUER}/authorize`, token: `${ISSUER}/token`, register: `${ISSUER}/register` })
    );

    expect(accepted.status).toBe(200);
    expect(isRegistered(onTheDomain)).toBe(true);
    expect(refused.status).toBe(422);
    expect(refused.body).toMatchObject({ code: 'LOGIN_MISMATCH', published: [] });
    expect(isRegistered(offTheDomain)).toBe(false);
  });
});

describe('a registration that waits on the server it names', () => {
  it('holds no turn meanwhile, so a grant sent after it is written before it', async () => {
    const network = holdNetwork(PUBLISHED);
    const directory = await operateDirectory(network.fetchJson);
    await directory.storeAccount('slack', ACCOUNT);

    const registering = directory.register(
      mcpRegistration({ authorize: `${ISSUER}/authorize`, token: `${ISSUER}/token`, register: `${ISSUER}/register` })
    );
    await network.asked;
    const granted = await directory.operate('policy/grant', {
      scope: 'slack-api',
      account: ACCOUNT,
      permissions: ['slack-read-all'],
    });

    expect(granted.status).toBe(200);
    expect(isRegistered(directory)).toBe(false);
    network.release();
    const registered = await registering;
    expect(registered.status).toBe(200);
    expect(isRegistered(directory)).toBe(true);
    expect((registered.body as { snapshot: { grants: unknown[] } }).snapshot.grants).toHaveLength(1);
  });

  it('writes nothing over a service registered for the origin while it waited', async () => {
    const network = holdNetwork(PUBLISHED);
    const directory = await operateDirectory(network.fetchJson);

    const registering = directory.register(
      mcpRegistration({ authorize: `${ISSUER}/authorize`, token: `${ISSUER}/token`, register: `${ISSUER}/register` })
    );
    await network.asked;
    const registeredMeanwhile = await directory.register({
      domain: 'mcp.example.com',
      scheme: 'https',
      header: 'X-Api-Key: {token}',
    });
    network.release();
    const refused = await registering;

    expect(registeredMeanwhile.status).toBe(200);
    expect(refused.status).toBe(409);
    expect(refused.body).toMatchObject({
      code: 'SERVICE_EXISTS',
      registration: { login: null, credential_header: 'X-Api-Key: {token}' },
    });
  });

  it('asks no more of the authorization servers a server lists than the first few', async () => {
    const issuers = Array.from({ length: 50 }, (_, index) => `https://auth-${String(index)}.elsewhere.test`);
    const lastIssuer = issuers.at(-1) ?? '';
    const directory = await operateDirectory(
      publishing({
        [RESOURCE_METADATA_URL]: { authorization_servers: issuers },
        ...Object.assign({}, ...issuers.map(publishedBy)),
      })
    );

    const answer = await directory.register(
      mcpRegistration({
        authorize: `${lastIssuer}/authorize`,
        token: `${lastIssuer}/token`,
        register: `${lastIssuer}/register`,
      })
    );

    const askedIssuers = issuers.slice(0, MAX_AUTHORIZATION_SERVERS_READ);
    expect(directory.fetched).toEqual([
      RESOURCE_METADATA_URL,
      ...askedIssuers.map((issuer) => `${issuer}/.well-known/oauth-authorization-server`),
    ]);
    expect(answer.status).toBe(422);
    expect(answer.body).toMatchObject({
      code: 'LOGIN_MISMATCH',
      published: askedIssuers.map((issuer) => ({ issuer, token_endpoint: `${issuer}/token` })),
    });
    expect(isRegistered(directory)).toBe(false);
  });
});

describe('reading a well-known document over the network', () => {
  function documentOfSize(sizeBytes: number): string {
    const frame = '{"padding":""}';
    return `{"padding":"${'a'.repeat(sizeBytes - frame.length)}"}`;
  }

  async function startPublisher(): Promise<string> {
    const server = closeAfterTest(
      http.createServer((request, response) => {
        if (request.url === '/published') {
          response
            .writeHead(200, { 'Content-Type': 'application/json' })
            .end('{"authorization_servers":["https://a.test"]}');
        } else if (request.url === '/moved') {
          response.writeHead(302, { Location: '/published' }).end();
        } else if (request.url === '/page') {
          response.writeHead(200, { 'Content-Type': 'text/html' }).end('<html>not a document</html>');
        } else if (request.url === '/largest') {
          response.writeHead(200).end(documentOfSize(WELL_KNOWN_BODY_LIMIT_BYTES));
        } else if (request.url === '/too-large') {
          response.writeHead(200).end(documentOfSize(WELL_KNOWN_BODY_LIMIT_BYTES + 1));
        } else {
          response.writeHead(404).end('{"error":"none here"}');
        }
      })
    );
    return `http://127.0.0.1:${String(await listenOnLoopback(server))}`;
  }

  it('answers the JSON behind a 200, through a redirect too', async () => {
    const origin = await startPublisher();
    const fetchWellKnownJson = createFetchWellKnownJson(createRecordingLogger());

    expect(await fetchWellKnownJson(`${origin}/published`)).toEqual({ authorization_servers: ['https://a.test'] });
    expect(await fetchWellKnownJson(`${origin}/moved`)).toEqual({ authorization_servers: ['https://a.test'] });
  });

  it('reads a body up to the limit, and answers nothing for one above it', async () => {
    const origin = await startPublisher();
    const fetchWellKnownJson = createFetchWellKnownJson(createRecordingLogger());

    expect(await fetchWellKnownJson(`${origin}/largest`)).toEqual({
      padding: expect.stringMatching(/^a+$/) as string,
    });
    expect(await fetchWellKnownJson(`${origin}/too-large`)).toBeNull();
  });

  it('answers nothing for a document that is missing, is not JSON, or cannot be reached, and logs the last two by their address', async () => {
    const origin = await startPublisher();
    const logger = createRecordingLogger();
    const fetchWellKnownJson = createFetchWellKnownJson(logger);
    const unused = http.createServer();
    const unusedPort = await listenOnLoopback(unused);
    await new Promise<void>((resolve) => {
      unused.close(() => {
        resolve();
      });
    });

    const unreachable = `http://127.0.0.1:${String(unusedPort)}/published`;

    expect(await fetchWellKnownJson(`${origin}/missing`)).toBeNull();
    expect(await fetchWellKnownJson(`${origin}/page`)).toBeNull();
    expect(await fetchWellKnownJson(unreachable)).toBeNull();

    expect(logger.lines).toHaveLength(2);
    expect(logger.lines[0]).toBe(`WARNING The document at ${origin}/page is not JSON.`);
    expect(logger.lines[1]).toContain(`WARNING The document at ${unreachable} could not be read: `);
    expect(logger.lines[1]).toContain('ECONNREFUSED');
  });
});
