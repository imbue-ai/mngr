import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import { dirname, join, relative } from 'node:path';

import { describe, expect, it } from 'vitest';

import {
  APT_SOURCES_FILE,
  DEV_KEYRING_FILE,
  KNOWN_POLICY_FORMAT_STAMPS,
  MACHINE_POLICY_FORMAT_FILE,
  MALFORMED_POLICY_FORMAT_STAMPS,
  PACKAGE_DIRECTORY,
  UNKNOWN_POLICY_FORMAT_STAMPS,
  installerOf,
  isProgramAvailable,
  readUsualPackage,
  relocateScript,
  runShell,
  writeFileAt,
  type ScriptResult,
} from './packageSupport.js';
import { makeTemporaryDirectory, readRecordedCalls } from './support.js';

const GENERATION_FILE = '/etc/mngr-machine/generation';
const UPDATER_FILE = '/usr/lib/imbue-doorway/libexec/update';
const UPDATER_LOCK_FILE = '/var/lib/imbue-doorway/update/lock';
const RELEASE_KEYRING_FILE = '/usr/share/keyrings/imbue-doorway-archive-keyring.asc';
/** Where the installer has apt keep the doorway's index, apart from the machine's own lists. */
const APT_LISTS_DIRECTORY = '/var/lib/imbue-doorway/apt-lists';
const APT_ARCHIVES_DIRECTORY = '/var/cache/apt/archives';
const OUTCOME_DONE = 'MNGR_LATCHKEY_OUTCOME=DONE\n';
const OUTCOME_MACHINE_NEWER = 'MNGR_LATCHKEY_OUTCOME=MACHINE_NEWER\n';
const OUTCOME_REPOSITORY_NOT_READ = 'MNGR_LATCHKEY_OUTCOME=REPOSITORY_NOT_READ\n';
const OUTCOME_VERSION_NOT_LISTED = 'MNGR_LATCHKEY_OUTCOME=VERSION_NOT_LISTED\n';
const NOTE_REPOSITORY_NOT_FOLLOWED = 'MNGR_LATCHKEY_NOTE=REPOSITORY_NOT_FOLLOWED\n';
/** The one version the repository's index lists, where a test names no other. */
const LISTED_VERSION = '0.1.0~dev.20261201T101500.4f2a9c1b77de';
/** The releases a test has the index list where it is given a release to install. */
const LISTED_RELEASES = ['0.1.0', '0.2.0'] as const;
/** The version of a package that was uploaded, which the repository's index does not list. */
const UPLOADED_VERSION = '0.1.0~dev.20261202T093000.9c1b77de4f2a';
// The stand-in for dpkg has the real one order versions.
const HAS_DPKG = isProgramAvailable('dpkg');
const REAL_DPKG = HAS_DPKG ? execFileSync('sh', ['-c', 'command -v dpkg']).toString('utf-8').trim() : '';

/**
 * A stand-in for each program the installer runs. Each records what it was
 * run with. dpkg-query answers the state of the doorway's package from a file,
 * and its version from another, and an install or a purge changes the state as
 * the real one would. A purge
 * also removes what the postrm of a package that carries the updater removes,
 * and is refused for a package dpkg holds as one to install again.
 * apt-get installs nothing over a journal dpkg was ended in the middle of,
 * until dpkg has been through it. apt-get fails the read of a repository that is not there, and the read of
 * one it could not reach only where it is told to fail on any error. It fails a read at once while another apt
 * holds the lock on the machine's lists, which apt does not wait for, and says so in English only under the C
 * locale. A read it is given a lists directory of its own for leaves there what apt leaves of a read over the
 * entry alone: one InRelease, of the suite the entry names, which names the suite a file says the index is of,
 * and that of the entry where no file says. apt-cache
 * lists the versions a file names, as the index of the repository would. flock finds the updater's lock held
 * while a file says an update is under way.
 */
