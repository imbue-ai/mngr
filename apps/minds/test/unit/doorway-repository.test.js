// Unit tests for which doorway repository the env of a start from source follows.
//
// Run with: pnpm --dir apps/minds test:unit   (or: node --test test/unit/)

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  CLIENT_CONFIG_PATH_ENV_VAR,
  DEV_REPOSITORY,
  RELEASE_REPOSITORY,
  clientConfigPathFor,
  doorwayRepositoryOf,
  readDoorwayRepository,
} = require('../../electron/doorway-repository');

const APP_DIR = path.resolve(__dirname, '..', '..');

test('a client.toml that names no repository follows the release repository, as the backend reads it', () => {
  assert.equal(doorwayRepositoryOf('connector_url = "https://connector.example.com"\n'), RELEASE_REPOSITORY);
});

test('a client.toml names the repository as the backend spells it', () => {
  assert.equal(doorwayRepositoryOf('doorway_repository = "DEV"\n'), DEV_REPOSITORY);
  assert.equal(doorwayRepositoryOf('doorway_repository = "RELEASE"\n'), RELEASE_REPOSITORY);
});

test('a client.toml the backend would refuse names no repository to build for', () => {
  for (const refused of ['"nightly"', '"dev"', '"Release"', '1']) {
    assert.throws(() => doorwayRepositoryOf(`doorway_repository = ${refused}\n`), /neither RELEASE nor DEV/, refused);
  }
  assert.throws(() => doorwayRepositoryOf('doorway_repository = \n'));
});

test('the committed production and staging configs follow the release repository', () => {
  for (const tier of ['production', 'staging']) {
    const configPath = path.join(APP_DIR, 'imbue', 'minds', 'config', 'envs', tier, 'client.toml');
    assert.equal(doorwayRepositoryOf(fs.readFileSync(configPath, 'utf-8')), RELEASE_REPOSITORY, tier);
  }
});

test('a start that names no config is against production, and one that names a config reads that one', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'minds-doorway-repository-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const devConfigPath = path.join(dir, 'client.toml');
  fs.writeFileSync(devConfigPath, 'connector_url = "https://dev.example.com"\ndoorway_repository = "DEV"\n');

  assert.equal(
    clientConfigPathFor({}, APP_DIR),
    path.join(APP_DIR, 'imbue', 'minds', 'config', 'envs', 'production', 'client.toml')
  );
  assert.equal(readDoorwayRepository({}, APP_DIR), RELEASE_REPOSITORY);
  assert.equal(readDoorwayRepository({ [CLIENT_CONFIG_PATH_ENV_VAR]: devConfigPath }, APP_DIR), DEV_REPOSITORY);
  assert.throws(() => readDoorwayRepository({ [CLIENT_CONFIG_PATH_ENV_VAR]: path.join(dir, 'absent.toml') }, APP_DIR));
});

test('a config named by a relative path is read from the root of the checkout, as the backend reads it', () => {
  const stagingConfigPath = path.join(APP_DIR, 'imbue', 'minds', 'config', 'envs', 'staging', 'client.toml');
  const monorepoRoot = path.resolve(APP_DIR, '..', '..');
  const env = { [CLIENT_CONFIG_PATH_ENV_VAR]: path.relative(monorepoRoot, stagingConfigPath) };

  assert.equal(clientConfigPathFor(env, APP_DIR), stagingConfigPath);
  assert.equal(readDoorwayRepository(env, APP_DIR), RELEASE_REPOSITORY);
  assert.equal(clientConfigPathFor({ [CLIENT_CONFIG_PATH_ENV_VAR]: stagingConfigPath }, APP_DIR), stagingConfigPath);
});
