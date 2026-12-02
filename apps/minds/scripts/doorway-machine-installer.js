/**
 * What the app ships to install the doorway on a workspace's machine: the
 * doorway's installer and the manifest that names it, as the doorway's build
 * (libs/doorway) wrote them, and no package.
 *
 * ``imbue.mngr_latchkey.remote.doorway_package`` reads the directory back in
 * the app's forward. A forward that finds a package there uploads and
 * installs it on every pass, over whatever the machine runs, which is for a
 * developer's build alone: a machine a released app installs the doorway on
 * takes the package from Imbue's apt repository, and its workspace's update
 * updates it.
 */

const fs = require('fs');
const path = require('path');

// The file the shell looks for to tell that a directory holds the installer
// (electron/doorway-env.js).
const MACHINE_INSTALLER_MANIFEST_FILENAME = 'manifest.json';

/**
 * Copy the manifest and the installer it names from ``sourceDir`` into
 * ``destDir``, and nothing else. Returns the names of the files copied.
 *
 * Throws for a manifest that names a package, so that a build of the
 * doorway that wrote one is never shipped, and for a manifest that names its
 * installer by a path.
 */
function stageDoorwayMachineInstaller(sourceDir, destDir) {
  const manifestPath = path.join(sourceDir, MACHINE_INSTALLER_MANIFEST_FILENAME);
  const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf-8'));
  const packagedArchitectures = Object.keys(manifest.local_packages);
  if (packagedArchitectures.length > 0) {
    throw new Error(
      `${manifestPath} names a doorway package for ${packagedArchitectures.join(', ')}, and the app ships none: ` +
        'build the doorway\'s installer with `pnpm run package --no-packages`'
    );
  }
  const installerFilename = manifest.installer_filename;
  if (typeof installerFilename !== 'string' || path.basename(installerFilename) !== installerFilename) {
    throw new Error(`${manifestPath} names no installer beside it: ${JSON.stringify(installerFilename)}`);
  }
  fs.mkdirSync(destDir, { recursive: true });
  const stagedFilenames = [MACHINE_INSTALLER_MANIFEST_FILENAME, installerFilename];
  for (const filename of stagedFilenames) {
    fs.copyFileSync(path.join(sourceDir, filename), path.join(destDir, filename));
  }
  return stagedFilenames;
}

module.exports = { MACHINE_INSTALLER_MANIFEST_FILENAME, stageDoorwayMachineInstaller };
