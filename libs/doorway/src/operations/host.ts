import type { CliResult, LatchkeyEnvironment } from 'latchkey';

import { describeError } from '../errors.js';
import {
  LatchkeyCommandError,
  runLatchkeyCommand,
  type LatchkeyCommandOptions,
  type LatchkeyDirectoryEnvironment,
} from '../gateway.js';
import type { Logger } from '../logging.js';
import type { UpdaterUnit } from '../machine/updaterUnits.js';
import {
  compareText,
  isJsonObject,
  isStringArray,
  memberOf,
  parseJson,
  type JsonObject,
  type JsonValue,
} from '../policy/json.js';
import type { FetchJson } from '../policy/mcpMetadata.js';
import type { PolicyDocument, PolicyLocation } from '../policy/policyFile.js';
import type { ThisComputer } from '../requests/checks.js';
import { describeCredentialStore } from '../status.js';
import { OperationRefusal } from './refusal.js';
import type { SnapshotAccount } from './types.js';

/** A directory an operation writes what must not outlive a boot into, and whether it is refused unless it is kept in memory. */
export interface RuntimeDirectory {
  readonly path: string;
  readonly isRamBackedRequired: boolean;
}

/** What the update of a machine's own doorway is read from and started through. */
export interface UpdateHost {
  /** The version of the package the running doorway was started from. */
  readonly packageVersion: string;
  /** Where the updater keeps what its last run came to. */
  readonly stateDirectory: string;
  /** Where the doorway writes what a run is to do, for the unit that carries it out. */
  readonly requestDirectory: string;
  readonly unit: UpdaterUnit;
}

/**
 * What the operations of one doorway are carried out over: everything a
 * role knows that an operation needs, handed over so that no operation reads
 * the process's environment.
 */
export interface OperationHost {
  readonly logger: Logger;
  /** The directory of the credential store and of latchkey's `config.json`. */
  readonly latchkeyDirectory: string;
  /** Whether the credential store is one for several policies. */
  readonly isStoreShared: boolean;
  /** The key of the credential store as the doorway holds it now, or null when it holds none. */
  readEncryptionKey(): string | null;
  /** The variables latchkey is configured by for a command over `directory`, whose store is under `encryptionKey`. */
  latchkeyVariables(directory: string, encryptionKey: string): LatchkeyEnvironment;
  /**
   * The policy a request is about, by the host it names. Throws an
   * `OperationRefusal` for a request that names none this doorway keeps.
   */
  resolvePolicy(hostId: string | undefined): PolicyLocation;
  /**
   * The policy a host with no policy file starts from. A grant for such a
   * host is written into this one, so that no policy holds a grant and none
   * of what every agent of the host may do.
   */
  seedPolicy(): PolicyDocument;
  /** Where a bundle of credentials, or a browser state, is unpacked for as long as it takes to take it in or hand it out. */
  readonly scratchDirectory: RuntimeDirectory;
  /** Where the records of the connected desktops are, or null in a role that keeps none. */
  readonly devicesDirectory: RuntimeDirectory | null;
  /**
   * Whether the doorway hands out and takes back the browser state of its
   * latchkey directory. Only a workspace's machine does: the browser state
   * of the user's own computer may hold every cookie of the user's own
   * browser, and is handed to nobody.
   */
  readonly isBrowserStateServed: boolean;
  /**
   * The update of the doorway itself, or null in a role whose doorway is
   * updated with the app that ships it.
   */
  readonly update: UpdateHost | null;
  /** Reads one well-known document of a server on the network. */
  readonly fetchJson: FetchJson;
  /**
   * How long an operation waits for latchkey to ask a service whether its
   * accounts work, which is `CREDENTIAL_CHECK_TIMEOUT_MILLISECONDS` when the
   * role names no other bound.
   */
  readonly credentialCheckTimeoutMilliseconds?: number;
  /**
   * The computer the doorway runs on, which a request for one of its
   * features is checked against, or null on a machine: a machine checks such
   * a request by its form alone, and the computer it is for decides.
   */
  readonly thisComputer: ThisComputer | null;
  /** Tell whoever follows the requests filed under the policy at `policyPath` that they changed. */
  announceRequestsChanged(policyPath: string): void;
}

/** What latchkey says of one service: how it is signed in to, and the accounts stored for it. */
export interface ServiceDescription {
  readonly authOptions: readonly string[];
  readonly isSystemBrowserLoginSupported: boolean;
  /** The example of the command that stores its credentials by hand, or null when latchkey gives none. */
  readonly setCredentialsExample: string | null;
  /** Each stored account with the state latchkey reports for its credential, as latchkey words it. */
  readonly accounts: readonly { readonly account: string; readonly credentialStatus: string }[];
}

