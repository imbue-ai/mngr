import { existsSync, mkdirSync, readFileSync } from 'node:fs';
import { dirname } from 'node:path';

import { DoorwayError } from '../errors.js';
import { writeFileAtomically } from '../machine/files.js';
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

/**
 * A policy as its file holds it. A policy file holds more than any operation
 * reads: an operation changes the rules and the schemas it is about, and
 * writes everything else back as it found it.
 */
export type PolicyDocument = JsonObject;

/**
 * The files of one policy: the permissions file, the stamp of its format, and
 * the rules of where requests leave from, with the format this doorway writes
 * the policy in.
 */
export interface PolicyLocation {
  readonly permissionsPath: string;
  readonly formatVersionPath: string;
  readonly rulesPath: string;
  /** The format a policy here is written in by this build, as the stamp beside it names it. */
  readonly formatVersion: number;
  /**
   * Where a machine keeps what its policy held for the user's computers
   * before those grants became each computer's own, or null where no policy
   * was ever split, as on the user's own computer.
   */
  readonly grantsBeforeSplitPath: string | null;
  /** Where the grants that hold for a number of requests are kept, which the policy's own file never holds. */
  readonly limitedGrantsPath: string;
}

export type PolicyFormatState = 'CURRENT' | 'OLD' | 'NEWER';

/**
 * The format of a policy the user's own computer keeps for a workspace on
 * it, which holds the grants for third-party services and the ones for the
 * computer's own features together. The desktop's backend writes and
 * migrates such a policy, so this is the format that backend writes.
 */
export const DESKTOP_POLICY_FORMAT_VERSION = 1;

/**
 * The format of a machine's own policy, which holds grants for third-party
 * services alone. A build from before the grants for a computer's features
 * left a machine's policy would take one in this format for the whole of what
 * a workspace may do, so the `read-state` document answers no such policy.
 */
export const MACHINE_POLICY_FORMAT_VERSION = 2;

/** One rule of the plain shape, `{<key>: [<permission>, ...]}`, and where it is among the rules. */
export interface PolicyRule {
  readonly index: number;
  readonly key: string;
  readonly permissions: readonly string[];
}

/** A policy file or its stamp cannot be read as what it should be. */
export class PolicyFileError extends DoorwayError {}

const EMPTY_POLICY: PolicyDocument = { rules: [] };
const WHOLE_NUMBER_PATTERN = /^[0-9]+$/;

/** The policy a file holds, or one with no rules when there is no file. */
export function readPolicy(location: PolicyLocation): PolicyDocument {
  if (!existsSync(location.permissionsPath)) {
    return EMPTY_POLICY;
  }
  let parsed: JsonValue;
  try {
    parsed = parseJson(readFileSync(location.permissionsPath, 'utf-8'));
  } catch (error) {
    if (error instanceof SyntaxError) {
      throw new PolicyFileError(`The policy at ${location.permissionsPath} is not JSON.`);
    }
    throw error;
  }
  if (!isJsonObject(parsed)) {
    throw new PolicyFileError(`The policy at ${location.permissionsPath} is not a JSON object.`);
  }
  return parsed;
}

/** The format a policy is stamped with, or null for one with no stamp, which is in the format from before stamps. */
export function readPolicyFormatStamp(location: PolicyLocation): number | null {
  if (!existsSync(location.formatVersionPath)) {
    return null;
  }
  const stamp = readFileSync(location.formatVersionPath, 'utf-8').trim();
  if (!WHOLE_NUMBER_PATTERN.test(stamp)) {
    throw new PolicyFileError(`The format stamp at ${location.formatVersionPath} is not a whole number.`);
  }
  return Number(stamp);
}

/** Stamp a policy as written in the format this doorway writes one in at its location. */
export function writePolicyFormatStamp(location: PolicyLocation): void {
  writeFileAtomically(location.formatVersionPath, `${String(location.formatVersion)}\n`);
}

/**
 * How the format a policy is stamped with compares to the one this build
 * writes. Where there is neither a stamp nor a policy, there is nothing in
 * an older format.
 */
