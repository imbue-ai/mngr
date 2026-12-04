import { describeError } from '../errors.js';
import { customServiceName } from '../policy/customServices.js';
import { memberOf, type JsonObject } from '../policy/json.js';
import { LIMITED_GRANT_USE_LIMIT_MAX } from '../policy/limitedGrants.js';
import type { PolicyLocation } from '../policy/policyFile.js';
import { isComputerRequestKind, isRequestId } from '../requests/checks.js';
import { optionalObject, requireKnownMembers, requireNonEmptyText } from './body.js';
import { carryOutGrant, type GrantLimit } from './policy.js';
import { isSamePolicyFile } from './policyLocation.js';
import { OperationRefusal } from './refusal.js';
import type { Operation, OperationCall } from './route.js';
import type { OperationRuntime } from './runtime.js';
import { readSnapshot } from './snapshot.js';
import type {
  MachineRequest,
  RequestsAnswer,
  RequestsResolveAnswer,
  RequestVerdict,
  RequestVerdictValue,
  StoredRequestRecord,
  StoredVerdictRecord,
} from './types.js';

/**
 * The permission requests a doorway keeps, as their owner reads and answers
 * them. A request is kept under the policy a grant of it is written into, so
 * the doorway of the user's computer answers the requests of the one
 * workspace a call names and no other's.
 */

const VERDICTS: readonly RequestVerdictValue[] = ['GRANTED', 'DENIED'];
const EVERY_DEVICE = '*';

function toMachineRequest(record: StoredRequestRecord): MachineRequest {
  return {
    request_id: record.request_id,
    agent_id: record.agent_id,
    kind: record.request_type,
    payload: record.payload,
    rationale: record.rationale,
    created_at: record.created_at,
    // A request filed with the computer it is for names no computer, and is that one's to answer.
    devices: isComputerRequestKind(record.request_type) ? (record.devices ?? EVERY_DEVICE) : null,
  };
}

function toRequestVerdict(record: StoredVerdictRecord): RequestVerdict {
  return {
    request_id: record.request_id,
    agent_id: record.agent_id,
    kind: record.kind,
    verdict: record.verdict,
    resolved_at: record.resolved_at,
  };
}

function isOfPolicy(target: string | undefined, policyLocation: PolicyLocation): boolean {
  return target !== undefined && isSamePolicyFile(target, policyLocation.permissionsPath);
}

function listRequests(runtime: OperationRuntime, call: OperationCall): RequestsAnswer {
  return {
    pending: runtime.requests
      .listPending((record) => isOfPolicy(record.target, call.policy))
      .map(toMachineRequest),
    resolved: runtime.requests
      .listRecentVerdicts(new Date())
      .filter((record) => isOfPolicy(record.target, call.policy))
      .map(toRequestVerdict),
  };
}

function requireVerdict(body: JsonObject): RequestVerdictValue {
  const verdict = VERDICTS.find((candidate) => candidate === memberOf(body, 'verdict'));
  if (verdict === undefined) {
    throw new OperationRefusal('BAD_REQUEST', `The body's verdict must be one of ${VERDICTS.join(', ')}.`);
  }
  return verdict;
}

/**
 * The scope a grant of a request for a third-party service is for: the one
 * the request names, or the scope of the service registered for the origin
 * it names.
 */
function scopeOfRequest(record: StoredRequestRecord): string | null {
  if (record.request_type === 'predefined') {
    const scope = record.payload['scope'];
    return typeof scope === 'string' ? scope : null;
  }
  const domain = record.payload['domain'];
  const scheme = record.payload['scheme'];
  return typeof domain === 'string' && typeof scheme === 'string' ? customServiceName(domain, scheme) : null;
}

function requireRequestId(body: JsonObject): string {
  const requestId = requireNonEmptyText(body, 'request_id');
  if (!isRequestId(requestId)) {
    throw new OperationRefusal('BAD_REQUEST', "The body's request_id has characters a request's id does not have.");
  }
  return requestId;
}

function requireUseLimit(body: JsonObject): number {
  const useLimit = memberOf(body, 'use_limit');
  if (
    typeof useLimit !== 'number' ||
    !Number.isInteger(useLimit) ||
    useLimit < 1 ||
    useLimit > LIMITED_GRANT_USE_LIMIT_MAX
  ) {
    throw new OperationRefusal(
      'BAD_REQUEST',
      `The body's use_limit must be a whole number from 1 to ${String(LIMITED_GRANT_USE_LIMIT_MAX)}.`
    );
  }
  return useLimit;
}

/**
 * Write the grant that granting a request for a third-party service takes,
 * which is what `policy/grant` takes, for the scope the request is for. With
 * a `limit` the grant holds for a number of requests, and is kept beside the
 * policy.
 */
