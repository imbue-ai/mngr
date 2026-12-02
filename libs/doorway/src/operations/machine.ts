import { join } from 'node:path';

import type { MachineGatewayControl } from '../documents/context.js';
import {
  compareHeldSecret,
  isSafeName,
  MACHINE_GATEWAY_PASSWORD_FILENAME,
  writeFileAtomically,
} from '../machine/files.js';
import { memberOf } from '../policy/json.js';
import { parsePublicKeyLine } from '../signed/sshKeys.js';
import {
  GATEWAY_PASSWORD_MAX_LENGTH,
  GATEWAY_PASSWORD_MIN_LENGTH,
  type MachineGatewayPasswordAnswer,
  type MachineWebAccessAnswer,
  type SignedListenerStatus,
} from '../signed/types.js';
import { webAccessStatePathOf, writeWebAccessState } from '../signed/webAccess.js';
import { requireBoolean, requireKnownMembers, requireNonEmptyText, requireText, requireTextList } from './body.js';
import { OperationRefusal } from './refusal.js';
import type { Operation, OperationCall } from './route.js';
import type { OperationRuntime } from './runtime.js';
import { DOORWAY_HOST_HEADER } from './types.js';

/**
 * The operations of the machine group: what whoever sets a workspace up
 * tells its doorway, and no client of the workspace's owner does. They are
 * served on the owner socket alone, and the signed listener carries neither.
 */

const WEB_ACCESS_MEMBERS = ['is_open', 'host_id', 'owner_public_keys'];
// The standard alphabet of base64 and the one for addresses, with the padding of either.
const GATEWAY_PASSWORD_PATTERN = new RegExp(
  `^[A-Za-z0-9+/=_-]{${String(GATEWAY_PASSWORD_MIN_LENGTH)},${String(GATEWAY_PASSWORD_MAX_LENGTH)}}$`
);

/** What an operation of the machine group asks of its role's signed listener. */
export interface SignedListenerControl {
  /** Read what the role keeps again, and bind or unbind the listener by it. */
  refresh(): Promise<void>;
  status(): SignedListenerStatus;
}

async function answerWebAccess(signedListener: SignedListenerControl): Promise<MachineWebAccessAnswer> {
  await signedListener.refresh();
  return { signed_listener: signedListener.status() };
}

/**
 * Open or close the signed listener of a machine for its workspace, whose
 * host the body names. The state is written in a turn, and the listener is
 * bound or unbound once the turn is over.
 */
async function setMachineWebAccess(
  runtime: OperationRuntime,
  signedListener: SignedListenerControl,
  call: OperationCall
): Promise<MachineWebAccessAnswer> {
  requireKnownMembers(call.body, WEB_ACCESS_MEMBERS);
  if (memberOf(call.body, 'owner_public_keys') !== undefined) {
    throw new OperationRefusal(
      'BAD_REQUEST',
      "The body's owner_public_keys is for the doorway of a computer: " +
        'the keys that may sign for a machine are its authorized keys.'
    );
  }
  const isOpen = requireBoolean(call.body, 'is_open');
  const hostId = requireNonEmptyText(call.body, 'host_id');
  if (!isSafeName(hostId)) {
    throw new OperationRefusal('BAD_REQUEST', "The body's host_id has characters a host's id does not have.");
  }
  await runtime.writes.run(() => {
    writeWebAccessState(webAccessStatePathOf(call.policy), { is_open: isOpen, host_id: hostId });
    return Promise.resolve();
  });
  return answerWebAccess(signedListener);
}

function readOwnerPublicKeys(call: OperationCall): readonly string[] {
  if (memberOf(call.body, 'owner_public_keys') === undefined) {
    return [];
  }
  const keys = requireTextList(call.body, 'owner_public_keys');
  // A key is one line: a line break in one would hold a second line, which is never read.
  if (keys.some((key) => /[\r\n]/.test(key) || parsePublicKeyLine(key) === null)) {
    throw new OperationRefusal(
      'BAD_REQUEST',
      "Each of the body's owner_public_keys must be one ssh-ed25519 public key line, with nothing before the key type."
    );
  }
  return keys;
}

