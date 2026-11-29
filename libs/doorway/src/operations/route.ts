import { describeError } from '../errors.js';
import { BodyTooLargeError } from '../http.js';
import type { Logger } from '../logging.js';
import {
  OWNER_PATH_PREFIX,
  ownerRouteOf,
  type OwnerAnswer,
  type OwnerAnswerer,
  type OwnerCall,
  type OwnerRoute,
} from '../owner.js';
import { isJsonObject, parseJson, type JsonObject, type JsonValue } from '../policy/json.js';
import type { PolicyLocation } from '../policy/policyFile.js';
import type { SerialQueue } from '../serialQueue.js';
import { OperationRefusal } from './refusal.js';
import { OPERATION_BODY_LIMIT_BYTES, OPERATION_ERROR_STATUS, type OperationName } from './types.js';

/** One request for an operation, once it was read. */
export interface OperationCall {
  readonly policy: PolicyLocation;
  /** The body of a write, and an empty object for a read. */
  readonly body: JsonObject;
}

/**
 * How an operation takes its turn among everything that changes what the
 * machine holds. A read takes none (`NONE`). The route carries a write out
 * in one turn, all of it (`WHOLE`). A write that also waits on a network
 * takes its turn itself (`OWN`), around the part that changes the machine:
 * every other change waits for a turn to end, so no turn may last as long as
 * a server somewhere takes to answer.
 */
export type OperationTurn = 'NONE' | 'WHOLE' | 'OWN';

export interface Operation {
  readonly name: OperationName;
  readonly method: 'GET' | 'POST';
  readonly turn: OperationTurn;
  /** The largest body the operation takes, where that is not `OPERATION_BODY_LIMIT_BYTES`. */
  readonly bodyLimitBytes?: number;
  /** Carry the operation out, and resolve to its answer. Rejects with an `OperationRefusal` to refuse it. */
  handle(call: OperationCall): Promise<unknown>;
}

function pathOf(name: OperationName): string {
  return `${OWNER_PATH_PREFIX}${name.replaceAll('.', '/')}`;
}

function refusalAnswer(refusal: OperationRefusal): OwnerAnswer {
  return {
    status: OPERATION_ERROR_STATUS[refusal.code],
    body: { ...refusal.extra, code: refusal.code, error: refusal.message, detail: refusal.detail },
  };
}

async function readBodyObject(call: OwnerCall, limitBytes: number): Promise<JsonObject> {
  let text: string;
  try {
    text = await call.readBodyText(limitBytes);
  } catch (error) {
    if (error instanceof BodyTooLargeError) {
      throw new OperationRefusal('BAD_REQUEST', error.message);
    }
    throw error;
  }
  let parsed: JsonValue;
  try {
    parsed = parseJson(text);
  } catch (error) {
    if (error instanceof SyntaxError) {
      throw new OperationRefusal('BAD_REQUEST', "The request's body is not JSON.");
    }
    throw error;
  }
  if (!isJsonObject(parsed)) {
    throw new OperationRefusal('BAD_REQUEST', "The request's body must be one JSON object.");
  }
  return parsed;
}

/**
 * What answers a doorway's operations, however a call arrived. An operation
 * that changes state is carried out when every one that arrived before it is
 * done, so two clients cannot overwrite each other between a read and a
 * write. A read is answered at once, and an operation that takes its own
 * turn is started at once.
 */
export function createOperationsAnswerer(
  operations: readonly Operation[],
  resolvePolicy: (hostId: string | undefined) => PolicyLocation,
  writes: SerialQueue,
  logger: Logger
): OwnerAnswerer {
  const operationByPath = new Map(operations.map((operation) => [pathOf(operation.name), operation]));
  return async (ownerCall) => {
    const operation = operationByPath.get(ownerCall.pathname);
    if (operation === undefined) {
      return null;
    }
    try {
      if (ownerCall.method !== operation.method) {
        throw new OperationRefusal('BAD_REQUEST', `The operation ${operation.name} is sent with ${operation.method}.`);
      }
      const call: OperationCall = {
        policy: resolvePolicy(ownerCall.hostId),
        body:
          operation.method === 'POST'
            ? await readBodyObject(ownerCall, operation.bodyLimitBytes ?? OPERATION_BODY_LIMIT_BYTES)
            : {},
      };
      const answer = await (operation.turn === 'WHOLE'
        ? writes.run(() => operation.handle(call))
        : operation.handle(call));
      return { status: 200, body: answer };
    } catch (error) {
      if (error instanceof OperationRefusal) {
        return refusalAnswer(error);
      }
      logger.error(`The operation ${operation.name} failed: ${describeError(error)}`);
      return refusalAnswer(
        new OperationRefusal('INTERNAL_ERROR', `The doorway failed to carry out ${operation.name}.`)
      );
    }
  };
}

/** The route of the owner socket that some operations are answered on. */
export function createOperationsRoute(
  operations: readonly Operation[],
  resolvePolicy: (hostId: string | undefined) => PolicyLocation,
  writes: SerialQueue,
  logger: Logger
): OwnerRoute {
  return ownerRouteOf(createOperationsAnswerer(operations, resolvePolicy, writes, logger));
}