const STAND_INS: Readonly<Record<string, string>> = {
  'apt-cache': `
if [ -e "$root/listed-versions" ]; then
  while read -r version; do
    printf ' imbue-doorway | %s | https://apt.imbuepackages.com/doorway/release stable/main amd64 Packages\\n' "$version"
  done < "$root/listed-versions"
else
  printf ' imbue-doorway | %s | https://apt.imbuepackages.com/doorway/release stable/main amd64 Packages\\n' '${LISTED_VERSION}'
fi
`,
  'apt-get': `
refuse_over_unfinished_journal() {
  if [ -e "$root/dpkg-journal-is-unfinished" ]; then
    printf '%s\\n' "E: dpkg was interrupted, you must manually run 'dpkg --configure -a' to correct the problem." >&2
    exit 100
  fi
}
# apt keeps a package it downloaded from a repository, for good.
keep_download() {
  mkdir -p "$root${APT_ARCHIVES_DIRECTORY}"
  : > "$root${APT_ARCHIVES_DIRECTORY}/imbue-doorway_${LISTED_VERSION}_amd64.deb"
}
case " $* " in
  *" update "*)
    if [ -e "$root/lists-are-locked-once" ]; then
      rm -f "$root/lists-are-locked-once"
      if [ "\${LC_ALL:-}" = C ]; then
        printf '%s\\n' 'E: Could not get lock /var/lib/apt/lists/lock. It is held by process 4242 (apt-get)' \\
          'E: Unable to lock directory /var/lib/apt/lists/' >&2
      else
        printf '%s\\n' 'E: Das Verzeichnis /var/lib/apt/lists/ kann nicht gesperrt werden.' >&2
      fi
      exit 100
    fi
    if [ -e "$root/repository-is-missing" ]; then
      printf '%s\\n' 'E: The repository does not have a Release file.' >&2
      exit 100
    fi
    if [ -e "$root/repository-is-unreachable" ]; then
      case " $* " in
        *" APT::Update::Error-Mode=any "*)
          printf '%s\\n' 'E: Failed to fetch the index' >&2
          exit 100
          ;;
      esac
      # apt passes over a repository it could not reach, and fetches nothing from it.
      printf '%s\\n' 'W: Failed to fetch the index' >&2
      exit 0
    fi
    lists_dir=""
    sources_file=""
    for argument; do
      case "$argument" in
        Dir::State::lists=*) lists_dir="\${argument#Dir::State::lists=}" ;;
        Dir::Etc::sourcelist=*) sources_file="\${argument#Dir::Etc::sourcelist=}" ;;
      esac
    done
    if [ -n "$lists_dir" ]; then
      rm -f "$lists_dir"/*_InRelease "$lists_dir"/*_Release
      entry_suite="$(sed -n 's/^Suites: //p' "$sources_file")"
      if [ -e "$root/index-suite" ]; then
        index_suite="$(cat "$root/index-suite")"
      else
        index_suite="$entry_suite"
      fi
      # A repository with no InRelease answers a Release file instead, which apt fetches in its place.
      if [ -e "$root/index-has-no-inrelease" ]; then
        index_file="$lists_dir/apt.imbuepackages.com_doorway_release_dists_\${entry_suite}_Release"
      else
        index_file="$lists_dir/apt.imbuepackages.com_doorway_release_dists_\${entry_suite}_InRelease"
      fi
      printf 'Origin: Imbue\\nSuite: %s\\nCodename: %s\\nComponents: main\\n' "$index_suite" "$index_suite" \\
        > "$index_file" || exit 70
    fi
    ;;
  *" --download-only "*)
    refuse_over_unfinished_journal
    if [ -e "$root/package-cannot-be-fetched" ]; then
      printf '%s\\n' 'E: Failed to fetch the package' >&2
      exit 100
    fi
    keep_download
    ;;
  *" install "*)
    refuse_over_unfinished_journal
    if [ -e "$root/install-fails" ]; then
      printf '%s\\n' 'E: Sub-process /usr/bin/dpkg returned an error code (1)' >&2
      exit 100
    fi
    for argument; do :; done
    case "$argument" in
      /*) ;;
      imbue-doorway|imbue-doorway=*) keep_download ;;
      # A dependency of the doorway, from the machine's own sources.
      *) exit 0 ;;
    esac
    printf 'ii ' > "$root/package-state"
    mkdir -p "$root${dirname(UPDATER_FILE)}"
    printf '#!/bin/sh\\n' > "$root${UPDATER_FILE}"
    chmod 755 "$root${UPDATER_FILE}"
    ;;
esac
`,
  dpkg: `
if [ "$1" = --compare-versions ]; then
  exec '${REAL_DPKG}' "$@"
fi
if [ "$1" = --purge ]; then
  case "$(cat "$root/package-state" 2>/dev/null)" in
    ??R)
      printf '%s\\n' 'dpkg: error processing package imbue-doorway (--purge):' \\
        ' package is in a very bad inconsistent state; you should' \\
        ' reinstall it before attempting a removal' >&2
      exit 1
      ;;
  esac
  rm -f "$root/package-state" "$root${APT_SOURCES_FILE}" "$root${DEV_KEYRING_FILE}"
fi
if [ "$1" = --configure ]; then
  rm -f "$root/dpkg-journal-is-unfinished"
fi
`,
  'dpkg-query': `
for package; do :; done
if [ "$package" != imbue-doorway ]; then
  # One of the packages the doorway's depends on.
  if [ -e "$root/dependency-missing" ]; then
    exit 1
  fi
  printf 'ii '
  exit 0
fi
if [ ! -e "$root/package-state" ]; then
  exit 1
fi
case " $* " in
  *'\${Version}'*)
    cat "$root/package-version"
    exit
    ;;
esac
cat "$root/package-state"
`,
  flock: `
if [ -e "$root/update-is-under-way" ]; then
  exit 75
fi
`,
  systemctl: `
if [ "$1" = is-active ]; then
  [ -e "$root/owner-exec-stays-active" ]
  exit
fi
`,
};

interface Machine {
  /** The directory that stands for the machine's root: `/etc/x` of the installer is `<root>/etc/x` here. */
  readonly root: string;
}

interface MachineOptions {
  readonly generation?: string | null;
  /** The state dpkg holds the doorway's package in, as its abbreviation, or null for a machine with none. */
  readonly packageState?: string | null;
  /** Whether the package that is installed carries the updater. */
  readonly hasUpdater?: boolean;
  /** The version dpkg holds the doorway's package at. */
  readonly packageVersion?: string;
}

/** A machine marked for the doorway, with no doorway on it. */
function makeMachine(options: MachineOptions = {}): Machine {
  const root = makeTemporaryDirectory();
  for (const [name, body] of Object.entries(STAND_INS)) {
    writeFileAt(
      join(root, 'bin', name),
      `#!/bin/sh\nroot='${root}'\nprintf '%s\\n' "${name} $*" >> "$root/calls"\n${body}`,
      0o755
    );
  }
  const generation = options.generation === undefined ? '2\n' : options.generation;
  if (generation !== null) {
    writeFileAt(join(root, GENERATION_FILE), generation);
  }
  if (options.packageState !== undefined && options.packageState !== null) {
    writeFileSync(join(root, 'package-state'), options.packageState);
  }
  if (options.hasUpdater === true) {
    writeFileAt(join(root, UPDATER_FILE), '#!/bin/sh\n', 0o755);
  }
  writeFileSync(join(root, 'package-version'), options.packageVersion ?? LISTED_VERSION);
  return { root };
}

interface Variables {
  readonly repository?: string;
  readonly channel?: string;
  readonly localPackage?: string;
  readonly localPackageVersion?: string;
  readonly version?: string;
}

/**
 * Run the installer as it is sent: the lines that set what it reads, then its
 * text. Every path of the machine it names is one under the scratch root, and
 * the programs it runs are the stand-ins.
 */
function runInstaller(machine: Machine, variables: Variables = {}): ScriptResult {
  const relocated = relocateScript(installerOf(readUsualPackage().built), machine.root);
  const assignments = [
    `_dw_repository='${variables.repository ?? 'release'}'`,
    `_dw_channel='${variables.channel ?? 'stable'}'`,
    `_dw_local_package='${variables.localPackage ?? ''}'`,
    `_dw_local_package_version='${variables.localPackageVersion ?? ''}'`,
    `_dw_version='${variables.version ?? ''}'`,
  ];
  return runShell(`${assignments.join('\n')}\n${relocated}`, {
    PATH: `${join(machine.root, 'bin')}:${process.env['PATH'] ?? ''}`,
  });
}

function readCalls(machine: Machine): readonly string[] {
  return readRecordedCalls(join(machine.root, 'calls'));
}

/** What the installer ran that changes the machine, in order. */
function readChanges(machine: Machine): readonly string[] {
  return readCalls(machine).filter((call) => !/^(dpkg-query|apt-cache|dpkg --compare-versions|flock) /.test(call));
}

/** Which of the entry and the two keys the machine holds. */
function readTrusted(machine: Machine): readonly string[] {
  return WHAT_APT_READS_OF_THE_REPOSITORY.filter((path) => existsSync(join(machine.root, path)));
}

function uploadPackage(machine: Machine): string {
  const path = join(machine.root, 'uploaded.deb');
  writeFileSync(path, 'a package');
  return path;
}

/** What has apt read the doorway's entry alone, into the doorway's own lists, with no cache of it kept. */
const SCOPE = (machine: Machine): string =>
  `-o Dir::Etc::sourcelist=${machine.root}${APT_SOURCES_FILE} -o Dir::Etc::sourceparts=- ` +
  `-o Dir::State::lists=${machine.root}${APT_LISTS_DIRECTORY} -o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache=`;
