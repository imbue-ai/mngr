import type { MachineConfiguration } from '../configuration.js';
import type { Logger } from '../logging.js';
import type { AgentListenerStatus } from '../status.js';

/** What a document's handler asks of the machine's gateway. */
export interface MachineGatewayControl {
  /**
   * Read the machine's key, password and address again and serve agents from
   * them. A gateway that is serving from the same three is left alone unless
   * the rebuild is forced.
   *
   * A gateway that is rebuilt first gives the agents' requests it is serving
   * time to end. One of those may be waiting for a turn, so a handler calls
   * this once its own turn is over.
   */
  refresh(options: { readonly isRebuildForced: boolean }): Promise<AgentListenerStatus>;
}

export interface DocumentContext {
  readonly configuration: MachineConfiguration;
  readonly logger: Logger;
  readonly gateway: MachineGatewayControl;
  /** The names of the owner operations this doorway serves, which a desktop that reads the machine is told. */
  readonly operationNames: readonly string[];
}
