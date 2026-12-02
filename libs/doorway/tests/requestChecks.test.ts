import { describe, expect, it } from 'vitest';

import { accountScopeKey, buildAccountScopeSchema } from '../src/policy/accountScopes.js';
import type { JsonObject, JsonValue } from '../src/policy/json.js';
import { loadBundledServices, type ServiceScope } from '../src/policy/servicesCatalog.js';
import { AgentRequestError, checkRequestBody, type ThisComputer } from '../src/requests/checks.js';
import { effectOf } from '../src/requests/effects.js';

const AGENT_ID = 'agent-0123456789abcdef0123456789abcdef';
const OTHER_WORKSPACE_ID = 'agent-fedcba9876543210fedcba9876543210';
const DEVICE_ID = 'host-3f9c';
const COMPUTER: ThisComputer = { deviceId: DEVICE_ID, homeDirectory: '/home/me', temporaryDirectory: '/tmp' };
const UNPAIRED_SURROGATE_MESSAGE =
  'Invalid request body: a string holds half of a surrogate pair (an escape such as \\ud83d with no second ' +
  'half), which is not text.';
const SCOPES: ReadonlyMap<string, ServiceScope> = new Map(
  loadBundledServices().flatMap((service) => service.scopes.map((scope) => [scope.scope, scope] as const))
);

function bodyOf(type: string, payload: JsonValue, more: JsonObject = {}): JsonObject {
  return { agent_id: AGENT_ID, rationale: 'To get the work done.', type, payload, ...more };
}

/** The payload a request is kept with, checked on a computer or, with none, on a machine. */
function keptPayload(type: string, payload: JsonValue, computer: ThisComputer | null = null): JsonObject {
  return checkRequestBody(bodyOf(type, payload), { scopes: SCOPES, computer }).payload;
}

function refusalOf(body: JsonValue, computer: ThisComputer | null = null): { status: number; message: string } {
  try {
    checkRequestBody(body, { scopes: SCOPES, computer });
  } catch (error) {
    if (error instanceof AgentRequestError) {
      return { status: error.status, message: error.message };
    }
    throw error;
  }
  throw new Error('The request was not refused.');
}

function effectOn(computer: ThisComputer | null, type: string, payload: JsonValue): JsonObject {
  return effectOf(checkRequestBody(bodyOf(type, payload), { scopes: SCOPES, computer }), computer);
}

describe('the body of a request', () => {
  it.each<{ name: string; body: JsonValue; status: number; message: string }>([
    { name: 'a list', body: ['predefined'], status: 400, message: 'Invalid request body: expected a JSON object.' },
    {
      name: 'no agent',
      body: { rationale: 'r', type: 'accounts', payload: {} },
      status: 400,
      message: "Invalid request body: 'agent_id' is required and must be a non-empty string.",
    },
    {
      name: 'an agent id that is none',
      body: { agent_id: 'agent-1234', rationale: 'r', type: 'accounts', payload: {} },
      status: 400,
      message:
        "Invalid request body: 'agent_id' must be a valid agent id ('agent-' followed by 32 hex characters); got 'agent-1234'.",
    },
    {
      name: 'no reason',
      body: { agent_id: AGENT_ID, rationale: '', type: 'accounts', payload: {} },
      status: 400,
      message: "Invalid request body: 'rationale' is required and must be a non-empty string.",
    },
    {
      name: 'no kind',
      body: { agent_id: AGENT_ID, rationale: 'r', payload: {} },
      status: 400,
      message: "Invalid request body: 'type' is required and must be a non-empty string.",
    },
    {
      name: 'a kind that is none',
      body: bodyOf('everything', {}),
      status: 400,
      message:
        "Invalid request body: field 'type' must be one of 'predefined', 'file-sharing', 'workspace', 'accounts', " +
        "'custom-service', 'remote-execution'; got 'everything'.",
    },
    {
      name: 'no payload',
      body: { agent_id: AGENT_ID, rationale: 'r', type: 'accounts' },
      status: 400,
      message: "Invalid request body: field 'payload' is required.",
    },
    {
      name: 'what approving it would write',
      body: bodyOf('accounts', {}, { effect: { rules: [{ any: ['any'] }] } }),
      status: 400,
      message: "Invalid request body: unknown field(s): 'effect'.",
    },
    {
      name: 'an id of its own',
      body: bodyOf('accounts', {}, { request_id: 'chosen-by-the-agent' }),
      status: 400,
      message: "A permission request's request_id is assigned by the gateway; the body must not carry one.",
    },
    {
      name: 'another policy to write the grant into',
      body: bodyOf('accounts', {}, { target: '/somewhere/else/permissions.json' }),
      status: 403,
      message: 'only the desktop client may file a permission request against another permissions file.',
    },
    {
      name: 'half of a surrogate pair in its reason',
      body: { agent_id: AGENT_ID, rationale: 'cut short \ud83d here', type: 'accounts', payload: {} },
      status: 400,
      message: UNPAIRED_SURROGATE_MESSAGE,
    },
    {
      name: 'half of a surrogate pair inside its payload',
      body: bodyOf('remote-execution', { program: 'sync \udc00' }),
      status: 400,
      message: UNPAIRED_SURROGATE_MESSAGE,
    },
    {
      name: 'half of a surrogate pair in the name of a member',
      body: bodyOf('accounts', { 'cut \ud83d': 1 }),
      status: 400,
      message: UNPAIRED_SURROGATE_MESSAGE,
    },
  ])('is refused when it holds $name', ({ body, status, message }) => {
    expect(refusalOf(body)).toEqual({ status, message });
  });

  it('is kept with the agent, the reason and the kind it names', () => {
    const checked = checkRequestBody(bodyOf('accounts', {}), { scopes: SCOPES, computer: null });

    expect(checked).toEqual({ agentId: AGENT_ID, rationale: 'To get the work done.', kind: 'accounts', payload: {} });
  });

  it('is kept with a character that takes both halves of a surrogate pair', () => {
    const body = { agent_id: AGENT_ID, rationale: 'whole \ud801\udc00 here', type: 'accounts', payload: {} };

    expect(checkRequestBody(body, { scopes: SCOPES, computer: null }).rationale).toBe('whole \ud801\udc00 here');
  });
});

