/**
 * Build script for the Imbue Studio desktop app.
 *
 * Stages everything ToDesktop packages under `resources/`, one complete tree
 * per shipped target:
 *
 *   resources/<target>/payload/   the native tools for that target (every
 *                                 BINARIES entry download-binaries.js
 *                                 provisions for it) plus a copy of the
 *                                 shared payload
 *
 * The shared payload -- wheels, the runtime pyproject + lockfile (with the
 * bundled client config), the latchkey bundle with the doorway inside it, the
 * doorway's launcher and machine package -- is built once under
 * `resources/shared/` and copied into every target tree, so each platform's
 * list in todesktop.js names exactly one source. Every source is named
 * `payload` because ToDesktop matches a platform override to the base entry it
 * replaces by `to` plus source name (see TARGET_PAYLOAD_DIR_NAME). Every build
 * stages every shipped target, whatever machine runs it.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const { execSync, execFileSync, spawnSync } = require('child_process');
const {
  SHIPPED_TARGETS,
  stagedTargetPath,
  downloadBinaries,
  assertStagedExecutablesMatchTarget,
  assertTreeFitsUploadBudget,
  assertUploadFitsToDesktopLimit,
} = require('./download-binaries.js');
const { BUNDLE_MANIFEST_FILENAME, writeBundleManifest } = require('./bundle-manifest.js');
const { stageDoorwayOwnDependencies } = require('./doorway-dependencies.js');
const { stageDoorwayMachineInstaller } = require('./doorway-machine-installer.js');

const ROOT = path.resolve(__dirname, '..');
// The pnpm filter for this workspace package. Read rather than spelled out:
// a rename otherwise fails deep inside `pnpm deploy`, long after config checks.
const PACKAGE_NAME = require(path.join(ROOT, 'package.json')).name;
const RESOURCES_DIR = path.join(ROOT, 'resources');
const SHARED_RESOURCES_DIR = path.join(RESOURCES_DIR, 'shared');

const MONOREPO_ROOT = path.resolve(ROOT, '../..');
const DOORWAY_PROJECT_DIR = path.join(MONOREPO_ROOT, 'libs', 'doorway');
// The name the doorway is imported from nowhere by: it is only the directory
// it is staged in, beside the latchkey it imports.
const DOORWAY_PACKAGE_NAME = require(path.join(DOORWAY_PROJECT_DIR, 'package.json')).name;

/**
 * Workspace packages bundled into the standalone app. Each entry maps the
 * package name (as it appears in `dependencies` / `[tool.uv.sources]`) to its
 * path inside the monorepo.
 *
 * The packaged app only needs the transitive runtime closure of what minds
 * imports; other workspace members (e.g. mngr_vps, mngr_kanpan) are
 * not included.
 *
 * This list is mirrored in electron/env-setup.js, electron/pyproject/
 * pyproject.toml, and scripts/build_test.py. The drift guard
 * `test_workspace_package_lists_are_consistent` in build_test.py fails if any
 * of them disagree, so update all four together.
 */
const WORKSPACE_PACKAGES = {
  'minds':                  'apps/minds',
  'imbue-mngr':             'libs/mngr',
  'imbue-mngr-autocompact': 'libs/mngr_autocompact',
  'imbue-mngr-aws':         'libs/mngr_aws',
  'imbue-mngr-azure':       'libs/mngr_azure',
  'imbue-mngr-claude':      'libs/mngr_claude',
  'imbue-mngr-gcp':         'libs/mngr_gcp',
  'imbue-mngr-codex':       'libs/mngr_codex',
  'imbue-mngr-docker':      'libs/mngr_docker',
  'imbue-mngr-forward':     'libs/mngr_forward',
  'imbue-mngr-imbue-cloud': 'libs/mngr_imbue_cloud',
  'imbue-mngr-latchkey':    'libs/mngr_latchkey',
  'imbue-mngr-lima':        'libs/mngr_lima',
  'imbue-mngr-modal':       'libs/mngr_modal',
  'imbue-mngr-ovh':         'libs/mngr_ovh',
  'imbue-mngr-pair':        'libs/mngr_pair',
  'imbue-mngr-pi-coding':   'libs/mngr_pi_coding',
  'imbue-mngr-opencode':    'libs/mngr_opencode',
  'imbue-mngr-antigravity': 'libs/mngr_antigravity',
  'imbue-mngr-grok':        'libs/mngr_grok',
  'imbue-mngr-vps':         'libs/mngr_vps',
  'imbue-common':           'libs/imbue_common',
  'concurrency-group':      'libs/concurrency_group',
  'resource-guards':        'libs/resource_guards',
  'modal-proxy':            'libs/modal_proxy',
  'imbue-overlay':          'libs/overlay',
};

