// Whether the machine package that was last built is the one this checkout
// would build now. A build records a digest of everything it read beside the
// package, and a later build that reads the same leaves the package, and the
// built doorway it was made from, as they are.
import { createHash } from 'node:crypto';
import { existsSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { listFiles } from './files.mjs';

/** What a build reads, relative to the project. A directory is read whole. */
export const PACKAGE_INPUT_PATHS = [
  'bin',
  'package',
  'package.json',
  'pnpm-lock.yaml',
  'pnpm-workspace.yaml',
  'scripts',
  'src',
  'tsconfig.build.json',
  'tsconfig.json',
];
/** The file, beside the package, that holds the digest of what the package was built from. */
export const INPUTS_DIGEST_FILENAME = 'inputs.sha256';
const MANIFEST_FILENAME = 'manifest.json';

/** A digest of everything a build of the packages for `architectures` reads. */
export function packageInputsDigest(projectDirectory, architectures) {
  const digest = createHash('sha256');
  digest.update(JSON.stringify([...architectures].sort()));
  for (const input of PACKAGE_INPUT_PATHS) {
    const path = join(projectDirectory, input);
    const files = statSync(path).isDirectory() ? listFiles(path).map((name) => `${input}/${name}`) : [input];
    for (const file of files) {
      digest.update(`${file}\0`).update(readFileSync(join(projectDirectory, file))).update('\0');
    }
  }
  return digest.digest('hex');
}

/** The file, in the built doorway, that holds the digest of what the doorway was built from. */
export const PROGRAM_INPUTS_DIGEST_FILENAME = 'inputs.sha256';

/** Record, in the built doorway, the digest of what it was built from. */
export function recordProgramInputs(distDirectory, digest) {
  writeFileSync(join(distDirectory, PROGRAM_INPUTS_DIGEST_FILENAME), `${digest}\n`);
}

/**
 * Whether `distDirectory` holds the doorway a build from inputs of `digest`
 * writes: the built program is there, with that digest recorded in it. A
 * doorway built by anything that recorded none is taken as another build.
 */
export function isBuiltProgramCurrent({ distDirectory, digest }) {
  const digestPath = join(distDirectory, PROGRAM_INPUTS_DIGEST_FILENAME);
  if (!existsSync(join(distDirectory, 'main.js')) || !existsSync(digestPath)) {
    return false;
  }
  return readFileSync(digestPath, 'utf-8').trim() === digest;
}

/** Record, beside the package, the digest of what it was built from. */
export function recordPackageInputs(outputDirectory, digest) {
  writeFileSync(join(outputDirectory, INPUTS_DIGEST_FILENAME), `${digest}\n`);
}

/**
 * Whether `outputDirectory` holds the packages a build from inputs of `digest`
 * writes, and `distDirectory` the doorway they were made from: the digest
 * recorded there is this one, and everything the manifest names for each of
 * `architectures` is there. A build for no architecture is the installer
 * alone, which is made from no built doorway.
 */
export function isBuiltPackageCurrent({ distDirectory, outputDirectory, architectures, digest }) {
  const digestPath = join(outputDirectory, INPUTS_DIGEST_FILENAME);
  const manifestPath = join(outputDirectory, MANIFEST_FILENAME);
  if (!existsSync(digestPath) || !existsSync(manifestPath)) {
    return false;
  }
  if (architectures.length > 0 && !existsSync(join(distDirectory, 'main.js'))) {
    return false;
  }
  if (readFileSync(digestPath, 'utf-8').trim() !== digest) {
    return false;
  }
  const manifest = JSON.parse(readFileSync(manifestPath, 'utf-8'));
  if (!existsSync(join(outputDirectory, manifest.installer_filename))) {
    return false;
  }
  return architectures.every((architecture) => {
    const built = manifest.local_packages?.[architecture];
    return built !== undefined && existsSync(join(outputDirectory, built.filename));
  });
}
