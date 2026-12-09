#!/usr/bin/env node
/**
 * Build the doorway before a start from source, so that an app started from a
 * checkout holds it without anyone asking (specs/doorway-from-source/spec.md).
 *
 * Every start builds the doorway's program, which this computer runs, and its
 * installer for a machine. A start against an env that follows the dev
 * repository builds a development package beside them, which the app installs
 * on that env's machines; against any other env the installer alone is built,
 * and a machine takes a released doorway from the repository.
 *
 * Nothing is built again while what was built is what the checkout builds. A
 * step that fails is said and does not stop the start: the app then runs
 * without the doorway and says so in its window.
 */

const path = require('path');
const { execFileSync } = require('child_process');

const { DEV_REPOSITORY, readDoorwayRepository } = require('../electron/doorway-repository.js');

const APP_DIR = path.resolve(__dirname, '..');
const DOORWAY_DIR = path.resolve(APP_DIR, '..', '..', 'libs', 'doorway');
const AMD64 = 'amd64';
const ARM64 = 'arm64';

/**
 * The Debian architectures a development package is built for on a computer
 * of `nodeArch`: amd64, which the machines of a cloud are, and arm64 as well
 * where this computer is, since a Lima machine is of its host's architecture.
 */
function packageArchitecturesFor(nodeArch) {
  return nodeArch === 'arm64' ? [AMD64, ARM64] : [AMD64];
}

/** What `scripts/build-package.mjs` of the doorway is run with for an env that follows `repository`. */
function buildPackageArgumentsFor(repository, nodeArch) {
  if (repository === DEV_REPOSITORY) {
    return ['--if-stale', ...packageArchitecturesFor(nodeArch).flatMap((architecture) => ['--arch', architecture])];
  }
  return ['--if-stale', '--no-packages', '--with-program'];
}

/** The steps of one build, in order, each as a sentence, a command and its arguments. */
function doorwayBuildSteps(repository, nodeArch) {
  return [
    {
      description: "Installing the doorway's own dependencies",
      command: 'pnpm',
      args: ['install', '--frozen-lockfile'],
    },
    {
      description:
        repository === DEV_REPOSITORY
          ? 'Building the doorway and its development package (this env follows the dev repository)'
          : 'Building the doorway and its installer (the machines of this env install a released doorway)',
      command: 'node',
      args: [path.join('scripts', 'build-package.mjs'), ...buildPackageArgumentsFor(repository, nodeArch)],
    },
  ];
}

/**
 * Run each step in the doorway's project, and answer whether all succeeded.
 * A step after one that failed is not run: it would build on what is missing.
 */
function runDoorwayBuildSteps(steps, runStep, say) {
  for (const step of steps) {
    say(`[ensure-doorway] ${step.description}...`);
    try {
      runStep(step);
    } catch (err) {
      say(
        `[ensure-doorway] Failed (${step.command} ${step.args.join(' ')}): ${err.message}\n` +
          '[ensure-doorway] Starting without a new build of the doorway. An app that holds none runs the ' +
          'older gateway and says so in its window; `just doorway-package` builds it by hand.'
      );
      return false;
    }
  }
  return true;
}

function main() {
  let repository;
  try {
    repository = readDoorwayRepository(process.env, APP_DIR);
  } catch (err) {
    console.error(
      `[ensure-doorway] Could not tell which doorway repository this env follows (${err.message}); ` +
        'the doorway was not built.'
    );
    return;
  }
  runDoorwayBuildSteps(
    doorwayBuildSteps(repository, process.arch),
    (step) => execFileSync(step.command, step.args, { cwd: DOORWAY_DIR, stdio: 'inherit' }),
    (line) => console.log(line)
  );
}

if (require.main === module) {
  main();
}

module.exports = { buildPackageArgumentsFor, doorwayBuildSteps, packageArchitecturesFor, runDoorwayBuildSteps };
