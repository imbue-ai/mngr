// Builds the machine's package: imbue-doorway_<version>_all.deb, the
// bootstrap script that installs it, and a manifest that names both.
//
// The archive is written here, byte for byte, so the build runs wherever the
// app is built (dpkg-deb exists only on Debian) and gives the same bytes for
// the same inputs. The package's version is the doorway's version followed by
// a hash of everything in it, so `dpkg -l imbue-doorway` on a machine says
// exactly which build it runs.
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';

const PACKAGE_DIRECTORY = dirname(fileURLToPath(import.meta.url));
const PROJECT_DIRECTORY = join(PACKAGE_DIRECTORY, '..');
const TREE_DIRECTORY = join(PACKAGE_DIRECTORY, 'tree');
const CONTROL_DIRECTORY_NAME = 'DEBIAN';

const PACKAGE_NAME = 'imbue-doorway';
const INSTALL_DIR = '/usr/lib/imbue-doorway';
// The generation of the machine software this package is: what its postinst
// records, and the only generation its bootstrap installs on.
const MACHINE_GENERATION = 2;
// The newest format of a machine's policy this package's doorway knows, which
// is the one it writes (MACHINE_POLICY_FORMAT_VERSION in src/policy/policyFile.ts:
// a test holds the two equal). Its bootstrap installs over no policy stamped
// with a later one, which this doorway would answer a desktop as a policy of a
// format it knows.
const KNOWN_POLICY_FORMAT = 2;
// The machine's latchkey directory, which holds the policy and the stamp of its format.
const LATCHKEY_DIRECTORY = '/root/.latchkey';
// A fixed time for every member of the archive, so the same inputs give the
// same bytes.
const ARCHIVE_MTIME_SECONDS = 1_704_067_200;
const VERSION_HASH_LENGTH = 12;

// The packages of the envelope's encryption, which a machine downloads beside latchkey at the versions the
// doorway's package.json pins. All three are named: the third is what the other two share.
const HPKE_PACKAGE_NAMES = ['@hpke/core', '@hpke/dhkem-x25519', '@hpke/common'];

// What the package depends on: its control file declares them, and the bootstrap installs the missing ones.
const DEBIAN_DEPENDENCIES = ['curl', 'ca-certificates', 'nftables'];

const STATIC_CONTEXT = {
  install_dir: INSTALL_DIR,
  runtime_dir: '/run/mngr-latchkey',
  owner_socket_dir: '/run/imbue-doorway',
  agent_port: '1989',
  signed_port: '1990',
  authorized_keys_path: '/root/.ssh/authorized_keys',
  host_key_path: '/etc/ssh/ssh_host_ed25519_key',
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
  curl_router_path: '/usr/local/bin/latchkey-curl-router',
  curl_impersonate_path: '/usr/local/bin/curl-impersonate',
  curl_version_stamp_path: '/usr/local/bin/.latchkey-curl-version',
  plugin_commit_stamp_filename: '.mngr-latchkey-commit',
  plugin_skipped_message_prefix: 'imbue-doorway: skipped latchkey plugin ',
  device_announcement_interval_seconds: '30',
  max_body_size_bytes: String(512 * 1024 * 1024),
  debian_dependencies: DEBIAN_DEPENDENCIES.join(' '),
  debian_depends: DEBIAN_DEPENDENCIES.join(', '),
  outcome_done: 'MNGR_LATCHKEY_OUTCOME=DONE',
  outcome_machine_newer: 'MNGR_LATCHKEY_OUTCOME=MACHINE_NEWER',
};

function parseArguments(argv) {
  const options = {
    distDirectory: join(PROJECT_DIRECTORY, 'dist'),
    outputDirectory: join(PROJECT_DIRECTORY, 'dist-package'),
  };
  const nameByFlag = { '--dist': 'distDirectory', '--output': 'outputDirectory' };
  for (let index = 0; index < argv.length; index += 2) {
    const name = nameByFlag[argv[index]];
    const value = argv[index + 1];
    if (name === undefined || value === undefined) {
      throw new Error(`Usage: build.mjs [--dist <dir>] [--output <dir>]`);
    }
    options[name] = value;
  }
  return options;
}