/** The read that tells whether apt can keep an entry the installer has just written. */
const ENTRY_READ = (machine: Machine): string =>
  `apt-get -o DPkg::Lock::Timeout=120 update ${SCOPE(machine)} ` +
  '-o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20';
/** The read of the index an install from the repository needs, which fails on any error. */
const SCOPED_UPDATE = (machine: Machine): string => `${ENTRY_READ(machine)} -o APT::Update::Error-Mode=any`;
/** The listing of the versions the index that was read holds. */
const LIST_INDEX = (machine: Machine): string => `apt-cache ${SCOPE(machine)} madison imbue-doorway`;
const WHAT_APT_READS_OF_THE_REPOSITORY = [APT_SOURCES_FILE, RELEASE_KEYRING_FILE, DEV_KEYRING_FILE];
/** What has dpkg finish whatever it was ended in the middle of, before apt is asked to install. */
const FINISH_PENDING = 'dpkg --configure -a';
/** The install of the doorway from the index that was read. */
const INSTALL_FROM_REPOSITORY = (machine: Machine): string =>
  `apt-get -o DPkg::Lock::Timeout=120 ${SCOPE(machine)} install -y imbue-doorway`;
const REINSTALL_FROM_REPOSITORY = (machine: Machine): string =>
  `apt-get -o DPkg::Lock::Timeout=120 ${SCOPE(machine)} install -y --reinstall imbue-doorway`;
/** The fetch of the version that takes the place of a package about to be purged, and its install afterwards. */
const FETCH_LISTED = (machine: Machine, version: string): string =>
  `apt-get -o DPkg::Lock::Timeout=120 ${SCOPE(machine)} install -y --download-only --allow-downgrades imbue-doorway=${version}`;
const INSTALL_LISTED = (machine: Machine, version: string): string => `${INSTALL_FROM_REPOSITORY(machine)}=${version}`;
/** The read of the machine's own lists, and the install from them of what the doorway depends on and the machine lacks. */
const READ_MACHINE_LISTS = 'apt-get -o DPkg::Lock::Timeout=120 update';
const INSTALL_DEPENDENCIES = 'apt-get -o DPkg::Lock::Timeout=120 install -y curl ca-certificates nftables';

/** Have the index the stand-in for apt-get leaves name the suite given, whatever the entry names. */
function serveIndexOfSuite(machine: Machine, suite: string): void {
  writeFileSync(join(machine.root, 'index-suite'), suite);
}

/** The InRelease files of the doorway's own lists on the machine, by name. */
function readIndexFiles(machine: Machine): readonly string[] {
  const directory = join(machine.root, APT_LISTS_DIRECTORY);
  return existsSync(directory) ? readdirSync(directory).filter((name) => name.endsWith('_InRelease')) : [];
}

