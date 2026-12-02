import { isAbsolute } from 'node:path';

import { ConfigurationError } from './errors.js';

export const ROLES = ['desktop', 'machine'] as const;
export type Role = (typeof ROLES)[number];

const DEFAULT_MAX_BODY_SIZE_BYTES = 536_870_912;
const LATCHKEY_VARIABLE_PREFIX = 'LATCHKEY_';

interface SharedConfiguration {
  /** The latchkey directory, absolute. */
  readonly latchkeyDirectory: string;
  /**
   * Every `LATCHKEY_*` variable the doorway was started with. Latchkey is
   * configured by them, as its own program is, and is handed these and not
   * the process's own.
   */
  readonly latchkeyVariables: Readonly<Record<string, string>>;
  /** The largest request body the gateway reads. */
  readonly maxBodySizeBytes: number;
}

export interface DesktopConfiguration extends SharedConfiguration {
  readonly role: 'desktop';
  readonly encryptionKey: string;
  readonly listenHost: string;
  readonly agentListenPort: number;
  /** The socket of the owner side, which the caller put where only the user can reach it. */
  readonly ownerSocketPath: string;
  /** The directory that holds one directory for each host's policy, named by the host's id. */
  readonly hostsDirectory: string;
  /** The process whose end is the doorway's end, or null to watch none. */
  readonly parentProcessId: number | null;
  /** This computer's device id, which a grant for one of its features names, or null when it was started without one. */
  readonly localDeviceId: string | null;
  /** The signed listener, or null for a doorway that was started without one. */
  readonly signedListener: DesktopSignedListenerConfiguration | null;
}

/** The signed listener of the user's computer, which binds the host its agent listener binds. */
export interface DesktopSignedListenerConfiguration {
  readonly port: number;
  /** The file of the key answers are signed with, which the doorway creates when it is not there. */
  readonly answerKeyPath: string;
}

export interface MachineConfiguration extends SharedConfiguration {
  readonly role: 'machine';
  /** The directory for what must not outlive a boot: the scratch space of a document. */
  readonly runtimeDirectory: string;
  /** The directory of the connected desktops' records, which the forwarding extension and the curl router read. */
  readonly devicesDirectory: string;
  /** Whether both directories above are refused unless they are on a RAM-backed filesystem. */
  readonly isRamBackedRuntimeDirectoryRequired: boolean;
  readonly ownerSocketPath: string;
  readonly agentListenPort: number;
  readonly generationFilePath: string;
  /** The version of the package this doorway was installed from. */
  readonly packageVersion: string;
  /** The port of the signed listener, which binds the address the agent listener binds. */
  readonly signedListenPort: number;
  /** The `authorized_keys` file of the keys that may sign a request. */
  readonly authorizedKeysPath: string;
  /** The file of the key answers are signed with, which the doorway creates when it is not there. */
  readonly answerKeyPath: string;
  /** The directory the updater keeps what its last run came to in, which the doorway reads. */
  readonly updateStateDirectory: string;
  /** The directory the doorway writes what a run is to do into, for the updater's unit. */
  readonly updateRequestDirectory: string;
  /** The file of the health line, which tells the updater that this doorway came up. */
  readonly healthFilePath: string;
  /** The `systemctl` the updater's unit is started with. */
  readonly systemctlPath: string;
}

type Environment = Readonly<Record<string, string | undefined>>;

function requireVariable(environment: Environment, name: string): string {
  const value = environment[name];
  if (value === undefined || value === '') {
    throw new ConfigurationError(`The environment variable ${name} is required and is not set.`);
  }
  return value;
}

function optionalVariable(environment: Environment, name: string): string | null {
  const value = environment[name];
  return value === undefined || value === '' ? null : value;
}

function requireAbsolutePath(environment: Environment, name: string): string {
  const value = requireVariable(environment, name);
  if (!isAbsolute(value)) {
    throw new ConfigurationError(`The environment variable ${name} must hold an absolute path, not ${value}.`);
  }
  return value;
}

function parseWholeNumber(name: string, value: string): number {
  if (!/^[0-9]+$/.test(value)) {
    throw new ConfigurationError(`The environment variable ${name} must hold a whole number, not ${value}.`);
  }
  return Number(value);
}

function requirePort(environment: Environment, name: string): number {
  const port = parseWholeNumber(name, requireVariable(environment, name));
  if (port > 65_535) {
    throw new ConfigurationError(`The environment variable ${name} must hold a port, not ${String(port)}.`);
  }
  return port;
}

function readLatchkeyVariables(environment: Environment): Record<string, string> {
  const variables: Record<string, string> = {};
  for (const [name, value] of Object.entries(environment)) {
    if (name.startsWith(LATCHKEY_VARIABLE_PREFIX) && value !== undefined) {
      variables[name] = value;
    }
  }
  return variables;
}

