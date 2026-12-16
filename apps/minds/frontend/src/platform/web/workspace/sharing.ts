// A workspace's sharing on the web: reading the share and saving its grants
// are the shared methods, for a workspace that serves the routes. Giving a
// workspace an address on the web, taking it away, and following the address
// as it comes up need the user's computer (`hasPublishing`).
//
// The web's read of a workspace's settings waits on no workspace and so
// names no app's icon. A read of the sharing does wait on the workspace, and
// answers the icons beside it, from the workspace's own list of its apps.

import publicEmailDomains from "../../../../public-email-domains.json";
import type { ConnectorClient } from "../../connector/client";
import type { RequestResult } from "../../result";
import type { WorkspaceRoutes } from "../../workspace/routes";
import { savedShareLinkFrom } from "../../workspace/sharing";
import type { WorkspaceSharing } from "../../workspace/sharing";
import {
  newerWorkspaceSharingFailure,
  sharingFailure,
} from "../../workspace/sharingFailures";
import { createSharingOperations } from "../../workspace/sharingOperations";
import type { SharingSubject } from "../../workspace/sharingOperations";
import type { WorkspacePictures } from "./pictures";
import { managedFromDesktop } from "./routeOnly";
import type { RouteOnly } from "./routeOnly";

/** The mail providers anyone can sign up at, which no domain grant may
 * name: the list the desktop's backend hands its pages, kept in a file that
 * a backend test holds to the Python
 * (imbue/minds/test_public_email_domains_alignment.py). */
export const PUBLIC_EMAIL_DOMAINS: readonly string[] = publicEmailDomains;

/** Where the browser keeps a workspace's share link, which holds no secret:
 * the link admits only the people the workspace grants. */
const SAVED_LINK_KEY_PREFIX = "studio-saved-share-link:";

type StorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;

const PUBLISHING_SENTENCE =
  "Web access is turned on and off from the Imbue Studio desktop app.";

export function createWebSharing(
  routes: WorkspaceRoutes,
  routeOnly: RouteOnly,
  connectorFor: (accountId: string) => ConnectorClient | null,
  pictures: Pick<WorkspacePictures, "iconsOf">,
  /** Where the share links are kept; `localStorage` when left out. */
  savedLinks?: StorageLike,
): WorkspaceSharing {
  const shared = createSharingOperations(routes, connectorFor);
  const linkStorage = (): StorageLike => savedLinks ?? localStorage;
  // The web has no source of its own for what a page is told beside a
  // workspace's sharing, so the one thing a subject cannot leave empty is
  // filled in here.
  const withDomains = (subject: SharingSubject): SharingSubject =>
    subject.publicEmailDomains.length > 0
      ? subject
      : { ...subject, publicEmailDomains: PUBLIC_EMAIL_DOMAINS };
  const withIcons = async (
    workspaceId: string,
    read: Promise<RequestResult>,
  ): Promise<RequestResult> => {
    const [answered, icons] = await Promise.all([
      read,
      pictures.iconsOf(workspaceId),
    ]);
    const body: unknown = answered.body;
    // A workspace that named no icon says nothing of them: what the page
    // holds stands.
    return answered.ok &&
      typeof body === "object" &&
      body !== null &&
      !Array.isArray(body) &&
      Object.keys(icons).length > 0
      ? { ...answered, body: { ...body, service_icons: icons } }
      : answered;
  };
  const unreachable = (detail: string): RequestResult =>
    sharingFailure(
      "WORKSPACE_UNREACHABLE",
      `Could not read this workspace's sharing state: ${detail}`,
    );
  return {
    get: (subject) =>
      routeOnly<unknown>(subject.workspaceId, "sharing.read", {
        route: () =>
          withIcons(subject.workspaceId, shared.read(withDomains(subject))),
        newerWorkspace: () =>
          newerWorkspaceSharingFailure(routes.gettingCurrent),
        notReached: () => shared.readUnreached(withDomains(subject)),
      }),
    local: (subject) =>
      routeOnly<unknown>(subject.workspaceId, "sharing.read", {
        route: () =>
          withIcons(
            subject.workspaceId,
            shared.readLocal(withDomains(subject)),
          ),
        newerWorkspace: () =>
          newerWorkspaceSharingFailure(routes.gettingCurrent),
        notReached: () => shared.readLocalUnreached(withDomains(subject)),
      }),
    // A browser that refuses its storage (a full quota, a private window)
    // keeps no link, which costs only the wait the link saves.
    savedLink: (workspaceId) => {
      try {
        const kept = linkStorage().getItem(SAVED_LINK_KEY_PREFIX + workspaceId);
        return Promise.resolve(
          kept === null ? null : savedShareLinkFrom(JSON.parse(kept)),
        );
      } catch (error) {
        console.warn(
          `Could not read the kept share link of ${workspaceId}`,
          error,
        );
        return Promise.resolve(undefined);
      }
    },
    saveLink: (workspaceId, link) => {
      const key = SAVED_LINK_KEY_PREFIX + workspaceId;
      try {
        if (link === null) linkStorage().removeItem(key);
        else linkStorage().setItem(key, JSON.stringify(link));
      } catch (error) {
        console.warn(`Could not keep the share link of ${workspaceId}`, error);
      }
      return Promise.resolve();
    },
    readiness: () => Promise.resolve(managedFromDesktop(PUBLISHING_SENTENCE)),
    publish: () => Promise.resolve(managedFromDesktop(PUBLISHING_SENTENCE)),
    unpublish: () => Promise.resolve(managedFromDesktop(PUBLISHING_SENTENCE)),
    putGrants: (subject, grants, builtOn) =>
      routeOnly<unknown>(subject.workspaceId, "sharing.grants.write", {
        route: () => shared.saveGrants(withDomains(subject), grants, builtOn),
        newerWorkspace: () =>
          newerWorkspaceSharingFailure(routes.gettingCurrent),
        notReached: unreachable,
      }),
  };
}
