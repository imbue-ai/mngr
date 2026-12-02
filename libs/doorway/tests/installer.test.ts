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
const APT_ARCHIVES_DIRECTORY = '/var/cache/apt/archives';
const OUTCOME_DONE = 'MNGR_LATCHKEY_OUTCOME=DONE\n';
const OUTCOME_MACHINE_NEWER = 'MNGR_LATCHKEY_OUTCOME=MACHINE_NEWER\n';
const OUTCOME_REPOSITORY_NOT_READ = 'MNGR_LATCHKEY_OUTCOME=REPOSITORY_NOT_READ\n';
const NOTE_REPOSITORY_NOT_FOLLOWED = 'MNGR_LATCHKEY_NOTE=REPOSITORY_NOT_FOLLOWED\n';
/** The one version the repository's index lists, where a test names no other. */
const LISTED_VERSION = '0.1.0~dev.20261201T101500.4f2a9c1b77de';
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
 * locale. apt-cache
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
      printf '%s\\n' 'W: Failed to fetch the index' >&2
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
      *) keep_download ;;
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

/** The read that tells whether apt can keep an entry the installer has just written. */
const ENTRY_READ = (machine: Machine): string =>
  'apt-get -o DPkg::Lock::Timeout=120 update ' +
  `-o Dir::Etc::sourcelist=${machine.root}${APT_SOURCES_FILE} -o Dir::Etc::sourceparts=- ` +
  '-o APT::Get::List-Cleanup=0 -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20';
/** The read of the index an install from the repository needs, which fails on any error. */
const SCOPED_UPDATE = (machine: Machine): string => `${ENTRY_READ(machine)} -o APT::Update::Error-Mode=any`;
const WHAT_APT_READS_OF_THE_REPOSITORY = [APT_SOURCES_FILE, RELEASE_KEYRING_FILE, DEV_KEYRING_FILE];
/** What has dpkg finish whatever it was ended in the middle of, before apt is asked to install. */
const FINISH_PENDING = 'dpkg --configure -a';
const INSTALL_FROM_REPOSITORY = 'apt-get -o DPkg::Lock::Timeout=120 install -y imbue-doorway';
/** The fetch of the version that takes the place of a package about to be purged, and its install afterwards. */
const FETCH_LISTED = (version: string): string =>
  `apt-get -o DPkg::Lock::Timeout=120 install -y --download-only --allow-downgrades imbue-doorway=${version}`;
const INSTALL_LISTED = (version: string): string => `${INSTALL_FROM_REPOSITORY}=${version}`;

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
      expect(readChanges(machine)).toEqual([SCOPED_UPDATE(machine), FINISH_PENDING, INSTALL_FROM_REPOSITORY]);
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
        'apt-get -o DPkg::Lock::Timeout=120 update',
        `apt-get -o DPkg::Lock::Timeout=120 install -y --allow-downgrades ${localPackage}`,
      ]);
    });

    it('reads the lists of every source too, after the repository\'s own, when a package the doorway depends on is missing', () => {
      const machine = makeMachine();
      writeFileSync(join(machine.root, 'dependency-missing'), '');

      const result = runInstaller(machine);

      expect(result).toEqual({ status: 0, stdout: OUTCOME_DONE, stderr: '' });
      expect(readChanges(machine)).toEqual([
        SCOPED_UPDATE(machine),
        FINISH_PENDING,
        'apt-get -o DPkg::Lock::Timeout=120 update',
        INSTALL_FROM_REPOSITORY,
      ]);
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

    it('leaves that doorway alone, and no entry behind, where the repository is not there', () => {
      const machine = makeMachine({ packageState: 'ii ', hasUpdater: true });
      writeFileSync(join(machine.root, 'repository-is-missing'), '');

      const result = runInstaller(machine);

      expect(result).toMatchObject({ status: 0, stdout: NOTE_REPOSITORY_NOT_FOLLOWED + OUTCOME_DONE });
      expect(readChanges(machine)).toEqual([ENTRY_READ(machine)]);
      expect(readTrusted(machine)).toEqual([]);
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
          'apt-get -o DPkg::Lock::Timeout=120 install -y --reinstall imbue-doorway',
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
        'apt-get -o DPkg::Lock::Timeout=120 install -y --reinstall imbue-doorway',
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
        FETCH_LISTED(LISTED_VERSION),
        'dpkg --purge imbue-doorway',
        INSTALL_LISTED(LISTED_VERSION),
      ]);
      // The index is listed from the doorway's entry alone, as it was read.
      expect(readCalls(machine)).toContain(
        `apt-cache -o Dir::Etc::sourcelist=${machine.root}${APT_SOURCES_FILE} -o Dir::Etc::sourceparts=- ` +
          '-o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache= madison imbue-doorway'
      );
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
        FETCH_LISTED('0.2.0'),
        'dpkg --purge imbue-doorway',
        INSTALL_LISTED('0.2.0'),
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
        FETCH_LISTED(LISTED_VERSION),
        'dpkg --purge imbue-doorway',
        INSTALL_LISTED(LISTED_VERSION),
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
        'apt-get -o DPkg::Lock::Timeout=120 install -y --reinstall imbue-doorway',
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
        expect(readChanges(machine)).toEqual([SCOPED_UPDATE(machine), FINISH_PENDING, INSTALL_FROM_REPOSITORY]);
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
