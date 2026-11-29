/**
 * The doorway's own runtime dependencies, staged with the doorway in the
 * packaged app.
 *
 * The doorway (libs/doorway) is staged inside the latchkey bundle so that its
 * import of latchkey finds the bundle's one latchkey. Everything else its
 * package.json names is copied into the staged doorway's own
 * ``node_modules``, where Node.js looks first, from the ``node_modules`` the
 * doorway's lockfile installed.
 */

const fs = require('fs');
const path = require('path');

// The one dependency the staged doorway takes from the bundle around it.
const DEPENDENCY_SHARED_WITH_THE_BUNDLE = 'latchkey';

function readJson(filePath) {
  return JSON.parse(fs.readFileSync(filePath, 'utf-8'));
}

/**
 * Copy every dependency of the doorway but latchkey from
 * ``<doorwayProjectDir>/node_modules`` into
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
  delete pinnedVersionByName[DEPENDENCY_SHARED_WITH_THE_BUNDLE];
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
  stageDoorwayOwnDependencies,
};
