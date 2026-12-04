import { AsyncLocalStorage } from 'node:async_hooks';
import { existsSync, readdirSync, renameSync, rmSync, statSync } from 'node:fs';
import type * as http from 'node:http';
import { isAbsolute, join } from 'node:path';

import {
  Config as LatchkeyConfig,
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
  type PermissionCheck,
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

/** A request to a service that the policy its caller is held to refused. */
export interface RefusedRequest {
  /** The request as it would be sent, before any credential is put into it. */
  readonly request: Request;
  /** The account whose credentials the request would be sent with. */
  readonly account: string;
  /** The policy file the gateway held the caller to. */
  readonly policyPath: string;
  /** Whether the gateway reads its policies without the permission library's own schemas. */
  readonly isWithoutBuiltinSchemas: boolean;
}

/** Whether a request its caller's policy refused is let through all the same. */
export type RefusedRequestCheck = (refused: RefusedRequest) => Promise<boolean>;

export interface GatewayRequest extends LatchkeyDirectoryEnvironment {
  readonly maxBodySizeBytes: number;
  readonly extensions: readonly Extension[];
  /** A second look at each request to a service that its caller's policy refused, or null for a gateway that takes none. */
  readonly checkRefused: RefusedRequestCheck | null;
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
 * The policy file a caller's token names, or null for a text that is no such
 * token. The token is read and not verified: latchkey verifies it before it
 * checks any permission, and answers a request whose token it cannot verify
 * without checking one, so only a verified token is ever read here.
 */
function policyPathNamedBy(token: string): string | null {
  const segments = token.split('.');
  const payloadSegment = segments[1];
  if (segments.length !== 3 || payloadSegment === undefined) {
    return null;
  }
  let payload: unknown;
  try {
    payload = JSON.parse(Buffer.from(payloadSegment, 'base64url').toString('utf-8'));
  } catch (error) {
    if (error instanceof SyntaxError) {
      return null;
    }
    throw error;
  }
  const policyPath =
    typeof payload === 'object' && payload !== null && 'permissionsConfig' in payload
      ? payload.permissionsConfig
      : undefined;
  return typeof policyPath === 'string' && isAbsolute(policyPath) ? policyPath : null;
}

/**
 * What tells a gateway's permission check which policy a request's caller is
 * held to. Latchkey hands a check the request and the account alone, so the
 * headers a request to the gateway arrived with are kept for as long as it
 * is handled, and the check reads the caller's token from them.
 */
interface RefusedRequestRouting {
  readonly checkPermission: PermissionCheck;
  /** The handler that keeps each request's headers while `handler` handles it. */
  wrap(handler: GatewayRequestHandler): GatewayRequestHandler;
}

function routeRefusedRequests(variables: LatchkeyEnvironment, checkRefused: RefusedRequestCheck): RefusedRequestRouting {
  const headersOfRequest = new AsyncLocalStorage<http.IncomingHttpHeaders>();
  // What latchkey reads its own configuration from, so that the policy of a
  // caller with no token, and whether the library's schemas are read, are
  // the gateway's own answers.
  const latchkeyConfig = new LatchkeyConfig((name) => variables[name]);
  return {
    checkPermission: async (request, metadata, defaultCheck) => {
      if (await defaultCheck()) {
        return true;
      }
      const headers = headersOfRequest.getStore();
      const account = metadata.account;
      // A request to an extension is sent with no account's credentials.
      if (headers === undefined || account === undefined) {
        return false;
      }
      const token = headers[GATEWAY_PERMISSIONS_OVERRIDE_HEADER.toLowerCase()];
      const policyPath = typeof token === 'string' ? policyPathNamedBy(token) : latchkeyConfig.permissionsConfigPath;
      if (policyPath === null) {
        return false;
      }
      return checkRefused({
        request,
        account,
        policyPath,
        isWithoutBuiltinSchemas: latchkeyConfig.permissionsDoNotUseBuiltinSchemas,
      });
    },
    wrap: (handler) => ({
      handleRequest: (request, response) => {
        headersOfRequest.run(request.headers, () => {
          handler.handleRequest(request, response);
        });
      },
      close: () => handler.close(),
    }),
  };
}

/**
 * Build the gateway's request handler over a latchkey directory, which starts
 * its extensions. Latchkey does first what its program does when it starts:
 * it checks for curl and for files others can read, and migrates the
 * directory.
 */
export async function buildGateway(request: GatewayRequest, logger: Logger): Promise<GatewayBuildResult> {
  try {
    const routing =
      request.checkRefused === null ? null : routeRefusedRequests(request.variables, request.checkRefused);
    const built = await withBrokenPluginsSetAside<GatewayRequestHandler>(request.directory, logger, async () => {
      try {
        const handler = await createEmbeddedGateway({
          env: request.variables,
          extensions: request.extensions,
          maxBodySize: request.maxBodySizeBytes,
          log: logger.info,
          errorLog: logger.error,
          ...(routing === null ? {} : { checkPermission: routing.checkPermission }),
        });
        return { kind: 'done', value: routing === null ? handler : routing.wrap(handler) };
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
