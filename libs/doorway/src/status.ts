import { existsSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';

import { EncryptedStorage, EncryptedStorageError } from 'latchkey';

import type { Role } from './configuration.js';
import { listPlugins, type GatewayFailureReason, type PluginReport } from './gateway.js';
import { CREDENTIAL_STORE_FILENAME } from './machine/files.js';
import type { SignedListenerStatus } from './signed/types.js';

/** Why a doorway is not serving agents. */
export type AgentListenerReason =
  | GatewayFailureReason
  | 'KEY_MISSING'
  | 'PASSWORD_MISSING'
  | 'LISTEN_ADDRESS_MISSING'
  | 'LISTEN_FAILED';

export type AgentListenerStatus =
  | { readonly state: 'SERVING'; readonly reason: null }
  | { readonly state: 'NOT_SERVING'; readonly reason: AgentListenerReason };

export type CredentialStoreState = 'READABLE' | 'UNREADABLE' | 'ABSENT' | 'KEY_MISSING';

/** The answer of the status operation. A client ignores a field it does not know. */
export interface DoorwayStatus {
  readonly doorway_version: string;
  /**
   * The version of the package a machine's doorway was started from, which
   * `update` answers as installed, or null on a computer, whose doorway the
   * app ships.
   */
  readonly package_version: string | null;
  readonly latchkey_version: string;
  /** The generation the machine's file holds, or null on a computer, which has no such file. */
  readonly generation: number | null;
  readonly role: Role;
  /** The owner operations this doorway serves. */
  readonly operations: readonly string[];
  readonly catalog_version: string | null;
  readonly agent_listener: AgentListenerStatus;
  readonly signed_listener: SignedListenerStatus;
  readonly credential_store: CredentialStoreState;
  readonly plugins: readonly PluginReport[];
}

export interface StatusInputs {
  readonly role: Role;
  readonly latchkeyDirectory: string;
  /** The version of the package the doorway was started from, or null for one that no package installed. */
  readonly packageVersion: string | null;
  readonly generation: number | null;
  readonly agentListener: AgentListenerStatus;
  readonly signedListener: SignedListenerStatus;
  /** The key of the directory's store, or null when the doorway holds none. */
  readonly encryptionKey: string | null;
  /** The names of the owner operations the doorway serves. */
  readonly operations: readonly string[];
  /** The version of the catalog the doorway last built, or null when it holds none that is current. */
  readonly catalogVersion: string | null;
}

function readPackageVersion(packageJsonText: string): string {
  const parsed: unknown = JSON.parse(packageJsonText);
  if (typeof parsed === 'object' && parsed !== null && 'version' in parsed && typeof parsed.version === 'string') {
    return parsed.version;
  }
  return 'unknown';
}

/** The version of this package, read from the `package.json` that sits one directory above its modules. */
export function readDoorwayVersion(): string {
  return readPackageVersion(readFileSync(new URL('../package.json', import.meta.url), 'utf-8'));
}

/** The version of the latchkey this process imports. */
export function readLatchkeyVersion(): string {
  const require = createRequire(import.meta.url);
  return readPackageVersion(readFileSync(require.resolve('latchkey/package.json'), 'utf-8'));
}

/** Whether a directory's credential store is there, and whether the key given opens it. */
export function describeCredentialStore(latchkeyDirectory: string, encryptionKey: string | null): CredentialStoreState {
  const storePath = join(latchkeyDirectory, CREDENTIAL_STORE_FILENAME);
  if (!existsSync(storePath)) {
    return 'ABSENT';
  }
  if (encryptionKey === null) {
    return 'KEY_MISSING';
  }
  try {
    // Decrypts the store and reads no credential in it: one of a plugin that
    // is not loaded cannot be parsed, and says nothing about the key.
    new EncryptedStorage(encryptionKey).readFile(storePath);
  } catch (error) {
    if (error instanceof EncryptedStorageError) {
      return 'UNREADABLE';
    }
    throw error;
  }
  return 'READABLE';
}

/**
 * The plugins of the directory, or none when they cannot be listed. That
 * failure is the gateway's too, which logged it when it could not be built
 * and is the agent listener's reason here, so it is not reported again on
 * every read of the status.
 */
function describePlugins(latchkeyDirectory: string): readonly PluginReport[] {
  try {
    return listPlugins(latchkeyDirectory);
  } catch {
    return [];
  }
}

export function buildStatus(inputs: StatusInputs): DoorwayStatus {
  return {
    doorway_version: readDoorwayVersion(),
    package_version: inputs.packageVersion,
    latchkey_version: readLatchkeyVersion(),
    generation: inputs.generation,
    role: inputs.role,
    operations: inputs.operations,
    catalog_version: inputs.catalogVersion,
    agent_listener: inputs.agentListener,
    signed_listener: inputs.signedListener,
    credential_store: describeCredentialStore(inputs.latchkeyDirectory, inputs.encryptionKey),
    plugins: describePlugins(inputs.latchkeyDirectory),
  };
}