/**
 * Give or take the web access of one local workspace's host, which the
 * request names as every request to the doorway of the user's computer
 * does, and keep the keys that may sign for it.
 */
async function setHostWebAccess(
  runtime: OperationRuntime,
  signedListener: SignedListenerControl,
  call: OperationCall
): Promise<MachineWebAccessAnswer> {
  requireKnownMembers(call.body, WEB_ACCESS_MEMBERS);
  if (memberOf(call.body, 'host_id') !== undefined) {
    throw new OperationRefusal(
      'BAD_REQUEST',
      `The body's host_id is for a machine's doorway: the ${DOORWAY_HOST_HEADER} header names the host here.`
    );
  }
  const isOpen = requireBoolean(call.body, 'is_open');
  const ownerPublicKeys = readOwnerPublicKeys(call);
  if (isOpen && ownerPublicKeys.length === 0) {
    throw new OperationRefusal(
      'BAD_REQUEST',
      "The body's owner_public_keys must hold at least one key for a workspace that has web access."
    );
  }
  await runtime.writes.run(() => {
    writeWebAccessState(webAccessStatePathOf(call.policy), { is_open: isOpen, owner_public_keys: ownerPublicKeys });
    return Promise.resolve();
  });
  return answerWebAccess(signedListener);
}

/**
 * Give a machine that holds none its gateway's password, as the document
 * that hands one over does: adopted, and never replaced. The gateway is
 * looked at once the turn is over, since one that is rebuilt waits for the
 * agents' requests it is serving, and one of those may be waiting for a turn.
 */
async function setGatewayPassword(
  runtime: OperationRuntime,
  gateway: MachineGatewayControl,
  call: OperationCall
): Promise<MachineGatewayPasswordAnswer> {
  requireKnownMembers(call.body, ['password']);
  const password = requireText(call.body, 'password');
  if (!GATEWAY_PASSWORD_PATTERN.test(password)) {
    throw new OperationRefusal(
      'BAD_REQUEST',
      `The body's password must be ${String(GATEWAY_PASSWORD_MIN_LENGTH)} to ${String(GATEWAY_PASSWORD_MAX_LENGTH)} ` +
        'characters of the base64 alphabet.'
    );
  }
  const passwordPath = join(runtime.host.latchkeyDirectory, MACHINE_GATEWAY_PASSWORD_FILENAME);
  await runtime.writes.run(() => {
    const held = compareHeldSecret(passwordPath, Buffer.from(password, 'utf-8'));
    if (held === 'DIFFERENT') {
      throw new OperationRefusal(
        'PASSWORD_ALREADY_SET',
        "The machine's gateway holds its callers to another password, which is not replaced."
      );
    }
    if (held === 'ABSENT') {
      writeFileAtomically(passwordPath, `${password}\n`);
    }
    return Promise.resolve();
  });
  return { agent_listener: await gateway.refresh({ isRebuildForced: false }) };
}

/** The machine group as a workspace's machine serves it. */
export function machineGroupOperations(
  runtime: OperationRuntime,
  signedListener: SignedListenerControl,
  gateway: MachineGatewayControl
): readonly Operation[] {
  return [
    {
      name: 'machine.web-access',
      method: 'POST',
      turn: 'OWN',
      handle: (call) => setMachineWebAccess(runtime, signedListener, call),
    },
    {
      name: 'machine.gateway-password',
      method: 'POST',
      turn: 'OWN',
      handle: (call) => setGatewayPassword(runtime, gateway, call),
    },
  ];
}

/**
 * The machine group as the user's computer serves it. Its gateway's password
 * is the one its backend started it with, so nothing hands it one.
 */
export function hostGroupOperations(
  runtime: OperationRuntime,
  signedListener: SignedListenerControl
): readonly Operation[] {
  return [
    {
      name: 'machine.web-access',
      method: 'POST',
      turn: 'OWN',
      handle: (call) => setHostWebAccess(runtime, signedListener, call),
    },
  ];
}
