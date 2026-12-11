// What only the user's computer knows, which the functions of this directory
// join with a machine's snapshot.

import type { FolderSyncRow } from "./views";

/** This computer, as the pages need to know it. A fact the platform could not
 * give reads as the empty string or false, which is also what a computer
 * without that facility says. */
export interface ThisComputer {
  /** The id this computer is named by in a grant and on a route; "" when it has none. */
  deviceId: string;
  /** Written as `~` in a path a page shows; "" when it is not known. */
  homeDirectory: string;
  isCommandExecutionAllowed: boolean;
  isFolderSyncSupported: boolean;
  /** The services whose sign-in in the user's own browser asks which account
   * to use, so another account of one is signed in to there. */
  accountChoosingSignInServices: string[];
}

/** A platform with no computer of the user's behind it. */
export const NO_COMPUTER: ThisComputer = {
  deviceId: "",
  homeDirectory: "",
  isCommandExecutionAllowed: false,
  isFolderSyncSupported: false,
  accountChoosingSignInServices: [],
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function textOf(value: unknown): string {
  return typeof value === "string" ? value : "";
}

/** How each shared folder's sync stands, read out of what this computer
 * answered; none for an answer that lists none. */
export function folderSyncRowsOf(answer: unknown): FolderSyncRow[] {
  if (!isRecord(answer) || !Array.isArray(answer.rows)) return [];
  return answer.rows.filter(
    (row): row is FolderSyncRow => isRecord(row) && typeof row.path === "string",
  );
}

/** This computer, as it answered who it is; `NO_COMPUTER` for a read nobody
 * answered. */
export function thisComputerFrom(answer: unknown): ThisComputer {
  if (!isRecord(answer)) return NO_COMPUTER;
  return {
    deviceId: textOf(answer.device_id),
    homeDirectory: textOf(answer.home_dir),
    isCommandExecutionAllowed: answer.is_command_execution_enabled === true,
    isFolderSyncSupported: answer.is_folder_sync_supported === true,
    accountChoosingSignInServices: Array.isArray(answer.account_choosing_sign_in_services)
      ? answer.account_choosing_sign_in_services.filter((name): name is string => typeof name === "string")
      : [],
  };
}
