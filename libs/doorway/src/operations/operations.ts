import { describeError } from '../errors.js';
import type { Logger } from '../logging.js';
import { ownerRouteOf, type OwnerAnswerer, type OwnerRoute } from '../owner.js';
import { parseJson } from '../policy/json.js';
import type { FetchJson } from '../policy/mcpMetadata.js';
import { RequestStore } from '../requests/store.js';
import type { SerialQueue } from '../serialQueue.js';
import { browserStateOperations } from './browserState.js';
import { CatalogKeeper, catalogOperations } from './catalog.js';
import { credentialsOperations } from './credentials.js';
import { devicesOperations } from './devices.js';
import { MachineStore, type OperationHost } from './host.js';
import { policyOperations } from './policy.js';
import { OperationRefusal } from './refusal.js';
import { requestsOperations } from './requests.js';
import { createOperationsAnswerer, createOperationsRoute, type Operation } from './route.js';
import type { OperationRuntime } from './runtime.js';
import { servicesOperations } from './services.js';
import { snapshotOperations } from './snapshot.js';
import { MachineUpdater, updateOperations } from './update.js';
import { OPERATION_NAMES, type OperationName } from './types.js';

// How long one well-known document of a server may take to arrive, its body included.
const WELL_KNOWN_TIMEOUT_MILLISECONDS = 5_000;
/**
 * How much of a well-known document's body is read. Such a document is a few
 * kilobytes, and the server that sends it is one an agent named, so the
 * doorway holds no more of what it sends than this.
 */
export const WELL_KNOWN_BODY_LIMIT_BYTES = 1024 * 1024;

export interface OwnerOperations {
  readonly route: OwnerRoute;
  /** What the route answers with, for a call that did not arrive on the owner socket. */
  readonly answerer: OwnerAnswerer;
  /** The names of the operations the doorway serves, as its status lists them. */
  readonly names: readonly OperationName[];
  /**
   * The version of the catalog as the machine stands now, or null when no
   * catalog can be built, as on a machine whose store cannot be read.
   */
  readCatalogVersion(): Promise<string | null>;
  /** The version of the catalog the doorway keeps, or null when it keeps none that is still the machine's. */
  keptCatalogVersion(): string | null;
}

/**
 * The text of a response's body, or null for a body above `limitBytes`,
 * which is read no further.
 */