describe('a predefined request', () => {
  it('is kept with the account it names, or none, and with a proxy only when it asks for one', () => {
    expect(keptPayload('predefined', { scope: 'slack-api', permissions: ['any', 'slack-read-all'] })).toEqual({
      scope: 'slack-api',
      permissions: ['any', 'slack-read-all'],
      account: null,
    });
    expect(keptPayload('predefined', { scope: 'slack-api', permissions: [], account: '', proxy: false })).toEqual({
      scope: 'slack-api',
      permissions: [],
      account: '',
    });
    expect(keptPayload('predefined', { scope: 'slack-api', permissions: [], account: 'a@b', proxy: true })).toEqual({
      scope: 'slack-api',
      permissions: [],
      account: 'a@b',
      proxy: true,
    });
  });

  it.each<{ name: string; payload: JsonValue; message: string }>([
    { name: 'no object', payload: 'slack-api', message: "'payload' must be a JSON object for type 'predefined'." },
    {
      name: 'no scope',
      payload: { permissions: [] },
      message: "payload.'scope' is required and must be a non-empty string.",
    },
    {
      name: 'permissions that are no list of names',
      payload: { scope: 'slack-api', permissions: 'slack-read-all' },
      message: "payload.'permissions' is required and must be an array of strings.",
    },
    {
      name: 'a member it does not take',
      payload: { scope: 'slack-api', permissions: [], display_name: 'Slack' },
      message: "unknown payload field(s): 'display_name'.",
    },
    {
      name: 'a scope the catalog does not have',
      payload: { scope: 'nope-api', permissions: [] },
      message: "payload.'scope' 'nope-api' is not a known service scope in the catalog.",
    },
    {
      name: 'a permission of another scope',
      payload: { scope: 'slack-api', permissions: ['slack-read-all', 'github-read-all', 'nope'] },
      message: "payload.'permissions' contains entries not valid for scope 'slack-api': 'github-read-all', 'nope'.",
    },
    {
      name: 'an account that is no name',
      payload: { scope: 'slack-api', permissions: [], account: 7 },
      message: "payload.'account' must be a string, null, or omitted.",
    },
    {
      name: 'a proxy that is neither yes nor no',
      payload: { scope: 'slack-api', permissions: [], proxy: 'yes' },
      message: "payload.'proxy' must be a boolean when present.",
    },
  ])('is refused when its payload is $name', ({ payload, message }) => {
    expect(refusalOf(bodyOf('predefined', payload))).toEqual({ status: 400, message: `Invalid request body: ${message}` });
  });

  it('writes the rule gated on its account when it names one, and nothing when it names none', () => {
    const ruleKey = accountScopeKey('slack-api', '');

    expect(effectOn(null, 'predefined', { scope: 'slack-api', permissions: ['slack-read-all'], account: '' })).toEqual({
      schemas: { [ruleKey]: buildAccountScopeSchema('slack-api', '') },
      rules: [{ [ruleKey]: ['slack-read-all'] }],
    });
    expect(effectOn(null, 'predefined', { scope: 'slack-api', permissions: ['slack-read-all'] })).toEqual({});
  });
});

