import { execFileSync } from 'node:child_process';
import {
  cpSync,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import * as net from 'node:net';
import { dirname, join } from 'node:path';

import { describe, expect, it } from 'vitest';

import { readMachineConfiguration, type MachineConfiguration } from '../src/configuration.js';
import { PERMISSIONS_FORMAT_VERSION_FILENAME } from '../src/machine/files.js';
import { UPDATE_VERSION_PATTERN } from '../src/operations/types.js';
import { MACHINE_POLICY_FORMAT_VERSION } from '../src/policy/policyFile.js';
import { SIGNED_LISTENER_PORT } from '../src/signed/types.js';
import {
  APT_SOURCES_FILE,
  ARCHITECTURES,
  BUILD_SCRIPT,
  DEV_KEYRING_FILE,
  INSTALL_DIRECTORY,
  KNOWN_POLICY_FORMAT_STAMPS,
  LONG_MODULE_PATH,
  MACHINE_POLICY_FORMAT_FILE,
  MALFORMED_POLICY_FORMAT_STAMPS,
  PACKAGE_DIRECTORY,
  PLUGIN_COMMIT_STAMP_FILENAME,
  POSIX_SHELL,
  PROJECT_DIRECTORY,
  UNKNOWN_POLICY_FORMAT_STAMPS,
  UPDATER_PATH,
  USUAL_COMMIT_TIME_SECONDS,
  USUAL_MAIN_SOURCE,
  buildPackage,
  elfMachineFor,
  elfMachineOf,
  installerOf,
  isProgramAvailable,
  localPackageOf,
  readPins,
  relocateScript,
  runShell,
  standInProgram,
  textOf,
  readUsualPackage,
  unpackPackage,
  vendorLayoutOf,
  writeFileAt,
  writeStandInDist,
  writeStandInVendor,
  type ScriptResult,
} from './packageSupport.js';
import { makeTemporaryDirectory, readRecordedCalls } from './support.js';

const UNIT_DIRECTORY = './etc/systemd/system';
const UNIT_PATH = `${UNIT_DIRECTORY}/imbue-doorway.service`;
const HAS_DPKG = isProgramAvailable('dpkg');

/** The configuration the doorway reads from the environment the package's unit starts it with. */
function machineConfigurationOf(): MachineConfiguration {
  const unit = textOf(readUsualPackage().dataFiles, UNIT_PATH);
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

/**
 * A copy of what the build reads of this project, in a directory of its own
 * that is a git repository with everything committed, at the time given when
 * one is, so that a test can change one of the build's inputs, and build a
 * release.
 */
function copyProject(commitDate?: string): { projectDirectory: string; buildScript: string } {
  const projectDirectory = join(makeTemporaryDirectory(), 'doorway');
  mkdirSync(join(projectDirectory, 'package'), { recursive: true });
  for (const name of readdirSync(PACKAGE_DIRECTORY)) {
    if (name !== 'tree') {
      cpSync(join(PACKAGE_DIRECTORY, name), join(projectDirectory, 'package', name), { recursive: true });
    }
  }
  symlinkSync(join(PACKAGE_DIRECTORY, 'tree'), join(projectDirectory, 'package', 'tree'));
  for (const name of ['package.json', 'pnpm-lock.yaml']) {
    writeFileSync(join(projectDirectory, name), readFileSync(join(PROJECT_DIRECTORY, name)));
  }
  const git = (...gitArguments: string[]): void => {
    execFileSync(
      'git',
      ['-c', 'user.name=A test', '-c', 'user.email=test@example.com', '-c', 'commit.gpgsign=false', ...gitArguments],
      {
        cwd: projectDirectory,
        stdio: 'ignore',
        env:
          commitDate === undefined
            ? process.env
            : { ...process.env, GIT_AUTHOR_DATE: commitDate, GIT_COMMITTER_DATE: commitDate },
      }
    );
  };
  git('init');
  git('add', '.');
  git('commit', '--no-verify', '-m', 'What the build reads');
  return { projectDirectory, buildScript: join(projectDirectory, 'package', 'build.mjs') };
}

function isNewerVersion(version: string, other: string): boolean {
  try {
    execFileSync('dpkg', ['--compare-versions', version, 'gt', other]);
    return true;
  } catch {
    return false;
  }
}

describe('the package of a machine', () => {
  it.each(ARCHITECTURES)('is a Debian archive for %s that conflicts with the package it replaces', (architecture) => {
    const built = buildPackage({ architectures: [architecture] });
    const { filename, version } = localPackageOf(built, architecture);

    const { members, controlFiles } = unpackPackage(built, architecture);

    expect([...members.keys()]).toEqual(['debian-binary', 'control.tar.gz', 'data.tar.gz']);
    expect(members.get('debian-binary')!.toString('ascii')).toBe('2.0\n');
    expect(filename).toBe(`imbue-doorway_${version}_${architecture}.deb`);
    const control = textOf(controlFiles, './control');
    expect(control).toContain('Package: imbue-doorway\n');
    expect(control).toContain(`Version: ${version}\n`);
    expect(control).toContain(`Architecture: ${architecture}\n`);
    expect(control).toContain('Conflicts: mngr-latchkey\n');
    expect(control).toContain('Replaces: mngr-latchkey\n');
    expect(control).toContain('Depends: curl, ca-certificates, nftables\n');
    expect(control).not.toContain('{{');
  });

  it('names in its manifest the installer, the generation, the policy format, and each package it wrote', () => {
    const built = buildPackage({ architectures: ['amd64', 'arm64'] });

    // What libs/mngr_latchkey reads of a manifest (remote/doorway_package.py).
    expect(built.manifest).toEqual({
      installer_filename: 'install.sh',
      machine_generation: 2,
      known_policy_format: MACHINE_POLICY_FORMAT_VERSION,
      local_packages: {
        amd64: { filename: expect.stringMatching(/^imbue-doorway_.*_amd64\.deb$/), version: expect.any(String) },
        arm64: { filename: expect.stringMatching(/^imbue-doorway_.*_arm64\.deb$/), version: expect.any(String) },
      },
    });
    // One build is one version, whatever the architecture.
    expect(localPackageOf(built, 'arm64').version).toBe(localPackageOf(built, 'amd64').version);
    expect(readdirSync(built.outputDirectory).sort()).toEqual(
      [
        'install.sh',
        'manifest.json',
        localPackageOf(built, 'amd64').filename,
        localPackageOf(built, 'arm64').filename,
      ].sort()
    );
  });

  it.each(ARCHITECTURES)('holds everything the doorway runs on %s, and nothing to be fetched', (architecture) => {
    const built = buildPackage({ architectures: [architecture] });
    const pluginNames = readPins().plugins.map((plugin) => plugin.name);

    const { dataFiles } = unpackPackage(built, architecture);

    expect([...dataFiles.keys()].sort()).toEqual(
      [
        './etc/nftables.d/mngr-bridge-services.nft',
        './etc/ssh/sshd_config.d/mngr-latchkey.conf',
        `${UNIT_DIRECTORY}/imbue-doorway-update-resume.service`,
        `${UNIT_DIRECTORY}/imbue-doorway-update.service`,
        UNIT_PATH,
        `${UNIT_DIRECTORY}/mngr-bridge-services-firewall.service`,
        `./${INSTALL_DIRECTORY}/bin/LICENSE-curl`,
        `./${INSTALL_DIRECTORY}/bin/curl-impersonate`,
        `./${INSTALL_DIRECTORY}/bin/latchkey-curl-router`,
        `./${INSTALL_DIRECTORY}/dist/documents/document.js`,
        `./${INSTALL_DIRECTORY}/dist/main.js`,
        UPDATER_PATH,
        `./${INSTALL_DIRECTORY}/node/LICENSE`,
        `./${INSTALL_DIRECTORY}/node/bin/node`,
        `./${INSTALL_DIRECTORY}/node_modules/@hpke/core/package.json`,
        `./${INSTALL_DIRECTORY}/node_modules/${LONG_MODULE_PATH}`,
        `./${INSTALL_DIRECTORY}/node_modules/latchkey/cli.js`,
        `./${INSTALL_DIRECTORY}/node_modules/latchkey/package.json`,
        `./${INSTALL_DIRECTORY}/package.json`,
        ...pluginNames.flatMap((name) => [
          `./${INSTALL_DIRECTORY}/plugins/${name}/${PLUGIN_COMMIT_STAMP_FILENAME}`,
          `./${INSTALL_DIRECTORY}/plugins/${name}/dist/index.js`,
        ]),
        './usr/share/keyrings/imbue-doorway-archive-keyring.asc',
      ].sort()
    );
    for (const program of ['node/bin/node', 'bin/latchkey-curl-router', 'bin/curl-impersonate']) {
      expect(elfMachineOf(dataFiles.get(`./${INSTALL_DIRECTORY}/${program}`)!.content), program).toBe(
        elfMachineFor(architecture)
      );
    }
    expect(JSON.parse(textOf(dataFiles, `./${INSTALL_DIRECTORY}/package.json`))).toMatchObject({
      name: 'imbue-doorway',
      type: 'module',
    });
    expect(textOf(dataFiles, './usr/share/keyrings/imbue-doorway-archive-keyring.asc')).toBe(
      readFileSync(join(PACKAGE_DIRECTORY, 'keys', 'imbue-doorway-archive-keyring.asc'), 'utf-8')
    );
  });

  it('carries each plugin with the commit it is pinned at', () => {
    const { dataFiles } = readUsualPackage();

    for (const plugin of readPins().plugins) {
      expect(plugin.commit).toMatch(/^[0-9a-f]{40}$/);
      expect(textOf(dataFiles, `./${INSTALL_DIRECTORY}/plugins/${plugin.name}/${PLUGIN_COMMIT_STAMP_FILENAME}`)).toBe(
        `${plugin.commit}\n`
      );
    }
  });

  it('pins Node.js to one version, and each download to a digest', () => {
    const pins = readPins();

    expect(pins.node.version).toMatch(/^[0-9]+\.[0-9]+\.[0-9]+$/);
    expect(pins.node.builds.map((build) => build.platform).sort()).toEqual(['linux-arm64', 'linux-x64']);
    for (const build of [...pins.node.builds, ...pins.curl_shims.builds]) {
      expect(build.sha256).toMatch(/^[0-9a-f]{64}$/);
    }
    // The version of latchkey is package.json's and the lockfile's to say, and no pin's.
    expect(Object.keys(pins).sort()).toEqual(['curl_shims', 'node', 'plugins']);
  });

  it('refuses a program of another architecture', () => {
    const vendorDirectory = join(makeTemporaryDirectory(), 'vendor');
    writeStandInVendor(vendorDirectory, ['arm64']);
    writeFileSync(
      join(vendorLayoutOf(vendorDirectory, 'arm64').nodeModulesDirectory, 'addon.node'),
      standInProgram('amd64', 'addon')
    );

    expect(() => buildPackage({ architectures: ['arm64'], vendorDirectory })).toThrow(
      'node_modules/addon.node is not a program for arm64'
    );
  });

  it('refuses a symbolic link, which its archive cannot hold', () => {
    const vendorDirectory = join(makeTemporaryDirectory(), 'vendor');
    writeStandInVendor(vendorDirectory, ['amd64']);
    const nodeModulesDirectory = vendorLayoutOf(vendorDirectory, 'amd64').nodeModulesDirectory;
    mkdirSync(join(nodeModulesDirectory, '.bin'));
    symlinkSync('../latchkey/cli.js', join(nodeModulesDirectory, '.bin', 'latchkey'));

    expect(() => buildPackage({ vendorDirectory })).toThrow('is neither a file nor a directory');
  });

  it('says what is missing when it may fetch nothing and the vendor directory lacks it', () => {
    const vendorDirectory = join(makeTemporaryDirectory(), 'vendor');
    writeStandInVendor(vendorDirectory, ['amd64']);
    rmSync(vendorLayoutOf(vendorDirectory, 'amd64').curlDirectory, { recursive: true });

    expect(() => buildPackage({ vendorDirectory })).toThrow('build without --offline to fetch it');
  });

  it('runs the doorway with the Node.js it carries, and the curl router it carries', () => {
    const { built, dataFiles } = readUsualPackage();

    const unit = textOf(dataFiles, UNIT_PATH);

    expect(unit).toContain(
      'ExecStart=/usr/lib/imbue-doorway/node/bin/node /usr/lib/imbue-doorway/dist/main.js machine\n'
    );
    expect(unit).toContain('Environment=LATCHKEY_CURL=/usr/lib/imbue-doorway/bin/latchkey-curl-router\n');
    expect(unit).toContain(`Environment=DOORWAY_PACKAGE_VERSION=${localPackageOf(built).version}\n`);
    expect(unit).toContain('Environment=DOORWAY_OWNER_SOCKET_PATH=/run/imbue-doorway/owner.sock\n');
    // A stop signals the doorway alone, so a request's curl lives for the time the doorway gives it.
    expect(unit).toContain('KillMode=mixed\n');
    expect(unit).not.toContain('{{');
  });

  it('holds the doorway to a share of the memory a machine keeps outside its container, and has it killed first', () => {
    const unit = textOf(readUsualPackage().dataFiles, UNIT_PATH);

    expect(unit).toContain('\nMemoryMax=384M\n');
    expect(unit).toContain('\nMemorySwapMax=0\n');
    expect(unit).toContain('\nOOMScoreAdjust=1000\n');
    // The doorway is started again after the kernel kills it at the limit.
    expect(unit).toContain('\nRestart=always\n');
    // A request body the gateway reads whole is far under the limit, so it is refused and does not have the doorway killed.
    expect(machineConfigurationOf().maxBodySizeBytes).toBe(32 * 1024 * 1024);
  });

  it('tells the doorway where the updater reads what to do and writes what came of it', () => {
    const unit = textOf(readUsualPackage().dataFiles, UNIT_PATH);

    expect(unit).toContain('Environment=DOORWAY_UPDATE_STATE_DIRECTORY=/var/lib/imbue-doorway/update\n');
    expect(unit).toContain('Environment=DOORWAY_UPDATE_REQUEST_DIRECTORY=/run/imbue-doorway-update\n');
    expect(unit).toContain('Environment=DOORWAY_HEALTH_FILE=/run/imbue-doorway/health\n');
    expect(unit).toContain('Environment=DOORWAY_SYSTEMCTL_PATH=/usr/bin/systemctl\n');
    // The health line is in the directory that goes whenever the doorway stops, and the requests are not.
    expect(unit).toContain('RuntimeDirectory=imbue-doorway\n');
    expect(unit).toContain('ExecStartPre=/usr/bin/install -d -m 0700 -o root -g root /run/imbue-doorway-update\n');
  });

  it('runs the updater from two units, each of which names what it reads, and from no timer', () => {
    const { dataFiles } = readUsualPackage();
    const unitOf = (name: string): string => textOf(dataFiles, `${UNIT_DIRECTORY}/${name}`);

    const run = unitOf('imbue-doorway-update.service');
    const resume = unitOf('imbue-doorway-update-resume.service');

    // The unit the doorway starts (src/machine/updaterUnits.ts).
    expect(run).toContain('ExecStart=/usr/lib/imbue-doorway/libexec/update run\n');
    expect(run).toContain('EnvironmentFile=/run/imbue-doorway-update/request.env\n');
    expect(resume).toContain('ExecStart=/usr/lib/imbue-doorway/libexec/update resume\n');
    expect(resume).toContain('EnvironmentFile=/var/lib/imbue-doorway/update/unfinished\n');
    expect(resume).toContain('ConditionPathExists=/var/lib/imbue-doorway/update/unfinished\n');
    // A run that is taken up waits for the doorway's health line, so the doorway's start at the boot comes first.
    expect(resume).toContain('After=network-online.target imbue-doorway.service\n');
    expect(resume).toContain('WantedBy=multi-user.target\n');
    for (const unit of [run, resume]) {
      // A unit of its own, so a run is not ended when the package it installs restarts the doorway.
      expect(unit).toContain('Type=oneshot\n');
      expect(unit).not.toContain('{{');
    }
    // A machine reads its repository only when it is asked for a version, so nothing of the package runs by the clock.
    expect([...dataFiles.keys()].filter((path) => path.endsWith('.timer'))).toEqual([]);
  });

  it('keeps the ports of the agent listener and the signed listener on the docker bridge, and every other port from it', () => {
    const policy = textOf(readUsualPackage().dataFiles, './etc/nftables.d/mngr-bridge-services.nft');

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
    // The owner-exec daemon's port, which the package it replaces drops.
    expect(policy).not.toContain('8794');
    expect(policy).not.toContain('{{');
  });

  it('starts the doorway with an environment its configuration reads, naming the paths a desktop reaches', () => {
    const { built } = readUsualPackage();

    const configuration = machineConfigurationOf();

    expect(configuration).toMatchObject({
      role: 'machine',
      latchkeyDirectory: '/root/.latchkey',
      latchkeyVariables: expect.objectContaining({
        LATCHKEY_CURL: '/usr/lib/imbue-doorway/bin/latchkey-curl-router',
      }),
      runtimeDirectory: '/run/mngr-latchkey',
      devicesDirectory: '/run/mngr-latchkey/devices',
      isRamBackedRuntimeDirectoryRequired: true,
      ownerSocketPath: '/run/imbue-doorway/owner.sock',
      agentListenPort: 1989,
      generationFilePath: '/etc/mngr-machine/generation',
      packageVersion: localPackageOf(built).version,
      signedListenPort: SIGNED_LISTENER_PORT,
      authorizedKeysPath: '/root/.ssh/authorized_keys',
      answerKeyPath: '/root/.latchkey/doorway_answer_key',
    });
    expect(SIGNED_LISTENER_PORT).toBe(1990);
  });

  it('keeps the key answers are signed with in the latchkey directory, which a purge leaves', () => {
    const { controlFiles, dataFiles } = readUsualPackage();

    const unit = textOf(dataFiles, UNIT_PATH);

    expect(unit).toContain('Environment=LATCHKEY_DIRECTORY=/root/.latchkey\n');
    expect(unit).toContain('Environment=DOORWAY_ANSWER_KEY_PATH=/root/.latchkey/doorway_answer_key\n');
    for (const script of ['./postrm', './prerm']) {
      expect(textOf(controlFiles, script), script).not.toContain('.latchkey');
    }
  });

  it('marks a script and a program executable and nothing else', () => {
    const { controlFiles, dataFiles } = readUsualPackage();

    for (const script of ['./preinst', './postinst', './prerm', './postrm']) {
      expect(controlFiles.get(script)!.mode, script).toBe(0o755);
    }
    expect(controlFiles.get('./control')!.mode).toBe(0o644);
    for (const program of [
      'dist/main.js',
      'libexec/update',
      'node/bin/node',
      'bin/latchkey-curl-router',
      'bin/curl-impersonate',
    ]) {
      expect(dataFiles.get(`./${INSTALL_DIRECTORY}/${program}`)!.mode, program).toBe(0o755);
    }
    expect(dataFiles.get(UNIT_PATH)!.mode).toBe(0o644);
    expect(dataFiles.get(`./${INSTALL_DIRECTORY}/node/LICENSE`)!.mode).toBe(0o644);
  });

  it('carries scripts a shell can parse, with every placeholder filled', () => {
    const workDirectory = makeTemporaryDirectory();

    const { built, controlFiles, dataFiles } = readUsualPackage();

    const scripts = new Map([
      ...['preinst', 'postinst', 'prerm', 'postrm'].map((name) => [name, textOf(controlFiles, `./${name}`)] as const),
      ['update', textOf(dataFiles, UPDATER_PATH)] as const,
      ['install.sh', installerOf(built)] as const,
    ]);
    for (const [name, script] of scripts) {
      const scriptPath = join(workDirectory, name);
      writeFileSync(scriptPath, script);
      execFileSync('sh', ['-n', scriptPath]);
      execFileSync(POSIX_SHELL, ['-n', scriptPath]);
      expect(script, name).not.toContain('{{');
    }
  });

  it('downloads nothing when it is installed', () => {
    const postinst = textOf(readUsualPackage().controlFiles, './postinst');

    for (const word of ['npm', 'curl', 'wget', 'http://', 'https://', 'apt-get', 'tar ']) {
      expect(postinst, word).not.toContain(word);
    }
  });

  it('depends on nothing by an upper bound, since the previous package is put back over whatever a newer one upgraded', () => {
    const control = textOf(readUsualPackage().controlFiles, './control');

    const relations = control
      .split('\n')
      .filter((line) => /^(Pre-Depends|Depends):/.test(line))
      .flatMap((line) => line.slice(line.indexOf(':') + 1).split(/[,|]/))
      .map((relation) => relation.trim());

    expect(relations).not.toEqual([]);
    for (const relation of relations) {
      // A bare name, or a name with a lower bound: never `<<`, `<=` or `=`.
      expect(relation).toMatch(/^[a-z0-9][a-z0-9+.-]*(:[a-z0-9-]+)?( \((>=|>>) [^()\s]+\))?$/);
    }
  });

  it('is installed over no policy in a format its doorway does not know', () => {
    const { built, controlFiles } = readUsualPackage();

    const preinst = textOf(controlFiles, './preinst');
    const latchkeyDirectory = machineConfigurationOf().latchkeyDirectory;

    expect(join(latchkeyDirectory, PERMISSIONS_FORMAT_VERSION_FILENAME)).toBe(MACHINE_POLICY_FORMAT_FILE);
    expect(built.manifest.known_policy_format).toBe(MACHINE_POLICY_FORMAT_VERSION);
    expect(preinst).toContain(`if ! [ "$_dw_policy_format" -le ${String(MACHINE_POLICY_FORMAT_VERSION)} ]; then`);
  });

  describe('its preinst', () => {
    const A_DIRECTORY = Symbol('a directory');
    const STARTED_RECORD = `/${INSTALL_DIRECTORY}/.started-package-version`;
    /** Run the preinst over a scratch policy stamp and a scratch record of the version the doorway was last started under. */
    const runPreinst = (
      action: string,
      policyFormatFileContent: string | null | typeof A_DIRECTORY,
      startedRecord: string = join(makeTemporaryDirectory(), 'started-package-version')
    ) => {
      const preinst = textOf(readUsualPackage().controlFiles, './preinst');
      const policyFormatFile = join(makeTemporaryDirectory(), 'permissions-format-version');
      if (policyFormatFileContent === A_DIRECTORY) {
        mkdirSync(policyFormatFile);
      } else if (policyFormatFileContent !== null) {
        writeFileSync(policyFormatFile, policyFormatFileContent);
      }
      // A file the script read or removed at another path would be this computer's own.
      expect(preinst).toContain(`'${MACHINE_POLICY_FORMAT_FILE}'`);
      expect(preinst).toContain(`'${STARTED_RECORD}'`);
      return runShell(
        preinst.replaceAll(MACHINE_POLICY_FORMAT_FILE, policyFormatFile).replaceAll(STARTED_RECORD, startedRecord),
        {},
        [action]
      );
    };
    const makeStartedRecord = (): string => {
      const startedRecord = join(makeTemporaryDirectory(), 'started-package-version');
      writeFileSync(startedRecord, '0.0.1\n');
      return startedRecord;
    };

    it.each([null, ...KNOWN_POLICY_FORMAT_STAMPS])(
      'lets the package be installed over a policy in a format its doorway knows (stamp: %j)',
      (policyFormatFileContent) => {
        for (const action of ['install', 'upgrade']) {
          expect(runPreinst(action, policyFormatFileContent)).toEqual({ status: 0, stdout: '', stderr: '' });
        }
      }
    );

    it.each(UNKNOWN_POLICY_FORMAT_STAMPS)(
      'refuses a policy in a format its doorway does not know (stamp: %j)',
      (policyFormatFileContent) => {
        for (const action of ['install', 'upgrade']) {
          const result = runPreinst(action, policyFormatFileContent);

          expect(result.status).toBe(1);
          expect(result.stderr).toContain(`knows none later than ${String(MACHINE_POLICY_FORMAT_VERSION)}`);
        }
      }
    );

    it.each(MALFORMED_POLICY_FORMAT_STAMPS)(
      'refuses a stamp of the policy format that is not a whole number (stamp: %j)',
      (policyFormatFileContent) => {
        const result = runPreinst('upgrade', policyFormatFileContent);

        expect(result.status).toBe(1);
        expect(result.stderr).toContain('is not a whole number');
      }
    );

    it('refuses a stamp of the policy format it cannot read', () => {
      expect(runPreinst('upgrade', A_DIRECTORY).status).not.toBe(0);
    });

    it('stands in the way of nothing but an install', () => {
      expect(runPreinst('abort-upgrade', '3\n').status).toBe(0);
    });

    it.each(['install', 'upgrade'])(
      'removes the record of the version the doorway was last started under, so the postinst restarts it over what is unpacked (%s)',
      (action) => {
        const startedRecord = makeStartedRecord();

        expect(runPreinst(action, null, startedRecord).status).toBe(0);

        expect(existsSync(startedRecord)).toBe(false);
      }
    );

    it.each([
      ['an install it refuses', 'upgrade', UNKNOWN_POLICY_FORMAT_STAMPS[0] ?? null],
      ['what is no install', 'abort-upgrade', null],
    ])('keeps that record through %s, after which nothing is unpacked', (_what, action, policyFormatFileContent) => {
      const startedRecord = makeStartedRecord();

      runPreinst(action, policyFormatFileContent, startedRecord);

      expect(readFileSync(startedRecord, 'utf-8')).toBe('0.0.1\n');
    });
  });

  describe('its postinst, putting the plugins in place', () => {
    interface PluginDirectories {
      readonly packagedDirectory: string;
      readonly installedDirectory: string;
    }

    const makePluginDirectories = (): PluginDirectories => {
      const root = makeTemporaryDirectory();
      const packagedDirectory = join(root, 'packaged');
      for (const [name, commit] of [
        ['strava', 'commit-of-strava'],
        ['garmin', 'commit-of-garmin'],
      ] as const) {
        mkdirSync(join(packagedDirectory, name, 'dist'), { recursive: true });
        writeFileSync(join(packagedDirectory, name, 'dist', 'index.js'), `// ${name} at ${commit}\n`);
        writeFileSync(join(packagedDirectory, name, PLUGIN_COMMIT_STAMP_FILENAME), `${commit}\n`);
      }
      return { packagedDirectory, installedDirectory: join(root, 'latchkey', 'plugins') };
    };

    /** Run the part of the postinst that puts the plugins in place, and answer whether it asks for a restart. */
    const installPlugins = (directories: PluginDirectories): boolean => {
      const postinst = textOf(readUsualPackage().controlFiles, './postinst');
      const part = /^_dw_doorway_needs_restart=0\n_dw_install_plugin\(\) \{\n[\s\S]*?\n\}\nfor [\s\S]*?\ndone\n/m.exec(
        postinst
      );
      expect(part).not.toBeNull();
      const result = runShell(
        `set -eu\n${part![0]}printf '%s\\n' "$_dw_doorway_needs_restart"\n`,
        { DW_PACKAGED_PLUGINS_DIR: directories.packagedDirectory, DW_PLUGINS_DIR: directories.installedDirectory }
      );
      expect(result.stderr).toBe('');
      expect(result.status).toBe(0);
      return result.stdout === '1\n';
    };

    it('copies each from the package, with the commit it is at, and asks for the doorway to be restarted', () => {
      const directories = makePluginDirectories();

      const isRestartNeeded = installPlugins(directories);

      expect(isRestartNeeded).toBe(true);
      expect(readdirSync(directories.installedDirectory).sort()).toEqual(['garmin', 'strava']);
      expect(readFileSync(join(directories.installedDirectory, 'strava', 'dist', 'index.js'), 'utf-8')).toBe(
        '// strava at commit-of-strava\n'
      );
      expect(readFileSync(join(directories.installedDirectory, 'strava', PLUGIN_COMMIT_STAMP_FILENAME), 'utf-8')).toBe(
        'commit-of-strava\n'
      );
    });

    it('leaves a copy that is at the commit the package carries', () => {
      const directories = makePluginDirectories();
      installPlugins(directories);
      const marker = join(directories.installedDirectory, 'strava', 'kept');
      writeFileSync(marker, '');

      const isRestartNeeded = installPlugins(directories);

      expect(isRestartNeeded).toBe(false);
      expect(existsSync(marker)).toBe(true);
    });

    it('replaces a copy that is at another commit, and one the doorway set aside', () => {
      const directories = makePluginDirectories();
      installPlugins(directories);
      const stravaDirectory = join(directories.installedDirectory, 'strava');
      writeFileSync(join(stravaDirectory, PLUGIN_COMMIT_STAMP_FILENAME), 'an-earlier-commit\n');
      writeFileSync(join(stravaDirectory, 'left-by-the-earlier-commit'), '');
      mkdirSync(join(directories.installedDirectory, '.strava.set-aside'));

      const isRestartNeeded = installPlugins(directories);

      expect(isRestartNeeded).toBe(true);
      expect(readdirSync(directories.installedDirectory).sort()).toEqual(['garmin', 'strava']);
      expect(readdirSync(stravaDirectory).sort()).toEqual([PLUGIN_COMMIT_STAMP_FILENAME, 'dist']);
      expect(readFileSync(join(stravaDirectory, PLUGIN_COMMIT_STAMP_FILENAME), 'utf-8')).toBe('commit-of-strava\n');
    });

    it('leaves a plugin directory that is a link to somewhere else', () => {
      const directories = makePluginDirectories();
      const linkedDirectory = join(makeTemporaryDirectory(), 'strava-of-a-developer');
      mkdirSync(linkedDirectory);
      mkdirSync(directories.installedDirectory, { recursive: true });
      symlinkSync(linkedDirectory, join(directories.installedDirectory, 'strava'));

      installPlugins(directories);

      expect(readdirSync(linkedDirectory)).toEqual([]);
      expect(readdirSync(join(directories.installedDirectory, 'garmin')).sort()).toEqual([
        PLUGIN_COMMIT_STAMP_FILENAME,
        'dist',
      ]);
    });
  });

  describe('its postinst, once the doorway is started', () => {
    const runSocketWait = (socketPath: string): number => {
      const postinst = textOf(readUsualPackage().controlFiles, './postinst');
      const waitFunction = /^dw_wait_for_socket\(\) \{\n[\s\S]*?\n\}\n/m.exec(postinst);
      expect(waitFunction).not.toBeNull();
      expect(postinst).toContain("dw_wait_for_socket '/run/imbue-doorway/owner.sock' 75 \\\n");
      return runShell(`${waitFunction![0]}dw_wait_for_socket "$1" 2`, {}, [socketPath]).status;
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

    interface StartedMachine {
      readonly root: string;
      readonly socketPath: string;
      /** The record of the package version the doorway was last started under. */
      readonly stampPath: string;
    }

    const makeStartedMachine = (recordedVersion: string | null): StartedMachine => {
      const root = makeTemporaryDirectory();
      const machine = {
        root,
        socketPath: join(root, 'owner.sock'),
        stampPath: join(root, INSTALL_DIRECTORY, '.started-package-version'),
      };
      writeFileAt(join(root, 'bin', 'systemctl'), `#!/bin/sh\nprintf '%s\\n' "$*" >> '${root}/calls'\n`, 0o755);
      mkdirSync(dirname(machine.stampPath), { recursive: true });
      if (recordedVersion !== null) {
        writeFileSync(machine.stampPath, `${recordedVersion}\n`);
      }
      return machine;
    };

    /** Run the part of the postinst that starts the doorway, with a stand-in for systemctl and a short wait for the socket. */
    const startDoorway = (machine: StartedMachine): ScriptResult => {
      const postinst = textOf(readUsualPackage().controlFiles, './postinst');
      const functions = [/^dw_fail\(\) \{\n[\s\S]*?\n\}\n/m, /^dw_wait_for_socket\(\) \{\n[\s\S]*?\n\}\n/m].map(
        (pattern) => pattern.exec(postinst)?.[0]
      );
      const part =
        /^systemctl enable imbue-doorway >\/dev\/null 2>&1 [^\n]*\n[\s\S]*?\nprintf '%s\\n' '[^'\n]*' > "\$_dw_started_stamp"\n/m.exec(
          postinst
        )?.[0];
      expect(functions).not.toContain(undefined);
      expect(part).toBeDefined();
      const waitedFor = "dw_wait_for_socket '/run/imbue-doorway/owner.sock' 75 ";
      expect(part).toContain(waitedFor);
      return runShell(
        `set -eu\nDW_INSTALL_DIR='${join(machine.root, INSTALL_DIRECTORY)}'\n_dw_doorway_needs_restart=0\n` +
          `${functions.join('')}${part!.replace(waitedFor, `dw_wait_for_socket '${machine.socketPath}' 2 `)}`,
        { PATH: `${join(machine.root, 'bin')}:${process.env['PATH'] ?? ''}` }
      );
    };

    /** Run `task` while a doorway has its owner socket open on `machine`. */
    const withOwnerSocket = async <T>(machine: StartedMachine, task: () => T): Promise<T> => {
      const server = net.createServer();
      await new Promise<void>((resolve) => server.listen(machine.socketPath, resolve));
      try {
        return task();
      } finally {
        server.close();
      }
    };

    const readStartCalls = (machine: StartedMachine): readonly string[] =>
      readRecordedCalls(join(machine.root, 'calls'));

    it('restarts a doorway that was last started under another version, and records its own once the socket is there', async () => {
      const machine = makeStartedMachine('0.0.1');

      const result = await withOwnerSocket(machine, () => startDoorway(machine));

      expect(result).toEqual({ status: 0, stdout: '', stderr: '' });
      expect(readStartCalls(machine)).toEqual(['enable imbue-doorway', 'restart imbue-doorway']);
      expect(readFileSync(machine.stampPath, 'utf-8')).toBe(`${localPackageOf(readUsualPackage().built).version}\n`);
    });

    it('starts, and does not restart, a doorway that was last started under its own version', async () => {
      const { version } = localPackageOf(readUsualPackage().built);
      const machine = makeStartedMachine(version);

      const result = await withOwnerSocket(machine, () => startDoorway(machine));

      expect(result).toEqual({ status: 0, stdout: '', stderr: '' });
      expect(readStartCalls(machine)).toEqual(['enable imbue-doorway', 'start imbue-doorway']);
      expect(readFileSync(machine.stampPath, 'utf-8')).toBe(`${version}\n`);
    });

    it('keeps no record of a doorway that opened no socket, so the install that follows restarts it whatever its version', async () => {
      // The record names this version, as it does when a configure that failed is run again.
      const machine = makeStartedMachine(localPackageOf(readUsualPackage().built).version);

      const failed = startDoorway(machine);
      const hasRecordAfterFailure = existsSync(machine.stampPath);
      await withOwnerSocket(machine, () => startDoorway(machine));

      expect(failed.status).toBe(1);
      expect(failed.stderr).toContain('did not open /run/imbue-doorway/owner.sock within 15 seconds');
      expect(hasRecordAfterFailure).toBe(false);
      expect(readStartCalls(machine)).toEqual([
        'enable imbue-doorway',
        'start imbue-doorway',
        'enable imbue-doorway',
        'restart imbue-doorway',
      ]);
    });

    it('names a unit that could not be enabled, since what systemctl says of it is discarded', () => {
      const machine = makeStartedMachine(null);
      writeFileAt(join(machine.root, 'bin', 'systemctl'), '#!/bin/sh\necho refused >&2\nexit 1\n', 0o755);

      const result = startDoorway(machine);

      expect(result).toEqual({ status: 1, stdout: '', stderr: 'imbue-doorway could not be enabled\n' });
    });

    it('enables the unit that takes up an update a stop cut short', () => {
      const postinst = textOf(readUsualPackage().controlFiles, './postinst');

      expect(postinst).toContain('systemctl enable imbue-doorway-update-resume.service');
      expect(postinst).toContain("chmod 700 '/var/lib/imbue-doorway/update'\n");
    });
  });

  describe('its prerm and postrm', () => {
    interface InstalledMachine {
      /** The directory that stands for the machine's root: `/etc/x` of a script is `<root>/etc/x` here. */
      readonly root: string;
      /** A file of each thing that is the user's, or the next package's to write over. */
      readonly keptFiles: readonly string[];
      /** A file the package's directory holds that is none of the package's own. */
      readonly installFiles: readonly string[];
      /** A file of each thing the doorway, its updater and its installer wrote outside that directory. */
      readonly stateFiles: readonly string[];
    }

    /** A machine a doorway was installed on and ran on, with stand-ins that record what they were run with. */
    const makeInstalledMachine = (): InstalledMachine => {
      const configuration = machineConfigurationOf();
      const machine: InstalledMachine = {
        root: makeTemporaryDirectory(),
        keptFiles: [join(configuration.latchkeyDirectory, 'permissions.json'), configuration.generationFilePath],
        installFiles: [`/${INSTALL_DIRECTORY}/left-by-the-doorway`],
        stateFiles: [
          configuration.healthFilePath,
          join(configuration.updateRequestDirectory, 'request.env'),
          join(configuration.updateStateDirectory, 'state.json'),
          APT_SOURCES_FILE,
          DEV_KEYRING_FILE,
        ],
      };
      for (const path of [...machine.keptFiles, ...machine.installFiles, ...machine.stateFiles]) {
        writeFileAt(join(machine.root, path), '');
      }
      const record = (name: string): string =>
        `#!/bin/sh\nprintf '%s\\n' "${name} $*" >> '${machine.root}/calls'\n`;
      // sshd runs under one of two names, and the machine here has it under the first.
      writeFileAt(
        join(machine.root, 'bin', 'systemctl'),
        `${record('systemctl')}if [ "$1" = is-active ]; then\n  [ "$3" = ssh ]\n  exit\nfi\n`,
        0o755
      );
      writeFileAt(join(machine.root, '/usr/sbin/nft'), record('nft'), 0o755);
      return machine;
    };

    const runRemovalScript = (machine: InstalledMachine, name: 'prerm' | 'postrm', action: string): ScriptResult => {
      const script = relocateScript(textOf(readUsualPackage().controlFiles, `./${name}`), machine.root);
      return runShell(script, { PATH: `${join(machine.root, 'bin')}:${process.env['PATH'] ?? ''}` }, [action]);
    };

    const remainingFilesOf = (machine: InstalledMachine): readonly string[] =>
      [...machine.keptFiles, ...machine.installFiles, ...machine.stateFiles].filter((path) =>
        existsSync(join(machine.root, path))
      );

    const readCalls = (machine: InstalledMachine): readonly string[] => readRecordedCalls(join(machine.root, 'calls'));

    const POSTRM_UNIT_CALLS = [
      'systemctl unmask supervisor',
      'systemctl disable mngr-bridge-services-firewall',
      'systemctl daemon-reload',
      'systemctl is-active --quiet ssh',
      'systemctl reload ssh',
      'systemctl is-active --quiet sshd',
    ];

    it('stops the doorway and the unit that takes up an update when the package is removed', () => {
      const machine = makeInstalledMachine();

      const result = runRemovalScript(machine, 'prerm', 'remove');

      expect(result).toEqual({ status: 0, stdout: '', stderr: '' });
      expect(readCalls(machine)).toEqual([
        'systemctl disable imbue-doorway-update-resume.service',
        'systemctl disable --now imbue-doorway',
      ]);
    });

    it('leaves the doorway running on an upgrade, which the install that follows restarts', () => {
      const machine = makeInstalledMachine();

      const result = runRemovalScript(machine, 'prerm', 'upgrade');

      expect(result).toEqual({ status: 0, stdout: '', stderr: '' });
      expect(readCalls(machine)).toEqual([]);
    });

    it("keeps, once the package is removed, the updater's state and what apt reads of the repository", () => {
      const machine = makeInstalledMachine();
      // The dev repository's key is no file of the package, so the removal leaves it.
      writeFileAt(join(machine.root, APT_SOURCES_FILE), `Suites: alpha\nSigned-By: ${machine.root}${DEV_KEYRING_FILE}\n`);

      const result = runRemovalScript(machine, 'postrm', 'remove');

      expect(result).toEqual({ status: 0, stdout: '', stderr: '' });
      expect(remainingFilesOf(machine)).toEqual([...machine.keptFiles, ...machine.stateFiles]);
      expect(readCalls(machine)).toEqual(POSTRM_UNIT_CALLS);
    });

    it('removes, once the package is removed, an entry whose key went with the package, which apt could not read by', () => {
      const machine = makeInstalledMachine();
      const releaseKeyring = `${machine.root}/usr/share/keyrings/imbue-doorway-archive-keyring.asc`;
      writeFileAt(join(machine.root, APT_SOURCES_FILE), `Suites: stable\nSigned-By: ${releaseKeyring}\n`);

      const result = runRemovalScript(machine, 'postrm', 'remove');

      expect(result).toEqual({ status: 0, stdout: '', stderr: '' });
      expect(remainingFilesOf(machine)).toEqual([
        ...machine.keptFiles,
        ...machine.stateFiles.filter((path) => path !== APT_SOURCES_FILE),
      ]);
    });

    it("removes the updater's state and what apt reads of the repository on a purge, and keeps what is the user's", () => {
      const machine = makeInstalledMachine();
      const stateDirectory = dirname(machineConfigurationOf().updateStateDirectory);

      const result = runRemovalScript(machine, 'postrm', 'purge');

      expect(result).toEqual({ status: 0, stdout: '', stderr: '' });
      expect(remainingFilesOf(machine)).toEqual(machine.keptFiles);
      expect(existsSync(join(machine.root, stateDirectory))).toBe(false);
      expect(readCalls(machine)).toEqual([...POSTRM_UNIT_CALLS, 'nft delete table inet mngr_bridge_services']);
    });
  });

  describe('its version', () => {
    it("is, for a build that is no release, the doorway's version, the time of its commit and a hash of its content", () => {
      const doorwayVersion = (
        JSON.parse(readFileSync(join(PROJECT_DIRECTORY, 'package.json'), 'utf-8')) as { version: string }
      ).version;

      const { version } = localPackageOf(buildPackage());

      expect(version).toMatch(new RegExp(`^${doorwayVersion.replaceAll('.', '\\.')}~dev\\.20261201T101500\\.[0-9a-f]{12}$`));
      // What an update's request may name.
      expect(version).toMatch(UPDATE_VERSION_PATTERN);
    });

    it('carries the time git holds for its commit, in UTC, when its environment names no time', () => {
      // Committed two hours ahead of UTC.
      const { buildScript } = copyProject('2026-03-04T06:05:06+02:00');

      const { version } = localPackageOf(buildPackage({ buildScript, commitTimeSeconds: null }));

      expect(version).toMatch(/~dev\.20260304T040506\.[0-9a-f]{12}$/);
    });

    it.skipIf(!HAS_DPKG)("sorts a build that is no release before the release, and after an earlier commit's", () => {
      const { buildScript } = copyProject();
      const earlier = localPackageOf(buildPackage({ buildScript, commitTimeSeconds: USUAL_COMMIT_TIME_SECONDS }));
      // A later commit whose content sorts either way: the time decides, and the hash does not.
      const laterBuilds = ['console.log(1);\n', 'console.log(2);\n', 'console.log(3);\n'].map((line) =>
        localPackageOf(
          buildPackage({
            buildScript,
            mainSource: `${USUAL_MAIN_SOURCE}${line}`,
            commitTimeSeconds: USUAL_COMMIT_TIME_SECONDS + 1,
          })
        )
      );

      const release = localPackageOf(buildPackage({ buildScript, extraArguments: ['--release'] }));

      expect(release.version).toMatch(/^[0-9]+\.[0-9]+\.[0-9]+$/);
      expect(isNewerVersion(release.version, earlier.version)).toBe(true);
      for (const later of laterBuilds) {
        expect(isNewerVersion(later.version, earlier.version), later.version).toBe(true);
        expect(isNewerVersion(release.version, later.version), later.version).toBe(true);
      }
    });

    it("is the doorway's own for a release, which is built from committed files alone", () => {
      const { projectDirectory, buildScript } = copyProject();
      const packageJsonPath = join(projectDirectory, 'package.json');
      const packageJson = JSON.parse(readFileSync(packageJsonPath, 'utf-8')) as { version: string };

      const release = buildPackage({ buildScript, architectures: ['amd64', 'arm64'], extraArguments: ['--release'] });
      writeFileSync(packageJsonPath, JSON.stringify({ ...packageJson, version: '9.9.9' }));

      expect(localPackageOf(release, 'amd64')).toEqual({
        filename: `imbue-doorway_${packageJson.version}_amd64.deb`,
        version: packageJson.version,
      });
      expect(localPackageOf(release, 'arm64').version).toBe(packageJson.version);
      expect(() => buildPackage({ buildScript, extraArguments: ['--release'] })).toThrow(
        'A release is built from committed files alone'
      );
    });

    it('is another when anything the package is made of changes', () => {
      const { projectDirectory, buildScript } = copyProject();
      const first = localPackageOf(buildPackage({ buildScript }));
      const withOtherJavaScript = localPackageOf(
        buildPackage({ buildScript, mainSource: `${USUAL_MAIN_SOURCE}console.log(1);\n` })
      );

      const lockfilePath = join(projectDirectory, 'pnpm-lock.yaml');
      writeFileSync(lockfilePath, `${readFileSync(lockfilePath, 'utf-8')}\n# Another dependency.\n`);
      const withOtherDependencies = localPackageOf(buildPackage({ buildScript }));

      expect(first.version).toBe(localPackageOf(buildPackage()).version);
      expect(withOtherJavaScript.version).not.toBe(first.version);
      expect(withOtherDependencies.version).not.toBe(first.version);
    });
  });

  it('gives the same bytes for the same inputs', () => {
    const first = buildPackage();
    const again = buildPackage();

    expect(localPackageOf(again)).toEqual(localPackageOf(first));
    expect(
      readFileSync(join(again.outputDirectory, localPackageOf(again).filename)).equals(
        readFileSync(join(first.outputDirectory, localPackageOf(first).filename))
      )
    ).toBe(true);
    expect(installerOf(again)).toBe(installerOf(first));
  });

  it.skipIf(!isProgramAvailable('dpkg-deb'))('is an archive dpkg reads whole, long paths and all', () => {
    const built = buildPackage();
    const packagePath = join(built.outputDirectory, localPackageOf(built).filename);

    const listing = execFileSync('dpkg-deb', ['--contents', packagePath]).toString('utf-8');
    const fields = execFileSync('dpkg-deb', ['--field', packagePath, 'Package', 'Architecture']).toString('utf-8');

    expect(listing).toContain(`./${INSTALL_DIRECTORY}/node_modules/${LONG_MODULE_PATH}\n`);
    expect(fields).toBe('Package: imbue-doorway\nArchitecture: amd64\n');
  });

  it('leaves the packages of one build in a directory it is built into again', () => {
    const outputDirectory = join(makeTemporaryDirectory(), 'out');
    const first = buildPackage({ outputDirectory, architectures: ['amd64', 'arm64'] });

    const rebuilt = buildPackage({ outputDirectory, mainSource: `${USUAL_MAIN_SOURCE}console.log(1);\n` });

    expect(localPackageOf(rebuilt).filename).not.toBe(localPackageOf(first).filename);
    expect(readdirSync(outputDirectory).sort()).toEqual(
      ['install.sh', localPackageOf(rebuilt).filename, 'manifest.json'].sort()
    );
  });

  it('writes the installer and the manifest alone when it is asked for no package', () => {
    const outputDirectory = join(makeTemporaryDirectory(), 'out');
    // Neither built JavaScript nor anything fetched: what the build of the app has when it runs this.
    const emptyDirectory = makeTemporaryDirectory();

    execFileSync(
      'node',
      [BUILD_SCRIPT, '--no-packages', '--dist', emptyDirectory, '--vendor', emptyDirectory, '--output', outputDirectory],
      { stdio: ['ignore', 'pipe', 'pipe'] }
    );

    expect(readdirSync(outputDirectory).sort()).toEqual(['install.sh', 'manifest.json']);
    expect(JSON.parse(readFileSync(join(outputDirectory, 'manifest.json'), 'utf-8'))).toEqual({
      installer_filename: 'install.sh',
      machine_generation: 2,
      known_policy_format: MACHINE_POLICY_FORMAT_VERSION,
      local_packages: {},
    });
    expect(readdirSync(emptyDirectory)).toEqual([]);
  });

  it('builds when it is run through a symbolic link to its directory', () => {
    const linkedProject = join(makeTemporaryDirectory(), 'doorway');
    symlinkSync(join(dirname(BUILD_SCRIPT), '..'), linkedProject);

    const built = buildPackage({ buildScript: join(linkedProject, 'package', 'build.mjs') });

    expect(readdirSync(built.outputDirectory)).toContain(localPackageOf(built).filename);
  });

  it("refuses to build without the doorway's built JavaScript", () => {
    const vendorDirectory = join(makeTemporaryDirectory(), 'vendor');
    writeStandInVendor(vendorDirectory, ['amd64']);
    const distDirectory = writeStandInDist();
    rmSync(join(distDirectory, 'main.js'));

    expect(() =>
      execFileSync(
        'node',
        [BUILD_SCRIPT, '--offline', '--dist', distDirectory, '--vendor', vendorDirectory, '--output', vendorDirectory],
        { stdio: ['ignore', 'pipe', 'pipe'] }
      )
    ).toThrow('build the doorway before its package');
  });
});
