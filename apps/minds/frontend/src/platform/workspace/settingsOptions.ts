// What the pages of a workspace of the user's own show and offer in Settings:
// its General, Sharing, Backup, Updates and Suggestions pages, and the
// titlebar's Share, are drawn from this one read.
//
// Every platform answers the facts the workspace's record, the connector and
// the workspace itself hold. What only the user's computer knows is marked
// optional: a platform with no computer leaves it out, and a view offers what
// it is for behind the capability `hasComputer`.

import type { ClientResult } from "../result";
import type {
  SharingOwnerAbsence,
  SharingOwnerFailure,
} from "./sharingOperations";

/** An account as a workspace's settings name it. */
export interface WorkspaceSettingsAccount {
  user_id: string;
  email: string;
  display_name: string | null;
}

export interface WorkspaceSettingsOptions {
  agent_id: string;
  /** The machine the workspace runs on, which its share is known to the
   * connector by. */
  host_id: string;
  name: string;
  /** The name its owner gave the workspace, which an invitation names it by;
   * null or absent when it has none. */
  workspace_name?: string | null;
  color: string;
  /** The colours a workspace may be given, by name. */
  palette: Record<string, string>;
  has_account: boolean;
  /** The address of the account the workspace is under; "" when under none. */
  account_email: string;
  account_display_name: string | null;
  account_profile_picture_url: string | null;
  /** The account the workspace is under, when it is signed in on this
   * client; null otherwise. */
  current_account: WorkspaceSettingsAccount | null;
  /** With no account to ask Imbue Cloud as, why that leaves the workspace's
   * sharing unknown; null or absent when it leaves it plainly unshared. */
  sharing_owner_absence?: SharingOwnerAbsence | null;
  /** With no account to share the workspace as, why there is none; null or
   * absent when there is one, or the platform does not say. */
  sharing_owner_failure?: SharingOwnerFailure | null;
  /** The apps the workspace can share, by name, as the client knows them
   * before the workspace's own sharing read names them. */
  app_services: string[];
  system_services?: string[];
  service_labels: Record<string, string>;
  service_icons?: Record<string, string>;
  service_display_names?: Record<string, string>;
  /** The name the workspace's shell is shared by. */
  whole_service: string;
  /** The mail providers a domain grant may never name, so the panel can refuse
   * one before the row. */
  public_email_domains: string[];
  /** The one domain the window's account may grant as a whole (its own
   * address's); "" when it may grant none: no account, or one at a public
   * email provider. */
  grantable_email_domain: string;
  /** Where the workspace runs, as the words that follow "runs on", for a
   * workspace this client reaches and whose machine is not its to act on: a
   * computer, or a cloud account of the user's own. The desktop app alone
   * restarts, resizes and removes it. Null or absent for a workspace whose
   * machine this client acts on. */
  run_on_other_device?: string | null;

  // What only the user's computer knows.

  /** Whether the provider the workspace's machine is on answered an error
   * when this computer last asked it. */
  is_stale?: boolean;
  /** Whether that error is an expired Imbue Cloud sign-in; false when not stale. */
  is_provider_signed_out?: boolean;
  /** Whether the machine's provider belongs to an account, and so cannot be
   * linked to another. */
  is_account_owned_provider?: boolean;
  /** The account an account-owned machine belongs to; "" when not
   * account-owned or not known. */
  leased_owner_email?: string;
  /** The accounts signed in on this computer, which the workspace can be
   * linked to. */
  accounts?: WorkspaceSettingsAccount[];
  /** "" when this computer's discovery reports no SSH endpoint for the machine. */
  ssh_command?: string;
}

export interface WorkspaceSettings {
  /** What the settings pages of a workspace of the user's own show and offer. */
  options(workspaceId: string): Promise<ClientResult<WorkspaceSettingsOptions>>;
}
