import { existsSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { describeError } from '../errors.js';
import { LatchkeyCommandError, runLatchkeyCommand } from '../gateway.js';
import {
  CREDENTIAL_STORE_FILENAME,
  DATA_FORMAT_VERSION_FILENAME,
  ensureRuntimeDirectory,
  PLUGINS_DIRECTORY_NAME,
} from '../machine/files.js';
import {
  buildCredentialCommandArgv,
  CredentialCommandError,
  describeCredentialCommandFailure,
} from '../policy/credentialCommands.js';
import { isCustomServiceName } from '../policy/customServices.js';
import type { JsonObject } from '../policy/json.js';
import { removeServiceRegistration } from '../policy/latchkeyConfig.js';
import { readPolicy, writePolicy } from '../policy/policyFile.js';
import { isBase64, optionalObject, requireKnownMembers, requireNonEmptyText, requireText } from './body.js';
import type { CatalogServiceRecord } from './catalog.js';
import type { ServiceDescription } from './host.js';
import { requireCurrentPolicyFormat, withoutAccountGrants } from './policy.js';
import { OperationRefusal } from './refusal.js';
import type { Operation, OperationCall } from './route.js';
import type { OperationRuntime } from './runtime.js';
import { readSnapshot } from './snapshot.js';
import {
  CREDENTIAL_CHECK_TIMEOUT_MILLISECONDS,
  type CredentialCheckStatus,
  type CredentialsCheckAnswer,
  type SnapshotAnswer,
} from './types.js';

// What latchkey calls the state of an account's credential once it asked the
// service. A credential it cannot check, as one set as a bare header, is unknown.
const VALID_STATUS = 'valid';
const UNUSABLE_STATUSES: readonly string[] = ['missing', 'invalid'];

async function requireService(runtime: OperationRuntime, serviceName: string): Promise<CatalogServiceRecord> {
  const service = (await runtime.catalog.current()).services.get(serviceName);
  if (service === undefined) {
    throw new OperationRefusal('UNKNOWN_SERVICE', `This machine has no service named ${serviceName}.`);
  }
  return service;
}

/** A service an account can be stored for is one the machine's latchkey serves, and not only one the catalog describes. */
function requireServedService(service: CatalogServiceRecord): void {
  if (!service.isServedByLatchkey) {
    throw new OperationRefusal('UNKNOWN_SERVICE', `This machine's latchkey does not serve ${service.entry.name}.`);
  }
}

/**
 * Ask latchkey, over the network, whether each stored account of a service
 * still works. Resolves to null when the check has no word on any account:
 * latchkey has no answer in the time a check may take, or the check itself
 * fails. The command cannot be stopped, so it is left to end by latchkey's
 * own limit.
 */
async function describeServiceOnline(
  runtime: OperationRuntime,
  serviceName: string
): Promise<ServiceDescription | null> {
  const describing = runtime.store.describeService(serviceName, { isOffline: false }).catch((error: unknown) => {
    runtime.host.logger.warning(`Checking the accounts of ${serviceName} failed: ${describeError(error)}`);
    return null;
  });
  let timer: NodeJS.Timeout | undefined;
  const givenUp = new Promise<null>((resolve) => {
    timer = setTimeout(() => {
      resolve(null);
    }, runtime.host.credentialCheckTimeoutMilliseconds ?? CREDENTIAL_CHECK_TIMEOUT_MILLISECONDS);
  });
  try {
    return await Promise.race([describing, givenUp]);
  } finally {
    clearTimeout(timer);
  }
}

function readTypedValues(values: JsonObject, fieldNames: readonly string[]): ReadonlyMap<string, string> {
  const unknown = Object.keys(values).filter((name) => !fieldNames.includes(name));
  if (unknown.length > 0) {
    throw new OperationRefusal('BAD_REQUEST', `The service takes no value named: ${unknown.join(', ')}.`);
  }
  return new Map(
    Object.entries(values).map(([name, value]) => {
      if (typeof value !== 'string') {
        throw new OperationRefusal('BAD_REQUEST', `The value of ${name} must be a string.`);
      }
      return [name, value];
    })
  );
}

/**
 * Fill the values a client typed into latchkey's own command for the
 * service, and run it for the account. The command holds the values, so
 * neither it nor what fails around it is logged.
 */
async function storeTypedValues(
  runtime: OperationRuntime,
  service: CatalogServiceRecord,
  account: string,
  values: JsonObject
): Promise<void> {
  const serviceName = service.entry.name;
  const command = service.credentialCommand;
  if (command === null) {
    throw new OperationRefusal('BAD_REQUEST', `${serviceName} takes no typed credentials.`);
  }
  let commandArguments: readonly string[];
  try {
    commandArguments = buildCredentialCommandArgv(command, readTypedValues(values, command.parameterNames), account);
  } catch (error) {
    if (error instanceof CredentialCommandError) {
      throw new OperationRefusal('BAD_REQUEST', `The credentials are incomplete: ${error.message}.`);
    }
    throw error;
  }
  const environment = runtime.store.environment();
  try {
    await runLatchkeyCommand(commandArguments, environment, runtime.host.logger, { commandName: 'auth set' });
  } catch (error) {
    if (error instanceof LatchkeyCommandError) {
      throw new OperationRefusal(
        'CREDENTIALS_REFUSED',
        `Latchkey refused the credentials for ${serviceName}.`,
        describeCredentialCommandFailure(error.output) || null
      );
    }
    // Whatever else failed may quote the command, so only its kind is told.
    const kind = error instanceof Error ? error.name : 'an unknown failure';
    runtime.host.logger.error(`Storing typed credentials for ${serviceName} failed: ${kind}`);
    throw new OperationRefusal('INTERNAL_ERROR', `The doorway failed to store the credentials for ${serviceName}.`);
  }
}

/**
 * Ask the service whether an account that was just stored works. Latchkey
 * checks only the form of what it is handed, so credentials that are well
 * formed and wrong are stored, and fail when the service is asked.
 */
async function requireUsableAccount(runtime: OperationRuntime, serviceName: string, account: string): Promise<void> {
  const stored = (await describeServiceOnline(runtime, serviceName))?.accounts.find(
    (entry) => entry.account === account
  );
  if (stored === undefined || UNUSABLE_STATUSES.includes(stored.credentialStatus)) {
    throw new OperationRefusal(
      'CREDENTIALS_UNUSABLE',
      `${serviceName} did not accept the credentials, or could not be reached to check them. They stay stored.`
    );
  }
}

function decodeBase64(encoded: string, memberName: string): Buffer {
  if (!isBase64(encoded)) {
    throw new OperationRefusal('BAD_REQUEST', `The bundle's ${memberName} is not the base64 it should be.`);
  }
  return Buffer.from(encoded, 'base64');
}

/**
 * Merge one account out of a bundle into the machine's store. The bundle is
 * a credential store under a key made for this one delivery, so it is
 * unpacked where nothing outlives a boot and removed however the merge
 * ends. It is merged and not written over the store: the accounts already
 * here survive gaining one.
 */
async function mergeBundle(
  runtime: OperationRuntime,
  serviceName: string,
  account: string,
  bundle: JsonObject
): Promise<void> {
  requireKnownMembers(bundle, ['store', 'data_format_version', 'key']);
  const bundledStore = decodeBase64(requireNonEmptyText(bundle, 'store'), 'store');
  const dataFormatVersion = decodeBase64(requireNonEmptyText(bundle, 'data_format_version'), 'data_format_version');
  const bundleKey = requireNonEmptyText(bundle, 'key');
  const { host } = runtime;
  // Refuses a store the merge could not be made into before anything is unpacked.
  runtime.store.environment();
  const machineKey = host.readEncryptionKey();
  if (machineKey === null) {
    throw new OperationRefusal('STORE_UNAVAILABLE', 'The machine holds no key for its credential store.');
  }

  ensureRuntimeDirectory(host.scratchDirectory.path, host.scratchDirectory.isRamBackedRequired);
  const scratchDirectory = mkdtempSync(join(host.scratchDirectory.path, 'bundle.'));
  try {
    const bundleDirectory = join(scratchDirectory, 'bundle');
    mkdirSync(bundleDirectory, { mode: 0o700 });
    writeFileSync(join(bundleDirectory, CREDENTIAL_STORE_FILENAME), bundledStore, { mode: 0o600 });
    writeFileSync(join(bundleDirectory, DATA_FORMAT_VERSION_FILENAME), dataFormatVersion, { mode: 0o600 });
    // A plugin can define the kind of credential a bundle carries, and
    // latchkey loads plugins from the directory it runs against.
    const pluginsDirectory = join(host.latchkeyDirectory, PLUGINS_DIRECTORY_NAME);
    if (existsSync(pluginsDirectory)) {
      symlinkSync(pluginsDirectory, join(bundleDirectory, PLUGINS_DIRECTORY_NAME));
    }
    await reencryptBundle(runtime, bundleDirectory, bundleKey, machineKey, serviceName, account);
  } finally {
    rmSync(scratchDirectory, { recursive: true, force: true });
  }
}

/**
 * Run the merge itself: the command runs against the bundle under the
 * bundle's own key, and reads the key of the store it writes into from its
 * standard input.
 */
async function reencryptBundle(
  runtime: OperationRuntime,
  bundleDirectory: string,
  bundleKey: string,
  machineKey: string,
  serviceName: string,
  account: string
): Promise<void> {
  const { host } = runtime;
  try {
    await runLatchkeyCommand(
      ['auth', 're-encrypt', host.latchkeyDirectory, '--services', serviceName, '--account', account],
      { directory: bundleDirectory, variables: host.latchkeyVariables(bundleDirectory, bundleKey) },
      host.logger,
      { stdin: machineKey }
    );
  } catch (error) {
    if (error instanceof LatchkeyCommandError) {
      throw new OperationRefusal(
        'BUNDLE_UNREADABLE',
        `The bundle does not hold that account of ${serviceName}, or its key does not open it.`,
        describeCredentialCommandFailure(error.output) || null
      );
    }
    // Whatever else failed was handed two keys, so only its kind is told.
    const kind = error instanceof Error ? error.name : 'an unknown failure';
    host.logger.error(`Merging a bundle for ${serviceName} failed: ${kind}`);
    throw new OperationRefusal('INTERNAL_ERROR', `The doorway failed to merge the bundle for ${serviceName}.`);
  }
}

/**
 * Store one account. It takes its turn itself, around storing: asking the
 * service whether typed values work waits on the network, with no turn held.
 */
async function add(runtime: OperationRuntime, call: OperationCall): Promise<SnapshotAnswer> {
  requireKnownMembers(call.body, ['service', 'account', 'values', 'bundle']);
  const serviceName = requireNonEmptyText(call.body, 'service');
  const account = requireText(call.body, 'account');
  const values = optionalObject(call.body, 'values');
  const bundle = optionalObject(call.body, 'bundle');
  if ((values === null) === (bundle === null)) {
    throw new OperationRefusal('BAD_REQUEST', 'A request to add credentials names exactly one of values and bundle.');
  }
  await runtime.writes.run(async () => {
    const service = await requireService(runtime, serviceName);
    requireServedService(service);
    if (values !== null) {
      await storeTypedValues(runtime, service, account, values);
    } else if (bundle !== null) {
      await mergeBundle(runtime, serviceName, account, bundle);
    }
  });
  if (values !== null) {
    await requireUsableAccount(runtime, serviceName, account);
  }
  // Read after the wait for the service and not in the turn, where it would
  // be older than the answer of a change made during that wait.
  return { snapshot: await readSnapshot(runtime, call.policy) };
}

async function clear(runtime: OperationRuntime, call: OperationCall): Promise<SnapshotAnswer> {
  requireKnownMembers(call.body, ['service', 'account']);
  const serviceName = requireNonEmptyText(call.body, 'service');
  const account = requireText(call.body, 'account');
  // The answer holds the snapshot, so a doorway that could not read one refuses before it changes anything.
  runtime.store.environment();
  const service = (await runtime.catalog.current()).services.get(serviceName);
  // A registered service leaves the catalog with its last account, so the
  // second delivery of the clear that removed it finds no such service. It
  // still has its grants to remove, under the one scope such a service has,
  // which is named after it.
  if (service === undefined && !isCustomServiceName(serviceName)) {
    throw new OperationRefusal('UNKNOWN_SERVICE', `This machine has no service named ${serviceName}.`);
  }
  const scopeNames = new Set(service === undefined ? [serviceName] : service.entry.scopes.map((scope) => scope.scope));
  requireCurrentPolicyFormat(call.policy);

  if (service?.isServedByLatchkey === true) {
    await runtime.store.run(['auth', 'clear', '-y', serviceName, '--account', account]);
    const isLastAccountGone = !(await runtime.store.listAccounts()).some((stored) => stored.service === serviceName);
    // A registration nothing is connected to would only make the next
    // request for its origin reuse what an earlier one asked for.
    if (service.entry.kind === 'REGISTERED' && isLastAccountGone) {
      removeServiceRegistration(runtime.host.latchkeyDirectory, serviceName);
    }
  }
  // The policy last: a clear that stops before it leaves grants with nothing
  // behind them, which the same clear sent again removes.
  writePolicy(call.policy, withoutAccountGrants(readPolicy(call.policy), scopeNames, account));
  return { snapshot: await readSnapshot(runtime, call.policy) };
}

function checkStatusOf(credentialStatus: string | undefined): CredentialCheckStatus {
  if (credentialStatus === VALID_STATUS) {
    return 'VALID';
  }
  return credentialStatus !== undefined && UNUSABLE_STATUSES.includes(credentialStatus) ? 'INVALID' : 'UNKNOWN';
}

async function check(runtime: OperationRuntime, call: OperationCall): Promise<CredentialsCheckAnswer> {
  requireKnownMembers(call.body, ['service']);
  const service = await requireService(runtime, requireNonEmptyText(call.body, 'service'));
  const serviceName = service.entry.name;
  if (!service.isServedByLatchkey) {
    return { accounts: [] };
  }
  const storedAccounts = (await runtime.store.listAccounts())
    .filter((stored) => stored.service === serviceName)
    .map((stored) => stored.account);
  if (storedAccounts.length === 0) {
    return { accounts: [] };
  }
  const described = await describeServiceOnline(runtime, serviceName);
  const statusByAccount = new Map(described?.accounts.map((entry) => [entry.account, entry.credentialStatus]));
  // An account the check has no word on, as when it did not answer in time, is one whose state is not known.
  return {
    accounts: storedAccounts.map((account) => ({ account, status: checkStatusOf(statusByAccount.get(account)) })),
  };
}

export function credentialsOperations(runtime: OperationRuntime): readonly Operation[] {
  return [
    { name: 'credentials.add', method: 'POST', turn: 'OWN', handle: (call) => add(runtime, call) },
    { name: 'credentials.clear', method: 'POST', turn: 'WHOLE', handle: (call) => clear(runtime, call) },
    { name: 'credentials.check', method: 'POST', turn: 'NONE', handle: (call) => check(runtime, call) },
  ];
}
