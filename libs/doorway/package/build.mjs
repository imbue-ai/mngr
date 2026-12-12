// Builds the machine's package, imbue-doorway_<version>_<architecture>.deb for
// each architecture asked for, with the script that installs the doorway on a
// machine and a manifest that names what was written.
//
// A package carries everything the doorway runs, so a machine downloads the
// package and nothing else. The build has two stages. The first fetches what
// this project does not hold into the vendor directory, each thing held to
// its pin (vendor.mjs). The second puts a package together from the built
// JavaScript, the tree and the vendor directory, reaches no network, and
// gives the same bytes for the same inputs (archive.mjs).
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { debArchive, isElf } from './archive.mjs';
import { listFiles } from './files.mjs';
import { INPUTS_DIGEST_FILENAME } from './inputs.mjs';
import { ARCHITECTURES, CURL_PROGRAM_NAMES, NODE_PROGRAM_PATH, fetchVendor, vendorLayout } from './vendor.mjs';

const PACKAGE_DIRECTORY = dirname(fileURLToPath(import.meta.url));
const PROJECT_DIRECTORY = join(PACKAGE_DIRECTORY, '..');
const TREE_DIRECTORY = join(PACKAGE_DIRECTORY, 'tree');
const KEYS_DIRECTORY = join(PACKAGE_DIRECTORY, 'keys');
const CONTROL_DIRECTORY_NAME = 'DEBIAN';

const PACKAGE_NAME = 'imbue-doorway';
const INSTALLER_FILENAME = 'install.sh';
const INSTALL_DIR = '/usr/lib/imbue-doorway';
// What the package keeps on a machine that is neither its own files nor the user's.
const STATE_DIR = '/var/lib/imbue-doorway';
const DEFAULT_ARCHITECTURE = 'amd64';
// The generation of the machine software this package is: what its postinst
// records, and the only generation its installer installs on.
const MACHINE_GENERATION = 2;
// The newest format of a machine's policy this package's doorway knows, which
// is the one it writes (MACHINE_POLICY_FORMAT_VERSION in src/policy/policyFile.ts:
// a test holds the two equal). The package is installed over no policy stamped
// with a later one, which this doorway would answer a client as a policy of a
// format it knows.
const KNOWN_POLICY_FORMAT = 2;
const LATCHKEY_DIRECTORY = '/root/.latchkey';
const VERSION_HASH_LENGTH = 12;
const RELEASE_VERSION_PATTERN = /^[0-9]+\.[0-9]+\.[0-9]+$/;
// The file inside a plugin's directory that names the commit it is at.
const PLUGIN_COMMIT_STAMP_FILENAME = '.mngr-latchkey-commit';
const RELEASE_KEYRING_FILENAME = 'imbue-doorway-archive-keyring.asc';
const DEV_KEYRING_FILENAME = 'imbue-doorway-dev-archive-keyring.asc';
const RELEASE_KEYRING_PATH = `/usr/share/keyrings/${RELEASE_KEYRING_FILENAME}`;
// The two repositories are served from two Cloudflare accounts: the release one by the apt mirror, in
// production's, and the dev one by an instance of the same Worker in the dev tier's, so that nothing which
// publishes a development build holds a credential of production.
const RELEASE_REPOSITORY_URL = 'https://apt.imbuepackages.com/doorway/release';
const DEV_REPOSITORY_URL = 'https://doorway-dev-repository.imbue-backups-dev.workers.dev/doorway/dev';

// The most memory the doorway and the programs it starts may use on a machine,
// past which the kernel kills it and systemd starts it again. A machine keeps
// 1024 MiB back from its workspace's container for everything outside it, of
// which about half is in use before the doorway is counted.
const MEMORY_MAX_MEBIBYTES = 384;
// The largest request body the doorway's gateway reads: a larger one is
// answered a 413 where it would otherwise have the doorway killed at the limit
// above. The gateway reads a request's body whole and hands it to a curl that
// reads it whole again, so a request costs the doorway several times its body
// while it is handled (the README has the measurements), and this is what two
// requests at once stay under the limit with. A git push through the gateway
// carries its packfile as one such body.
// https://github.com/imbue-ai/latchkey/issues/241 asks for the body to be
// streamed into curl, with which this can be raised.
const MAX_BODY_SIZE_MEBIBYTES = 32;