describe('the installer of a machine', () => {
  describe('on a machine that holds no doorway', () => {
    it('has apt trust the release repository, reads its index alone, and installs the doorway from it', () => {
      const machine = makeMachine();

      const result = runInstaller(machine, { repository: 'release', channel: 'beta' });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readFileSync(join(machine.root, APT_SOURCES_FILE), 'utf-8')).toBe(
        'Types: deb\n' +
          'URIs: https://apt.imbuepackages.com/doorway/release\n' +
          'Suites: beta\n' +
          'Components: main\n' +
          `Signed-By: ${machine.root}${RELEASE_KEYRING_FILE}\n`
      );
      expect(readFileSync(join(machine.root, RELEASE_KEYRING_FILE), 'utf-8')).toBe(
        readFileSync(join(PACKAGE_DIRECTORY, 'keys', 'imbue-doorway-archive-keyring.asc'), 'utf-8')
      );
      expect(existsSync(join(machine.root, DEV_KEYRING_FILE))).toBe(false);
      // Every read of an index names the doorway's entry as apt's only source.
      expect(readChanges(machine)).toEqual([SCOPED_UPDATE(machine), FINISH_PENDING, INSTALL_FROM_REPOSITORY(machine)]);
    });

    it('leaves nothing of the doorway among the packages apt keeps once it has downloaded and installed one', () => {
      const machine = makeMachine();
      const withEarlierPackage = makeMachine({ packageState: 'ii ' });
      for (const { root } of [machine, withEarlierPackage]) {
        writeFileAt(join(root, APT_ARCHIVES_DIRECTORY, 'another-package_1.0_amd64.deb'), '');
      }

      runInstaller(machine);
      runInstaller(withEarlierPackage);

      for (const { root } of [machine, withEarlierPackage]) {
        expect(readCalls({ root }).some((call) => / install -y (--download-only )?.*imbue-doorway/.test(call))).toBe(true);
        expect(readdirSync(join(root, APT_ARCHIVES_DIRECTORY))).toEqual(['another-package_1.0_amd64.deb']);
      }
    });

    it('has apt trust the dev repository by the dev key, at a path no package owns', () => {
      const machine = makeMachine();

      const result = runInstaller(machine, { repository: 'dev', channel: 'alpha' });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readFileSync(join(machine.root, APT_SOURCES_FILE), 'utf-8')).toBe(
        'Types: deb\n' +
          'URIs: https://apt.imbuepackages.com/doorway/dev\n' +
          'Suites: alpha\n' +
          'Components: main\n' +
          `Signed-By: ${machine.root}${DEV_KEYRING_FILE}\n`
      );
      expect(readFileSync(join(machine.root, DEV_KEYRING_FILE), 'utf-8')).toBe(
        readFileSync(join(PACKAGE_DIRECTORY, 'keys', 'imbue-doorway-dev-archive-keyring.asc'), 'utf-8')
      );
      expect(existsSync(join(machine.root, RELEASE_KEYRING_FILE))).toBe(false);
    });

    it('writes the key and the entry for all to read, and leaves no half of either beside them', () => {
      const machine = makeMachine();

      runInstaller(machine, { repository: 'dev' });

      for (const path of [APT_SOURCES_FILE, DEV_KEYRING_FILE]) {
        expect(statSync(join(machine.root, path)).mode & 0o777, path).toBe(0o644);
      }
      expect(readdirSync(join(machine.root, dirname(APT_SOURCES_FILE)))).toEqual(['imbue-doorway.sources']);
      expect(readdirSync(join(machine.root, dirname(DEV_KEYRING_FILE)))).toEqual(['imbue-doorway-dev.asc']);
    });

    it('installs a package that was uploaded for it, once apt has read the repository by the entry it wrote, and removes the upload', () => {
      const machine = makeMachine();
      const localPackage = uploadPackage(machine);

      const result = runInstaller(machine, { localPackage });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([
        ENTRY_READ(machine),
        FINISH_PENDING,
        `apt-get -o DPkg::Lock::Timeout=120 install -y --allow-downgrades ${localPackage}`,
      ]);
      expect(existsSync(localPackage)).toBe(false);
      expect(readTrusted(machine)).toEqual([APT_SOURCES_FILE, RELEASE_KEYRING_FILE]);
    });

    it('removes a package that was uploaded for it when its install fails, since each run is sent its own', () => {
      const machine = makeMachine();
      const localPackage = uploadPackage(machine);
      writeFileSync(join(machine.root, 'install-fails'), '');

      const result = runInstaller(machine, { localPackage });

      expect(result).toEqual({
        status: 1,
        stdout: '',
        stderr: 'E: Sub-process /usr/bin/dpkg returned an error code (1)\n',
      });
      expect(existsSync(localPackage)).toBe(false);
    });

    it('installs a package that was uploaded for it with no read of the repository on a machine that holds its entry', () => {
      const machine = makeMachine();
      writeFileAt(join(machine.root, APT_SOURCES_FILE), 'Types: deb\nSuites: alpha\n');
      const localPackage = uploadPackage(machine);

      const result = runInstaller(machine, { localPackage });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([
        FINISH_PENDING,
        `apt-get -o DPkg::Lock::Timeout=120 install -y --allow-downgrades ${localPackage}`,
      ]);
    });

    it('installs a package that was uploaded for it, and takes back the entry and the key it wrote, where the repository is not there', () => {
      const machine = makeMachine();
      writeFileSync(join(machine.root, 'repository-is-missing'), '');
      const localPackage = uploadPackage(machine);

      const result = runInstaller(machine, { localPackage });

      // Whatever sent the installer is told that the machine follows no repository.
      expect(result).toMatchObject({ status: 0, stdout: NOTE_REPOSITORY_NOT_FOLLOWED + OUTCOME_DONE });
      expect(result.stderr).toContain('holds no index apt accepts');
      expect(readCalls(machine)).toContain(
        `apt-get -o DPkg::Lock::Timeout=120 install -y --allow-downgrades ${localPackage}`
      );
      // An entry apt cannot read fails every later read of the machine's lists.
      expect(readTrusted(machine)).toEqual([]);
    });

    it('keeps the entry it wrote beside an uploaded package where the repository could not be reached, which apt passes over', () => {
      const machine = makeMachine();
      writeFileSync(join(machine.root, 'repository-is-unreachable'), '');
      const localPackage = uploadPackage(machine);

      const result = runInstaller(machine, { localPackage });

      expect(result).toMatchObject({ status: 0, stdout: OUTCOME_DONE });
      // A read that fetched nothing has no index to hold to the entry's suite.
      expect(result.stderr).toContain('fetched no index');
      expect(readTrusted(machine)).toEqual([APT_SOURCES_FILE, RELEASE_KEYRING_FILE]);
    });

    it("reads the repository again, and keeps the entry it wrote, when another apt holds the lock on the machine's lists", () => {
      const machine = makeMachine();
      writeFileSync(join(machine.root, 'lists-are-locked-once'), '');
      const localPackage = uploadPackage(machine);

      const result = runInstaller(machine, { localPackage });

      expect(result).toMatchObject({ status: 0, stdout: OUTCOME_DONE });
      expect(result.stderr).toContain('Could not get lock /var/lib/apt/lists/lock');
      expect(readChanges(machine)).toEqual([
        ENTRY_READ(machine),
        ENTRY_READ(machine),
        FINISH_PENDING,
        `apt-get -o DPkg::Lock::Timeout=120 install -y --allow-downgrades ${localPackage}`,
      ]);
      expect(readTrusted(machine)).toEqual([APT_SOURCES_FILE, RELEASE_KEYRING_FILE]);
    });

    it('reads the lists of every source first when a package the uploaded one depends on is missing', () => {
      const machine = makeMachine();
      writeFileSync(join(machine.root, 'dependency-missing'), '');
      const localPackage = uploadPackage(machine);

      const result = runInstaller(machine, { localPackage });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([
        ENTRY_READ(machine),
        FINISH_PENDING,
        READ_MACHINE_LISTS,
        `apt-get -o DPkg::Lock::Timeout=120 install -y --allow-downgrades ${localPackage}`,
      ]);
    });

    it("reads the lists of every source too, after the repository's own, and installs from them what the doorway depends on and the machine lacks", () => {
      const machine = makeMachine();
      writeFileSync(join(machine.root, 'dependency-missing'), '');

      const result = runInstaller(machine);

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      // The install of the doorway reads its own index alone, which holds none of its dependencies.
      expect(readChanges(machine)).toEqual([
        SCOPED_UPDATE(machine),
        FINISH_PENDING,
        READ_MACHINE_LISTS,
        INSTALL_DEPENDENCIES,
        INSTALL_FROM_REPOSITORY(machine),
      ]);
    });

    it("reads the index into a lists directory of the doorway's own, which it makes for all to read, and none of the machine's", () => {
      const machine = makeMachine();

      const result = runInstaller(machine);

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      const listsDirectory = join(machine.root, APT_LISTS_DIRECTORY);
      expect(statSync(listsDirectory).mode & 0o777).toBe(0o755);
      // The child apt downloads into is apt's to make and give to its download user.
      expect(existsSync(join(listsDirectory, 'partial'))).toBe(false);
      expect(readIndexFiles(machine)).toEqual(['apt.imbuepackages.com_doorway_release_dists_stable_InRelease']);
      // Every apt that reads or resolves the doorway's package is given that directory.
      for (const call of readCalls(machine).filter((line) => /^apt-(get|cache) .*(update|madison|imbue-doorway)/.test(line))) {
        expect(call).toContain(`-o Dir::State::lists=${listsDirectory}`);
      }
    });

    it('installs from an index of the suite the entry names, whichever that is', () => {
      const machine = makeMachine();

      const result = runInstaller(machine, { channel: 'alpha' });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readIndexFiles(machine)).toEqual(['apt.imbuepackages.com_doorway_release_dists_alpha_InRelease']);
      expect(readChanges(machine)).toEqual([SCOPED_UPDATE(machine), FINISH_PENDING, INSTALL_FROM_REPOSITORY(machine)]);
    });

    it.each([
      { why: 'another suite than the entry names', served: 'alpha', said: 'is of the suite alpha, and not of stable, which the entry names' },
      { why: 'no InRelease', served: null, said: 'no one InRelease to tell the suite of the index from, where the entry names stable' },
    ])(
      'fails, with nothing installed and nothing of its own left behind, on an index of $why',
      ({ served, said }) => {
        const machine = makeMachine();
        if (served === null) {
          writeFileSync(join(machine.root, 'index-has-no-inrelease'), '');
        } else {
          serveIndexOfSuite(machine, served);
        }

        const result = runInstaller(machine, { channel: 'stable' });

        expect(result.status).toBe(1);
        expect(result.stdout).toBe(OUTCOME_REPOSITORY_NOT_READ);
        expect(result.stderr).toContain(said);
        expect(result.stderr).toContain('could not be read, so nothing was installed');
        // The index was refused before anything was listed or downloaded from it.
        expect(readCalls(machine).filter((call) => /^apt-/.test(call))).toEqual([SCOPED_UPDATE(machine)]);
        expect(readTrusted(machine)).toEqual([]);
      }
    );

    it('installs exactly the release it is given, from the index of the suite it was told to write the entry for', () => {
      const machine = makeMachine();
      writeFileSync(join(machine.root, 'listed-versions'), LISTED_RELEASES.map((release) => `${release}\n`).join(''));

      const result = runInstaller(machine, { channel: 'alpha', version: '0.2.0' });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([SCOPED_UPDATE(machine), FINISH_PENDING, INSTALL_LISTED(machine, '0.2.0')]);
      expect(readCalls(machine)).toContain(LIST_INDEX(machine));
      // The entry stays on the suite it was written with: its workspace's first update rewrites it.
      expect(readFileSync(join(machine.root, APT_SOURCES_FILE), 'utf-8')).toContain('Suites: alpha\n');
    });

    it('installs again exactly the release it is given, where dpkg holds the doorway in part', () => {
      const machine = makeMachine({ packageState: 'iU ', hasUpdater: true });
      writeFileSync(join(machine.root, 'listed-versions'), LISTED_RELEASES.map((release) => `${release}\n`).join(''));

      const result = runInstaller(machine, { version: '0.2.0' });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([
        SCOPED_UPDATE(machine),
        FINISH_PENDING,
        `${REINSTALL_FROM_REPOSITORY(machine)}=0.2.0`,
      ]);
    });

    it('fails, with nothing installed and nothing of its own left behind, for a release the index does not list, and says so', () => {
      const machine = makeMachine();
      writeFileSync(join(machine.root, 'listed-versions'), LISTED_RELEASES.map((release) => `${release}\n`).join(''));

      const result = runInstaller(machine, { channel: 'alpha', version: '0.3.0' });

      expect(result.status).toBe(1);
      expect(result.stdout).toBe(OUTCOME_VERSION_NOT_LISTED);
      expect(result.stderr).toBe(
        "the doorway's repository at https://apt.imbuepackages.com/doorway/release lists no imbue-doorway 0.3.0 on alpha, so nothing was installed\n"
      );
      expect(readChanges(machine)).toEqual([SCOPED_UPDATE(machine)]);
      expect(readTrusted(machine)).toEqual([]);
    });

    it('refuses a release to install beside a package that was uploaded, and installs neither', () => {
      const machine = makeMachine();
      const localPackage = uploadPackage(machine);

      const result = runInstaller(machine, { localPackage, version: '0.2.0' });

      expect(result).toEqual({
        status: 1,
        stdout: '',
        stderr: 'a version to install from the repository and an uploaded package were both given\n',
      });
      expect(readCalls(machine)).toEqual([]);
      expect(existsSync(localPackage)).toBe(false);
    });

    it('keeps the entry and the key a machine already holds, which may be later ones than its own', () => {
      const machine = makeMachine();
      const entryOfTheMachine = 'Types: deb\nSuites: alpha\n';
      const keyOfALaterPackage = 'a keyring that holds a key this build never knew\n';
      writeFileAt(join(machine.root, APT_SOURCES_FILE), entryOfTheMachine);
      writeFileAt(join(machine.root, RELEASE_KEYRING_FILE), keyOfALaterPackage);

      const result = runInstaller(machine, { repository: 'release', channel: 'stable' });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readFileSync(join(machine.root, APT_SOURCES_FILE), 'utf-8')).toBe(entryOfTheMachine);
      expect(readFileSync(join(machine.root, RELEASE_KEYRING_FILE), 'utf-8')).toBe(keyOfALaterPackage);
    });

    it.each(['repository-is-missing', 'repository-is-unreachable'])(
      'fails, with nothing installed and neither the entry nor the key it wrote left behind, when the repository cannot be read (%s)',
      (failure) => {
        const machine = makeMachine();
        writeFileSync(join(machine.root, failure), '');

        const result = runInstaller(machine);

        expect(result.status).toBe(1);
        // The outcome tells whatever sent the installer that a later run may succeed.
        expect(result.stdout).toBe(OUTCOME_REPOSITORY_NOT_READ);
        expect(result.stderr).toContain('could not be read, so nothing was installed');
        expect(readChanges(machine)).toEqual([SCOPED_UPDATE(machine)]);
        expect(readTrusted(machine)).toEqual([]);
      }
    );

    it('keeps the entry and the key a machine already held when the repository cannot be read', () => {
      const machine = makeMachine();
      writeFileAt(join(machine.root, APT_SOURCES_FILE), 'Types: deb\nSuites: alpha\n');
      writeFileAt(join(machine.root, RELEASE_KEYRING_FILE), 'a keyring\n');
      writeFileSync(join(machine.root, 'repository-is-missing'), '');

      const result = runInstaller(machine);

      expect(result.status).toBe(1);
      expect(readTrusted(machine)).toEqual([APT_SOURCES_FILE, RELEASE_KEYRING_FILE]);
    });

    it('fails, with nothing installed, when the package that was uploaded for it is not there', () => {
      const machine = makeMachine();
      const localPackage = join(machine.root, 'uploaded.deb');

      const result = runInstaller(machine, { localPackage });

      expect(result).toEqual({
        status: 1,
        stdout: '',
        stderr: `the package that was uploaded to ${localPackage} is not there\n`,
      });
      expect(readChanges(machine)).toEqual([]);
      expect(readTrusted(machine)).toEqual([]);
    });
  });

  describe('on a machine that holds a doorway able to update itself', () => {
    it("leaves the doorway it has, whose version its workspace's update changes", () => {
      const machine = makeMachine({ packageState: 'ii ', hasUpdater: true });

      const result = runInstaller(machine, { channel: 'alpha' });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      // The one read is of the entry it wrote, which this machine held none of.
      expect(readChanges(machine)).toEqual([ENTRY_READ(machine)]);
      expect(readFileSync(join(machine.root, APT_SOURCES_FILE), 'utf-8')).toContain('Suites: alpha\n');
    });

    it('keeps the entry it wrote where the repository could not be reached, whatever an earlier read left of another suite', () => {
      const machine = makeMachine({ packageState: 'ii ', hasUpdater: true });
      writeFileSync(join(machine.root, 'repository-is-unreachable'), '');
      // apt leaves the lists as they were after a read that fetched nothing, an index of another suite among them.
      writeFileAt(
        join(machine.root, APT_LISTS_DIRECTORY, 'apt.imbuepackages.com_doorway_release_dists_stable_InRelease'),
        'Origin: Imbue\nSuite: stable\nCodename: stable\n'
      );

      const result = runInstaller(machine, { channel: 'alpha' });

      expect(result).toMatchObject({ status: 0, stdout: OUTCOME_DONE });
      expect(result.stderr).toContain('fetched no index');
      expect(readTrusted(machine)).toEqual([APT_SOURCES_FILE, RELEASE_KEYRING_FILE]);
    });

    it('leaves that doorway alone, and no entry behind, where the repository is not there', () => {
      const machine = makeMachine({ packageState: 'ii ', hasUpdater: true });
      writeFileSync(join(machine.root, 'repository-is-missing'), '');

      const result = runInstaller(machine);

      expect(result).toMatchObject({ status: 0, stdout: NOTE_REPOSITORY_NOT_FOLLOWED + OUTCOME_DONE });
      expect(readChanges(machine)).toEqual([ENTRY_READ(machine)]);
      expect(readTrusted(machine)).toEqual([]);
    });

    it.each([
      { why: 'another suite than the entry names', served: 'alpha', said: 'is of the suite alpha, and not of beta, which the entry names' },
      { why: 'no InRelease', served: null, said: 'no one InRelease to tell the suite of the index from, where the entry names beta' },
    ])('leaves that doorway alone, and takes back the entry it wrote, where the repository answers an index of $why', ({ served, said }) => {
      const machine = makeMachine({ packageState: 'ii ', hasUpdater: true });
      if (served === null) {
        writeFileSync(join(machine.root, 'index-has-no-inrelease'), '');
      } else {
        serveIndexOfSuite(machine, served);
      }

      const result = runInstaller(machine, { channel: 'beta' });

      expect(result).toMatchObject({ status: 0, stdout: NOTE_REPOSITORY_NOT_FOLLOWED + OUTCOME_DONE });
      expect(result.stderr).toContain(said);
      expect(result.stderr).toContain('holds no index apt accepts');
      expect(readChanges(machine)).toEqual([ENTRY_READ(machine)]);
      expect(readTrusted(machine)).toEqual([]);
    });

    it('leaves the doorway it has whatever release it is given, which its workspace is to ask for', () => {
      const machine = makeMachine({ packageState: 'ii ', hasUpdater: true });

      const result = runInstaller(machine, { channel: 'alpha', version: '0.2.0' });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([ENTRY_READ(machine)]);
    });

    it('reads no repository on a machine that holds its entry', () => {
      const machine = makeMachine({ packageState: 'ii ', hasUpdater: true });
      writeFileAt(join(machine.root, APT_SOURCES_FILE), 'Types: deb\nSuites: beta\n');

      const result = runInstaller(machine);

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([]);
    });

    it('installs a package that was uploaded for it over that doorway, older or newer', () => {
      const machine = makeMachine({ packageState: 'ii ', hasUpdater: true });
      const localPackage = uploadPackage(machine);

      const result = runInstaller(machine, { localPackage });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readCalls(machine)).toContain(
        `apt-get -o DPkg::Lock::Timeout=120 install -y --allow-downgrades ${localPackage}`
      );
      expect(readCalls(machine).some((call) => call.startsWith('dpkg --purge'))).toBe(false);
      expect(existsSync(localPackage)).toBe(false);
    });

    it('takes an uploaded package that is gone, beside a doorway of its version, for one an earlier run of it installed', () => {
      const machine = makeMachine({ packageState: 'ii ', hasUpdater: true, packageVersion: UPLOADED_VERSION });

      const result = runInstaller(machine, {
        localPackage: join(machine.root, 'uploaded.deb'),
        localPackageVersion: UPLOADED_VERSION,
      });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readCalls(machine).some((call) => call.includes(' install '))).toBe(false);
    });

    it.each([
      { told: 'the version of the upload', localPackageVersion: UPLOADED_VERSION },
      { told: 'no version', localPackageVersion: undefined },
    ])(
      'fails on an uploaded package that is gone beside a doorway of another version, as a failed install leaves it (told $told)',
      ({ localPackageVersion }) => {
        const machine = makeMachine({ packageState: 'ii ', hasUpdater: true, packageVersion: LISTED_VERSION });
        const localPackage = join(machine.root, 'uploaded.deb');

        const result = runInstaller(machine, { localPackage, localPackageVersion });

        expect(result).toEqual({
          status: 1,
          stdout: '',
          stderr: `the package that was uploaded to ${localPackage} is not there\n`,
        });
        expect(readChanges(machine)).toEqual([]);
      }
    );

    it.each(['iH ', 'iHR', 'iU ', 'iF '])(
      'has apt install again a doorway whose install did not finish, which apt would take for installed (%j)',
      (packageState) => {
        const machine = makeMachine({ packageState, hasUpdater: true });
        const uploadedTo = makeMachine({ packageState, hasUpdater: true });
        const localPackage = uploadPackage(uploadedTo);

        const result = runInstaller(machine);
        const uploadedResult = runInstaller(uploadedTo, { localPackage });

        expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
        expect(readChanges(machine)).toEqual([
          SCOPED_UPDATE(machine),
          FINISH_PENDING,
          REINSTALL_FROM_REPOSITORY(machine),
        ]);
        expect(uploadedResult).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
        expect(readChanges(uploadedTo)).toEqual([
          ENTRY_READ(uploadedTo),
          FINISH_PENDING,
          `apt-get -o DPkg::Lock::Timeout=120 install -y --allow-downgrades --reinstall ${localPackage}`,
        ]);
      }
    );

    it.each(['iH ', 'iHR', 'iU ', 'iF '])(
      'leaves a doorway alone that its own updater is in the middle of installing (%j)',
      (packageState) => {
        const machine = makeMachine({ packageState, hasUpdater: true });
        writeFileAt(join(machine.root, UPDATER_LOCK_FILE), '');
        writeFileSync(join(machine.root, 'update-is-under-way'), '');

        const result = runInstaller(machine);

        expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
        // The one read is of the entry it wrote, which this machine held none of.
        expect(readChanges(machine)).toEqual([ENTRY_READ(machine)]);
        expect(readCalls(machine)).toContain(`flock -n -E 75 ${machine.root}${UPDATER_LOCK_FILE} true`);
      }
    );

    it('installs again a doorway whose install did not finish when the lock of its updater is free', () => {
      const machine = makeMachine({ packageState: 'iU ', hasUpdater: true });
      writeFileAt(join(machine.root, UPDATER_LOCK_FILE), '');

      const result = runInstaller(machine);

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([
        SCOPED_UPDATE(machine),
        FINISH_PENDING,
        REINSTALL_FROM_REPOSITORY(machine),
      ]);
    });

    it('installs an uploaded package whatever the updater is in the middle of', () => {
      const machine = makeMachine({ packageState: 'iU ', hasUpdater: true });
      writeFileAt(join(machine.root, UPDATER_LOCK_FILE), '');
      writeFileSync(join(machine.root, 'update-is-under-way'), '');
      const localPackage = uploadPackage(machine);

      const result = runInstaller(machine, { localPackage });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([
        ENTRY_READ(machine),
        FINISH_PENDING,
        `apt-get -o DPkg::Lock::Timeout=120 install -y --allow-downgrades --reinstall ${localPackage}`,
      ]);
    });
  });

  describe('on a machine that holds the package from before the doorway updated itself', () => {
    it('fetches the version the repository lists, purges that package, and installs what it fetched', () => {
      const machine = makeMachine({ packageState: 'ii ' });

      const result = runInstaller(machine);

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([
        SCOPED_UPDATE(machine),
        FINISH_PENDING,
        FETCH_LISTED(machine, LISTED_VERSION),
        'dpkg --purge imbue-doorway',
        INSTALL_LISTED(machine, LISTED_VERSION),
      ]);
      // The index is listed from the doorway's entry and lists alone, as it was read.
      expect(readCalls(machine)).toContain(LIST_INDEX(machine));
    });

    it.skipIf(!HAS_DPKG)('fetches the newest of the versions the repository lists, in whatever order', () => {
      const machine = makeMachine({ packageState: 'ii ' });
      writeFileSync(
        join(machine.root, 'listed-versions'),
        ['0.1.0~dev.20261201T101500.4f2a9c1b77de', '0.2.0', '0.2.0~dev.20261215T090000.0123456789ab', '0.1.0'].join('\n') + '\n'
      );

      const result = runInstaller(machine);

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([
        SCOPED_UPDATE(machine),
        FINISH_PENDING,
        FETCH_LISTED(machine, '0.2.0'),
        'dpkg --purge imbue-doorway',
        INSTALL_LISTED(machine, '0.2.0'),
      ]);
    });

    it.each([
      { why: 'the package that takes its place cannot be fetched', scenario: 'package-cannot-be-fetched', content: '' },
      { why: 'the repository lists no doorway', scenario: 'listed-versions', content: '' },
    ])('leaves that package in place when $why', ({ scenario, content }) => {
      const machine = makeMachine({ packageState: 'ii ' });
      writeFileSync(join(machine.root, scenario), content);

      const result = runInstaller(machine);

      expect(result.status).not.toBe(0);
      expect(result.stdout).toBe('');
      expect(readCalls(machine).some((call) => call.startsWith('dpkg --purge'))).toBe(false);
      expect(readFileSync(join(machine.root, 'package-state'), 'utf-8')).toBe('ii ');
    });

    it('purges that package before it installs one that was uploaded', () => {
      const machine = makeMachine({ packageState: 'ii ' });
      const localPackage = uploadPackage(machine);

      runInstaller(machine, { localPackage });

      expect(readChanges(machine)).toEqual([
        ENTRY_READ(machine),
        FINISH_PENDING,
        'dpkg --purge imbue-doorway',
        `apt-get -o DPkg::Lock::Timeout=120 install -y --allow-downgrades ${localPackage}`,
      ]);
    });

    it('writes no entry again after the purge where the repository is not there', () => {
      const machine = makeMachine({ packageState: 'ii ' });
      writeFileSync(join(machine.root, 'repository-is-missing'), '');
      const localPackage = uploadPackage(machine);

      const result = runInstaller(machine, { localPackage, repository: 'dev' });

      expect(result).toMatchObject({ status: 0, stdout: NOTE_REPOSITORY_NOT_FOLLOWED + OUTCOME_DONE });
      expect(readCalls(machine)).toContain('dpkg --purge imbue-doorway');
      expect(readTrusted(machine)).toEqual([]);
    });

    it('leaves that package in place when the repository cannot be read', () => {
      const machine = makeMachine({ packageState: 'ii ' });
      writeFileSync(join(machine.root, 'repository-is-missing'), '');

      const result = runInstaller(machine);

      expect(result.status).not.toBe(0);
      expect(readCalls(machine).some((call) => call.startsWith('dpkg --purge'))).toBe(false);
      expect(existsSync(join(machine.root, 'package-state'))).toBe(true);
    });

    it('writes the entry and the key again when the purge took them, as that of a package whose removal was cut short does', () => {
      const machine = makeMachine({ packageState: 'rH ' });

      const result = runInstaller(machine, { repository: 'dev' });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([
        SCOPED_UPDATE(machine),
        FINISH_PENDING,
        FETCH_LISTED(machine, LISTED_VERSION),
        'dpkg --purge imbue-doorway',
        INSTALL_LISTED(machine, LISTED_VERSION),
      ]);
      expect(existsSync(join(machine.root, APT_SOURCES_FILE))).toBe(true);
      expect(existsSync(join(machine.root, DEV_KEYRING_FILE))).toBe(true);
    });

    it('purges nothing of a package whose unpack was cut short, which dpkg refuses to remove, and installs it again', () => {
      const machine = makeMachine({ packageState: 'iHR' });
      const uploadedTo = makeMachine({ packageState: 'iHR' });
      const localPackage = uploadPackage(uploadedTo);

      const result = runInstaller(machine);
      const uploadedResult = runInstaller(uploadedTo, { localPackage });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([
        SCOPED_UPDATE(machine),
        FINISH_PENDING,
        REINSTALL_FROM_REPOSITORY(machine),
      ]);
      expect(uploadedResult).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(uploadedTo)).toEqual([
        ENTRY_READ(uploadedTo),
        FINISH_PENDING,
        `apt-get -o DPkg::Lock::Timeout=120 install -y --allow-downgrades --reinstall ${localPackage}`,
      ]);
    });

    it.each(['rc ', 'un '])(
      'purges nothing of a package dpkg holds as %j, which has left no directory, and keeps the entry apt reads',
      (packageState) => {
        const machine = makeMachine({ packageState });

        const result = runInstaller(machine, { repository: 'dev' });

        expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
        expect(readChanges(machine)).toEqual([SCOPED_UPDATE(machine), FINISH_PENDING, INSTALL_FROM_REPOSITORY(machine)]);
        expect(existsSync(join(machine.root, APT_SOURCES_FILE))).toBe(true);
        expect(existsSync(join(machine.root, DEV_KEYRING_FILE))).toBe(true);
      }
    );
  });

  describe('on a machine whose dpkg was ended in the middle of an install', () => {
    it.each([
      { packageState: 'iHR', hasUpdater: false },
      { packageState: 'iU ', hasUpdater: true },
      { packageState: 'ii ', hasUpdater: false },
    ])(
      'has dpkg go through the journal an install that was ended left, over which apt installs nothing (%j)',
      (machineOptions) => {
        const machine = makeMachine(machineOptions);
        const uploadedTo = makeMachine(machineOptions);
        const localPackage = uploadPackage(uploadedTo);
        for (const { root } of [machine, uploadedTo]) {
          writeFileSync(join(root, 'dpkg-journal-is-unfinished'), '');
        }

        const result = runInstaller(machine);
        const uploadedResult = runInstaller(uploadedTo, { localPackage });

        expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
        expect(uploadedResult).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
        for (const { root } of [machine, uploadedTo]) {
          expect(readFileSync(join(root, 'package-state'), 'utf-8')).toBe('ii ');
          expect(existsSync(join(root, 'dpkg-journal-is-unfinished'))).toBe(false);
        }
      }
    );
  });

  describe('before it changes anything', () => {
    it('leaves a machine of a newer generation alone, removing what was uploaded', () => {
      const machine = makeMachine({ generation: '3\n' });
      const localPackage = uploadPackage(machine);

      const result = runInstaller(machine, { localPackage });

      expect(result).toEqual({ status: 0, stdout: OUTCOME_MACHINE_NEWER, stderr: '' });
      expect(existsSync(localPackage)).toBe(false);
      expect(readCalls(machine)).toEqual([]);
      expect(existsSync(join(machine.root, APT_SOURCES_FILE))).toBe(false);
    });

    it.each([['1\n'], [null], ['not a number\n'], ['99999999999999999999999999\n']])(
      'refuses a machine that is not marked for the doorway (generation file: %j)',
      (generation) => {
        const machine = makeMachine({ generation });
        const localPackage = uploadPackage(machine);

        const result = runInstaller(machine, { localPackage });

        expect(result.status).toBe(1);
        expect(result.stdout).toBe('');
        expect(result.stderr).toContain('is not marked for the doorway');
        expect(existsSync(localPackage)).toBe(false);
        expect(readCalls(machine)).toEqual([]);
      }
    );

    it.each(KNOWN_POLICY_FORMAT_STAMPS)(
      'goes on over a policy in a format its doorway knows (stamp: %j)',
      (stamp) => {
        const machine = makeMachine();
        writeFileAt(join(machine.root, MACHINE_POLICY_FORMAT_FILE), stamp);

        expect(runInstaller(machine)).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      }
    );

    it.each(UNKNOWN_POLICY_FORMAT_STAMPS)(
      'leaves a machine alone whose policy is in a format its doorway does not know (stamp: %j)',
      (stamp) => {
        const machine = makeMachine();
        writeFileAt(join(machine.root, MACHINE_POLICY_FORMAT_FILE), stamp);
        const localPackage = uploadPackage(machine);

        const result = runInstaller(machine, { localPackage });

        // A number the shell cannot compare is one it says so of, and the machine is left alone all the same.
        expect(result).toMatchObject({ status: 0, stdout: OUTCOME_MACHINE_NEWER });
        expect(existsSync(localPackage)).toBe(false);
        expect(readCalls(machine)).toEqual([]);
      }
    );

    it.each(MALFORMED_POLICY_FORMAT_STAMPS)(
      'fails on a stamp of the policy format that is not a whole number (stamp: %j)',
      (stamp) => {
        const machine = makeMachine();
        writeFileAt(join(machine.root, MACHINE_POLICY_FORMAT_FILE), stamp);

        const result = runInstaller(machine);

        expect(result.status).toBe(1);
        expect(result.stdout).toBe('');
        expect(result.stderr).toContain('is not a whole number');
        expect(readCalls(machine)).toEqual([]);
      }
    );

    it('fails on a stamp of the policy format it cannot read', () => {
      const machine = makeMachine();
      mkdirSync(join(machine.root, MACHINE_POLICY_FORMAT_FILE), { recursive: true });

      const result = runInstaller(machine);

      expect(result.status).not.toBe(0);
      expect(result.stdout).toBe('');
      expect(readCalls(machine)).toEqual([]);
    });

    it.each([
      { repository: 'staging' },
      { repository: 'https://example.com/doorway' },
      { repository: '' },
      { channel: 'nightly' },
      { channel: 'stable beta' },
      { channel: '' },
      { localPackage: 'uploaded.deb' },
      { version: '0.2' },
      { version: '1.2.3.4' },
      { version: 'v0.2.0' },
      { version: '0.2.0~dev.20261201T101500.4f2a9c1b77de' },
      { version: '0.2.0 --allow-downgrades' },
      { version: '.2.0' },
      { version: '0.2.' },
      { version: '0..2.0' },
    ])('refuses what it was not written to read (%j), and writes nothing', (variables) => {
      const machine = makeMachine();

      const result = runInstaller(machine, variables);

      expect(result.status).not.toBe(0);
      expect(result.stdout).toBe('');
      expect(readCalls(machine)).toEqual([]);
      expect(existsSync(join(machine.root, APT_SOURCES_FILE))).toBe(false);
    });

    it('removes nothing at a path that is not absolute, whatever else it refuses', () => {
      const machine = makeMachine();
      const localPackage = relative(process.cwd(), uploadPackage(machine));

      const result = runInstaller(machine, { repository: 'staging', localPackage });

      expect(result).toEqual({
        status: 1,
        stdout: '',
        stderr: 'the path of the uploaded package is not absolute\n',
      });
      expect(existsSync(localPackage)).toBe(true);
    });

    it('removes the owner-exec daemon an earlier build left, and stops on one it cannot remove', () => {
      const leftBehind = ['/etc/systemd/system/owner-exec-vm.service', '/usr/local/bin/owner-exec'];
      const machine = makeMachine();
      const stuckMachine = makeMachine();
      for (const { root } of [machine, stuckMachine]) {
        for (const path of leftBehind) {
          writeFileAt(join(root, path), '');
        }
      }
      writeFileSync(join(stuckMachine.root, 'owner-exec-stays-active'), '');

      const result = runInstaller(machine);
      const stuckResult = runInstaller(stuckMachine);

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(leftBehind.filter((path) => existsSync(join(machine.root, path)))).toEqual([]);
      expect(readCalls(machine)).toContain('systemctl disable --now owner-exec-vm');
      expect(stuckResult.status).toBe(1);
      expect(stuckResult.stderr).toContain('could not be removed');
      expect(readCalls(stuckMachine).some((call) => call.startsWith('apt-get'))).toBe(false);
    });
  });
});
