import { DoorwayError } from '../errors.js';
import { isSafeName } from '../machine/files.js';
import { customMetadataConstGate, referencedSchemaName } from './accountScopes.js';
import {
  compareText,
  isJsonArray,
  isJsonObject,
  isStringArray,
  memberOf,
  parseJson,
  type JsonValue,
} from './json.js';
import { listRules, schemasOf, type PolicyDocument } from './policyFile.js';

/**
 * Where a service's requests leave from. A machine's rules file gives each
 * service a route: the places its requests may leave from, in the order the
 * machine's curl router tries them. A place is one desktop, named by its
 * device id, or the machine itself. A service the file does not name leaves
 * from the machine.
 *
 * A rule of the policy, gated on a desktop's device id, is what makes that
 * desktop accept the requests a route sends it.
 */

/** The one hop of a route that is no desktop: the machine itself, which is only ever the last hop. */
export const SELF_HOP = 'self';

/** What the key of every rule that lets a desktop send a scope's requests out starts with. */
export const DESKTOP_EGRESS_SCOPE_KEY_PREFIX = 'desktop-egress:';
const DEVICE_ID_METADATA_KEY = 'deviceId';
const ACCOUNT_METADATA_KEY = 'account';

/** A rules file is not one the machine's router could follow. */
export class DesktopEgressError extends DoorwayError {}

/** The hops of one route, in the order they are tried. */
export type DesktopEgressRoute = readonly string[];

/** One rule of a policy that lets one desktop send the requests of one scope out. */
export interface DesktopEgressGrant {
  readonly scope: string;
  readonly deviceId: string;
}

export interface DesktopEgressRules {
  /** The route of each service the file gives one, a service at the machine alone left out. */
  readonly routeByServiceName: ReadonlyMap<string, DesktopEgressRoute>;
  // CLEANUP: goes with the boolean branch of the reader below, once no machine holds a rules file from before routes.
  /** The services a file from before routes turned on with a bare `true`, whose routes follow from the grants. */
  readonly legacyEnabledServiceNames: readonly string[];
}

function isSelfOnly(route: DesktopEgressRoute): boolean {
  return route.length === 1 && route[0] === SELF_HOP;
}

/** Why hops do not form a route, or null when they do. */
export function describeInvalidHops(hops: readonly string[]): string | null {
  if (hops.length === 0) {
    return 'a route must name at least one place for requests to leave from';
  }
  if (new Set(hops).size !== hops.length) {
    return 'a route must not name the same place twice';
  }
  if (hops.slice(0, -1).includes(SELF_HOP)) {
    return `'${SELF_HOP}' must come last in a route, because nothing after the machine itself would ever be tried`;
  }
  const invalidHop = hops.find((hop) => hop !== SELF_HOP && !isSafeName(hop));
  return invalidHop === undefined ? null : `'${invalidHop}' is neither '${SELF_HOP}' nor a device id`;
}

function parseRoute(serviceName: string, value: JsonValue): DesktopEgressRoute {
  if (!isStringArray(value)) {
    throw new DesktopEgressError(`The route of ${serviceName} must be a list of hops.`);
  }
  const problem = describeInvalidHops(value);
  if (problem !== null) {
    throw new DesktopEgressError(`The route of ${serviceName} cannot be used: ${problem}.`);
  }
  return value;
}

/**
 * Read the text of a rules file. Anything that is not a rules file is
 * refused, a rule that is not a route included: a guess at one would answer
 * a route the machine's router does not follow.
 */
export function parseDesktopEgressRules(text: string): DesktopEgressRules {
  let parsed: JsonValue;
  try {
    parsed = parseJson(text);
  } catch (error) {
    if (error instanceof SyntaxError) {
      throw new DesktopEgressError('The rules of where requests leave from are not JSON.');
    }
    throw error;
  }
  if (!isJsonObject(parsed)) {
    throw new DesktopEgressError('The rules of where requests leave from must be one JSON object keyed by service.');
  }
  const routeByServiceName = new Map<string, DesktopEgressRoute>();
  const legacyEnabledServiceNames: string[] = [];
  for (const [serviceName, value] of Object.entries(parsed)) {
    if (typeof value === 'boolean') {
      if (value) {
        legacyEnabledServiceNames.push(serviceName);
      }
      continue;
    }
    const route = parseRoute(serviceName, value);
    if (!isSelfOnly(route)) {
      routeByServiceName.set(serviceName, route);
    }
  }
  return { routeByServiceName, legacyEnabledServiceNames };
}