// What the package depends on: only what the doorway needs to run and Debian's stable release offers. The
// installer and the updater have apt resolve these relations from the machine's own sources before the
// doorway is installed, so a later release may add one or raise a version. What Debian does not offer goes
// inside the package, and anything else a release wants changed on a machine is that release's own
// maintenance step (README.md, "What a release may depend on"). A relation never has an upper bound: the
// previous package is put back over whatever a newer one had upgraded.
const DEBIAN_DEPENDENCIES = ['curl', 'ca-certificates', 'nftables'];

// The packages no plan of apt's may remove for the doorway's sake, as the patterns of a shell `case`: the
// container runtime, the SSH server and the kernel, without which a machine runs no workspace or cannot be
// reached.
const PACKAGES_A_MACHINE_CANNOT_LOSE = [
  'docker-ce',
  'docker-ce-cli',
  'docker.io',
  'containerd.io',
  'containerd',
  'openssh-server',
  'linux-image-*',
];

const STATIC_CONTEXT = {
  package_name: PACKAGE_NAME,
  install_dir: INSTALL_DIR,
  node_path: `${INSTALL_DIR}/node/${NODE_PROGRAM_PATH}`,
  curl_router_path: `${INSTALL_DIR}/bin/latchkey-curl-router`,
  packaged_plugins_dir: `${INSTALL_DIR}/plugins`,
  updater_path: `${INSTALL_DIR}/libexec/update`,
  runtime_dir: '/run/mngr-latchkey',
  owner_socket_dir: '/run/imbue-doorway',
  health_file: '/run/imbue-doorway/health',
  state_dir: STATE_DIR,
  update_state_dir: `${STATE_DIR}/update`,
  update_request_dir: '/run/imbue-doorway-update',
  systemctl_path: '/usr/bin/systemctl',
  apt_sources_file: '/etc/apt/sources.list.d/imbue-doorway.sources',
  // Where apt keeps the doorway's own index, apart from the machine's lists.
  apt_lists_dir: `${STATE_DIR}/apt-lists`,
  release_repository_url: RELEASE_REPOSITORY_URL,
  release_keyring_path: RELEASE_KEYRING_PATH,
  dev_repository_url: DEV_REPOSITORY_URL,
  dev_keyring_path: '/etc/apt/keyrings/imbue-doorway-dev.asc',
  agent_port: '1989',
  signed_port: '1990',
  authorized_keys_path: '/root/.ssh/authorized_keys',
  generation_file: '/etc/mngr-machine/generation',
  machine_generation: String(MACHINE_GENERATION),
  latchkey_directory: LATCHKEY_DIRECTORY,
  policy_format_file: `${LATCHKEY_DIRECTORY}/permissions-format-version`,
  known_policy_format: String(KNOWN_POLICY_FORMAT),
  firewall_unit_name: 'mngr-bridge-services-firewall',
  nft_table_name: 'mngr_bridge_services',
  nft_binary_path: '/usr/sbin/nft',
  docker_bridge_interface_name: 'docker0',
  app_name_prefix: 'Imbue',
  plugin_commit_stamp_filename: PLUGIN_COMMIT_STAMP_FILENAME,
  device_announcement_interval_seconds: '30',
  max_body_size_bytes: String(MAX_BODY_SIZE_MEBIBYTES * 1024 * 1024),
  memory_max_mebibytes: String(MEMORY_MAX_MEBIBYTES),
  debian_depends: DEBIAN_DEPENDENCIES.join(', '),
  packages_a_machine_cannot_lose: PACKAGES_A_MACHINE_CANNOT_LOSE.join('|'),
  outcome_done: 'MNGR_LATCHKEY_OUTCOME=DONE',
  outcome_machine_newer: 'MNGR_LATCHKEY_OUTCOME=MACHINE_NEWER',
  outcome_repository_not_read: 'MNGR_LATCHKEY_OUTCOME=REPOSITORY_NOT_READ',
  outcome_version_not_listed: 'MNGR_LATCHKEY_OUTCOME=VERSION_NOT_LISTED',
  note_repository_not_followed: 'MNGR_LATCHKEY_NOTE=REPOSITORY_NOT_FOLLOWED',
};

