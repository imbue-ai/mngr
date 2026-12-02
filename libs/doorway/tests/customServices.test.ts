import { describe, expect, it } from 'vitest';

import {
  baseApiUrlForDomain,
  buildCustomServiceRegistration,
  buildCustomServiceScopeSchema,
  CustomServiceError,
  customServiceName,
  domainFromBaseApiUrl,
  isCustomServiceName,
  listCustomServices,
  mcpParamsOf,
  registrationCredentialHeader,
  registrationLoginFlowName,
  registrationLoginFlowParams,
  registrationLoginUrl,
  schemeFromBaseApiUrl,
  validateCredentialHeader,
  validateDomain,
  validateLoginFlow,
  validateMcpLoginOnDomain,
  validateScheme,
  type CustomServiceLogin,
  type LoginFlow,
} from '../src/policy/customServices.js';
import type { JsonObject, JsonValue } from '../src/policy/json.js';
import { customServiceEntry } from '../src/policy/servicesCatalog.js';

// Latchkey's own rule for a service's name. A derived name that broke it would be registered and never reached.
const LATCHKEY_NAME_PATTERN = /^[a-z0-9][a-z0-9_-]*$/;

const MCP_PARAMS: JsonObject = {
  mcpEndpoint: 'https://example.com/mcp',
  tokenEndpoint: 'https://example.com/token',
  registrationEndpoint: 'https://example.com/register',
};

function loginOf(url: string, flow: LoginFlow, flowParams: JsonObject): CustomServiceLogin {
  return { url, flow, flowParams };
}

function describedNames(registeredServices: JsonObject, shippedNames: readonly string[] = []): readonly string[] {
  return listCustomServices(registeredServices, new Set(shippedNames), () => undefined).map((service) => service.name);
}

describe('a domain', () => {
  it.each([
    ['example.com', 'example.com'],
    ['EXAMPLE.COM', 'example.com'],
    ['a-b.com', 'a-b.com'],
    ['xn--r8jz45g.com', 'xn--r8jz45g.com'],
    ['intranet', 'intranet'],
    ['svc.internal', 'svc.internal'],
    ['foo.localhost', 'foo.localhost'],
    ['10.0.0.5', '10.0.0.5'],
    ['-x.com', '-x.com'],
  ])('%s is taken as %s', (raw, expected) => {
    expect(validateDomain(raw)).toBe(expected);
  });

  it.each([
    '',
    '  api.example.com  ',
    'a'.repeat(254),
    'https://example.com',
    'example.com/v1',
    'example.com:8443',
    'user@example.com',
    'example.com?q=1',
    '*.example.com',
    'a_b.com',
    '[::1]',
    '例え.com',
    'x..com',
    '.example.com',
    'latchkey-self.invalid',
    'LATCHKEY-SELF.INVALID',
  ])('%j is refused', (raw) => {
    expect(() => validateDomain(raw)).toThrow(CustomServiceError);
  });
});

describe('the name of a custom service', () => {
  it('is the scheme and the domain behind the prefix', () => {
    expect(customServiceName('example.com', 'https')).toBe('custom_https_example_com');
    expect(customServiceName('api.example.com', 'http')).toBe('custom_http_api_example_com');
  });

  it('is its own for each origin', () => {
    const origins: readonly (readonly [string, string])[] = [
      ['https', 'a-b.com'],
      ['https', 'a.b.com'],
      ['https', 'a-b.c.com'],
      ['https', 'a.b-c.com'],
      ['https', 'ab.com'],
      ['https', 'a.bc.om'],
      ['https', 'example.com'],
      ['http', 'example.com'],
      ['https', 'example.co.m'],
      ['https', 'xn--r8jz45g.com'],
      ['https', 'x'],
      ['http', 's.x'],
      ['https', '10.0.0.5'],
    ];

    const names = origins.map(([scheme, domain]) => customServiceName(validateDomain(domain), scheme));

    expect(new Set(names).size).toBe(names.length);
  });

  it.each(['example.com', 'a-b.com', '0example.com', 'xn--r8jz45g.com', 'a.b.c.example.com', 'intranet', '10.0.0.5'])(
    'is one latchkey takes, for %s',
    (domain) => {
      expect(customServiceName(domain, 'https')).toMatch(LATCHKEY_NAME_PATTERN);
      expect(customServiceName(domain, 'http')).toMatch(LATCHKEY_NAME_PATTERN);
    }
  );

  it('is told from every other service’s', () => {
    expect(isCustomServiceName('custom_example_com')).toBe(true);
    expect(isCustomServiceName('slack')).toBe(false);
    expect(isCustomServiceName('claude-ai')).toBe(false);
    expect(isCustomServiceName('my-gitlab')).toBe(false);
  });
});

