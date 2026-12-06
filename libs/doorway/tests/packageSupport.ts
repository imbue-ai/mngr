import { execFileSync, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { afterAll, expect } from 'vitest';

import { MACHINE_POLICY_FORMAT_VERSION } from '../src/policy/policyFile.js';
import { makeTemporaryDirectory } from './support.js';

export const PROJECT_DIRECTORY = join(dirname(fileURLToPath(import.meta.url)), '..');
export const PACKAGE_DIRECTORY = join(PROJECT_DIRECTORY, 'package');
export const BUILD_SCRIPT = join(PACKAGE_DIRECTORY, 'build.mjs');

export const ARCHITECTURES = ['amd64', 'arm64'] as const;
export type Architecture = (typeof ARCHITECTURES)[number];

/** The machine an ELF file names for each architecture, at byte 18 of its header. */
const ELF_MACHINE: Readonly<Record<Architecture, number>> = { amd64: 62, arm64: 183 };

export const INSTALL_DIRECTORY = 'usr/lib/imbue-doorway';
export const UPDATER_PATH = `./${INSTALL_DIRECTORY}/libexec/update`;
export const PLUGIN_COMMIT_STAMP_FILENAME = '.mngr-latchkey-commit';
/** A path no tar header holds whole, which the archive writes the long way. */
export const LONG_MODULE_PATH = `deep/${'a-directory-with-a-long-name/'.repeat(9)}module.js`;

/** What the installer writes for apt: the entry that names the doorway's repository, and the key of the dev one. */
export const APT_SOURCES_FILE = '/etc/apt/sources.list.d/imbue-doorway.sources';
export const DEV_KEYRING_FILE = '/etc/apt/keyrings/imbue-doorway-dev.asc';
/** Where a machine keeps the stamp of its policy's format, which the preinst and the installer both read. */
export const MACHINE_POLICY_FORMAT_FILE = '/root/.latchkey/permissions-format-version';
/** What that file holds for a policy in a format the doorway knows: nothing, or a format up to the one it writes. */
export const KNOWN_POLICY_FORMAT_STAMPS: readonly string[] = [
  '',
  ...Array.from({ length: MACHINE_POLICY_FORMAT_VERSION + 1 }, (_, format) => `${String(format)}\n`),
];
/** What it holds for a policy in a later format, the last of them a number the shell cannot compare. */
export const UNKNOWN_POLICY_FORMAT_STAMPS: readonly string[] = [
  `${String(MACHINE_POLICY_FORMAT_VERSION + 1)}\n`,
  `${String(MACHINE_POLICY_FORMAT_VERSION + 2)}\n`,
  '99999999999999999999999999\n',
];
/** Stamps that are no whole number. */
export const MALFORMED_POLICY_FORMAT_STAMPS: readonly string[] = ['two\n', '1.5\n', '-1\n', '1 2\n', ' \n'];

/** What the stand-ins for apt say the doorway's package depends on, where a test says nothing else. */
export const USUAL_DEPENDENCIES = 'curl, ca-certificates, nftables';
/** A plan of apt's that installs one package the doorway depends on and upgrades another. */
export const PLAN_THAT_INSTALLS =
  'Inst libnftables1 (1.1.3-1 Debian:13.8/stable [amd64])\n' +
  'Inst nftables [1.0.6-2] (1.1.3-1 Debian:13.8/stable [amd64])\n' +
  'Conf libnftables1 (1.1.3-1 Debian:13.8/stable [amd64])\n' +
  'Conf nftables (1.1.3-1 Debian:13.8/stable [amd64])\n';
/** A package of each name the installer and the updater let no plan of apt's remove. */
export const PACKAGES_NO_PLAN_MAY_REMOVE: readonly string[] = [
  'docker-ce',
  'docker-ce-cli',
  'docker.io',
  'containerd.io',
  'containerd',
  'openssh-server',
  'linux-image-cloud-amd64',
];

export interface Pins {
  readonly node: { readonly version: string; readonly builds: readonly { platform: string; sha256: string }[] };
  readonly curl_shims: {
    readonly repository: string;
    readonly version: string;
    readonly builds: readonly { triple: string; sha256: string }[];
  };
  readonly plugins: readonly { name: string; repository: string; commit: string }[];
}

export function readPins(projectDirectory: string = PROJECT_DIRECTORY): Pins {
  return JSON.parse(readFileSync(join(projectDirectory, 'package', 'pins.json'), 'utf-8')) as Pins;
}

/** Whether a program is there to be run, which decides whether a test of what runs it can be. */
export function isProgramAvailable(name: string): boolean {
  return spawnSync('sh', ['-c', `command -v ${name}`], { stdio: 'ignore' }).status === 0;
}

/** The shell the package's scripts are checked and run with: the one a machine has, where this computer has it. */
export const POSIX_SHELL = isProgramAvailable('dash') ? 'dash' : 'sh';

/** The bytes of a compiled program for one architecture, as far as its header goes. */
export function standInProgram(architecture: Architecture, label: string): Buffer {
  const header = Buffer.alloc(64);
  Buffer.from([0x7f, 0x45, 0x4c, 0x46, 2, 1, 1]).copy(header);
  header.writeUInt16LE(ELF_MACHINE[architecture], 18);
  return Buffer.concat([header, Buffer.from(label, 'utf-8')]);
}

/** The machine the header of a compiled program names. */
export function elfMachineOf(program: Buffer): number {
  expect(program.subarray(0, 4)).toEqual(Buffer.from([0x7f, 0x45, 0x4c, 0x46]));
  return program.readUInt16LE(18);
}

export function elfMachineFor(architecture: Architecture): number {
  return ELF_MACHINE[architecture];
}

/** Write a file and the directories above it, with the mode given when one is. */
export function writeFileAt(path: string, content: string | Buffer, mode?: number): void {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, content);
  if (mode !== undefined) {
    chmodSync(path, mode);
  }
}

