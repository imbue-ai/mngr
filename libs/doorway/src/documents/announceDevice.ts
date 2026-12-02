import { join } from 'node:path';

import { DocumentError } from '../errors.js';
import { DEVICE_RECORD_SUFFIX, ensureRuntimeDirectory, isSafeName, writeFileAtomically } from '../machine/files.js';
import type { DocumentContext } from './context.js';
import { requireEntry, requireKnownEntries, requireTextEntry, type Document } from './document.js';

const KNOWN_ENTRIES: ReadonlySet<string> = new Set(['device_id', 'device_record_json']);

/**
 * Record one of the user's desktops as connected to this machine, or refresh
 * its record. The record's modification time is what says the desktop is
 * still connected, so an unchanged record is written over all the same.
 */
export function announceDevice(document: Document, context: DocumentContext): readonly string[] {
  requireKnownEntries(document, KNOWN_ENTRIES, 'announce-device');
  const deviceId = requireTextEntry(document, 'device_id');
  if (!isSafeName(deviceId)) {
    throw new DocumentError(`refusing a device id with unexpected characters: ${deviceId}`);
  }
  const record = requireEntry(document, 'device_record_json');
  const devicesDirectory = context.configuration.devicesDirectory;
  ensureRuntimeDirectory(devicesDirectory, context.configuration.isRamBackedRuntimeDirectoryRequired);
  writeFileAtomically(join(devicesDirectory, `${deviceId}${DEVICE_RECORD_SUFFIX}`), record);
  return [];
}
