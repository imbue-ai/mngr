import { existsSync } from 'node:fs';
import { join } from 'node:path';

import { describeError, DocumentError } from '../errors.js';
import {
  compareHeldSecret,
  CREDENTIAL_STORE_FILENAME,
  ensureOwnerOnlyDirectory,
  isValidListenHost,
  MACHINE_ENCRYPTION_KEY_FILENAME,
  MACHINE_GATEWAY_PASSWORD_FILENAME,
  readPolicyFingerprint,
  readSecret,
  removeFileIfPresent,
  secretTextOf,
  writeFileAtomically,
  writeGatewayListenHost,
} from '../machine/files.js';
import type { AgentListenerStatus } from '../status.js';
import type { DocumentContext } from './context.js';
import {
  formatAnswer,
  requireKnownEntries,
  requireTextEntry,
  type Document,
  type HandlerResult,
} from './document.js';

const KNOWN_ENTRIES: ReadonlySet<string> = new Set([
  'expected_policy_fingerprint',
  'abandon_credential_store',
  'encryption_key',
  'listen_password',
  'config_json',
  'credential_bundle',
  'credential_data_format_version',
  'credential_service',
  'credential_account',
  'clear_service',
  'clear_account',
  'desktop_egress_rules_json',
  'permissions_json',
  'permissions_format_version',
  'gateway_listen_host',
  'restart_gateway',
  'tunnel_host_id',
  'tunnel_ssh_user',
  'tunnel_ssh_port',
]);

const TUNNEL_ENTRIES: readonly string[] = ['tunnel_host_id', 'tunnel_ssh_user', 'tunnel_ssh_port'];

// What a desktop from before the owner's operations sends a machine whole: a
// policy and its rules of where requests leave from, a credential and the
// clearing of one, and a config. A machine changes each of these itself, when
// a client asks for an operation.
const ENTRIES_OPERATIONS_OWN: readonly string[] = [
  'config_json',
  'credential_bundle',
  'credential_data_format_version',
  'credential_service',
  'credential_account',
  'clear_service',
  'clear_account',
  'desktop_egress_rules_json',
  'permissions_json',
  'permissions_format_version',
];

const OPERATIONS_OWN_MESSAGE =
  "this machine's state is changed through its operations, and no longer by sending it whole; " +
  'update Imbue Studio on the computer that sent this';

const STORE_NOT_ABANDONED_MESSAGE =
  'the machine holds the key its credential store is written under, so the store is not abandoned';
const ABANDONED_STORE_NEEDS_KEY_MESSAGE =
  'a credential store is abandoned only with the key the machine is to run under from then on';

// Why an adopted secret is refused: the same sentences the gateway's package
// answers with, which a desktop shows as they are.
const DIFFERENT_MACHINE_KEY_MESSAGE =
  'the machine keeps its credentials under a different key than this computer recorded ' +
  '(re-keyed from another computer?); the next provisioning pass adopts it';
const DIFFERENT_MACHINE_PASSWORD_MESSAGE =
  "the machine's gateway holds its callers to a different listen password than this computer recorded " +
  '(changed from another computer?); the next provisioning pass adopts it';

/**
 * The machine's own secrets are adopted, never replaced: one already there
 * that differs from what arrived means another of the user's computers
 * changed it since this one last looked. Replacing it would break the gateway
 * running under it, and for the password lock out every agent created with
 * it.
 */
function adoptSecret(path: string, arrived: Buffer, refusal: string): void {
  if (compareHeldSecret(path, arrived) === 'DIFFERENT') {
    throw new DocumentError(refusal);
  }
  writeFileAtomically(path, arrived);
}

/**
 * Whether a machine stands as the removal of its store under `arrivedKey`
 * leaves one: it runs under that key and holds no store. A remote command
 * may arrive twice, and the second one finds the machine so.
 */
function isStoreAbandonedAlready(directory: string, heldKey: string, arrivedKey: Buffer | undefined): boolean {
  return (
    arrivedKey !== undefined &&
    heldKey === secretTextOf(arrivedKey) &&
    !existsSync(join(directory, CREDENTIAL_STORE_FILENAME))
  );
}

/**
 * Apply the entries a machine still takes from a desktop: its gateway's
 * password and its key, each adopted and never replaced, the address its
 * agent listener binds, and a rebuild of its gateway. It answers the
 * fingerprint of the policy the machine holds.
 *
 * A machine that lost its key can keep no credential, and no operation hands
 * it a key, so a desktop that cannot open the machine's store either sends
 * a new key with the removal of that store. That removal is refused for a
 * machine that still holds its key, unless the document reached it before.
 *
 * A document that carries anything the owner's operations own is refused
 * whole, with nothing of it applied.
 *
 * The entries are applied in the document's turn, and the gateway is looked
 * at once the turn is over: a gateway that is rebuilt waits for the agents'
 * requests it is serving, and a request that files or withdraws is waiting
 * for a turn.
 */
