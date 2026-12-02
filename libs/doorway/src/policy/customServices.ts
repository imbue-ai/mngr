import { DoorwayError } from '../errors.js';
import { isJsonObject, isStringArray, memberOf, type JsonObject, type JsonValue } from './json.js';

/**
 * A custom service is one a machine registered for itself, on an agent's
 * request, and not one latchkey or this package ships. It is one entry of
 * latchkey's `config.json`, under `registeredServices`, keyed by a name
 * derived from its origin. Everything else about it follows from that entry:
 * its label, its scope, and the origin the scope pins.
 *
 * The name is never read back into a domain: the domain is read from the
 * entry's `baseApiUrl`, so the naming rule only has to give two origins two
 * names.
 */

/** What marks a registration as one made here, and keeps its name clear of every service latchkey ships. */
export const CUSTOM_SERVICE_NAME_PREFIX = 'custom_';

// Dot-separated labels of ASCII letters, digits and hyphens. An underscore is
// refused because the name swaps `.` for `_`, which is one-to-one only while
// no domain holds one.
const DOMAIN_PATTERN = /^[a-z0-9-]+(?:\.[a-z0-9-]+)*$/;
const MAX_DOMAIN_LENGTH = 253;
// A custom service at the gateway's own address would have credentials put into requests to the gateway's extensions.
const GATEWAY_SELF_HOST = 'latchkey-self.invalid';

export const SCHEMES = ['https', 'http'] as const;
export type Scheme = (typeof SCHEMES)[number];

export const LOGIN_FLOWS = ['cookie-capture', 'token-capture', 'mcp'] as const;
export type LoginFlow = (typeof LOGIN_FLOWS)[number];

export const TOKEN_PLACEHOLDER = '{token}';
/** The header a custom service sends a typed value under when its registration names none. */
export const DEFAULT_CREDENTIAL_HEADER = 'Authorization: Bearer {token}';
/**
 * Where a custom service's header is kept on its registration. Latchkey
 * keeps a key it does not know, so the header travels with the registration.
 */
export const CREDENTIAL_HEADER_REGISTRATION_KEY = 'mindsCredentialHeader';

