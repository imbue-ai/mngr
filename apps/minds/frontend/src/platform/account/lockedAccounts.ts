import type { RequestResult } from "../result";

/** The accounts whose keys are held locked on this device. */
export interface AccountLockedAccounts {
  /** Unlock every locked account the master password opens. */
  unlock(password: string): Promise<RequestResult>;
}
