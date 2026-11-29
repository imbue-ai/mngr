import { existsSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import * as http from 'node:http';
import { join } from 'node:path';

import { generateKey, type Extension, type GatewayRequestHandler } from 'latchkey';

import type { MachineConfiguration } from './configuration.js';
import type { MachineGatewayControl } from './documents/context.js';
import { DocumentDispatcher, isDocumentName } from './documents/dispatch.js';
import { describeError, MachineFileError } from './errors.js';
import { loadMachineExtensions } from './extensions/load.js';
import { buildGateway, GATEWAY_STOP_DEADLINE_MILLISECONDS } from './gateway.js';
import {
  BodyTooLargeError,
  boundPortOf,
  closeServer,
  listen,
  LISTEN_RETRY_INTERVAL_MILLISECONDS,
  listenOnOwnerOnlySocket,
  readBody,
  sendText,
} from './http.js';
import type { Logger } from './logging.js';
import { machineGroupOperations, type SignedListenerControl } from './operations/machine.js';
import {
  createFetchWellKnownJson,
  createOperationRuntime,
  createOwnerOperations,
  createSocketOnlyOperations,
  listOperationNames,
} from './operations/operations.js';
import { machinePolicyLocation } from './operations/policyLocation.js';
import type { OperationRuntime } from './operations/runtime.js';
import {
  CREDENTIAL_STORE_FILENAME,
  DESKTOP_EGRESS_RULES_FILENAME,
  ensureOwnerOnlyDirectory,
  ensureRuntimeDirectory,
  MACHINE_ENCRYPTION_KEY_FILENAME,
  MACHINE_GATEWAY_PASSWORD_FILENAME,
  readGatewayListenHost,
  readSecret,
  writeFileAtomically,
} from './machine/files.js';
import {
  createOwnerCarrier,
  createOwnerRequestListener,
  createStatusAnswerer,
  LEGACY_DOCUMENT_PATH_PREFIX,
  ownerRouteOf,
  sendOwnerError,
  type OwnerAnswer,
  type OwnerCall,
  type OwnerRoute,
} from './owner.js';
import { ensurePackageSettings, LatchkeyConfigError } from './policy/latchkeyConfig.js';
import { machineSeedPolicy, prepareMachinePolicy } from './policy/machinePolicy.js';
import { writePolicyFormatStamp, type PolicyLocation } from './policy/policyFile.js';
import { createMachineAgentExtension } from './requests/agentRoutes.js';
import { DesktopSignal } from './requests/desktopSignal.js';
import { adoptFiledRequests } from './requests/filedRequests.js';
import type { RunningDoorway } from './running.js';
import { SerialQueue } from './serialQueue.js';
import { EnvelopeKey } from './signed/envelope.js';
import { createSignedRequestListener } from './signed/listener.js';
import { NonceCache, type AudienceResolution } from './signed/profile.js';
import { publicKeyLineOf, readAuthorizedKeysFile, readPrivateKeyFile } from './signed/sshKeys.js';
import { audienceOf, type SignedListenerStatus } from './signed/types.js';
import {
  readMachineWebAccess,
  SignedListenerBinding,
  webAccessStatePathOf,
  type SignedListenerPlan,
} from './signed/webAccess.js';
import { buildStatus, type AgentListenerStatus, type DoorwayStatus } from './status.js';

// CLEANUP: goes with the route of the documents below.
// A document carries at most a credential store and a policy, and a remote
// command, which is how one arrives, is far smaller than this.
const DOCUMENT_BODY_LIMIT_BYTES = 8 * 1024 * 1024;

/** The variables latchkey is configured by for a command over `directory`, whose store is under `encryptionKey`. */
function machineLatchkeyVariables(
  configuration: MachineConfiguration,
  directory: string,
  encryptionKey: string
): Record<string, string> {
  return {
    ...configuration.latchkeyVariables,
    LATCHKEY_DIRECTORY: directory,
    LATCHKEY_ENCRYPTION_KEY: encryptionKey,
    // A count of usage is a request to a server of latchkey's own.
    LATCHKEY_DISABLE_COUNTING: '1',
    // The curl router routes a request by the service latchkey reports for
    // it, which latchkey sends only with its diagnostic headers on.
    LATCHKEY_DIAGNOSTIC_HEADERS: '1',
  };
}

/** The address the machine's listeners bind, or null when the machine names none it can read. */
function readListenHost(latchkeyDirectory: string, logger: Logger): string | null {
  try {
    return readGatewayListenHost(latchkeyDirectory);
  } catch (error) {
    if (error instanceof MachineFileError) {
      logger.error(error.message);
      return null;
    }
    throw error;
  }
}

interface ServingGateway {
  readonly handler: GatewayRequestHandler;
  readonly server: http.Server;
  readonly encryptionKey: string;
  readonly listenPassword: string;
  readonly listenHost: string;
}

/**
 * The gateway of a machine: built from the machine's key, password and bind
 * address as its files hold them, and built again when a document changes
 * one of them, without the process restarting.
 */
class MachineGateway implements MachineGatewayControl {
  private readonly configuration: MachineConfiguration;
  private readonly logger: Logger;
  private readonly extensions: readonly Extension[];
  private serving: ServingGateway | null = null;
  private agentListener: AgentListenerStatus = { state: 'NOT_SERVING', reason: 'KEY_MISSING' };
  private refreshQueue: Promise<unknown> = Promise.resolve();
  private retryTimer: NodeJS.Timeout | null = null;
  private isStopped = false;

  constructor(configuration: MachineConfiguration, logger: Logger, extensions: readonly Extension[]) {
    this.configuration = configuration;
    this.logger = logger;
    this.extensions = extensions;
  }

  agentListenerStatus(): AgentListenerStatus {
    return this.agentListener;
  }

  agentListenerAddress(): { readonly host: string; readonly port: number } | null {
    return this.serving === null ? null : { host: this.serving.listenHost, port: boundPortOf(this.serving.server) };
  }

  refresh(options: { readonly isRebuildForced: boolean }): Promise<AgentListenerStatus> {
    const refreshed = this.refreshQueue.then(() => this.refreshNow(options.isRebuildForced));
    this.refreshQueue = refreshed.catch(() => undefined);
    return refreshed;
  }

  async stop(): Promise<void> {
    this.isStopped = true;
    this.clearRetry();
    await this.refreshQueue;
    await this.stopServing();
  }

  private clearRetry(): void {
    if (this.retryTimer !== null) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
  }

  /**
   * Try the agent listener again shortly, unless the gateway was stopped. A
   * retry that throws is logged and followed by another.
   */
  private scheduleRetry(): void {
    this.clearRetry();
    if (this.isStopped) {
      return;
    }
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      this.refresh({ isRebuildForced: false }).catch((error: unknown) => {
        this.logger.error(
          `Trying the agent listener again failed: ${describeError(error)}`
        );
        this.scheduleRetry();
      });
    }, LISTEN_RETRY_INTERVAL_MILLISECONDS);
  }

  private notServing(reason: Exclude<AgentListenerStatus['reason'], null>): AgentListenerStatus {
    this.agentListener = { state: 'NOT_SERVING', reason };
    return this.agentListener;
  }

  private async stopServing(): Promise<void> {
    const serving = this.serving;
    if (serving === null) {
      return;
    }
    this.serving = null;
    await closeServer(serving.server, () => serving.handler.close(), GATEWAY_STOP_DEADLINE_MILLISECONDS);
  }

  /**
   * A file of the machine that cannot be read or written makes this throw.
   * The status then says no agent is served, unless a gateway that was
   * serving before the failure still is.
   */
  private async refreshNow(isRebuildForced: boolean): Promise<AgentListenerStatus> {
    try {
      return await this.rebuildWhereNeeded(isRebuildForced);
    } catch (error) {
      if (this.serving === null) {
        this.notServing('UNEXPECTED_ERROR');
      }
      throw error;
    }
  }

  private async rebuildWhereNeeded(isRebuildForced: boolean): Promise<AgentListenerStatus> {
    this.clearRetry();
    if (this.isStopped) {
      return this.agentListener;
    }
    const directory = this.configuration.latchkeyDirectory;
    const encryptionKey = readSecret(join(directory, MACHINE_ENCRYPTION_KEY_FILENAME));
    const listenPassword = readSecret(join(directory, MACHINE_GATEWAY_PASSWORD_FILENAME));
    const listenHost = readListenHost(directory, this.logger);
    if (encryptionKey === null || listenPassword === null || listenHost === null) {
      await this.stopServing();
      if (encryptionKey === null) {
        return this.notServing('KEY_MISSING');
      }
      return this.notServing(listenPassword === null ? 'PASSWORD_MISSING' : 'LISTEN_ADDRESS_MISSING');
    }
    const serving = this.serving;
    if (
      serving !== null &&
      !isRebuildForced &&
      serving.encryptionKey === encryptionKey &&
      serving.listenPassword === listenPassword &&
      serving.listenHost === listenHost
    ) {
      return this.agentListener;
    }
    await this.stopServing();
    if (this.isStopped) {
      // Stopped while the gateway that was serving gave its requests their
      // deadline: nothing is built in its place.
      return this.agentListener;
    }

    // The curl router fails every request when the rules file it is pointed
    // at is missing, so one with no rules is created for a machine that has
    // none.
    const rulesPath = join(directory, DESKTOP_EGRESS_RULES_FILENAME);
    if (!existsSync(rulesPath)) {
      writeFileSync(rulesPath, '{}\n', { mode: 0o600 });
    }

    const result = await buildGateway(
      {
        directory,
        variables: {
          ...machineLatchkeyVariables(this.configuration, directory, encryptionKey),
          LATCHKEY_GATEWAY_LISTEN_PASSWORD: listenPassword,
        },
        maxBodySizeBytes: this.configuration.maxBodySizeBytes,
        extensions: this.extensions,
      },
      this.logger
    );
    if (!result.isBuilt) {
      this.logger.error(`The gateway could not be built (${result.reason}): ${result.detail}`);
      return this.notServing(result.reason);
    }
    if (this.isStopped) {
      await result.handler.close();
      return this.agentListener;
    }
    const server = http.createServer(result.handler.handleRequest);
    try {
      await listen(server, { kind: 'address', host: listenHost, port: this.configuration.agentListenPort });
    } catch (error) {
      this.logger.warning(
        `The agent listener could not be bound to ${listenHost}:${String(this.configuration.agentListenPort)}: ` +
          `${describeError(error)}; trying again shortly`
      );
      await result.handler.close();
      this.scheduleRetry();
      return this.notServing('LISTEN_FAILED');
    }
    this.serving = { handler: result.handler, server, encryptionKey, listenPassword, listenHost };
    this.agentListener = { state: 'SERVING', reason: null };
    this.logger.info(`Serving agents on ${listenHost}:${String(boundPortOf(server))}`);
    return this.agentListener;
  }
}