/**
 * Build each workspace package as a wheel into the shared payload
 * (`resources/shared/wheels/`, copied into every target tree).
 *
 * Relies on each package's `pyproject.toml` (and hatchling's
 * `[tool.hatch.build.targets.wheel]` config) to determine what goes into the
 * wheel. In particular, the `exclude = [...]` line in each package's config
 * is what keeps tests out of the wheel.
 *
 * Returns a map of package name → wheel filename, used downstream when
 * rewriting `pyproject.toml` to reference the wheels.
 */
function buildWorkspaceWheels() {
  const wheelsDir = path.join(SHARED_RESOURCES_DIR, 'wheels');
  fs.mkdirSync(wheelsDir, { recursive: true });

  const wheelByPackage = {};
  for (const name of Object.keys(WORKSPACE_PACKAGES)) {
    execSync(`uv build --package ${JSON.stringify(name)} --wheel --out-dir ${JSON.stringify(wheelsDir)}`, {
      cwd: MONOREPO_ROOT, stdio: 'inherit',
    });
    // Wheel filenames follow PEP 427: `{name}-{version}-{py}-{abi}-{platform}.whl`
    // where `name` has hyphens normalized to underscores. Since we build
    // serially and clean RESOURCES_DIR at the top of main(), exactly one
    // wheel per package should exist with the expected prefix.
    const normalized = name.replace(/-/g, '_');
    const matches = fs.readdirSync(wheelsDir).filter(
      (f) => f.endsWith('.whl') && f.startsWith(normalized + '-'),
    );
    if (matches.length !== 1) {
      throw new Error(
        `Expected exactly one wheel for ${name} (prefix "${normalized}-") in ${wheelsDir}, ` +
        `found ${matches.length}: ${JSON.stringify(matches)}`,
      );
    }
    wheelByPackage[name] = matches[0];
    console.log(`Built wheel for ${name}: ${matches[0]}`);
  }
  return wheelByPackage;
}


/**
 * Read and parse a JSON file.
 */
function readJson(filePath) {
  return JSON.parse(fs.readFileSync(filePath, 'utf-8'));
}

/**
 * Recursively replace every symlink under ``root`` with a real copy of its
 * target. Needed because ``fs.cpSync({ dereference: true })`` does *not*
 * actually materialize the target's bytes into the destination for nested
 * symlinks -- it just rewrites them to absolute paths pointing back at the
 * source. After we delete the scratch staging directory those absolute
 * symlinks dangle, and electron-builder's macOS code-signing phase ENOENTs
 * on every dangling entry in ``Contents/Resources/``.
 *
 * In practice the only symlinks npm creates are under ``node_modules/.bin/``
 * (one per package with a ``bin`` entry), but we walk the whole tree for
 * generality -- if a future install produces a symlink anywhere else we'd
 * hit the same bug.
 */
function dereferenceSymlinksInPlace(root) {
  for (const entry of fs.readdirSync(root, { withFileTypes: true })) {
    const entryPath = path.join(root, entry.name);
    if (entry.isSymbolicLink()) {
      const realPath = fs.realpathSync(entryPath);
      const realStats = fs.statSync(realPath);
      if (!realStats.isFile()) {
        throw new Error(
          `Unexpected non-file symlink target while dereferencing bundle: ` +
          `${entryPath} -> ${realPath} (${realStats.isDirectory() ? 'directory' : 'other'})`
        );
      }
      fs.rmSync(entryPath);
      fs.copyFileSync(realPath, entryPath);
      fs.chmodSync(entryPath, realStats.mode);
    } else if (entry.isDirectory()) {
      dereferenceSymlinksInPlace(entryPath);
    }
  }
}

