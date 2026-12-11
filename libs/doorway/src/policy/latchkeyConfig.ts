import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

import { DoorwayError } from '../errors.js';
import { CONFIG_FILENAME, writeFileAtomically } from '../machine/files.js';
import { isJsonArray, isJsonObject, memberOf, parseJson, type JsonObject, type JsonValue } from './json.js';
import { readDataFile, ServiceCatalogError } from './servicesCatalog.js';

/**
 * Latchkey's own `config.json`, as far as a machine's services live in it.
 * Its `registeredServices` block is the one place a registered service
 * exists, and is shared with whatever else registered a service there, so
 * every write here reads the file, changes one entry and writes the rest
 * back as it was.
 */

/**
 * Built-in services latchkey is told to treat as if they did not exist.
 * Its own `notion` is hidden because agents confuse it with `notion-mcp`,
 * and `google-chat` until it is offered.
 */
const HIDDEN_BUILTIN_SERVICES = ['notion', 'google-chat'] as const;
const ADDITIONAL_SERVICES_FILENAME = 'additional_services.json';

/** A machine's `config.json` cannot be read as the object it should be. */
export class LatchkeyConfigError extends DoorwayError {}

function configPathOf(latchkeyDirectory: string): string {
  return join(latchkeyDirectory, CONFIG_FILENAME);
}

function readConfigText(latchkeyDirectory: string): string | null {
  const path = configPathOf(latchkeyDirectory);
  return existsSync(path) ? readFileSync(path, 'utf-8') : null;
}

function parseConfigObject(configText: string | null): JsonObject {
  if (configText === null || configText === '') {
    return {};
  }
  let parsed: JsonValue;
  try {
    parsed = parseJson(configText);
  } catch (error) {
    if (error instanceof SyntaxError) {
      throw new LatchkeyConfigError("The machine's config.json is not JSON.");
    }
    throw error;
  }
  if (!isJsonObject(parsed)) {
    throw new LatchkeyConfigError("The machine's config.json is not a JSON object.");
  }
  return parsed;
}

function registeredServicesOf(config: JsonObject): JsonObject {
  const registered = memberOf(config, 'registeredServices');
  return isJsonObject(registered) ? registered : {};
}

/**
 * The `registeredServices` block of a directory's `config.json`, and none
 * when the file is missing or cannot be read as a config. Latchkey rewrites
 * this file itself, so a file that is wrong for a moment reads as a machine
 * with no registered service and not as a failure of everything read here.
 */
export function readRegisteredServices(latchkeyDirectory: string): JsonObject {
  try {
    return registeredServicesOf(parseConfigObject(readConfigText(latchkeyDirectory)));
  } catch (error) {
    if (error instanceof LatchkeyConfigError) {
      return {};
    }
    throw error;
  }
}

let additionalServiceRegistrations: JsonObject | null = null;

/**
 * The services this repository adds to latchkey's own, as the
 * `registeredServices` entries latchkey reads them from. A gateway that
 * holds a service's credentials and not its registration cannot use them,
 * so every config written here carries these.
 */
function loadAdditionalServiceRegistrations(): JsonObject {
  if (additionalServiceRegistrations === null) {
    const services = readDataFile(ADDITIONAL_SERVICES_FILENAME);
    if (!isJsonObject(services)) {
      throw new ServiceCatalogError('The list of additional services is not an object keyed by service name.');
    }
    additionalServiceRegistrations = Object.fromEntries(
      Object.entries(services).map(([name, service]) => {
        const registration = isJsonObject(service) ? memberOf(service, 'registration') : undefined;
        if (!isJsonObject(registration)) {
          throw new ServiceCatalogError(`The additional service ${name} has no registration.`);
        }
        return [name, registration];
      })
    );
  }
  return additionalServiceRegistrations;
}

/**
 * A config with what this package owns in it brought up to date: the
 * built-in services it hides, and the registrations of its additional
 * services. Everything else the config holds is kept.
 */
function withPackageSettings(config: JsonObject): JsonObject {
  const settings = memberOf(config, 'settings');
  const settingsObject = isJsonObject(settings) ? settings : {};
  const hidden = memberOf(settingsObject, 'hideBuiltinServices');
  const hiddenServices = isJsonArray(hidden) ? [...hidden] : [];
  for (const service of HIDDEN_BUILTIN_SERVICES) {
    if (!hiddenServices.includes(service)) {
      hiddenServices.push(service);
    }
  }
  return {
    ...config,
    settings: { ...settingsObject, hideBuiltinServices: hiddenServices },
    registeredServices: { ...registeredServicesOf(config), ...loadAdditionalServiceRegistrations() },
  };
}

function writeConfig(latchkeyDirectory: string, config: JsonObject): void {
  writeFileAtomically(configPathOf(latchkeyDirectory), JSON.stringify(config, null, 2));
}

/**
 * Bring what this package owns in a directory's `config.json` up to date,
 * and write the file only when that changed it. A machine is sent no config,
 * so its doorway does this when it starts: without it latchkey would not
 * serve the additional services the catalog offers, nor hide what it is told
 * to hide. Throws `LatchkeyConfigError` for a config that is not an object.
 */
export function ensurePackageSettings(latchkeyDirectory: string): void {
  const config = parseConfigObject(readConfigText(latchkeyDirectory));
  const withSettings = withPackageSettings(config);
  if (JSON.stringify(withSettings) !== JSON.stringify(config)) {
    writeConfig(latchkeyDirectory, withSettings);
  }
}

/**
 * Register one service in a directory's `config.json`, over any
 * registration of the same name. Throws `LatchkeyConfigError` for a config
 * that is not an object: writing over it would lose whatever it was.
 */
export function writeServiceRegistration(
  latchkeyDirectory: string,
  serviceName: string,
  registration: JsonObject
): void {
  const config = withPackageSettings(parseConfigObject(readConfigText(latchkeyDirectory)));
  writeConfig(latchkeyDirectory, {
    ...config,
    registeredServices: { ...registeredServicesOf(config), [serviceName]: registration },
  });
}

/**
 * Take one service out of a directory's `config.json`. A service the file
 * does not name is already out of it, and the file is then left as it is.
 */
export function removeServiceRegistration(latchkeyDirectory: string, serviceName: string): void {
  const configText = readConfigText(latchkeyDirectory);
  if (configText === null) {
    return;
  }
  const parsed = parseConfigObject(configText);
  if (memberOf(registeredServicesOf(parsed), serviceName) === undefined) {
    return;
  }
  const config = withPackageSettings(parsed);
  writeConfig(latchkeyDirectory, {
    ...config,
    registeredServices: Object.fromEntries(
      Object.entries(registeredServicesOf(config)).filter(([name]) => name !== serviceName)
    ),
  });
}