function readGeneration(generationFilePath: string): number | null {
  if (!existsSync(generationFilePath)) {
    return null;
  }
  const content = readFileSync(generationFilePath, 'utf-8').trim();
  return /^[0-9]+$/.test(content) ? Number(content) : null;
}

/**
 * A machine that holds neither a key nor a credential store is new, and gets
 * its key here. One that holds a store and no key has lost its key: a new one
 * would hide that from the desktop that can still recover the store, so
 * nothing is created.
 */
function createEncryptionKeyForNewMachine(latchkeyDirectory: string, logger: Logger): void {
  const keyPath = join(latchkeyDirectory, MACHINE_ENCRYPTION_KEY_FILENAME);
  if (readSecret(keyPath) !== null || existsSync(join(latchkeyDirectory, CREDENTIAL_STORE_FILENAME))) {
    return;
  }
  writeFileAtomically(keyPath, `${generateKey()}\n`);
  logger.info('Created the encryption key of a machine that held neither a key nor a credential store.');
}

/**
 * Write what this package owns of latchkey's config before anything reads
 * it. A config that cannot be read as one is left as it is: the machine then
 * runs without the package's settings, which its log says.
 */
function seedPackageSettings(latchkeyDirectory: string, logger: Logger): void {
  try {
    ensurePackageSettings(latchkeyDirectory);
  } catch (error) {
    if (!(error instanceof LatchkeyConfigError)) {
      throw error;
    }
    logger.error(`The package's settings were not written into the machine's config.json: ${error.message}`);
  }
}

