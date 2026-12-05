// The frames the web's feed builds from what the connector answers about
// the signed-in account: the accounts, the providers, and the facts the
// update rows are composed from.

import type {
  UiAccountsMessage,
  UiProvidersMessage,
  UiWorkspaceUpdateFactsMessage,
} from "../../feed/messages";
import type { ResolvedAccountSettings } from "../account/settingsDocument";
import type { SessionAccount } from "../account/session";

const IMBUE_CLOUD_BACKEND = "imbue_cloud";

/** The accounts frame: the one account the browser session is for, or none. */
export function accountsFrame(
  account: SessionAccount | null,
  workspaceCount: number,
): UiAccountsMessage {
  return {
    type: "accounts",
    account_id: account?.user_id ?? "",
    has_accounts: account !== null,
    accounts:
      account === null
        ? []
        : [
            {
              user_id: account.user_id,
              email: account.email,
              display_name: account.display_name ?? "",
              profile_picture_url: account.profile_picture_url ?? "",
              workspace_count: workspaceCount,
            },
          ],
    signed_out_accounts: [],
  };
}

/** The providers frame: Imbue Cloud, under the signed-in account, is the one
 * provider a workspace is created on from the web. */
export function providersFrame(
  account: SessionAccount | null,
  isUnlocked: boolean,
  readAt: string,
): UiProvidersMessage {
  return {
    type: "providers",
    accounts:
      account === null
        ? []
        : [
            {
              user_id: account.user_id,
              email: account.email,
              state: isUnlocked ? "SIGNED_IN" : "LOCKED",
              // A connection is a cloud account of the user's own, which
              // only a platform with local providers adds.
              is_connection_owner_eligible: false,
              imbue_cloud: {
                name: `${IMBUE_CLOUD_BACKEND}_${account.user_id}`,
                backend: IMBUE_CLOUD_BACKEND,
                status: "OK",
              },
              connections: [],
            },
          ],
    device_providers: [],
    last_event_at: readAt,
    last_full_snapshot_at: readAt,
  };
}

function hourLabel(hour: number): string {
  const suffix = hour < 12 ? "AM" : "PM";
  return `${hour % 12 || 12}:00 ${suffix}`;
}

/** An hour window the way a person reads a clock, as the desktop's backend
 * words it (`format_update_window`). */
export function updateWindowLabel(startHour: number, endHour: number): string {
  return `${hourLabel(startHour)}-${hourLabel(endHour)}`;
}

/** The update facts frame: every workspace named is one whose update state
 * the front end reads through the workspace's own routes. `fingerprint`
 * moves when what a workspace should hold of the account's settings moves. */
export function updateFactsFrame(
  workspaceIds: readonly string[],
  settings: ResolvedAccountSettings,
  fingerprint: string,
): UiWorkspaceUpdateFactsMessage {
  return {
    type: "workspace_update_facts",
    facts: Object.fromEntries(
      workspaceIds.map((workspaceId) => [
        workspaceId,
        {
          row_state: null,
          held_settings_fingerprint: fingerprint,
          // The marker is this computer's: the web runs no forward and records nothing of a machine.
          is_machine_recreation_required: false,
        },
      ]),
    ),
    update_window: updateWindowLabel(
      settings.update_window_start_hour,
      settings.update_window_end_hour,
    ),
    update_window_start_hour: settings.update_window_start_hour,
    update_window_end_hour: settings.update_window_end_hour,
    is_auto_update_enabled: settings.auto_update_workspaces,
  };
}