/**
 * Bundle the latchkey npm CLI (plus all its runtime dependencies) into the
 * shared payload (``resources/shared/latchkey/``, copied into every target
 * tree, so it ships as ``<resources>/latchkey/``).
 *
 * Context:
 *   apps/minds is managed by pnpm, which installs each package into its own
 *   ``node_modules/.pnpm/<pkg>@<ver>/node_modules/<pkg>/`` directory and
 *   wires up sibling symlinks for deps. The store cannot be shipped inside
 *   asar: copied symlinks break on relocate/sign and the packager can't
 *   traverse the store.
 *
 *   ``pnpm deploy`` is the purpose-built tool for producing a
 *   self-contained, copyable package directory. With ``inject-workspace-
 *   packages=true`` (modern, non-legacy mode) it uses the workspace
 *   lockfile to pin every transitive, so the bundled
 *   ``playwright`` / ``playwright-core`` match exactly what
 *   ``pnpm-lock.yaml`` resolved. We deploy this workspace
 *   package itself with ``--prod`` to exclude its devDeps (the e2e
 *   playwright + electron) and copy the resulting ``node_modules`` into
 *   the bundle directory.
 *
 *   The ``--config`` flags steer the deploy:
 *     - ``node-linker=hoisted`` produces a flat top-level layout (real
 *       directories, not symlinks into a virtual store) so asar can
 *       traverse it. Only ``node_modules/.bin/*`` retain internal
 *       symlinks; dereferenceSymlinksInPlace() materializes those.
 *     - ``ignore-scripts=true`` prevents playwright's postinstall from
 *       downloading ~500MB of browser binaries into the bundle --
 *       latchkey fetches Chromium lazily at runtime via ``ensure-browser``.
 *     - ``inject-workspace-packages=true`` is the gate pnpm 10 requires
 *       to use the modern (lockfile-respecting) deploy implementation.
 *       It's a no-op for our case because minds has no workspace deps.
 *
 *   Cross-platform native prebuilds (``@napi-rs/keyring-*``, playwright
 *   ``fsevents``) come in via the workspace-level ``supportedArchitectures``
 *   block in ``pnpm-workspace.yaml`` -- pnpm materializes every prebuild
 *   variant listed there, regardless of the build host's OS/arch/libc.
 *
 *   ``@todesktop/runtime`` and its own transitives (electron-updater,
 *   builder-util-runtime, ...) ride along because they're also prod deps
 *   of minds. They sit next to latchkey in the bundle directory
 *   without colliding; the small extra weight is acceptable in exchange
 *   for not having to compute a latchkey-only transitive closure.
 *
 * Runtime:
 *   A small shell shim at ``<resources>/latchkey/bin/latchkey`` invokes the
 *   CLI under the packaged Electron binary as Node (``ELECTRON_RUN_AS_NODE=1``),
 *   so we don't need to ship a separate Node runtime. The Python backend
 *   sets ``MINDS_ELECTRON_EXEC_PATH`` in the env before spawning the shim.
 */
