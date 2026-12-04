import { mkdirSync, symlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { generateKey } from 'latchkey';
import { describe, expect, it } from 'vitest';

import { buildGateway, listPlugins, runLatchkeyCommand } from '../src/gateway.js';
import { createRecordingLogger, makeTemporaryDirectory } from './support.js';

function variablesOf(directory: string): Record<string, string> {
  return { LATCHKEY_DIRECTORY: directory, LATCHKEY_ENCRYPTION_KEY: generateKey(), LATCHKEY_DISABLE_COUNTING: '1' };
}

describe('building a gateway', () => {
  it('answers a failure of the filesystem as a gateway that could not be built', async () => {
    const directory = join(makeTemporaryDirectory(), '.latchkey');
    mkdirSync(directory, { mode: 0o700 });
    // Where latchkey keeps its plugins, as a file: it cannot be listed.
    writeFileSync(join(directory, 'plugins'), 'not a directory');

    const result = await buildGateway(
      { directory, variables: variablesOf(directory), maxBodySizeBytes: 1024, extensions: [], checkRefused: null },
      createRecordingLogger()
    );

    expect(result).toMatchObject({ isBuilt: false, reason: 'UNEXPECTED_ERROR' });
  });
});

describe('running a latchkey command', () => {
  it('sets a plugin that cannot be loaded aside, and runs the command without it', async () => {
    const directory = join(makeTemporaryDirectory(), '.latchkey');
    const pluginDirectory = join(directory, 'plugins', 'broken-plugin-40276');
    mkdirSync(pluginDirectory, { recursive: true, mode: 0o700 });
    writeFileSync(join(pluginDirectory, 'package.json'), '{ this is not json');
    const logger = createRecordingLogger();

    const result = await runLatchkeyCommand(
      ['auth', 'list', '--offline'],
      { directory, variables: variablesOf(directory) },
      logger
    );

    expect(JSON.parse(result.stdout)).toEqual({});
    expect(listPlugins(directory)).toEqual([{ name: 'broken-plugin-40276', state: 'SET_ASIDE' }]);
    expect(logger.lines.some((line) => line.startsWith('WARNING Set the latchkey plugin broken-plugin-40276 aside'))).toBe(
      true
    );
  });

  it('rejects with what latchkey said of a command that failed', async () => {
    const directory = join(makeTemporaryDirectory(), '.latchkey');
    mkdirSync(directory, { mode: 0o700 });

    await expect(
      runLatchkeyCommand(
        ['auth', 'clear', '-y', 'no-such-service-61120', '--account', 'work'],
        { directory, variables: variablesOf(directory) },
        createRecordingLogger()
      )
    ).rejects.toThrow(/^latchkey auth clear failed \(exit code 1\): .*no-such-service-61120/);
  });
});

describe('listing the plugins of a directory', () => {
  it('names each plugin once: loaded when its directory is there, whatever was set aside before', () => {
    const directory = makeTemporaryDirectory();
    for (const name of ['garmin', '.garmin.set-aside', '.spotify.set-aside', 'node_modules', '.cache']) {
      mkdirSync(join(directory, 'plugins', name), { recursive: true });
    }
    writeFileSync(join(directory, 'plugins', 'package.json'), '{}');

    expect(listPlugins(directory)).toEqual([
      { name: 'garmin', state: 'LOADED' },
      { name: 'spotify', state: 'SET_ASIDE' },
    ]);
  });

  it('names a link as loaded only when it leads to a directory, which is all latchkey loads', () => {
    const directory = makeTemporaryDirectory();
    const pluginsDirectory = join(directory, 'plugins');
    const elsewhere = join(directory, 'elsewhere');
    mkdirSync(pluginsDirectory, { recursive: true });
    mkdirSync(join(elsewhere, 'strava'), { recursive: true });
    writeFileSync(join(elsewhere, 'notes'), '');
    symlinkSync(join(elsewhere, 'strava'), join(pluginsDirectory, 'strava'));
    symlinkSync(join(elsewhere, 'notes'), join(pluginsDirectory, 'notes'));
    symlinkSync(join(elsewhere, 'gone'), join(pluginsDirectory, 'gone'));

    expect(listPlugins(directory)).toEqual([{ name: 'strava', state: 'LOADED' }]);
  });
});