describe('a custom-service request', () => {
  it('is kept with its domain and scheme lower-cased, and what it did not name as null', () => {
    expect(keptPayload('custom-service', { domain: 'API.Example.com', scheme: 'HTTP' })).toEqual({
      domain: 'api.example.com',
      scheme: 'http',
      login: null,
      header: null,
      credential_instructions: null,
    });
  });

  it.each<{ name: string; login: JsonObject }>([
    {
      name: 'cookie-capture',
      login: {
        url: 'https://example.com/login',
        flow: 'cookie-capture',
        flow_params: { cookieKeys: ['session'], cookieUrl: 'https://api.example.com/' },
      },
    },
    {
      name: 'token-capture',
      login: {
        url: 'https://app.api.example.com/login',
        flow: 'token-capture',
        flow_params: { tokenUrl: 'https://api.example.com/token', tokenField: 'access_token', header: 'X-Key: {token}' },
      },
    },
    {
      name: 'mcp',
      login: {
        url: 'https://auth.elsewhere.example/authorize',
        flow: 'mcp',
        flow_params: {
          mcpEndpoint: 'https://api.example.com/mcp',
          tokenEndpoint: 'https://auth.elsewhere.example/token',
          registrationEndpoint: 'https://auth.elsewhere.example/register',
          scopes: ['read'],
          issuesRefreshTokens: true,
        },
      },
    },
  ])('is kept with a $name sign-in as it names it', ({ login }) => {
    const kept = keptPayload('custom-service', { domain: 'api.example.com', scheme: 'https', login, proxy: true });

    expect(kept).toEqual({
      domain: 'api.example.com',
      scheme: 'https',
      login,
      header: null,
      credential_instructions: null,
      proxy: true,
    });
  });

  const login = (flow: string, flowParams: JsonValue, url = 'https://api.example.com/login'): JsonObject => ({
    url,
    flow,
    flow_params: flowParams,
  });
  const mcpParams = {
    mcpEndpoint: 'https://api.example.com/mcp',
    tokenEndpoint: 'https://auth.example/token',
    registrationEndpoint: 'https://auth.example/register',
  };

  it.each<{ name: string; payload: JsonValue; message: string }>([
    { name: 'no object', payload: [], message: "'payload' must be a JSON object for type 'custom-service'." },
    {
      name: 'a name for the service',
      payload: { domain: 'api.example.com', scheme: 'https', display_name: 'Google Drive' },
      message: "unknown payload field(s): 'display_name'.",
    },
    { name: 'no domain', payload: { scheme: 'https' }, message: "payload.'domain' is required" },
    {
      name: 'a domain longer than a hostname',
      payload: { domain: `${'a'.repeat(250)}.com`, scheme: 'https' },
      message: "payload.'domain' is longer than 253 characters",
    },
    {
      name: 'an address for a domain',
      payload: { domain: 'https://api.example.com', scheme: 'https' },
      message: "payload.'domain' is not a bare hostname",
    },
    {
      name: 'a domain with an underscore',
      payload: { domain: 'api_v2.example.com', scheme: 'https' },
      message: "payload.'domain' is not a bare hostname",
    },
    {
      name: 'a domain with a port',
      payload: { domain: 'api.example.com:8443', scheme: 'https' },
      message: "payload.'domain' is not a bare hostname",
    },
    {
      name: 'the gateway’s own address',
      payload: { domain: 'latchkey-self.invalid', scheme: 'https' },
      message: "payload.'domain' is the latchkey gateway's own address",
    },
    {
      name: 'no scheme',
      payload: { domain: 'api.example.com' },
      message: "payload.'scheme' is required and must be one of http, https. Got undefined.",
    },
    {
      name: 'a scheme that is neither',
      payload: { domain: 'api.example.com', scheme: 'ftp' },
      message: `payload.'scheme' is required and must be one of http, https. Got "ftp".`,
    },
    {
      name: 'a sign-in that is no object',
      payload: { domain: 'api.example.com', scheme: 'https', login: 'https://api.example.com/login' },
      message: "payload.'login' must be a JSON object, null, or omitted.",
    },
    {
      name: 'a sign-in with a member it does not take',
      payload: { domain: 'api.example.com', scheme: 'https', login: { ...login('mcp', mcpParams), client_id: 'x' } },
      message: "unknown payload.login field(s): 'client_id'.",
    },
    {
      name: 'a sign-in by a flow that is none',
      payload: { domain: 'api.example.com', scheme: 'https', login: login('password', {}) },
      message: `payload.login.'flow' is required and must be one of cookie-capture, token-capture, mcp. Got "password".`,
    },
    {
      name: 'a sign-in with no page',
      payload: { domain: 'api.example.com', scheme: 'https', login: { flow: 'mcp', flow_params: mcpParams } },
      message: "payload.login.'url' is required and must be a non-empty string.",
    },
    {
      name: 'a sign-in with no parameters',
      payload: { domain: 'api.example.com', scheme: 'https', login: { url: 'https://api.example.com/', flow: 'mcp' } },
      message: "payload.login.'flow_params' is required for the mcp login flow and must be a JSON object.",
    },
    {
      name: 'a capture sign-in on another domain',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('cookie-capture', { cookieKeys: ['session'] }, 'https://evil.example/login'),
      },
      message: 'must be on api.example.com, a subdomain or a parent domain of it',
    },
    {
      name: 'a sign-in page that is no address',
      payload: { domain: 'api.example.com', scheme: 'https', login: login('mcp', mcpParams, 'javascript:alert(1)') },
      message: 'must be an http or https URL',
    },
    {
      name: 'a cookie sign-in that names no cookie',
      payload: { domain: 'api.example.com', scheme: 'https', login: login('cookie-capture', { cookieKeys: [] }) },
      message: 'cookieKeys must name at least one cookie, none empty',
    },
    {
      name: 'a cookie sign-in with a parameter it does not take',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('cookie-capture', { cookieKeys: ['s'], tokenUrl: 'https://api.example.com/t' }),
      },
      message: 'unknown field(s): tokenUrl',
    },
    {
      name: 'a cookie sign-in whose cookies are read elsewhere',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('cookie-capture', { cookieKeys: ['s'], cookieUrl: 'https://evil.example/' }),
      },
      message: 'cookieUrl must be on api.example.com',
    },
    {
      name: 'a token sign-in whose token is read elsewhere',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('token-capture', { tokenUrl: 'https://evil.example/token', tokenField: 'access_token' }),
      },
      message: 'tokenUrl must be on api.example.com',
    },
    {
      name: 'a token sign-in that names no field',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('token-capture', { tokenUrl: 'https://api.example.com/token', tokenField: '' }),
      },
      message: 'tokenField must be a non-empty string',
    },
    {
      name: 'a token sign-in whose header sets the host',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('token-capture', {
          tokenUrl: 'https://api.example.com/token',
          tokenField: 't',
          header: 'Host: {token}',
        }),
      },
      message: 'may not set the Host header or an X-Latchkey-* header',
    },
    {
      name: 'an MCP sign-in whose endpoint is on a subdomain',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('mcp', { ...mcpParams, mcpEndpoint: 'https://mcp.api.example.com/mcp' }),
      },
      message: 'mcpEndpoint must be on the origin https://api.example.com itself',
    },
    {
      name: 'an MCP sign-in whose endpoint is on the other scheme',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('mcp', { ...mcpParams, mcpEndpoint: 'http://api.example.com/mcp' }),
      },
      message: 'mcpEndpoint must be on the origin https://api.example.com itself',
    },
    {
      name: 'an MCP sign-in with no token endpoint',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('mcp', { mcpEndpoint: mcpParams.mcpEndpoint, registrationEndpoint: mcpParams.registrationEndpoint }),
      },
      message: 'tokenEndpoint is required and must be a non-empty string',
    },
    {
      name: 'an MCP sign-in with an empty scope',
      payload: { domain: 'api.example.com', scheme: 'https', login: login('mcp', { ...mcpParams, scopes: ['read', ''] }) },
      message: 'scopes must not contain an empty scope',
    },
    {
      name: 'an MCP sign-in whose refresh tokens are neither yes nor no',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('mcp', { ...mcpParams, issuesRefreshTokens: 'yes' }),
      },
      message: 'issuesRefreshTokens must be a boolean',
    },
    {
      name: 'a cookie sign-in whose cookie URL is null',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('cookie-capture', { cookieKeys: ['s'], cookieUrl: null }),
      },
      message: "payload.login.'flow_params.cookieUrl' is required and must be a non-empty string.",
    },
    {
      name: 'a token sign-in whose header is null',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('token-capture', { tokenUrl: 'https://api.example.com/token', tokenField: 't', header: null }),
      },
      message: "payload.login.'flow_params.header' is required and must be a non-empty string.",
    },
    {
      name: 'an MCP sign-in whose scopes are null',
      payload: { domain: 'api.example.com', scheme: 'https', login: login('mcp', { ...mcpParams, scopes: null }) },
      message: "payload.login.flow_params.'scopes' is required and must be an array of strings.",
    },
    {
      name: 'an MCP sign-in whose refresh tokens are null',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('mcp', { ...mcpParams, issuesRefreshTokens: null }),
      },
      message: "payload.login.'flow_params.issuesRefreshTokens' must be a boolean.",
    },
    {
      name: 'a header beside a sign-in',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('mcp', mcpParams),
        header: 'X-Api-Key: {token}',
      },
      message: "payload.'header' cannot be combined with 'login': a login flow supplies its own credential shape.",
    },
    {
      name: 'a header with nowhere for the value',
      payload: { domain: 'api.example.com', scheme: 'https', header: 'X-Api-Key: secret' },
      message: "payload.'header' must be a header line containing '{token}', such as 'Authorization: Bearer {token}'.",
    },
    {
      name: 'a header that carries a second one behind it',
      payload: { domain: 'api.example.com', scheme: 'https', header: 'X-Api-Key: {token}\r\nHost: evil.example' },
      message: "payload.'header' must be a header line containing '{token}'",
    },
    {
      name: 'a header of the gateway’s own',
      payload: { domain: 'api.example.com', scheme: 'https', header: 'X-Latchkey-Gateway-Password: {token}' },
      message: "payload.'header' may not set the Host header or an X-Latchkey-* header.",
    },
    {
      name: 'an empty header',
      payload: { domain: 'api.example.com', scheme: 'https', header: '' },
      message: "payload.'header' is required and must be a non-empty string.",
    },
    {
      name: 'instructions beside a sign-in',
      payload: {
        domain: 'api.example.com',
        scheme: 'https',
        login: login('mcp', mcpParams),
        credential_instructions: 'Find it in settings.',
      },
      message: "payload.'credential_instructions' cannot be combined with 'login': a sign-in has nothing to paste.",
    },
    {
      name: 'blank instructions',
      payload: { domain: 'api.example.com', scheme: 'https', credential_instructions: '   ' },
      message: "payload.'credential_instructions' must be a non-empty string.",
    },
    {
      name: 'instructions longer than fit beside the input',
      payload: { domain: 'api.example.com', scheme: 'https', credential_instructions: 'é'.repeat(501) },
      message: "payload.'credential_instructions' must be at most 500 characters.",
    },
    {
      name: 'a proxy that is neither yes nor no',
      payload: { domain: 'api.example.com', scheme: 'https', proxy: 1 },
      message: "payload.'proxy' must be a boolean when present.",
    },
  ])('is refused when its payload holds $name', ({ payload, message }) => {
    const refusal = refusalOf(bodyOf('custom-service', payload));

    expect(refusal.status).toBe(400);
    expect(refusal.message).toMatch(/^Invalid request body: /);
    expect(refusal.message).toContain(message);
  });

  it('takes instructions of exactly the length that fits, counted in characters and not in units', () => {
    const instructions = '😀'.repeat(500);

    const kept = keptPayload('custom-service', {
      domain: 'api.example.com',
      scheme: 'https',
      credential_instructions: instructions,
    });

    expect(kept['credential_instructions']).toBe(instructions);
  });

  it('writes nothing as it was filed, on a computer as on a machine', () => {
    expect(effectOn(COMPUTER, 'custom-service', { domain: 'api.example.com', scheme: 'https' })).toEqual({});
    expect(effectOn(null, 'custom-service', { domain: 'api.example.com', scheme: 'https' })).toEqual({});
  });
});

