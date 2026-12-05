import { rmSync } from 'node:fs';
import { join } from 'node:path';

import { describe, expect, it } from 'vitest';

import { isBuiltPackageCurrent, packageInputsDigest, recordPackageInputs } from '../package/inputs.mjs';
import { USUAL_MAIN_SOURCE, buildPackage, writeFileAt, writeStandInDist } from './packageSupport.js';
import { makeTemporaryDirectory } from './support.js';

const PACKAGE_FILENAME = 'imbue-doorway_0.1.0~dev.20260101T000000.0123456789ab_amd64.deb';

/** A project that holds one file of each thing a build reads. */
function makeProject(): string {
  const project = makeTemporaryDirectory();
  writeFileAt(join(project, 'bin', 'doorway.mjs'), "import '../dist/main.js';\n");
  writeFileAt(join(project, 'package', 'pins.json'), '{"node": "24.0.0"}\n');
  writeFileAt(join(project, 'scripts', 'swap-dist.mjs'), '// swaps\n');
  writeFileAt(join(project, 'src', 'main.ts'), 'export const answer = 61417;\n');
  for (const name of ['package.json', 'pnpm-lock.yaml', 'pnpm-workspace.yaml', 'tsconfig.build.json', 'tsconfig.json']) {
    writeFileAt(join(project, name), `${name}\n`);
  }
  return project;
}

/** What a build of the amd64 package leaves, with the digest of the inputs it read recorded beside it. */
function makeBuilt(project: string, digest: string): { distDirectory: string; outputDirectory: string } {
  const distDirectory = join(project, 'dist');
  const outputDirectory = join(project, 'dist-package');
  writeFileAt(join(distDirectory, 'main.js'), 'export const answer = 61417;\n');
  writeFileAt(join(outputDirectory, 'install.sh'), '#!/bin/sh\n');
  writeFileAt(join(outputDirectory, PACKAGE_FILENAME), 'a package');
  writeFileAt(
    join(outputDirectory, 'manifest.json'),
    JSON.stringify({
      installer_filename: 'install.sh',
      local_packages: { amd64: { filename: PACKAGE_FILENAME, version: '0.1.0~dev.20260101T000000.0123456789ab' } },
    })
  );
  recordPackageInputs(outputDirectory, digest);
  return { distDirectory, outputDirectory };
}

describe('the digest of what a package is built from', () => {
  it('is the same for the same files and architectures, whatever order the architectures are named in', () => {
    const project = makeProject();

    expect(packageInputsDigest(project, ['amd64', 'arm64'])).toBe(packageInputsDigest(project, ['arm64', 'amd64']));
  });

  it('moves when a file a build reads changes, when one is added, and when another architecture is asked for', () => {
    const project = makeProject();
    const before = packageInputsDigest(project, ['amd64']);

    writeFileAt(join(project, 'src', 'main.ts'), 'export const answer = 61418;\n');
    const afterAnEdit = packageInputsDigest(project, ['amd64']);
    writeFileAt(join(project, 'src', 'extensions', 'permissions.mjs'), '// an extension\n');
    const afterAnAddition = packageInputsDigest(project, ['amd64']);

    expect(new Set([before, afterAnEdit, afterAnAddition, packageInputsDigest(project, ['amd64', 'arm64'])]).size).toBe(4);
  });

  it('does not move for a file no build reads', () => {
    const project = makeProject();
    const before = packageInputsDigest(project, ['amd64']);

    writeFileAt(join(project, 'dist', 'main.js'), 'export const answer = 61417;\n');
    writeFileAt(join(project, 'tests', 'main.test.ts'), '// a test\n');

    expect(packageInputsDigest(project, ['amd64'])).toBe(before);
  });
});

describe('a package that was built before', () => {
  it('is current while the inputs it was built from are the ones a build would read now', () => {
    const project = makeProject();
    const digest = packageInputsDigest(project, ['amd64']);
    const built = makeBuilt(project, digest);

    expect(isBuiltPackageCurrent({ ...built, architectures: ['amd64'], digest })).toBe(true);
  });

  it('is not current once an input has changed', () => {
    const project = makeProject();
    const built = makeBuilt(project, packageInputsDigest(project, ['amd64']));

    writeFileAt(join(project, 'src', 'main.ts'), 'export const answer = 61418;\n');

    expect(
      isBuiltPackageCurrent({ ...built, architectures: ['amd64'], digest: packageInputsDigest(project, ['amd64']) })
    ).toBe(false);
  });

  it.each([
    ['the package the manifest names', (built: { outputDirectory: string }) => join(built.outputDirectory, PACKAGE_FILENAME)],
    ['the installer', (built: { outputDirectory: string }) => join(built.outputDirectory, 'install.sh')],
    ['the manifest', (built: { outputDirectory: string }) => join(built.outputDirectory, 'manifest.json')],
    ['the built doorway', (built: { distDirectory: string }) => join(built.distDirectory, 'main.js')],
  ])('is not current without %s', (_what, pathOf) => {
    const project = makeProject();
    const digest = packageInputsDigest(project, ['amd64']);
    const built = makeBuilt(project, digest);

    rmSync(pathOf(built));

    expect(isBuiltPackageCurrent({ ...built, architectures: ['amd64'], digest })).toBe(false);
  });

  it('is not current for an architecture it holds no package of', () => {
    const project = makeProject();
    const digest = packageInputsDigest(project, ['amd64']);
    const built = makeBuilt(project, digest);

    expect(isBuiltPackageCurrent({ ...built, architectures: ['amd64', 'arm64'], digest })).toBe(false);
  });

  it('is current as the installer alone without a built doorway, which the installer alone is made from none of', () => {
    const project = makeProject();
    const digest = packageInputsDigest(project, []);
    const built = makeBuilt(project, digest);

    rmSync(join(built.distDirectory, 'main.js'));

    expect(isBuiltPackageCurrent({ ...built, architectures: [], digest })).toBe(true);
    expect(isBuiltPackageCurrent({ ...built, architectures: ['amd64'], digest })).toBe(false);
  });

  it('is not current once the package was built again by a build that recorded no inputs', () => {
    const digest = packageInputsDigest(makeProject(), ['amd64']);
    const outputDirectory = join(makeTemporaryDirectory(), 'dist-package');
    const built = { distDirectory: writeStandInDist(), outputDirectory };
    buildPackage({ outputDirectory });
    recordPackageInputs(outputDirectory, digest);
    const isCurrentAsRecorded = isBuiltPackageCurrent({ ...built, architectures: ['amd64'], digest });

    buildPackage({ outputDirectory, mainSource: `${USUAL_MAIN_SOURCE}console.log(1);\n` });

    expect(isCurrentAsRecorded).toBe(true);
    expect(isBuiltPackageCurrent({ ...built, architectures: ['amd64'], digest })).toBe(false);
  });
});
