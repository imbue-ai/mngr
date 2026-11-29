import { DoorwayError } from '../errors.js';
import { isCustomServiceName } from './customServices.js';
import { isJsonArray, isJsonObject, memberOf, type JsonObject, type JsonValue } from './json.js';
import { listRules, schemasOf, type PolicyDocument } from './policyFile.js';
import { isKnownPluginService } from './servicesCatalog.js';

/**
 * Grants for one account of a third-party service: writing them, and reading
 * them back by their structure.
 *
 * Latchkey reports the account whose credentials it puts into a request as
 * the `account` key of the request's `customMetadata`, with the unnamed
 * default account as the empty string. So a policy grants a service for one
 * account with a rule of its own, backed by a generated schema that holds a
 * request both to the scope and to the account:
 *
 *     rules:   [{"slack-api:hynek@imbue-ai": ["slack-read-all"]}]
 *     schemas: {"slack-api:hynek@imbue-ai": {"allOf": [
 *                {"$ref": "#/$defs/slack-api"},
 *                {"properties": {"customMetadata": {"type": "object",
 *                   "properties": {"account": {"const": "hynek@imbue-ai"}},
 *                   "required": ["account"]}},
 *                 "required": ["customMetadata"]}]}}
 *
 * The rule's key is a name and nothing else. It is never read back into a
 * scope and an account, because either may hold the separator: everything
 * that reads a grant reads the schema's structure.
 */

const ACCOUNT_SCOPE_SEPARATOR = ':';
// The escape character first, or the second pass would escape what the first one wrote.
const SCOPE_ESCAPES: readonly (readonly [string, string])[] = [
  ['%', '%25'],
  [ACCOUNT_SCOPE_SEPARATOR, '%3A'],
];
const ACCOUNT_METADATA_KEY = 'account';
export const SCHEMA_REFERENCE_PREFIX = '#/$defs/';
// A generated schema is one reference deep. The bound is for a file edited by hand into a long chain.
const MAX_SCHEMA_REFERENCE_DEPTH = 16;

/** A grant cannot be given a shape the permission library can resolve. */
export class AccountScopeError extends DoorwayError {}

/** One rule of a policy that grants one account within one scope. */
export interface AccountScopeGrant {
  /** The rule's key in the policy, which is the name of its generated schema. */
  readonly ruleKey: string;
  readonly scope: string;
  readonly account: string;
  readonly permissions: readonly string[];
}

/** What writing one grant takes: the rule, and the schemas the policy has to define for the rule to resolve. */
export interface AccountGrantWrite {
  readonly ruleKey: string;
  readonly permissions: readonly string[];
  readonly schemas: JsonObject;
}

/**
 * The key of the rule that grants `scope` for `account`. The same pair
 * always gives the same key, which is what makes granting again an
 * overwrite. The scope is escaped so that no two pairs share a key: the
 * first separator of a key is then where the account starts.
 */
export function accountScopeKey(scope: string, account: string): string {
  let encodedScope = scope;
  for (const [character, escape] of SCOPE_ESCAPES) {
    encodedScope = encodedScope.replaceAll(character, escape);
  }
  return `${encodedScope}${ACCOUNT_SCOPE_SEPARATOR}${account}`;
}

/** The generated schema behind a rule's key: the named scope, and the account latchkey reports. */
export function buildAccountScopeSchema(scope: string, account: string): JsonObject {
  return {
    allOf: [
      { $ref: `${SCHEMA_REFERENCE_PREFIX}${scope}` },
      {
        properties: {
          customMetadata: {
            type: 'object',
            properties: { [ACCOUNT_METADATA_KEY]: { const: account } },
            required: [ACCOUNT_METADATA_KEY],
          },
        },
        required: ['customMetadata'],
      },
    ],
  };
}

/**
 * Whether a scope is defined nowhere but on its service's catalog entry: a
 * registered service's, or a plugin service's. The permission library does
 * not define it, so every grant that names it has to carry its definition.
 */
export function isScopeDefinedByItsCatalogEntry(scope: string): boolean {
  return isCustomServiceName(scope) || isKnownPluginService(scope);
}

/**
 * Everything one grant writes. `baseScopeSchema` defines the scope itself,
 * and is required for a scope the permission library does not define: a rule
 * that refers to a definition the policy does not hold fails every check of
 * that policy, and not just the rule.
 */