export interface VendorLayout {
  readonly nodeDirectory: string;
  readonly curlDirectory: string;
  readonly nodeModulesDirectory: string;
  readonly pluginDirectoryOf: (name: string) => string;
}

/** Where the build reads each thing a package carries from, under a vendor directory (package/vendor.mjs). */
export function vendorLayoutOf(
  vendorDirectory: string,
  architecture: Architecture,
  projectDirectory: string = PROJECT_DIRECTORY
): VendorLayout {
  const pins = readPins(projectDirectory);
  const lockfileDigest = createHash('sha256')
    .update(readFileSync(join(projectDirectory, 'pnpm-lock.yaml')))
    .digest('hex')
    .slice(0, 16);
  return {
    nodeDirectory: join(vendorDirectory, 'node', pins.node.version, architecture),
    curlDirectory: join(vendorDirectory, 'curl-shims', pins.curl_shims.version, architecture),
    nodeModulesDirectory: join(vendorDirectory, 'node_modules', lockfileDigest, architecture),
    pluginDirectoryOf: (name) => {
      const plugin = pins.plugins.find((candidate) => candidate.name === name);
      if (plugin === undefined) {
        throw new Error(`pins.json names no plugin ${name}.`);
      }
      return join(vendorDirectory, 'plugins', name, plugin.commit);
    },
  };
}

/**
 * Fill a vendor directory with a stand-in for everything a package of the
 * given architectures carries, so that a build over it reaches no network.
 */
export function writeStandInVendor(
  vendorDirectory: string,
  architectures: readonly Architecture[] = ARCHITECTURES,
  projectDirectory: string = PROJECT_DIRECTORY
): void {
  for (const architecture of architectures) {
    const layout = vendorLayoutOf(vendorDirectory, architecture, projectDirectory);
    writeFileAt(join(layout.nodeDirectory, 'bin', 'node'), standInProgram(architecture, 'node'));
    writeFileAt(join(layout.nodeDirectory, 'LICENSE'), 'The licence of Node.js.\n');
    writeFileAt(join(layout.curlDirectory, 'latchkey-curl-router'), standInProgram(architecture, 'router'));
    writeFileAt(join(layout.curlDirectory, 'curl-impersonate'), standInProgram(architecture, 'impersonate'));
    writeFileAt(join(layout.curlDirectory, 'LICENSE-curl'), 'The licence of curl.\n');
    writeFileAt(join(layout.nodeModulesDirectory, 'latchkey', 'package.json'), '{"name":"latchkey"}\n');
    writeFileAt(join(layout.nodeModulesDirectory, '@hpke', 'core', 'package.json'), '{"name":"@hpke/core"}\n');
    writeFileAt(join(layout.nodeModulesDirectory, 'latchkey', 'cli.js'), '#!/usr/bin/env node\n');
    writeFileAt(join(layout.nodeModulesDirectory, LONG_MODULE_PATH), 'export {};\n');
    for (const plugin of readPins(projectDirectory).plugins) {
      writeFileAt(join(layout.pluginDirectoryOf(plugin.name), 'dist', 'index.js'), `// ${plugin.name}\n`);
    }
  }
}

export interface LocalPackage {
  readonly filename: string;
  readonly version: string;
}

