// Unit tests for what a start from source builds of the doorway.
//
// Run with: pnpm --dir apps/minds test:unit   (or: node --test test/unit/)

const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const { DEV_REPOSITORY, RELEASE_REPOSITORY } = require('../../electron/doorway-repository');
const {
  buildPackageArgumentsFor,
  doorwayBuildSteps,
  packageArchitecturesFor,
  runDoorwayBuildSteps,
} = require('../../scripts/ensure-doorway');

test('an env that follows the release repository gets the program and the installer, and no package', () => {
  for (const nodeArch of ['x64', 'arm64']) {
    assert.deepEqual(buildPackageArgumentsFor(RELEASE_REPOSITORY, nodeArch), [
      '--if-stale',
      '--no-packages',
      '--with-program',
    ]);
  }
});

test('an env that follows the dev repository gets a package for amd64, and for arm64 too on an arm64 computer', () => {
  assert.deepEqual(packageArchitecturesFor('x64'), ['amd64']);
  assert.deepEqual(packageArchitecturesFor('arm64'), ['amd64', 'arm64']);
  assert.deepEqual(buildPackageArgumentsFor(DEV_REPOSITORY, 'x64'), ['--if-stale', '--arch', 'amd64']);
  assert.deepEqual(buildPackageArgumentsFor(DEV_REPOSITORY, 'arm64'), [
    '--if-stale',
    '--arch',
    'amd64',
    '--arch',
    'arm64',
  ]);
});

test('a build installs the doorway\'s dependencies, then builds only what is stale', () => {
  const steps = doorwayBuildSteps(RELEASE_REPOSITORY, 'x64');

  assert.deepEqual(
    steps.map((step) => [step.command, ...step.args]),
    [
      ['pnpm', 'install', '--frozen-lockfile'],
      ['node', path.join('scripts', 'build-package.mjs'), '--if-stale', '--no-packages', '--with-program'],
    ]
  );
});

test('a step that fails is said, stops the steps after it, and does not throw', () => {
  const steps = doorwayBuildSteps(DEV_REPOSITORY, 'x64');
  const ran = [];
  const said = [];

  const isBuilt = runDoorwayBuildSteps(
    steps,
    (step) => {
      ran.push(step.command);
      throw new Error('no network');
    },
    (line) => said.push(line)
  );

  assert.equal(isBuilt, false);
  assert.deepEqual(ran, ['pnpm']);
  assert.ok(said.some((line) => line.includes('Failed (pnpm install --frozen-lockfile): no network')));
  assert.ok(said.some((line) => line.includes('runs the older gateway and says so in its window')));
});

test('every step runs when none fails', () => {
  const ran = [];

  const isBuilt = runDoorwayBuildSteps(
    doorwayBuildSteps(DEV_REPOSITORY, 'x64'),
    (step) => ran.push(step.command),
    () => undefined
  );

  assert.equal(isBuilt, true);
  assert.deepEqual(ran, ['pnpm', 'node']);
});
