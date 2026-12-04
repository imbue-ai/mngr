import { createHash } from 'node:crypto';
import {
  chmodSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statfsSync,
  writeFileSync,
} from 'node:fs';
import { join } from 'node:path';

import { MachineFileError } from '../errors.js';

/**
 * The files a machine keeps in its latchkey directory, with the names and the
 * forms the gateway's package gives them, so that a machine moved between the
 * two finds what it left.
 */
export const CREDENTIAL_STORE_FILENAME = 'credentials.json.enc';
export const DATA_FORMAT_VERSION_FILENAME = 'data-format-version';
export const CONFIG_FILENAME = 'config.json';
export const PERMISSIONS_FILENAME = 'permissions.json';
export const PERMISSIONS_FORMAT_VERSION_FILENAME = 'permissions-format-version';
export const DESKTOP_EGRESS_RULES_FILENAME = 'proxyRules.json';
export const LIMITED_GRANTS_FILENAME = 'limited_grants.json';
export const MACHINE_ENCRYPTION_KEY_FILENAME = 'machine_encryption_key';
export const MACHINE_GATEWAY_PASSWORD_FILENAME = 'machine_gateway_password';
export const GATEWAY_CONF_FILENAME = 'gateway.conf';
export const PLUGINS_DIRECTORY_NAME = 'plugins';
export const CONTAINER_TUNNEL_KEY_FILENAME = 'container_tunnel_key';
/** The browser a sign-in leaves behind, as latchkey keeps it: cookies and local storage, under the directory's key. */
export const BROWSER_STATE_FILENAME = 'browser_state.json.enc';
/** Whether the machine's owner wants that browser kept: `KEEP` or `DISCARD`, and no file on a machine that was never asked. */
export const BROWSER_STATE_CHOICE_FILENAME = 'browser_state_choice';
export const FILED_REQUESTS_DIRECTORY_SEGMENTS = ['filed_permission_requests', 'v1'] as const;
export const FILED_REQUEST_FILE_SUFFIX = '.json';
export const DEVICE_RECORD_SUFFIX = '.json';

const GATEWAY_CONF_VARIABLE = 'LK_GATEWAY_LISTEN_HOST';
const GATEWAY_CONF_LINE_PATTERN = /^LK_GATEWAY_LISTEN_HOST='([A-Za-z0-9.:-]+)'$/;
const LISTEN_HOST_PATTERN = /^[A-Za-z0-9.:-]+$/;

// The `f_type` of the two filesystems that keep their files in memory.
const TMPFS_MAGIC = 0x01021994;
const RAMFS_MAGIC = 0x858458f6;

/**
 * A name that is safe as one path segment: letters, digits, `-`, `_` and `.`, not starting with a dot, and
 * short enough that a suffix added to it still names one file.
 */
const SAFE_NAME_PATTERN = /^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$/;

const OWNER_ONLY_FILE_MODE = 0o600;
const OWNER_ONLY_DIRECTORY_MODE = 0o700;

/** Whether a value can be used as the name of a file without naming anything but that file. */
export function isSafeName(value: string): boolean {
  return SAFE_NAME_PATTERN.test(value);
}

/** Create a directory only its owner can enter, and hold it to that mode when it already exists. */
export function ensureOwnerOnlyDirectory(directory: string): void {
  mkdirSync(directory, { recursive: true, mode: OWNER_ONLY_DIRECTORY_MODE });
  chmodSync(directory, OWNER_ONLY_DIRECTORY_MODE);
}

/**
 * Publish a complete file readable by its owner only: a sibling is filled and
 * renamed over the destination, so a reader never sees a half-written one.
 */
export function writeFileAtomically(path: string, content: Buffer | string): void {
  const siblingPath = `${path}.tmp.${String(process.pid)}`;
  writeFileSync(siblingPath, content, { mode: OWNER_ONLY_FILE_MODE });
  chmodSync(siblingPath, OWNER_ONLY_FILE_MODE);
  renameSync(siblingPath, path);
}

/** The one token a secret file holds, or null when the file is missing or empty. */
export function readSecret(path: string): string | null {
  if (!existsSync(path)) {
    return null;
  }
  const value = readFileSync(path, 'utf-8').replace(/\s/g, '');
  return value === '' ? null : value;
}

