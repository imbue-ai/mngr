import { execFileSync } from 'node:child_process';
import { mkdirSync, readdirSync, readFileSync, symlinkSync, writeFileSync } from 'node:fs';
import * as net from 'node:net';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { describe, expect, it } from 'vitest';

import { readMachineConfiguration, type MachineConfiguration } from '../src/configuration.js';
import { PERMISSIONS_FORMAT_VERSION_FILENAME } from '../src/machine/files.js';
import { MACHINE_POLICY_FORMAT_VERSION } from '../src/policy/policyFile.js';
import { SIGNED_LISTENER_PORT } from '../src/signed/types.js';
import { makeTemporaryDirectory } from './support.js';

const PROJECT_DIRECTORY = join(dirname(fileURLToPath(import.meta.url)), '..');
const BUILD_SCRIPT = join(PROJECT_DIRECTORY, 'package', 'build.mjs');

interface Manifest {
  readonly package_name: string;
  readonly package_version: string;
  readonly package_filename: string;
  readonly bootstrap_filename: string;
  readonly machine_generation: number;
  readonly known_policy_format: number;
  readonly plugin_skipped_message_prefix: string;
}

interface BuiltPackage {
  readonly outputDirectory: string;
  readonly manifest: Manifest;
}

/** Build the package over a stand-in for the doorway's built JavaScript. */
function buildPackage(
  mainSource: string,
  outputDirectory: string = join(makeTemporaryDirectory(), 'out'),
  buildScript: string = BUILD_SCRIPT
): BuiltPackage {
  const root = makeTemporaryDirectory();
  const distDirectory = join(root, 'dist');
  mkdirSync(join(distDirectory, 'documents'), { recursive: true });
  writeFileSync(join(distDirectory, 'main.js'), mainSource);
  writeFileSync(join(distDirectory, 'documents', 'document.js'), 'export {};\n');
  // What a build that fails says is in the error this throws, and nowhere else.
  execFileSync('node', [buildScript, '--dist', distDirectory, '--output', outputDirectory], {
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  const manifest = JSON.parse(readFileSync(join(outputDirectory, 'manifest.json'), 'utf-8')) as Manifest;
  return { outputDirectory, manifest };
}

const USUAL_MAIN_SOURCE = '#!/usr/bin/env node\n';

/** The package most tests look at. */
function buildUsualPackage(): BuiltPackage {
  return buildPackage(USUAL_MAIN_SOURCE);
}

/** The members of an `ar` archive, by name. */
function readArchiveMembers(archive: Buffer): Map<string, Buffer> {
  expect(archive.subarray(0, 8).toString('ascii')).toBe('!<arch>\n');
  const members = new Map<string, Buffer>();
  let offset = 8;
  while (offset < archive.length) {
    const name = archive.subarray(offset, offset + 16).toString('ascii').trim();
    const size = Number(archive.subarray(offset + 48, offset + 58).toString('ascii').trim());
    members.set(name, archive.subarray(offset + 60, offset + 60 + size));
    offset += 60 + size + (size % 2);
  }
  return members;
}

type ArchivedFiles = Map<string, { content: Buffer; mode: number }>;

/** The mode a listing's permissions spell: `-rwxr-xr-x` is 0o755. */
function modeOfListing(permissions: string): number {
  let mode = 0;
  for (const character of permissions.slice(1, 10)) {
    mode = (mode << 1) | (character === '-' ? 0 : 1);
  }
  return mode;
}

/** The files of a gzipped tar, by path, with each file's mode. */
function readTarGz(archive: Buffer, workDirectory: string): ArchivedFiles {
  const archivePath = join(workDirectory, 'archive.tar.gz');
  writeFileSync(archivePath, archive);
  const files: ArchivedFiles = new Map();
  const listing = execFileSync('tar', ['-tvzf', archivePath]).toString('utf-8');
  for (const line of listing.split('\n')) {
    const fields = line.trim().split(/\s+/);
    const path = fields.at(-1);
    if (path === undefined || !line.startsWith('-')) {
      continue;
    }
    files.set(path, { content: execFileSync('tar', ['-xOzf', archivePath, path]), mode: modeOfListing(fields[0]!) });
  }
  return files;
}

interface UnpackedPackage {
  readonly members: Map<string, Buffer>;
  readonly controlFiles: ArchivedFiles;
  readonly dataFiles: ArchivedFiles;
}

/** The Debian archive a build wrote, opened: its members, and the files of its two inner archives. */
function unpackPackage(built: BuiltPackage): UnpackedPackage {
  const members = readArchiveMembers(readFileSync(join(built.outputDirectory, built.manifest.package_filename)));
  return {
    members,
    controlFiles: readTarGz(members.get('control.tar.gz')!, makeTemporaryDirectory()),
    dataFiles: readTarGz(members.get('data.tar.gz')!, makeTemporaryDirectory()),
  };
}

function textOf(files: ArchivedFiles, path: string): string {
  return files.get(path)!.content.toString('utf-8');
}

const UNIT_PATH = './etc/systemd/system/imbue-doorway.service';

/** The configuration the doorway reads from the environment the package's unit starts it with. */
function machineConfigurationOf(built: BuiltPackage): MachineConfiguration {
  const unit = textOf(unpackPackage(built).dataFiles, UNIT_PATH);
  const environment = Object.fromEntries(
    unit
      .split('\n')
      .filter((line) => line.startsWith('Environment='))
      .map((line) => {
        const assignment = line.slice('Environment='.length);
        const separatorIndex = assignment.indexOf('=');
        return [assignment.slice(0, separatorIndex), assignment.slice(separatorIndex + 1)];
      })
  );
  return readMachineConfiguration(environment);
}

describe('the package of a machine', () => {
  it('is a Debian archive that conflicts with the package it replaces', () => {
    const built = buildUsualPackage();
    const { manifest } = built;

    const { members, controlFiles } = unpackPackage(built);

    expect([...members.keys()]).toEqual(['debian-binary', 'control.tar.gz', 'data.tar.gz']);
    expect(members.get('debian-binary')!.toString('ascii')).toBe('2.0\n');
    expect(manifest.package_name).toBe('imbue-doorway');
    expect(manifest.package_filename).toBe(`imbue-doorway_${manifest.package_version}_all.deb`);
    expect(manifest.machine_generation).toBe(2);
    const control = textOf(controlFiles, './control');
    expect(control).toContain(`Version: ${manifest.package_version}\n`);
    expect(control).toContain('Architecture: all\n');
    expect(control).toContain('Conflicts: mngr-latchkey\n');
    expect(control).toContain('Replaces: mngr-latchkey\n');
    expect(control).toContain('Depends: curl, ca-certificates, nftables\n');
  });

  it('names in its manifest what a desktop reads of it, and how its install reports a plugin it skipped', () => {
    const built = buildUsualPackage();
    const { manifest } = built;

    const { controlFiles } = unpackPackage(built);

    // Each but known_policy_format is a field libs/mngr_latchkey requires of a manifest (remote/doorway_package.py).
    expect(Object.keys(manifest).sort()).toEqual([
      'bootstrap_filename',
      'known_policy_format',
      'machine_generation',
      'package_filename',
      'package_name',
      'package_version',
      'plugin_skipped_message_prefix',
    ]);
    expect(manifest.plugin_skipped_message_prefix).not.toBe('');
    expect(textOf(controlFiles, './postinst')).toContain(
      `printf '%s%s\\n' '${manifest.plugin_skipped_message_prefix}' "$*" >&2`
    );
  });

  it('holds the built JavaScript, the unit and the firewall policy, and no latchkey of its own', () => {
    const built = buildUsualPackage();

    const { dataFiles } = unpackPackage(built);

    expect([...dataFiles.keys()].sort()).toEqual([
      './etc/nftables.d/mngr-bridge-services.nft',
      './etc/ssh/sshd_config.d/mngr-latchkey.conf',
      './etc/systemd/system/imbue-doorway.service',
      './etc/systemd/system/mngr-bridge-services-firewall.service',
      './usr/lib/imbue-doorway/dist/documents/document.js',
      './usr/lib/imbue-doorway/dist/main.js',
      './usr/lib/imbue-doorway/package.json',
    ]);
    expect(JSON.parse(textOf(dataFiles, './usr/lib/imbue-doorway/package.json'))).toMatchObject({
      name: 'imbue-doorway',
      type: 'module',
    });
    const unit = textOf(dataFiles, UNIT_PATH);
    expect(unit).toContain('ExecStart=/usr/bin/env node /usr/lib/imbue-doorway/dist/main.js machine\n');
    expect(unit).toContain(`Environment=DOORWAY_PACKAGE_VERSION=${built.manifest.package_version}\n`);
    expect(unit).toContain('Environment=DOORWAY_OWNER_SOCKET_PATH=/run/imbue-doorway/owner.sock\n');
    // A stop signals the doorway alone, so a request's curl lives for the time the doorway gives it.
    expect(unit).toContain('KillMode=mixed\n');
    expect(unit).not.toContain('{{');
    // The owner-exec daemon's port, which the package it replaces drops.
    expect(textOf(dataFiles, './etc/nftables.d/mngr-bridge-services.nft')).not.toContain('8794');
  });

  it('keeps the ports of the agent listener and the signed listener on the docker bridge, and every other port from it', () => {
    const policy = textOf(unpackPackage(buildUsualPackage()).dataFiles, './etc/nftables.d/mngr-bridge-services.nft');

    const rules = policy
      .split('\n')
      .map((line) => line.trim())
      .filter((line) => line.startsWith('iifname'));

    // In this order: the first rule that matches a packet decides it.
    expect(rules).toEqual([
      'iifname != "docker0" iifname != "lo" tcp dport { 1989, 1990 } counter drop',
      'iifname "docker0" tcp dport { 1989, 1990 } accept',
      'iifname "docker0" ct state new counter drop',
    ]);
    expect(policy).toContain('type filter hook input priority filter; policy accept;');
    expect(policy).not.toContain('{{');
  });

  it('starts the doorway with an environment its configuration reads, naming the paths a desktop reaches', () => {
    const built = buildUsualPackage();

    const configuration = machineConfigurationOf(built);

    expect(configuration).toMatchObject({
      role: 'machine',
      latchkeyDirectory: '/root/.latchkey',
      latchkeyVariables: expect.objectContaining({ LATCHKEY_CURL: '/usr/local/bin/latchkey-curl-router' }),
      runtimeDirectory: '/run/mngr-latchkey',
      devicesDirectory: '/run/mngr-latchkey/devices',
      isRamBackedRuntimeDirectoryRequired: true,
      ownerSocketPath: '/run/imbue-doorway/owner.sock',
      agentListenPort: 1989,
      generationFilePath: '/etc/mngr-machine/generation',
      packageVersion: built.manifest.package_version,
      signedListenPort: SIGNED_LISTENER_PORT,
      authorizedKeysPath: '/root/.ssh/authorized_keys',
      hostKeyPath: '/etc/ssh/ssh_host_ed25519_key',
    });
    expect(SIGNED_LISTENER_PORT).toBe(1990);
  });

  it('marks a script executable and nothing else', () => {
    const { controlFiles, dataFiles } = unpackPackage(buildPackage(USUAL_MAIN_SOURCE));

    for (const script of ['./postinst', './prerm', './postrm']) {
      expect(controlFiles.get(script)!.mode, script).toBe(0o755);
    }
    expect(controlFiles.get('./control')!.mode).toBe(0o644);
    expect(dataFiles.get('./usr/lib/imbue-doorway/dist/main.js')!.mode).toBe(0o755);
    expect(dataFiles.get(UNIT_PATH)!.mode).toBe(0o644);
  });

  it('carries scripts a shell can parse, with every placeholder filled', () => {
    const built = buildUsualPackage();
    const { outputDirectory, manifest } = built;
    const workDirectory = makeTemporaryDirectory();

    const { controlFiles } = unpackPackage(built);

    for (const name of ['postinst', 'prerm', 'postrm']) {
      const script = controlFiles.get(`./${name}`)!.content;
      const scriptPath = join(workDirectory, name);
      writeFileSync(scriptPath, script);
      execFileSync('sh', ['-n', scriptPath]);
      expect(script.toString('utf-8')).not.toContain('{{');
    }
    execFileSync('sh', ['-n', join(outputDirectory, manifest.bootstrap_filename)]);
    const bootstrap = readFileSync(join(outputDirectory, manifest.bootstrap_filename), 'utf-8');
    expect(bootstrap).not.toContain('{{');
    expect(bootstrap).toContain(`!= '${manifest.package_version}' ]; then`);
  });

  it('installs the latchkey it pins and the three HPKE packages from the registry, each at one exact version, unless those are the ones installed', () => {
    const postinst = textOf(unpackPackage(buildUsualPackage()).controlFiles, './postinst');
    const pinnedVersion = (
      JSON.parse(readFileSync(join(PROJECT_DIRECTORY, 'package', 'pins.json'), 'utf-8')) as { latchkey_version: string }
    ).latchkey_version;
    const { dependencies } = JSON.parse(readFileSync(join(PROJECT_DIRECTORY, 'package.json'), 'utf-8')) as {
      dependencies: Record<string, string>;
    };
    const hpkeNames = Object.keys(dependencies).filter((name) => name.startsWith('@hpke/'));
    const hpkePackages = ['@hpke/core', '@hpke/dhkem-x25519', '@hpke/common'].map(
      (name) => `${name}@${dependencies[name] ?? ''}`
    );
    const packages = [`latchkey@${pinnedVersion}`, ...hpkePackages];

    // Every package of the family the doorway depends on is one the machine is told the version of.
    expect(hpkeNames.sort()).toEqual(['@hpke/common', '@hpke/core', '@hpke/dhkem-x25519']);
    for (const hpkePackage of hpkePackages) {
      expect(hpkePackage).toMatch(/^@hpke\/[a-z0-9-]+@[0-9]+\.[0-9]+\.[0-9]+$/);
    }
    expect(postinst).toContain(
      `--prefix "$_dw_node_packages_staging" ${packages.map((name) => `'${name}'`).join(' ')}\n`
    );
    expect(postinst).toContain(`!= '${packages.join(' ')}' ]; then\n`);
    expect(postinst).toContain(`printf '%s\\n' '${packages.join(' ')}' > "$_dw_node_packages_stamp"\n`);
  });

  it('installs the HPKE packages the doorway itself imports, at the versions it is built and tested against', () => {
    const postinst = textOf(unpackPackage(buildUsualPackage()).controlFiles, './postinst');

    for (const name of ['@hpke/core', '@hpke/dhkem-x25519', '@hpke/common']) {
      const installed = JSON.parse(
        readFileSync(join(PROJECT_DIRECTORY, 'node_modules', name, 'package.json'), 'utf-8')
      ) as { version: string };
      expect(postinst).toContain(`'${name}@${installed.version}'`);
    }
  });

  it('is built another version when a package it has a machine download changes', () => {
    // The versions are in no file of the package but the script that installs them.
    const linkedProject = join(makeTemporaryDirectory(), 'doorway');
    mkdirSync(join(linkedProject, 'package'), { recursive: true });
    const buildScript = join(linkedProject, 'package', 'build.mjs');
    writeFileSync(buildScript, readFileSync(BUILD_SCRIPT));
    writeFileSync(
      join(linkedProject, 'package', 'pins.json'),
      readFileSync(join(PROJECT_DIRECTORY, 'package', 'pins.json'))
    );
    writeFileSync(
      join(linkedProject, 'package', 'bootstrap.sh.template'),
      readFileSync(join(PROJECT_DIRECTORY, 'package', 'bootstrap.sh.template'))
    );
    symlinkSync(join(PROJECT_DIRECTORY, 'package', 'tree'), join(linkedProject, 'package', 'tree'));
    const packageJson = JSON.parse(readFileSync(join(PROJECT_DIRECTORY, 'package.json'), 'utf-8')) as {
      dependencies: Record<string, string>;
    };
    const writePackageJson = (dependencies: Record<string, string>): void => {
      writeFileSync(join(linkedProject, 'package.json'), JSON.stringify({ ...packageJson, dependencies }));
    };

    writePackageJson(packageJson.dependencies);
    const first = buildPackage(USUAL_MAIN_SOURCE, undefined, buildScript);
    writePackageJson({ ...packageJson.dependencies, '@hpke/common': '1.13.1' });
    const changed = buildPackage(USUAL_MAIN_SOURCE, undefined, buildScript);
    writePackageJson({ ...packageJson.dependencies, '@hpke/common': '^1.13.0' });

    expect(first.manifest.package_version).toBe(buildUsualPackage().manifest.package_version);
    expect(changed.manifest.package_version).not.toBe(first.manifest.package_version);
    expect(textOf(unpackPackage(changed).controlFiles, './postinst')).toContain("'@hpke/common@1.13.1'");
    // A range would be resolved on the machine, by an install that has no lockfile.
    expect(() => buildPackage(USUAL_MAIN_SOURCE, undefined, buildScript)).toThrow('one exact version');
  });

  it('pins the latchkey the doorway itself is built and tested against', () => {
    const packageJson = JSON.parse(readFileSync(join(PROJECT_DIRECTORY, 'package.json'), 'utf-8')) as {
      dependencies: { latchkey: string };
    };
    const pins = JSON.parse(readFileSync(join(PROJECT_DIRECTORY, 'package', 'pins.json'), 'utf-8')) as {
      latchkey_version: string;
    };

    expect(pins.latchkey_version).toBe(packageJson.dependencies.latchkey);
  });

  describe('its postinst, once the doorway is started', () => {
    const runSocketWait = (socketPath: string): number => {
      const postinst = textOf(unpackPackage(buildUsualPackage()).controlFiles, './postinst');
      const waitFunction = /^dw_wait_for_socket\(\) \{\n[\s\S]*?\n\}\n/m.exec(postinst);
      expect(waitFunction).not.toBeNull();
      expect(postinst).toContain("dw_wait_for_socket '/run/imbue-doorway/owner.sock' 75 \\\n");
      try {
        execFileSync('sh', ['-c', `${waitFunction![0]}dw_wait_for_socket "$1" 2`, 'sh', socketPath]);
      } catch (error) {
        return (error as { status: number }).status;
      }
      return 0;
    };

    it('goes on when the owner socket is there', async () => {
      const socketPath = join(makeTemporaryDirectory(), 'owner.sock');
      const server = net.createServer();
      await new Promise<void>((resolve) => server.listen(socketPath, resolve));
      try {
        expect(runSocketWait(socketPath)).toBe(0);
      } finally {
        server.close();
      }
    });

    it('gives up on a socket that does not appear', () => {
      expect(runSocketWait(join(makeTemporaryDirectory(), 'owner.sock'))).toBe(1);
    });
  });

  it('gives the same bytes for the same inputs, and another version when anything in it changes', () => {
    const first = buildUsualPackage();
    const again = buildUsualPackage();
    const changed = buildPackage(`${USUAL_MAIN_SOURCE}console.log(1);\n`);

    expect(again.manifest.package_version).toBe(first.manifest.package_version);
    expect(
      readFileSync(join(again.outputDirectory, again.manifest.package_filename)).equals(
        readFileSync(join(first.outputDirectory, first.manifest.package_filename))
      )
    ).toBe(true);
    expect(changed.manifest.package_version).not.toBe(first.manifest.package_version);
  });

  it('leaves one package in a directory it is built into again', () => {
    const outputDirectory = join(makeTemporaryDirectory(), 'out');
    const first = buildPackage(USUAL_MAIN_SOURCE, outputDirectory);

    const rebuilt = buildPackage(`${USUAL_MAIN_SOURCE}console.log(1);\n`, outputDirectory);

    expect(rebuilt.manifest.package_filename).not.toBe(first.manifest.package_filename);
    expect(readdirSync(outputDirectory).sort()).toEqual(
      [rebuilt.manifest.bootstrap_filename, rebuilt.manifest.package_filename, 'manifest.json'].sort()
    );
  });

  it('builds when it is run through a symbolic link to its directory', () => {
    const linkedProject = join(makeTemporaryDirectory(), 'doorway');
    symlinkSync(join(dirname(BUILD_SCRIPT), '..'), linkedProject);
    const outputDirectory = join(makeTemporaryDirectory(), 'out');

    const built = buildPackage(USUAL_MAIN_SOURCE, outputDirectory, join(linkedProject, 'package', 'build.mjs'));

    expect(readdirSync(outputDirectory)).toContain(built.manifest.package_filename);
  });
});

describe('the bootstrap of a machine', () => {
  const MACHINE_POLICY_FORMAT_FILE = '/root/.latchkey/permissions-format-version';
  const A_DIRECTORY = Symbol('a directory');
  const runBootstrap = (
    bootstrap: string,
    generationFileContent: string | null,
    policyFormatFileContent: string | null | typeof A_DIRECTORY = null
  ) => {
    const root = makeTemporaryDirectory();
    const generationFile = join(root, 'generation');
    if (generationFileContent !== null) {
      writeFileSync(generationFile, generationFileContent);
    }
    const policyFormatFile = join(root, 'permissions-format-version');
    if (policyFormatFileContent === A_DIRECTORY) {
      mkdirSync(policyFormatFile);
    } else if (policyFormatFileContent !== null) {
      writeFileSync(policyFormatFile, policyFormatFileContent);
    }
    const uploadedPackage = join(root, 'uploaded.deb');
    writeFileSync(uploadedPackage, 'a package');
    // Only the guard at the top is run: the script is cut where it starts to install. A cut that
    // cannot be found must not let the rest run on the computer that runs this test.
    const installStartIndex = bootstrap.indexOf('# The Debian dependencies');
    expect(installStartIndex).toBeGreaterThan(0);
    const guard = bootstrap.slice(0, installStartIndex);
    // A stamp the guard read from another path would be this computer's own.
    expect(guard).toContain(`'${MACHINE_POLICY_FORMAT_FILE}'`);
    const guardOverTemporaryFiles = guard
      .replaceAll('/etc/mngr-machine/generation', generationFile)
      .replaceAll(MACHINE_POLICY_FORMAT_FILE, policyFormatFile);
    const script = `_dw_deb='${uploadedPackage}'\n${guardOverTemporaryFiles}printf 'PROCEEDED\\n'\n`;
    let stdout = '';
    let stderr = '';
    let status = 0;
    try {
      stdout = execFileSync('sh', ['-c', script], { stdio: ['ignore', 'pipe', 'pipe'] }).toString('utf-8');
    } catch (error) {
      const failure = error as { status: number; stderr: Buffer };
      status = failure.status;
      stderr = failure.stderr.toString('utf-8');
    }
    return { stdout, stderr, status, uploadedPackage };
  };
  const bootstrapText = (): string => {
    const built = buildPackage(USUAL_MAIN_SOURCE);
    return readFileSync(join(built.outputDirectory, built.manifest.bootstrap_filename), 'utf-8');
  };

  it('proceeds on a machine marked for the doorway', () => {
    const result = runBootstrap(bootstrapText(), '2\n');

    expect(result.status).toBe(0);
    expect(result.stdout).toBe('PROCEEDED\n');
  });

  it('leaves a machine of a newer generation alone, removing what was uploaded', () => {
    const result = runBootstrap(bootstrapText(), '3\n');

    expect(result.status).toBe(0);
    expect(result.stdout).toBe('MNGR_LATCHKEY_OUTCOME=MACHINE_NEWER\n');
    expect(() => readFileSync(result.uploadedPackage)).toThrow();
  });

  it.each([['1\n'], [null], ['not a number\n']])(
    'refuses a machine that is not marked for the doorway (generation file: %j)',
    (generationFileContent) => {
      const result = runBootstrap(bootstrapText(), generationFileContent);

      expect(result.status).toBe(1);
      expect(result.stdout).toBe('');
      expect(() => readFileSync(result.uploadedPackage)).toThrow();
    }
  );

  it('reads the stamp where the doorway it installs keeps it, and holds it to the format its manifest names', () => {
    const built = buildUsualPackage();
    const bootstrap = readFileSync(join(built.outputDirectory, built.manifest.bootstrap_filename), 'utf-8');

    const latchkeyDirectory = machineConfigurationOf(built).latchkeyDirectory;

    expect(join(latchkeyDirectory, PERMISSIONS_FORMAT_VERSION_FILENAME)).toBe(MACHINE_POLICY_FORMAT_FILE);
    expect(built.manifest.known_policy_format).toBe(MACHINE_POLICY_FORMAT_VERSION);
    expect(bootstrap).toContain(`if ! [ "$_dw_policy_format" -le ${String(built.manifest.known_policy_format)} ]; then`);
  });

  it.each([[null], [''], ['0\n'], ['1\n'], ['2\n']])(
    'proceeds over a policy in a format its doorway knows (stamp: %j)',
    (policyFormatFileContent) => {
      const result = runBootstrap(bootstrapText(), '2\n', policyFormatFileContent);

      expect(result.status).toBe(0);
      expect(result.stdout).toBe('PROCEEDED\n');
      expect(readFileSync(result.uploadedPackage, 'utf-8')).toBe('a package');
    }
  );

  it.each([['3\n'], ['4\n'], ['99999999999999999999999999\n']])(
    'leaves a machine alone whose policy is in a format its doorway does not know (stamp: %j)',
    (policyFormatFileContent) => {
      const result = runBootstrap(bootstrapText(), '2\n', policyFormatFileContent);

      expect(result.status).toBe(0);
      expect(result.stdout).toBe('MNGR_LATCHKEY_OUTCOME=MACHINE_NEWER\n');
      expect(() => readFileSync(result.uploadedPackage)).toThrow();
    }
  );

  it.each([['two\n'], ['1.5\n'], ['-1\n'], ['1 2\n'], [' \n']])(
    'fails on a stamp of the policy format that is not a whole number (stamp: %j)',
    (policyFormatFileContent) => {
      const result = runBootstrap(bootstrapText(), '2\n', policyFormatFileContent);

      expect(result.status).toBe(1);
      expect(result.stdout).toBe('');
      expect(result.stderr).toContain('is not a whole number');
      expect(() => readFileSync(result.uploadedPackage)).toThrow();
    }
  );

  it('fails on a stamp of the policy format it cannot read', () => {
    const result = runBootstrap(bootstrapText(), '2\n', A_DIRECTORY);

    expect(result.status).not.toBe(0);
    expect(result.stdout).toBe('');
  });
});
