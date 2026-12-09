import { execFileSync } from 'node:child_process';
import { chmodSync, cpSync, existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { describe, expect, it } from 'vitest';

import { INPUTS_DIGEST_FILENAME, PACKAGE_INPUT_PATHS, packageInputsDigest } from '../package/inputs.mjs';
import { PROJECT_DIRECTORY, writeFileAt } from './packageSupport.js';
import { makeTemporaryDirectory, readRecordedCalls } from './support.js';

const STAND_IN_PNPM_PATH = join(dirname(fileURLToPath(import.meta.url)), 'fixtures', 'build_stand_ins', 'pnpm');
/** What the script that builds the doorway and its package has pnpm run for a build of the amd64 package. */
const RUNS_OF_ONE_BUILD = ['run build', 'run package --arch amd64'];
/** What it has pnpm run for a build of the installer alone, which is made from no built doorway. */
const RUNS_OF_ONE_INSTALLER_BUILD = ['run package --no-packages'];
/** Where the compiler writes a build, which is where the build's scripts are to stage it. */
const STAGED_DIRECTORY_NAME = (
  JSON.parse(readFileSync(join(PROJECT_DIRECTORY, 'tsconfig.build.json'), 'utf-8')) as {
    compilerOptions: { outDir: string };
  }
).compilerOptions.outDir;
const PREVIOUS_DIRECTORY_NAME = 'dist.previous';
const BUILD_BEFORE = '// the build before\n';
const BUILD_AFTER = '// the build after\n';

/**
 * A project that holds the build's scripts alone. A script finds its project
 * from where it is, so one run from here acts on this directory and never on
 * the checkout's own build.
 */
function makeProject(): string {
  const project = makeTemporaryDirectory();
  cpSync(join(PROJECT_DIRECTORY, 'scripts'), join(project, 'scripts'), { recursive: true });
  return project;
}

function runScript(project: string, name: string): void {
  execFileSync('node', [join(project, 'scripts', name)], { stdio: ['ignore', 'pipe', 'pipe'] });
}

interface PackageProject {
  readonly directory: string;
  /** Run the project's copy of the script that builds the doorway and its package, and answer what it said. */
  build(...scriptArguments: readonly string[]): string;
  /** The arguments of each run of pnpm so far, in order. */
  readPnpmRuns(): readonly string[];
}

/**
 * A project that holds a copy of everything a build of the doorway and its
 * package reads, with one file for its source, and a stand-in for pnpm ahead
 * of the real one on the PATH of what it runs. The script finds its project
 * from where it is, and runs pnpm there.
 */
function makePackageProject(): PackageProject {
  const directory = makeTemporaryDirectory();
  for (const input of PACKAGE_INPUT_PATHS) {
    if (input !== 'src') {
      cpSync(join(PROJECT_DIRECTORY, input), join(directory, input), { recursive: true });
    }
  }
  writeFileAt(join(directory, 'src', 'main.ts'), 'export const answer = 30174;\n');
  // Outside the project, whose scripts are among what a build reads.
  const standInDirectory = makeTemporaryDirectory();
  const pnpmPath = join(standInDirectory, 'bin', 'pnpm');
  cpSync(STAND_IN_PNPM_PATH, pnpmPath);
  chmodSync(pnpmPath, 0o755);
  const callsPath = join(standInDirectory, 'calls');
  return {
    directory,
    build: (...scriptArguments) =>
      execFileSync('node', [join(directory, 'scripts', 'build-package.mjs'), ...scriptArguments], {
        stdio: ['ignore', 'pipe', 'pipe'],
        env: {
          ...process.env,
          PATH: `${dirname(pnpmPath)}:${process.env['PATH'] ?? ''}`,
          DW_TEST_PNPM_CALLS: callsPath,
        },
      }).toString('utf-8'),
    readPnpmRuns: () => readRecordedCalls(callsPath),
  };
}

describe('a build of the doorway', () => {
  it('starts with the built doorway left in place, and without what a build or a swap that did not finish left', () => {
    const project = makeProject();
    writeFileAt(join(project, 'dist', 'main.js'), BUILD_BEFORE);
    writeFileAt(join(project, STAGED_DIRECTORY_NAME, 'removed.js'), '// of a source file since deleted\n');
    writeFileAt(join(project, PREVIOUS_DIRECTORY_NAME, 'main.js'), '// the build before the one before\n');

    runScript(project, 'clean-staged-dist.mjs');

    expect(readFileSync(join(project, 'dist', 'main.js'), 'utf-8')).toBe(BUILD_BEFORE);
    expect(existsSync(join(project, STAGED_DIRECTORY_NAME))).toBe(false);
    expect(existsSync(join(project, PREVIOUS_DIRECTORY_NAME))).toBe(false);
  });

  it('stages the files the compiler does not write where the compiler writes, and not in the built doorway', () => {
    const project = makeProject();
    writeFileAt(join(project, 'dist', 'main.js'), BUILD_BEFORE);
    writeFileAt(join(project, 'src', 'extensions', 'permissions.mjs'), '// an extension\n');
    writeFileAt(join(project, 'src', 'extensions', 'permissions.d.mts'), 'export {};\n');
    writeFileAt(join(project, 'src', 'data', 'services.json'), '{}\n');

    runScript(project, 'copy-static-files.mjs');

    const staged = join(project, STAGED_DIRECTORY_NAME);
    expect(readFileSync(join(staged, 'extensions', 'permissions.mjs'), 'utf-8')).toBe('// an extension\n');
    expect(readFileSync(join(staged, 'data', 'services.json'), 'utf-8')).toBe('{}\n');
    expect(existsSync(join(staged, 'extensions', 'permissions.d.mts'))).toBe(false);
    expect(existsSync(join(project, 'dist', 'extensions'))).toBe(false);
    expect(existsSync(join(project, 'dist', 'data'))).toBe(false);
  });

  it.each([
    ['in place of the one before it, whole', true],
    ['in place where there was none before', false],
  ])('ends with the staged build %s', (_where, isBuiltBefore) => {
    const project = makeProject();
    if (isBuiltBefore) {
      writeFileAt(join(project, 'dist', 'main.js'), BUILD_BEFORE);
      writeFileAt(join(project, 'dist', 'removed.js'), '// of a source file since deleted\n');
    }
    writeFileAt(join(project, STAGED_DIRECTORY_NAME, 'main.js'), BUILD_AFTER);

    runScript(project, 'swap-dist.mjs');

    expect(readFileSync(join(project, 'dist', 'main.js'), 'utf-8')).toBe(BUILD_AFTER);
    expect(existsSync(join(project, 'dist', 'removed.js'))).toBe(false);
    expect(existsSync(join(project, STAGED_DIRECTORY_NAME))).toBe(false);
    expect(existsSync(join(project, PREVIOUS_DIRECTORY_NAME))).toBe(false);
  });
});

describe('a build of the doorway and its package', () => {
  it('builds the doorway, then its package for the architectures named, and records what the two read', () => {
    const project = makePackageProject();

    project.build('--arch', 'arm64', '--arch', 'amd64');

    expect(project.readPnpmRuns()).toEqual(['run build', 'run package --arch arm64 --arch amd64']);
    expect(readFileSync(join(project.directory, 'dist-package', INPUTS_DIGEST_FILENAME), 'utf-8').trim()).toBe(
      packageInputsDigest(project.directory, ['arm64', 'amd64'])
    );
  });

  it('builds nothing with --if-stale while what was built is what the project builds, and builds again once it is not', () => {
    const project = makePackageProject();

    project.build('--if-stale');
    const runsWithNothingBuilt = project.readPnpmRuns();
    const saidWhileCurrent = project.build('--if-stale');
    const runsWhileCurrent = project.readPnpmRuns();
    writeFileAt(join(project.directory, 'src', 'main.ts'), 'export const answer = 30175;\n');
    project.build('--if-stale');

    expect(runsWithNothingBuilt).toEqual(RUNS_OF_ONE_BUILD);
    expect(runsWhileCurrent).toEqual(RUNS_OF_ONE_BUILD);
    expect(saidWhileCurrent).toContain('not built again');
    expect(project.readPnpmRuns()).toEqual([...RUNS_OF_ONE_BUILD, ...RUNS_OF_ONE_BUILD]);
  });

  it('builds without --if-stale whatever was built before', () => {
    const project = makePackageProject();

    project.build();
    project.build();

    expect(project.readPnpmRuns()).toEqual([...RUNS_OF_ONE_BUILD, ...RUNS_OF_ONE_BUILD]);
  });

  it('builds the installer alone with --no-packages, without building the doorway, and records what it read', () => {
    const project = makePackageProject();

    project.build('--no-packages');

    expect(project.readPnpmRuns()).toEqual(RUNS_OF_ONE_INSTALLER_BUILD);
    expect(existsSync(join(project.directory, 'dist'))).toBe(false);
    expect(existsSync(join(project.directory, 'dist-package', 'install.sh'))).toBe(true);
    expect(readFileSync(join(project.directory, 'dist-package', INPUTS_DIGEST_FILENAME), 'utf-8').trim()).toBe(
      packageInputsDigest(project.directory, [])
    );
  });

  it('builds nothing with --if-stale --no-packages while the installer built is what the project builds', () => {
    const project = makePackageProject();

    project.build('--if-stale', '--no-packages');
    const saidWhileCurrent = project.build('--if-stale', '--no-packages');
    const runsWhileCurrent = project.readPnpmRuns();
    writeFileAt(join(project.directory, 'package', 'a-new-input'), 'read by a build\n');
    project.build('--if-stale', '--no-packages');

    expect(runsWhileCurrent).toEqual(RUNS_OF_ONE_INSTALLER_BUILD);
    expect(saidWhileCurrent).toContain('not built again');
    expect(project.readPnpmRuns()).toEqual([...RUNS_OF_ONE_INSTALLER_BUILD, ...RUNS_OF_ONE_INSTALLER_BUILD]);
  });

  it('builds the packages after the installer alone, since a package is not what the installer alone holds', () => {
    const project = makePackageProject();

    project.build('--if-stale', '--no-packages');
    project.build('--if-stale');

    expect(project.readPnpmRuns()).toEqual([...RUNS_OF_ONE_INSTALLER_BUILD, ...RUNS_OF_ONE_BUILD]);
  });

  it('builds the doorway beside the installer alone with --with-program, and builds neither again while both are current', () => {
    const project = makePackageProject();

    project.build('--if-stale', '--no-packages', '--with-program');
    const runsOfTheFirstBuild = project.readPnpmRuns();
    const saidWhileCurrent = project.build('--if-stale', '--no-packages', '--with-program');

    expect(runsOfTheFirstBuild).toEqual(['run build', ...RUNS_OF_ONE_INSTALLER_BUILD]);
    expect(existsSync(join(project.directory, 'dist', 'main.js'))).toBe(true);
    expect(existsSync(join(project.directory, 'dist-package', 'install.sh'))).toBe(true);
    expect(saidWhileCurrent).toContain('The doorway is the one this checkout builds; not built again.');
    expect(saidWhileCurrent).toContain("The doorway's installer is the one this checkout builds; not built again.");
    expect(project.readPnpmRuns()).toEqual(runsOfTheFirstBuild);
  });

  it('builds the doorway again with --with-program once its source moved, even where the installer was built since', () => {
    const project = makePackageProject();
    project.build('--if-stale', '--no-packages', '--with-program');
    writeFileAt(join(project.directory, 'src', 'main.ts'), 'export const answer = 30175;\n');
    // What a bake on a release tier runs: the installer alone, which records the inputs as they now are.
    project.build('--if-stale', '--no-packages');
    const runsBefore = project.readPnpmRuns();

    project.build('--if-stale', '--no-packages', '--with-program');

    expect(project.readPnpmRuns()).toEqual([...runsBefore, 'run build']);
  });

  it('takes a doorway that a build with packages made as built, and one nothing recorded as another build', () => {
    const packaged = makePackageProject();
    packaged.build();
    const unrecorded = makePackageProject();
    writeFileAt(join(unrecorded.directory, 'dist', 'main.js'), '// built by hand\n');

    packaged.build('--if-stale', '--no-packages', '--with-program');
    unrecorded.build('--if-stale', '--no-packages', '--with-program');

    expect(packaged.readPnpmRuns()).toEqual([...RUNS_OF_ONE_BUILD, ...RUNS_OF_ONE_INSTALLER_BUILD]);
    expect(unrecorded.readPnpmRuns()).toEqual(['run build', ...RUNS_OF_ONE_INSTALLER_BUILD]);
  });

  it('refuses --with-program without --no-packages, since a build with packages always builds the doorway', () => {
    const project = makePackageProject();

    expect(() => project.build('--with-program')).toThrow(/Usage: build-package\.mjs/);
    expect(project.readPnpmRuns()).toEqual([]);
  });
});