describe('a registration', () => {
  it('has the bare origin as its base URL', () => {
    expect(baseApiUrlForDomain('api.example.com', 'https')).toBe('https://api.example.com/');
    expect(baseApiUrlForDomain('api.example.com', 'http')).toBe('http://api.example.com/');
  });

  it('is under one of two schemes', () => {
    expect(validateScheme('HTTPS')).toBe('https');
    expect(validateScheme(' http ')).toBe('http');
    expect(() => validateScheme('ftp')).toThrow(CustomServiceError);
  });

  it.each([
    ['https://example.com/', 'https'],
    ['HTTP://example.com/', 'http'],
    ['ftp://example.com/', null],
    ['::', null],
  ])('with the base URL %s has the scheme %s', (baseApiUrl, expected) => {
    expect(schemeFromBaseApiUrl(baseApiUrl)).toBe(expected);
  });

  it.each([
    ['https://example.com/', 'example.com'],
    ['https://EXAMPLE.com/', 'example.com'],
    ['https://example.com:8443/', 'example.com'],
    ['https://example.com/v1/api', 'example.com'],
    ['not a url', null],
    ['', null],
  ])('with the base URL %j has the domain %s', (baseApiUrl, expected) => {
    expect(domainFromBaseApiUrl(baseApiUrl)).toBe(expected);
  });

  it('with no sign-in is its base URL alone', () => {
    expect(buildCustomServiceRegistration('example.com', 'https', null, null)).toEqual({
      baseApiUrl: 'https://example.com/',
    });
    expect(buildCustomServiceRegistration('example.com', 'http', null, null)).toEqual({
      baseApiUrl: 'http://example.com/',
    });
  });

  it('with a sign-in holds the flow as it was given', () => {
    const login = loginOf('https://accounts.example.com/login', 'cookie-capture', {
      cookieKeys: ['session', 'csrf'],
      cookieUrl: 'https://example.com/',
    });

    expect(buildCustomServiceRegistration('example.com', 'https', login, null)).toEqual({
      baseApiUrl: 'https://example.com/',
      loginUrl: 'https://accounts.example.com/login',
      loginFlow: {
        name: 'cookie-capture',
        params: { cookieKeys: ['session', 'csrf'], cookieUrl: 'https://example.com/' },
      },
    });
  });

  it('is read back as the sign-in it was given, and as none when it has none', () => {
    const params = { cookieKeys: ['session'], cookieUrl: 'https://example.com/' };
    const withLogin = buildCustomServiceRegistration(
      'example.com',
      'https',
      loginOf('https://accounts.example.com/login', 'cookie-capture', params),
      null
    );
    const withoutLogin = buildCustomServiceRegistration('example.com', 'https', null, null);

    expect(registrationLoginUrl(withLogin)).toBe('https://accounts.example.com/login');
    expect(registrationLoginFlowName(withLogin)).toBe('cookie-capture');
    expect(registrationLoginFlowParams(withLogin)).toEqual(params);
    expect(registrationLoginUrl(withoutLogin)).toBeNull();
    expect(registrationLoginFlowName(withoutLogin)).toBeNull();
    expect(registrationLoginFlowParams(withoutLogin)).toEqual({});
    expect(registrationLoginFlowParams({ loginUrl: 'https://example.com/', loginFlow: { name: 'mcp' } })).toEqual({});
  });

  it('holds a header under a key of its own, and takes no header beside a sign-in', () => {
    const registration = buildCustomServiceRegistration('example.com', 'https', null, 'X-Api-Key: {token}');

    expect(registration).toEqual({ baseApiUrl: 'https://example.com/', mindsCredentialHeader: 'X-Api-Key: {token}' });
    expect(registrationCredentialHeader(registration)).toBe('X-Api-Key: {token}');
    expect(registrationCredentialHeader(buildCustomServiceRegistration('example.com', 'https', null, null))).toBeNull();
    expect(() =>
      buildCustomServiceRegistration(
        'example.com',
        'https',
        loginOf('https://example.com/login', 'cookie-capture', { cookieKeys: ['s'] }),
        'X-Api-Key: {token}'
      )
    ).toThrow('not both');
  });

  it('pins its scope to the domain and the scheme', () => {
    expect(buildCustomServiceScopeSchema('example.com', 'http')).toEqual({
      properties: { domain: { const: 'example.com' }, protocol: { const: 'http' } },
      required: ['domain', 'protocol'],
    });
  });
});

