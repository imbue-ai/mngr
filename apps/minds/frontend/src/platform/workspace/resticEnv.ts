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
