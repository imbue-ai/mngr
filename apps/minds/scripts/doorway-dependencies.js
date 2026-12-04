/**
 * The doorway's runtime dependencies in the packaged app.
 *
 * The doorway (libs/doorway) is staged inside the latchkey bundle so that its
 * imports of latchkey, and of the permission library latchkey reads a policy
 * with, find the bundle's one copy of each. Everything else its package.json
 * names is copied into the staged doorway's own ``node_modules``, where
 * Node.js looks first, from the ``node_modules`` the doorway's lockfile
 * installed.
 */

const fs = require('fs');
const path = require('path');

// The dependencies the staged doorway takes from the bundle around it.
const DEPENDENCIES_SHARED_WITH_THE_BUNDLE = ['latchkey', '@imbue-ai/detent'];

function readJson(filePath) {
  return JSON.parse(fs.readFileSync(filePath, 'utf-8'));
}

/**
 * Throw unless ``bundleNodeModules`` holds each dependency the staged doorway
 * takes from the bundle, at the version the doorway pins: the doorway is
 * tested against that version, and loads the bundle's copy.
 */
function requireSharedDependenciesInBundle(doorwayProjectDir, bundleNodeModules) {
  const pinnedVersionByName = readJson(path.join(doorwayProjectDir, 'package.json')).dependencies;
  for (const name of DEPENDENCIES_SHARED_WITH_THE_BUNDLE) {
    const pinnedVersion = pinnedVersionByName[name];
    if (pinnedVersion === undefined) {
      continue;
    }
    const bundledDir = path.join(bundleNodeModules, name);
    const bundledPackageJson = path.join(bundledDir, 'package.json');
    const bundledVersion = fs.existsSync(bundledPackageJson) ? readJson(bundledPackageJson).version : null;
    if (bundledVersion !== pinnedVersion) {
      throw new Error(
        `The doorway is built against ${name} ${pinnedVersion} and the app bundles ` +
        `${bundledVersion === null ? `none at ${bundledDir}` : bundledVersion}: ` +
        'bump them together (see the bump-latchkey skill)'
      );
    }
  }
}

/**
 * Copy every dependency of the doorway but the ones it takes from the bundle
 * from ``<doorwayProjectDir>/node_modules`` into
 * ``<stagedDoorwayDir>/node_modules``.
 *
 * Throws for a dependency that is not installed at the version the doorway
 * pins, and for one that depends on a package the doorway does not name: the
 * copy would leave that package out, and the staged doorway could not load.
 *
 * Returns what was staged, each as ``name@version``.
 */
function stageDoorwayOwnDependencies(doorwayProjectDir, stagedDoorwayDir) {
  const pinnedVersionByName = { ...readJson(path.join(doorwayProjectDir, 'package.json')).dependencies };
  for (const name of DEPENDENCIES_SHARED_WITH_THE_BUNDLE) {
    delete pinnedVersionByName[name];
  }
  const staged = [];
  for (const [name, pinnedVersion] of Object.entries(pinnedVersionByName)) {
    const installedDir = path.join(doorwayProjectDir, 'node_modules', name);
    if (!fs.existsSync(path.join(installedDir, 'package.json'))) {
      throw new Error(`The doorway's dependency ${name} is not installed at ${installedDir}`);
    }
    const installed = readJson(path.join(installedDir, 'package.json'));
    if (installed.version !== pinnedVersion) {
      throw new Error(
        `The doorway pins ${name} to ${pinnedVersion} and ${installedDir} holds ${installed.version}`
      );
    }
    const leftOut = Object.keys(installed.dependencies || {}).filter(
      (dependency) => !Object.hasOwn(pinnedVersionByName, dependency)
    );
    if (leftOut.length > 0) {
      throw new Error(
        `The doorway's dependency ${name} depends on ${leftOut.join(', ')}, which the doorway's ` +
        'package.json does not name, so the packaged doorway would be staged without it: name it there'
      );
    }
    // pnpm installs a dependency as a link into its store.
    fs.cpSync(fs.realpathSync(installedDir), path.join(stagedDoorwayDir, 'node_modules', name), {
      recursive: true,
      dereference: true,
    });
    staged.push(`${name}@${installed.version}`);
  }
  return staged;
}

module.exports = {
  requireSharedDependenciesInBundle,
  stageDoorwayOwnDependencies,
};
