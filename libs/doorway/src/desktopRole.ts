import { existsSync, mkdirSync } from 'node:fs';
import * as http from 'node:http';
import { homedir, tmpdir } from 'node:os';
import { dirname } from 'node:path';

import type { GatewayRequestHandler } from 'latchkey';

import type { DesktopConfiguration, DesktopSignedListenerConfiguration } from './configuration.js';
import { describeError } from './errors.js';
import { loadDesktopExtensions } from './extensions/load.js';
import { buildGateway, GATEWAY_STOP_DEADLINE_MILLISECONDS } from './gateway.js';
import {
  boundPortOf,
  closeServer,
  listen,
  LISTEN_RETRY_INTERVAL_MILLISECONDS,
  listenOnOwnerOnlySocket,
} from './http.js';
import type { Logger } from './logging.js';
import { isSafeName, writeFileAtomically } from './machine/files.js';
import { hostGroupOperations } from './operations/machine.js';
import {
  createFetchWellKnownJson,
  createOperationRuntime,
  createOwnerOperations,
  createSocketOnlyOperations,
  listOperationNames,
  type SocketOnlyOperations,
} from './operations/operations.js';
import { hostOfPolicyPath, resolveHostPolicyLocation } from './operations/policyLocation.js';
import { OperationRefusal } from './operations/refusal.js';
import {
  createOwnerCarrier,
  createOwnerRequestListener,
  createStatusAnswerer,
  ownerRouteOf,
  type OwnerAnswer,
  type OwnerCall,
} from './owner.js';
import { agentBaselinePolicy } from './policy/baseline.js';
import { createDesktopAgentExtension } from './requests/agentRoutes.js';
import { createRequestsFollowRoute, RequestChangeFeed } from './requests/changes.js';
import type { RunningDesktopDoorway } from './running.js';
import { SerialQueue } from './serialQueue.js';
import { EnvelopeKey } from './signed/envelope.js';
import { createSignedRequestListener } from './signed/listener.js';
import { NonceCache, type AudienceResolution } from './signed/profile.js';
import { generatePrivateKeyText, parsePublicKeyLine, publicKeyLineOf, readPrivateKeyFile } from './signed/sshKeys.js';
import { audienceOf, type SignedListenerStatus } from './signed/types.js';
import { readHostWebAccess, SignedListenerBinding, webAccessStatePathOf } from './signed/webAccess.js';
import { buildStatus, type AgentListenerStatus } from './status.js';

const AUDIENCE_PREFIX = audienceOf('');

/**
 * The agent listener of a computer's doorway: the gateway's handler on the
 * port its caller named. A port that cannot be bound is tried again every
 * few seconds, for as long as the doorway runs.
 */
class AgentListener {
  private readonly handler: GatewayRequestHandler;
  private readonly configuration: DesktopConfiguration;
  private readonly logger: Logger;
  private server: http.Server | null = null;
  private retryTimer: NodeJS.Timeout | null = null;
  private isStopped = false;

  constructor(handler: GatewayRequestHandler, configuration: DesktopConfiguration, logger: Logger) {
    this.handler = handler;
    this.configuration = configuration;
    this.logger = logger;
  }

  status(): AgentListenerStatus {
    return this.server === null
      ? { state: 'NOT_SERVING', reason: 'LISTEN_FAILED' }
      : { state: 'SERVING', reason: null };
  }

  address(): { readonly host: string; readonly port: number } | null {
    return this.server === null ? null : { host: this.configuration.listenHost, port: boundPortOf(this.server) };
  }

  /** Bind the port, or leave binding it to the next try. Resolves to whether it is bound. */
  async bind(): Promise<boolean> {
    const { listenHost, agentListenPort } = this.configuration;
    const server = http.createServer(this.handler.handleRequest);
    try {
      await listen(server, { kind: 'address', host: listenHost, port: agentListenPort });
    } catch (error) {
      this.logger.warning(
        `The agent listener could not be bound to ${listenHost}:${String(agentListenPort)}: ` +
          `${describeError(error)}; trying again shortly`
      );
      this.scheduleRetry();
      return false;
    }
    if (this.isStopped) {
      await closeServer(server, () => Promise.resolve(), 0);
      return false;
    }
    this.server = server;
    return true;
  }