/** A secret as it arrived, as one is read from its file. */
export function secretTextOf(arrived: Buffer): string {
  return arrived.toString('utf-8').replace(/\s/g, '');
}

/**
 * How a secret that arrived stands to the one a file holds: the file holds
 * none, the same one, or another. The machine's own secrets are adopted and
 * never replaced, so a caller stores the first, and refuses the last.
 */
export function compareHeldSecret(path: string, arrived: Buffer): 'ABSENT' | 'SAME' | 'DIFFERENT' {
  const held = readSecret(path);
  if (held === null) {
    return 'ABSENT';
  }
  return held === secretTextOf(arrived) ? 'SAME' : 'DIFFERENT';
}

export function isValidListenHost(value: string): boolean {
  return LISTEN_HOST_PATTERN.test(value);
}

/** The address the agent listener binds, from the one line the file holds, or null when there is no file. */
export function readGatewayListenHost(latchkeyDirectory: string): string | null {
  const path = join(latchkeyDirectory, GATEWAY_CONF_FILENAME);
  if (!existsSync(path)) {
    return null;
  }
  for (const line of readFileSync(path, 'utf-8').split('\n')) {
    const match = GATEWAY_CONF_LINE_PATTERN.exec(line.trim());
    if (match?.[1] !== undefined) {
      return match[1];
    }
  }
  throw new MachineFileError(`${path} does not name the address to bind in the form ${GATEWAY_CONF_VARIABLE}='<address>'.`);
}

/** Write the address in the form the gateway's package sources. Returns whether the file changed. */
export function writeGatewayListenHost(latchkeyDirectory: string, listenHost: string): boolean {
  const path = join(latchkeyDirectory, GATEWAY_CONF_FILENAME);
  const content = `${GATEWAY_CONF_VARIABLE}='${listenHost}'\n`;
  if (existsSync(path) && readFileSync(path, 'utf-8') === content) {
    return false;
  }
  writeFileAtomically(path, content);
  return true;
}

/** Whether a directory is on a filesystem that is kept in memory, and so does not outlive a boot. */
export function isOnRamBackedFilesystem(directory: string): boolean {
  const filesystemType = statfsSync(directory).type;
  return filesystemType === TMPFS_MAGIC || filesystemType === RAMFS_MAGIC;
}

/**
 * Create a directory for what must not outlive a boot. The connected
 * desktops' records carry those desktops' secrets, so a directory that is not
 * on a RAM-backed filesystem is refused when the caller requires one.
 */
export function ensureRuntimeDirectory(directory: string, isRamBackedRequired: boolean): void {
  ensureOwnerOnlyDirectory(directory);
  if (isRamBackedRequired && !isOnRamBackedFilesystem(directory)) {
    throw new MachineFileError(
      `Refusing to keep the connected desktops' secrets in ${directory}: it is not on a RAM-backed filesystem.`
    );
  }
}

function sha256Hex(content: Buffer | string): string {
  return createHash('sha256').update(content).digest('hex');
}

/**
 * What identifies the policy a machine holds: one digest over its policy
 * file, its desktop egress rules file and the policy's format stamp, each as
 * it is on disk or as absent. It is computed as the gateway's package
 * computes it (`sha256sum` of each file, and of those lines together), so a
 * desktop's record of a machine's policy stays good when the machine moves
 * between the two.
 */
export function readPolicyFingerprint(latchkeyDirectory: string): string {
  const lines = [PERMISSIONS_FILENAME, DESKTOP_EGRESS_RULES_FILENAME, PERMISSIONS_FORMAT_VERSION_FILENAME].map(
    (filename) => {
      const path = join(latchkeyDirectory, filename);
      return existsSync(path) ? `${sha256Hex(readFileSync(path))}  -\n` : 'absent\n';
    }
  );
  return sha256Hex(lines.join(''));
}

export function removeFileIfPresent(path: string): void {
  rmSync(path, { force: true });
}

export function filedRequestsDirectoryOf(latchkeyDirectory: string): string {
  return join(latchkeyDirectory, ...FILED_REQUESTS_DIRECTORY_SEGMENTS);
}