async function readBodyText(response: Response, limitBytes: number): Promise<string | null> {
  if (response.body === null) {
    return '';
  }
  const chunks: Uint8Array[] = [];
  let sizeBytes = 0;
  // Leaving the loop before the body ends cancels the rest of it.
  for await (const chunk of response.body) {
    sizeBytes += chunk.byteLength;
    if (sizeBytes > limitBytes) {
      return null;
    }
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString('utf-8');
}

/** What a request that failed says of itself, with the reason `fetch` keeps as the failure's cause. */
function describeFetchFailure(error: unknown): string {
  const cause = error instanceof Error ? error.cause : undefined;
  return cause === undefined ? describeError(error) : `${describeError(error)} (${describeError(cause)})`;
}

/**
 * How a doorway reads a well-known document over the network. Redirects are
 * followed: the origin that publishes a document chose where it redirects
 * to. Anything but a JSON body behind a 200 is no document, and neither is a
 * body above `WELL_KNOWN_BODY_LIMIT_BYTES`. A document that could not be
 * read is logged by its address and never by its body, which is whatever a
 * server an agent named sent.
 */
export function createFetchWellKnownJson(logger: Logger): FetchJson {
  return async (url) => {
    try {
      const response = await fetch(url, {
        headers: { Accept: 'application/json' },
        redirect: 'follow',
        signal: AbortSignal.timeout(WELL_KNOWN_TIMEOUT_MILLISECONDS),
      });
      if (response.status !== 200) {
        await response.body?.cancel();
        return null;
      }
      const text = await readBodyText(response, WELL_KNOWN_BODY_LIMIT_BYTES);
      return text === null ? null : parseJson(text);
    } catch (error) {
      // Unreachable, too slow, or not JSON: each is a server that publishes nothing that can be read.
      // The error of a body that is not JSON quotes the body, so it is left out of the log.
      logger.warning(
        error instanceof SyntaxError
          ? `The document at ${url} is not JSON.`
          : `The document at ${url} could not be read: ${describeFetchFailure(error)}`
      );
      return null;
    }
  };
}

/**
 * What the operations of a doorway over `host` share, each carried out in
 * its turn among `writes` when it changes what the machine holds. The agent
 * side files its requests over the same, so it is made before either side.
 */
export function createOperationRuntime(host: OperationHost, writes: SerialQueue): OperationRuntime {
  const store = new MachineStore(host);
  return {
    host,
    store,
    catalog: new CatalogKeeper(store, host.latchkeyDirectory, host.logger),
    requests: new RequestStore(host.latchkeyDirectory),
    writes,
    updater: host.update === null ? null : new MachineUpdater(host.update, host.logger),
  };
}

/** The names of some operations, in the order the status lists every operation. */
function namesOf(operations: readonly Operation[]): readonly OperationName[] {
  const served = new Set(operations.map((operation) => operation.name));
  return OPERATION_NAMES.filter((name) => served.has(name));
}

/**
 * The operations a doorway serves on its owner socket. Its signed listener
 * carries the ones `SIGNED_OPERATION_PATHS` names, and no other. A role
 * that keeps no record of connected desktops serves no operation over them,
 * one whose browser state is handed to nobody serves none over that, and one
 * whose doorway does not update itself none over its update.
 */
export function createOwnerOperations(runtime: OperationRuntime): OwnerOperations {
  const { host, catalog, writes, updater } = runtime;
  const served = [
    ...snapshotOperations(runtime),
    ...catalogOperations(catalog),
    ...credentialsOperations(runtime),
    ...servicesOperations(runtime),
    ...policyOperations(runtime),
    ...requestsOperations(runtime),
    ...(host.isBrowserStateServed ? browserStateOperations(runtime) : []),
    ...(host.devicesDirectory === null ? [] : devicesOperations(runtime, host.devicesDirectory)),
    ...(updater === null ? [] : updateOperations(updater)),
  ];
  const answerer = createOperationsAnswerer(served, (hostId) => host.resolvePolicy(hostId), writes, host.logger);
  return {
    route: ownerRouteOf(answerer),
    answerer,
    names: namesOf(served),
    readCatalogVersion: async () => {
      try {
        return (await catalog.current()).answer.version;
      } catch (error) {
        // Why no catalog can be built is what the operation that needs one answers.
        if (!(error instanceof OperationRefusal)) {
          host.logger.error(`No version of the catalog could be read: ${describeError(error)}`);
        }
        return null;
      }
    },
    keptCatalogVersion: () => catalog.keptVersion(),
  };
}

/** The operations of one role that are served on its owner socket alone, which the signed listener never carries. */
export interface SocketOnlyOperations {
  readonly route: OwnerRoute;
  readonly names: readonly OperationName[];
}

export function createSocketOnlyOperations(
  runtime: OperationRuntime,
  operations: readonly Operation[]
): SocketOnlyOperations {
  const { host, writes } = runtime;
  return {
    route: createOperationsRoute(operations, (hostId) => host.resolvePolicy(hostId), writes, host.logger),
    names: namesOf(operations),
  };
}

/** The names of the operations a doorway serves, as its status lists them: the shared ones and its role's own. */
export function listOperationNames(
  operations: OwnerOperations,
  socketOnly: SocketOnlyOperations | null
): readonly OperationName[] {
  const served: ReadonlySet<string> = new Set([...operations.names, ...(socketOnly?.names ?? [])]);
  return OPERATION_NAMES.filter((name) => served.has(name));
}