describe('a browser sign-in', () => {
  const accepted: readonly (readonly [string, LoginFlow, JsonObject])[] = [
    ['https://example.com/login', 'cookie-capture', { cookieKeys: ['session'] }],
    ['http://example.com/login', 'cookie-capture', { cookieKeys: ['a', 'b'], cookieUrl: 'https://api.example.com/' }],
    [
      'https://app.example.com/auth/login',
      'token-capture',
      { tokenUrl: 'https://app.example.com/api/auth/session', tokenField: 'data.accessToken' },
    ],
    [
      'https://example.com/login',
      'token-capture',
      { tokenUrl: 'https://example.com/s', tokenField: 't', header: 'X-Token: {token}' },
    ],
    ['https://example.com/authorize', 'mcp', MCP_PARAMS],
    [
      'https://auth.example.com/authorize',
      'mcp',
      {
        mcpEndpoint: 'https://example.com/mcp',
        tokenEndpoint: 'https://auth.example.com/oauth/token',
        registrationEndpoint: 'https://auth.example.com/oauth/register',
        scopes: ['read', 'write'],
        issuesRefreshTokens: false,
      },
    ],
    [
      'https://auth.atlassian.com/authorize',
      'mcp',
      {
        mcpEndpoint: 'https://example.com/mcp',
        tokenEndpoint: 'https://auth.atlassian.com/oauth/token',
        registrationEndpoint: 'https://auth.atlassian.com/dcr/register',
      },
    ],
  ];
  it.each(accepted)('at %s with the %s flow is accepted', (url, flow, flowParams) => {
    expect(() => {
      validateLoginFlow('example.com', 'https', loginOf(url, flow, flowParams));
    }).not.toThrow();
  });

  it('is accepted at the parent of the domain', () => {
    expect(() => {
      validateLoginFlow(
        'mcp.otter.ai',
        'https',
        loginOf('https://otter.ai/oauth2/authorize', 'mcp', {
          mcpEndpoint: 'https://mcp.otter.ai/mcp',
          tokenEndpoint: 'https://otter.ai/oauth/token',
          registrationEndpoint: 'https://otter.ai/oauth/register',
        })
      );
      validateLoginFlow(
        'app.example.com',
        'https',
        loginOf('https://example.com/login', 'cookie-capture', { cookieKeys: ['s'] })
      );
    }).not.toThrow();
  });

  it.each(['https://auth.example.com/login', 'https://com/login', 'https://notexample.com/login'])(
    'at %s is refused for a domain it is no parent or child of',
    (url) => {
      expect(() => {
        validateLoginFlow('mcp.example.com', 'https', loginOf(url, 'cookie-capture', { cookieKeys: ['s'] }));
      }).toThrow('login_url must be on mcp.example.com');
    }
  );

  const rejected: readonly (readonly [string, LoginFlow, JsonObject, string])[] = [
    ['https://evil.test/login', 'cookie-capture', { cookieKeys: ['s'] }, 'login_url must be on example.com'],
    ['ftp://example.com/login', 'cookie-capture', { cookieKeys: ['s'] }, 'http or https'],
    [
      'https://example.com/login',
      'cookie-capture',
      { cookieKeys: ['s'], cookieUrl: 'https://evil.test/' },
      'cookieUrl must be on example.com',
    ],
    [
      'https://example.com/login',
      'token-capture',
      { tokenUrl: 'https://evil.test/session', tokenField: 't' },
      'tokenUrl must be on example.com',
    ],
    ['https://example.com/login', 'cookie-capture', { cookieKeys: [] }, 'at least one cookie'],
    ['https://example.com/login', 'cookie-capture', { cookieKeys: ['s', ''] }, 'none empty'],
    ['https://example.com/login', 'cookie-capture', { cookieUrl: 'https://example.com/' }, 'cookieKeys'],
    ['https://example.com/login', 'cookie-capture', { cookieKeys: ['s'], cookie_keys: ['s'] }, 'cookie_keys'],
    ['https://example.com/login', 'cookie-capture', { cookieKeys: 's' }, 'cookieKeys'],
    ['https://example.com/login', 'token-capture', { tokenUrl: 'https://example.com/s' }, 'tokenField'],
    ['https://example.com/login', 'token-capture', { tokenUrl: 'https://example.com/s', tokenField: '' }, 'non-empty'],
    [
      'https://example.com/login',
      'token-capture',
      { tokenUrl: 'https://example.com/s', tokenField: 't', header: 'X-Token: nope' },
      '{token}',
    ],
    [
      'https://example.com/login',
      'token-capture',
      { tokenUrl: 'https://example.com/s', tokenField: 't', header: 'Bearer {token}' },
      'header line',
    ],
    [
      'https://example.com/login',
      'token-capture',
      { tokenUrl: 'https://example.com/s', tokenField: 't', header: 'Host: {token}' },
      'Host',
    ],
    ['https://example.com/login', 'token-capture', { cookieKeys: ['s'] }, 'cookieKeys'],
    [
      'https://example.com/authorize',
      'mcp',
      { ...MCP_PARAMS, mcpEndpoint: 'https://mcp.example.com/mcp' },
      'mcpEndpoint must be on the origin https://example.com',
    ],
    [
      'https://example.com/authorize',
      'mcp',
      { ...MCP_PARAMS, mcpEndpoint: 'http://example.com/mcp' },
      'mcpEndpoint must be on the origin https://example.com',
    ],
    [
      'https://example.com/authorize',
      'mcp',
      { ...MCP_PARAMS, mcpEndpoint: 'https://example.com:8443/mcp' },
      'mcpEndpoint must be on the origin https://example.com',
    ],
    [
      'https://example.com/authorize',
      'mcp',
      { ...MCP_PARAMS, mcpEndpoint: 'https://evil.test/mcp' },
      'mcpEndpoint must be on the origin https://example.com',
    ],
    [
      'https://example.com/authorize',
      'mcp',
      { ...MCP_PARAMS, mcpEndpoint: 'https://example.com:port/mcp' },
      'mcpEndpoint is not a valid URL',
    ],
    // The parser reads the backslash as a slash, and whatever reads the text another way would take it for the host.
    [
      'https://example.com/authorize',
      'mcp',
      { ...MCP_PARAMS, mcpEndpoint: 'https://example.com\\bucket/mcp' },
      'mcpEndpoint is not a valid URL',
    ],
    [
      'https://example.com/authorize',
      'mcp',
      { ...MCP_PARAMS, mcpEndpoint: 'https://example.com/m\tcp' },
      'mcpEndpoint is not a valid URL',
    ],
    [
      'https://example.com/authorize',
      'mcp',
      { ...MCP_PARAMS, mcpEndpoint: 'https://example.com/m\u0085cp' },
      'mcpEndpoint is not a valid URL',
    ],
    // The parser drops a port that is the scheme's own, and the origin a service is registered under names none.
    [
      'https://example.com/authorize',
      'mcp',
      { ...MCP_PARAMS, mcpEndpoint: 'https://example.com:443/mcp' },
      'mcpEndpoint must be on the origin https://example.com',
    ],
    [
      'https://example.com/authorize',
      'mcp',
      { ...MCP_PARAMS, tokenEndpoint: 'ftp://example.com/token' },
      'tokenEndpoint must be an http or https URL',
    ],
    [
      'https://example.com/authorize',
      'mcp',
      { ...MCP_PARAMS, registrationEndpoint: 'not a url' },
      'registrationEndpoint must be an http or https URL',
    ],
    ['not a url', 'mcp', MCP_PARAMS, 'login_url must be an http or https URL'],
    [
      'https://example.com/authorize',
      'mcp',
      { mcpEndpoint: 'https://example.com/mcp', tokenEndpoint: 'https://example.com/token' },
      'registrationEndpoint',
    ],
    ['https://example.com/authorize', 'mcp', { ...MCP_PARAMS, scopes: ['read', ''] }, 'empty scope'],
    ['https://example.com/authorize', 'mcp', { ...MCP_PARAMS, scopes: 'read' }, 'scopes'],
    ['https://example.com/authorize', 'mcp', { ...MCP_PARAMS, issuesRefreshTokens: 'no' }, 'issuesRefreshTokens'],
    ['https://example.com/authorize', 'mcp', { ...MCP_PARAMS, authorizationEndpoint: 'x' }, 'authorizationEndpoint'],
  ];
  it.each(rejected)('at %s with the %s flow and %j is refused, naming %s', (url, flow, flowParams, fragment) => {
    const validate = (): void => {
      validateLoginFlow('example.com', 'https', loginOf(url, flow, flowParams));
    };

    expect(validate).toThrow(CustomServiceError);
    expect(validate).toThrow(fragment);
  });

  it('holds an MCP endpoint to the scheme the service is registered under', () => {
    const login = loginOf('http://intranet.lan/authorize', 'mcp', {
      mcpEndpoint: 'http://intranet.lan/mcp',
      tokenEndpoint: 'http://intranet.lan/token',
      registrationEndpoint: 'http://intranet.lan/register',
    });

    expect(() => {
      validateLoginFlow('intranet.lan', 'http', login);
    }).not.toThrow();
    expect(() => {
      validateLoginFlow('intranet.lan', 'https', login);
    }).toThrow('origin https://intranet.lan');
  });

  const validateMcpEndpoint = (mcpEndpoint: string): void => {
    validateLoginFlow(
      'example.com',
      'https',
      loginOf('https://example.com/authorize', 'mcp', { ...MCP_PARAMS, mcpEndpoint })
    );
  };

  // What a server publishes about its sign-in is read at the MCP endpoint's path behind a well-known prefix.
  it.each([
    'https://example.com/../../user/repo/raw/meta.json',
    'https://example.com/mcp/..',
    'https://example.com/a/./mcp',
    'https://example.com/%2e%2E/user/meta.json',
    'https://example.com/.%2e/user/meta.json',
    'https://example.com/..%2f..%2Fuser/meta.json',
    'https://example.com/mcp%5c..%5cuser',
  ])('is refused for the MCP endpoint %s, whose path climbs', (mcpEndpoint) => {
    const validate = (): void => {
      validateMcpEndpoint(mcpEndpoint);
    };

    expect(validate).toThrow(CustomServiceError);
    expect(validate).toThrow("mcpEndpoint must not hold a '.' or '..' path segment");
  });

  it.each([
    'https://example.com',
    'https://example.com/.well-known/mcp',
    'https://example.com/v1.2/mcp',
    'https://example.com/mcp...',
    'https://example.com/mcp?next=/../elsewhere',
  ])('is accepted for the MCP endpoint %s, whose path climbs nowhere', (mcpEndpoint) => {
    expect(() => {
      validateMcpEndpoint(mcpEndpoint);
    }).not.toThrow();
  });
});

