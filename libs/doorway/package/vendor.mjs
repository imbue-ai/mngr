// What a package carries that this project does not hold: Node.js, the
// production dependencies, the two curl programs and the latchkey plugins.
//
// Each is kept in the vendor directory under a path that names its pin, so a
// directory that exists is that pin's content, whole: `fetchVendor` fills one
// beside its place and renames it in. Putting a package together reads the
// directory and reaches no network.
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';

/** What each Debian architecture is called by the things a package is made of. */
export const ARCHITECTURES = {
  amd64: {
    nodePlatform: 'linux-x64',
    curlTriple: 'x86_64-unknown-linux-musl',
    pnpmCpu: 'x64',
    elfMachine: 62,
  },
  arm64: {
    nodePlatform: 'linux-arm64',
    curlTriple: 'aarch64-unknown-linux-musl',
    pnpmCpu: 'arm64',
    elfMachine: 183,
  },
};

export const NODE_PROGRAM_PATH = 'bin/node';
export const CURL_PROGRAM_NAMES = ['latchkey-curl-router', 'curl-impersonate'];

const LOCKFILE_DIGEST_LENGTH = 16;
const DOWNLOAD_ATTEMPTS = 3;

function findBuild(builds, key, value, what) {
  const build = builds.find((candidate) => candidate[key] === value);
  if (build === undefined) {
    throw new Error(`pins.json names no ${what} for ${value}.`);
  }
  return build;
}

/**
 * Where the vendor directory holds each thing a package of one architecture
 * carries. The lockfile fixes every production dependency, so its digest names
 * the `node_modules` installed from it.
 */
export function vendorLayout({ vendorDirectory, pins, lockfileText, architecture }) {
  const names = ARCHITECTURES[architecture];
  if (names === undefined) {
    throw new Error(`${architecture} is not an architecture the package is built for.`);
  }
  // Each is looked up here, so a pin that is missing fails before anything is fetched or packaged.
  findBuild(pins.node.builds, 'platform', names.nodePlatform, 'Node.js build');
  findBuild(pins.curl_shims.builds, 'triple', names.curlTriple, 'curl build');
  const lockfileDigest = createHash('sha256').update(lockfileText).digest('hex').slice(0, LOCKFILE_DIGEST_LENGTH);
  return {
    nodeDirectory: join(vendorDirectory, 'node', pins.node.version, architecture),
    curlDirectory: join(vendorDirectory, 'curl-shims', pins.curl_shims.version, architecture),
    nodeModulesDirectory: join(vendorDirectory, 'node_modules', lockfileDigest, architecture),
    pluginDirectories: new Map(
      pins.plugins.map((plugin) => [plugin.name, join(vendorDirectory, 'plugins', plugin.name, plugin.commit)])
    ),
  };
}

/** Fill a directory beside its place and rename it in, so one that exists is whole. */
function fillDirectory(directory, fill) {
  if (existsSync(directory)) {
    return;
  }
  mkdirSync(dirname(directory), { recursive: true });
  const staging = `${directory}.fetching.${String(process.pid)}`;
  rmSync(staging, { recursive: true, force: true });
  mkdirSync(staging);
  try {
    fill(staging);
    renameSync(staging, directory);
  } finally {
    rmSync(staging, { recursive: true, force: true });
  }
}

async function download(url) {
  let lastError = null;
  for (let attempt = 0; attempt < DOWNLOAD_ATTEMPTS; attempt += 1) {
    try {
      const response = await fetch(url, { redirect: 'follow' });
      if (!response.ok) {
        throw new Error(`${url} answered ${String(response.status)}.`);
      }
      return Buffer.from(await response.arrayBuffer());
    } catch (error) {
      lastError = error;
    }
  }
  throw new Error(`Could not download ${url}.`, { cause: lastError });
}

/** A pinned archive, downloaded to a file and held to its digest before anything reads it. */
async function downloadPinnedArchive(url, sha256, scratchDirectory) {
  const archive = await download(url);
  const digest = createHash('sha256').update(archive).digest('hex');
  if (digest !== sha256) {
    throw new Error(`${url} has the SHA-256 ${digest}, and pins.json names ${sha256}.`);
  }
  const archivePath = join(scratchDirectory, 'archive.tar.gz');
  writeFileSync(archivePath, archive);
  return archivePath;
}

async function withScratchDirectory(use) {
  const scratchDirectory = mkdtempSync(join(tmpdir(), 'imbue-doorway-package-'));
  try {
    return await use(scratchDirectory);
  } finally {
    rmSync(scratchDirectory, { recursive: true, force: true });
  }
}

/** Run a program whose output is this build's progress, which goes where its errors go. */
function run(program, programArguments, options = {}) {
  execFileSync(program, programArguments, { stdio: ['ignore', 2, 2], ...options });
}

