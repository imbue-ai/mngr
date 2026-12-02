import { MACHINE_UPDATE_PATH } from '../operations/types.js';
import { isJsonArray, isJsonEqual, isJsonObject, memberOf, type JsonObject, type JsonValue } from './json.js';
import { listRules, schemasOf, type PolicyDocument } from './policyFile.js';
import { readDataFile, ServiceCatalogError } from './servicesCatalog.js';

/**
 * The policy every host starts from: the routes of the gateway itself that
 * every agent may call, and the schemas of the services this repository adds
 * to latchkey's own, which a policy has to define for a grant under one of
 * them to resolve.
 *
 * The baseline is the one the desktop's backend seeds a host's policy with,
 * carried here as a data file. A machine's own policy holds it without the
 * list of the workspace's agents, which each of the user's computers keeps
 * for itself, and with two more permissions. One lets every agent call the
 * routes the machine forwards to a computer: the computer decides. The other
 * lets every agent read and start the update of the machine's own doorway:
 * what the machine will install decides.
 */

/** The scope every grant for the gateway's own routes is a permission of, so that a policy holds one such rule. */
export const GATEWAY_SELF_SCOPE = 'latchkey-self';

/** The scope whose schema lists the workspace's agents that may call the Studio API's routes for one agent. */
export const AGENT_LIST_SCOPE = 'minds-api-proxy-per-agent-unauthorized';

/** The permission of a machine's own policy that allows every route the machine forwards to a computer's Studio API. */
export const FORWARDED_ROUTES_PERMISSION = 'minds-api-proxy-forward-all';

/** The permission of a machine's own policy that allows the two requests of the update of the machine's doorway. */
export const MACHINE_UPDATE_PERMISSION = 'latchkey-self-machine-update';

/** The permissions a machine's own policy holds beside the baseline every host starts from, each with its schema. */
const MACHINE_PERMISSION_SCHEMAS: Readonly<Record<string, JsonObject>> = {
  [FORWARDED_ROUTES_PERMISSION]: {
    properties: { path: { type: 'string', pattern: '^/minds-api-proxy(/|$)' } },
    required: ['path'],
  },
  [MACHINE_UPDATE_PERMISSION]: {
    properties: { path: { const: MACHINE_UPDATE_PATH } },
    required: ['path'],
  },
};

const BASELINE_FILENAME = 'agent_baseline_permissions.json';
const ADDITIONAL_SERVICES_FILENAME = 'additional_services.json';

interface Baseline {
  readonly policy: PolicyDocument;
  readonly selfPermissionNames: readonly string[];
}

let loadedBaseline: Baseline | null = null;
let loadedAdditionalServiceSchemas: JsonObject | null = null;

function loadBaseline(): Baseline {
  if (loadedBaseline === null) {
    const policy = readDataFile(BASELINE_FILENAME);
    if (
      !isJsonObject(policy) ||
      !isJsonArray(memberOf(policy, 'rules')) ||
      !isJsonObject(memberOf(policy, 'schemas'))
    ) {
      throw new ServiceCatalogError('The baseline policy is not rules and the schemas they name.');
    }
    const selfRule = listRules(policy).find((rule) => rule.key === GATEWAY_SELF_SCOPE);
    if (selfRule === undefined) {
      throw new ServiceCatalogError(`The baseline policy has no rule for ${GATEWAY_SELF_SCOPE}.`);
    }
    loadedBaseline = { policy, selfPermissionNames: selfRule.permissions };
  }
  return loadedBaseline;
}

/**
 * The permissions of the gateway's own rule that a machine's own policy
 * starts with, and which no client turns on or off: the ones every policy
 * starts with, and the machine's two.
 */
export function machineSelfPermissionNames(): readonly string[] {
  return [...loadBaseline().selfPermissionNames, ...Object.keys(MACHINE_PERMISSION_SCHEMAS)];
}

