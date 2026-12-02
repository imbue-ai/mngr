import { basename } from 'node:path';

import { DoorwayError } from '../errors.js';
import { DEFAULT_CREDENTIAL_HEADER, TOKEN_PLACEHOLDER } from './customServices.js';

/**
 * Latchkey describes how a service's credentials are stored by hand with an
 * example of the command that stores them, in which each value to supply is
 * an angle-bracketed placeholder:
 *
 *     latchkey auth set-nocurl aws <access-key-id> <secret-access-key>
 *
 * A client shows one input for each placeholder, and the doorway fills the
 * values into the command and runs it. This module reads an example into
 * its arguments and placeholders, and fills values back in.
 */

const LATCHKEY_COMMAND_NAME = 'latchkey';
// A name may not start with whitespace, so that a comparison like `a < b` in an example is no placeholder.
const PLACEHOLDER_PATTERN = /<([^<>\s][^<>]*)>/g;
// A root option of latchkey: it goes before the subcommand, and not after the example's own arguments.
const ACCOUNT_OPTION = '--account';
// Lines of a failed command that restate how it is run in a terminal, and the frames of a crash.
const DROPPED_DETAIL_LINE_PREFIXES = ['example:', 'usage:', 'at ', 'file://'] as const;
const ERROR_LINE_PREFIX = 'error:';
// Enough for a sentence or two. Past that it is a crash, which is no explanation.
const MAX_DETAIL_LENGTH = 300;
const SHELL_SAFE_PATTERN = /^[A-Za-z0-9@%+=:,./_-]+$/;

/** An example command cannot be turned into one that can be filled in and run. */
export class CredentialCommandError extends DoorwayError {}

/** An example command as its arguments, with the placeholders still in them. */
export interface ParsedCredentialCommand {
  /** The arguments after the program's own name. */
  readonly argvTemplate: readonly string[];
  /** The placeholders, each once, in the order they first appear. */
  readonly parameterNames: readonly string[];
}

/** Split a command line into its words as a POSIX shell would, with its quotes and escapes read and no expansion. */
export function splitCommandLine(commandLine: string): readonly string[] {
  const words: string[] = [];
  let word: string | null = null;
  let quote: '"' | "'" | null = null;
  for (let index = 0; index < commandLine.length; index += 1) {
    const character = commandLine.charAt(index);
    if (quote === "'") {
      if (character === "'") {
        quote = null;
      } else {
        word = (word ?? '') + character;
      }
    } else if (quote === '"') {
      if (character === '"') {
        quote = null;
      } else if (character === '\\' && ['"', '\\'].includes(commandLine.charAt(index + 1))) {
        index += 1;
        word = (word ?? '') + commandLine.charAt(index);
      } else {
        word = (word ?? '') + character;
      }
    } else if (character === "'" || character === '"') {
      quote = character;
      word ??= '';
    } else if (character === '\\') {
      if (index + 1 >= commandLine.length) {
        throw new CredentialCommandError('the command ends in an escape character');
      }
      index += 1;
      word = (word ?? '') + commandLine.charAt(index);
    } else if (/\s/.test(character)) {
      if (word !== null) {
        words.push(word);
        word = null;
      }
    } else {
      word = (word ?? '') + character;
    }
  }
  if (quote !== null) {
    throw new CredentialCommandError('the command has a quote that is never closed');
  }
  if (word !== null) {
    words.push(word);
  }
  return words;
}

/** One word as a POSIX shell reads it back whole. */
export function quoteForShell(word: string): string {
  if (word === '') {
    return "''";
  }
  return SHELL_SAFE_PATTERN.test(word) ? word : `'${word.replaceAll("'", `'"'"'`)}'`;
}

/**
 * The command for a service that suggests none: `latchkey auth set` stores
 * request headers for any service, so a token in a header can always be
 * asked for. `header` is the line the token is sent under, with `{token}`
 * where the value goes, or null for the bearer default.
 */
export function fallbackSetCredentialsExample(serviceName: string, header: string | null): string {
  const line = (header ?? DEFAULT_CREDENTIAL_HEADER).replaceAll(TOKEN_PLACEHOLDER, '<token>');
  return `latchkey auth set ${serviceName} -H ${quoteForShell(line)}`;
}