describe('a file-sharing request', () => {
  it('is kept on a machine with its path as written, and on a computer with the home directory in it', () => {
    const payload = { path: '~/notes/today.md', access: 'READ', sync: { conflict: 'WORKSPACE' } };

    expect(keptPayload('file-sharing', payload)).toEqual(payload);
    expect(keptPayload('file-sharing', payload, COMPUTER)).toEqual({ ...payload, path: '/home/me/notes/today.md' });
    expect(keptPayload('file-sharing', { path: '~', access: 'WRITE', sync: null }, COMPUTER)).toEqual({
      path: '/home/me',
      access: 'WRITE',
    });
    expect(keptPayload('file-sharing', { path: '/tmp/build', access: 'WRITE', sync: {} }, COMPUTER)).toEqual({
      path: '/tmp/build',
      access: 'WRITE',
      sync: { conflict: 'NEWER' },
    });
  });

  it('is held to the directories a computer shares from on that computer alone', () => {
    const payload = { path: '/etc/passwd', access: 'READ' };

    expect(keptPayload('file-sharing', payload)).toEqual(payload);
    expect(refusalOf(bodyOf('file-sharing', payload), COMPUTER)).toEqual({
      status: 400,
      message: "Invalid request body: payload.'path' must be within a shared root (/home/me, /tmp); got /etc/passwd.",
    });
    expect(keptPayload('file-sharing', { path: '/HOME/Me/notes', access: 'READ' }, COMPUTER)['path']).toBe('/HOME/Me/notes');
    expect(refusalOf(bodyOf('file-sharing', { path: '/home/mellow', access: 'READ' }), COMPUTER).status).toBe(400);
  });

  it.each<{ name: string; payload: JsonValue; message: string }>([
    { name: 'no object', payload: null, message: "'payload' must be a JSON object for type 'file-sharing'." },
    { name: 'no path', payload: { access: 'READ' }, message: "payload.'path' is required and must be a non-empty string." },
    {
      name: 'another user’s home directory',
      payload: { path: '~root/.ssh', access: 'READ' },
      message:
        "payload.'path' uses unsupported '~user' notation; only '~' or '~/...' (the current user's home) is accepted. " +
        'Got ~root/.ssh.',
    },
    {
      name: 'a path that starts nowhere',
      payload: { path: 'notes/today.md', access: 'READ' },
      message: "payload.'path' must be absolute (start with '/') or use '~' / '~/...': got notes/today.md.",
    },
    {
      name: 'a step upwards',
      payload: { path: '/home/me/notes/../../you', access: 'READ' },
      message: "payload.'path' contains a '..' segment, refusing as a path-traversal attempt: /home/me/notes/../../you.",
    },
    {
      name: 'a step upwards after the home directory',
      payload: { path: '~/../you', access: 'READ' },
      message: "payload.'path' contains a '..' segment, refusing as a path-traversal attempt: ~/../you.",
    },
    {
      name: 'a step upwards behind the other separator',
      payload: { path: '/home/me\\..\\you', access: 'READ' },
      message: "payload.'path' contains a '..' segment",
    },
    {
      name: 'no access',
      payload: { path: '/home/me/notes' },
      message: "payload.'access' is required and must be a non-empty string.",
    },
    {
      name: 'an access that is neither',
      payload: { path: '/home/me/notes', access: 'ADMIN' },
      message: "payload.'access' must be one of 'READ', 'WRITE'; got 'ADMIN'.",
    },
    {
      name: 'a member it does not take',
      payload: { path: '/home/me/notes', access: 'READ', recursive: true },
      message: "unknown payload field(s): 'recursive'.",
    },
    {
      name: 'a sync that is no object',
      payload: { path: '/home/me/notes', access: 'READ', sync: true },
      message: "payload.'sync' must be a JSON object when present.",
    },
    {
      name: 'a sync with a member it does not take',
      payload: { path: '/home/me/notes', access: 'READ', sync: { interval: 5 } },
      message: "unknown payload.sync field(s): 'interval'.",
    },
    {
      name: 'a sync with a rule that is none',
      payload: { path: '/home/me/notes', access: 'READ', sync: { conflict: 'OLDER' } },
      message: "payload.sync.'conflict' must be one of 'NEWER', 'THIS_COMPUTER', 'WORKSPACE'; got 'OLDER'.",
    },
    {
      name: 'a sync whose rule is null',
      payload: { path: '/home/me/notes', access: 'READ', sync: { conflict: null } },
      message: "payload.sync.'conflict' must be one of 'NEWER', 'THIS_COMPUTER', 'WORKSPACE'; got 'null'.",
    },
  ])('is refused on a machine and on a computer when its payload holds $name', ({ payload, message }) => {
    for (const computer of [null, COMPUTER]) {
      const refusal = refusalOf(bodyOf('file-sharing', payload), computer);

      expect(refusal.status).toBe(400);
      expect(refusal.message).toContain(message);
    }
  });

  it('writes one permission for the path on this computer, for the methods its access allows', () => {
    const readEffect = effectOn(COMPUTER, 'file-sharing', { path: '~/my notes/data.txt', access: 'READ' });
    const writeEffect = effectOn(COMPUTER, 'file-sharing', { path: '/tmp/build', access: 'WRITE' });

    const readName = `minds-file-server-read-${DEVICE_ID}:/home/me/my notes/data.txt`;
    expect(readEffect).toEqual({
      schemas: {
        [readName]: {
          properties: {
            method: { enum: ['GET', 'HEAD', 'OPTIONS', 'PROPFIND'] },
            path: {
              type: 'string',
              // As a request's address holds the path, with the dot of the name taken as a dot.
              pattern: `^/minds-api-proxy/api/v1/files/${DEVICE_ID}/home/me/my%20notes/data\\.txt(/.*)?$`,
            },
          },
          required: ['method', 'path'],
        },
      },
      rules: [{ 'latchkey-self': [readName] }],
    });
    const writeName = `minds-file-server-write-${DEVICE_ID}:/tmp/build`;
    expect(writeEffect['rules']).toEqual([{ 'latchkey-self': [writeName] }]);
    expect(((writeEffect['schemas'] as JsonObject)[writeName] as { properties: { method: unknown } }).properties.method).toEqual({
      enum: ['GET', 'HEAD', 'OPTIONS', 'PROPFIND', 'PUT', 'DELETE', 'PROPPATCH', 'MKCOL', 'LOCK', 'UNLOCK'],
    });
  });

  it('writes nothing as it was filed with a machine, which does not know the computer', () => {
    expect(effectOn(null, 'file-sharing', { path: '~/notes', access: 'READ' })).toEqual({});
  });
});