describe('a URL of a browser sign-in', () => {
  const validateLogin = (url: string, flow: LoginFlow, flowParams: JsonObject): void => {
    validateLoginFlow('example.com', 'https', loginOf(url, flow, flowParams));
  };
  const validateOnDomain = (loginUrl: string, tokenEndpoint: string, registrationEndpoint: string): void => {
    validateMcpLoginOnDomain(
      'example.com',
      loginUrl,
      mcpParamsOf({ mcpEndpoint: 'https://example.com/mcp', tokenEndpoint, registrationEndpoint })
    );
  };
  // Every place a URL is taken, with the rule that place holds a URL's host to.
  const places: readonly (readonly [string, 'ANY_HOST' | 'THE_DOMAIN', (url: string) => void])[] = [
    [
      'the login URL of a capture flow',
      'THE_DOMAIN',
      (url) => validateLogin(url, 'cookie-capture', { cookieKeys: ['s'] }),
    ],
    [
      'cookieUrl',
      'THE_DOMAIN',
      (url) => validateLogin('https://example.com/login', 'cookie-capture', { cookieKeys: ['s'], cookieUrl: url }),
    ],
    [
      'tokenUrl',
      'THE_DOMAIN',
      (url) => validateLogin('https://example.com/login', 'token-capture', { tokenUrl: url, tokenField: 't' }),
    ],
    ['the login URL of the mcp flow', 'ANY_HOST', (url) => validateLogin(url, 'mcp', MCP_PARAMS)],
    [
      'mcpEndpoint',
      'THE_DOMAIN',
      (url) => validateLogin('https://example.com/authorize', 'mcp', { ...MCP_PARAMS, mcpEndpoint: url }),
    ],
    [
      'tokenEndpoint',
      'ANY_HOST',
      (url) => validateLogin('https://example.com/authorize', 'mcp', { ...MCP_PARAMS, tokenEndpoint: url }),
    ],
    [
      'registrationEndpoint',
      'ANY_HOST',
      (url) => validateLogin('https://example.com/authorize', 'mcp', { ...MCP_PARAMS, registrationEndpoint: url }),
    ],
    [
      'the login URL of a server that publishes nothing',
      'THE_DOMAIN',
      (url) => validateOnDomain(url, 'https://example.com/token', 'https://example.com/register'),
    ],
    [
      'the tokenEndpoint of a server that publishes nothing',
      'THE_DOMAIN',
      (url) => validateOnDomain('https://example.com/authorize', url, 'https://example.com/register'),
    ],
    [
      'the registrationEndpoint of a server that publishes nothing',
      'THE_DOMAIN',
      (url) => validateOnDomain('https://example.com/authorize', 'https://example.com/token', url),
    ],
  ];

  // The parser reads `example.com` as the host of each, out of what the text gives as a path or behind credentials.
  const misread = [
    'https:example.com/x',
    'https:/example.com/x',
    'https:example.com:8443/mcp',
    'https:///example.com:8443/mcp',
    'https:////example.com/mcp',
    'https://u:p@example.com/mcp',
    'https://u@example.com/mcp',
    'https://@example.com/mcp',
    'https://evil.test@example.com/mcp',
  ];
  describe.each(places)('as %s', (_place, _rule, validate) => {
    it('is accepted when it is written out on the domain', () => {
      expect(() => {
        validate('https://example.com/mcp');
      }).not.toThrow();
    });

    it.each(misread)('is refused when it is written %s', (url) => {
      expect(() => {
        validate(url);
      }).toThrow(CustomServiceError);
    });
  });

  // The parser decodes and folds each of these hosts into `example.com`, which is not what the text names.
  const rewrittenHosts = [
    'https://ex%61mple.com/mcp',
    'https://example。com/mcp',
    'https://ｅxample.com/mcp',
    'https://exa\u00admple.com/mcp',
  ];
  describe.each(places.filter(([, rule]) => rule === 'THE_DOMAIN'))('as %s', (_place, _rule, validate) => {
    it.each(rewrittenHosts)('is refused when its host is written %s', (url) => {
      expect(() => {
        validate(url);
      }).toThrow(CustomServiceError);
    });
  });
});

