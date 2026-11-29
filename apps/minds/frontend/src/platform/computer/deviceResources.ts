import type { RequestResult } from "../result";

/** This computer's disk, memory and CPU, and the levels it warns at. */
export interface ComputerDeviceResources {
  /** The readings, the warning levels and the warnings raised, as they stand. */
  get(): Promise<RequestResult>;
  /** Save new warning levels, and answer the view as it stands afterwards. */
  saveSettings(
    settings: Readonly<Record<string, unknown>>,
  ): Promise<RequestResult>;
}
