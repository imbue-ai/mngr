// Whether this checkout is still the doorway that the version in its
// package.json was released as.
//
// `released-inputs.json`, beside package.json, records for each released
// version a digest of everything its release build read. The release pool
// never replaces a version, so a checkout that names a released version and
// reads anything else would run, under that version's name, a doorway no
// machine can install. A version with no record is not released yet, and a
// checkout that names one may hold anything: the first change after a release
// raises the version, and every change after it rides on that number until
// the next release records it.
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

import { packageInputsDigest } from './inputs.mjs';
import { ARCHITECTURES } from './vendor.mjs';

/** The file, beside package.json, that holds the digest of what each released version was built from. */
export const RELEASED_INPUTS_FILENAME = 'released-inputs.json';

const RELEASE_VERSION_PATTERN = /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/;
const DIGEST_PATTERN = /^[0-9a-f]{64}$/;

/** A digest of everything a release build reads: a build for every architecture a release carries. */
export function releaseInputsDigest(projectDirectory) {
  return packageInputsDigest(projectDirectory, Object.keys(ARCHITECTURES));
}

/** The version package.json names, which is the version a release of this checkout would carry. */
export function readDoorwayVersion(projectDirectory) {
  return JSON.parse(readFileSync(join(projectDirectory, 'package.json'), 'utf-8')).version;
}

/** The recorded digests by version, from the text of the file. Anything but releases and digests is refused. */
export function parseReleasedInputs(text) {
  const recorded = JSON.parse(text);
  if (recorded === null || typeof recorded !== 'object' || Array.isArray(recorded)) {
    throw new Error(`${RELEASED_INPUTS_FILENAME} is not an object of digests by version.`);
  }
  const digestByVersion = new Map();
  for (const [version, digest] of Object.entries(recorded)) {
    if (!RELEASE_VERSION_PATTERN.test(version)) {
      throw new Error(`${RELEASED_INPUTS_FILENAME} names ${JSON.stringify(version)}, which is not a release (X.Y.Z).`);
    }
    if (typeof digest !== 'string' || !DIGEST_PATTERN.test(digest)) {
      throw new Error(`${RELEASED_INPUTS_FILENAME} records no SHA-256 in lowercase hex for ${version}.`);
    }
    digestByVersion.set(version, digest);
  }
  return digestByVersion;
}

export function readReleasedInputs(projectDirectory) {
  return parseReleasedInputs(readFileSync(join(projectDirectory, RELEASED_INPUTS_FILENAME), 'utf-8'));
}

/**
 * What to do about a checkout that names a released version and is no longer
 * what that release was built from, or null for a checkout that needs nothing:
 * one that names a version with no record, or that reads what the record says.
 */
export function describeUnraisedVersion({ version, digest, releasedInputs }) {
  const released = releasedInputs.get(version);
  if (released === undefined || released === digest) {
    return null;
  }
  return (
    `libs/doorway/package.json names version ${version}, which is released, and this checkout is not the doorway ` +
    `that release was built from: its inputs digest is ${digest}, and ${RELEASED_INPUTS_FILENAME} records ` +
    `${released} for ${version}. Raise "version" in libs/doorway/package.json to the next number. That releases ` +
    'nothing: the next release of the doorway carries the new number ' +
    '(apps/minds/docs/deploy/ops/app-release.md, step 9c).'
  );
}
