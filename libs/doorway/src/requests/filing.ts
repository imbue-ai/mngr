import type { OperationRuntime } from '../operations/runtime.js';
import type { StoredRequestRecord } from '../operations/types.js';
import { isJsonObject, memberOf, type JsonValue } from '../policy/json.js';
import type { ServiceScope } from '../policy/servicesCatalog.js';
import { checkRequestBody, isComputerRequestKind } from './checks.js';
import { effectOf } from './effects.js';

/** Where and as what a request is kept: its id, the policy a grant of it is written into, and who it is for. */
export interface Filing {
  readonly requestId: string;
  readonly policyPath: string;
  /** The computers a request for a computer's feature is addressed to, or null where it is filed with that computer. */
  readonly devices: '*' | readonly string[] | null;
  /** When it was filed, as an ISO 8601 time in UTC. */
  readonly createdAt: string;
}

/**
 * The scopes a request's body is checked against. The catalog is asked only
 * for the kind that names a scope, so that no other kind waits on a catalog
 * or fails for the lack of one.
 */
export async function scopesToCheck(
  runtime: OperationRuntime,
  body: JsonValue
): Promise<ReadonlyMap<string, ServiceScope>> {
  const isScopeNamed = isJsonObject(body) && memberOf(body, 'type') === 'predefined';
  return isScopeNamed ? (await runtime.catalog.current()).scopes : new Map();
}

/**
 * Check what an agent sent and keep it as a pending request. Throws
 * `AgentRequestError` for a body that does not pass, with nothing kept.
 */
export function keepRequest(
  runtime: OperationRuntime,
  body: JsonValue,
  scopes: ReadonlyMap<string, ServiceScope>,
  filing: Filing
): StoredRequestRecord {
  const computer = runtime.host.thisComputer;
  const checked = checkRequestBody(body, { scopes, computer });
  const record: StoredRequestRecord = {
    request_id: filing.requestId,
    agent_id: checked.agentId,
    rationale: checked.rationale,
    request_type: checked.kind,
    payload: checked.payload,
    target: filing.policyPath,
    effect: effectOf(checked, computer),
    created_at: filing.createdAt,
    ...(filing.devices !== null && isComputerRequestKind(checked.kind) ? { devices: filing.devices } : {}),
  };
  runtime.requests.writePending(record);
  return record;
}