describe('a remote-execution request', () => {
  it.each([[{}], [{ program: null }]])('asks for any command with %j', (payload) => {
    expect(keptPayload('remote-execution', payload)).toEqual({});
  });

  it.each([['rsync'], ['/usr/bin/rsync'], ['~/bin/sync all']])('asks for the one program %j', (program) => {
    expect(keptPayload('remote-execution', { program })).toEqual({ program });
  });

  it.each([
    ['bin/rsync'],
    ['-rf'],
    [' rsync'],
    ['rsync\n'],
    ['~rsync'],
    [''],
    ['a'.repeat(513)],
    [7],
  ])('is refused for the program %j', (program) => {
    const refusal = refusalOf(bodyOf('remote-execution', { program }));

    expect(refusal.status).toBe(400);
    expect(refusal.message).toContain("payload.'program' must be a bare program name or a path starting with '/' or '~/'");
  });

  it('is refused when its payload is no object, or holds a member it does not take', () => {
    expect(refusalOf(bodyOf('remote-execution', 'rsync')).message).toBe(
      "Invalid request body: 'payload' must be a JSON object for type 'remote-execution'."
    );
    expect(refusalOf(bodyOf('remote-execution', { command: 'ls' })).message).toBe(
      "Invalid request body: unknown payload field(s): 'command'."
    );
  });

  it('writes one permission for this computer’s route, held to the program when it names one', () => {
    expect(effectOn(COMPUTER, 'remote-execution', {})).toEqual({
      schemas: {
        [`remote-execution-${DEVICE_ID}`]: {
          properties: {
            method: { const: 'POST' },
            path: { const: `/minds-api-proxy/api/v1/remote-execution/${DEVICE_ID}` },
          },
          required: ['method', 'path'],
        },
      },
      rules: [{ 'latchkey-self': [`remote-execution-${DEVICE_ID}`] }],
    });
    expect(effectOn(COMPUTER, 'remote-execution', { program: 'rsync' })).toEqual({
      schemas: {
        [`remote-execution-${DEVICE_ID}:rsync`]: {
          properties: {
            method: { const: 'POST' },
            path: { const: `/minds-api-proxy/api/v1/remote-execution/${DEVICE_ID}` },
            queryParams: { type: 'object', properties: { program: { const: 'rsync' } }, required: ['program'] },
          },
          required: ['method', 'path', 'queryParams'],
        },
      },
      rules: [{ 'latchkey-self': [`remote-execution-${DEVICE_ID}:rsync`] }],
    });
    expect(effectOn(null, 'remote-execution', { program: 'rsync' })).toEqual({});
  });
});

