import { describe, expect, it } from 'vitest';

import type { JsonValue } from '../src/policy/json.js';
import {
  authorizationServerMetadataUrls,
  describePublishedAuthorizationServers,
  protectedResourceMetadataUrls,
  publishedAuthorizationServers,
  verifyMcpLogin,
  type FetchJson,
} from '../src/policy/mcpMetadata.js';

const MCP_ENDPOINT = 'https://mcp.trello.com/mcp';
const ISSUER = 'https://auth.atlassian.com';
const AUTHORIZE = 'https://auth.atlassian.com/authorize';
const TOKEN = 'https://auth.atlassian.com/oauth/token';
const REGISTER = 'https://auth.atlassian.com/dcr/register';
const RESOURCE_METADATA_URL = 'https://mcp.trello.com/.well-known/oauth-protected-resource/mcp';
const SERVER_METADATA_URL = 'https://auth.atlassian.com/.well-known/oauth-authorization-server';

type Documents = Readonly<Record<string, JsonValue>>;

// A server that delegates to another party's authorization server, which no rule about domains could allow.
const PUBLISHED: Documents = {
  [RESOURCE_METADATA_URL]: { resource: MCP_ENDPOINT, authorization_servers: [ISSUER] },
  [SERVER_METADATA_URL]: {
    issuer: ISSUER,
    authorization_endpoint: AUTHORIZE,
    token_endpoint: TOKEN,
    registration_endpoint: REGISTER,
  },
};

function fetcherOf(documents: Documents): { readonly fetchJson: FetchJson; readonly requested: string[] } {
  const requested: string[] = [];
  return {
    requested,
    fetchJson: (url) => {
      requested.push(url);
      return Promise.resolve(documents[url] ?? null);
    },
  };
}

describe('where metadata is looked for', () => {
  it('is under the endpoint’s path first, and then at the root', () => {
    expect(protectedResourceMetadataUrls('https://mcp.example.com/mcp')).toEqual([
      'https://mcp.example.com/.well-known/oauth-protected-resource/mcp',
      'https://mcp.example.com/.well-known/oauth-protected-resource',
    ]);
    expect(protectedResourceMetadataUrls('https://mcp.ticktick.com/')).toEqual([
      'https://mcp.ticktick.com/.well-known/oauth-protected-resource',
    ]);
  });

  it('is the OAuth document, then the OpenID one, then the OpenID one under an issuer’s path', () => {
    expect(authorizationServerMetadataUrls('https://auth.example.com')).toEqual([
      'https://auth.example.com/.well-known/oauth-authorization-server',
      'https://auth.example.com/.well-known/openid-configuration',
    ]);
    expect(authorizationServerMetadataUrls('https://example.com/oauth/')).toEqual([
      'https://example.com/.well-known/oauth-authorization-server/oauth',
      'https://example.com/.well-known/openid-configuration/oauth',
      'https://example.com/oauth/.well-known/openid-configuration',
    ]);
  });
});

