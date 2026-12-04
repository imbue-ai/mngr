import { realpathSync, statSync } from 'node:fs';
import { basename, dirname, join } from 'node:path';

import {
  DESKTOP_EGRESS_RULES_FILENAME,
  isSafeName,
  LIMITED_GRANTS_FILENAME,
  MACHINE_ENCRYPTION_KEY_FILENAME,
  PERMISSIONS_FILENAME,
  PERMISSIONS_FORMAT_VERSION_FILENAME,
  readSecret,
} from '../machine/files.js';
import {
  DESKTOP_POLICY_FORMAT_VERSION,
  MACHINE_POLICY_FORMAT_VERSION,
  type PolicyLocation,
} from '../policy/policyFile.js';
import { OperationRefusal } from './refusal.js';
import { DOORWAY_HOST_HEADER } from './types.js';

// What the user's computer calls the permissions file of one host, in that host's directory.
const HOST_PERMISSIONS_FILENAME = 'latchkey_permissions.json';
// The file whose presence in a host's directory records a machine the user's computer leaves alone, as
// one that runs software newer than the computer drives.
const MACHINE_NEWER_MARKER_FILENAME = 'machine_newer';
const GRANTS_BEFORE_SPLIT_FILENAME = 'device_grants_before_split.json';

/** The one policy of a machine of its own, in its latchkey directory. */
export function machinePolicyLocation(latchkeyDirectory: string): PolicyLocation {
  return {
    permissionsPath: join(latchkeyDirectory, PERMISSIONS_FILENAME),
    formatVersionPath: join(latchkeyDirectory, PERMISSIONS_FORMAT_VERSION_FILENAME),
    rulesPath: join(latchkeyDirectory, DESKTOP_EGRESS_RULES_FILENAME),
    formatVersion: MACHINE_POLICY_FORMAT_VERSION,
    // CLEANUP: the file goes in phase 14 of specs/web-desktop-consolidation, once every computer took its part of it.
    grantsBeforeSplitPath: join(latchkeyDirectory, GRANTS_BEFORE_SPLIT_FILENAME),
    limitedGrantsPath: join(latchkeyDirectory, LIMITED_GRANTS_FILENAME),
  };
}

/**
 * The policy a request to the doorway of the user's computer is about: that
 * computer keeps one for each local workspace's host, and the request names
 * the host, in a header on the owner socket. A host whose directory records
 * a machine of its own is refused: its policy there is a copy, and the
 * machine holds the policy.
 */
export function resolveHostPolicyLocation(hostsDirectory: string, hostId: string | undefined): PolicyLocation {
  if (hostId === undefined || hostId === '') {
    throw new OperationRefusal(
      'BAD_REQUEST',
      `The request names no host: the ${DOORWAY_HOST_HEADER} header is required.`
    );
  }
  // The id names a directory.
  if (!isSafeName(hostId)) {
    throw new OperationRefusal(
      'BAD_REQUEST',
      `The ${DOORWAY_HOST_HEADER} header has characters a host's id does not have.`
    );
  }
  if (hasMachineOfItsOwn(hostsDirectory, hostId)) {
    throw new OperationRefusal(
      'NOT_THIS_MACHINE',
      'That host has a machine of its own, which is the one that holds its policy.'
    );
  }
  return hostPolicyLocation(hostsDirectory, hostId);
}

/**
 * Whether a host's directory on the user's computer records a machine of its
 * own, which then holds its policy: the key of that machine, or the marker of
 * a machine the computer leaves alone, whose key it may not hold. A key file
 * with nothing in it records no key.
 */
export function hasMachineOfItsOwn(hostsDirectory: string, hostId: string): boolean {
  const hostDirectory = join(hostsDirectory, hostId);
  const marker = statSync(join(hostDirectory, MACHINE_NEWER_MARKER_FILENAME), { throwIfNoEntry: false });
  return marker?.isFile() === true || readSecret(join(hostDirectory, MACHINE_ENCRYPTION_KEY_FILENAME)) !== null;
}

/** The policy the user's computer keeps for one host. */
export function hostPolicyLocation(hostsDirectory: string, hostId: string): PolicyLocation {
  const hostDirectory = join(hostsDirectory, hostId);
  return {
    permissionsPath: join(hostDirectory, HOST_PERMISSIONS_FILENAME),
    formatVersionPath: join(hostDirectory, PERMISSIONS_FORMAT_VERSION_FILENAME),
    rulesPath: join(hostDirectory, DESKTOP_EGRESS_RULES_FILENAME),
    formatVersion: DESKTOP_POLICY_FORMAT_VERSION,
    grantsBeforeSplitPath: null,
    limitedGrantsPath: join(hostDirectory, LIMITED_GRANTS_FILENAME),
  };
}

/** A path with every link in it followed, or as it is where it names nothing. */
function followLinks(path: string): string {
  try {
    return realpathSync(path);
  } catch (error) {
    if (error instanceof Error && 'code' in error && error.code === 'ENOENT') {
      return path;
    }
    throw error;
  }
}

/** Whether two paths name one policy file, when one may be a link to the other. */
export function isSamePolicyFile(leftPath: string, rightPath: string): boolean {
  return followLinks(leftPath) === followLinks(rightPath);
}

/**
 * The host whose policy on the user's computer a path names, or null for a
 * path that names no host's policy. A caller of the agent listener is held
 * to the file its token names, which for a workspace's agent is a link to
 * its host's policy.
 */
export function hostOfPolicyPath(hostsDirectory: string, policyPath: string): string | null {
  const followed = followLinks(policyPath);
  const hostId = basename(dirname(followed));
  if (basename(followed) !== HOST_PERMISSIONS_FILENAME || !isSafeName(hostId)) {
    return null;
  }
  return dirname(dirname(followed)) === followLinks(hostsDirectory) ? hostId : null;
}