/**
 * Bring what a machine holds to what this build keeps: its policy, seeded,
 * split and reconciled and then stamped, and the requests it kept for the
 * desktops, as requests of its own. Stopping anywhere leaves a machine the
 * next start brings up to date from where it stands.
 *
 * The stamp waits for no copy of a request. A policy that is split and not
 * stamped reads as the old format, which this doorway refuses to write and a
 * desktop from before the split would take for its own.
 */
async function bringMachineUpToDate(runtime: OperationRuntime, policyLocation: PolicyLocation): Promise<void> {
  const { logger } = runtime.host;
  const state = prepareMachinePolicy(policyLocation, logger);
  if (state === 'STAMP_DUE') {
    writePolicyFormatStamp(policyLocation);
  }
  if (state !== 'NEWER') {
    // CLEANUP: the copies go in phase 14 of specs/web-desktop-consolidation (see requests/filedRequests.ts).
    try {
      await adoptFiledRequests(runtime, policyLocation.permissionsPath);
    } catch (error) {
      logger.error(
        `The requests this machine kept for the desktops were not all turned into its own, which is tried ` +
          `again when the doorway next starts: ${describeError(error)}`
      );
    }
  }
  try {
    runtime.requests.prune(new Date());
  } catch (error) {
    logger.error(`The verdicts this machine no longer keeps were not all removed: ${describeError(error)}`);
  }
}