describe('checking a sign-in against what the server publishes', () => {
  it('verifies one that matches, reading only the documents it needs', async () => {
    const fetcher = fetcherOf(PUBLISHED);

    const verdict = await verifyMcpLogin(MCP_ENDPOINT, AUTHORIZE, TOKEN, REGISTER, fetcher.fetchJson);

    expect(verdict).toEqual({
      kind: 'VERIFIED',
      published: [
        { issuer: ISSUER, authorizationEndpoint: AUTHORIZE, tokenEndpoint: TOKEN, registrationEndpoint: REGISTER },
      ],
    });
    expect(fetcher.requested).toEqual(Object.keys(PUBLISHED));
  });

  it('matches a host whatever its case, and a path exactly', async () => {
    const withOtherCase = await verifyMcpLogin(
      MCP_ENDPOINT,
      'https://AUTH.atlassian.com/authorize',
      TOKEN,
      REGISTER,
      fetcherOf(PUBLISHED).fetchJson
    );
    const withTrailingSlash = await verifyMcpLogin(
      MCP_ENDPOINT,
      AUTHORIZE,
      `${TOKEN}/`,
      REGISTER,
      fetcherOf(PUBLISHED).fetchJson
    );

    expect(withOtherCase.kind).toBe('VERIFIED');
    expect(withTrailingSlash.kind).toBe('MISMATCH');
  });

  it.each([
    [AUTHORIZE, 'https://evil.test/token', REGISTER],
    [AUTHORIZE, TOKEN, 'https://evil.test/register'],
    ['https://evil.test/authorize', TOKEN, REGISTER],
  ])('finds a mismatch in %s, %s, %s', async (loginUrl, tokenEndpoint, registrationEndpoint) => {
    const verdict = await verifyMcpLogin(
      MCP_ENDPOINT,
      loginUrl,
      tokenEndpoint,
      registrationEndpoint,
      fetcherOf(PUBLISHED).fetchJson
    );

    expect(verdict.kind).toBe('MISMATCH');
    expect(verdict.published).toHaveLength(1);
  });

  it('never matches a server that publishes no registration endpoint', async () => {
    const documents = {
      ...PUBLISHED,
      [SERVER_METADATA_URL]: { authorization_endpoint: AUTHORIZE, token_endpoint: TOKEN },
    };

    const verdict = await verifyMcpLogin(MCP_ENDPOINT, AUTHORIZE, TOKEN, REGISTER, fetcherOf(documents).fetchJson);

    expect(verdict.kind).toBe('MISMATCH');
    expect(describePublishedAuthorizationServers(verdict.published)).toContain('registration endpoint none published');
  });

  it('falls back to the metadata at the root, and to the OpenID document', async () => {
    const documents: Documents = {
      'https://mcp.trello.com/.well-known/oauth-protected-resource': { authorization_servers: [ISSUER] },
      'https://auth.atlassian.com/.well-known/openid-configuration': {
        authorization_endpoint: AUTHORIZE,
        token_endpoint: TOKEN,
        registration_endpoint: REGISTER,
      },
    };

    expect((await verifyMcpLogin(MCP_ENDPOINT, AUTHORIZE, TOKEN, REGISTER, fetcherOf(documents).fetchJson)).kind).toBe(
      'VERIFIED'
    );
  });

  it('verifies against any of several authorization servers', async () => {
    const other = 'https://login.example.com';
    const documents: Documents = {
      ...PUBLISHED,
      [RESOURCE_METADATA_URL]: { authorization_servers: [other, ISSUER] },
      [`${other}/.well-known/oauth-authorization-server`]: {
        authorization_endpoint: `${other}/authorize`,
        token_endpoint: `${other}/token`,
        registration_endpoint: `${other}/register`,
      },
    };

    const verdict = await verifyMcpLogin(MCP_ENDPOINT, AUTHORIZE, TOKEN, REGISTER, fetcherOf(documents).fetchJson);

    expect(verdict.kind).toBe('VERIFIED');
    expect(verdict.published.map((server) => server.issuer)).toEqual([other, ISSUER]);
  });

  const nothingPublished: readonly (readonly [string, Documents])[] = [
    ['no metadata at all', {}],
    ['metadata that names no authorization server', { [RESOURCE_METADATA_URL]: { resource: MCP_ENDPOINT } }],
    ['authorization servers that are no list', { [RESOURCE_METADATA_URL]: { authorization_servers: 'nope' } }],
    [
      'an authorization server with nothing behind it',
      { [RESOURCE_METADATA_URL]: { authorization_servers: [ISSUER] } },
    ],
    [
      'an authorization server without its endpoints',
      { [RESOURCE_METADATA_URL]: { authorization_servers: [ISSUER] }, [SERVER_METADATA_URL]: { issuer: ISSUER } },
    ],
    ['a document that is no object', { [RESOURCE_METADATA_URL]: [1, 2] }],
  ];
  it.each(nothingPublished)('has nothing to check against with %s, which is no refusal', async (_name, documents) => {
    expect(await publishedAuthorizationServers(MCP_ENDPOINT, fetcherOf(documents).fetchJson)).toBeNull();
    expect(await verifyMcpLogin(MCP_ENDPOINT, AUTHORIZE, TOKEN, REGISTER, fetcherOf(documents).fetchJson)).toEqual({
      kind: 'UNPUBLISHED',
      published: [],
    });
  });
});
