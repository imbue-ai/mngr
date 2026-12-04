import { existsSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import * as http from 'node:http';
import { join } from 'node:path';

import { generateKey, type Extension, type GatewayRequestHandler } from 'latchkey';

import type { MachineConfiguration } from './configuration.js';
import type { MachineGatewayControl } from './documents/context.js';
import { DocumentDispatcher, isDocumentName } from './documents/dispatch.js';
import { describeError, MachineFileError } from './errors.js';
import { loadMachineExtensions } from './extensions/load.js';
import { buildGateway, GATEWAY_STOP_DEADLINE_MILLISECONDS, type RefusedRequestCheck } from './gateway.js';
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
import { machineGroupOperations } from './operations/machine.js';
import {
  createFetchWellKnownJson,
  createOperationRuntime,
  createOwnerOperations,
  createSocketOnlyOperations,
  listOperationNames,
} from './operations/operations.js';
import { isSamePolicyFile, machinePolicyLocation } from './operations/policyLocation.js';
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
import { removeHealthLine, writeHealthLine } from './machine/health.js';
import { createSystemctlUpdaterUnit } from './machine/updaterUnits.js';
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
import { createLimitedGrantCheck } from './requests/limitedGrantCheck.js';
import type { RunningDoorway } from './running.js';
import { SerialQueue } from './serialQueue.js';
import type { AudienceResolution } from './signed/profile.js';
import { createRoleSignedListener } from './signed/roleListener.js';
import { readAuthorizedKeysFile } from './signed/sshKeys.js';
import { audienceOf } from './signed/types.js';
import { readMachineWebAccess, webAccessStatePathOf } from './signed/webAccess.js';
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
  private readonly checkRefused: RefusedRequestCheck;
  private readonly reportAgentListener: (status: AgentListenerStatus) => void;
  private serving: ServingGateway | null = null;
  private agentListener: AgentListenerStatus = { state: 'NOT_SERVING', reason: 'KEY_MISSING' };
  private refreshQueue: Promise<unknown> = Promise.resolve();
  private retryTimer: NodeJS.Timeout | null = null;
  private isStopped = false;

  /** `reportAgentListener` is told what the agent listener's status is each time it becomes another. */
  constructor(
    configuration: MachineConfiguration,
    logger: Logger,
    extensions: readonly Extension[],
    checkRefused: RefusedRequestCheck,
    reportAgentListener: (status: AgentListenerStatus) => void
  ) {
    this.configuration = configuration;
    this.logger = logger;
    this.extensions = extensions;
    this.checkRefused = checkRefused;
    this.reportAgentListener = reportAgentListener;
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

  private setAgentListener(status: AgentListenerStatus): AgentListenerStatus {
    const isChanged = status.state !== this.agentListener.state || status.reason !== this.agentListener.reason;
    this.agentListener = status;
    if (isChanged) {
      this.reportAgentListener(status);
    }
    return status;
  }

  private notServing(reason: Exclude<AgentListenerStatus['reason'], null>): AgentListenerStatus {
    return this.setAgentListener({ state: 'NOT_SERVING', reason });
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
        checkRefused: this.checkRefused,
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
    this.logger.info(`Serving agents on ${listenHost}:${String(boundPortOf(server))}`);
    return this.setAgentListener({ state: 'SERVING', reason: null });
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
      update: {
        packageVersion: configuration.packageVersion,
        stateDirectory: configuration.updateStateDirectory,
        requestDirectory: configuration.updateRequestDirectory,
        unit: createSystemctlUpdaterUnit(configuration.systemctlPath),
      },
      fetchJson: createFetchWellKnownJson(logger),
      thisComputer: null,
      announceRequestsChanged: () => {
        desktopSignal.tellDesktops();
      },
    },
    writes
  );
  const operations = createOwnerOperations(runtime);
  // An updater that finds no line takes the doorway for one that did not come
  // up, so a line that cannot be written is the updater's to act on, and never
  // ends the doorway.
  const reportHealth = (agentListener: AgentListenerStatus): void => {
    try {
      writeHealthLine(configuration.healthFilePath, configuration.packageVersion, agentListener);
    } catch (error) {
      logger.error(
        `The health line could not be written to ${configuration.healthFilePath}: ${describeError(error)}`
      );
    }
  };
  // The doorway's own routes come first: the extension that forwards to a
  // desktop takes every route under the prefixes it knows.
  const gateway = new MachineGateway(
    configuration,
    logger,
    [createMachineAgentExtension(runtime, policyLocation.permissionsPath), ...(await loadMachineExtensions())],
    createLimitedGrantCheck(runtime, (policyPath) =>
      isSamePolicyFile(policyPath, policyLocation.permissionsPath) ? policyLocation : null
    ),
    reportHealth
  );
  // The signed listener carries the status, which describes that listener, so
  // what carries a call out is named before it can be made.
  let carryOut: (call: OwnerCall) => Promise<OwnerAnswer>;
  const webAccessStatePath = webAccessStatePathOf(policyLocation);
  const signedListener = await createRoleSignedListener({
    logger,
    answerKeyPath: configuration.answerKeyPath,
    resolveAudience: (audience) => resolveMachineAudience(configuration, webAccessStatePath, audience),
    isOpen: () => readMachineWebAccess(webAccessStatePath)?.is_open === true,
    // The address the agent listener binds.
    readListenAddress: () => {
      const listenHost = readListenHost(configuration.latchkeyDirectory, logger);
      return listenHost === null ? null : { host: listenHost, port: configuration.signedListenPort };
    },
    readHostId: () => readMachineWebAccess(webAccessStatePath)?.host_id ?? null,
    carryOut: (call) => carryOut(call),
  });
  const signedBinding = signedListener.binding;
  const machineGroup = createSocketOnlyOperations(
    runtime,
    machineGroupOperations(runtime, { refresh: () => signedBinding.refresh(), status: signedListener.status }, gateway)
  );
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
            await signedBinding.refreshOrLog();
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
      packageVersion: configuration.packageVersion,
      generation: readGeneration(configuration.generationFilePath),
      agentListener: gateway.agentListenerStatus(),
      signedListener: signedListener.status(),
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
  // Before either side serves, so that no agent and no client meets a policy
  // that is halfway, and after everything above that can keep this doorway
  // from starting: a migration has no way back, and the package before this
  // one can be put back only for as long as the policy's stamp has not moved.
  try {
    await bringMachineUpToDate(runtime, policyLocation);
  } catch (error) {
    logger.error(
      `This machine's policy could not be brought up to date, which is tried again when the doorway ` +
        `next starts: ${describeError(error)}`
    );
  }
  await listenOnOwnerOnlySocket(ownerServer, configuration.ownerSocketPath);
  logger.info(`The doorway of this machine is serving its owner side on ${configuration.ownerSocketPath}`);
  reportHealth(gateway.agentListenerStatus());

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
  await signedBinding.refreshOrLog();

  return {
    stop: async () => {
      await closeServer(ownerServer, () => Promise.resolve(), 0);
      await signedBinding.stop();
      await gateway.stop();
      try {
        removeHealthLine(configuration.healthFilePath);
      } catch (error) {
        logger.error(
          `The health line at ${configuration.healthFilePath} could not be removed: ${describeError(error)}`
        );
      }
      desktopSignal.stop();
      rmSync(configuration.ownerSocketPath, { force: true });
    },
    status: readStatus,
    agentListenerAddress: () => gateway.agentListenerAddress(),
    signedListenerAddress: () => signedBinding.address(),
  };
}
