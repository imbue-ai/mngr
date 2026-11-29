import type { RequestResult } from "../result";

/** What a name's availability depends on: the name, and where the workspace would be created. */
export interface HostNameAvailabilityQuery {
  name: string;
  launch_mode: string;
  account_id: string;
  cloud_account: string;
}

/** The names workspaces are created under. */
export interface ComputerHostNames {
  /** Whether a new workspace may take the name. */
  availability(query: HostNameAvailabilityQuery): Promise<RequestResult>;
}
