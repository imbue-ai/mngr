// Stand-ins for what the sharing operations talk to: a workspace that serves
// the sharing routes, and the share the connector keeps of it.

import type {
  SharingGrantList,
  SharingGrantsDocument,
} from "../../models/workspaceOptions";
import { forwardedResponse, workspaceStatusResponse } from "../../testing";
import type { ShareGrantsPushed } from "../connector/shareGrants";
import type { ShareStatus } from "../connector/shareStatus";
import type { SharingSubject } from "./sharingOperations";

export const SHARING_OPERATIONS = ["sharing.read", "sharing.grants.write"];

/** The workspace these stand-ins are of, the machine it runs on, and the
 * account that shares it. */
export const SHARED_WORKSPACE_ID = "agent-" + "c".repeat(32);
export const SHARED_HOST_ID = "host-" + "a".repeat(32);
export const SHARING_OWNER_ID = "owner-user-id";

/** What the sharing operations are told of that workspace and of who shares
 * it, unless `overrides` say otherwise. */
export function sharingSubject(
  overrides: Partial<SharingSubject> = {},
): SharingSubject {
  return {
    workspaceId: SHARED_WORKSPACE_ID,
    hostId: SHARED_HOST_ID,
    ownerAccountId: SHARING_OWNER_ID,
    ownerAbsence: null,
    ownerFailure: null,
    granterEmail: "owner@example.com",
    workspaceName: "Alpha",
    shellLabel: "shell-r4nd",
    publicEmailDomains: ["gmail.com"],
    ...overrides,
  };
}

/** A list of grants that holds `entries` and nothing else. */
export function grantList(
  entries: Partial<SharingGrantList> = {},
): SharingGrantList {
  return { users: [], emails: [], email_domains: [], ...entries };
}

/** A grants document: the whole workspace's list, and each shared app's. */
export function grantsDocument(
  workspace: Partial<SharingGrantList> = {},
  services: Record<string, SharingGrantList> = {},
): SharingGrantsDocument {
  return { workspace: grantList(workspace), services };
}

/** What the pass-through forwards as the status of a workspace that serves
 * the sharing routes, unless `extra` says otherwise. */
export function sharingStatus(extra: Record<string, unknown> = {}): Response {
  return workspaceStatusResponse(SHARING_OPERATIONS, extra);
}

/** An active share as the connector keeps it, unless `overrides` say
 * otherwise. */
export function connectorShare(
  overrides: Partial<ShareStatus> = {},
): ShareStatus {
  return {
    host_id: SHARED_HOST_ID,
    workspace_id: SHARED_WORKSPACE_ID,
    workspace_domain: "m.relay.example",
    region: "us",
    state: "active",
    relay_endpoints: [],
    last_tunnel_login_at: "2026-11-01T00:00:00+00:00",
    last_seen_at: null,
    created_at: "2026-10-01T00:00:00+00:00",
    updated_at: "2026-10-01T00:00:00+00:00",
    share_label: null,
    relays: [],
    cert_not_after: "2027-01-01T00:00:00+00:00",
    entry_label: "shell-r4nd",
    chrome_origin: null,
    needs_reshare: false,
    media_port: null,
    ...overrides,
  };
}

/** What the connector's pass-through forwards for a grants push the
 * connector took: the share, and no outcome and no account's record unless
 * `overrides` name some. */
export function grantsPushed(
  overrides: Partial<ShareGrantsPushed> = {},
): Response {
  const share = connectorShare();
  return forwardedResponse({
    host_id: share.host_id,
    appended: 0,
    share,
    outcomes: [],
    identities: [],
    ...overrides,
  });
}
