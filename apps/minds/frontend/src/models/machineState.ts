// What a page reads of a workspace's machine, and of the user's computer
// beside it, before it draws: the machine's snapshot, the catalog the
// snapshot names, and this computer's own facts.
//
// A catalog changes only when a machine's software does, and when a service
// is registered or removed, and every snapshot names the version it goes
// with. So a catalog is asked for only when none of that version is held, and
// one that was read is kept for as long as the window lives.

import { thisComputerFrom, folderSyncRowsOf, NO_COMPUTER } from "../machine/thisComputer";
import type { ThisComputer } from "../machine/thisComputer";
import type { FolderSyncRow } from "../machine/views";
import { askComputer, computerFor } from "../platform/adapter";
import type { PlatformAdapter } from "../platform/adapter";
import type { MachineClient } from "../platform/machine/client";
import type {
  DeviceGrantsAnswer,
  MachineCatalog,
  MachineSnapshot,
} from "../platform/machine/operations";
import type { ClientResult } from "../platform/result";

/** The catalogs read through each machine client, by their version. Kept by
 * client, so two adapters (two tests) never answer for each other. */
const catalogsByClient = new WeakMap<MachineClient, Map<string, Promise<ClientResult<MachineCatalog>>>>();

/** The catalog of `version` for a workspace's machine: the one held, or a read of it. */
export function readCatalog(
  machine: MachineClient,
  workspaceId: string,
  version: string,
): Promise<ClientResult<MachineCatalog>> {
  let held = catalogsByClient.get(machine);
  if (held === undefined) {
    held = new Map();
    catalogsByClient.set(machine, held);
  }
  const catalogs = held;
  const kept = catalogs.get(version);
  if (kept !== undefined) return kept;
  const reading = machine.state.catalog(workspaceId);
  catalogs.set(version, reading);
  void reading.then((result) => {
    // A catalog that could not be read is asked for again by the next page
    // that needs it, and so is one the machine has since replaced.
    if ((!result.ok || result.body.version !== version) && catalogs.get(version) === reading)
      catalogs.delete(version);
    if (result.ok && result.body.version !== version) catalogs.set(result.body.version, reading);
  });
  return reading;
}

/** A machine's state as a page draws from it. */
export interface MachineState {
  snapshot: MachineSnapshot;
  catalog: MachineCatalog;
}

/** The catalog that goes with a snapshot, joined to it. */
export async function withCatalog(
  machine: MachineClient,
  workspaceId: string,
  snapshot: MachineSnapshot,
): Promise<ClientResult<MachineState>> {
  const catalog = await readCatalog(machine, workspaceId, snapshot.catalog_version);
  if (!catalog.ok) return catalog;
  return { ok: true, status: catalog.status, body: { snapshot, catalog: catalog.body } };
}

/** The reads of each machine's snapshot that have not been answered yet, by
 * client and by workspace. */
const snapshotReadsByClient = new WeakMap<MachineClient, Map<string, Promise<ClientResult<MachineSnapshot>>>>();

/** A read of a machine's snapshot. Two pages that open on one machine at the
 * same moment (a pending request's dialog and the Permissions tab) share one
 * read. A read that follows a change (`isAfterChange`) never joins one begun
 * before it, which may answer the machine as it stood. */
function readSnapshot(
  machine: MachineClient,
  workspaceId: string,
  isAfterChange: boolean,
): Promise<ClientResult<MachineSnapshot>> {
  let reads = snapshotReadsByClient.get(machine);
  if (reads === undefined) {
    reads = new Map();
    snapshotReadsByClient.set(machine, reads);
  }
  const unanswered = reads;
  const underWay = isAfterChange ? undefined : unanswered.get(workspaceId);
  if (underWay !== undefined) return underWay;
  const reading = machine.state.snapshot(workspaceId);
  unanswered.set(workspaceId, reading);
  const forget = (): void => {
    if (unanswered.get(workspaceId) === reading) unanswered.delete(workspaceId);
  };
  void reading.then(forget, forget);
  return reading;
}

async function readState(
  machine: MachineClient,
  workspaceId: string,
  isAfterChange: boolean,
): Promise<ClientResult<MachineState>> {
  const snapshot = await readSnapshot(machine, workspaceId, isAfterChange);
  if (!snapshot.ok) return snapshot;
  return withCatalog(machine, workspaceId, snapshot.body);
}

/** Read a machine's snapshot, and its catalog when none of the snapshot's
 * version is held, for a page that opens on the machine. A read of the
 * snapshot that is already under way is shared. */
export function readMachineState(machine: MachineClient, workspaceId: string): Promise<ClientResult<MachineState>> {
  return readState(machine, workspaceId, false);
}

/** The same, for a page that knows the machine changed: its own read, begun now. */
export function readMachineStateAfresh(
  machine: MachineClient,
  workspaceId: string,
): Promise<ClientResult<MachineState>> {
  return readState(machine, workspaceId, true);
}

/** The grants this computer keeps for a workspace. A platform with no
 * computer keeps none, which reads as a machine whose policy holds them. */
export async function readComputerGrants(
  platform: PlatformAdapter,
  workspaceId: string,
): Promise<ClientResult<DeviceGrantsAnswer>> {
  const computer = computerFor(platform, "hasComputer");
  if (computer === null) return { ok: true, status: 200, body: { own_permissions: null } };
  return computer.deviceGrants.get(workspaceId);
}

/** Ask the user's computer who it is and what it can do for a workspace. A
 * platform with no computer, and a read that was not answered, read as a
 * computer that has none of it. */
export async function readThisComputer(platform: PlatformAdapter): Promise<ThisComputer> {
  const answer = await askComputer(platform, "hasComputer", (computer) => computer.thisComputer.get());
  return answer.ok ? thisComputerFrom(answer.body) : NO_COMPUTER;
}

/** How each of a workspace's shared folders' syncs stands, as this computer
 * reports it; null for a read that was not answered. `sharedPaths` are the
 * paths the page shows as shared, each of which is answered a row. */
export async function readFolderSyncs(
  platform: PlatformAdapter,
  workspaceId: string,
  sharedPaths: readonly string[],
): Promise<FolderSyncRow[] | null> {
  const answer = await askComputer(platform, "hasComputer", (computer) =>
    computer.folderSyncs.get(workspaceId, sharedPaths),
  );
  return answer.ok ? folderSyncRowsOf(answer.body) : null;
}
