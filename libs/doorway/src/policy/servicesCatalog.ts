import { readFileSync } from 'node:fs';

import { DoorwayError } from '../errors.js';
import {
  baseApiUrlForDomain,
  buildCustomServiceScopeSchema,
  customServiceLabel,
  type CustomServiceDescription,
} from './customServices.js';
import {
  compareText,
  isJsonArray,
  isJsonObject,
  memberOf,
  parseJson,
  type JsonObject,
  type JsonValue,
} from './json.js';

/**
 * The services a machine can be granted, and the scopes and permissions of
 * each. Three kinds make it up: the ones the bundled catalog file describes,
 * which is generated from the permission library's schemas, the ones a
 * latchkey plugin adds, and the ones the machine registered itself. The last
 * two have no schemas of their own, so each gets one scope that pins the
 * hosts its API lives on and lists no permission.
 */

/** The permission that covers a whole scope. Every scope admits it, so the catalog file never lists it. */
export const WILDCARD_PERMISSION_NAME = 'any';

export type ServiceKind = 'BUILT_IN' | 'PLUGIN' | 'REGISTERED';

export interface ScopePermission {
  readonly name: string;
  readonly description: string | null;
  /** A handshake every grant under the scope carries, which is never a choice. */
  readonly isImplicit: boolean;
}

export interface ServiceScope {
  readonly serviceName: string;
  readonly scope: string;
  readonly displayName: string;
  readonly description: string | null;
  /** Without the permission that covers the whole scope. */
  readonly permissions: readonly ScopePermission[];
  /**
   * The definition of the scope itself, for a scope the permission library
   * does not define: a grant that names such a scope has to carry it.
   */
  readonly scopeSchema: JsonObject | null;
}

export interface ServiceEntry {
  readonly name: string;
  readonly displayName: string;
  readonly kind: ServiceKind;
  readonly scopes: readonly ServiceScope[];
}

interface PluginService {
  readonly serviceName: string;
  readonly displayName: string;
  readonly apiDomains: readonly string[];
}

/** A data file this package carries is missing or is not what it should be, which is a fault of the build. */
export class ServiceCatalogError extends DoorwayError {}

const DATA_DIRECTORY_URL = new URL('../data/', import.meta.url);
const BUNDLED_CATALOG_FILENAME = 'services.json';
const SERVICE_PLUGINS_FILENAME = 'service_plugins.json';

export function readDataFile(filename: string): JsonValue {
  let text: string;
  try {
    text = readFileSync(new URL(filename, DATA_DIRECTORY_URL), 'utf-8');
  } catch (error) {
    throw new ServiceCatalogError(
      `The doorway's ${filename} cannot be read: ${error instanceof Error ? error.message : String(error)}`
    );
  }
  try {
    return parseJson(text);
  } catch (error) {
    if (error instanceof SyntaxError) {
      throw new ServiceCatalogError(`The doorway's ${filename} is not JSON.`);
    }
    throw error;
  }
}

function requireText(object: JsonObject, key: string, where: string): string {
  const value = memberOf(object, key);
  if (typeof value !== 'string' || value === '') {
    throw new ServiceCatalogError(`${where} has no ${key}.`);
  }
  return value;
}

function optionalText(object: JsonObject, key: string): string | null {
  const value = memberOf(object, key);
  return typeof value === 'string' && value !== '' ? value : null;
}

function readPermission(value: JsonValue, where: string): ScopePermission {
  if (!isJsonObject(value)) {
    throw new ServiceCatalogError(`${where} lists a permission that is not an object.`);
  }
  return {
    name: requireText(value, 'name', `A permission of ${where}`),
    description: optionalText(value, 'description'),
    isImplicit: memberOf(value, 'is_implicit') === true,
  };
}

function readBundledService(name: string, value: JsonValue): ServiceEntry {
  if (!isJsonArray(value) || value.length === 0) {
    throw new ServiceCatalogError(`The bundled catalog's ${name} is not a list of scopes.`);
  }
  let serviceDisplayName: string | null = null;
  const scopes = value.map((entry): ServiceScope => {
    const where = `A scope of ${name} in the bundled catalog`;
    if (!isJsonObject(entry)) {
      throw new ServiceCatalogError(`${where} is not an object.`);
    }
    const permissions = memberOf(entry, 'permissions');
    const displayName = requireText(entry, 'display_name', where);
    serviceDisplayName ??= optionalText(entry, 'service_display_name') ?? displayName;
    return {
      serviceName: name,
      scope: requireText(entry, 'scope', where),
      displayName,
      description: optionalText(entry, 'description'),
      permissions: (isJsonArray(permissions) ? permissions : [])
        .map((permission) => readPermission(permission, where))
        .filter((permission) => permission.name !== WILDCARD_PERMISSION_NAME),
      scopeSchema: null,
    };
  });
  return { name, displayName: serviceDisplayName ?? name, kind: 'BUILT_IN', scopes };
}

let bundledServices: readonly ServiceEntry[] | null = null;

