import { execFileSync } from 'node:child_process';
import { join } from 'node:path';

import { describe, expect, it } from 'vitest';

import { packageInputsDigest } from '../package/inputs.mjs';
import {
  describeUnraisedVersion,
  parseReleasedInputs,
  readDoorwayVersion,
  readReleasedInputs,
  releaseInputsDigest,
} from '../package/released-inputs.mjs';
import { ARCHITECTURES, PROJECT_DIRECTORY } from './packageSupport.js';

const RELEASED_DIGEST = '7c'.repeat(32);
const OTHER_DIGEST = '4e'.repeat(32);
const RELEASED_INPUTS = new Map([['0.4.0', RELEASED_DIGEST]]);

describe('this checkout', () => {
  it('names a version that is not released yet, or is still what that release was built from', () => {
    const unraised = describeUnraisedVersion({
      version: readDoorwayVersion(PROJECT_DIRECTORY),
      digest: releaseInputsDigest(PROJECT_DIRECTORY),
      releasedInputs: readReleasedInputs(PROJECT_DIRECTORY),
    });

    expect(unraised).toBeNull();
  });

  it('prints the line that records it as a release', () => {
    const printed = execFileSync('node', [join(PROJECT_DIRECTORY, 'scripts', 'print-released-inputs.mjs')], {
      encoding: 'utf-8',
    });

    expect(printed).toBe(
      `"${readDoorwayVersion(PROJECT_DIRECTORY)}": "${packageInputsDigest(PROJECT_DIRECTORY, ARCHITECTURES)}"\n`
    );
  });
});

describe('a checkout held to the releases that were recorded', () => {
  it('may hold anything while its version has no record', () => {
    expect(
      describeUnraisedVersion({ version: '0.4.1', digest: OTHER_DIGEST, releasedInputs: RELEASED_INPUTS })
    ).toBeNull();
  });

  it('needs nothing while it is what its version was released from', () => {
    expect(
      describeUnraisedVersion({ version: '0.4.0', digest: RELEASED_DIGEST, releasedInputs: RELEASED_INPUTS })
    ).toBeNull();
  });

  it('is told to raise its version once it differs from the release its version names', () => {
    const unraised = describeUnraisedVersion({
      version: '0.4.0',
      digest: OTHER_DIGEST,
      releasedInputs: RELEASED_INPUTS,
    });

    expect(unraised).toContain('names version 0.4.0, which is released');
    expect(unraised).toContain(`its inputs digest is ${OTHER_DIGEST}`);
    expect(unraised).toContain(`records ${RELEASED_DIGEST} for 0.4.0`);
    expect(unraised).toContain('Raise "version" in libs/doorway/package.json');
  });
});

describe('the record of released inputs', () => {
  it('is read as the digest of each version', () => {
    const recorded = parseReleasedInputs(JSON.stringify({ '0.4.0': RELEASED_DIGEST, '0.10.2': OTHER_DIGEST }));

    expect([...recorded]).toEqual([
      ['0.4.0', RELEASED_DIGEST],
      ['0.10.2', OTHER_DIGEST],
    ]);
  });

  it.each([
    ['a list', JSON.stringify([RELEASED_DIGEST]), 'not an object'],
    ['a version that is not a release', JSON.stringify({ '0.4': RELEASED_DIGEST }), 'not a release'],
    ['a development build', JSON.stringify({ '0.4.0~dev.1': RELEASED_DIGEST }), 'not a release'],
    ['a digest in upper case', JSON.stringify({ '0.4.0': RELEASED_DIGEST.toUpperCase() }), 'no SHA-256'],
    ['a digest that is cut short', JSON.stringify({ '0.4.0': RELEASED_DIGEST.slice(2) }), 'no SHA-256'],
    ['a digest that is no text', JSON.stringify({ '0.4.0': 61423 }), 'no SHA-256'],
  ])('is refused when it holds %s', (_label, text, expected) => {
    expect(() => parseReleasedInputs(text)).toThrow(expected);
  });
});
