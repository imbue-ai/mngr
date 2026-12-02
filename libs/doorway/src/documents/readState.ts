import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';

import { DocumentError } from '../errors.js';
import {
  CONFIG_FILENAME,
  CONTAINER_TUNNEL_KEY_FILENAME,
  CREDENTIAL_STORE_FILENAME,
  DATA_FORMAT_VERSION_FILENAME,
  DESKTOP_EGRESS_RULES_FILENAME,
  MACHINE_ENCRYPTION_KEY_FILENAME,
  MACHINE_GATEWAY_PASSWORD_FILENAME,
  PERMISSIONS_FILENAME,
  PERMISSIONS_FORMAT_VERSION_FILENAME,
  readPolicyFingerprint,
  readSecret,
} from '../machine/files.js';
import { machinePolicyLocation } from '../operations/policyLocation.js';
import { FORWARDED_ROUTES_PERMISSION } from '../policy/baseline.js';
import { readPolicyFormatStamp } from '../policy/policyFile.js';
import type { DocumentContext } from './context.js';
import { formatAnswer, formatFlagAnswer, requireKnownEntries, type Document } from './document.js';

const KNOWN_ENTRIES: ReadonlySet<string> = new Set(['include_credential_store', 'container_host_id']);

// Each file the machine answers with as it holds it, when it holds it.
const FILE_ANSWERS: readonly (readonly [string, string])[] = [
  ['CONFIG_JSON', CONFIG_FILENAME],
  ['PERMISSIONS_JSON', PERMISSIONS_FILENAME],
  ['DESKTOP_EGRESS_RULES_JSON', DESKTOP_EGRESS_RULES_FILENAME],
  ['PERMISSIONS_FORMAT_VERSION', PERMISSIONS_FORMAT_VERSION_FILENAME],
];

// The first format of a policy that is the machine's own. From it on, a policy lets every agent call the
// routes the machine forwards to a computer, because each computer decides those by a policy of its own.
const FIRST_FORMAT_OF_A_MACHINES_OWN_POLICY = 2;

/**
 * Whether the machine's policy is its own, and so answered to no desktop. A
 * desktop that reads a machine's policy in this document takes it for the one
 * its own gateway holds the machine's agents to, and a policy that is the
 * machine's own would allow them every route of the Studio API there. A
 * policy that holds that permission is withheld whatever its stamp says, so
 * one whose stamp was not written when it was split is withheld too. A stamp
 * that cannot be read fails the document.
 */
function isPolicyTheMachinesOwn(latchkeyDirectory: string): boolean {
  const stamp = readPolicyFormatStamp(machinePolicyLocation(latchkeyDirectory));
  if (stamp !== null && stamp >= FIRST_FORMAT_OF_A_MACHINES_OWN_POLICY) {
    return true;
  }
  const policyPath = join(latchkeyDirectory, PERMISSIONS_FILENAME);
  return existsSync(policyPath) && readFileSync(policyPath, 'utf-8').includes(FORWARDED_ROUTES_PERMISSION);
}

/**
 * Everything the machine holds that a desktop reads, in one answer, except a
 * policy that is the machine's own: its stamp and its fingerprint are
 * answered, and the policy is not. Nothing here decrypts the store: the
 * desktop that asks re-encrypts it on its own side.
 */
export function readState(document: Document, context: DocumentContext): readonly string[] {
  requireKnownEntries(document, KNOWN_ENTRIES, 'read-state');
  if (document.has('container_host_id')) {
    // The container's extra hosts decide whether it needs the reverse tunnel,
    // which a machine that runs the doorway never has.
    throw new DocumentError("this machine's doorway does not look a container up: it wires no reverse tunnel");
  }
  const directory = context.configuration.latchkeyDirectory;
  const lines: string[] = [
    formatAnswer('PACKAGE_VERSION', context.configuration.packageVersion),
    formatAnswer('HOME', dirname(directory)),
    // What tells a desktop to change this machine through an operation and not by a push of its own.
    formatAnswer('OPERATIONS', JSON.stringify(context.operationNames)),
  ];
  const encryptionKey = readSecret(join(directory, MACHINE_ENCRYPTION_KEY_FILENAME));
  if (encryptionKey !== null) {
    lines.push(formatAnswer('ENCRYPTION_KEY', encryptionKey));
  }
  const listenPassword = readSecret(join(directory, MACHINE_GATEWAY_PASSWORD_FILENAME));
  if (listenPassword !== null) {
    lines.push(formatAnswer('LISTEN_PASSWORD', listenPassword));
  }
  const credentialStorePath = join(directory, CREDENTIAL_STORE_FILENAME);
  lines.push(formatFlagAnswer('HAS_CREDENTIAL_STORE', existsSync(credentialStorePath)));
  lines.push(formatFlagAnswer('HAS_CONTAINER_TUNNEL_KEY', existsSync(join(directory, CONTAINER_TUNNEL_KEY_FILENAME))));
  const isPolicyWithheld = isPolicyTheMachinesOwn(directory);
  for (const [answerName, filename] of FILE_ANSWERS) {
    if (isPolicyWithheld && filename === PERMISSIONS_FILENAME) {
      continue;
    }
    const path = join(directory, filename);
    if (existsSync(path)) {
      lines.push(formatAnswer(answerName, readFileSync(path)));
    }
  }
  lines.push(formatAnswer('POLICY_FINGERPRINT', readPolicyFingerprint(directory)));
  if (document.has('include_credential_store') && existsSync(credentialStorePath)) {
    lines.push(formatAnswer('CREDENTIALS', readFileSync(credentialStorePath)));
    lines.push(formatAnswer('DATA_FORMAT_VERSION', readFileSync(join(directory, DATA_FORMAT_VERSION_FILENAME))));
  }
  return lines;
}