export interface Manifest {
  readonly installer_filename: string;
  readonly machine_generation: number;
  readonly known_policy_format: number;
  readonly local_packages: Readonly<Partial<Record<Architecture, LocalPackage>>>;
}

export interface BuiltPackage {
  readonly outputDirectory: string;
  readonly manifest: Manifest;
}

export interface BuildOptions {
  readonly mainSource?: string;
  /** The directory the build's stand-ins and its output go under: one of the test's own when none is given. */
  readonly workDirectory?: string;
  readonly outputDirectory?: string;
  readonly buildScript?: string;
  readonly vendorDirectory?: string;
  readonly architectures?: readonly Architecture[];
  readonly extraArguments?: readonly string[];
  /**
   * The time of the commit a development build is made from, in seconds,
   * which the build is given in its environment. With null it is given none,
   * and reads the time from git.
   */
  readonly commitTimeSeconds?: number | null;
}

export const USUAL_MAIN_SOURCE = '#!/usr/bin/env node\n';
export const USUAL_COMMIT_TIME_SECONDS = Date.UTC(2026, 11, 1, 10, 15, 0) / 1000;

/** A stand-in for the doorway's built JavaScript, under the directory given. */
export function writeStandInDist(
  mainSource: string = USUAL_MAIN_SOURCE,
  workDirectory: string = makeTemporaryDirectory()
): string {
  const distDirectory = join(workDirectory, 'dist');
  writeFileAt(join(distDirectory, 'main.js'), mainSource);
  writeFileAt(join(distDirectory, 'documents', 'document.js'), 'export {};\n');
  return distDirectory;
}

/**
 * Put packages together over stand-ins for the built JavaScript and for
 * everything the vendor directory holds, with no network.
 */
export function buildPackage(options: BuildOptions = {}): BuiltPackage {
  const architectures = options.architectures ?? ['amd64'];
  const workDirectory = options.workDirectory ?? makeTemporaryDirectory();
  const outputDirectory = options.outputDirectory ?? join(workDirectory, 'out');
  const buildScript = options.buildScript ?? BUILD_SCRIPT;
  let vendorDirectory = options.vendorDirectory;
  if (vendorDirectory === undefined) {
    vendorDirectory = join(workDirectory, 'vendor');
    writeStandInVendor(vendorDirectory, architectures, join(dirname(buildScript), '..'));
  }
  const environment = { ...process.env };
  if (options.commitTimeSeconds === null) {
    delete environment['SOURCE_DATE_EPOCH'];
  } else {
    environment['SOURCE_DATE_EPOCH'] = String(options.commitTimeSeconds ?? USUAL_COMMIT_TIME_SECONDS);
  }
  // What a build that fails says is in the error this throws, and nowhere else.
  execFileSync(
    'node',
    [
      buildScript,
      '--offline',
      '--dist',
      writeStandInDist(options.mainSource, workDirectory),
      '--output',
      outputDirectory,
      '--vendor',
      vendorDirectory,
      ...architectures.flatMap((architecture) => ['--arch', architecture]),
      ...(options.extraArguments ?? []),
    ],
    { stdio: ['ignore', 'pipe', 'pipe'], env: environment }
  );
  const manifest = JSON.parse(readFileSync(join(outputDirectory, 'manifest.json'), 'utf-8')) as Manifest;
  return { outputDirectory, manifest };
}

/** The package a build wrote for one architecture. */
export function localPackageOf(built: BuiltPackage, architecture: Architecture = 'amd64'): LocalPackage {
  const localPackage = built.manifest.local_packages[architecture];
  if (localPackage === undefined) {
    throw new Error(`The build wrote no package for ${architecture}.`);
  }
  return localPackage;
}

/** The members of an `ar` archive, by name. */
function readArchiveMembers(archive: Buffer): Map<string, Buffer> {
  expect(archive.subarray(0, 8).toString('ascii')).toBe('!<arch>\n');
  const members = new Map<string, Buffer>();
  let offset = 8;
  while (offset < archive.length) {
    const name = archive
      .subarray(offset, offset + 16)
      .toString('ascii')
      .trim();
    const size = Number(
      archive
        .subarray(offset + 48, offset + 58)
        .toString('ascii')
        .trim()
    );
    members.set(name, archive.subarray(offset + 60, offset + 60 + size));
    offset += 60 + size + (size % 2);
  }
  return members;
}

export type ArchivedFiles = Map<string, { content: Buffer; mode: number }>;

/** The mode a listing's permissions spell: `-rwxr-xr-x` is 0o755. */
function modeOfListing(permissions: string): number {
  let mode = 0;
  for (const character of permissions.slice(1, 10)) {
    mode = (mode << 1) | (character === '-' ? 0 : 1);
  }
  return mode;
}