describe('the endpoints of an MCP sign-in whose server publishes nothing', () => {
  const paramsOf = (mcpEndpoint: string, tokenEndpoint: string, registrationEndpoint: string) =>
    mcpParamsOf({ mcpEndpoint, tokenEndpoint, registrationEndpoint });

  it.each([
    ['https://otter.ai/oauth2/authorize', 'https://otter.ai/oauth/token', 'https://otter.ai/oauth/register'],
    ['https://mcp.otter.ai/authorize', 'https://auth.mcp.otter.ai/token', 'https://mcp.otter.ai/register'],
  ])('are accepted with the domain: %s, %s, %s', (loginUrl, tokenEndpoint, registrationEndpoint) => {
    expect(() => {
      validateMcpLoginOnDomain(
        'mcp.otter.ai',
        loginUrl,
        paramsOf('https://mcp.otter.ai/mcp', tokenEndpoint, registrationEndpoint)
      );
    }).not.toThrow();
  });

  it.each([
    ['https://auth.atlassian.com/authorize', 'https://mcp.trello.com/t', 'https://mcp.trello.com/r', 'login_url'],
    ['https://mcp.trello.com/a', 'https://api.trello.com/token', 'https://mcp.trello.com/r', 'tokenEndpoint'],
    ['https://mcp.trello.com/a', 'https://mcp.trello.com/t', 'https://evil.test/register', 'registrationEndpoint'],
  ])('are refused with a stranger: %s, %s, %s', (loginUrl, tokenEndpoint, registrationEndpoint, fragment) => {
    expect(() => {
      validateMcpLoginOnDomain(
        'mcp.trello.com',
        loginUrl,
        paramsOf('https://mcp.trello.com/mcp', tokenEndpoint, registrationEndpoint)
      );
    }).toThrow(`${fragment} must be on mcp.trello.com`);
  });
});

