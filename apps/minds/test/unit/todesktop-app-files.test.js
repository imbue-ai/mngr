// What the ToDesktop upload carries under `app/` is what the builder packs into
// app.asar. These tests run the pinned ToDesktop CLI's own dry run over the
// files a checkout holds and hold its selection to what the packaged app
// loads: every file the main process can reach is packed, and nothing else --
// no tests, docs or Python sources, which the backend runs from the wheels in
// the resources payload instead. They also hold scripts/build.js's upload
// check, which runs the same dry run, to uploadSizeLimit.

const { test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

const { extraFileEntries } = require('../../scripts/download-binaries.js');
const { assertUploadFitsToDesktopLimit, runToDesktopDryRun } = require('../../scripts/todesktop-dry-run.js');
const todesktopConfig = require('../../todesktop.js');

const APP_ROOT = path.resolve(__dirname, '..', '..');

// What ToDesktop's build agent installs the app's dependencies from: the
// manifest and lockfile, and pnpm's, npm's and nvm's settings.
const INSTALL_INPUTS = new Set(['package.json', 'pnpm-lock.yaml', 'pnpm-workspace.yaml', '.npmrc', '.nvmrc']);

// The main process names some assets by computed file names (the tray icon of
// each state), which no static scan can follow.
const ASSETS_PREFIX = 'electron/assets/';

let stageDir;
let packedFiles;

/**
 * Copy what a clean checkout of apps/minds holds -- the tracked files, plus
 * untracked ones git does not ignore -- into a scratch directory, and add what
 * scripts/build.js generates there before every upload.
 *
 * The working tree itself also holds ignored build output and a developer's
 * own files, which differ from one machine to the next.
 */
function stageCheckout() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'minds-app-files-'));
  const listed = execFileSync('git', ['ls-files', '-z', '--cached', '--others', '--exclude-standard'], {
    cwd: APP_ROOT,
    encoding: 'utf8',
  });
  for (const relativePath of listed.split('\0').filter(Boolean)) {
    const source = path.join(APP_ROOT, relativePath);
    if (!fs.existsSync(source)) continue;
    const destination = path.join(dir, relativePath);
    fs.mkdirSync(path.dirname(destination), { recursive: true });
    if (fs.lstatSync(source).isSymbolicLink()) {
      fs.symlinkSync(fs.readlinkSync(source), destination);
    } else {
      fs.copyFileSync(source, destination);
    }
  }
  fs.writeFileSync(path.join(dir, 'electron', 'build-info.json'), '{"gitSha":"staged"}\n');
  // The CLI refuses a config whose extraResources sources are missing. Each
  // holds a file, as a built tree's does, so an appFiles glob that reaches into
  // one shows in the selection.
  for (const { from } of extraFileEntries(todesktopConfig)) {
    fs.mkdirSync(path.join(dir, from), { recursive: true });
    fs.writeFileSync(path.join(dir, from, 'staged-tool'), '');
  }
  return dir;
}

function isFile(filePath) {
  return fs.existsSync(filePath) && fs.statSync(filePath).isFile();
}

function resolveRelativeModule(fromDir, specifier) {
  const base = path.resolve(fromDir, specifier);
  const candidate = [base, `${base}.js`, `${base}.json`, path.join(base, 'index.js')].find(isFile);
  if (!candidate) throw new Error(`require('${specifier}') in ${fromDir} resolves to no file`);
  return candidate;
}

/**
 * Every file under `appRoot` the packaged app loads, found from package.json's
 * `main` by following relative `require`s, literal `path.join(__dirname, ...)`
 * paths that name a file, and the relative `src`/`href`s of local pages.
 */
function loadedFiles(appRoot) {
  const manifestPath = path.join(appRoot, 'package.json');
  const seen = new Set([manifestPath]);
  const pending = [path.join(appRoot, JSON.parse(fs.readFileSync(manifestPath, 'utf8')).main)];
  while (pending.length > 0) {
    const file = pending.pop();
    if (seen.has(file)) continue;
    seen.add(file);
    const dir = path.dirname(file);
    const text = fs.readFileSync(file, 'utf8');
    if (file.endsWith('.js')) {
      for (const [, specifier] of text.matchAll(/require\(\s*['"](\.\.?\/[^'"]+)['"]\s*\)/g)) {
        pending.push(resolveRelativeModule(dir, specifier));
      }
      for (const [, literalArgs] of text.matchAll(/path\.join\(\s*__dirname((?:\s*,\s*'[^']*')+)\s*\)/g)) {
        const target = path.join(dir, ...[...literalArgs.matchAll(/'([^']*)'/g)].map(([, part]) => part));
        if (isFile(target)) pending.push(target);
      }
    } else if (file.endsWith('.html')) {
      for (const [, reference] of text.matchAll(/\b(?:src|href)="([^"#:]+)"/g)) {
        const target = path.join(dir, reference);
        if (isFile(target)) pending.push(target);
      }
    }
  }
  return new Set([...seen].map((file) => path.relative(appRoot, file).split(path.sep).join('/')));
}

function describeSample(paths) {
  const sorted = [...paths].sort();
  const shown = sorted.slice(0, 25).join('\n  ');
  return sorted.length > 25 ? `${shown}\n  ... and ${sorted.length - 25} more` : shown;
}

before(() => {
  stageDir = stageCheckout();
  packedFiles = runToDesktopDryRun(stageDir)
    .archive.files.filter((file) => file.origin === 'appFiles')
    .map((file) => path.posix.relative('app', file.path));
});

after(() => {
  if (stageDir) fs.rmSync(stageDir, { recursive: true, force: true });
});

test('every file the packaged app loads is packed into app.asar', () => {
  const packed = new Set(packedFiles);
  const missing = [...loadedFiles(stageDir)].filter((file) => !packed.has(file));
  assert.deepEqual(
    missing,
    [],
    `todesktop.js appFiles leaves out files the app loads:\n  ${describeSample(missing)}`,
  );
});

test('nothing the packaged app does not load is packed into app.asar', () => {
  const loaded = loadedFiles(stageDir);
  const unneeded = packedFiles.filter(
    (file) => !loaded.has(file) && !INSTALL_INPUTS.has(file) && !file.startsWith(ASSETS_PREFIX),
  );
  assert.deepEqual(
    unneeded,
    [],
    'todesktop.js appFiles packs files this test found nothing loading. Leave out of appFiles any the app ' +
      'never loads (tests, docs, dev-only sources). Keep any the app does load, and teach loadedFiles() how ' +
      `it is loaded:\n  ${describeSample(unneeded)}`,
  );
});

test('the build passes an upload under uploadSizeLimit and fails one over it, stating its size and the limit', () => {
  const { sourceBytes, uploadSizeLimitBytes } = assertUploadFitsToDesktopLimit(stageDir);
  assert.ok(sourceBytes > 0 && sourceBytes < uploadSizeLimitBytes, `${sourceBytes} of ${uploadSizeLimitBytes} bytes`);

  const configPath = path.join(stageDir, 'todesktop.js');
  const config = fs.readFileSync(configPath, 'utf8');
  fs.writeFileSync(configPath, `${config}\nmodule.exports.uploadSizeLimit = 0.5;\n`);
  try {
    assert.throws(() => assertUploadFitsToDesktopLimit(stageDir), /larger than 0\.5MB\. Your app is \d+\.\dMB\./);
  } finally {
    fs.writeFileSync(configPath, config);
  }
});
