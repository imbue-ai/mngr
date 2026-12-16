// The account client on the desktop: sign-in, keys and workspace records
// are held by the local backend, because `mngr` needs the keys on disk.

import type { AccountClient } from "../../account/client";
import type { ConnectorClient } from "../../connector/client";
import type { DesktopTransport } from "../transport";
import { createDesktopAccess } from "./access";
import { createDesktopAiKeys } from "./aiKeys";
import { createDesktopDestroyedWorkspaces } from "./destroyedWorkspaces";
import { createDesktopHeldSettings } from "./heldSettings";
import { createDesktopMasterPassword } from "./masterPassword";
import { createDesktopPlan } from "./plan";
import { createDesktopProfile } from "./profile";
import { createDesktopSessions } from "./sessions";
import { createDesktopSettingsDocument } from "./settingsDocument";
import { createDesktopWebLogin } from "./webLogin";
import { createDesktopWorkspaceRecords } from "./workspaceRecords";

/** `connector` answers an account's connector client, which its plan is read
 * and its profile changed through; null for an account with no session with
 * the connector. */
export function createDesktopAccountClient(
  transport: DesktopTransport,
  connector: (accountId: string) => ConnectorClient | null,
): AccountClient {
  return {
    access: createDesktopAccess(),
    aiKeys: createDesktopAiKeys(transport),
    destroyedWorkspaces: createDesktopDestroyedWorkspaces(transport),
    heldSettings: createDesktopHeldSettings(transport),
    masterPassword: createDesktopMasterPassword(transport),
    plan: createDesktopPlan(transport, connector),
    profile: createDesktopProfile(transport, connector),
    // The choice is the install's, which the app's own settings hold.
    reportingChoice: null,
    sessions: createDesktopSessions(transport),
    settingsDocument: createDesktopSettingsDocument(transport),
    webLogin: createDesktopWebLogin(transport),
    workspaceRecords: createDesktopWorkspaceRecords(transport),
  };
}