  /** Stop serving agents, and the extensions with them. */
  async stop(): Promise<void> {
    this.isStopped = true;
    if (this.retryTimer !== null) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    const stopExtensions = (): Promise<void> => this.handler.close();
    if (this.server === null) {
      await stopExtensions();
    } else {
      await closeServer(this.server, stopExtensions, GATEWAY_STOP_DEADLINE_MILLISECONDS);
    }
  }

  private scheduleRetry(): void {
    if (this.isStopped) {
      return;
    }
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      this.bind().then(
        (isBound) => {
          const address = this.address();
          if (isBound && address !== null) {
            this.logger.info(`Serving agents on ${address.host}:${String(address.port)}`);
          }
        },
        (error: unknown) => {
          this.logger.error(`Trying the agent listener again failed: ${describeError(error)}`);
          this.scheduleRetry();
        }
      );
    }, LISTEN_RETRY_INTERVAL_MILLISECONDS);
  }
}

/** A device id as a grant can name one, or null for a computer that was started without one it can use. */
function readLocalDeviceId(configuration: DesktopConfiguration, logger: Logger): string | null {
  const deviceId = configuration.localDeviceId;
  if (deviceId !== null && !isSafeName(deviceId)) {
    logger.warning('This computer was started with a device id that is not one, so it files no request that needs it.');
    return null;
  }
  return deviceId;
}

/**
 * Make the key this computer's doorway signs its answers with, on the first
 * start. A file that is there is never written over, whatever it holds: the
 * record of every local workspace with web access names the key in it.
 */
function ensureAnswerKey(answerKeyPath: string, logger: Logger): void {
  if (existsSync(answerKeyPath)) {
    return;
  }
  try {
    mkdirSync(dirname(answerKeyPath), { recursive: true, mode: 0o700 });
    writeFileAtomically(answerKeyPath, generatePrivateKeyText());
  } catch (error) {
    // The doorway serves its agents and its owner all the same, and its status says what the signed listener lacks.
    logger.error(`The key answers are signed with could not be created at ${answerKeyPath}: ${describeError(error)}`);
    return;
  }
  logger.info(`Created the key answers are signed with at ${answerKeyPath}`);
}

/**
 * Who may sign for an audience on the user's computer. The audience names a
 * local workspace's host, as the header of a request on the owner socket
 * does and under the same rules, and the keys are the ones that host's state
 * holds, for as long as it says the workspace has web access.
 */
function resolveHostAudience(hostsDirectory: string, audience: string): AudienceResolution {
  if (!audience.startsWith(AUDIENCE_PREFIX)) {
    return { kind: 'WRONG_AUDIENCE' };
  }
  const hostId = audience.slice(AUDIENCE_PREFIX.length);
  let statePath: string;
  try {
    statePath = webAccessStatePathOf(resolveHostPolicyLocation(hostsDirectory, hostId));
  } catch (error) {
    if (error instanceof OperationRefusal) {
      return { kind: 'WRONG_AUDIENCE' };
    }
    throw error;
  }
  const state = readHostWebAccess(statePath);
  if (state === null || !state.is_open) {
    return { kind: 'WEB_ACCESS_CLOSED' };
  }
  return {
    kind: 'ACCEPTED',
    authorizedKeys: state.owner_public_keys.map((line) => parsePublicKeyLine(line)).filter((key) => key !== null),
    hostId,
  };
}

interface DesktopSignedListener {
  readonly binding: SignedListenerBinding;
  readonly status: () => SignedListenerStatus;
}

