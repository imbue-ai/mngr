// Unit tests for where the shell tells the backend the doorway is.
//
// Run with: pnpm --dir apps/minds test:unit   (or: node --test test/unit/)

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  doorwayEnv,
  DOORWAY_BINARY_ENV_VAR,
  DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR,
} = require('../../electron/doorway-env');

function scratchDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'minds-doorway-env-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function touch(filePath) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, '');
}

test('a build from source names the monorepo doorway once it is built', (t) => {
  const monorepoRoot = scratchDir(t);
  const doorwayDir = path.join(monorepoRoot, 'libs', 'doorway');
  touch(path.join(doorwayDir, 'bin', 'doorway.mjs'));
  const options = { isDev: true, monorepoRoot, resourcesDir: path.join(monorepoRoot, 'resources'), env: {} };

  // The committed bin/doorway.mjs alone is not a doorway: it imports the build's output.
  assert.deepEqual(doorwayEnv(options), {
    [DOORWAY_BINARY_ENV_VAR]: '',
    [DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR]: '',
  });

  touch(path.join(doorwayDir, 'dist', 'main.js'));
  touch(path.join(doorwayDir, 'dist-package', 'manifest.json'));
  assert.deepEqual(doorwayEnv(options), {
    [DOORWAY_BINARY_ENV_VAR]: path.join(doorwayDir, 'bin', 'doorway.mjs'),
    [DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR]: path.join(doorwayDir, 'dist-package'),
  });
});

test('a build from source honors an exported doorway that exists, and drops one that does not', (t) => {
  const dir = scratchDir(t);
  const program = path.join(dir, 'elsewhere', 'doorway');
  const packageDirectory = path.join(dir, 'elsewhere', 'package');
  const options = {
    isDev: true,
    monorepoRoot: path.join(dir, 'repo'),
    resourcesDir: path.join(dir, 'resources'),
    env: {
      [DOORWAY_BINARY_ENV_VAR]: program,
      [DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR]: packageDirectory,
    },
  };

  assert.deepEqual(doorwayEnv(options), {
    [DOORWAY_BINARY_ENV_VAR]: '',
    [DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR]: '',
  });

  touch(program);
  touch(path.join(packageDirectory, 'manifest.json'));
  assert.deepEqual(doorwayEnv(options), {
    [DOORWAY_BINARY_ENV_VAR]: program,
    [DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR]: packageDirectory,
  });
});

test('a build from source takes an empty exported value as naming nothing, and names the monorepo doorway', (t) => {
  const monorepoRoot = scratchDir(t);
  const doorwayDir = path.join(monorepoRoot, 'libs', 'doorway');
  touch(path.join(doorwayDir, 'bin', 'doorway.mjs'));
  touch(path.join(doorwayDir, 'dist', 'main.js'));
  touch(path.join(doorwayDir, 'dist-package', 'manifest.json'));
  // What the backend's own tests export (apps/minds/conftest.py), which an app they launch inherits.
  const options = {
    isDev: true,
    monorepoRoot,
    resourcesDir: path.join(monorepoRoot, 'resources'),
    env: { [DOORWAY_BINARY_ENV_VAR]: '', [DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR]: '' },
  };

  assert.deepEqual(doorwayEnv(options), {
    [DOORWAY_BINARY_ENV_VAR]: path.join(doorwayDir, 'bin', 'doorway.mjs'),
    [DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR]: path.join(doorwayDir, 'dist-package'),
  });
});

test('a packaged build names only what it staged, whatever was exported', (t) => {
  const dir = scratchDir(t);
  const resourcesDir = path.join(dir, 'resources');
  const exported = path.join(dir, 'exported-doorway');
  touch(exported);
  const options = {
    isDev: false,
    monorepoRoot: path.join(dir, 'repo'),
    resourcesDir,
    env: { [DOORWAY_BINARY_ENV_VAR]: exported, [DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR]: dir },
  };

  // Nothing staged: both are cleared, so a stale export cannot redirect a shipped build.
  assert.deepEqual(doorwayEnv(options), {
    [DOORWAY_BINARY_ENV_VAR]: '',
    [DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR]: '',
  });

  // What a packaged build stages for a machine: the installer and its manifest, and no package.
  touch(path.join(resourcesDir, 'doorway', 'bin', 'doorway'));
  touch(path.join(resourcesDir, 'doorway', 'machine-package', 'install.sh'));
  assert.equal(doorwayEnv(options)[DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR], '');

  touch(path.join(resourcesDir, 'doorway', 'machine-package', 'manifest.json'));
  assert.deepEqual(doorwayEnv(options), {
    [DOORWAY_BINARY_ENV_VAR]: path.join(resourcesDir, 'doorway', 'bin', 'doorway'),
    [DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR]: path.join(resourcesDir, 'doorway', 'machine-package'),
  });
});