export function readPolicyFormat(location: PolicyLocation): PolicyFormatState {
  const version = readPolicyFormatStamp(location);
  if (version === null) {
    return existsSync(location.permissionsPath) && location.formatVersion > 0 ? 'OLD' : 'CURRENT';
  }
  if (version === location.formatVersion) {
    return 'CURRENT';
  }
  return version < location.formatVersion ? 'OLD' : 'NEWER';
}

/**
 * Write a policy's file, unless it is the policy the file already holds: a
 * file that is written again in another hand's spacing changes the
 * fingerprint a desktop keeps of it. Returns whether the file was written.
 */
export function writePolicyFile(location: PolicyLocation, policy: PolicyDocument): boolean {
  // Where there is no file, the policy read is one with no rules, and writing that one creates no file.
  if (isJsonEqual(readPolicy(location), policy)) {
    return false;
  }
  mkdirSync(dirname(location.permissionsPath), { recursive: true });
  writeFileAtomically(location.permissionsPath, `${JSON.stringify(policy, null, 2)}\n`);
  return true;
}

/**
 * Write a policy, and stamp one written where there was none with the format
 * it is written in. Returns whether the file was written.
 */
export function writePolicy(location: PolicyLocation, policy: PolicyDocument): boolean {
  const isPolicyNew = !existsSync(location.permissionsPath);
  if (!writePolicyFile(location, policy)) {
    return false;
  }
  // The stamp after the policy: a write that stops between the two leaves a
  // policy that reads as older than it is, which is migrated once more, and
  // never one that reads as newer.
  if (isPolicyNew && !existsSync(location.formatVersionPath)) {
    writePolicyFormatStamp(location);
  }
  return true;
}

function rulesOf(policy: PolicyDocument): readonly JsonValue[] {
  const rules = memberOf(policy, 'rules');
  return isJsonArray(rules) ? rules : [];
}

export function schemasOf(policy: PolicyDocument): JsonObject {
  const schemas = memberOf(policy, 'schemas');
  return isJsonObject(schemas) ? schemas : {};
}

/** The rules of the plain shape, in the order the policy lists them. Any other entry among the rules is left out. */
export function listRules(policy: PolicyDocument): readonly PolicyRule[] {
  const listed: PolicyRule[] = [];
  rulesOf(policy).forEach((rule, index) => {
    if (!isJsonObject(rule)) {
      return;
    }
    const keys = Object.keys(rule);
    const key = keys[0];
    if (keys.length !== 1 || key === undefined) {
      return;
    }
    const permissions = rule[key];
    if (isStringArray(permissions)) {
      listed.push({ index, key, permissions });
    }
  });
  return listed;
}

/**
 * The policy with the rule under `key` holding `permissions`: in the place of
 * the first rule under that key, or after every other rule when there is
 * none. `schemas` are added to the policy's by name, over any of the same name.
 */
export function withRule(
  policy: PolicyDocument,
  key: string,
  permissions: readonly string[],
  schemas: JsonObject
): PolicyDocument {
  const rules = [...rulesOf(policy)];
  const newRule: JsonObject = Object.fromEntries([[key, [...permissions]]]);
  const existing = listRules(policy).find((rule) => rule.key === key);
  if (existing === undefined) {
    rules.push(newRule);
  } else {
    rules[existing.index] = newRule;
  }
  const updated = { ...policy, rules };
  return Object.keys(schemas).length === 0 ? updated : { ...updated, schemas: { ...schemasOf(policy), ...schemas } };
}

/** The policy without the rules under `keys`. The schemas behind them stay: one that no rule names matches nothing. */
export function withoutRules(policy: PolicyDocument, keys: ReadonlySet<string>): PolicyDocument {
  const removedIndexes = new Set(
    listRules(policy)
      .filter((rule) => keys.has(rule.key))
      .map((rule) => rule.index)
  );
  if (removedIndexes.size === 0) {
    return policy;
  }
  return { ...policy, rules: rulesOf(policy).filter((_rule, index) => !removedIndexes.has(index)) };
}