/** The services the bundled catalog file describes, in the order it lists them. */
export function loadBundledServices(): readonly ServiceEntry[] {
  if (bundledServices === null) {
    const catalog = readDataFile(BUNDLED_CATALOG_FILENAME);
    if (!isJsonObject(catalog)) {
      throw new ServiceCatalogError('The bundled catalog is not an object keyed by service name.');
    }
    bundledServices = Object.entries(catalog).map(([name, value]) => readBundledService(name, value));
  }
  return bundledServices;
}

function readPluginService(value: JsonValue): PluginService {
  const where = 'A plugin service of the doorway';
  if (!isJsonObject(value)) {
    throw new ServiceCatalogError(`${where} is not an object.`);
  }
  const apiDomains = memberOf(value, 'api_domains');
  if (!isJsonArray(apiDomains) || apiDomains.length === 0) {
    throw new ServiceCatalogError(`${where} names no API domain.`);
  }
  return {
    serviceName: requireText(value, 'service_name', where),
    displayName: requireText(value, 'display_name', where),
    apiDomains: apiDomains.map((domain) => {
      if (typeof domain !== 'string') {
        throw new ServiceCatalogError(`${where} names an API domain that is not text.`);
      }
      return domain;
    }),
  };
}

let pluginServices: readonly PluginService[] | null = null;

function loadPluginServices(): readonly PluginService[] {
  if (pluginServices === null) {
    const plugins = readDataFile(SERVICE_PLUGINS_FILENAME);
    if (!isJsonArray(plugins)) {
      throw new ServiceCatalogError('The list of plugin services is not a list.');
    }
    pluginServices = plugins.flatMap((plugin) => {
      const services = isJsonObject(plugin) ? memberOf(plugin, 'services') : undefined;
      if (!isJsonArray(services)) {
        throw new ServiceCatalogError('A plugin of the doorway lists no services.');
      }
      return services.map(readPluginService);
    });
  }
  return pluginServices;
}

/** Whether a service is one a pinned latchkey plugin adds, and neither built in nor registered by a machine. */
export function isKnownPluginService(serviceName: string): boolean {
  return loadPluginServices().some((service) => service.serviceName === serviceName);
}

function buildPluginServiceScopeSchema(apiDomains: readonly string[]): JsonObject {
  const onlyDomain = apiDomains[0];
  if (apiDomains.length === 1 && onlyDomain !== undefined) {
    return buildCustomServiceScopeSchema(onlyDomain, 'https');
  }
  return {
    properties: { domain: { enum: [...apiDomains] }, protocol: { const: 'https' } },
    required: ['domain', 'protocol'],
  };
}

function singleScopeService(
  name: string,
  displayName: string,
  kind: ServiceKind,
  description: string,
  scopeSchema: JsonObject
): ServiceEntry {
  // The scope is named after the service, and a grant under it holds the
  // permission that covers the whole scope: there is none to choose between.
  const scope: ServiceScope = {
    serviceName: name,
    scope: name,
    displayName,
    description,
    permissions: [],
    scopeSchema,
  };
  return { name, displayName, kind, scopes: [scope] };
}

/**
 * The services the pinned plugins add, sorted by name. `isServed` says
 * whether the machine's latchkey serves a service, which it does not for a
 * plugin that is not installed or was set aside. A name the bundled catalog
 * describes is left to it: latchkey loads no plugin whose service it ships.
 */
export function listPluginServiceEntries(
  shippedServiceNames: ReadonlySet<string>,
  isServed: (serviceName: string) => boolean
): readonly ServiceEntry[] {
  return loadPluginServices()
    .filter((service) => !shippedServiceNames.has(service.serviceName) && isServed(service.serviceName))
    .map((service) =>
      singleScopeService(
        service.serviceName,
        service.displayName,
        'PLUGIN',
        `Requests to ${service.apiDomains.map((domain) => `https://${domain}/`).join(', ')}.`,
        buildPluginServiceScopeSchema(service.apiDomains)
      )
    )
    .sort((left, right) => compareText(left.name, right.name));
}

export function customServiceEntry(service: CustomServiceDescription): ServiceEntry {
  return singleScopeService(
    service.name,
    customServiceLabel(service.domain, service.scheme),
    'REGISTERED',
    `Requests to ${baseApiUrlForDomain(service.domain, service.scheme)}.`,
    buildCustomServiceScopeSchema(service.domain, service.scheme)
  );
}

/** The permissions of a scope that can be chosen: the one that covers the whole scope, and each that is not implicit. */
export function grantablePermissionNames(scope: ServiceScope): readonly string[] {
  return [
    WILDCARD_PERMISSION_NAME,
    ...scope.permissions.filter((permission) => !permission.isImplicit).map((permission) => permission.name),
  ];
}

export function implicitPermissionNames(scope: ServiceScope): readonly string[] {
  return scope.permissions.filter((permission) => permission.isImplicit).map((permission) => permission.name);
}

/**
 * The permissions to write for a grant of `chosenPermissions`: the chosen
 * ones followed by the scope's implicit ones, so the handshake the chosen
 * ones depend on is granted with them. An empty choice stays empty, so
 * taking the last chosen permission away takes the handshake with it.
 */
export function withImplicitPermissions(scope: ServiceScope, chosenPermissions: readonly string[]): readonly string[] {
  if (chosenPermissions.length === 0) {
    return [];
  }
  return [...new Set([...chosenPermissions, ...implicitPermissionNames(scope)])];
}