// CLEANUP: the route of the five documents goes with the documents themselves
// (see documents/document.ts), in phase 14 of specs/web-desktop-consolidation.
function createDocumentRoute(dispatcher: DocumentDispatcher): OwnerRoute {
  return async (request, response, pathname) => {
    if (!pathname.startsWith(LEGACY_DOCUMENT_PATH_PREFIX)) {
      return false;
    }
    const documentName = pathname.slice(LEGACY_DOCUMENT_PATH_PREFIX.length);
    if (!isDocumentName(documentName)) {
      return false;
    }
    if (request.method !== 'POST') {
      sendOwnerError(response, 405, 'METHOD_NOT_ALLOWED', 'A document is sent with POST.');
      return true;
    }
    let body: Buffer;
    try {
      body = await readBody(request, DOCUMENT_BODY_LIMIT_BYTES);
    } catch (error) {
      if (error instanceof BodyTooLargeError) {
        sendOwnerError(response, 413, 'BODY_TOO_LARGE', error.message);
        return true;
      }
      throw error;
    }
    // The status is 200 whatever the outcome, which the answer's last line
    // names: the remote command that carries a document reads only the body.
    sendText(response, 200, await dispatcher.answer(documentName, body.toString('utf-8')));
    return true;
  };
}

/**
 * What a machine's signed listener is to do: it is bound to the address the
 * agent listener binds, while the machine's state says its workspace has web
 * access and the key its answers are signed with can be read.
 */
function planSignedListener(
  configuration: MachineConfiguration,
  webAccessStatePath: string,
  logger: Logger
): SignedListenerPlan {
  if (readMachineWebAccess(webAccessStatePath)?.is_open !== true) {
    return { kind: 'CLOSED' };
  }
  if (readPrivateKeyFile(configuration.hostKeyPath) === null) {
    return { kind: 'NOT_SERVING', reason: 'ANSWER_KEY_UNREADABLE' };
  }
  const listenHost = readListenHost(configuration.latchkeyDirectory, logger);
  return listenHost === null
    ? { kind: 'NOT_SERVING', reason: 'LISTEN_ADDRESS_MISSING' }
    : { kind: 'BIND', host: listenHost, port: configuration.signedListenPort };
}