function bundleLatchkey() {
  const destDir = path.join(SHARED_RESOURCES_DIR, 'latchkey');
  const destNodeModules = path.join(destDir, 'node_modules');
  const destBinDir = path.join(destDir, 'bin');

  const stagingParent = fs.mkdtempSync(path.join(os.tmpdir(), 'minds-latchkey-'));
  try {
    const stagingDir = path.join(stagingParent, 'staging');

    console.log('Running pnpm deploy to stage latchkey + minds prod deps...');
    execFileSync(
      'pnpm',
      [
        '--filter', PACKAGE_NAME,
        'deploy',
        '--prod',
        '--config.node-linker=hoisted',
        '--config.ignore-scripts=true',
        '--config.inject-workspace-packages=true',
        stagingDir,
      ],
      { cwd: ROOT, stdio: 'inherit' }
    );

    const stagingNodeModules = path.join(stagingDir, 'node_modules');
    if (!fs.existsSync(path.join(stagingNodeModules, 'latchkey', 'package.json'))) {
      throw new Error(
        `pnpm deploy did not produce latchkey under ${stagingNodeModules}`
      );
    }

    // Copy the flat, self-contained node_modules tree into resources/.
    // Top-level package directories are real (hoisted linker); only
    // node_modules/.bin/* are symlinks (internal, relative to siblings).
    // dereferenceSymlinksInPlace() materializes those as real files so
    // macOS code-signing doesn't ENOENT on dangling targets after the
    // scratch dir is removed.
    fs.mkdirSync(destDir, { recursive: true });
    fs.cpSync(stagingNodeModules, destNodeModules, {
      recursive: true,
      dereference: true,
    });
    dereferenceSymlinksInPlace(destNodeModules);
  } finally {
    fs.rmSync(stagingParent, { recursive: true, force: true });
  }

  const latchkeyPkg = readJson(path.join(destNodeModules, 'latchkey', 'package.json'));
  const cliRelative =
    typeof latchkeyPkg.bin === 'string'
      ? latchkeyPkg.bin
      : latchkeyPkg.bin && latchkeyPkg.bin.latchkey;
  if (!cliRelative) {
    throw new Error(`latchkey@${latchkeyPkg.version} is missing a "bin" entry`);
  }

  // Emit the shim. It resolves the CLI relative to its own location so the
  // bundle is relocatable.
  fs.mkdirSync(destBinDir, { recursive: true });
  const shimPath = path.join(destBinDir, 'latchkey');
  const cliRelativeFromShim = path
    .join('..', 'node_modules', 'latchkey', cliRelative)
    .replace(/\\/g, '/');
  // The `--import` of a tiny data: module sets `process.defaultApp = true`
  // before latchkey's cli.js loads. This works around a commander@12 quirk:
  // commander auto-detects `process.versions.electron` and switches to
  // `from: 'electron'` arg parsing, which slices the wrong number of leading
  // entries off argv under ELECTRON_RUN_AS_NODE=1 (because
  // `process.defaultApp` is unset in that mode). The result is that
  // `latchkey <subcommand>` reports ``error: unknown command '<cli.js path>'``
  // for every real subcommand (only `--version` / `--help` work, because
  // commander scans for those before command dispatch). Forcing
  // `process.defaultApp = true` steers commander into the branch that
  // matches the real argv layout. Safe to leave in place if latchkey is
  // later fixed to pass ``{ from: 'node' }`` explicitly, since commander
  // ignores ``process.defaultApp`` once ``from`` is set.
  const shimContent =
    '#!/usr/bin/env bash\n' +
    '# Auto-generated by scripts/build.js. Runs the bundled latchkey CLI under\n' +
    '# the Electron binary (invoked as Node via ELECTRON_RUN_AS_NODE=1).\n' +
    'set -eu\n' +
    'HERE="$(cd "$(dirname "$0")" && pwd)"\n' +
    'CLI_JS="$HERE/' + cliRelativeFromShim + '"\n' +
    'if [ -z "${MINDS_ELECTRON_EXEC_PATH:-}" ]; then\n' +
    '  echo "latchkey shim: MINDS_ELECTRON_EXEC_PATH not set; cannot locate Node runtime" >&2\n' +
    '  exit 1\n' +
    'fi\n' +
    'exec env ELECTRON_RUN_AS_NODE=1 "$MINDS_ELECTRON_EXEC_PATH" \\\n' +
    '  --import \'data:text/javascript,process.defaultApp=true;\' \\\n' +
    '  "$CLI_JS" "$@"\n';
  fs.writeFileSync(shimPath, shimContent);
  fs.chmodSync(shimPath, 0o755);

  // Smoke-test the bundle by running the CLI under the build host's Node.
  // This catches missing dependencies (ERR_MODULE_NOT_FOUND) at build time
  // rather than at user launch. We invoke cli.js directly rather than going
  // through the shim because the shim requires Electron; plain Node works
  // because cli.js only uses standard Node APIs and its bundled deps.
  const bundledCli = path.join(destNodeModules, 'latchkey', cliRelative);
  console.log(`Smoke-testing bundled latchkey under Node ${process.version}: ${bundledCli} --version`);
  execFileSync(process.execPath, [bundledCli, '--version'], { stdio: 'inherit' });

  stageDoorwayBesideLatchkey(destNodeModules);

  // Keep this last, so the manifest covers the final tree.
  const manifestFileCount = writeBundleManifest(destDir);
  console.log(`Wrote ${BUNDLE_MANIFEST_FILENAME} for ${manifestFileCount} latchkey bundle files`);

  console.log(
    `latchkey@${latchkeyPkg.version} bundled at ${destNodeModules} ` +
    `(shim: ${shimPath})`
  );
}

/**
 * Build the doorway (libs/doorway), so that what is staged below is this
 * checkout's.
 */
function buildDoorway() {
  console.log('Building the doorway...');
  for (const args of [['install', '--frozen-lockfile'], ['run', 'build']]) {
    execFileSync('pnpm', args, { cwd: DOORWAY_PROJECT_DIR, stdio: 'inherit' });
  }
}

/**
 * Write what installs the doorway on a machine into ``outputDir``: the
 * installer and the manifest that names it, and no package. A machine the
 * app installs the doorway on takes the package from Imbue's apt repository.
 *
 * Never into libs/doorway/dist-package, which is what a run from source
 * installs on a machine: a build of the package there removes the packages a
 * developer built.
 */
function buildDoorwayMachineInstaller(outputDir) {
  execFileSync('pnpm', ['run', 'package', '--no-packages', '--output', outputDir], {
    cwd: DOORWAY_PROJECT_DIR,
    stdio: 'inherit',
  });
}

