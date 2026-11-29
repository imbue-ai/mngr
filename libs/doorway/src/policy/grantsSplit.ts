import { existsSync, readFileSync } from 'node:fs';

import { writeFileAtomically } from '../machine/files.js';
import { resolvedSchemaNames } from './accountScopes.js';
import {
  AGENT_LIST_SCOPE,
  baselineSelfPermissionNames,
  FORWARDED_ROUTES_PERMISSION,
  GATEWAY_SELF_SCOPE,
} from './baseline.js';
import { DESKTOP_EGRESS_SCOPE_KEY_PREFIX } from './desktopEgress.js';
import {
  isJsonArray,
  isJsonEqual,
  isJsonObject,
  isStringArray,
  memberOf,
  parseJson,
  type JsonObject,
  type JsonValue,
} from './json.js';
import { isOwnPermissionName } from './ownPermissions.js';
import { listRules, PolicyFileError, schemasOf, type PolicyDocument } from './policyFile.js';

/**
 * Taking what a machine's policy held for the user's computers out of it.
 *
 * A machine's policy once held three kinds of thing in one file: grants for
 * third-party services, grants for features of the user's computers and for
 * the Studio API, and the list of the workspace's agents that may call that
 * API. The last two are each computer's own from the build that splits them,
 * so they leave the machine's policy for a file beside it, from which each
 * computer takes its own part once.
 *
 * CLEANUP: this module goes in phase 14 of specs/web-desktop-consolidation,
 * with the file it writes, once no machine holds a policy from before the
 * split and every computer took its part.
 */

/** Rules and the schemas they name, as a policy file holds them. */
export interface GrantsFragment {
  readonly rules: readonly JsonObject[];
  readonly schemas: JsonObject;
}

export interface SplitPolicy {
  /** The policy without what is a computer's own. */
  readonly policy: PolicyDocument;
  /** What was taken out of it. */
  readonly moved: GrantsFragment;
}

const EMPTY_FRAGMENT: GrantsFragment = { rules: [], schemas: {} };

function isMovedRuleKey(key: string): boolean {
  return key.startsWith(DESKTOP_EGRESS_SCOPE_KEY_PREFIX) || key === AGENT_LIST_SCOPE;
}

/**
 * Split a policy into what stays a machine's and what is a computer's own:
 * every permission of the gateway's own rule that is not baseline, with its
 * schema, the schemas of such permissions that are only defined, every rule
 * that lets a computer send a service's requests out, and the rule whose
 * schema lists the workspace's agents.
 *
 * A schema a moved one refers to and the policy defines, as the scope of a
 * registered service is, goes with it as a copy: the grants for third-party
 * services that stay need it too.
 */
export function splitDeviceGrants(policy: PolicyDocument): SplitPolicy {
  const schemas = schemasOf(policy);
  const kept = new Set([...baselineSelfPermissionNames(), FORWARDED_ROUTES_PERMISSION]);
  const movedRules: JsonObject[] = [];
  const movedSchemaNames = new Set<string>(
    Object.keys(schemas).filter((name) => isOwnPermissionName(name) || isMovedRuleKey(name))
  );
  const replacedRules = new Map<number, JsonObject | null>();
  for (const rule of listRules(policy)) {
    if (rule.key === GATEWAY_SELF_SCOPE) {
      const moved = rule.permissions.filter((name) => !kept.has(name));
      if (moved.length > 0) {
        movedRules.push({ [GATEWAY_SELF_SCOPE]: moved });
        moved.forEach((name) => movedSchemaNames.add(name));
        replacedRules.set(rule.index, { [GATEWAY_SELF_SCOPE]: rule.permissions.filter((name) => kept.has(name)) });
      }
    } else if (isMovedRuleKey(rule.key)) {
      movedRules.push({ [rule.key]: [...rule.permissions] });
      movedSchemaNames.add(rule.key);
      replacedRules.set(rule.index, null);
    }
  }
  if (movedRules.length === 0 && movedSchemaNames.size === 0) {
    return { policy, moved: EMPTY_FRAGMENT };
  }

  const fragmentSchemas: Record<string, JsonValue> = {};
  for (const name of movedSchemaNames) {
    for (const referenced of resolvedSchemaNames(name, schemas)) {
      const definition = memberOf(schemas, referenced);
      if (definition !== undefined) {
        fragmentSchemas[referenced] = definition;
      }
    }
  }
  const rules = memberOf(policy, 'rules');
  return {
    policy: {
      ...policy,
      rules: (isJsonArray(rules) ? rules : []).flatMap((rule, index) => {
        const replacement = replacedRules.get(index);
        if (replacement === undefined) {
          return [rule];
        }
        return replacement === null ? [] : [replacement];
      }),
      schemas: Object.fromEntries(Object.entries(schemas).filter(([name]) => !movedSchemaNames.has(name))),
    },
    moved: { rules: movedRules, schemas: fragmentSchemas },
  };
}

