// A workspace's addresses on the web, answered from the share addresses the
// page has learned.

import { describe, expect, it } from "vitest";
import { createWebAddresses } from "./addresses";
import type { WorkspaceAddressBook, WorkspaceShareAddress } from "./reach";

const GARDEN = "agent-0123456789abcdef0123456789abcdef";
const ORCHARD = "agent-fedcba9876543210fedcba9876543210";
const UNKNOWN = "agent-00000000000000000000000000000000";
const GARDEN_DOMAIN = "k3j9.a1b2.us1.shares.example";
const ORCHARD_DOMAIN = "p7q2.c3d4.us2.shares.example";
const PAGE_ACCOUNT = "user-page-3391";
const NAMED = `imbue_expected_user_id=${PAGE_ACCOUNT}`;

function addressBook(): WorkspaceAddressBook {
  const known = new Map<string, WorkspaceShareAddress>([
    [
      GARDEN,
      { hostId: "host-01", domain: GARDEN_DOMAIN, entryLabel: "shell-7f3a" },
    ],
    [
      ORCHARD,
      { hostId: "host-02", domain: ORCHARD_DOMAIN, entryLabel: "shell-22c0" },
    ],
  ]);
  return {
    get: (workspaceId) => known.get(workspaceId) ?? null,
    all: () => known,
    learn: (workspaceId, address) => {
      known.set(workspaceId, address);
    },
  };
}

const addresses = createWebAddresses(
  addressBook(),
  "/web",
  { isUnsupported: () => false },
  () => PAGE_ACCOUNT,
);