/**
 * Stage the doorway's built JavaScript inside the latchkey bundle's
 * ``node_modules``, as ``<resources>/latchkey/node_modules/imbue-doorway/``.
 *
 * The doorway imports latchkey as a library, and Node.js resolves that import
 * from the ``node_modules`` directories above the importing file. Staged
 * here, it finds the very latchkey the app's ``latchkey`` commands run, so
 * the app ships one latchkey and not two. Its other runtime dependencies are
 * its own, and are staged in a ``node_modules`` inside it
 * (``doorway-dependencies.js``).
 *
 * It is copied from libs/doorway, not installed as a dependency of this
 * package: ToDesktop's build agents install this package's dependencies from
 * the uploaded app directory alone, where a path to libs/doorway leads
 * nowhere.
 */
function stageDoorwayBesideLatchkey(latchkeyNodeModules) {
  const sourceDist = path.join(DOORWAY_PROJECT_DIR, 'dist');
  if (!fs.existsSync(path.join(sourceDist, 'main.js'))) {
    throw new Error(`${sourceDist} holds no main.js: the doorway was not built`);
  }
  const doorwayPkg = readJson(path.join(DOORWAY_PROJECT_DIR, 'package.json'));
  const latchkeyPkg = readJson(path.join(latchkeyNodeModules, 'latchkey', 'package.json'));
  if (doorwayPkg.dependencies.latchkey !== latchkeyPkg.version) {
    throw new Error(
      `The doorway is built against latchkey ${doorwayPkg.dependencies.latchkey} and the app bundles ` +
      `${latchkeyPkg.version}: bump them together (see the bump-latchkey skill)`
    );
  }
  const destDir = path.join(latchkeyNodeModules, DOORWAY_PACKAGE_NAME);
  fs.cpSync(sourceDist, path.join(destDir, 'dist'), { recursive: true });
  // What makes the modules beside it ES modules, and what the doorway reads
  // its own version from.
  fs.writeFileSync(
    path.join(destDir, 'package.json'),
    JSON.stringify(
      { name: DOORWAY_PACKAGE_NAME, version: doorwayPkg.version, private: true, type: 'module' },
      null,
      2,
    ) + '\n',
  );
  const ownDependencies = stageDoorwayOwnDependencies(DOORWAY_PROJECT_DIR, destDir);
  if (ownDependencies.length > 0) {
    dereferenceSymlinksInPlace(path.join(destDir, 'node_modules'));
  }

  // Catch a doorway that cannot load (a missing module, a latchkey without
  // what it imports) at build time: started with no role, it loads every
  // module of its own but the gateway's extension files, which a role imports
  // as it starts, and then says what it was not given.
  const stagedMain = path.join(destDir, 'dist', 'main.js');
  console.log(`Smoke-testing the staged doorway under Node ${process.version}: ${stagedMain}`);
  const smoke = spawnSync(process.execPath, [stagedMain], { encoding: 'utf-8' });
  if (smoke.status !== 1 || !smoke.stderr.includes('The doorway takes one argument, its role')) {
    throw new Error(
      `The staged doorway did not load (exit ${smoke.status}): ${smoke.stderr || smoke.stdout || smoke.error}`
    );
  }
  console.log(
    `${DOORWAY_PACKAGE_NAME}@${doorwayPkg.version} staged at ${destDir}, with ${ownDependencies.join(', ') || 'no dependency of its own'}`
  );
}

/**
 * Stage what the Electron shell names to the backend as the doorway
 * (``electron/doorway-env.js``) into the shared payload, so it ships as
 * ``<resources>/doorway/``:
 *
 *   - ``bin/doorway``: a shim that runs the doorway staged beside latchkey
 *     under the packaged Electron binary as Node, as the latchkey shim runs
 *     latchkey.
 *   - ``machine-package/``: the installer the app's forward runs on a
 *     workspace's machine that is marked to run the doorway, and the
 *     manifest that names it. It holds no package: a manifest that names one
 *     fails the build, since a forward that is handed a package installs it
 *     over whatever the machine runs, on every pass.
 */