function schemaOf(value: JsonValue | undefined, where: string): JsonObject {
  const schema = isJsonObject(value) ? memberOf(value, 'schema') : undefined;
  const name = isJsonObject(value) ? memberOf(value, 'name') : undefined;
  if (!isJsonObject(schema) || typeof name !== 'string' || name === '') {
    throw new ServiceCatalogError(`${where} has no name or no schema.`);
  }
  return { [name]: schema };
}

/**
 * The schemas of every scope and permission of the services this repository
 * adds to latchkey's own. A policy's schemas are one namespace, so a name two
 * services define differently is a fault of the build.
 */
function additionalServiceSchemas(): JsonObject {
  if (loadedAdditionalServiceSchemas === null) {
    const services = readDataFile(ADDITIONAL_SERVICES_FILENAME);
    if (!isJsonObject(services)) {
      throw new ServiceCatalogError('The list of additional services is not an object keyed by service name.');
    }
    const schemas: Record<string, JsonValue> = {};
    for (const [serviceName, service] of Object.entries(services)) {
      const where = `The additional service ${serviceName}`;
      const permissions = isJsonObject(service) ? memberOf(service, 'permissions') : undefined;
      const defined = [
        schemaOf(isJsonObject(service) ? memberOf(service, 'scope') : undefined, `The scope of ${where}`),
        ...(isJsonArray(permissions) ? permissions : []).map((permission) =>
          schemaOf(permission, `A permission of ${where}`)
        ),
      ];
      for (const [name, schema] of defined.flatMap((entry) => Object.entries(entry))) {
        const held = schemas[name];
        if (held !== undefined && !isJsonEqual(held, schema)) {
          throw new ServiceCatalogError(`The schema ${name} is defined by more than one additional service.`);
        }
        schemas[name] = schema;
      }
    }
    loadedAdditionalServiceSchemas = schemas;
  }
  return loadedAdditionalServiceSchemas;
}

/** The policy the desktop's backend seeds a host with, which lists no agent yet. */
export function agentBaselinePolicy(): PolicyDocument {
  const { policy } = loadBaseline();
  return { ...policy, schemas: { ...schemasOf(policy), ...additionalServiceSchemas() } };
}

/**
 * A machine's policy with what this build's baseline has and the policy
 * lacks: each baseline permission of the gateway's own rule, the machine's
 * own two, and the additional services' schemas as this build defines them.
 * Nothing is taken away.
 *
 * A policy with no rule for the gateway's own routes is one this doorway did
 * not seed, where making the rule up would grant what nobody chose: only its
 * schemas are brought up to date.
 */
export function withMachineBaseline(policy: PolicyDocument): PolicyDocument {
  const baselineSchemas = schemasOf(loadBaseline().policy);
  const wanted = machineSelfPermissionNames();
  const selfRules = listRules(policy).filter((rule) => rule.key === GATEWAY_SELF_SCOPE);
  const granted = new Set(selfRules.flatMap((rule) => rule.permissions));
  const missing = wanted.filter((name) => !granted.has(name));
  const firstSelfRule = selfRules[0];
  const rules = memberOf(policy, 'rules');
  const missingSchemas: Record<string, JsonValue> = {};
  let updatedRules: JsonValue | undefined = rules;
  if (firstSelfRule !== undefined && missing.length > 0 && isJsonArray(rules)) {
    updatedRules = rules.map((rule, index) =>
      index === firstSelfRule.index ? { [GATEWAY_SELF_SCOPE]: [...firstSelfRule.permissions, ...missing] } : rule
    );
    for (const name of missing) {
      const schema = MACHINE_PERMISSION_SCHEMAS[name] ?? memberOf(baselineSchemas, name);
      if (schema !== undefined) {
        missingSchemas[name] = schema;
      }
    }
  }
  return {
    ...policy,
    ...(updatedRules === undefined ? {} : { rules: updatedRules }),
    schemas: { ...schemasOf(policy), ...missingSchemas, ...additionalServiceSchemas() },
  };
}