async function writeGrantOfRequest(
  runtime: OperationRuntime,
  policyLocation: PolicyLocation,
  record: StoredRequestRecord,
  grant: JsonObject | null,
  limit: GrantLimit | null
): Promise<void> {
  if (grant === null) {
    throw new OperationRefusal(
      'BAD_REQUEST',
      `Granting a ${record.request_type} request takes the grant to write, as the body's grant.`
    );
  }
  if (memberOf(grant, 'scope') !== scopeOfRequest(record)) {
    throw new OperationRefusal('BAD_REQUEST', 'The grant is for another scope than the request.');
  }
  await carryOutGrant(runtime, policyLocation, grant, limit);
}

/**
 * Give a request its verdict. `writeGrant` writes what the verdict grants,
 * or refuses it, in the same change: the grant first, then the verdict, then
 * the removal of the pending request, so that stopping anywhere leaves a
 * request that can be given the same verdict again to the same end.
 */
async function giveVerdict(
  runtime: OperationRuntime,
  call: OperationCall,
  requestId: string,
  verdict: RequestVerdictValue,
  writeGrant: (record: StoredRequestRecord, now: Date) => Promise<void>
): Promise<RequestsResolveAnswer> {
  // The answer holds the snapshot, so a doorway that could not read one refuses before it changes anything.
  runtime.store.environment();

  const requests = runtime.requests;
  const held = requests.readVerdict(requestId);
  if (held !== null && isOfPolicy(held.target, call.policy)) {
    // What a resolve that was interrupted after its verdict left behind.
    requests.removePending(requestId);
    if (held.verdict !== verdict) {
      throw new OperationRefusal('REQUEST_RESOLVED', `That request was already ${held.verdict.toLowerCase()}.`, null, {
        verdict: held.verdict,
      });
    }
    return { snapshot: await readSnapshot(runtime, call.policy), verdict };
  }
  const record = requests.readPending(requestId) ?? requests.recallRemoved(requestId);
  if (record === null || !isOfPolicy(record.target, call.policy)) {
    throw new OperationRefusal('UNKNOWN_REQUEST', 'This machine keeps no such request, and no verdict for one.');
  }
  const now = new Date();
  await writeGrant(record, now);
  requests.writeVerdict(record, verdict, now);
  requests.removePending(requestId);
  runtime.host.announceRequestsChanged(record.target);
  // Pruning removes the verdicts of other requests, so its failure is not this request's.
  try {
    requests.prune(now);
  } catch (error) {
    runtime.host.logger.error(
      `The verdicts this machine no longer keeps were not all removed: ${describeError(error)}`
    );
  }
  return { snapshot: await readSnapshot(runtime, call.policy), verdict };
}

/** A request for a third-party service that is granted has its grant written into the policy. */
async function resolve(runtime: OperationRuntime, call: OperationCall): Promise<RequestsResolveAnswer> {
  requireKnownMembers(call.body, ['request_id', 'verdict', 'grant']);
  const requestId = requireRequestId(call.body);
  const verdict = requireVerdict(call.body);
  const grant = optionalObject(call.body, 'grant');
  return giveVerdict(runtime, call, requestId, verdict, async (record) => {
    if (verdict === 'GRANTED' && !isComputerRequestKind(record.request_type)) {
      await writeGrantOfRequest(runtime, call.policy, record, grant, null);
    } else if (grant !== null) {
      throw new OperationRefusal(
        'BAD_REQUEST',
        'A grant is written only when a request for a third-party service is granted.'
      );
    }
  });
}

/**
 * Grant a request for a third-party service for a number of requests. The
 * request is given the verdict `GRANTED`, as `requests/resolve` gives it,
 * and its grant is kept beside the policy with that many uses.
 */
async function grantLimited(runtime: OperationRuntime, call: OperationCall): Promise<RequestsResolveAnswer> {
  requireKnownMembers(call.body, ['request_id', 'grant', 'use_limit']);
  const requestId = requireRequestId(call.body);
  const grant = optionalObject(call.body, 'grant');
  const useLimit = requireUseLimit(call.body);
  return giveVerdict(runtime, call, requestId, 'GRANTED', async (record, now) => {
    if (isComputerRequestKind(record.request_type)) {
      throw new OperationRefusal(
        'BAD_REQUEST',
        'Only a request for a third-party service is granted for a number of requests.'
      );
    }
    await writeGrantOfRequest(runtime, call.policy, record, grant, { requestId, useLimit, grantedAt: now });
  });
}

export function requestsOperations(runtime: OperationRuntime): readonly Operation[] {
  return [
    {
      name: 'requests',
      method: 'GET',
      turn: 'NONE',
      handle: (call) => Promise.resolve(listRequests(runtime, call)),
    },
    { name: 'requests.resolve', method: 'POST', turn: 'WHOLE', handle: (call) => resolve(runtime, call) },
    {
      name: 'requests.grant-limited',
      method: 'POST',
      turn: 'WHOLE',
      handle: (call) => grantLimited(runtime, call),
    },
  ];
}