describe('the header a typed value is sent under', () => {
  it.each([
    'Authorization: Bearer {token}',
    'X-Api-Key: {token}',
    'x-api-key:{token}',
    'Authorization: Token {token}',
    'Cookie: session={token}; theme=dark',
    'Authorization: Bearer\t{token}',
  ])('may be %j', (header) => {
    expect(validateCredentialHeader(header, 'header')).toBe(header);
  });

  it.each([
    '',
    'X-Api-Key',
    'X-Api-Key: nope',
    'Bearer {token}',
    '{token}: X-Api-Key',
    ': {token}',
    'X Api Key: {token}',
    'X-Api-Key\n: {token}',
    'X-Api-Key: {token}\n',
    'X-Api-Key: {token}\r\nHost: evil.example',
    'Host: {token}',
    'host: {token}',
    'X-Latchkey-Gateway-Password: {token}',
    'x-latchkey-anything: {token}',
  ])('may not be %j', (header) => {
    expect(() => validateCredentialHeader(header, 'header')).toThrow(CustomServiceError);
  });
});

describe('the custom services of a config', () => {
  it('are described from their registrations', () => {
    const [service] = listCustomServices(
      { custom_api_example_com: { baseApiUrl: 'https://api.example.com/' } },
      new Set(),
      () => undefined
    );

    expect(service).toEqual({
      name: 'custom_api_example_com',
      domain: 'api.example.com',
      scheme: 'https',
      registration: { baseApiUrl: 'https://api.example.com/' },
    });
    expect(service === undefined ? null : customServiceEntry(service)).toEqual({
      name: 'custom_api_example_com',
      displayName: 'https://api.example.com',
      kind: 'REGISTERED',
      scopes: [
        {
          serviceName: 'custom_api_example_com',
          scope: 'custom_api_example_com',
          displayName: 'https://api.example.com',
          description: 'Requests to https://api.example.com/.',
          permissions: [],
          scopeSchema: {
            properties: { domain: { const: 'api.example.com' }, protocol: { const: 'https' } },
            required: ['domain', 'protocol'],
          },
        },
      ],
    });
  });

  it('keep the scheme of a service registered over http', () => {
    const [service] = listCustomServices(
      { custom_intranet_example: { baseApiUrl: 'http://intranet.example/' } },
      new Set(),
      () => undefined
    );

    expect(service?.scheme).toBe('http');
    expect(service?.domain).toBe('intranet.example');
  });

  it('are not the registrations made by anything else', () => {
    expect(
      describedNames({
        'claude-ai': { baseApiUrl: 'https://claude.ai/' },
        'my-gitlab': { baseApiUrl: 'https://gitlab.internal/', serviceFamily: 'gitlab' },
        custom_example_com: { baseApiUrl: 'https://example.com/' },
      })
    ).toEqual(['custom_example_com']);
  });

  const unreadable: readonly JsonValue[] = [
    'not-an-object',
    {},
    { baseApiUrl: 7 },
    { baseApiUrl: 'not a url' },
    { baseApiUrl: 'ftp://example.com/' },
  ];
  it.each(unreadable)('leave out the registration %j, and keep the others', (badRegistration) => {
    const reported: string[] = [];

    const services = listCustomServices(
      { custom_broken: badRegistration, custom_example_com: { baseApiUrl: 'https://example.com/' } },
      new Set(),
      (name) => reported.push(name)
    );

    expect(services.map((service) => service.name)).toEqual(['custom_example_com']);
    expect(reported).toEqual(['custom_broken']);
  });

  it('leave out one whose name a shipped service holds', () => {
    expect(
      describedNames({ custom_example_com: { baseApiUrl: 'https://example.com/' } }, ['custom_example_com'])
    ).toEqual([]);
  });
});
