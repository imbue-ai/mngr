import { existsSync } from 'node:fs';

import type { Logger } from '../logging.js';
import { agentBaselinePolicy, withMachineBaseline } from './baseline.js';
import { addToGrantsBeforeSplit, splitDeviceGrants } from './grantsSplit.js';
import { isJsonArray, memberOf } from './json.js';
import {
  readPolicy,
  readPolicyFormatStamp,
  writePolicyFile,
  type PolicyDocument,
  type PolicyLocation,
} from './policyFile.js';

/**
 * A machine's own policy, as its doorway keeps it. No desktop sends a
 * machine a policy, so the doorway gives a machine that has none the one
 * every host starts from, and adds what a newer build's baseline has to one
 * it finds.
 */

/** How a machine's policy stands once its doorway has looked at it. */
export type MachinePolicyState =
  /** In the format this build writes, and stamped so. */
  | 'CURRENT'
  /** In the format this build writes, and not yet stamped so. */
  | 'STAMP_DUE'
  /** In a format a newer build wrote, which this one leaves alone. */
  | 'NEWER';

/** The policy a machine starts from: the baseline every host has, as a machine holds it. */
export function machineSeedPolicy(): PolicyDocument {
  return withMachineBaseline(splitDeviceGrants(agentBaselinePolicy()).policy);
}

function holdsRules(policy: PolicyDocument): boolean {
  const rules = memberOf(policy, 'rules');
  return isJsonArray(rules) && rules.length > 0;
}

/**
 * Bring a machine's policy to what this build keeps one as, and say whether
 * its stamp is still to be written. A policy from before the grants for the
 * user's computers left it has them taken out, into the file beside it, and
 * that file is written before the policy: stopping between the two leaves
 * the policy as it was, and the next start takes them out again.
 *
 * The stamp is the caller's to write, last, once everything the format
 * stands for is done.
 */
export function prepareMachinePolicy(location: PolicyLocation, logger: Logger): MachinePolicyState {
  const stamp = readPolicyFormatStamp(location);
  if (stamp !== null && stamp > location.formatVersion) {
    logger.warning(
      `Leaving the machine's policy alone: it is in format ${String(stamp)}, and this doorway writes ` +
        `format ${String(location.formatVersion)}.`
    );
    return 'NEWER';
  }
  const held = existsSync(location.permissionsPath) ? readPolicy(location) : null;
  let policy: PolicyDocument;
  // A file with no rules is the deny-all a machine was set up with before it had a policy, and is none.
  if (held === null || !holdsRules(held)) {
    policy = machineSeedPolicy();
    logger.info('Gave this machine the policy every host starts from: it had none.');
  } else if (stamp === location.formatVersion) {
    policy = withMachineBaseline(held);
  } else {
    // CLEANUP: the split goes in phase 14 of specs/web-desktop-consolidation (see grantsSplit.ts).
    const split = splitDeviceGrants(held);
    if (location.grantsBeforeSplitPath !== null) {
      addToGrantsBeforeSplit(location.grantsBeforeSplitPath, split.moved);
    }
    policy = withMachineBaseline(split.policy);
    if (split.moved.rules.length > 0) {
      logger.info(
        `Took ${String(split.moved.rules.length)} rule(s) for the user's computers out of this machine's policy.`
      );
    }
  }
  writePolicyFile(location, policy);
  return stamp === location.formatVersion ? 'CURRENT' : 'STAMP_DUE';
}
