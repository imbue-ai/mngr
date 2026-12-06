// What a workspace's pages in Settings show and offer, on the web: the
// workspace's record, the account signed in to the browser, and constants
// the desktop's backend answers from its own code.
//
// Nothing here waits on the workspace. The apps it can share, their labels,
// their names and their icons come with the read of its sharing, which the
// share panel makes anyway and which a stopped workspace cannot answer; until
// then the panel lists the workspace itself.

import type { ClientResult } from "../../result";
import { WORKSPACE_SHELL_SERVICE_NAME } from "../../workspace/routes";
import type {
  WorkspaceSettings,
  WorkspaceSettingsOptions,
} from "../../workspace/settingsOptions";
import { grantableEmailDomain } from "../../workspace/shareGrantRules";
import type { WebSession } from "../account/session";
import { sessionFailureSentence } from "../account/session";
import {
  hostingPlaceOf,
  isImbueCloudRecord,
} from "../account/workspaceRecords";
import type { WebWorkspaceRecords } from "../account/workspaceRecords";
import {
  DEFAULT_WORKSPACE_COLOR,
  workspacePaletteByName,
} from "../lifecycle/createColor";
import { recordRefusal, refused } from "../lifecycle/failures";
import type { WorkspaceReach } from "./reach";
import { PUBLIC_EMAIL_DOMAINS } from "./sharing";

const ACTIVE_STATE = "active";
const HTTP_UNAUTHORIZED = 401;
const HTTP_NOT_FOUND = 404;

export interface WebWorkspaceSettingsDeps {
  readonly records: Pick<WebWorkspaceRecords, "list">;
  readonly session: Pick<WebSession, "current" | "read">;
  /** The share addresses learned so far, which name a shell's label. */
  readonly addresses: Pick<WorkspaceReach["addresses"], "get">;
}

export function createWebWorkspaceSettings(
  deps: WebWorkspaceSettingsDeps,
): WorkspaceSettings {
  const publicEmailDomains = new Set(PUBLIC_EMAIL_DOMAINS);

  async function options(
    workspaceId: string,
  ): Promise<ClientResult<WorkspaceSettingsOptions>> {
    let account = deps.session.current();
    if (account === null) {
      const read = await deps.session.read();
      if (read.kind === "UNREACHABLE")
        return refused(
          read.outcome.status,
          sessionFailureSentence(read.outcome),
        );
      if (read.kind === "SIGNED_OUT")
        return refused(HTTP_UNAUTHORIZED, "Not signed in");
      account = read.account;
    }
    const listed = await deps.records.list();
    if (!listed.ok) return recordRefusal(listed.failure);
    const record = listed.value.find(
      (each) => each.agent_id === workspaceId && each.state === ACTIVE_STATE,
    );
    if (record === undefined)
      return refused(HTTP_NOT_FOUND, "Unknown workspace");

    const shellLabel = deps.addresses.get(workspaceId)?.entryLabel ?? "";
    const named = { user_id: account.user_id, email: account.email };
    return {
      ok: true,
      status: 200,
      body: {
        agent_id: record.agent_id,
        host_id: record.host_id,
        name: record.display_name || record.agent_id,
        workspace_name: record.display_name || null,
        color: record.color || DEFAULT_WORKSPACE_COLOR,
        palette: workspacePaletteByName(),
        has_account: true,
        account_email: account.email,
        account_display_name: account.display_name,
        account_profile_picture_url: account.profile_picture_url,
        current_account: { ...named, display_name: account.display_name },
        // The account is the browser session's, so it is never absent.
        sharing_owner_absence: null,
        app_services: [],
        service_labels:
          shellLabel === ""
            ? {}
            : { [WORKSPACE_SHELL_SERVICE_NAME]: shellLabel },
        whole_service: WORKSPACE_SHELL_SERVICE_NAME,
        public_email_domains: [...PUBLIC_EMAIL_DOMAINS],
        grantable_email_domain: grantableEmailDomain(
          account.email,
          publicEmailDomains,
        ),
        // The web acts on the machines the connector holds for the account,
        // which are Imbue Cloud's.
        run_on_other_device: isImbueCloudRecord(record)
          ? null
          : hostingPlaceOf(record),
      },
    };
  }

  return { options };
}