const USAGE =
  'Usage: build.mjs [--arch amd64|arm64]... [--release] [--no-packages] [--offline] ' +
  '[--dist <dir>] [--output <dir>] [--vendor <dir>]';

function parseArguments(argv) {
  const options = {
    distDirectory: join(PROJECT_DIRECTORY, 'dist'),
    outputDirectory: join(PROJECT_DIRECTORY, 'dist-package'),
    vendorDirectory: join(PROJECT_DIRECTORY, '.package-cache'),
    architectures: [],
    isRelease: false,
    isWithPackages: true,
    isOffline: false,
  };
  const directoryByFlag = { '--dist': 'distDirectory', '--output': 'outputDirectory', '--vendor': 'vendorDirectory' };
  const assignmentByFlag = {
    '--release': { isRelease: true },
    '--no-packages': { isWithPackages: false },
    '--offline': { isOffline: true },
  };
  for (let index = 0; index < argv.length; index += 1) {
    const flag = argv[index];
    if (flag in assignmentByFlag) {
      Object.assign(options, assignmentByFlag[flag]);
      continue;
    }
    index += 1;
    const value = argv[index];
    if (value === undefined) {
      throw new Error(USAGE);
    }
    if (flag === '--arch' && value in ARCHITECTURES) {
      if (!options.architectures.includes(value)) {
        options.architectures.push(value);
      }
    } else if (flag in directoryByFlag) {
      options[directoryByFlag[flag]] = value;
    } else {
      throw new Error(USAGE);
    }
  }
  if (options.architectures.length === 0) {
    options.architectures.push(DEFAULT_ARCHITECTURE);
  }
  return options;
}

/** Fill `{{ name }}` placeholders from the context, and refuse one the context does not hold. */
function render(template, context) {
  return template.replace(/\{\{ ([a-z_]+) \}\}/g, (_match, name) => {
    if (!(name in context)) {
      throw new Error(`The template names {{ ${name} }}, which the build does not define.`);
    }
    return context[name];
  });
}

function git(...gitArguments) {
  return execFileSync('git', gitArguments, { cwd: PROJECT_DIRECTORY, stdio: ['ignore', 'pipe', 'pipe'] })
    .toString('utf-8')
    .trim();
}

/**
 * When the commit a development build is made from was committed, as
 * YYYYMMDDTHHMMSS in UTC. SOURCE_DATE_EPOCH takes its place where it is set,
 * which is how a build outside a git checkout is given a time.
 */
function commitTimestamp() {
  const seconds = Number(process.env['SOURCE_DATE_EPOCH'] ?? git('log', '-1', '--format=%ct'));
  if (!Number.isSafeInteger(seconds) || seconds < 0) {
    throw new Error('The time of the commit this build is made from is not a whole number of seconds.');
  }
  return new Date(seconds * 1000)
    .toISOString()
    .replace(/\.[0-9]+Z$/, '')
    .replace(/[-:]/g, '');
}

/**
 * The version of the packages this build writes. A release is the doorway's
 * own version. Any other build is that version followed by `~dev.`, which dpkg
 * sorts before the release, then the time of its commit, so a later commit's
 * build is the newer, then a hash of what the package is made of.
 */
function packageVersion(doorwayVersion, isRelease, contentHash) {
  if (!RELEASE_VERSION_PATTERN.test(doorwayVersion)) {
    throw new Error(`The version in package.json, ${String(doorwayVersion)}, is not of the form X.Y.Z.`);
  }
  if (!isRelease) {
    return `${doorwayVersion}~dev.${commitTimestamp()}.${contentHash}`;
  }
  const uncommitted = git('status', '--porcelain', '--', '.');
  if (uncommitted !== '') {
    throw new Error(`A release is built from committed files alone, and these are not:\n${uncommitted}`);
  }
  return doorwayVersion;
}

/** The files of a vendored directory, each read and filed under a path of the package. */
function addDirectory(dataFiles, sourceDirectory, packagePath) {
  if (!existsSync(sourceDirectory)) {
    throw new Error(`${sourceDirectory} does not exist: build without --offline to fetch it.`);
  }
  for (const path of listFiles(sourceDirectory)) {
    dataFiles.set(`${packagePath}/${path}`, readFileSync(join(sourceDirectory, path)));
  }
}

/** Refuse a compiled program or library of another architecture, which the machine could not run. */
function checkPrograms(dataFiles, architecture) {
  const { elfMachine } = ARCHITECTURES[architecture];
  for (const [path, content] of dataFiles) {
    if (isElf(content) && content.readUInt16LE(18) !== elfMachine) {
      throw new Error(`${path} is not a program for ${architecture}.`);
    }
  }
}

/** One architecture's package: the tree, the built JavaScript, and what the vendor directory holds for it. */
function assemblePackage({ architecture, version, doorwayVersion, pins, layout, treeFiles, distFiles, releaseKeyring }) {
  const context = { ...STATIC_CONTEXT, package_version: version, debian_architecture: architecture };
  const controlFiles = new Map();
  const dataFiles = new Map();
  for (const [path, content] of treeFiles) {
    const rendered = Buffer.from(render(content.toString('utf-8'), context), 'utf-8');
    if (path.startsWith(`${CONTROL_DIRECTORY_NAME}/`)) {
      controlFiles.set(path.slice(CONTROL_DIRECTORY_NAME.length + 1), rendered);
    } else {
      dataFiles.set(path, rendered);
    }
  }
  const installPrefix = INSTALL_DIR.slice(1);
  for (const [path, content] of distFiles) {
    dataFiles.set(`${installPrefix}/dist/${path}`, content);
  }
  // What makes the modules beside it ES modules, and what the doorway reads
  // its own version from.
  dataFiles.set(
    `${installPrefix}/package.json`,
    Buffer.from(
      JSON.stringify({ name: PACKAGE_NAME, version: doorwayVersion, private: true, type: 'module' }, null, 2) + '\n',
      'utf-8'
    )
  );
  addDirectory(dataFiles, layout.nodeDirectory, `${installPrefix}/node`);
  addDirectory(dataFiles, layout.curlDirectory, `${installPrefix}/bin`);
  addDirectory(dataFiles, layout.nodeModulesDirectory, `${installPrefix}/node_modules`);
  for (const plugin of pins.plugins) {
    const pluginPath = `${installPrefix}/plugins/${plugin.name}`;
    addDirectory(dataFiles, layout.pluginDirectories.get(plugin.name), pluginPath);
    dataFiles.set(`${pluginPath}/${PLUGIN_COMMIT_STAMP_FILENAME}`, Buffer.from(`${plugin.commit}\n`, 'utf-8'));
  }
  dataFiles.set(RELEASE_KEYRING_PATH.slice(1), releaseKeyring);
  for (const path of [`node/${NODE_PROGRAM_PATH}`, ...CURL_PROGRAM_NAMES.map((name) => `bin/${name}`)]) {
    const program = dataFiles.get(`${installPrefix}/${path}`);
    if (program === undefined || !isElf(program)) {
      throw new Error(`The vendor directory holds no program for ${INSTALL_DIR}/${path}.`);
    }
  }
  checkPrograms(dataFiles, architecture);
  return debArchive(controlFiles, dataFiles);
}

function readFiles(directory) {
  return new Map(listFiles(directory).map((path) => [path, readFileSync(join(directory, path))]));
}

/** The script that installs the doorway on a machine, which carries both repositories' public keys. */
function renderInstaller(releaseKeyring, devKeyring) {
  const template = readFileSync(join(PACKAGE_DIRECTORY, 'install.sh.template'), 'utf-8');
  return render(template, {
    ...STATIC_CONTEXT,
    release_keyring: releaseKeyring.toString('utf-8').trimEnd(),
    dev_keyring: devKeyring.toString('utf-8').trimEnd(),
  });
}

