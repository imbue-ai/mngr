'use strict';

// Which of Imbue's apt repositories the machines of an env take the doorway
// from, read from the env's client.toml as the backend reads it
// (`doorway_repository` of `ClientEnvConfig`, imbue/minds/config/data_types.py):
// a file that leaves the key out follows the release repository. What builds
// the doorway before a start from source reads it here, before any backend
// runs, to decide whether a development package is built beside the installer.
//
// Free of any `electron` import so it is unit-testable under plain node (see
// ../test/unit/doorway-repository.test.js).

const fs = require('fs');
const path = require('path');
const { parse: parseToml } = require('smol-toml');

const CLIENT_CONFIG_PATH_ENV_VAR = 'MINDS_CLIENT_CONFIG_PATH';
const DOORWAY_REPOSITORY_KEY = 'doorway_repository';
const RELEASE_REPOSITORY = 'RELEASE';
const DEV_REPOSITORY = 'DEV';

/** The client.toml of the production tier, which a start that names no other env's is against. */
function productionClientConfigPath(appDir) {
  return path.join(appDir, 'imbue', 'minds', 'config', 'envs', 'production', 'client.toml');
}

/**
 * The client.toml the backend of this start will read: the one the
 * environment names, else production's. A relative path is read from the
 * root of the checkout, which is where the shell starts the backend of a
 * build from source (backend.js), whatever directory this is run from.
 */
function clientConfigPathFor(env, appDir) {
  const named = env[CLIENT_CONFIG_PATH_ENV_VAR];
  return named ? path.resolve(appDir, '..', '..', named) : productionClientConfigPath(appDir);
}

/**
 * The repository `clientConfigText` names, as `RELEASE` or `DEV`.
 *
 * Throws for a file that is not TOML, and for a value that is neither as
 * written, which the backend takes in that spelling alone: a config the
 * backend would refuse is not one to guess a repository from.
 */
function doorwayRepositoryOf(clientConfigText) {
  const named = parseToml(clientConfigText)[DOORWAY_REPOSITORY_KEY];
  if (named === undefined) {
    return RELEASE_REPOSITORY;
  }
  if (named !== RELEASE_REPOSITORY && named !== DEV_REPOSITORY) {
    throw new Error(
      `${DOORWAY_REPOSITORY_KEY} is ${JSON.stringify(named)}, which is neither ${RELEASE_REPOSITORY} nor ${DEV_REPOSITORY}`
    );
  }
  return named;
}

/** The repository the env of this start follows. Throws when its client.toml cannot be read or names none it knows. */
function readDoorwayRepository(env, appDir) {
  return doorwayRepositoryOf(fs.readFileSync(clientConfigPathFor(env, appDir), 'utf-8'));
}

module.exports = {
  CLIENT_CONFIG_PATH_ENV_VAR,
  DEV_REPOSITORY,
  RELEASE_REPOSITORY,
  clientConfigPathFor,
  doorwayRepositoryOf,
  readDoorwayRepository,
};