/** The files of a gzipped tar, by path, with each file's mode, unpacked into a directory that is empty. */
function readTarGz(archive: Buffer, unpackDirectory: string): ArchivedFiles {
  mkdirSync(unpackDirectory, { recursive: true });
  const archivePath = `${unpackDirectory}.tar.gz`;
  writeFileSync(archivePath, archive);
  execFileSync('tar', ['-xzf', archivePath, '-C', unpackDirectory]);
  const files: ArchivedFiles = new Map();
  const listing = execFileSync('tar', ['-tvzf', archivePath]).toString('utf-8');
  for (const line of listing.split('\n')) {
    const fields = line.trim().split(/\s+/);
    const path = fields.at(-1);
    if (path === undefined || !line.startsWith('-')) {
      continue;
    }
    files.set(path, { content: readFileSync(join(unpackDirectory, path)), mode: modeOfListing(fields[0]!) });
  }
  return files;
}

export interface UnpackedPackage {
  readonly members: Map<string, Buffer>;
  readonly controlFiles: ArchivedFiles;
  readonly dataFiles: ArchivedFiles;
}

/** The Debian archive a build wrote, opened: its members, and the files of its two inner archives. */
export function unpackPackage(
  built: BuiltPackage,
  architecture: Architecture = 'amd64',
  workDirectory: string = makeTemporaryDirectory()
): UnpackedPackage {
  const { filename } = localPackageOf(built, architecture);
  const members = readArchiveMembers(readFileSync(join(built.outputDirectory, filename)));
  return {
    members,
    controlFiles: readTarGz(members.get('control.tar.gz')!, join(workDirectory, `control-${architecture}`)),
    dataFiles: readTarGz(members.get('data.tar.gz')!, join(workDirectory, `data-${architecture}`)),
  };
}

export interface UsualPackage extends UnpackedPackage {
  readonly built: BuiltPackage;
}

let usualPackage: UsualPackage | null = null;
let usualPackageDirectory: string | null = null;

afterAll(() => {
  if (usualPackageDirectory !== null) {
    rmSync(usualPackageDirectory, { recursive: true, force: true });
  }
  usualPackage = null;
  usualPackageDirectory = null;
});

/**
 * The package most tests look at, for amd64, built and opened once for a file
 * of tests: none of them changes it.
 */
export function readUsualPackage(): UsualPackage {
  if (usualPackage === null) {
    usualPackageDirectory = mkdtempSync(join(tmpdir(), 'doorway-usual-package-'));
    const built = buildPackage({ workDirectory: usualPackageDirectory });
    usualPackage = { built, ...unpackPackage(built, 'amd64', usualPackageDirectory) };
  }
  return usualPackage;
}

export function textOf(files: ArchivedFiles, path: string): string {
  const file = files.get(path);
  if (file === undefined) {
    throw new Error(`The archive holds no ${path}.`);
  }
  return file.content.toString('utf-8');
}

/** The installer a build wrote. */
export function installerOf(built: BuiltPackage): string {
  return readFileSync(join(built.outputDirectory, built.manifest.installer_filename), 'utf-8');
}

/**
 * A script's text with every path of the machine it names moved under
 * `root`, which stands for the machine's root: `/etc/x` becomes
 * `<root>/etc/x`. Throws for a script that would still name a path of the
 * machine, which here would be this computer's own.
 */
export function relocateScript(script: string, root: string): string {
  const relocated = script.replace(/(?<![\w.:/$-])\/(etc|usr|root|var|run)\//g, `${root}/$1/`);
  // The scratch root may itself be under one of these, as a temporary directory of macOS is.
  if (/(^|[\s'"=])\/(etc|usr|root|var|run)\//m.test(relocated.replaceAll(root, 'ROOT'))) {
    throw new Error('The script names a path of the machine that was not moved under the scratch root.');
  }
  return relocated;
}

export interface ScriptResult {
  readonly status: number;
  readonly stdout: string;
  readonly stderr: string;
}

/** Run a shell script's text to its end, with the environment given and nothing of this process's but its PATH. */
export function runShell(
  script: string,
  environment: Readonly<Record<string, string>> = {},
  shellArguments: readonly string[] = []
): ScriptResult {
  const result = spawnSync(POSIX_SHELL, ['-c', script, POSIX_SHELL, ...shellArguments], {
    env: { PATH: process.env['PATH'] ?? '', ...environment },
    encoding: 'utf-8',
  });
  if (result.status === null) {
    throw new Error(`The script did not exit: ${String(result.error ?? result.signal)}`);
  }
  return { status: result.status, stdout: result.stdout, stderr: result.stderr };
}