export async function buildPackage(options) {
  const { distDirectory, outputDirectory, vendorDirectory, isRelease, isWithPackages, isOffline } = options;
  const architectures = isWithPackages ? options.architectures : [];
  const releaseKeyring = readFileSync(join(KEYS_DIRECTORY, RELEASE_KEYRING_FILENAME));
  const devKeyring = readFileSync(join(KEYS_DIRECTORY, DEV_KEYRING_FILENAME));

  const localPackages = {};
  const archiveByFilename = new Map();
  if (architectures.length > 0) {
    if (!existsSync(join(distDirectory, 'main.js'))) {
      throw new Error(`${distDirectory} holds no main.js: build the doorway before its package.`);
    }
    const doorwayVersion = JSON.parse(readFileSync(join(PROJECT_DIRECTORY, 'package.json'), 'utf-8')).version;
    const pinsText = readFileSync(join(PACKAGE_DIRECTORY, 'pins.json'), 'utf-8');
    const pins = JSON.parse(pinsText);
    const lockfileText = readFileSync(join(PROJECT_DIRECTORY, 'pnpm-lock.yaml'), 'utf-8');
    const treeFiles = readFiles(TREE_DIRECTORY);
    const distFiles = readFiles(distDirectory);

    // Everything a package is made of, in a fixed order. The pins and the
    // lockfile stand for what they fix, so the two architectures' packages of
    // one build have one version.
    const contentHash = createHash('sha256');
    contentHash.update(JSON.stringify(STATIC_CONTEXT));
    contentHash.update(pinsText);
    contentHash.update(lockfileText);
    contentHash.update(releaseKeyring);
    for (const [path, content] of treeFiles) {
      contentHash.update(`tree/${path}\0`).update(content);
    }
    for (const [path, content] of distFiles) {
      contentHash.update(`dist/${path}\0`).update(content);
    }
    const version = packageVersion(doorwayVersion, isRelease, contentHash.digest('hex').slice(0, VERSION_HASH_LENGTH));

    if (!isOffline) {
      await fetchVendor({
        projectDirectory: PROJECT_DIRECTORY,
        vendorDirectory,
        pins,
        lockfileText,
        architectures,
      });
    }
    for (const architecture of architectures) {
      const layout = vendorLayout({ vendorDirectory, pins, lockfileText, architecture });
      const filename = `${PACKAGE_NAME}_${version}_${architecture}.deb`;
      archiveByFilename.set(
        filename,
        assemblePackage({ architecture, version, doorwayVersion, pins, layout, treeFiles, distFiles, releaseKeyring })
      );
      localPackages[architecture] = { filename, version };
    }
  }

  mkdirSync(outputDirectory, { recursive: true });
  // What an earlier build recorded of its inputs says nothing of what is
  // written below. A build that knows its inputs records them once this one
  // is done (scripts/build-package.mjs).
  rmSync(join(outputDirectory, INPUTS_DIGEST_FILENAME), { force: true });
  // A package of an earlier build has another version in its name, and the
  // manifest written below does not name it.
  for (const name of readdirSync(outputDirectory)) {
    if (name.startsWith(`${PACKAGE_NAME}_`) && name.endsWith('.deb') && !archiveByFilename.has(name)) {
      rmSync(join(outputDirectory, name));
    }
  }
  for (const [filename, archive] of archiveByFilename) {
    writeFileSync(join(outputDirectory, filename), archive);
  }
  writeFileSync(join(outputDirectory, INSTALLER_FILENAME), renderInstaller(releaseKeyring, devKeyring));
  const manifest = {
    installer_filename: INSTALLER_FILENAME,
    machine_generation: MACHINE_GENERATION,
    known_policy_format: KNOWN_POLICY_FORMAT,
    local_packages: localPackages,
  };
  writeFileSync(join(outputDirectory, 'manifest.json'), JSON.stringify(manifest, null, 2) + '\n');
  return manifest;
}

// A module's URL has its symbolic links resolved, and the path a script was run by does not.
const isRunAsScript =
  process.argv[1] !== undefined && fileURLToPath(import.meta.url) === realpathSync(process.argv[1]);
if (isRunAsScript) {
  const manifest = await buildPackage(parseArguments(process.argv.slice(2)));
  const written = [manifest.installer_filename, ...Object.values(manifest.local_packages).map((entry) => entry.filename)];
  process.stdout.write(`${written.join('\n')}\n`);
}