/** Every file under a directory, as paths relative to it with forward slashes, sorted. */
function listFiles(directory) {
  const found = [];
  const walk = (current) => {
    for (const entry of readdirSync(current, { withFileTypes: true })) {
      const path = join(current, entry.name);
      if (entry.isDirectory()) {
        walk(path);
      } else if (entry.isFile()) {
        found.push(relative(directory, path).split(sep).join('/'));
      }
    }
  };
  walk(directory);
  return found.sort();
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

function octal(value, width) {
  return value.toString(8).padStart(width - 1, '0') + '\0';
}

/** Split a path over the header's two name fields, at a slash. */
function splitTarName(path) {
  if (Buffer.byteLength(path) <= 100) {
    return { name: path, prefix: '' };
  }
  for (let index = path.indexOf('/'); index !== -1; index = path.indexOf('/', index + 1)) {
    const prefix = path.slice(0, index);
    const name = path.slice(index + 1);
    if (Buffer.byteLength(prefix) <= 155 && Buffer.byteLength(name) <= 100 && name !== '') {
      return { name, prefix };
    }
  }
  throw new Error(`The path ${path} is too long for a tar header.`);
}

function tarHeader(path, mode, size, typeFlag) {
  const header = Buffer.alloc(512);
  const { name, prefix } = splitTarName(path);
  header.write(name, 0, 100, 'utf-8');
  header.write(octal(mode, 8), 100, 8, 'ascii');
  header.write(octal(0, 8), 108, 8, 'ascii');
  header.write(octal(0, 8), 116, 8, 'ascii');
  header.write(octal(size, 12), 124, 12, 'ascii');
  header.write(octal(ARCHIVE_MTIME_SECONDS, 12), 136, 12, 'ascii');
  header.write('        ', 148, 8, 'ascii');
  header.write(typeFlag, 156, 1, 'ascii');
  header.write('ustar\0', 257, 6, 'ascii');
  header.write('00', 263, 2, 'ascii');
  header.write('root', 265, 32, 'ascii');
  header.write('root', 297, 32, 'ascii');
  header.write(prefix, 345, 155, 'utf-8');
  let checksum = 0;
  for (const byte of header) {
    checksum += byte;
  }
  header.write(checksum.toString(8).padStart(6, '0') + '\0 ', 148, 8, 'ascii');
  return header;
}

/** A gzipped tar of files (a map of path to bytes), with an entry for every directory above them. */
function tarGz(contentByPath) {
  const directories = new Set(['./']);
  for (const path of contentByPath.keys()) {
    const segments = path.split('/');
    for (let count = 1; count < segments.length; count += 1) {
      directories.add(`./${segments.slice(0, count).join('/')}/`);
    }
  }
  const blocks = [];
  for (const directory of [...directories].sort()) {
    blocks.push(tarHeader(directory, 0o755, 0, '5'));
  }
  for (const path of [...contentByPath.keys()].sort()) {
    const content = contentByPath.get(path);
    // A script is executable; everything else is not.
    const mode = content.subarray(0, 2).toString('latin1') === '#!' ? 0o755 : 0o644;
    blocks.push(tarHeader(`./${path}`, mode, content.length, '0'));
    blocks.push(content);
    blocks.push(Buffer.alloc((512 - (content.length % 512)) % 512));
  }
  blocks.push(Buffer.alloc(1024));
  return gzipSync(Buffer.concat(blocks), { level: 9 });
}

function arMember(name, content) {
  const header = Buffer.from(
    name.padEnd(16) +
      String(ARCHIVE_MTIME_SECONDS).padEnd(12) +
      '0'.padEnd(6) +
      '0'.padEnd(6) +
      '100644'.padEnd(8) +
      String(content.length).padEnd(10) +
      '`\n',
    'ascii'
  );
  return Buffer.concat([header, content, Buffer.alloc(content.length % 2, '\n')]);
}

function debArchive(controlTarGz, dataTarGz) {
  return Buffer.concat([
    Buffer.from('!<arch>\n', 'ascii'),
    arMember('debian-binary', Buffer.from('2.0\n', 'ascii')),
    arMember('control.tar.gz', controlTarGz),
    arMember('data.tar.gz', dataTarGz),
  ]);
}

function shellQuote(value) {
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

/** The lines of the postinst that the pins decide. */
function pinContext(pins) {
  const pluginCalls = (functionName, plugin) =>
    functionName === '_dw_start_plugin_download'
      ? `${functionName} ${shellQuote(plugin.name)} ${shellQuote(`https://github.com/${plugin.repository}/archive/${plugin.commit}.tar.gz`)} ${shellQuote(plugin.commit)}`
      : `${functionName} ${shellQuote(plugin.name)} ${shellQuote(plugin.commit)}`;
  return {
    minimum_node_major_version: String(pins.minimum_node_major_version),
    node_major_version: String(pins.node_major_version),
    curl_shims_repository: pins.curl_shims.repository,
    curl_shims_version: pins.curl_shims.version,
    curl_shims_cases: pins.curl_shims.builds
      .map((build) => `  ${build.uname_pattern}) _dw_triple=${build.triple}; _dw_sha256=${build.sha256} ;;`)
      .join('\n'),
    plugin_download_calls: pins.plugins.map((plugin) => pluginCalls('_dw_start_plugin_download', plugin)).join('\n'),
    plugin_install_calls: pins.plugins.map((plugin) => pluginCalls('_dw_install_plugin', plugin)).join('\n'),
  };
}

/**
 * The npm packages a machine installs beside the doorway, each as `name@version`: the latchkey the pins name,
 * and the HPKE packages at the exact versions package.json names. A range is refused: the machine's install
 * has no lockfile to hold a range to one version.
 */
function nodePackages(pins, dependencies) {
  const hpkePackages = HPKE_PACKAGE_NAMES.map((name) => {
    const version = dependencies[name];
    if (typeof version !== 'string' || !/^[0-9]+\.[0-9]+\.[0-9]+$/.test(version)) {
      throw new Error(`package.json must pin ${name} to one exact version, not ${String(version)}.`);
    }
    return `${name}@${version}`;
  });
  return [`latchkey@${pins.latchkey_version}`, ...hpkePackages];
}

export function buildPackage(options) {
  const { distDirectory, outputDirectory } = options;
  if (!existsSync(join(distDirectory, 'main.js'))) {
    throw new Error(`${distDirectory} holds no main.js: build the doorway before its package.`);
  }
  const packageJson = JSON.parse(readFileSync(join(PROJECT_DIRECTORY, 'package.json'), 'utf-8'));
  const doorwayVersion = packageJson.version;
  const pinsText = readFileSync(join(PACKAGE_DIRECTORY, 'pins.json'), 'utf-8');
  const pins = JSON.parse(pinsText);
  const installedNodePackages = nodePackages(pins, packageJson.dependencies);
  const bootstrapTemplate = readFileSync(join(PACKAGE_DIRECTORY, 'bootstrap.sh.template'), 'utf-8');
  const treePaths = listFiles(TREE_DIRECTORY);
  const distPaths = listFiles(distDirectory);

  // Everything the package is made of, in a fixed order.
  const versionHash = createHash('sha256');
  versionHash.update(JSON.stringify(STATIC_CONTEXT));
  versionHash.update(pinsText);
  versionHash.update(JSON.stringify(installedNodePackages));
  versionHash.update(bootstrapTemplate);
  for (const path of treePaths) {
    versionHash.update(`tree/${path}\0`).update(readFileSync(join(TREE_DIRECTORY, path)));
  }
  for (const path of distPaths) {
    versionHash.update(`dist/${path}\0`).update(readFileSync(join(distDirectory, path)));
  }
  const packageVersion = `${doorwayVersion}+${versionHash.digest('hex').slice(0, VERSION_HASH_LENGTH)}`;

  const context = {
    ...STATIC_CONTEXT,
    ...pinContext(pins),
    node_packages: installedNodePackages.map(shellQuote).join(' '),
    node_packages_stamp: shellQuote(installedNodePackages.join(' ')),
    package_version: packageVersion,
  };

  const controlFiles = new Map();
  const dataFiles = new Map();
  for (const path of treePaths) {
    const rendered = Buffer.from(render(readFileSync(join(TREE_DIRECTORY, path), 'utf-8'), context), 'utf-8');
    if (path.startsWith(`${CONTROL_DIRECTORY_NAME}/`)) {
      controlFiles.set(path.slice(CONTROL_DIRECTORY_NAME.length + 1), rendered);
    } else {
      dataFiles.set(path, rendered);
    }
  }
  const installPrefix = INSTALL_DIR.slice(1);
  for (const path of distPaths) {
    dataFiles.set(`${installPrefix}/dist/${path}`, readFileSync(join(distDirectory, path)));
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

  const packageFilename = `${PACKAGE_NAME}_${packageVersion}_all.deb`;
  const bootstrapFilename = 'bootstrap.sh';
  mkdirSync(outputDirectory, { recursive: true });
  // The package of an earlier build has another version in its name, and the
  // manifest written below no longer names it.
  for (const name of readdirSync(outputDirectory)) {
    if (name.startsWith(`${PACKAGE_NAME}_`) && name.endsWith('_all.deb') && name !== packageFilename) {
      rmSync(join(outputDirectory, name));
    }
  }
  writeFileSync(join(outputDirectory, packageFilename), debArchive(tarGz(controlFiles), tarGz(dataFiles)));
  writeFileSync(join(outputDirectory, bootstrapFilename), render(bootstrapTemplate, context));
  const manifest = {
    package_name: PACKAGE_NAME,
    package_version: packageVersion,
    package_filename: packageFilename,
    bootstrap_filename: bootstrapFilename,
    machine_generation: MACHINE_GENERATION,
    known_policy_format: KNOWN_POLICY_FORMAT,
    plugin_skipped_message_prefix: STATIC_CONTEXT.plugin_skipped_message_prefix,
  };
  writeFileSync(join(outputDirectory, 'manifest.json'), JSON.stringify(manifest, null, 2) + '\n');
  return manifest;
}

// A module's URL has its symbolic links resolved, and the path a script was run by does not.
const isRunAsScript =
  process.argv[1] !== undefined && fileURLToPath(import.meta.url) === realpathSync(process.argv[1]);
if (isRunAsScript) {
  const manifest = buildPackage(parseArguments(process.argv.slice(2)));
  process.stdout.write(`${manifest.package_filename}\n`);
}