/**
 * The signed listener of the user's computer: one listener for every local
 * workspace, bound for as long as the doorway runs. Whether a workspace has
 * web access is answered for each request, from that host's state.
 */
async function createDesktopSignedListener(
  configuration: DesktopConfiguration,
  signed: DesktopSignedListenerConfiguration,
  carryOut: (call: OwnerCall) => Promise<OwnerAnswer>,
  logger: Logger
): Promise<DesktopSignedListener> {
  ensureAnswerKey(signed.answerKeyPath, logger);
  const readAnswerKey = (): ReturnType<typeof readPrivateKeyFile> => readPrivateKeyFile(signed.answerKeyPath);
  const binding: SignedListenerBinding = new SignedListenerBinding(
    createSignedRequestListener({
      logger,
      envelopeKey: await EnvelopeKey.generate(),
      nonces: new NonceCache(),
      resolveAudience: (audience) => resolveHostAudience(configuration.hostsDirectory, audience),
      readAnswerKey,
      reportAnswerKeyUnreadable: () => {
        binding.refresh().catch((error: unknown) => {
          logger.error(`The signed listener could not be looked at again: ${describeError(error)}`);
        });
      },
      carryOut,
    }),
    () =>
      readAnswerKey() === null
        ? { kind: 'NOT_SERVING', reason: 'ANSWER_KEY_UNREADABLE' }
        : { kind: 'BIND', host: configuration.listenHost, port: signed.port },
    logger
  );
  return {
    binding,
    status: () => {
      const answerKey = readAnswerKey();
      return {
        ...binding.state(),
        host_id: null,
        answer_key: answerKey === null ? null : publicKeyLineOf(answerKey.publicKey),
      };
    },
  };
}

/**
 * The doorway of the user's own computer. Its agent listener serves what the
 * desktop's gateway serves, to the same callers. Its owner side is a socket
 * only the user can open, as a machine's is one only root can, so a request
 * on it needs no credential: an agent in a workspace cannot reach the file,
 * and neither can a page in a browser.
 */
