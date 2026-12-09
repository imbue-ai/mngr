'use strict';

// Where the doorway is, for the backend: the program it runs as this
// computer's gateway where the use_local_doorway setting or the env's default
// says so, and the directory that holds what its forward installs the doorway
// with on a machine that is marked to run it (libs/doorway,
// specs/web-desktop-consolidation/phase_7_the_doorway.md and
// phase_10_machine_update.md). That directory holds the doorway's installer
// and a manifest: with nothing else in a packaged build, whose machines take
// the doorway from Imbue's apt repository, and with a package beside them in
// a checkout that built one.
//
// Free of any `electron` import so it is unit-testable under plain node (see
// ../test/unit/doorway-env.test.js).

const fs = require('fs');
const path = require('path');

const DOORWAY_BINARY_ENV_VAR = 'MINDS_DOORWAY_BINARY';
const DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR = 'MINDS_DOORWAY_MACHINE_PACKAGE_DIRECTORY';

// The file whose presence says the doorway's installer was built into a directory.
const MACHINE_PACKAGE_MANIFEST_FILENAME = 'manifest.json';

/**
 * The doorway of a build from source: the monorepo's own, once a start from
 * source (scripts/ensure-doorway.js) or `just doorway-package` has built it.
 * An exported value names another instead. An empty one names none: it is
 * how a backend with no shell is told its build has no doorway, and a shell
 * that inherits it still names what the monorepo built.
 */
function devDoorwayLocations(monorepoRoot, env) {
  const doorwayDir = path.join(monorepoRoot, 'libs', 'doorway');
  return {
    program: env[DOORWAY_BINARY_ENV_VAR] || path.join(doorwayDir, 'bin', 'doorway.mjs'),
    // The committed bin/doorway.mjs imports the build's output, so the
    // program is only there once that is.
    programEvidence: env[DOORWAY_BINARY_ENV_VAR] || path.join(doorwayDir, 'dist', 'main.js'),
    machinePackageDirectory:
      env[DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR] || path.join(doorwayDir, 'dist-package'),
  };
}

/**
 * The doorway of a packaged build: what the build staged under resources/. A
 * packaged build ignores an exported value, like MINDS_LATCHKEY_BINARY in
 * paths.getLatchkeyPath.
 */
function packagedDoorwayLocations(resourcesDir) {
  const doorwayDir = path.join(resourcesDir, 'doorway');
  const program = path.join(doorwayDir, 'bin', 'doorway');
  return {
    program,
    programEvidence: program,
    machinePackageDirectory: path.join(doorwayDir, 'machine-package'),
  };
}

/**
 * The two variables, each naming its file only when the file is there and
 * empty otherwise, so the backend is never pointed at a doorway that does not
 * exist and never inherits a value this build did not choose.
 */
function doorwayEnv({ isDev, monorepoRoot, resourcesDir, env }) {
  const locations = isDev ? devDoorwayLocations(monorepoRoot, env) : packagedDoorwayLocations(resourcesDir);
  const hasProgram = fs.existsSync(locations.programEvidence);
  const hasMachinePackage = fs.existsSync(
    path.join(locations.machinePackageDirectory, MACHINE_PACKAGE_MANIFEST_FILENAME)
  );
  return {
    [DOORWAY_BINARY_ENV_VAR]: hasProgram ? locations.program : '',
    [DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR]: hasMachinePackage ? locations.machinePackageDirectory : '',
  };
}

module.exports = { doorwayEnv, DOORWAY_BINARY_ENV_VAR, DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR };
