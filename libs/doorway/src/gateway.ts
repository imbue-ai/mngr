import { existsSync, readdirSync, renameSync, rmSync, statSync } from 'node:fs';
import { join } from 'node:path';

import {
  createEmbeddedGateway,
  CurlNotFoundError,
  EncryptedStorageError,
  EncryptionError,
  EncryptionKeyError,
  ExtensionStartError,
  InsecureFilePermissionsError,
  MigrationError,
  PluginLoadError,
  runCli,
  type CliResult,
  type Extension,
  type GatewayRequestHandler,
  type LatchkeyEnvironment,
} from 'latchkey';

import { describeError, DoorwayError } from './errors.js';
import type { Logger } from './logging.js';
import { PLUGINS_DIRECTORY_NAME } from './machine/files.js';

/** How long a gateway being stopped gives the requests it is handling. */
export const GATEWAY_STOP_DEADLINE_MILLISECONDS = 10_000;

/** The header a caller of the gateway presents its listen password in. */
export const GATEWAY_PASSWORD_HEADER = 'X-Latchkey-Gateway-Password';

/** The header a caller of the gateway presents the token that names the policy it is held to in. */
export const GATEWAY_PERMISSIONS_OVERRIDE_HEADER = 'X-Latchkey-Gateway-Permissions-Override';

const SET_ASIDE_SUFFIX = '.set-aside';
const PLUGIN_LOAD_ERROR_NAME_PATTERN = /Failed to load plugin '(.+?)': /;

/** Why a gateway could not be built over a latchkey directory. */
export type GatewayFailureReason =
  | 'INVALID_KEY'
  | 'CURL_NOT_FOUND'
  | 'INSECURE_FILE_PERMISSIONS'
  | 'DATA_FORMAT_UNSUPPORTED'
  | 'STORE_UNREADABLE'
  | 'EXTENSION_START_FAILED'
  | 'UNEXPECTED_ERROR';

/** What latchkey is told of one directory: the directory, its key, and the settings it reads as variables. */
export interface LatchkeyDirectoryEnvironment {
  /** The latchkey directory the variables name, whose plugins are the ones set aside. */
  readonly directory: string;
  /**
   * Every `LATCHKEY_*` variable latchkey reads. It replaces the process's
   * own, so one left out counts as unset.
   */
  readonly variables: LatchkeyEnvironment;
}

export interface GatewayRequest extends LatchkeyDirectoryEnvironment {
  readonly maxBodySizeBytes: number;
  readonly extensions: readonly Extension[];
}

export interface BuildFailure {
  readonly isBuilt: false;
  readonly reason: GatewayFailureReason;
  readonly detail: string;
}

export type GatewayBuildResult = { readonly isBuilt: true; readonly handler: GatewayRequestHandler } | BuildFailure;

export type PluginState = 'LOADED' | 'SET_ASIDE';

export interface PluginReport {
  readonly name: string;
  readonly state: PluginState;
}

function pluginsDirectoryOf(directory: string): string {
  return join(directory, PLUGINS_DIRECTORY_NAME);
}

function setAsideNameOf(pluginName: string): string {
  return `.${pluginName}${SET_ASIDE_SUFFIX}`;
}

/** Whether the path is a directory once links are followed, which is what latchkey loads a plugin from. */
function isDirectory(path: string): boolean {
  return statSync(path, { throwIfNoEntry: false })?.isDirectory() ?? false;
}

/**
 * The plugins of a latchkey directory: the ones latchkey loads, and the ones
 * set aside because it could not. A plugin that was installed again beside
 * the copy an earlier failure set aside is one latchkey loads.
 */
export function listPlugins(directory: string): readonly PluginReport[] {
  const pluginsDirectory = pluginsDirectoryOf(directory);
  if (!existsSync(pluginsDirectory)) {
    return [];
  }
  const loadedNames = new Set<string>();
  const setAsideNames = new Set<string>();
  for (const name of readdirSync(pluginsDirectory)) {
    if (name.startsWith('.') && name.endsWith(SET_ASIDE_SUFFIX)) {
      setAsideNames.add(name.slice(1, -SET_ASIDE_SUFFIX.length));
    } else if (!name.startsWith('.') && name !== 'node_modules' && isDirectory(join(pluginsDirectory, name))) {
      loadedNames.add(name);
    }
  }
  const reports: PluginReport[] = [
    ...[...loadedNames].map((name) => ({ name, state: 'LOADED' as const })),
    ...[...setAsideNames].filter((name) => !loadedNames.has(name)).map((name) => ({ name, state: 'SET_ASIDE' as const })),
  ];
  return reports.sort((left, right) => left.name.localeCompare(right.name));
}

/**
 * Rename a plugin's directory to a name latchkey skips, so that the next
 * attempt loads every other plugin. Whatever installs the directory's
 * plugins finds this one missing and installs it again.
 */
function setPluginAside(directory: string, pluginName: string): boolean {
  if (pluginName.includes('/') || pluginName.startsWith('.')) {
    return false;
  }
  const pluginsDirectory = pluginsDirectoryOf(directory);
  const pluginDirectory = join(pluginsDirectory, pluginName);
  if (!existsSync(pluginDirectory)) {
    return false;
  }
  const setAsideDirectory = join(pluginsDirectory, setAsideNameOf(pluginName));
  rmSync(setAsideDirectory, { recursive: true, force: true });
  renameSync(pluginDirectory, setAsideDirectory);
  return true;
}

function describeFailure(error: unknown): BuildFailure {
  const detail = describeError(error);
  if (error instanceof EncryptionKeyError || error instanceof EncryptionError) {
    return { isBuilt: false, reason: 'INVALID_KEY', detail };
  }
  if (error instanceof CurlNotFoundError) {
    return { isBuilt: false, reason: 'CURL_NOT_FOUND', detail };
  }
  if (error instanceof InsecureFilePermissionsError) {
    return { isBuilt: false, reason: 'INSECURE_FILE_PERMISSIONS', detail };
  }
  if (error instanceof MigrationError) {
    // A store in an older format that the key does not open fails its migration, and is no fault of the format.
    const reason = error.cause instanceof EncryptedStorageError ? 'STORE_UNREADABLE' : 'DATA_FORMAT_UNSUPPORTED';
    return { isBuilt: false, reason, detail };
  }
  if (error instanceof EncryptedStorageError) {
    return { isBuilt: false, reason: 'STORE_UNREADABLE', detail };
  }
  if (error instanceof ExtensionStartError) {
    return { isBuilt: false, reason: 'EXTENSION_START_FAILED', detail };
  }
  return { isBuilt: false, reason: 'UNEXPECTED_ERROR', detail };
}

/** What one attempt at something latchkey loads its plugins for came to. */
type PluginAttempt<T> =
  | { readonly kind: 'done'; readonly value: T }
  /** Latchkey could not load a plugin, and said so in `message`. */
  | { readonly kind: 'pluginFailed'; readonly message: string };

/**
 * Run `attempt` until it is no longer stopped by a plugin latchkey cannot
 * load. Each such plugin is set aside before the next attempt, so one broken
 * plugin does not cost the directory every other service. Resolves to null
 * when a plugin can be neither loaded nor set aside.
 */
async function withBrokenPluginsSetAside<T>(
  directory: string,
  logger: Logger,
  attempt: () => Promise<PluginAttempt<T>>
): Promise<{ readonly value: T } | { readonly value: null; readonly detail: string }> {
  // Each attempt that fails on a plugin removes that plugin from what the next
  // one loads, so the attempts are bounded by the plugins there are.
  const attemptLimit = listPlugins(directory).length + 1;
  for (let attemptIndex = 0; attemptIndex < attemptLimit; attemptIndex += 1) {
    const result = await attempt();
    if (result.kind === 'done') {
      return { value: result.value };
    }
    const pluginName = PLUGIN_LOAD_ERROR_NAME_PATTERN.exec(result.message)?.[1];
    if (pluginName === undefined || !setPluginAside(directory, pluginName)) {
      return { value: null, detail: result.message };
    }
    logger.warning(`Set the latchkey plugin ${pluginName} aside, because it cannot be loaded: ${result.message}`);
  }
  return { value: null, detail: 'A plugin could not be loaded or set aside.' };
}