function bundleDoorway() {
  const destDir = path.join(SHARED_RESOURCES_DIR, 'doorway');
  const destBinDir = path.join(destDir, 'bin');
  fs.mkdirSync(destBinDir, { recursive: true });
  const shimPath = path.join(destBinDir, 'doorway');
  const mainRelativeFromShim = ['..', '..', 'latchkey', 'node_modules', DOORWAY_PACKAGE_NAME, 'dist', 'main.js'].join('/');
  const shimContent =
    '#!/usr/bin/env bash\n' +
    '# Auto-generated by scripts/build.js. Runs the bundled doorway under the\n' +
    '# Electron binary (invoked as Node via ELECTRON_RUN_AS_NODE=1).\n' +
    'set -eu\n' +
    'HERE="$(cd "$(dirname "$0")" && pwd)"\n' +
    'MAIN_JS="$HERE/' + mainRelativeFromShim + '"\n' +
    'if [ -z "${MINDS_ELECTRON_EXEC_PATH:-}" ]; then\n' +
    '  echo "doorway shim: MINDS_ELECTRON_EXEC_PATH not set; cannot locate Node runtime" >&2\n' +
    '  exit 1\n' +
    'fi\n' +
    'exec env ELECTRON_RUN_AS_NODE=1 "$MINDS_ELECTRON_EXEC_PATH" "$MAIN_JS" "$@"\n';
  fs.writeFileSync(shimPath, shimContent);
  fs.chmodSync(shimPath, 0o755);

  const destPackageDir = path.join(destDir, 'machine-package');
  const installerBuildDir = fs.mkdtempSync(path.join(os.tmpdir(), 'minds-doorway-installer-'));
  let stagedFilenames;
  try {
    buildDoorwayMachineInstaller(installerBuildDir);
    stagedFilenames = stageDoorwayMachineInstaller(installerBuildDir, destPackageDir);
  } finally {
    fs.rmSync(installerBuildDir, { recursive: true, force: true });
  }
  console.log(`The doorway's shim is at ${shimPath}, and its machine installer (${stagedFilenames.join(', ')}) at ${destPackageDir}`);
}

/**
 * Write the current git SHA into electron/build-info.json so the runtime
 * can surface it in the About panel. Falls back to "unknown" if the
 * working tree has no .git (e.g. building from a tarball).
 */
function bakeBuildInfo() {
  let gitSha;
  try {
    gitSha = execSync('git rev-parse HEAD', { cwd: MONOREPO_ROOT }).toString().trim();
  } catch (err) {
    console.warn(`Could not resolve git SHA (${err.message}); falling back to "unknown".`);
    gitSha = 'unknown';
  }
  const buildInfoPath = path.join(ROOT, 'electron', 'build-info.json');
  fs.writeFileSync(buildInfoPath, JSON.stringify({ gitSha }) + '\n');
  console.log(`Bundled gitSha=${gitSha} -> ${buildInfoPath}`);
}

/**
 * Bake an explicit client.toml (and the matching MINDS_ROOT_NAME) into
 * _bundled/ so the shipped desktop client passes --config-file
 * explicitly at startup and writes its on-disk state to the right env
 * root.
 *
 * Both env vars are required for any non-dev packaged build:
 *
 *   - MINDS_CLIENT_CONFIG_BUNDLE: absolute or relative path to the
 *     client.toml the build should embed. For staging / production
 *     builds, this is the in-repo
 *     apps/minds/imbue/minds/config/envs/<tier>/client.toml. A one-off
 *     build can point it anywhere -- the build does not interpret the
 *     file, just copies it verbatim into _bundled/client.toml.
 *
 *   - MINDS_ROOT_NAME_BUNDLE: the MINDS_ROOT_NAME the runtime should
 *     export before launching `minds run`, which picks the tier whose
 *     data roots the build writes to (the table in
 *     docs/desktop-app.md names them per platform). Production builds
 *     use "minds"; a staging build uses "minds-staging", so its roots
 *     never collide with an installed prod build's. Must match the
 *     minds(-<env-name>)? shape enforced by the runtime bootstrap.
 *
 * When both are unset, leaves _bundled/ empty -- the `uv run minds run` /
 * dev-mode case. The Electron startup then passes no --config-file and
 * the backend loads the in-repo production client config, unless the
 * user's shell exports another env.
 *
 * Refuses if exactly one of the two is set -- both knobs travel
 * together (the config path identifies WHICH env's URLs ship; the root
 * name identifies WHERE the runtime should write its state). A
 * mismatched build is almost certainly an oversight.
 */