/** The `node` program of the official build, and the licence it is distributed under. */
async function fetchNode(pins, names, directory) {
  if (existsSync(directory)) {
    return;
  }
  const build = findBuild(pins.node.builds, 'platform', names.nodePlatform, 'Node.js build');
  const release = `node-v${pins.node.version}-${build.platform}`;
  await withScratchDirectory(async (scratchDirectory) => {
    const archivePath = await downloadPinnedArchive(
      `https://nodejs.org/dist/v${pins.node.version}/${release}.tar.gz`,
      build.sha256,
      scratchDirectory
    );
    fillDirectory(directory, (staging) => {
      run('tar', [
        '-xzf',
        archivePath,
        '-C',
        staging,
        '--strip-components=1',
        `${release}/${NODE_PROGRAM_PATH}`,
        `${release}/LICENSE`,
      ]);
    });
  });
}

/** The curl router and the curl it fronts, with the notices their release carries. */
async function fetchCurlShims(pins, names, directory) {
  if (existsSync(directory)) {
    return;
  }
  const build = findBuild(pins.curl_shims.builds, 'triple', names.curlTriple, 'curl build');
  const { repository, version } = pins.curl_shims;
  await withScratchDirectory(async (scratchDirectory) => {
    const archivePath = await downloadPinnedArchive(
      `https://github.com/${repository}/releases/download/${version}/latchkey-curl-shims-${build.triple}.tar.gz`,
      build.sha256,
      scratchDirectory
    );
    fillDirectory(directory, (staging) => {
      run('tar', ['-xzf', archivePath, '-C', staging, '--strip-components=1']);
    });
  });
}

/**
 * The production dependencies, as the lockfile fixes them, for Linux, glibc
 * and one processor, every package in a directory of its own with no link
 * between them. Installed in a directory outside the project, from copies of
 * its files, so the project's own `node_modules` is not touched.
 */
function fetchNodeModules(projectDirectory, names, directory) {
  if (existsSync(directory)) {
    return;
  }
  const staging = mkdtempSync(join(tmpdir(), 'imbue-doorway-node-modules-'));
  try {
    const packageJson = JSON.parse(readFileSync(join(projectDirectory, 'package.json'), 'utf-8'));
    packageJson.pnpm = {
      ...packageJson.pnpm,
      supportedArchitectures: { os: ['linux'], cpu: [names.pnpmCpu], libc: ['glibc'] },
    };
    writeFileSync(join(staging, 'package.json'), JSON.stringify(packageJson, null, 2));
    for (const name of ['pnpm-lock.yaml', 'pnpm-workspace.yaml']) {
      writeFileSync(join(staging, name), readFileSync(join(projectDirectory, name)));
    }
    // A frozen install fails when the lockfile would change, and checks every package against the lockfile's hash.
    run(
      'pnpm',
      ['install', '--prod', '--frozen-lockfile', '--ignore-scripts', '--config.node-linker=hoisted'],
      { cwd: staging }
    );
    const installed = join(staging, 'node_modules');
    // What pnpm keeps for itself, and the links to each package's commands, which nothing on a machine runs.
    for (const name of readdirSync(installed)) {
      if (name.startsWith('.')) {
        rmSync(join(installed, name), { recursive: true });
      }
    }
    fillDirectory(directory, (vendorStaging) => {
      cpSync(installed, vendorStaging, { recursive: true, verbatimSymlinks: true });
    });
  } finally {
    rmSync(staging, { recursive: true, force: true });
  }
}

/** One plugin's files at its pinned commit, whose id is a digest of them. */
function fetchPlugin(plugin, directory) {
  fillDirectory(directory, (staging) => {
    // Variables that point git at a repository, as a hook's do, would point it away from this one.
    const environment = Object.fromEntries(Object.entries(process.env).filter(([name]) => !name.startsWith('GIT_')));
    const git = (...gitArguments) => {
      run('git', ['-C', staging, '-c', 'core.autocrlf=false', ...gitArguments], {
        env: { ...environment, GIT_TERMINAL_PROMPT: '0' },
      });
    };
    git('init', '--quiet');
    git('fetch', '--quiet', '--depth', '1', `https://github.com/${plugin.repository}.git`, plugin.commit);
    git('checkout', '--quiet', '--detach', plugin.commit);
    rmSync(join(staging, '.git'), { recursive: true });
  });
}

/** Fetch whatever the vendor directory does not hold yet of what the given architectures' packages carry. */
export async function fetchVendor({ projectDirectory, vendorDirectory, pins, lockfileText, architectures }) {
  for (const architecture of architectures) {
    const layout = vendorLayout({ vendorDirectory, pins, lockfileText, architecture });
    const names = ARCHITECTURES[architecture];
    await fetchNode(pins, names, layout.nodeDirectory);
    await fetchCurlShims(pins, names, layout.curlDirectory);
    fetchNodeModules(projectDirectory, names, layout.nodeModulesDirectory);
    for (const plugin of pins.plugins) {
      fetchPlugin(plugin, layout.pluginDirectories.get(plugin.name));
    }
  }
}
