import { baselineSelfPermissionNames, FORWARDED_ROUTES_PERMISSION, GATEWAY_SELF_SCOPE } from './baseline.js';
import { memberOf } from './json.js';
import { listRules, schemasOf, type PolicyDocument } from './policyFile.js';

/**
 * The permissions of the rule for the gateway's own routes that are not part
 * of the baseline every policy starts from: the grants for a computer's own
 * features and for the Studio API. They are answered by name, as they are,
 * and what each means is read by whoever shows them.
 */

/**
 * Whether a permission of the gateway's own rule is one every policy of its
 * kind starts with, which no client turns on or off.
 */
function isBaselinePermissionName(name: string): boolean {
  return name === FORWARDED_ROUTES_PERMISSION || baselineSelfPermissionNames().includes(name);
}

// What the name of a grant for a computer's own feature or for the Studio
// API starts with: a shared path, a command, a verb on other workspaces. A
// schema is known for one of these by its name alone, because a policy's
// schemas are one namespace shared with every scope and every generated rule.
const OWN_PERMISSION_NAME_PREFIXES = ['minds-file-server-', 'remote-execution-', 'minds-workspaces-'] as const;
const OWN_PERMISSION_NAMES: ReadonlySet<string> = new Set(['minds-accounts-read']);

export interface OwnPermission {
  readonly name: string;
  readonly isGranted: boolean;
  /** Whether the policy still defines it, which is what lets one that was turned off be turned on again. */
  readonly isDefined: boolean;
}

/** Whether a schema's name is that of a grant for a computer's own feature or for the Studio API. */
export function isOwnPermissionName(name: string): boolean {
  return OWN_PERMISSION_NAMES.has(name) || OWN_PERMISSION_NAME_PREFIXES.some((prefix) => name.startsWith(prefix));
}

/** Every permission of the rule for the gateway's own routes, each once, in the order the policy lists them. */
function gatewaySelfPermissions(policy: PolicyDocument): readonly string[] {
  const merged = new Set<string>();
  for (const rule of listRules(policy)) {
    if (rule.key === GATEWAY_SELF_SCOPE) {
      rule.permissions.forEach((permission) => merged.add(permission));
    }
  }
  return [...merged];
}

/**
 * The granted ones in the order the rule lists them, then the ones the
 * policy only still defines, sorted by name.
 */
export function listOwnPermissions(policy: PolicyDocument): readonly OwnPermission[] {
  const schemas = schemasOf(policy);
  const grantedNames = gatewaySelfPermissions(policy).filter((name) => !isBaselinePermissionName(name));
  const granted = grantedNames.map((name) => ({
    name,
    isGranted: true,
    isDefined: memberOf(schemas, name) !== undefined,
  }));
  const onlyDefined = Object.keys(schemas)
    .filter((name) => isOwnPermissionName(name) && !grantedNames.includes(name))
    .sort()
    .map((name) => ({ name, isGranted: false, isDefined: true }));
  return [...granted, ...onlyDefined];
}