function bundleClientConfig() {
  const configBundle = process.env.MINDS_CLIENT_CONFIG_BUNDLE;
  const rootNameBundle = process.env.MINDS_ROOT_NAME_BUNDLE;
  const bundledDir = path.join(
    ROOT,
    'imbue',
    'minds',
    'config',
    'envs',
    '_bundled'
  );
  const bundledClient = path.join(bundledDir, 'client.toml');
  const bundledRootNameFile = path.join(bundledDir, 'root_name');

  // Start from a clean slate so a previous build's artifact doesn't leak
  // into this one (a developer flipping the bundle vars off should
  // produce a no-bundled-config build, not yesterday's production URL).
  for (const stale of [bundledClient, bundledRootNameFile]) {
    if (fs.existsSync(stale)) {
      fs.rmSync(stale);
    }
  }
  fs.mkdirSync(bundledDir, { recursive: true });

  if (!configBundle && !rootNameBundle) {
    console.log(
      'MINDS_CLIENT_CONFIG_BUNDLE / MINDS_ROOT_NAME_BUNDLE both unset; ' +
        'leaving _bundled/ empty. The runtime will load the in-repo ' +
        'production config unless the user\'s shell exports another env ' +
        '-- this is the dev-build path.'
    );
    return;
  }
  if (!configBundle || !rootNameBundle) {
    throw new Error(
      'MINDS_CLIENT_CONFIG_BUNDLE and MINDS_ROOT_NAME_BUNDLE must both be ' +
        'set (or both unset); got ' +
        `MINDS_CLIENT_CONFIG_BUNDLE=${JSON.stringify(configBundle || null)}, ` +
        `MINDS_ROOT_NAME_BUNDLE=${JSON.stringify(rootNameBundle || null)}.`
    );
  }

  // The runtime regex on MINDS_ROOT_NAME is `minds(-<env-name>)?` with
  // env-name = `[a-z0-9][a-z0-9_-]{0,38}[a-z0-9]`. Validate here so a
  // bad build env fails loudly at build time instead of producing a
  // bundle that the runtime then ignores at startup.
  if (!/^minds(-[a-z0-9][a-z0-9_-]{0,38}[a-z0-9])?$/.test(rootNameBundle)) {
    throw new Error(
      `MINDS_ROOT_NAME_BUNDLE=${JSON.stringify(rootNameBundle)} does not match ` +
        '`minds(-<env-name>)?` (where env-name is the same regex DevEnvName enforces).'
    );
  }

  const resolvedConfig = path.isAbsolute(configBundle)
    ? configBundle
    : path.resolve(ROOT, configBundle);
  if (!fs.existsSync(resolvedConfig)) {
    throw new Error(
      `MINDS_CLIENT_CONFIG_BUNDLE='${configBundle}' (resolved to '${resolvedConfig}') ` +
        'does not exist.'
    );
  }
  fs.copyFileSync(resolvedConfig, bundledClient);
  fs.writeFileSync(bundledRootNameFile, rootNameBundle + '\n');
  console.log(`Bundled ${resolvedConfig} -> ${bundledClient}`);
  console.log(`Bundled MINDS_ROOT_NAME=${rootNameBundle} -> ${bundledRootNameFile}`);

  // The source-tree _bundled/ above ends up inside app.asar, which the
  // Python backend subprocess cannot read. paths.js getBundledConfigDir()
  // resolves the packaged-mode bundle under the pyproject resources dir
  // (the shared payload lands at the root of every target's packaged
  // resources dir), so stage a second copy there on the real filesystem
  // where `minds run --config-file` can reach it.
  const packagedBundledDir = path.join(
    SHARED_RESOURCES_DIR,
    'pyproject',
    'imbue',
    'minds',
    'config',
    'envs',
    '_bundled'
  );
  fs.mkdirSync(packagedBundledDir, { recursive: true });
  fs.copyFileSync(resolvedConfig, path.join(packagedBundledDir, 'client.toml'));
  fs.writeFileSync(path.join(packagedBundledDir, 'root_name'), rootNameBundle + '\n');
  console.log(`Staged bundled config for packaged runtime at ${packagedBundledDir}`);
}

/**
 * Write the shared payload's `pyproject/pyproject.toml` and regenerate
 * `uv.lock` beside it (shipped as `<resources>/pyproject/`).
 *
 * Starts from `electron/pyproject/pyproject.toml` (the dev-time pyproject),
 * replaces `[tool.uv.sources]` with entries pointing at the bundled wheels,
 * and then runs `uv lock` in-place so the lockfile matches the rewritten
 * pyproject. This re-resolves PyPI deps from scratch, which is fine -- they're
 * the same deps, just locked against the new workspace source definitions.
 */