export function buildAccountGrant(
  scope: string,
  account: string,
  permissions: readonly string[],
  baseScopeSchema: JsonObject | null
): AccountGrantWrite {
  if (baseScopeSchema === null && isScopeDefinedByItsCatalogEntry(scope)) {
    throw new AccountScopeError(
      `Refusing to build a grant for the scope ${scope}, which the permission library does not define, ` +
        'without the definition of the scope.'
    );
  }
  const ruleKey = accountScopeKey(scope, account);
  return {
    ruleKey,
    permissions: [...permissions],
    schemas: {
      [ruleKey]: buildAccountScopeSchema(scope, account),
      ...(baseScopeSchema === null ? {} : { [scope]: baseScopeSchema }),
    },
  };
}

/** The schema a `{"$ref": "#/$defs/<name>"}` node names. A reference into a definition names the definition. */
export function referencedSchemaName(value: JsonValue | undefined): string | null {
  if (!isJsonObject(value)) {
    return null;
  }
  const reference = memberOf(value, '$ref');
  if (typeof reference !== 'string' || !reference.startsWith(SCHEMA_REFERENCE_PREFIX)) {
    return null;
  }
  const name = reference.slice(SCHEMA_REFERENCE_PREFIX.length).split('/')[0];
  return name === undefined || name === '' ? null : name;
}

/** The text a schema holds `customMetadata.<metadataKey>` to, when it holds it to one. */
export function customMetadataConstGate(value: JsonValue | undefined, metadataKey: string): string | null {
  const properties = isJsonObject(value) ? memberOf(value, 'properties') : undefined;
  const customMetadata = isJsonObject(properties) ? memberOf(properties, 'customMetadata') : undefined;
  const metadataProperties = isJsonObject(customMetadata) ? memberOf(customMetadata, 'properties') : undefined;
  const gate = isJsonObject(metadataProperties) ? memberOf(metadataProperties, metadataKey) : undefined;
  const pinned = isJsonObject(gate) ? memberOf(gate, 'const') : undefined;
  return typeof pinned === 'string' ? pinned : null;
}

/**
 * The scope and the account a generated schema is for, or null for any other
 * schema. Exactly one reference and one account gate make the generated
 * shape: anything else is not guessed at, because a guess could report a
 * grant as narrower than it is.
 */
export function resolveAccountScope(
  schema: JsonValue | undefined
): { readonly scope: string; readonly account: string } | null {
  const members = isJsonObject(schema) ? memberOf(schema, 'allOf') : undefined;
  if (!isJsonArray(members)) {
    return null;
  }
  const scopes = members.map(referencedSchemaName).filter((name) => name !== null);
  const accounts = members
    .map((member) => customMetadataConstGate(member, ACCOUNT_METADATA_KEY))
    .filter((account) => account !== null);
  const scope = scopes[0];
  const account = accounts[0];
  if (scopes.length !== 1 || accounts.length !== 1 || scope === undefined || account === undefined) {
    return null;
  }
  return { scope, account };
}

/** Every grant for one account in a policy, in the order the policy lists the rules. */
export function listAccountGrants(policy: PolicyDocument): readonly AccountScopeGrant[] {
  const schemas = schemasOf(policy);
  const grants: AccountScopeGrant[] = [];
  for (const rule of listRules(policy)) {
    const resolved = resolveAccountScope(memberOf(schemas, rule.key));
    if (resolved !== null) {
      grants.push({
        ruleKey: rule.key,
        scope: resolved.scope,
        account: resolved.account,
        permissions: rule.permissions,
      });
    }
  }
  return grants;
}

function referencedSchemaNames(value: JsonValue): readonly string[] {
  const found: string[] = [];
  const stack: JsonValue[] = [value];
  while (stack.length > 0) {
    const node = stack.pop();
    if (isJsonArray(node)) {
      stack.push(...node);
    } else if (isJsonObject(node)) {
      const referenced = referencedSchemaName(node);
      if (referenced !== null) {
        found.push(referenced);
      }
      stack.push(...Object.values(node));
    }
  }
  return found;
}

/**
 * Every schema a rule's key resolves to: itself, and whatever its definition
 * refers to, to any depth. A rule's key may name a schema the policy defines,
 * which may refer to others, so which scopes a rule can match is read from
 * here and never from the key.
 */
export function resolvedSchemaNames(ruleKey: string, schemas: JsonObject): ReadonlySet<string> {
  const names = new Set<string>([ruleKey]);
  const pending: (readonly [string, number])[] = [[ruleKey, 0]];
  for (let next = pending.pop(); next !== undefined; next = pending.pop()) {
    const [name, depth] = next;
    const definition = memberOf(schemas, name);
    if (definition === undefined || depth >= MAX_SCHEMA_REFERENCE_DEPTH) {
      continue;
    }
    for (const referenced of referencedSchemaNames(definition)) {
      if (!names.has(referenced)) {
        names.add(referenced);
        pending.push([referenced, depth + 1]);
      }
    }
  }
  return names;
}