describe("createWebAddresses", () => {
  it("enters a workspace by a path of the app's own", () => {
    expect(addresses.entryUrl(GARDEN)).toBe(`/goto/${GARDEN}/`);
    expect(addresses.entryUrl(UNKNOWN)).toBe(`/goto/${UNKNOWN}/`);
  });

  it("opens a workspace in a tab of its own at the app's page for it, whether or not its address is known", () => {
    expect(addresses.tabUrl(GARDEN)).toBe(`/web/workspace/${GARDEN}`);
    expect(addresses.tabUrl(UNKNOWN)).toBe(`/web/workspace/${UNKNOWN}`);
  });

  it("opens a workspace in a tab of its own at the workspace's own address in a browser that keeps no session for a framed one", () => {
    const unframed = createWebAddresses(
      addressBook(),
      "/web",
      { isUnsupported: () => true },
      () => PAGE_ACCOUNT,
    );

    expect(unframed.tabUrl(GARDEN)).toBe(
      `https://shell-7f3a.${GARDEN_DOMAIN}/?${NAMED}`,
    );
    expect(unframed.workspaceIdOf(unframed.tabUrl(GARDEN))).toBe(GARDEN);
    expect(unframed.tabUrl(UNKNOWN)).toBe(`/web/workspace/${UNKNOWN}`);
  });

  it("frames a workspace at the label it is entered through, naming the page's account", () => {
    expect(addresses.frameUrl(GARDEN, null, false)).toBe(
      `https://shell-7f3a.${GARDEN_DOMAIN}/?${NAMED}`,
    );
    expect(addresses.frameUrl(ORCHARD, null, false)).toBe(
      `https://shell-22c0.${ORCHARD_DOMAIN}/?${NAMED}`,
    );
  });

  it("frames one window of a workspace through the shell's own parameter", () => {
    expect(addresses.frameUrl(GARDEN, "window 7", false)).toBe(
      `https://shell-7f3a.${GARDEN_DOMAIN}/?solo=window%207&${NAMED}`,
    );
    expect(addresses.frameUrl(GARDEN, "window-7", true)).toBe(
      `https://shell-7f3a.${GARDEN_DOMAIN}/?solo=window-7&reopened=1&${NAMED}`,
    );
  });

  it("frames a workspace shared with the account at its link, naming the page's account and keeping the rest", () => {
    expect(
      addresses.sharedFrameUrl(`https://web-1a2b.${ORCHARD_DOMAIN}/panel`),
    ).toBe(`https://web-1a2b.${ORCHARD_DOMAIN}/panel?${NAMED}`);
    expect(
      addresses.sharedFrameUrl(
        `https://web-1a2b.${ORCHARD_DOMAIN}/panel?tab=a%2Fb#top`,
      ),
    ).toBe(`https://web-1a2b.${ORCHARD_DOMAIN}/panel?tab=a%2Fb&${NAMED}#top`);
  });

  it("names no account while none is signed in", () => {
    const signedOut = createWebAddresses(
      addressBook(),
      "/web",
      { isUnsupported: () => false },
      () => "",
    );

    expect(signedOut.frameUrl(GARDEN, null, false)).toBe(
      `https://shell-7f3a.${GARDEN_DOMAIN}/`,
    );
    expect(
      signedOut.sharedFrameUrl(`https://web-1a2b.${ORCHARD_DOMAIN}/panel`),
    ).toBe(`https://web-1a2b.${ORCHARD_DOMAIN}/panel`);
  });

  it("has no page to load for a workspace whose address is not known", () => {
    expect(addresses.frameUrl(UNKNOWN, null, false)).toBe("about:blank");
    expect(addresses.frameUrl(UNKNOWN, "window-7", true)).toBe("about:blank");
    expect(addresses.appUrl(UNKNOWN, "files-9d1e")).toBeNull();
  });

  it("reaches an app under its own label of the workspace's domain", () => {
    expect(addresses.appUrl(GARDEN, "files-9d1e")).toBe(
      `https://files-9d1e.${GARDEN_DOMAIN}/`,
    );
    expect(addresses.appUrl(GARDEN, "")).toBeNull();
  });

  it("takes a frame to be a workspace's only under a domain it has learned", () => {
    expect(addresses.isFrameOrigin(`https://shell-7f3a.${GARDEN_DOMAIN}`)).toBe(
      true,
    );
    expect(
      addresses.isFrameOrigin(`https://files-9d1e.${ORCHARD_DOMAIN}`),
    ).toBe(true);
    expect(addresses.isFrameOrigin(`https://${GARDEN_DOMAIN}`)).toBe(false);
    expect(addresses.isFrameOrigin(`http://shell-7f3a.${GARDEN_DOMAIN}`)).toBe(
      false,
    );
    expect(addresses.isFrameOrigin(`https://shell.evil-${GARDEN_DOMAIN}`)).toBe(
      false,
    );
    expect(
      addresses.isFrameOrigin(`https://${GARDEN_DOMAIN}.evil.example`),
    ).toBe(false);
    expect(addresses.isFrameOrigin("https://studio.imbue.com")).toBe(false);
    expect(addresses.isFrameOrigin("not an origin")).toBe(false);
  });

  it("reads back the workspace its entry, frame and app addresses reach", () => {
    for (const workspaceId of [GARDEN, ORCHARD]) {
      expect(addresses.workspaceIdOf(addresses.entryUrl(workspaceId))).toBe(
        workspaceId,
      );
      expect(
        addresses.workspaceIdOf(
          addresses.frameUrl(workspaceId, "window-7", true),
        ),
      ).toBe(workspaceId);
      expect(
        addresses.workspaceIdOf(
          addresses.appUrl(workspaceId, "files-9d1e") ?? "",
        ),
      ).toBe(workspaceId);
    }
  });

  it("reads an entry address of a workspace it has no share address for", () => {
    expect(addresses.workspaceIdOf(`/goto/${UNKNOWN}/`)).toBe(UNKNOWN);
    expect(addresses.workspaceIdOf(`/goto/${UNKNOWN}`)).toBe(UNKNOWN);
  });

  it("reads no workspace out of any other address", () => {
    expect(addresses.workspaceIdOf("")).toBeNull();
    expect(addresses.workspaceIdOf("/settings")).toBeNull();
    expect(addresses.workspaceIdOf("/goto/")).toBeNull();
    expect(addresses.workspaceIdOf("https://studio.imbue.com/web/")).toBeNull();
    expect(
      addresses.workspaceIdOf("https://shell-1.unknown.shares.example/"),
    ).toBeNull();
  });
});