function readSharedConfiguration(environment: Environment): SharedConfiguration {
  const maxBodySize = optionalVariable(environment, 'DOORWAY_MAX_BODY_SIZE_BYTES');
  return {
    latchkeyDirectory: requireAbsolutePath(environment, 'LATCHKEY_DIRECTORY'),
    latchkeyVariables: readLatchkeyVariables(environment),
    maxBodySizeBytes:
      maxBodySize === null
        ? DEFAULT_MAX_BODY_SIZE_BYTES
        : parseWholeNumber('DOORWAY_MAX_BODY_SIZE_BYTES', maxBodySize),
  };
}

/** The two variables of a computer's signed listener, which come together or not at all. */
function readDesktopSignedListener(environment: Environment): DesktopSignedListenerConfiguration | null {
  const port = optionalVariable(environment, 'DOORWAY_SIGNED_LISTEN_PORT');
  const answerKeyPath = optionalVariable(environment, 'DOORWAY_ANSWER_KEY_PATH');
  if (port === null && answerKeyPath === null) {
    return null;
  }
  if (port === null || answerKeyPath === null) {
    throw new ConfigurationError(
      'The environment variables DOORWAY_SIGNED_LISTEN_PORT and DOORWAY_ANSWER_KEY_PATH are set together or not at all.'
    );
  }
  return {
    port: requirePort(environment, 'DOORWAY_SIGNED_LISTEN_PORT'),
    answerKeyPath: requireAbsolutePath(environment, 'DOORWAY_ANSWER_KEY_PATH'),
  };
}

export function readDesktopConfiguration(environment: Environment): DesktopConfiguration {
  const parentProcessId = optionalVariable(environment, 'DOORWAY_PARENT_PID');
  const shared = readSharedConfiguration(environment);
  // The file a request that names no permissions file is held to. Latchkey
  // reads it from the variable, and without one it allows everything.
  requireAbsolutePath(environment, 'LATCHKEY_PERMISSIONS_CONFIG');
  // The password every caller of the agent listener presents. Latchkey reads
  // it from the variable too, and without one its gateway asks for none.
  requireVariable(environment, 'LATCHKEY_GATEWAY_LISTEN_PASSWORD');
  return {
    ...shared,
    role: 'desktop',
    encryptionKey: requireVariable(environment, 'LATCHKEY_ENCRYPTION_KEY'),
    listenHost: requireVariable(environment, 'LATCHKEY_GATEWAY_LISTEN_HOST'),
    agentListenPort: requirePort(environment, 'LATCHKEY_GATEWAY_LISTEN_PORT'),
    ownerSocketPath: requireAbsolutePath(environment, 'DOORWAY_OWNER_SOCKET_PATH'),
    hostsDirectory: requireAbsolutePath(environment, 'DOORWAY_HOSTS_DIRECTORY'),
    parentProcessId: parentProcessId === null ? null : parseWholeNumber('DOORWAY_PARENT_PID', parentProcessId),
    localDeviceId: optionalVariable(environment, 'LATCHKEY_EXTENSION_LOCAL_DEVICE_ID'),
    signedListener: readDesktopSignedListener(environment),
  };
}

export function readMachineConfiguration(environment: Environment): MachineConfiguration {
  return {
    ...readSharedConfiguration(environment),
    role: 'machine',
    runtimeDirectory: requireAbsolutePath(environment, 'DOORWAY_RUNTIME_DIRECTORY'),
    devicesDirectory: requireAbsolutePath(environment, 'LATCHKEY_EXTENSION_DEVICES_DIR'),
    isRamBackedRuntimeDirectoryRequired: true,
    ownerSocketPath: requireAbsolutePath(environment, 'DOORWAY_OWNER_SOCKET_PATH'),
    agentListenPort: requirePort(environment, 'DOORWAY_AGENT_LISTEN_PORT'),
    generationFilePath: requireAbsolutePath(environment, 'DOORWAY_GENERATION_FILE'),
    packageVersion: requireVariable(environment, 'DOORWAY_PACKAGE_VERSION'),
    signedListenPort: requirePort(environment, 'DOORWAY_SIGNED_LISTEN_PORT'),
    authorizedKeysPath: requireAbsolutePath(environment, 'DOORWAY_AUTHORIZED_KEYS_PATH'),
    answerKeyPath: requireAbsolutePath(environment, 'DOORWAY_ANSWER_KEY_PATH'),
    updateStateDirectory: requireAbsolutePath(environment, 'DOORWAY_UPDATE_STATE_DIRECTORY'),
    updateRequestDirectory: requireAbsolutePath(environment, 'DOORWAY_UPDATE_REQUEST_DIRECTORY'),
    healthFilePath: requireAbsolutePath(environment, 'DOORWAY_HEALTH_FILE'),
    systemctlPath: requireAbsolutePath(environment, 'DOORWAY_SYSTEMCTL_PATH'),
  };
}

export function parseRole(argument: string | undefined): Role {
  const role = ROLES.find((candidate) => candidate === argument);
  if (role === undefined) {
    throw new ConfigurationError(
      `The doorway takes one argument, its role: one of ${ROLES.join(', ')}. Got ${argument ?? 'none'}.`
    );
  }
  return role;
}
