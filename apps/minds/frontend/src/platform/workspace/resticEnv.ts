// The `KEY=value` block a person types for backup storage of their own, read
// as the workspace reads its `restic.env`: what one side writes has to read
// the same on the other. The workspace and the desktop's backend read it in
// Python (`parse_restic_env` in imbue/minds/desktop_client/backup_env_store.py),
// so a line ends and a blank is trimmed where Python says, which is not where
// JavaScript's own `trim` and line breaks say.

// Where Python's `str.splitlines` ends a line, and what its `str.strip`
// removes. Both name control characters, on purpose.
/* eslint-disable no-control-regex */
const LINE_BREAK = /\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/;
const LEADING_BLANKS =
  /^[\t\n\v\f\r\x1c-\x1f \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/;
const TRAILING_BLANKS =
  /[\t\n\v\f\r\x1c-\x1f \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/;
/* eslint-enable no-control-regex */

function withoutLeadingBlanks(text: string): string {
  return text.replace(LEADING_BLANKS, "");
}

function trimmed(text: string): string {
  return withoutLeadingBlanks(text).replace(TRAILING_BLANKS, "");
}

/** The assignments of a `KEY=value` block, by key. A leading `export` is
 * dropped, one layer of matching quotes around a value is removed, and
 * comments, blank lines and lines without a key are skipped. Nothing is
 * expanded. Of two assignments to one key the later stands. */
export function parseResticEnv(text: string): Map<string, string> {
  const assignments = new Map<string, string>();
  for (const rawLine of text.split(LINE_BREAK)) {
    let line = trimmed(rawLine);
    if (line === "" || line.startsWith("#")) continue;
    if (line.startsWith("export "))
      line = withoutLeadingBlanks(line.slice("export ".length));
    const equals = line.indexOf("=");
    if (equals < 0) continue;
    const key = trimmed(line.slice(0, equals));
    let value = trimmed(line.slice(equals + 1));
    if (key === "") continue;
    const isQuoted =
      value.length >= 2 &&
      value[0] === value[value.length - 1] &&
      (value[0] === '"' || value[0] === "'");
    if (isQuoted) value = value.slice(1, -1);
    assignments.set(key, value);
  }
  return assignments;
}

/** The address of the repository an env's credentials open, as the desktop's
 * backend takes it (`repository_of_env`): its `RESTIC_REPOSITORY` with the
 * blanks around it and its trailing slashes removed, since restic reads a
 * trailing slash as optional. "" when the env names none. */
export function repositoryOfEnv(envText: string): string {
  return trimmed(
    parseResticEnv(envText).get("RESTIC_REPOSITORY") ?? "",
  ).replace(/\/+$/, "");
}

// A repository of Imbue Cloud's backup store: restic's REST backend at
// `<hyphen-stripped user id>/<workspace id>/`. The two last parts of the path
// are what tell it from a REST server of the user's own.
const BACKUP_STORE_REPOSITORY =
  /^rest:https?:\/\/[^/]+\/[0-9a-f]{32}\/agent-[0-9a-f]+\/?$/;
// CLEANUP: remove the legacy bucket, with the backend's reading of one
// (`is_legacy_bucket_repository`), once no env names an S3 bucket Imbue Cloud
// made.
const LEGACY_BUCKET_ENDPOINT = ".r2.cloudflarestorage.com";

/** Whether an env's credentials are for storage of the user's own: any
 * repository that is not one Imbue Cloud made, which is a repository of its
 * backup store or, from before the store, a bucket at Cloudflare R2 named
 * `<owner>--<name>`. The desktop's backend makes the same judgment
 * (`is_own_storage_env`), and `own-storage-env-cases.json` at the front end's
 * root holds the two to it. */
export function isOwnStorageEnv(envText: string): boolean {
  const repository = parseResticEnv(envText).get("RESTIC_REPOSITORY") ?? "";
  if (BACKUP_STORE_REPOSITORY.test(trimmed(repository))) return false;
  // The backend reads a legacy bucket from the value as parsed, with the
  // blanks a quoted value keeps.
  const isLegacyBucket =
    repository.startsWith("s3:") && repository.includes(LEGACY_BUCKET_ENDPOINT);
  const bucketName = repository.replace(/\/+$/, "").split("/").pop() ?? "";
  return !(isLegacyBucket && bucketName.includes("--"));
}

/** Whether a workspace's backup credentials, those in use and those it keeps
 * of repositories it left, include any for storage of the user's own. */
export function holdsOwnStorageCredentials(
  envInUse: string | null,
  archivedEnvs: readonly string[],
): boolean {
  return [...(envInUse === null ? [] : [envInUse]), ...archivedEnvs].some(
    isOwnStorageEnv,
  );
}
