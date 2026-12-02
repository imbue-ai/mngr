import { isJsonArray, isJsonObject, memberOf, type JsonObject, type JsonValue } from './json.js';

/**
 * Checking an `mcp` login flow against what the MCP server itself publishes.
 *
 * Such a flow names three OAuth endpoints: where the browser authorizes,
 * where the authorization code is exchanged for tokens, and where the OAuth
 * client is registered. The token endpoint receives the code together with
 * its verifier, so one run by another party than the authorization endpoint
 * takes the sign-in. The endpoints therefore have to be vouched for by
 * something other than whoever asked for the service.
 *
 * The MCP endpoint's origin, which is the origin the user approves,
 * publishes its authorization servers (RFC 9728), and each of those
 * publishes its endpoints (RFC 8414, or its OpenID Connect equivalent). So
 * trust starts at the approved origin, and a server that signs in through
 * another party's authorization server can be checked as well as one that
 * signs in at its own host.
 */

/**
 * Reads one well-known document: its JSON, or null when the document is
 * absent, unreachable or not JSON. The walk treats every such case alike.
 */
export type FetchJson = (url: string) => Promise<JsonValue | null>;

const PROTECTED_RESOURCE_WELL_KNOWN_PATH = '/.well-known/oauth-protected-resource';
const AUTHORIZATION_SERVER_WELL_KNOWN_PATH = '/.well-known/oauth-authorization-server';
const OPENID_CONFIGURATION_WELL_KNOWN_PATH = '/.well-known/openid-configuration';

/**
 * How many of the authorization servers an MCP server lists are asked for
 * their metadata. A server lists one, or a few. The list is written by a
 * server an agent named, and each entry is up to three documents read over
 * the network, so what a longer list holds beyond this is left unread.
 */
export const MAX_AUTHORIZATION_SERVERS_READ = 5;