function resolveDesktopEgressScope(schema: JsonValue | undefined): DesktopEgressGrant | null {
  const members = isJsonObject(schema) ? memberOf(schema, 'allOf') : undefined;
  if (!isJsonArray(members)) {
    return null;
  }
  const scopes = members.map(referencedSchemaName).filter((name) => name !== null);
  const deviceIds = members
    .map((member) => customMetadataConstGate(member, DEVICE_ID_METADATA_KEY))
    .filter((deviceId) => deviceId !== null);
  const isAccountGated = members.some((member) => customMetadataConstGate(member, ACCOUNT_METADATA_KEY) !== null);
  const scope = scopes[0];
  const deviceId = deviceIds[0];
  // Exactly one of each and no account: anything else is not the generated shape, and is not guessed at.
  if (
    scopes.length !== 1 ||
    deviceIds.length !== 1 ||
    isAccountGated ||
    scope === undefined ||
    deviceId === undefined
  ) {
    return null;
  }
  return { scope, deviceId };
}

/** Every rule of a policy that lets a desktop send a scope's requests out, in the order the policy lists them. */
export function listDesktopEgressGrants(policy: PolicyDocument): readonly DesktopEgressGrant[] {
  const schemas = schemasOf(policy);
  return listRules(policy)
    .filter((rule) => rule.key.startsWith(DESKTOP_EGRESS_SCOPE_KEY_PREFIX))
    .map((rule) => resolveDesktopEgressScope(memberOf(schemas, rule.key)))
    .filter((grant) => grant !== null);
}

// CLEANUP: goes with `legacyEnabledServiceNames`, once no machine holds a rules file from before routes.
/**
 * The route of a service that was turned on before routes existed. The rules
 * file then said only that its requests went to a desktop, and a desktop
 * sent them out when it held a grant on every scope of the service. So the
 * route goes through each such desktop, in the order the policy names them.
 */
function routeFromGrants(serviceScopes: readonly string[], grants: readonly DesktopEgressGrant[]): DesktopEgressRoute {
  if (serviceScopes.length === 0) {
    return [SELF_HOP];
  }
  const deviceIds = [...new Set(grants.map((grant) => grant.deviceId))];
  const forwarders = deviceIds.filter(
    (deviceId) =>
      deviceId !== SELF_HOP &&
      isSafeName(deviceId) &&
      serviceScopes.every((scope) => grants.some((grant) => grant.deviceId === deviceId && grant.scope === scope))
  );
  return forwarders.length === 0 ? [SELF_HOP] : forwarders;
}

/**
 * The route of every service a rules file sends anywhere but the machine
 * alone. A service from before routes that the catalog does not know has no
 * scope to look its grants up by, so it stays at the machine.
 */
export function resolveDesktopEgressRoutes(
  rules: DesktopEgressRules,
  grants: readonly DesktopEgressGrant[],
  scopesOfService: (serviceName: string) => readonly string[]
): ReadonlyMap<string, DesktopEgressRoute> {
  const routeByServiceName = new Map(rules.routeByServiceName);
  for (const serviceName of rules.legacyEnabledServiceNames) {
    const route = routeFromGrants(scopesOfService(serviceName), grants);
    if (!isSelfOnly(route)) {
      routeByServiceName.set(serviceName, route);
    }
  }
  return routeByServiceName;
}

/**
 * The text of the rules file that gives each service its route. A service
 * whose requests leave from the machine alone is left out, which is what the
 * router does with a service the file does not name.
 */
export function serializeDesktopEgressRules(routeByServiceName: ReadonlyMap<string, DesktopEgressRoute>): string {
  const rules = Object.fromEntries(
    [...routeByServiceName]
      .filter(([, route]) => !isSelfOnly(route))
      .sort(([left], [right]) => compareText(left, right))
      .map(([serviceName, route]) => [serviceName, [...route]])
  );
  return `${JSON.stringify(rules, null, 2)}\n`;
}

/**
 * A route with one desktop put ahead of the places it already names, which
 * stay on it as what is tried next. A route that names the desktop already,
 * wherever on it, is the route as it is.
 */
export function routeWithDesktopFirst(route: DesktopEgressRoute, deviceId: string): DesktopEgressRoute {
  return route.includes(deviceId) ? route : [deviceId, ...route];
}