/**
 * Build the gateway's request handler over a latchkey directory, which starts
 * its extensions. Latchkey does first what its program does when it starts:
 * it checks for curl and for files others can read, and migrates the
 * directory.
 */
export async function buildGateway(request: GatewayRequest, logger: Logger): Promise<GatewayBuildResult> {
  try {
    const built = await withBrokenPluginsSetAside<GatewayRequestHandler>(request.directory, logger, async () => {
      try {
        const handler = await createEmbeddedGateway({
          env: request.variables,
          extensions: request.extensions,
          maxBodySize: request.maxBodySizeBytes,
          log: logger.info,
          errorLog: logger.error,
        });
        return { kind: 'done', value: handler };
      } catch (error) {
        if (error instanceof PluginLoadError) {
          return { kind: 'pluginFailed', message: error.message };
        }
        throw error;
      }
    });
    return built.value === null
      ? { isBuilt: false, reason: 'UNEXPECTED_ERROR', detail: built.detail }
      : { isBuilt: true, handler: built.value };
  } catch (error) {
    // Latchkey's own refusal, or the filesystem's: a plugins directory that
    // cannot be listed, or a plugin that cannot be renamed.
    return describeFailure(error);
  }
}

/** A latchkey command did not do what it was run for. Its message is latchkey's own account of why. */
export class LatchkeyCommandError extends DoorwayError {
  /** What latchkey printed of the failure, with its lines as it printed them. */
  readonly output: string;

  constructor(commandName: string, result: CliResult) {
    const output = result.stderr.trim() || result.stdout.trim();
    const outputOnOneLine = output.replace(/\s*\n\s*/g, ' ');
    super(
      `latchkey ${commandName} failed (exit code ${String(result.exitCode)}): ${outputOnOneLine || 'it said nothing'}`
    );
    this.output = output;
  }
}

export interface LatchkeyCommandOptions {
  readonly stdin?: string;
  /** What a failure calls the command, for one whose first two arguments are not its name. */
  readonly commandName?: string;
}

/**
 * Run one latchkey command inside this process, over the directory the
 * environment names, as the `latchkey` program would run it. A plugin
 * latchkey cannot load is set aside, as for a gateway.
 *
 * Rejects with `LatchkeyCommandError` when the command exits with an error.
 */
export async function runLatchkeyCommand(
  commandArguments: readonly string[],
  environment: LatchkeyDirectoryEnvironment,
  logger: Logger,
  options: LatchkeyCommandOptions = {}
): Promise<CliResult> {
  const commandName = options.commandName ?? commandArguments.slice(0, 2).join(' ');
  const ran = await withBrokenPluginsSetAside<CliResult>(environment.directory, logger, async () => {
    const result = await runCli(commandArguments, { env: environment.variables, stdin: options.stdin });
    // A plugin that cannot be loaded ends a command before it starts, with a line that names the plugin.
    if (result.exitCode !== 0 && PLUGIN_LOAD_ERROR_NAME_PATTERN.test(result.stderr)) {
      return { kind: 'pluginFailed', message: result.stderr.trim() };
    }
    return { kind: 'done', value: result };
  });
  if (ran.value === null) {
    throw new LatchkeyCommandError(commandName, { exitCode: 1, stdout: '', stderr: ran.detail });
  }
  if (ran.value.exitCode !== 0) {
    throw new LatchkeyCommandError(commandName, ran.value);
  }
  return ran.value;
}