export async function startDesktopDoorway(
  configuration: DesktopConfiguration,
  logger: Logger
): Promise<RunningDesktopDoorway> {
  const requestChanges = new RequestChangeFeed();
  // The credential store and the registered services are this computer's, one
  // of each for every local workspace, and the policy is the one of the host
  // a request names.
  const runtime = createOperationRuntime(
    {
      logger,
      latchkeyDirectory: configuration.latchkeyDirectory,
      isStoreShared: true,
      readEncryptionKey: () => configuration.encryptionKey,
      latchkeyVariables: (directory, encryptionKey) => ({
        ...configuration.latchkeyVariables,
        LATCHKEY_DIRECTORY: directory,
        LATCHKEY_ENCRYPTION_KEY: encryptionKey,
      }),
      resolvePolicy: (hostId) => resolveHostPolicyLocation(configuration.hostsDirectory, hostId),
      seedPolicy: agentBaselinePolicy,
      // A computer has no directory that is sure to be kept in memory. The
      // socket's is the one its caller made for the doorway, for the user alone.
      scratchDirectory: { path: dirname(configuration.ownerSocketPath), isRamBackedRequired: false },
      devicesDirectory: null,
      isBrowserStateServed: false,
      fetchJson: createFetchWellKnownJson(logger),
      thisComputer: {
        deviceId: readLocalDeviceId(configuration, logger),
        homeDirectory: homedir(),
        temporaryDirectory: tmpdir(),
      },
      announceRequestsChanged: (policyPath) => {
        const hostId = hostOfPolicyPath(configuration.hostsDirectory, policyPath);
        if (hostId !== null) {
          requestChanges.publish(hostId);
        }
      },
    },
    new SerialQueue()
  );
  try {
    runtime.requests.prune(new Date());
  } catch (error) {
    logger.error(`The verdicts this computer no longer keeps were not all removed: ${describeError(error)}`);
  }
  const operations = createOwnerOperations(runtime);

  const buildResult = await buildGateway(
    {
      directory: configuration.latchkeyDirectory,
      variables: configuration.latchkeyVariables,
      maxBodySizeBytes: configuration.maxBodySizeBytes,
      // The doorway's own routes come first: what it does not answer itself is left for the extension files.
      extensions: [
        createDesktopAgentExtension(runtime, configuration.hostsDirectory, requestChanges),
        ...(await loadDesktopExtensions()),
      ],
    },
    logger
  );
  let agentListener: AgentListener | null = null;
  let readAgentListenerStatus: () => AgentListenerStatus;
  if (buildResult.isBuilt) {
    const listener = new AgentListener(buildResult.handler, configuration, logger);
    await listener.bind();
    agentListener = listener;
    readAgentListenerStatus = () => listener.status();
  } else {
    logger.error(`The gateway could not be built (${buildResult.reason}): ${buildResult.detail}`);
    const reason = buildResult.reason;
    readAgentListenerStatus = () => ({ state: 'NOT_SERVING', reason });
  }
  const servingListener = agentListener;

  // The signed listener carries the status, which describes that listener, so
  // what carries a call out is named before it can be made.
  let carryOut: (call: OwnerCall) => Promise<OwnerAnswer>;
  const signedConfiguration = configuration.signedListener;
  const signedListener =
    signedConfiguration === null
      ? null
      : await createDesktopSignedListener(configuration, signedConfiguration, (call) => carryOut(call), logger);
  const hostGroup: SocketOnlyOperations | null =
    signedListener === null
      ? null
      : createSocketOnlyOperations(
          runtime,
          hostGroupOperations(runtime, {
            refresh: () => signedListener.binding.refresh(),
            status: signedListener.status,
          })
        );
  const operationNames = listOperationNames(operations, hostGroup);

  const readStatus = (): ReturnType<typeof buildStatus> =>
    buildStatus({
      role: 'desktop',
      latchkeyDirectory: configuration.latchkeyDirectory,
      generation: null,
      agentListener: readAgentListenerStatus(),
      signedListener: signedListener?.status() ?? { state: 'CLOSED', reason: null, host_id: null, answer_key: null },
      encryptionKey: configuration.encryptionKey,
      operations: operationNames,
      catalogVersion: operations.keptCatalogVersion(),
    });
  const readStatusWithCatalog = async (): Promise<ReturnType<typeof buildStatus>> => {
    await operations.readCatalogVersion();
    return readStatus();
  };
  const statusAnswerer = createStatusAnswerer(readStatusWithCatalog);
  carryOut = createOwnerCarrier([statusAnswerer, operations.answerer], logger);

  const ownerServer = http.createServer(
    createOwnerRequestListener(
      [
        ownerRouteOf(statusAnswerer),
        createRequestsFollowRoute(requestChanges),
        operations.route,
        ...(hostGroup === null ? [] : [hostGroup.route]),
      ],
      logger
    )
  );
  await listenOnOwnerOnlySocket(ownerServer, configuration.ownerSocketPath);
  const agentAddress = servingListener?.address() ?? null;
  logger.info(
    `The doorway of this computer is serving its owner side on ${configuration.ownerSocketPath}` +
      (agentAddress === null ? '' : ` and agents on ${agentAddress.host}:${String(agentAddress.port)}`)
  );
  await signedListener?.binding.refresh().catch((error: unknown) => {
    logger.error(`The signed listener could not be bound: ${describeError(error)}`);
  });

  return {
    stop: async () => {
      requestChanges.close();
      await closeServer(ownerServer, () => Promise.resolve(), 0);
      await signedListener?.binding.stop();
      await servingListener?.stop();
    },
    status: readStatus,
    agentListenerAddress: () => servingListener?.address() ?? null,
    signedListenerAddress: () => signedListener?.binding.address() ?? null,
    ownerSocketPath: () => configuration.ownerSocketPath,
  };
}