/**
 * Who may sign for an audience on a machine: the audience is the one of the
 * host the machine's state names, and the keys are root's authorized keys as
 * the file holds them now, so whoever can log in as root can sign and no one
 * else.
 */
function resolveMachineAudience(
  configuration: MachineConfiguration,
  webAccessStatePath: string,
  audience: string
): AudienceResolution {
  const state = readMachineWebAccess(webAccessStatePath);
  if (state === null || !state.is_open || audience !== audienceOf(state.host_id)) {
    return { kind: 'WRONG_AUDIENCE' };
  }
  return {
    kind: 'ACCEPTED',
    authorizedKeys: readAuthorizedKeysFile(configuration.authorizedKeysPath),
    hostId: undefined,
  };
}

/**
 * The doorway of a workspace's machine. Its owner side is a socket only root
 * can open, which a desktop reaches over its SSH connection. Its agent
 * listener binds the docker bridge address, and no owner route exists on it.
 * Its signed listener binds the same address while the workspace has web
 * access, and carries the owner's operations a web client signs.
 */
export async function startMachineDoorway(configuration: MachineConfiguration, logger: Logger): Promise<RunningDoorway> {
  ensureOwnerOnlyDirectory(configuration.latchkeyDirectory);
  // A reboot empties these. A gateway that starts before any desktop has
  // announced itself again finds the records' directory there, empty.
  ensureRuntimeDirectory(configuration.runtimeDirectory, configuration.isRamBackedRuntimeDirectoryRequired);
  ensureRuntimeDirectory(configuration.devicesDirectory, configuration.isRamBackedRuntimeDirectoryRequired);
  createEncryptionKeyForNewMachine(configuration.latchkeyDirectory, logger);
  seedPackageSettings(configuration.latchkeyDirectory, logger);

  const readEncryptionKey = (): string | null =>
    readSecret(join(configuration.latchkeyDirectory, MACHINE_ENCRYPTION_KEY_FILENAME));
  // A document and an operation that changes state take turns with each
  // other, so neither writes over what the other is in the middle of.
  const writes = new SerialQueue();
  const policyLocation = machinePolicyLocation(configuration.latchkeyDirectory);
  const desktopSignal = new DesktopSignal(configuration.devicesDirectory, logger);
  const runtime = createOperationRuntime(
    {
      logger,
      latchkeyDirectory: configuration.latchkeyDirectory,
      isStoreShared: false,
      readEncryptionKey,
      latchkeyVariables: (directory, encryptionKey) =>
        machineLatchkeyVariables(configuration, directory, encryptionKey),
      resolvePolicy: () => policyLocation,
      seedPolicy: machineSeedPolicy,
      scratchDirectory: {
        path: configuration.runtimeDirectory,
        isRamBackedRequired: configuration.isRamBackedRuntimeDirectoryRequired,
      },
      devicesDirectory: {
        path: configuration.devicesDirectory,
        isRamBackedRequired: configuration.isRamBackedRuntimeDirectoryRequired,
      },
      isBrowserStateServed: true,
      fetchJson: createFetchWellKnownJson(logger),
      thisComputer: null,
      announceRequestsChanged: () => {
        desktopSignal.tellDesktops();
      },
    },
    writes
  );
  // Before either side serves, so that no agent and no client meets a policy that is halfway.
  try {
    await bringMachineUpToDate(runtime, policyLocation);
  } catch (error) {
    logger.error(
      `This machine's policy could not be brought up to date, which is tried again when the doorway ` +
        `next starts: ${describeError(error)}`
    );
  }
  const operations = createOwnerOperations(runtime);
  // The doorway's own routes come first: the extension that forwards to a
  // desktop takes every route under the prefixes it knows.
  const gateway = new MachineGateway(configuration, logger, [
    createMachineAgentExtension(runtime, policyLocation.permissionsPath),
    ...(await loadMachineExtensions()),
  ]);
  // The signed listener carries the status, which describes that listener, so
  // what carries a call out is named before it can be made.
  let carryOut: (call: OwnerCall) => Promise<OwnerAnswer>;
  const webAccessStatePath = webAccessStatePathOf(policyLocation);
  const logSignedListenerFailure = (error: unknown): void => {
    logger.error(`The signed listener could not be looked at again: ${describeError(error)}`);
  };
  const signedBinding: SignedListenerBinding = new SignedListenerBinding(
    createSignedRequestListener({
      logger,
      envelopeKey: await EnvelopeKey.generate(),
      nonces: new NonceCache(),
      resolveAudience: (audience) => resolveMachineAudience(configuration, webAccessStatePath, audience),
      readAnswerKey: () => readPrivateKeyFile(configuration.hostKeyPath),
      reportAnswerKeyUnreadable: () => {
        signedBinding.refresh().catch(logSignedListenerFailure);
      },
      carryOut: (call) => carryOut(call),
    }),
    () => planSignedListener(configuration, webAccessStatePath, logger),
    logger
  );
  const readSignedListenerStatus = (): SignedListenerStatus => {
    const answerKey = readPrivateKeyFile(configuration.hostKeyPath);
    return {
      ...signedBinding.state(),
      host_id: readMachineWebAccess(webAccessStatePath)?.host_id ?? null,
      answer_key: answerKey === null ? null : publicKeyLineOf(answerKey.publicKey),
    };
  };
  const signedListener: SignedListenerControl = {
    refresh: () => signedBinding.refresh(),
    status: readSignedListenerStatus,
  };
  const machineGroup = createSocketOnlyOperations(runtime, machineGroupOperations(runtime, signedListener, gateway));
  const operationNames = listOperationNames(operations, machineGroup);
  const dispatcher = new DocumentDispatcher(
    {
      configuration,
      logger,
      // A document may change the address both listeners bind.
      gateway: {
        refresh: async (options) => {
          try {
            return await gateway.refresh(options);
          } finally {
            await signedBinding.refresh().catch(logSignedListenerFailure);
          }
        },
      },
      operationNames,
    },
    writes
  );
  const readStatus = (): DoorwayStatus =>
    buildStatus({
      role: 'machine',
      latchkeyDirectory: configuration.latchkeyDirectory,
      generation: readGeneration(configuration.generationFilePath),
      agentListener: gateway.agentListenerStatus(),
      signedListener: readSignedListenerStatus(),
      encryptionKey: readEncryptionKey(),
      operations: operationNames,
      catalogVersion: operations.keptCatalogVersion(),
    });
  const readStatusWithCatalog = async (): Promise<DoorwayStatus> => {
    await operations.readCatalogVersion();
    return readStatus();
  };
  const statusAnswerer = createStatusAnswerer(readStatusWithCatalog);
  carryOut = createOwnerCarrier([statusAnswerer, operations.answerer], logger);

  const ownerServer = http.createServer(
    createOwnerRequestListener(
      [ownerRouteOf(statusAnswerer), operations.route, machineGroup.route, createDocumentRoute(dispatcher)],
      logger
    )
  );
  await listenOnOwnerOnlySocket(ownerServer, configuration.ownerSocketPath);
  logger.info(`The doorway of this machine is serving its owner side on ${configuration.ownerSocketPath}`);

  // The owner side is what a desktop repairs a machine through, so it goes on
  // serving whatever keeps the gateway from being built.
  try {
    await gateway.refresh({ isRebuildForced: false });
  } catch (error) {
    logger.error(`The gateway could not be built: ${describeError(error)}`);
  }
  const agentListener = gateway.agentListenerStatus();
  if (agentListener.state !== 'SERVING') {
    logger.warning(`Not serving agents yet: ${agentListener.reason}`);
  }
  await signedBinding.refresh().catch(logSignedListenerFailure);

  return {
    stop: async () => {
      await closeServer(ownerServer, () => Promise.resolve(), 0);
      await signedBinding.stop();
      await gateway.stop();
      desktopSignal.stop();
      rmSync(configuration.ownerSocketPath, { force: true });
    },
    status: readStatus,
    agentListenerAddress: () => gateway.agentListenerAddress(),
    signedListenerAddress: () => signedBinding.address(),
  };
}
