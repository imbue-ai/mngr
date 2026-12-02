// What the names in a snapshot's `own_permissions` mean: the grants for a
// computer's own features (a shared path, running commands) and for the
// Studio API. The policy keeps each as a permission's name, and a page reads
// the name.

import { WORKSPACE_VERBS } from "./workspaceVerbs";
import type { FileSharingAccess } from "./views";

const FILE_SHARING_PREFIX = "minds-file-server-";
const REMOTE_EXECUTION_PREFIX = "remote-execution-";
const WORKSPACE_PERMISSION_PREFIX = "minds-workspaces-";
const PROGRAM_SEPARATOR = ":";

/** A device id names a file on a machine, so it is held to characters that
 * are safe there, and cannot start with a dot. */
const DEVICE_ID_PATTERN = /^[A-Za-z0-9_-][A-Za-z0-9_.-]*$/;

const ACCESS_BY_WORD: ReadonlyMap<string, FileSharingAccess> = new Map([
  ["read", "READ"],
  ["write", "WRITE"],
]);

/** A name split at the first `separator`: what precedes it, whether it was
 * there at all, and what follows. */
function partition(text: string, separator: string): [string, boolean, string] {
  const index = text.indexOf(separator);
  return index === -1 ? [text, false, ""] : [text.slice(0, index), true, text.slice(index + separator.length)];
}

export function isDeviceId(value: string): boolean {
  return DEVICE_ID_PATTERN.test(value);
}

/** An access mode on a path of one desktop. */
export interface FileSharingGrant {
  access: FileSharingAccess;
  deviceId: string;
  path: string;
}

/** The grant a `minds-file-server-<access>-<device id>:<path>` name
 * describes, or null for any other name. A device id never holds a `:`, so
 * the first one is where it ends and the path begins. */
export function parseFileSharingPermission(name: string): FileSharingGrant | null {
  if (!name.startsWith(FILE_SHARING_PREFIX)) return null;
  const [accessWord, hasAccess, deviceAndPath] = partition(name.slice(FILE_SHARING_PREFIX.length), "-");
  const [deviceId, , path] = partition(deviceAndPath, ":");
  const access = ACCESS_BY_WORD.get(accessWord);
  if (!hasAccess || access === undefined || !path.startsWith("/") || !isDeviceId(deviceId)) return null;
  return { access, deviceId, path };
}

/** A grant from before grants named a desktop: an access mode on a path of
 * whichever desktop answers. */
export interface LegacyFileSharingGrant {
  access: FileSharingAccess;
  path: string;
}

// CLEANUP: drop the legacy grant and its parser once no policy carries a
// device-less file-sharing grant, which is when the Python they mirror
// (`libs/mngr_latchkey/.../file_sharing.py`) drops its own.
export function parseLegacyFileSharingPermission(name: string): LegacyFileSharingGrant | null {
  if (!name.startsWith(FILE_SHARING_PREFIX)) return null;
  const [accessWord, hasAccess, path] = partition(name.slice(FILE_SHARING_PREFIX.length), "-");
  const access = ACCESS_BY_WORD.get(accessWord);
  if (!hasAccess || access === undefined || !path.startsWith("/")) return null;
  return { access, path };
}

/** The right to run commands on one desktop, or one program there. */
export interface RemoteExecutionGrant {
  deviceId: string;
  /** The one program the grant admits, or null for any. */
  program: string | null;
}

const PROGRAM_MAX_LENGTH = 512;
// A bare name has no slash and does not start with `~` or `-`; a path starts
// with `/` or `~/`. Nothing may hold a control character.
// eslint-disable-next-line no-control-regex
const PROGRAM_PATTERN = /^(?:\/|~\/)?[^\x00-\x20\x7f/~-][^\x00-\x1f\x7f]*$/;

function isValidProgram(program: string): boolean {
  if (program === "" || program.length > PROGRAM_MAX_LENGTH) return false;
  if (program !== program.trim()) return false;
  if (!PROGRAM_PATTERN.test(program)) return false;
  return !program.includes("/") || program.startsWith("/") || program.startsWith("~/");
}

/** The grant a `remote-execution-<device id>[:<program>]` name describes, or
 * null for any other name. */
export function parseRemoteExecutionPermission(name: string): RemoteExecutionGrant | null {
  if (!name.startsWith(REMOTE_EXECUTION_PREFIX)) return null;
  const [deviceId, hasProgram, program] = partition(name.slice(REMOTE_EXECUTION_PREFIX.length), PROGRAM_SEPARATOR);
  if (!isDeviceId(deviceId)) return null;
  if (!hasProgram) return { deviceId, program: null };
  return isValidProgram(program) ? { deviceId, program } : null;
}

/** A verb of the Studio API, and the workspace it is granted for: null for a
 * grant that covers every workspace. */
export interface WorkspaceVerbGrant {
  verbPermission: string;
  targetWorkspaceId: string | null;
}

/** The verb and target a `minds-workspaces-*` name describes, or null for any
 * other name. Matched by the verbs' own names, never by splitting at `-`: a
 * verb's name holds hyphens itself. */
export function parseWorkspacePermission(name: string): WorkspaceVerbGrant | null {
  if (!name.startsWith(WORKSPACE_PERMISSION_PREFIX)) return null;
  if (WORKSPACE_VERBS.some((verb) => verb.permission === name)) return { verbPermission: name, targetWorkspaceId: null };
  for (const verb of WORKSPACE_VERBS) {
    if (!verb.isTargeted) continue;
    const prefix = `${verb.permission}-`;
    if (name.startsWith(prefix) && name.length > prefix.length)
      return { verbPermission: verb.permission, targetWorkspaceId: name.slice(prefix.length) };
  }
  return null;
}
