import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';

import { describeError } from '../errors.js';
import { DEVICE_RECORD_SUFFIX, ensureRuntimeDirectory, isSafeName, writeFileAtomically } from '../machine/files.js';
import { compareText, isJsonObject, memberOf, parseJson, type JsonValue } from '../policy/json.js';
import { requireKnownMembers, requireNonEmptyText, requireText } from './body.js';
import type { RuntimeDirectory } from './host.js';
import { OperationRefusal } from './refusal.js';
import type { Operation, OperationCall } from './route.js';
import type { OperationRuntime } from './runtime.js';
import { readSnapshot } from './snapshot.js';
import type { DevicesAnnounceAnswer, DevicesAnswer, DevicesAnnounceBody } from './types.js';

const HIGHEST_PORT = 65_535;

function readAnnouncement(call: OperationCall): DevicesAnnounceBody {
  requireKnownMembers(call.body, ['device_id', 'hostname', 'port', 'gateway_password', 'permissions_override']);
  const deviceId = requireNonEmptyText(call.body, 'device_id');
  // The id names the record's file.
  if (!isSafeName(deviceId)) {
    throw new OperationRefusal('BAD_REQUEST', "The body's device_id has characters a device id does not have.");
  }
  const port = memberOf(call.body, 'port');
  if (typeof port !== 'number' || !Number.isInteger(port) || port <= 0 || port > HIGHEST_PORT) {
    throw new OperationRefusal('BAD_REQUEST', "The body's port must be a port.");
  }
  return {
    device_id: deviceId,
    hostname: requireText(call.body, 'hostname'),
    port,
    gateway_password: requireNonEmptyText(call.body, 'gateway_password'),
    permissions_override: requireNonEmptyText(call.body, 'permissions_override'),
  };
}

/**
 * Record one of the user's desktops as connected to this machine, or
 * refresh its record. The record's modification time is what says when the
 * desktop was last heard from, so one that did not change is written over
 * all the same.
 */
async function announce(
  runtime: OperationRuntime,
  devicesDirectory: RuntimeDirectory,
  call: OperationCall
): Promise<DevicesAnnounceAnswer> {
  const record = readAnnouncement(call);
  ensureRuntimeDirectory(devicesDirectory.path, devicesDirectory.isRamBackedRequired);
  writeFileAtomically(
    join(devicesDirectory.path, `${record.device_id}${DEVICE_RECORD_SUFFIX}`),
    JSON.stringify(record)
  );
  try {
    return { snapshot: await readSnapshot(runtime, call.policy) };
  } catch (error) {
    // The desktop is recorded by now, and a store or a policy that is wrong never fails an announcement.
    if (!(error instanceof OperationRefusal && error.code === 'STORE_UNAVAILABLE')) {
      runtime.host.logger.error(`The snapshot an announcement answers could not be read: ${describeError(error)}`);
    }
    return { snapshot: null };
  }
}

function readRecord(directory: string, fileName: string): DevicesAnswer['devices'][number] | null {
  const path = join(directory, fileName);
  const deviceId = fileName.slice(0, -DEVICE_RECORD_SUFFIX.length);
  let record: JsonValue;
  try {
    record = parseJson(readFileSync(path, 'utf-8'));
  } catch (error) {
    if (error instanceof SyntaxError) {
      return null;
    }
    throw error;
  }
  const hostname = isJsonObject(record) ? memberOf(record, 'hostname') : undefined;
  // A file in a shape another version wrote, or that is no record at all, is no desktop.
  if (!isJsonObject(record) || memberOf(record, 'device_id') !== deviceId || typeof hostname !== 'string') {
    return null;
  }
  return { device_id: deviceId, hostname, last_seen_at: statSync(path).mtime.toISOString() };
}

/** Each desktop that announced itself to this machine, most recently heard from first, with none of its secrets. */
function listDevices(devicesDirectory: RuntimeDirectory): DevicesAnswer {
  if (!existsSync(devicesDirectory.path)) {
    return { devices: [] };
  }
  const devices = readdirSync(devicesDirectory.path)
    .filter((fileName) => fileName.endsWith(DEVICE_RECORD_SUFFIX))
    .map((fileName) => readRecord(devicesDirectory.path, fileName))
    .filter((device) => device !== null)
    // Every time is written the same way, so the later one is the later text.
    .sort(
      (left, right) =>
        compareText(right.last_seen_at, left.last_seen_at) || compareText(left.device_id, right.device_id)
    );
  return { devices };
}

/** The operations over the records of the connected desktops, for a role that keeps them. */
export function devicesOperations(runtime: OperationRuntime, devicesDirectory: RuntimeDirectory): readonly Operation[] {
  return [
    {
      name: 'devices.announce',
      method: 'POST',
      turn: 'WHOLE',
      handle: (call) => announce(runtime, devicesDirectory, call),
    },
    {
      name: 'devices',
      method: 'GET',
      turn: 'NONE',
      handle: () => Promise.resolve(listDevices(devicesDirectory)),
    },
  ];
}