function asJson(fragment: GrantsFragment): JsonObject {
  return { rules: fragment.rules, schemas: fragment.schemas };
}

function ruleKeyOf(rule: JsonObject): string | null {
  const keys = Object.keys(rule);
  return keys.length === 1 && keys[0] !== undefined ? keys[0] : null;
}

/**
 * One fragment that holds what both do: a rule under a key both have holds
 * the permissions of both, and a schema both define is the later one's. So
 * merging what a split moved into what an earlier, interrupted split already
 * wrote loses nothing and repeats nothing.
 */
export function mergeFragments(earlier: GrantsFragment, later: GrantsFragment): GrantsFragment {
  const rules: JsonObject[] = [...earlier.rules];
  for (const rule of later.rules) {
    const key = ruleKeyOf(rule);
    const permissions = key === null ? undefined : rule[key];
    const heldIndex = rules.findIndex((held) => ruleKeyOf(held) === key);
    const held = heldIndex === -1 || key === null ? undefined : rules[heldIndex]?.[key];
    if (key === null || !isStringArray(permissions) || !isStringArray(held)) {
      rules.push(rule);
    } else {
      rules[heldIndex] = { [key]: [...new Set([...held, ...permissions])] };
    }
  }
  return { rules, schemas: { ...earlier.schemas, ...later.schemas } };
}

/**
 * What a machine's policy held for the user's computers before the split, or
 * null for a machine that keeps no such file. Throws `PolicyFileError` for a
 * file that is not a fragment of a policy.
 */
export function readGrantsBeforeSplit(path: string): GrantsFragment | null {
  if (!existsSync(path)) {
    return null;
  }
  let parsed: JsonValue;
  try {
    parsed = parseJson(readFileSync(path, 'utf-8'));
  } catch (error) {
    if (error instanceof SyntaxError) {
      throw new PolicyFileError(`The grants from before the split at ${path} are not JSON.`);
    }
    throw error;
  }
  const rules = isJsonObject(parsed) ? memberOf(parsed, 'rules') : undefined;
  const schemas = isJsonObject(parsed) ? memberOf(parsed, 'schemas') : undefined;
  if (!isJsonArray(rules) || !rules.every(isJsonObject) || !isJsonObject(schemas)) {
    throw new PolicyFileError(`The grants from before the split at ${path} are not rules and the schemas they name.`);
  }
  return { rules, schemas };
}

/**
 * Add what a split moved to the file a machine keeps it in. A file that
 * already holds all of it is left as it is, so that a split that is run
 * again writes nothing.
 */
export function addToGrantsBeforeSplit(path: string, moved: GrantsFragment): void {
  if (moved.rules.length === 0 && Object.keys(moved.schemas).length === 0) {
    return;
  }
  const held = readGrantsBeforeSplit(path);
  const merged = mergeFragments(held ?? EMPTY_FRAGMENT, moved);
  if (held !== null && isJsonEqual(asJson(held), asJson(merged))) {
    return;
  }
  writeFileAtomically(path, `${JSON.stringify(asJson(merged), null, 2)}\n`);
}
