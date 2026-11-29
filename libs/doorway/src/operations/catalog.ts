import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

import { describeError } from '../errors.js';
import { listPlugins } from '../gateway.js';
import type { Logger } from '../logging.js';
import { CONFIG_FILENAME, PLUGINS_DIRECTORY_NAME } from '../machine/files.js';
import {
  CredentialCommandError,
  parseCredentialCommandExample,
  setCredentialsExampleFor,
  type ParsedCredentialCommand,
} from '../policy/credentialCommands.js';
import {
  customServiceCredentialHeader,
  customServiceLabel,
  listCustomServices,
  registrationCredentialHeader,
  registrationLoginFlowName,
  registrationLoginFlowParams,
  registrationLoginUrl,
  type CustomServiceDescription,
} from '../policy/customServices.js';
import { compareText, type JsonObject } from '../policy/json.js';
import { readRegisteredServices } from '../policy/latchkeyConfig.js';
import {
  customServiceEntry,
  listPluginServiceEntries,
  loadBundledServices,
  type ServiceEntry,
  type ServiceScope,
} from '../policy/servicesCatalog.js';
import type { MachineStore, ServiceDescription } from './host.js';
import type { Operation } from './route.js';
import type { CatalogRegistration, CatalogService, CatalogSignIn, MachineCatalog } from './types.js';

const BROWSER_AUTH_OPTION = 'browser';
const SET_AUTH_OPTION = 'set';
// What a plugin's installer writes into its directory: the commit it was installed at.
const PLUGIN_COMMIT_STAMP_FILENAME = '.mngr-latchkey-commit';

/** One service of a machine's catalog, with what the operations need of it beyond what a client is answered. */
export interface CatalogServiceRecord {
  readonly entry: ServiceEntry;
  /** Whether the machine's latchkey serves the service, and so can hold an account of it. */
  readonly isServedByLatchkey: boolean;
  readonly signIn: CatalogSignIn;
  /** The command its typed credentials are stored with, or null when it takes none. */
  readonly credentialCommand: ParsedCredentialCommand | null;
  readonly registration: CatalogRegistration | null;
}

/** A machine's catalog as it was built: what a client is answered, and the same by service and by scope. */
export interface BuiltCatalog {
  readonly answer: MachineCatalog;
  readonly services: ReadonlyMap<string, CatalogServiceRecord>;
  readonly scopes: ReadonlyMap<string, ServiceScope>;
}

function sha256Hex(content: string | Buffer): string {
  return createHash('sha256').update(content).digest('hex');
}

/**
 * How an account of a service is connected, and the command its typed
 * credentials are stored with, from what latchkey says of the service: null
 * for a service it says nothing of. `credentialHeader` is the header a
 * registered service sends a typed value under, when it names one.
 */
export function describeSignIn(
  serviceName: string,
  description: ServiceDescription | null,
  credentialHeader: string | null
): { readonly signIn: CatalogSignIn; readonly credentialCommand: ParsedCredentialCommand | null } {
  // A service latchkey names no way to sign in to is offered its browser sign-in.
  const isBrowserSupported =
    description === null ||
    description.authOptions.length === 0 ||
    description.authOptions.includes(BROWSER_AUTH_OPTION);
  let credentialCommand: ParsedCredentialCommand | null = null;
  // Beside a browser sign-in a form is offered only where latchkey says the
  // service takes typed credentials: the command falls back to a bearer
  // token for a service that suggests none, which is no offer to make of a
  // service that never said it takes one.
  if (description !== null && (!isBrowserSupported || description.authOptions.includes(SET_AUTH_OPTION))) {
    try {
      credentialCommand = parseCredentialCommandExample(
        setCredentialsExampleFor(serviceName, description.setCredentialsExample, credentialHeader)
      );
    } catch (error) {
      if (!(error instanceof CredentialCommandError)) {
        throw error;
      }
    }
  }
  return {
    signIn: {
      is_browser_supported: isBrowserSupported,
      is_system_browser_supported: description?.isSystemBrowserLoginSupported ?? false,
      credential_fields: credentialCommand?.parameterNames ?? [],
    },
    credentialCommand,
  };
}

/** How a registered service was described, as a client is answered it. */
export function describeRegistration(service: CustomServiceDescription): CatalogRegistration {
  const loginUrl = registrationLoginUrl(service.registration);
  const loginFlow = registrationLoginFlowName(service.registration);
  return {
    origin: customServiceLabel(service.domain, service.scheme),
    login:
      loginUrl === null || loginFlow === null
        ? null
        : { url: loginUrl, flow: loginFlow, flow_params: registrationLoginFlowParams(service.registration) },
    credential_header: registrationCredentialHeader(service.registration),
  };
}

function answerOf(record: CatalogServiceRecord): CatalogService {
  return {
    name: record.entry.name,
    display_name: record.entry.displayName,
    kind: record.entry.kind,
    scopes: record.entry.scopes.map((scope) => ({
      scope: scope.scope,
      display_name: scope.displayName,
      description: scope.description,
      permissions: scope.permissions.map((permission) => ({
        name: permission.name,
        description: permission.description,
        is_implicit: permission.isImplicit,
      })),
    })),
    sign_in: record.signIn,
    registration: record.registration,
  };
}

async function buildCatalog(store: MachineStore, latchkeyDirectory: string, logger: Logger): Promise<BuiltCatalog> {
  const servedNames = new Set(await store.listServiceNames());
  const registeredServices: JsonObject = readRegisteredServices(latchkeyDirectory);
  const bundled = loadBundledServices();
  const shippedNames = new Set(bundled.map((entry) => entry.name));
  const plugins = listPluginServiceEntries(shippedNames, (serviceName) => servedNames.has(serviceName));
  plugins.forEach((entry) => shippedNames.add(entry.name));
  const customServices = listCustomServices(registeredServices, shippedNames, (name, reason) => {
    logger.warning(`Leaving the registered service ${name} out of the catalog: ${reason}`);
  });
  const registrationByName = new Map(customServices.map((service) => [service.name, describeRegistration(service)]));
  const registered = customServices.map(customServiceEntry).sort((left, right) => compareText(left.name, right.name));

  const services = new Map<string, CatalogServiceRecord>();
  const scopes = new Map<string, ServiceScope>();
  for (const entry of [...bundled, ...plugins, ...registered]) {
    const isServedByLatchkey = servedNames.has(entry.name);
    const description = isServedByLatchkey ? await store.describeService(entry.name, { isOffline: true }) : null;
    services.set(entry.name, {
      entry,
      isServedByLatchkey,
      ...describeSignIn(entry.name, description, customServiceCredentialHeader(registeredServices, entry.name)),
      registration: registrationByName.get(entry.name) ?? null,
    });
    entry.scopes.forEach((scope) => scopes.set(scope.scope, scope));
  }
  const answeredServices = [...services.values()].map(answerOf);
  return {
    answer: { version: sha256Hex(JSON.stringify(answeredServices)), services: answeredServices },
    services,
    scopes,
  };
}

/**
 * Keeps the catalog a doorway last built, and builds it again when what it
 * was built from changed: the machine's `config.json`, which holds its
 * registered services, or its plugins. A doorway that changed is another
 * process, which holds no catalog yet.
 */
export class CatalogKeeper {
  private readonly store: MachineStore;
  private readonly latchkeyDirectory: string;
  private readonly logger: Logger;
  private kept: { readonly stamp: string; readonly catalog: BuiltCatalog } | null = null;
  private building: { readonly stamp: string; readonly catalog: Promise<BuiltCatalog> } | null = null;

  constructor(store: MachineStore, latchkeyDirectory: string, logger: Logger) {
    this.store = store;
    this.latchkeyDirectory = latchkeyDirectory;
    this.logger = logger;
  }

  /** The catalog as the machine stands now. */
  async current(): Promise<BuiltCatalog> {
    const stamp = this.readStamp();
    if (this.kept?.stamp === stamp) {
      return this.kept.catalog;
    }
    // Two requests that find no catalog kept share one build.
    const building =
      this.building?.stamp === stamp
        ? this.building
        : { stamp, catalog: buildCatalog(this.store, this.latchkeyDirectory, this.logger) };
    this.building = building;
    try {
      const catalog = await building.catalog;
      this.kept = { stamp, catalog };
      return catalog;
    } finally {
      if (this.building === building) {
        this.building = null;
      }
    }
  }

  /** The version of the catalog that is kept, or null when none is kept that is still the machine's. */
  keptVersion(): string | null {
    return this.kept !== null && this.kept.stamp === this.readStamp() ? this.kept.catalog.answer.version : null;
  }

  /** What identifies everything a catalog is built from, apart from the doorway itself. */
  private readStamp(): string {
    const configPath = join(this.latchkeyDirectory, CONFIG_FILENAME);
    return sha256Hex(
      JSON.stringify({
        config: existsSync(configPath) ? sha256Hex(readFileSync(configPath)) : null,
        plugins: this.readPluginStamps(),
      })
    );
  }

  /** Each plugin with the commit it was installed at, or null for plugins that cannot be listed. */
  private readPluginStamps(): readonly unknown[] | null {
    let plugins: ReturnType<typeof listPlugins>;
    try {
      plugins = listPlugins(this.latchkeyDirectory);
    } catch (error) {
      // The same failure keeps every latchkey command from running.
      this.logger.warning(`The plugins of this machine could not be listed: ${describeError(error)}`);
      return null;
    }
    return plugins.map((plugin) => {
      const commitPath = join(
        this.latchkeyDirectory,
        PLUGINS_DIRECTORY_NAME,
        plugin.name,
        PLUGIN_COMMIT_STAMP_FILENAME
      );
      return { ...plugin, commit: existsSync(commitPath) ? readFileSync(commitPath, 'utf-8').trim() : null };
    });
  }
}

export function catalogOperations(catalog: CatalogKeeper): readonly Operation[] {
  return [
    {
      name: 'catalog',
      method: 'GET',
      turn: 'NONE',
      handle: async () => (await catalog.current()).answer,
    },
  ];
}
