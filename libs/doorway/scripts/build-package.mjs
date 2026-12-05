// Build the doorway and its machine package: `pnpm run build`, then
// `pnpm run package` for the architectures named (amd64 when none is).
//
// With --no-packages the installer alone is built, with no package beside it
// and no build of the doorway, which the installer does not carry: what a bake
// on a tier that installs released versions from the repository takes.
//
// With --if-stale nothing is built when the package last built is the one
// this checkout would build now, so that whatever runs the doorway out of
// this checkout does not have its build replaced for nothing.
import { execFileSync } from 'node:child_process';
import { join } from 'node:path';

import { isBuiltPackageCurrent, packageInputsDigest, recordPackageInputs } from '../package/inputs.mjs';
import { DIST_DIRECTORY, PROJECT_DIRECTORY } from './dist-directories.mjs';

const USAGE = 'Usage: build-package.mjs [--if-stale] [--no-packages] [--arch amd64|arm64]...';
const DEFAULT_ARCHITECTURE = 'amd64';
const OUTPUT_DIRECTORY = join(PROJECT_DIRECTORY, 'dist-package');

function parseArguments(argv) {
  const options = { isIfStale: false, isWithPackages: true, architectures: [] };
  for (let index = 0; index < argv.length; index += 1) {
    const flag = argv[index];
    if (flag === '--if-stale') {
      options.isIfStale = true;
    } else if (flag === '--no-packages') {
      options.isWithPackages = false;
    } else if (flag === '--arch' && argv[index + 1] !== undefined) {
      index += 1;
      options.architectures.push(argv[index]);
    } else {
      throw new Error(USAGE);
    }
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
const { isIfStale, isWithPackages } = options;
// The installer alone is a build for no architecture: it reads the same inputs, and no built doorway.
const architectures = isWithPackages ? options.architectures : [];
const digest = packageInputsDigest(PROJECT_DIRECTORY, architectures);
const built = { distDirectory: DIST_DIRECTORY, outputDirectory: OUTPUT_DIRECTORY, architectures, digest };
if (isIfStale && isBuiltPackageCurrent(built)) {
  const what = isWithPackages ? `The doorway's package (${architectures.join(', ')})` : "The doorway's installer";
  process.stdout.write(`${what} is the one this checkout builds; not built again.\n`);
} else if (isWithPackages) {
  run('pnpm', ['run', 'build']);
  run('pnpm', ['run', 'package', ...architectures.flatMap((architecture) => ['--arch', architecture])]);
  recordPackageInputs(OUTPUT_DIRECTORY, digest);
} else {
  run('pnpm', ['run', 'package', '--no-packages']);
  recordPackageInputs(OUTPUT_DIRECTORY, digest);
}