function parseJsonOutput(result: CliResult, commandName: string): JsonValue {
  try {
    return parseJson(result.stdout);
  } catch (error) {
    if (error instanceof SyntaxError) {
      throw new LatchkeyCommandError(commandName, { exitCode: 0, stdout: '', stderr: 'it printed no JSON' });
    }
    throw error;
  }
}

function textMember(object: JsonObject, key: string): string | null {
  const value = memberOf(object, key);
  return typeof value === 'string' ? value : null;
}

function describeServiceFrom(payload: JsonObject): ServiceDescription {
  const authOptions = memberOf(payload, 'authOptions');
  const capabilities = memberOf(payload, 'capabilities');
  const credentials = memberOf(payload, 'credentials');
  return {
    authOptions: isStringArray(authOptions) ? authOptions : [],
    isSystemBrowserLoginSupported: isJsonObject(capabilities) && memberOf(capabilities, 'systemBrowserLogin') === true,
    setCredentialsExample: textMember(payload, 'setCredentialsExample'),
    accounts: Object.entries(isJsonObject(credentials) ? credentials : {}).map(([account, entry]) => ({
      account,
      credentialStatus: (isJsonObject(entry) ? textMember(entry, 'credentialStatus') : null) ?? 'unknown',
    })),
  };
}

/**
 * The latchkey commands the operations run over a doorway's credential
 * store, each inside the doorway's process.
 */
export class MachineStore {
  private readonly host: OperationHost;

  constructor(host: OperationHost) {
    this.host = host;
  }

  /**
   * What a latchkey command over the store runs with. Refuses with
   * `STORE_UNAVAILABLE` where a command could only fail or, worse, read as a
   * store with nothing in it: no key, or a store the key does not open.
   */
  environment(): LatchkeyDirectoryEnvironment {
    const directory = this.host.latchkeyDirectory;
    const encryptionKey = this.host.readEncryptionKey();
    if (encryptionKey === null) {
      throw new OperationRefusal('STORE_UNAVAILABLE', 'The machine holds no key for its credential store.');
    }
    if (describeCredentialStore(directory, encryptionKey) === 'UNREADABLE') {
      throw new OperationRefusal('STORE_UNAVAILABLE', "The machine's key does not open its credential store.");
    }
    return { directory, variables: this.host.latchkeyVariables(directory, encryptionKey) };
  }

  /** Run one command over the store. Rejects with `LatchkeyCommandError` when it exits with an error. */
  run(commandArguments: readonly string[], options: LatchkeyCommandOptions = {}): Promise<CliResult> {
    return runLatchkeyCommand(commandArguments, this.environment(), this.host.logger, options);
  }

  /** The name of every service the directory's latchkey serves: built in, a plugin's, or registered. */
  async listServiceNames(): Promise<readonly string[]> {
    const names = parseJsonOutput(await this.run(['services', 'list']), 'services list');
    return isStringArray(names) ? names : [];
  }

  /** Every stored account of every service latchkey serves, sorted by service and then by account. */
  async listAccounts(): Promise<readonly SnapshotAccount[]> {
    const listed = parseJsonOutput(await this.run(['auth', 'list', '--offline']), 'auth list');
    const accounts: SnapshotAccount[] = [];
    for (const [service, accountMap] of Object.entries(isJsonObject(listed) ? listed : {})) {
      for (const [account, entry] of Object.entries(isJsonObject(accountMap) ? accountMap : {})) {
        const credentialType = isJsonObject(entry) ? textMember(entry, 'credentialType') : null;
        accounts.push({ service, account, credential_type: credentialType ?? '' });
      }
    }
    return accounts.sort(
      (left, right) => compareText(left.service, right.service) || compareText(left.account, right.account)
    );
  }

  /**
   * What latchkey says of one service, or null when it has no answer: a
   * service it does not serve, or output that is not what it prints. With
   * `isOffline` nothing is asked of the network, and each stored account's
   * state is only that it is stored. Without it latchkey asks the service
   * whether each account still works, which does not hold up the process.
   */
  async describeService(
    serviceName: string,
    options: { readonly isOffline: boolean }
  ): Promise<ServiceDescription | null> {
    const commandArguments = ['services', 'info', serviceName, ...(options.isOffline ? ['--offline'] : [])];
    try {
      const payload = parseJsonOutput(await this.run(commandArguments), 'services info');
      return isJsonObject(payload) ? describeServiceFrom(payload) : null;
    } catch (error) {
      if (error instanceof LatchkeyCommandError) {
        this.host.logger.info(`Latchkey has no description of the service ${serviceName}: ${describeError(error)}`);
        return null;
      }
      throw error;
    }
  }
}