function stageRuntimePyproject(wheelByPackage) {
  const srcDir = path.join(ROOT, 'electron', 'pyproject');
  const destDir = path.join(SHARED_RESOURCES_DIR, 'pyproject');
  fs.mkdirSync(destDir, { recursive: true });

  const pyprojectSrc = path.join(srcDir, 'pyproject.toml');
  let content = fs.readFileSync(pyprojectSrc, 'utf-8');

  const sourceLines = ['[tool.uv.sources]'];
  for (const [name, whlFile] of Object.entries(wheelByPackage)) {
    sourceLines.push(`${name} = { path = "../wheels/${whlFile}" }`);
  }
  const newSources = sourceLines.join('\n') + '\n';

  // Anchor at start-of-line so the literal "[tool.uv.sources]" substring
  // inside the file-level docstring (a comment that names the section) is
  // not mistaken for the section header itself.
  const sectionRe = /^\[tool\.uv\.sources\][^\[]*/m;
  if (sectionRe.test(content)) {
    content = content.replace(sectionRe, newSources);
  } else {
    content = content.trimEnd() + '\n\n' + newSources;
  }
  fs.writeFileSync(path.join(destDir, 'pyproject.toml'), content);
  console.log(`Staged pyproject.toml at ${destDir}`);

  // Regenerate the lockfile against the rewritten pyproject. This is simpler
  // and more robust than string-surgery on the dev-time uv.lock: uv emits the
  // exact right shape for wheel-path sources itself.
  execSync('uv lock', { cwd: destDir, stdio: 'inherit' });
  console.log(`Regenerated uv.lock at ${destDir}`);
}

/**
 * Copy the shared payload into a target tree. A name present on both sides
 * would be a tool directory shadowing part of the payload, so it is an error
 * rather than an overwrite.
 */
function copySharedPayloadInto(targetDir) {
  for (const entry of fs.readdirSync(SHARED_RESOURCES_DIR)) {
    const destination = path.join(targetDir, entry);
    if (fs.existsSync(destination)) {
      throw new Error(`${entry} is staged both as a tool under ${targetDir} and in the shared payload`);
    }
    fs.cpSync(path.join(SHARED_RESOURCES_DIR, entry), destination, { recursive: true });
  }
  console.log(`Copied the shared payload into ${targetDir}`);
}

async function main() {
  console.log('Building Imbue Studio desktop app...\n');

  // Clean resources directory
  if (fs.existsSync(RESOURCES_DIR)) {
    fs.rmSync(RESOURCES_DIR, { recursive: true });
  }
  fs.mkdirSync(SHARED_RESOURCES_DIR, { recursive: true });

  buildDoorway();
  bundleLatchkey();
  bundleDoorway();
  const wheelByPackage = buildWorkspaceWheels();
  stageRuntimePyproject(wheelByPackage);
  bundleClientConfig();
  bakeBuildInfo();

  // The only staging whose output reaches the packaged app: one tree per
  // shipped target, its native tools checked against the target's executable
  // format before the shared payload is copied in beside them.
  for (const target of SHIPPED_TARGETS) {
    const targetDir = path.join(ROOT, stagedTargetPath(target));
    fs.mkdirSync(targetDir, { recursive: true });
    await downloadBinaries(targetDir, target);
    assertStagedExecutablesMatchTarget(targetDir, target);
    copySharedPayloadInto(targetDir);
  }
  // Only the target trees are uploaded; the staging copy would otherwise be
  // counted against the upload budget below.
  fs.rmSync(SHARED_RESOURCES_DIR, { recursive: true });

  // Fail at build time -- not tens of cloud-build minutes later at ToDesktop
  // upload time -- if the app-source upload would blow todesktop.js's
  // uploadSizeLimit.
  const todesktopConfig = require(path.join(ROOT, 'todesktop.js'));
  const { appFilesBytes, extraBytes, totalBytes } = assertUploadFitsToDesktopLimit(ROOT, todesktopConfig);
  console.log(
    `estimated ToDesktop upload: ${(totalBytes / 1e6).toFixed(1)}MB ` +
    `(app files ${(appFilesBytes / 1e6).toFixed(1)}MB + extraResources/icon ${(extraBytes / 1e6).toFixed(1)}MB) ` +
    `against the ${todesktopConfig.uploadSizeLimit}MB limit`,
  );
  // Separately: the shipped payload must stay symlink-free so downstream
  // symlink-dereferencing copiers (electron-builder's extraResources copy)
  // cannot balloon the final app.
  assertTreeFitsUploadBudget(RESOURCES_DIR, {
    uploadSizeLimitMb: todesktopConfig.uploadSizeLimit,
    label: 'resources/',
  });

  console.log('\nBuild complete!');
  console.log(`Resources directory: ${RESOURCES_DIR}`);
}

main().catch((err) => {
  console.error('Build failed:', err);
  process.exit(1);
});
