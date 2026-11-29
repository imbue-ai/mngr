import type { RequestStore } from '../requests/store.js';
import type { SerialQueue } from '../serialQueue.js';
import type { CatalogKeeper } from './catalog.js';
import type { MachineStore, OperationHost } from './host.js';

/** What every operation of one doorway shares. */
export interface OperationRuntime {
  readonly host: OperationHost;
  readonly store: MachineStore;
  readonly catalog: CatalogKeeper;
  /** The permission requests the doorway keeps, which its agent side files and its owner side answers. */
  readonly requests: RequestStore;
  /** The turns of everything that changes what the machine holds. */
  readonly writes: SerialQueue;
}