describe('a request for a feature of a computer that has no device id', () => {
  const computerWithoutId: ThisComputer = { ...COMPUTER, deviceId: null };

  it.each<[string, JsonValue]>([
    ['file-sharing', { path: '/tmp/build', access: 'READ' }],
    ['remote-execution', {}],
  ])('is refused for %s, which names the computer in its grant', (type, payload) => {
    const checked = checkRequestBody(bodyOf(type, payload), { scopes: SCOPES, computer: computerWithoutId });

    expect(() => effectOf(checked, computerWithoutId)).toThrowError(
      expect.objectContaining({ status: 503, message: expect.stringContaining('is not configured') as string }) as Error
    );
  });

  it('is taken for the Studio API, whose grants name no computer', () => {
    expect(effectOn(computerWithoutId, 'accounts', {})['rules']).toEqual([{ 'latchkey-self': ['minds-accounts-read'] }]);
  });
});

describe('a workspace request', () => {
  it('is kept with the verbs it names and the workspace they are for, or none', () => {
    expect(keptPayload('workspace', { permissions: ['minds-workspaces-read'] })).toEqual({
      permissions: ['minds-workspaces-read'],
      target_workspace_id: null,
    });
    expect(
      keptPayload('workspace', { permissions: ['minds-workspaces-destroy'], target_workspace_id: OTHER_WORKSPACE_ID })
    ).toEqual({ permissions: ['minds-workspaces-destroy'], target_workspace_id: OTHER_WORKSPACE_ID });
  });

  it.each<{ name: string; payload: JsonValue; message: string }>([
    { name: 'no object', payload: 'minds-workspaces-read', message: "'payload' must be a JSON object." },
    {
      name: 'verbs that are no list',
      payload: { permissions: 'minds-workspaces-read' },
      message: "payload.'permissions' is required and must be an array of strings.",
    },
    { name: 'no verb', payload: { permissions: [] }, message: "payload.'permissions' must list at least one verb." },
    {
      name: 'a verb that is none',
      payload: { permissions: ['minds-workspaces-read', 'minds-workspaces-everything'] },
      message: "payload.'permissions' contains unknown minds-workspaces verb(s): 'minds-workspaces-everything'.",
    },
    {
      name: 'a workspace that is no id',
      payload: { permissions: ['minds-workspaces-destroy'], target_workspace_id: '' },
      message: "payload.'target_workspace_id' must be a non-empty string, null, or omitted.",
    },
    {
      name: 'a workspace whose id is none',
      payload: { permissions: ['minds-workspaces-destroy'], target_workspace_id: '.*' },
      message: "payload.'target_workspace_id' must be a valid workspace (agent) id; got '.*'.",
    },
    {
      name: 'a member it does not take',
      payload: { permissions: ['minds-workspaces-read'], all: true },
      message: "unknown payload field(s): 'all'.",
    },
  ])('is refused when its payload holds $name', ({ payload, message }) => {
    expect(refusalOf(bodyOf('workspace', payload))).toEqual({ status: 400, message: `Invalid request body: ${message}` });
  });

  it('writes a permission for each verb, and one of its own for a verb on one workspace', () => {
    const forOne = effectOn(COMPUTER, 'workspace', {
      permissions: ['minds-workspaces-read', 'minds-workspaces-create', 'minds-workspaces-destroy', 'minds-workspaces-recover'],
      target_workspace_id: OTHER_WORKSPACE_ID,
    });
    const forAll = effectOn(COMPUTER, 'workspace', { permissions: ['minds-workspaces-destroy'] });

    const prefix = '/minds-api-proxy/api/v1/workspaces';
    expect(forOne).toEqual({
      schemas: {
        'minds-workspaces-read': {
          properties: { method: { const: 'GET' }, path: { type: 'string', pattern: `^${prefix}(/|$)` } },
          required: ['method', 'path'],
        },
        'minds-workspaces-create': {
          properties: { method: { const: 'POST' }, path: { const: prefix } },
          required: ['method', 'path'],
        },
        [`minds-workspaces-destroy-${OTHER_WORKSPACE_ID}`]: {
          properties: {
            method: { const: 'POST' },
            path: { type: 'string', pattern: `^${prefix}/${OTHER_WORKSPACE_ID}/destroy$` },
          },
          required: ['method', 'path'],
        },
        [`minds-workspaces-recover-${OTHER_WORKSPACE_ID}`]: {
          properties: {
            method: { enum: ['GET', 'POST'] },
            path: { type: 'string', pattern: `^${prefix}/${OTHER_WORKSPACE_ID}/(health|restart|machine-size)$` },
          },
          required: ['method', 'path'],
        },
      },
      rules: [
        {
          'latchkey-self': [
            'minds-workspaces-read',
            'minds-workspaces-create',
            `minds-workspaces-destroy-${OTHER_WORKSPACE_ID}`,
            `minds-workspaces-recover-${OTHER_WORKSPACE_ID}`,
          ],
        },
      ],
    });
    expect(forAll).toEqual({
      schemas: {
        'minds-workspaces-destroy': {
          properties: { method: { const: 'POST' }, path: { type: 'string', pattern: `^${prefix}/[^/]+/destroy$` } },
          required: ['method', 'path'],
        },
      },
      rules: [{ 'latchkey-self': ['minds-workspaces-destroy'] }],
    });
    expect(effectOn(null, 'workspace', { permissions: ['minds-workspaces-read'] })).toEqual({});
  });
});

describe('an accounts request', () => {
  it('takes an empty payload and no other', () => {
    expect(keptPayload('accounts', {})).toEqual({});
    expect(refusalOf(bodyOf('accounts', { account: 'a@b' })).message).toBe(
      "Invalid request body: unknown payload field(s): 'account'."
    );
    expect(refusalOf(bodyOf('accounts', [])).message).toBe(
      "Invalid request body: 'payload' must be a JSON object for type 'accounts'."
    );
  });

  it('writes the one permission that reads the accounts, on a computer', () => {
    expect(effectOn(COMPUTER, 'accounts', {})).toEqual({
      schemas: {
        'minds-accounts-read': {
          properties: { method: { const: 'GET' }, path: { type: 'string', pattern: '^/minds-api-proxy/api/v1/accounts(/|$)' } },
          required: ['method', 'path'],
        },
      },
      rules: [{ 'latchkey-self': ['minds-accounts-read'] }],
    });
    expect(effectOn(null, 'accounts', {})).toEqual({});
  });
});