// A URL as its text divides, with nothing normalized: an endpoint is compared as it is registered and published.
const URL_PARTS_PATTERN = /^(?:([A-Za-z][A-Za-z0-9+.-]*):)?(?:\/\/([^/?#]*))?([^?#]*)(?:\?([^#]*))?/;

/** The endpoints one authorization server publishes, as far as a login flow needs them. */
export interface PublishedAuthorizationServer {
  readonly issuer: string;
  readonly authorizationEndpoint: string;
  readonly tokenEndpoint: string;
  readonly registrationEndpoint: string | null;
}

export type McpLoginVerdictKind = 'VERIFIED' | 'MISMATCH' | 'UNPUBLISHED';

export interface McpLoginVerdict {
  readonly kind: McpLoginVerdictKind;
  /** Every authorization server whose metadata was read, in the order the MCP server lists them. */
  readonly published: readonly PublishedAuthorizationServer[];
}

interface UrlParts {
  readonly scheme: string;
  readonly authority: string;
  readonly path: string;
  readonly query: string;
}

function splitUrl(url: string): UrlParts {
  const match = URL_PARTS_PATTERN.exec(url);
  return {
    scheme: match?.[1] ?? '',
    authority: match?.[2] ?? '',
    path: match?.[3] ?? '',
    query: match?.[4] ?? '',
  };
}

function originAndPathOf(url: string): { readonly origin: string; readonly path: string } {
  const parts = splitUrl(url);
  return { origin: `${parts.scheme}://${parts.authority}`, path: parts.path.replace(/\/+$/, '') };
}

/**
 * Where the protected resource metadata of an MCP endpoint may be, in the
 * order to try: with the endpoint's path after the well-known segment, then
 * at the origin's root, which is what a client falls back to.
 */
export function protectedResourceMetadataUrls(mcpEndpoint: string): readonly string[] {
  const { origin, path } = originAndPathOf(mcpEndpoint);
  const root = `${origin}${PROTECTED_RESOURCE_WELL_KNOWN_PATH}`;
  return path === '' ? [root] : [`${root}${path}`, root];
}

/**
 * Where an issuer's metadata may be, in the order to try: the OAuth
 * document, then the OpenID one, each with the issuer's path after the
 * well-known segment, and for an issuer with a path the OpenID document
 * under that path, which is where OpenID Connect itself puts it.
 */
export function authorizationServerMetadataUrls(issuer: string): readonly string[] {
  const { origin, path } = originAndPathOf(issuer);
  const candidates = [
    `${origin}${AUTHORIZATION_SERVER_WELL_KNOWN_PATH}${path}`,
    `${origin}${OPENID_CONFIGURATION_WELL_KNOWN_PATH}${path}`,
  ];
  return path === '' ? candidates : [...candidates, `${origin}${path}${OPENID_CONFIGURATION_WELL_KNOWN_PATH}`];
}

async function firstObject(fetchJson: FetchJson, urls: readonly string[]): Promise<JsonObject | null> {
  for (const url of urls) {
    const document = await fetchJson(url);
    if (document !== null && isJsonObject(document)) {
      return document;
    }
  }
  return null;
}

function textField(document: JsonObject, name: string): string | null {
  const value = memberOf(document, name);
  return typeof value === 'string' && value !== '' ? value : null;
}

/**
 * The authorization servers an MCP endpoint publishes, or null when there is
 * nothing to check a login flow against: no metadata, no server named in it,
 * or no named server with metadata of its own that can be read. A server
 * whose metadata lacks an endpoint is left out and not refused, and so is
 * one listed after the first `MAX_AUTHORIZATION_SERVERS_READ`.
 */
export async function publishedAuthorizationServers(
  mcpEndpoint: string,
  fetchJson: FetchJson
): Promise<readonly PublishedAuthorizationServer[] | null> {
  const resourceMetadata = await firstObject(fetchJson, protectedResourceMetadataUrls(mcpEndpoint));
  const issuers = resourceMetadata === null ? undefined : memberOf(resourceMetadata, 'authorization_servers');
  if (!isJsonArray(issuers)) {
    return null;
  }
  const namedIssuers = issuers.filter((issuer): issuer is string => typeof issuer === 'string' && issuer !== '');
  const published: PublishedAuthorizationServer[] = [];
  for (const issuer of namedIssuers.slice(0, MAX_AUTHORIZATION_SERVERS_READ)) {
    const serverMetadata = await firstObject(fetchJson, authorizationServerMetadataUrls(issuer));
    if (serverMetadata === null) {
      continue;
    }
    const authorizationEndpoint = textField(serverMetadata, 'authorization_endpoint');
    const tokenEndpoint = textField(serverMetadata, 'token_endpoint');
    if (authorizationEndpoint === null || tokenEndpoint === null) {
      continue;
    }
    published.push({
      issuer,
      authorizationEndpoint,
      tokenEndpoint,
      registrationEndpoint: textField(serverMetadata, 'registration_endpoint'),
    });
  }
  return published.length === 0 ? null : published;
}

/**
 * Whether two URLs name one endpoint: the scheme and the host whatever their
 * case, the path and the query as they are. A trailing slash counts, because
 * latchkey sends a request to an endpoint exactly as it is registered.
 */
function isSameEndpoint(requested: string, published: string | null): boolean {
  if (published === null) {
    return false;
  }
  const left = splitUrl(requested);
  const right = splitUrl(published);
  return (
    left.scheme.toLowerCase() === right.scheme.toLowerCase() &&
    left.authority.toLowerCase() === right.authority.toLowerCase() &&
    left.path === right.path &&
    left.query === right.query
  );
}

/**
 * Check the three endpoints of an `mcp` login flow against what the MCP
 * endpoint publishes. It is verified when some published authorization
 * server has exactly these three, the login URL being its authorization
 * endpoint. A published server with no registration endpoint never matches,
 * because the flow registers a client there.
 */
export async function verifyMcpLogin(
  mcpEndpoint: string,
  loginUrl: string,
  tokenEndpoint: string,
  registrationEndpoint: string,
  fetchJson: FetchJson
): Promise<McpLoginVerdict> {
  const published = await publishedAuthorizationServers(mcpEndpoint, fetchJson);
  if (published === null) {
    return { kind: 'UNPUBLISHED', published: [] };
  }
  const isVerified = published.some(
    (server) =>
      isSameEndpoint(loginUrl, server.authorizationEndpoint) &&
      isSameEndpoint(tokenEndpoint, server.tokenEndpoint) &&
      isSameEndpoint(registrationEndpoint, server.registrationEndpoint)
  );
  return { kind: isVerified ? 'VERIFIED' : 'MISMATCH', published };
}

/** One line for each published authorization server, for the sentence that says what to ask for again. */
export function describePublishedAuthorizationServers(published: readonly PublishedAuthorizationServer[]): string {
  return published
    .map(
      (server) =>
        `${server.issuer}: authorization endpoint ${server.authorizationEndpoint}, ` +
        `token endpoint ${server.tokenEndpoint}, registration endpoint ${server.registrationEndpoint ?? 'none published'}`
    )
    .join('\n');
}