export function applyState(document: Document, context: DocumentContext): HandlerResult {
  requireKnownEntries(document, KNOWN_ENTRIES, 'apply-state');
  if (TUNNEL_ENTRIES.some((entry) => document.has(entry))) {
    throw new DocumentError("this machine's doorway wires no reverse tunnel into a container");
  }
  const directory = context.configuration.latchkeyDirectory;
  ensureOwnerOnlyDirectory(directory);

  // A desktop that made its document from another policy than this machine
  // holds reads the machine again before it is told anything else.
  const expectedPolicyFingerprint = document.get('expected_policy_fingerprint');
  if (
    expectedPolicyFingerprint !== undefined &&
    expectedPolicyFingerprint.toString('utf-8') !== readPolicyFingerprint(directory)
  ) {
    return { isPolicyChanged: true };
  }
  if (ENTRIES_OPERATIONS_OWN.some((entry) => document.has(entry))) {
    throw new DocumentError(OPERATIONS_OWN_MESSAGE);
  }
  if (document.has('abandon_credential_store')) {
    const heldKey = readSecret(join(directory, MACHINE_ENCRYPTION_KEY_FILENAME));
    if (heldKey !== null && !isStoreAbandonedAlready(directory, heldKey, document.get('encryption_key'))) {
      throw new DocumentError(STORE_NOT_ABANDONED_MESSAGE);
    }
    if (!document.has('encryption_key')) {
      throw new DocumentError(ABANDONED_STORE_NEEDS_KEY_MESSAGE);
    }
  }

  let isListenHostChanged: boolean;
  try {
    isListenHostChanged = applyEntries(document, context);
  } catch (error) {
    return { afterTurn: () => refreshAfterFailedEntries(context, error) };
  }
  const isRebuildAsked = document.has('restart_gateway');
  return { afterTurn: () => refreshAfterEntries(context, { isRebuildAsked, isListenHostChanged }) };
}

/**
 * Have the gateway serve from what a document that failed midway applied:
 * the entries before the one that failed may be what the gateway was
 * waiting for. The document fails with what its entry failed with.
 */
async function refreshAfterFailedEntries(context: DocumentContext, error: unknown): Promise<never> {
  await context.gateway.refresh({ isRebuildForced: false }).catch((refreshError: unknown) => {
    context.logger.error(
      `The gateway could not be checked after a document that failed: ${describeError(refreshError)}`
    );
  });
  throw error;
}

/** Have the gateway serve from what a document applied, and answer the fingerprint of the machine's policy. */
async function refreshAfterEntries(
  context: DocumentContext,
  applied: { readonly isRebuildAsked: boolean; readonly isListenHostChanged: boolean }
): Promise<readonly string[]> {
  const policyFingerprintAnswer = (): readonly string[] => [
    formatAnswer('POLICY_FINGERPRINT', readPolicyFingerprint(context.configuration.latchkeyDirectory)),
  ];
  let agentListener: AgentListenerStatus;
  try {
    agentListener = await context.gateway.refresh({
      isRebuildForced: applied.isRebuildAsked || applied.isListenHostChanged,
    });
  } catch (error) {
    // Every entry is applied, so only a document that asked for the rebuild
    // fails here. For any other, what is wrong with the gateway is in the
    // machine's log and its status.
    context.logger.error(`The gateway could not be checked after a document was applied: ${describeError(error)}`);
    if (applied.isRebuildAsked) {
      throw new DocumentError(`the gateway could not be rebuilt: ${describeError(error)}`);
    }
    return policyFingerprintAnswer();
  }
  if (applied.isRebuildAsked && agentListener.state !== 'SERVING') {
    throw new DocumentError(`the gateway is not serving agents after being rebuilt: ${agentListener.reason}`);
  }
  return policyFingerprintAnswer();
}

/** Apply the entries of a document to the machine's files, and answer whether its listen address changed. */
function applyEntries(document: Document, context: DocumentContext): boolean {
  const directory = context.configuration.latchkeyDirectory;

  // The machine's own secrets first: a machine running under a key other than
  // the one this document carries refuses the whole document here.
  const encryptionKey = document.get('encryption_key');
  if (encryptionKey !== undefined) {
    adoptSecret(join(directory, MACHINE_ENCRYPTION_KEY_FILENAME), encryptionKey, DIFFERENT_MACHINE_KEY_MESSAGE);
  }
  const listenPassword = document.get('listen_password');
  if (listenPassword !== undefined) {
    adoptSecret(
      join(directory, MACHINE_GATEWAY_PASSWORD_FILENAME),
      listenPassword,
      DIFFERENT_MACHINE_PASSWORD_MESSAGE
    );
  }

  if (document.has('abandon_credential_store')) {
    removeFileIfPresent(join(directory, CREDENTIAL_STORE_FILENAME));
  }

  let isListenHostChanged = false;
  if (document.has('gateway_listen_host')) {
    const listenHost = requireTextEntry(document, 'gateway_listen_host');
    if (!isValidListenHost(listenHost)) {
      throw new DocumentError(`refusing a gateway listen address with unexpected characters: ${listenHost}`);
    }
    isListenHostChanged = writeGatewayListenHost(directory, listenHost);
  }
  return isListenHostChanged;
}