/**
 * The command a service's credentials form is built from. A registration
 * with a header of its own wins over what latchkey reports: latchkey reports
 * every registered service as a bearer command, which would send the token
 * under the wrong header. Any other service keeps what it reports.
 */
export function setCredentialsExampleFor(
  serviceName: string,
  reportedExample: string | null,
  credentialHeader: string | null
): string {
  if (credentialHeader !== null && credentialHeader !== DEFAULT_CREDENTIAL_HEADER) {
    return fallbackSetCredentialsExample(serviceName, credentialHeader);
  }
  return reportedExample === null || reportedExample === ''
    ? fallbackSetCredentialsExample(serviceName, credentialHeader)
    : reportedExample;
}

function distinctPlaceholderNames(argvTemplate: readonly string[]): readonly string[] {
  const names = argvTemplate.flatMap((argument) =>
    [...argument.matchAll(PLACEHOLDER_PATTERN)].map((match) => match[1] ?? '')
  );
  return [...new Set(names)];
}

/**
 * Read an example into its arguments and the values to ask for. An example
 * that is not a latchkey command, or that has no placeholder, is refused:
 * there is then nothing to ask for.
 */
export function parseCredentialCommandExample(commandExample: string): ParsedCredentialCommand {
  let words: readonly string[];
  try {
    words = splitCommandLine(commandExample);
  } catch (error) {
    if (error instanceof CredentialCommandError) {
      throw new CredentialCommandError(`the suggested command could not be parsed: ${commandExample}`);
    }
    throw error;
  }
  const program = words[0];
  if (program === undefined) {
    throw new CredentialCommandError('latchkey suggested no command for setting credentials');
  }
  if (basename(program) !== LATCHKEY_COMMAND_NAME) {
    throw new CredentialCommandError(`the suggested command does not invoke latchkey: ${commandExample}`);
  }
  const argvTemplate = words.slice(1);
  const parameterNames = distinctPlaceholderNames(argvTemplate);
  if (parameterNames.length === 0) {
    throw new CredentialCommandError(`the suggested command has no <...> parameters to fill in: ${commandExample}`);
  }
  return { argvTemplate, parameterNames };
}

/**
 * What a refused credential command said that is worth showing: latchkey's
 * account of what is wrong with the value, without its usage lines, the
 * frames of a crash, and the `Error:` in front. Empty when nothing is left.
 */
export function describeCredentialCommandFailure(detail: string): string {
  const keptLines = detail
    .split(/\r\n|\r|\n/)
    .map((line) => line.trim())
    .filter(
      (line) => line !== '' && !DROPPED_DETAIL_LINE_PREFIXES.some((prefix) => line.toLowerCase().startsWith(prefix))
    );
  const firstLine = keptLines[0];
  if (firstLine !== undefined && firstLine.toLowerCase().startsWith(ERROR_LINE_PREFIX)) {
    keptLines[0] = firstLine.slice(ERROR_LINE_PREFIX.length).trim();
  }
  const described = keptLines.filter((line) => line !== '').join(' ');
  return described.length <= MAX_DETAIL_LENGTH ? described : `${described.slice(0, MAX_DETAIL_LENGTH).trimEnd()}...`;
}

/**
 * The arguments of a parsed command with the values filled in, for one
 * account. Each value is trimmed, because it is pasted. The result holds the
 * values as they are, so it is never logged.
 */
export function buildCredentialCommandArgv(
  parsedCommand: ParsedCredentialCommand,
  valueByParameterName: ReadonlyMap<string, string>,
  account: string
): readonly string[] {
  const valueByName = new Map(
    parsedCommand.parameterNames.map((name) => [name, (valueByParameterName.get(name) ?? '').trim()] as const)
  );
  const blankNames = parsedCommand.parameterNames.filter((name) => valueByName.get(name) === '');
  if (blankNames.length > 0) {
    throw new CredentialCommandError(`no value was supplied for: ${blankNames.join(', ')}`);
  }
  const filledArgv = parsedCommand.argvTemplate.map((argument) =>
    argument.replace(PLACEHOLDER_PATTERN, (placeholder, name: string) => valueByName.get(name) ?? placeholder)
  );
  return [ACCOUNT_OPTION, account, ...filledArgv];
}
