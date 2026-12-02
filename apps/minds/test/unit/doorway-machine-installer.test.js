// Unit tests for what the app's build stages to install the doorway on a machine.
//
// Run with: pnpm --dir apps/minds test:unit   (or: node --test test/unit/)

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  MACHINE_INSTALLER_MANIFEST_FILENAME,
  stageDoorwayMachineInstaller,
} = require('../../scripts/doorway-machine-installer');
const { doorwayEnv, DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR } = require('../../electron/doorway-env');

const INSTALLER_TEXT = 'set -e\ninstall-the-doorway\n';

function scratchDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'minds-doorway-installer-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** Write what the doorway's build writes: the installer, the manifest, and a file for each package named. */
function writeDistPackage(dir, { localPackages = {}, installerFilename = 'install.sh' } = {}) {
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'install.sh'), INSTALLER_TEXT);
  for (const entry of Object.values(localPackages)) {
    fs.writeFileSync(path.join(dir, entry.filename), 'a package');
  }
  const manifest = {
    installer_filename: installerFilename,
    machine_generation: 2,
    known_policy_format: 2,
    local_packages: localPackages,
  };
  fs.writeFileSync(path.join(dir, MACHINE_INSTALLER_MANIFEST_FILENAME), JSON.stringify(manifest));
  return manifest;
}

test('the manifest and the installer it names are staged, and nothing else', (t) => {
  const dir = scratchDir(t);
  const sourceDir = path.join(dir, 'dist-package');
  const destDir = path.join(dir, 'resources', 'doorway', 'machine-package');
  const manifest = writeDistPackage(sourceDir);
  // A package an earlier build left beside a manifest that no longer names it is not the app's to ship.
  fs.writeFileSync(path.join(sourceDir, 'imbue-doorway_0.3.0~dev.1_amd64.deb'), 'a stale package');

  const staged = stageDoorwayMachineInstaller(sourceDir, destDir);

  assert.deepEqual(staged, ['manifest.json', 'install.sh']);
  assert.deepEqual(fs.readdirSync(destDir).sort(), ['install.sh', 'manifest.json']);
  assert.equal(fs.readFileSync(path.join(destDir, 'install.sh'), 'utf-8'), INSTALLER_TEXT);
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(destDir, 'manifest.json'), 'utf-8')), manifest);
});

test('what is staged is what the shell names to the backend', (t) => {
  const dir = scratchDir(t);
  const resourcesDir = path.join(dir, 'resources');
  const destDir = path.join(resourcesDir, 'doorway', 'machine-package');
  writeDistPackage(path.join(dir, 'dist-package'));

  stageDoorwayMachineInstaller(path.join(dir, 'dist-package'), destDir);

  const env = doorwayEnv({ isDev: false, monorepoRoot: path.join(dir, 'repo'), resourcesDir, env: {} });
  assert.equal(env[DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR], destDir);
});

test('a manifest that names a package fails the build, and nothing is staged', (t) => {
  const dir = scratchDir(t);
  const sourceDir = path.join(dir, 'dist-package');
  const destDir = path.join(dir, 'machine-package');
  writeDistPackage(sourceDir, {
    localPackages: { arm64: { filename: 'imbue-doorway_0.3.0~dev.1_arm64.deb', version: '0.3.0~dev.1' } },
  });

  assert.throws(
    () => stageDoorwayMachineInstaller(sourceDir, destDir),
    /names a doorway package for arm64, and the app ships none/
  );
  assert.equal(fs.existsSync(destDir), false);
});

test('a manifest that names its installer by a path fails the build', (t) => {
  const dir = scratchDir(t);
  const sourceDir = path.join(dir, 'dist-package');
  for (const installerFilename of ['../elsewhere/install.sh', '/etc/passwd', null]) {
    writeDistPackage(sourceDir, { installerFilename });

    assert.throws(
      () => stageDoorwayMachineInstaller(sourceDir, path.join(dir, 'machine-package')),
      /names no installer beside it/
    );
  }
});

test('a directory the doorway was never built into fails the build', (t) => {
  const dir = scratchDir(t);

  assert.throws(() => stageDoorwayMachineInstaller(path.join(dir, 'dist-package'), path.join(dir, 'out')), /ENOENT/);
});