// An http(s) URL's authority as it is written. The parser also takes
// `https:example.com` and `https:///example.com` for URLs with a host, which
// it reads out of what the text gives as a path, and it drops a port that is
// the scheme's own.
const HTTP_URL_AUTHORITY_PATTERN = /^https?:\/\/([^/?#]*)/i;
// What the URL parser drops or rewrites as it reads: a backslash becomes a
// slash, and white space and control characters go. A URL that holds one is
// not the URL its text says, to anything that reads the text another way.
// U+0085 is white space to the Python that reads a filed request and not to
// `\s` here.
const URL_REWRITTEN_CHARACTER_PATTERN = /[\\\s\x00-\x1f\x7f\u0085]/;
const WRITTEN_PORT_PATTERN = /:[0-9]*$/;
// A path segment that a URL parser or a server resolves away: `.` or `..`,
// with a dot written `%2e` and a separator written `%2f` or `%5c` counted too.
const RESOLVED_PATH_SEGMENT_PATTERN = /(?:^|\/|%2f|%5c)(?:\.|%2e){1,2}(?:\/|%2f|%5c|$)/i;
const HEADER_NAME_PATTERN = /^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/;
// Every control character but a tab. A line break after the checked name would carry a second header behind it.
const HEADER_CONTROL_CHARACTER_PATTERN = /[\x00-\x08\x0a-\x1f\x7f]/;

/** A proposed custom service is not one that can be registered. Its message says why. */
export class CustomServiceError extends DoorwayError {}

/** The domain a custom service was asked for is not one a service can be registered under. */
export class CustomServiceDomainError extends CustomServiceError {}

/** The parameters of the `mcp` login flow, as latchkey keys them. */
export interface McpParams {
  readonly mcpEndpoint: string;
  readonly tokenEndpoint: string;
  readonly registrationEndpoint: string;
}

/** A browser sign-in, as `latchkey services register` takes one. */
export interface CustomServiceLogin {
  readonly url: string;
  readonly flow: LoginFlow;
  readonly flowParams: JsonObject;
}

/**
 * The domain lower-cased, which is the one repair made. Anything else is
 * refused and not fixed, stray whitespace included.
 */
export function validateDomain(rawDomain: string): string {
  const domain = rawDomain.toLowerCase();
  if (domain === '') {
    throw new CustomServiceDomainError('A domain is required.');
  }
  if (domain.length > MAX_DOMAIN_LENGTH) {
    throw new CustomServiceDomainError(`Domain is longer than ${String(MAX_DOMAIN_LENGTH)} characters: ${rawDomain}.`);
  }
  if (!DOMAIN_PATTERN.test(domain)) {
    throw new CustomServiceDomainError(
      `Domain ${rawDomain} is not a bare hostname: expected dot-separated labels of ASCII letters, ` +
        'digits and hyphens (no scheme, port, path, underscore or wildcard; non-ASCII names in punycode).'
    );
  }
  if (domain === GATEWAY_SELF_HOST) {
    throw new CustomServiceDomainError(`Domain ${rawDomain} is the latchkey gateway's own address.`);
  }
  return domain;
}

export function validateScheme(rawScheme: string): Scheme {
  const lowered = rawScheme.trim().toLowerCase();
  const scheme = SCHEMES.find((candidate) => candidate === lowered);
  if (scheme === undefined) {
    throw new CustomServiceError(`scheme must be one of ${[...SCHEMES].sort().join(', ')}, got ${rawScheme}`);
  }
  return scheme;
}

/**
 * The latchkey service name of an origin: `https` and `example.com` give
 * `custom_https_example_com`.
 */
export function customServiceName(domain: string, scheme: string): string {
  return `${CUSTOM_SERVICE_NAME_PREFIX}${scheme}_${domain.replaceAll('.', '_')}`;
}

export function isCustomServiceName(name: string): boolean {
  return name.startsWith(CUSTOM_SERVICE_NAME_PREFIX);
}

/** What a custom service is called wherever it is named: its origin, which cannot misdescribe what it reaches. */
export function customServiceLabel(domain: string, scheme: string): string {
  return `${scheme}://${domain}`;
}

/**
 * The `baseApiUrl` of a custom service, always the bare origin: latchkey
 * picks a service by the start of a URL and the scope matches on the
 * hostname, and only for an origin do the two name the same requests.
 */
export function baseApiUrlForDomain(domain: string, scheme: string): string {
  return `${scheme}://${domain}/`;
}

function parseUrl(rawUrl: string): URL | null {
  return URL.canParse(rawUrl) ? new URL(rawUrl) : null;
}

export function schemeFromBaseApiUrl(baseApiUrl: string): Scheme | null {
  const protocol = parseUrl(baseApiUrl)?.protocol;
  return SCHEMES.find((scheme) => `${scheme}:` === protocol) ?? null;
}

/** The hostname of a `baseApiUrl`, which is what the scope is matched against, or null when it has none. */
export function domainFromBaseApiUrl(baseApiUrl: string): string | null {
  const hostname = parseUrl(baseApiUrl)?.hostname.toLowerCase();
  return hostname === undefined || hostname === '' ? null : hostname;
}

/** The scope schema that pins a request to one scheme and one domain, so a grant covers the origin and nothing else. */
export function buildCustomServiceScopeSchema(domain: string, scheme: string): JsonObject {
  return {
    properties: { domain: { const: domain }, protocol: { const: scheme } },
    required: ['domain', 'protocol'],
  };
}

/**
 * Whether `hostname` is `domain` itself, a subdomain of it, or a parent of it
 * with at least two labels. A parent counts because whoever runs it delegated
 * the child. A sibling does not: telling one from an unrelated domain takes a
 * list of public suffixes.
 */
function isRelatedDomain(hostname: string, domain: string): boolean {
  if (hostname === domain || hostname.endsWith(`.${domain}`)) {
    return true;
  }
  return domain.endsWith(`.${hostname}`) && hostname.includes('.');
}

interface CheckedUrl {
  readonly text: string;
  readonly parsed: URL;
  /**
   * The host as the text names it, lower-cased. The parser decodes `%61` and
   * folds a full-width letter, so the host it reads can be another than the
   * one anything that reads the text another way would reach.
   */
  readonly writtenHost: string;
  readonly isPortWritten: boolean;
}

function validateHttpUrl(rawUrl: JsonValue | undefined, field: string): CheckedUrl {
  if (typeof rawUrl !== 'string' || rawUrl === '') {
    throw new CustomServiceError(`${field} is required and must be a non-empty string.`);
  }
  const authority = HTTP_URL_AUTHORITY_PATTERN.exec(rawUrl)?.[1] ?? '';
  if (authority === '') {
    throw new CustomServiceError(`${field} must be an http or https URL. Got ${rawUrl}.`);
  }
  // What stands before an `@` reads as the host to the eye, and a URL with credentials is one nothing here can fetch.
  if (authority.includes('@')) {
    throw new CustomServiceError(`${field} must not hold a username or a password. Got ${rawUrl}.`);
  }
  const parsed = URL_REWRITTEN_CHARACTER_PATTERN.test(rawUrl) ? null : parseUrl(rawUrl);
  if (parsed === null) {
    throw new CustomServiceError(`${field} is not a valid URL: ${rawUrl}.`);
  }
  return {
    text: rawUrl,
    parsed,
    writtenHost: authority.replace(WRITTEN_PORT_PATTERN, '').toLowerCase(),
    isPortWritten: WRITTEN_PORT_PATTERN.test(authority),
  };
}

/** Hold a URL to the domain, which keeps a sign-in, and what it captures, with the party being approved. */
function validateUrlOnDomain(rawUrl: JsonValue | undefined, field: string, domain: string): void {
  const { text, parsed, writtenHost } = validateHttpUrl(rawUrl, field);
  if (!isRelatedDomain(writtenHost, domain) || !isRelatedDomain(parsed.hostname.toLowerCase(), domain)) {
    throw new CustomServiceError(`${field} must be on ${domain}, a subdomain or a parent domain of it. Got ${text}.`);
  }
}

/**
 * Hold a URL to the origin a service is registered under. Latchkey puts a
 * service's credentials only into requests that start with its `baseApiUrl`,
 * so a sign-in elsewhere would store credentials no request could use.
 */
function validateUrlOnOrigin(rawUrl: JsonValue | undefined, field: string, domain: string, scheme: string): string {
  const { text, parsed, writtenHost, isPortWritten } = validateHttpUrl(rawUrl, field);
  if (
    parsed.protocol !== `${scheme}:` ||
    writtenHost !== domain ||
    parsed.hostname.toLowerCase() !== domain ||
    isPortWritten
  ) {
    throw new CustomServiceError(
      `${field} must be on the origin ${customServiceLabel(domain, scheme)} itself. Got ${text}.`
    );
  }
  return text;
}

/**
 * Refuse an MCP endpoint whose path climbs. What its origin publishes about
 * the sign-in is read at that path behind a well-known prefix, and a path
 * that climbs out of the prefix would have any file on the origin vouch for
 * the sign-in's endpoints.
 */
function refuseClimbingPath(url: string, field: string): void {
  const path = url.replace(HTTP_URL_AUTHORITY_PATTERN, '').split(/[?#]/, 1)[0] ?? '';
  if (RESOLVED_PATH_SEGMENT_PATTERN.test(path)) {
    throw new CustomServiceError(`${field} must not hold a '.' or '..' path segment. Got ${url}.`);
  }
}

function requireKnownParams(params: JsonObject, known: readonly string[]): void {
  const unknown = Object.keys(params).filter((key) => !known.includes(key));
  if (unknown.length > 0) {
    throw new CustomServiceError(`login_flow_params has unknown field(s): ${unknown.join(', ')}.`);
  }
}

/**
 * Check a header line a typed value is sent under: a header name, a colon,
 * the placeholder after it, on one line. `Host` is refused because it would
 * send the credential elsewhere, and the gateway's own headers because they
 * are the gateway's.
 */
export function validateCredentialHeader(header: string, field: string): string {
  const colonIndex = header.indexOf(':');
  const name = colonIndex === -1 ? '' : header.slice(0, colonIndex);
  const rest = colonIndex === -1 ? '' : header.slice(colonIndex + 1);
  if (
    !HEADER_NAME_PATTERN.test(name) ||
    !rest.includes(TOKEN_PLACEHOLDER) ||
    HEADER_CONTROL_CHARACTER_PATTERN.test(rest)
  ) {
    throw new CustomServiceError(
      `${field} must be a header line containing '${TOKEN_PLACEHOLDER}', ` +
        `such as 'Authorization: Bearer ${TOKEN_PLACEHOLDER}'.`
    );
  }
  const lowered = name.toLowerCase();
  if (lowered === 'host' || lowered.startsWith('x-latchkey-')) {
    throw new CustomServiceError(`${field} may not set the Host header or an X-Latchkey-* header.`);
  }
  return header;
}

function validateCookieCaptureParams(params: JsonObject, domain: string): void {
  requireKnownParams(params, ['cookieKeys', 'cookieUrl']);
  const cookieKeys = memberOf(params, 'cookieKeys');
  if (!isStringArray(cookieKeys) || cookieKeys.length === 0 || cookieKeys.some((key) => key === '')) {
    throw new CustomServiceError('login_flow_params.cookieKeys must name at least one cookie, none empty.');
  }
  const cookieUrl = memberOf(params, 'cookieUrl');
  if (cookieUrl !== undefined && cookieUrl !== null) {
    validateUrlOnDomain(cookieUrl, 'login_flow_params.cookieUrl', domain);
  }
}

function validateTokenCaptureParams(params: JsonObject, domain: string): void {
  requireKnownParams(params, ['tokenUrl', 'tokenField', 'header']);
  validateUrlOnDomain(memberOf(params, 'tokenUrl'), 'login_flow_params.tokenUrl', domain);
  const tokenField = memberOf(params, 'tokenField');
  if (typeof tokenField !== 'string' || tokenField === '') {
    throw new CustomServiceError('login_flow_params.tokenField must be a non-empty string.');
  }
  const header = memberOf(params, 'header');
  if (header !== undefined && header !== null) {
    if (typeof header !== 'string') {
      throw new CustomServiceError('login_flow_params.header must be a string.');
    }
    validateCredentialHeader(header, 'login_flow_params.header');
  }
}

function validateMcpParams(params: JsonObject, domain: string, scheme: string): void {
  requireKnownParams(params, ['mcpEndpoint', 'tokenEndpoint', 'registrationEndpoint', 'scopes', 'issuesRefreshTokens']);
  const mcpEndpoint = validateUrlOnOrigin(
    memberOf(params, 'mcpEndpoint'),
    'login_flow_params.mcpEndpoint',
    domain,
    scheme
  );
  refuseClimbingPath(mcpEndpoint, 'login_flow_params.mcpEndpoint');
  validateHttpUrl(memberOf(params, 'tokenEndpoint'), 'login_flow_params.tokenEndpoint');
  validateHttpUrl(memberOf(params, 'registrationEndpoint'), 'login_flow_params.registrationEndpoint');
  const scopes = memberOf(params, 'scopes');
  if (scopes !== undefined && scopes !== null) {
    if (!isStringArray(scopes)) {
      throw new CustomServiceError('login_flow_params.scopes must be a list of strings.');
    }
    if (scopes.some((scope) => scope === '')) {
      throw new CustomServiceError('login_flow_params.scopes must not contain an empty scope.');
    }
  }
  const issuesRefreshTokens = memberOf(params, 'issuesRefreshTokens');
  if (issuesRefreshTokens !== undefined && issuesRefreshTokens !== null && typeof issuesRefreshTokens !== 'boolean') {
    throw new CustomServiceError('login_flow_params.issuesRefreshTokens must be a boolean.');
  }
}

/** The three endpoints of an `mcp` login flow whose parameters `validateLoginFlow` accepted. */
export function mcpParamsOf(flowParams: JsonObject): McpParams {
  const read = (key: string): string => {
    const value = memberOf(flowParams, key);
    if (typeof value !== 'string') {
      throw new CustomServiceError(`login_flow_params.${key} must be a string.`);
    }
    return value;
  };
  return {
    mcpEndpoint: read('mcpEndpoint'),
    tokenEndpoint: read('tokenEndpoint'),
    registrationEndpoint: read('registrationEndpoint'),
  };
}

/**
 * Hold an `mcp` login flow's OAuth endpoints to the domain, as the capture
 * flows' always are. This is what is left for a server that publishes
 * nothing to check the endpoints against: the one assurance that the token
 * endpoint is not the asking agent's own.
 */
export function validateMcpLoginOnDomain(domain: string, loginUrl: string, params: McpParams): void {
  validateUrlOnDomain(loginUrl, 'login_url', domain);
  validateUrlOnDomain(params.tokenEndpoint, 'login_flow_params.tokenEndpoint', domain);
  validateUrlOnDomain(params.registrationEndpoint, 'login_flow_params.registrationEndpoint', domain);
}

/**
 * Refuse a browser sign-in latchkey would not understand or that would take
 * what it captures elsewhere. Every URL of a capture flow is held to the
 * domain. An `mcp` flow's endpoint, where its tokens are used, is held to
 * the origin itself, and its OAuth endpoints only have to be URLs here: they
 * are checked against what the origin publishes when the service is
 * registered.
 */
export function validateLoginFlow(domain: string, scheme: string, login: CustomServiceLogin): void {
  if (login.flow === 'mcp') {
    validateHttpUrl(login.url, 'login_url');
    validateMcpParams(login.flowParams, domain, scheme);
    return;
  }
  validateUrlOnDomain(login.url, 'login_url', domain);
  if (login.flow === 'cookie-capture') {
    validateCookieCaptureParams(login.flowParams, domain);
  } else {
    validateTokenCaptureParams(login.flowParams, domain);
  }
}

/**
 * The `registeredServices` value of a custom service, in latchkey's own
 * shape. With no sign-in the service is registered with its `baseApiUrl`
 * alone, which latchkey reports as one a credential is set for by hand.
 */
export function buildCustomServiceRegistration(
  domain: string,
  scheme: string,
  login: CustomServiceLogin | null,
  credentialHeader: string | null
): JsonObject {
  if (login !== null && credentialHeader !== null) {
    throw new CustomServiceError('A custom service takes either a login flow or a credential header, not both.');
  }
  return {
    baseApiUrl: baseApiUrlForDomain(domain, scheme),
    ...(credentialHeader === null ? {} : { [CREDENTIAL_HEADER_REGISTRATION_KEY]: credentialHeader }),
    ...(login === null
      ? {}
      : { loginUrl: login.url, loginFlow: { name: login.flow, params: { ...login.flowParams } } }),
  };
}

/** The page a registration's browser sign-in opens, or null when it has no sign-in. */
export function registrationLoginUrl(registration: JsonObject): string | null {
  const loginUrl = memberOf(registration, 'loginUrl');
  return typeof loginUrl === 'string' ? loginUrl : null;
}

/** The name of the login flow a registration signs in through, or null when it names none. */
export function registrationLoginFlowName(registration: JsonObject): string | null {
  const loginFlow = memberOf(registration, 'loginFlow');
  const name = isJsonObject(loginFlow) ? memberOf(loginFlow, 'name') : undefined;
  return typeof name === 'string' ? name : null;
}

/** The parameters of the login flow a registration signs in through, empty when it names none. */
export function registrationLoginFlowParams(registration: JsonObject): JsonObject {
  const loginFlow = memberOf(registration, 'loginFlow');
  const params = isJsonObject(loginFlow) ? memberOf(loginFlow, 'params') : undefined;
  return isJsonObject(params) ? params : {};
}

/** The header a registration sends a typed value under, or null when it names none. */
export function registrationCredentialHeader(registration: JsonObject): string | null {
  const header = memberOf(registration, CREDENTIAL_HEADER_REGISTRATION_KEY);
  return typeof header === 'string' ? header : null;
}

/** The header the registration of `serviceName` sends a typed value under, or null for any service but a custom one that names its own. */
export function customServiceCredentialHeader(registeredServices: JsonObject, serviceName: string): string | null {
  if (!isCustomServiceName(serviceName)) {
    return null;
  }
  const registration = memberOf(registeredServices, serviceName);
  return isJsonObject(registration) ? registrationCredentialHeader(registration) : null;
}

export interface CustomServiceDescription {
  readonly name: string;
  readonly domain: string;
  readonly scheme: Scheme;
  readonly registration: JsonObject;
}

/**
 * The custom services of a `registeredServices` block. `config.json` is
 * edited by hand and shared with latchkey, so an entry that cannot be read
 * is reported to `onUnreadable` and left out: one bad registration must not
 * cost the machine its whole catalog.
 */
export function listCustomServices(
  registeredServices: JsonObject,
  shippedServiceNames: ReadonlySet<string>,
  onUnreadable: (name: string, reason: string) => void
): readonly CustomServiceDescription[] {
  const described: CustomServiceDescription[] = [];
  for (const [name, registration] of Object.entries(registeredServices)) {
    if (!isCustomServiceName(name)) {
      continue;
    }
    if (shippedServiceNames.has(name)) {
      // Latchkey skips a registration whose name it ships, without saying so.
      onUnreadable(name, 'it is shadowed by a service this build ships');
      continue;
    }
    if (!isJsonObject(registration)) {
      onUnreadable(name, 'its registration is not a JSON object');
      continue;
    }
    const baseApiUrl = memberOf(registration, 'baseApiUrl');
    if (typeof baseApiUrl !== 'string') {
      onUnreadable(name, 'its registration has no baseApiUrl');
      continue;
    }
    const domain = domainFromBaseApiUrl(baseApiUrl);
    const scheme = schemeFromBaseApiUrl(baseApiUrl);
    if (domain === null || scheme === null) {
      onUnreadable(name, 'its baseApiUrl has no host or no usable scheme');
      continue;
    }
    described.push({ name, domain, scheme, registration });
  }
  return described;
}
