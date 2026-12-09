// Build the doorway and its machine package: `pnpm run build`, then
// `pnpm run package` for the architectures named (amd64 when none is).
//
// With --no-packages the installer alone is built, with no package beside it
// and no build of the doorway, which the installer does not carry: what a bake
// on a tier that installs released versions from the repository takes.
//
// With --with-program the doorway is built beside an installer built alone:
// what an app run from this checkout takes on such a tier, where this
// computer runs the checkout's doorway and its machines install a released one.
//
// With --if-stale nothing is built when what was last built is what this
// checkout would build now, so that whatever runs the doorway out of this
// checkout does not have its build replaced for nothing.
import { execFileSync } from 'node:child_process';
import { join } from 'node:path';

import {
  isBuiltPackageCurrent,
  isBuiltProgramCurrent,
  packageInputsDigest,
  recordPackageInputs,
  recordProgramInputs,
} from '../package/inputs.mjs';
import { DIST_DIRECTORY, PROJECT_DIRECTORY } from './dist-directories.mjs';

const USAGE = 'Usage: build-package.mjs [--if-stale] [--no-packages [--with-program]] [--arch amd64|arm64]...';
const DEFAULT_ARCHITECTURE = 'amd64';
const OUTPUT_DIRECTORY = join(PROJECT_DIRECTORY, 'dist-package');

function parseArguments(argv) {
  const options = { isIfStale: false, isWithPackages: true, isWithProgram: false, architectures: [] };
  for (let index = 0; index < argv.length; index += 1) {
    const flag = argv[index];
    if (flag === '--if-stale') {
      options.isIfStale = true;
    } else if (flag === '--no-packages') {
      options.isWithPackages = false;
    } else if (flag === '--with-program') {
      options.isWithProgram = true;
    } else if (flag === '--arch' && argv[index + 1] !== undefined) {
      index += 1;
      options.architectures.push(argv[index]);
    } else {
      throw new Error(USAGE);
    }
  }
  // A build with packages always builds the doorway they are made from.
  if (options.isWithProgram && options.isWithPackages) {
    throw new Error(USAGE);
  }
  if (options.architectures.length === 0) {
    options.architectures.push(DEFAULT_ARCHITECTURE);
  }
  return options;
}

function run(command, args) {
  execFileSync(command, args, { cwd: PROJECT_DIRECTORY, stdio: 'inherit' });
}

const options = parseArguments(process.argv.slice(2));
const { isIfStale, isWithPackages, isWithProgram } = options;
// The installer alone is a build for no architecture: it reads the same inputs, and no built doorway.
const architectures = isWithPackages ? options.architectures : [];
const digest = packageInputsDigest(PROJECT_DIRECTORY, architectures);
// The doorway itself is the same build whatever it is packaged for.
const programDigest = packageInputsDigest(PROJECT_DIRECTORY, []);
const built = { distDirectory: DIST_DIRECTORY, outputDirectory: OUTPUT_DIRECTORY, architectures, digest };

function buildProgram() {
  run('pnpm', ['run', 'build']);
}

if (isWithPackages) {
  if (isIfStale && isBuiltPackageCurrent(built)) {
    process.stdout.write(
      `The doorway's package (${architectures.join(', ')}) is the one this checkout builds; not built again.\n`
    );
  } else {
    buildProgram();
    run('pnpm', ['run', 'package', ...architectures.flatMap((architecture) => ['--arch', architecture])]);
    // Recorded once the package is made, which is made of everything the built doorway holds.
    recordProgramInputs(DIST_DIRECTORY, programDigest);
    recordPackageInputs(OUTPUT_DIRECTORY, digest);
  }
} else {
  if (isWithProgram) {
    if (isIfStale && isBuiltProgramCurrent({ distDirectory: DIST_DIRECTORY, digest: programDigest })) {
      process.stdout.write('The doorway is the one this checkout builds; not built again.\n');
    } else {
      buildProgram();
      recordProgramInputs(DIST_DIRECTORY, programDigest);
    }
  }
  if (isIfStale && isBuiltPackageCurrent(built)) {
    process.stdout.write("The doorway's installer is the one this checkout builds; not built again.\n");
  } else {
    run('pnpm', ['run', 'package', '--no-packages']);
    recordPackageInputs(OUTPUT_DIRECTORY, digest);
  }
}
