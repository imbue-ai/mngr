/**
 * The pinned ToDesktop CLI's own account of the source archive it would upload.
 *
 * `todesktop build --dry-run --json` builds the archive through the same code
 * as a real upload, refuses it under the same uploadSizeLimit check, and
 * uploads nothing.
 */

const path = require('path');
const { spawnSync } = require('child_process');

const CLI_MANIFEST_PATH = require.resolve('@todesktop/cli/package.json');
const CLI_PATH = path.join(path.dirname(CLI_MANIFEST_PATH), require(CLI_MANIFEST_PATH).bin.todesktop);

// The JSON lists every archived file, so it grows with the resources payload.
const MAX_OUTPUT_BYTES = 64 * 1024 * 1024;

/**
 * The dry run's result for the todesktop.js in `appRoot`. Throws with the
 * CLI's own message when it refuses the archive.
 */
function runToDesktopDryRun(appRoot) {
  const result = spawnSync(process.execPath, [CLI_PATH, 'build', '--dry-run', '--json'], {
    cwd: appRoot,
    encoding: 'utf8',
    maxBuffer: MAX_OUTPUT_BYTES,
  });
  if (result.error) throw result.error;
  if (result.status !== 0) {
    throw new Error(`todesktop build --dry-run failed in ${appRoot}:\n${result.stderr.trim()}`);
  }
  return JSON.parse(result.stdout);
}

/**
 * Fail when ToDesktop would refuse `appRoot`'s upload for exceeding
 * todesktop.js's uploadSizeLimit; warn when it is over 85% of the limit.
 * Returns the archive summary for logging.
 */
function assertUploadFitsToDesktopLimit(appRoot) {
  const { archive } = runToDesktopDryRun(appRoot);
  if (archive.sourceBytes > archive.uploadSizeLimitBytes * 0.85) {
    console.warn(
      `WARNING: the ToDesktop upload, ${(archive.sourceBytes / 1e6).toFixed(1)}MB, is over 85% of the ` +
        `${archive.uploadSizeLimitBytes / 1e6}MB uploadSizeLimit in todesktop.js.`,
    );
  }
  return archive;
}

module.exports = { runToDesktopDryRun, assertUploadFitsToDesktopLimit };
