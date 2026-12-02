// The rows of "Shared with me": the same rows, in the same order and the
// same shape, as the desktop's backend builds from the same listing and the
// same entries.

import { describe, expect, it } from "vitest";
import { homeSharedRows, isSharedEntry } from "../../models/sharedWithMe";
import type { SharedWithMeEntry } from "./sharedWithMeEntries";
import type {
  SharedWithMeListing,
  SharedWithMeShare,
  SharedWithMeTarget,
} from "./sharedWithMeListing";
import {
  isLinkUnder,
  linkForApp,
  mergeSharedRows,
  sharedWorkspaceEntry,
} from "./sharedWithMeRows";
import type { SharedRow } from "./sharedWithMeRows";

const ACCOUNT = { userId: "user-me", email: "me@example.com" };
const DOMAIN = "k3j9.a1b2.us1.example.com";
const SHELL_LINK = `https://shell-1.${DOMAIN}/`;
const PASTED_LINK = "https://notes-7f3a9c1e.zz9.b2.us1.example.com/";

const SHELL_TARGET: SharedWithMeTarget = {
  app: "system_interface",
  display_name: "alpha",
  link: SHELL_LINK,
  granted_via: "user",
  is_granted_as_app: false,
};

function share(overrides: Partial<SharedWithMeShare> = {}): SharedWithMeShare {
  return {
    host_id: "host-" + "a".repeat(32),
    share_key: "agent-" + "a".repeat(32),
    workspace_domain: DOMAIN,
    workspace_name: "alpha",
    owner: {
      user_id: "11111111-1111-4111-8111-111111111111",
      email: "owner@example.com",
      display_name: "Olive",
      profile_picture_url: null,
    },
    status: "invited",
    granted_via: "user",
    last_seen_at: "2026-11-04T11:45:00Z",
    latest_grant_at: "2026-11-04T09:00:00Z",
    targets: [SHELL_TARGET],
    ...overrides,
  };
}

function listing(...shares: SharedWithMeShare[]): SharedWithMeListing {
  return { matches: [], shares };
}

function pasted(overrides: Partial<SharedWithMeEntry> = {}): SharedWithMeEntry {
  return {
    kind: "manual",
    link: PASTED_LINK,
    last_verdict: null,
    last_verdict_at: null,
    label: "",
    ...overrides,
  };
}

function rowOf(overrides: Partial<SharedWithMeShare> = {}): SharedRow {
  return mergeSharedRows(listing(share(overrides)), {})[0];
}

describe("mergeSharedRows", () => {
  it("lists every share in the connector's order, then every pasted link by its id", () => {
    const second = share({
      share_key: "agent-2",
      workspace_domain: "b.example",
    });
    const first = share({
      share_key: "agent-1",
      workspace_domain: "a.example",
    });

    const rows = mergeSharedRows(listing(second, first), {
      ffff: pasted({ link: "https://shell-9.z.example/" }),
      "0aaa": pasted(),
    });

    expect(rows.map((row) => row.share_key)).toEqual([
      "agent-2",
      "agent-1",
      "0aaa",
      "ffff",
    ]);
  });

  it.each(["invited", "accepted", "declined", "unknown"] as const)(
    "lists a share that is %s, with its status",
    (status) => {
      const rows = mergeSharedRows(listing(share({ status })), {});

      expect(rows).toHaveLength(1);
      expect(rows[0].status).toBe(status);
      expect(rows[0].is_manual).toBe(false);
    },
  );

  it("joins a listed share with the verdict this browser keeps for it", () => {
    const rows = mergeSharedRows(listing(share()), {
      [share().share_key]: {
        kind: "listed",
        link: SHELL_LINK,
        last_verdict: "refused",
        last_verdict_at: "2026-11-04T12:00:00.000Z",
        label: "",
      },
    });

    expect(rows).toHaveLength(1);
    expect(rows[0].verdict).toBe("refused");
    expect(rows[0].verdict_at).toBe("2026-11-04T12:00:00.000Z");
  });

  it("gives a verdict kept for a share that is no longer listed no row", () => {
    const rows = mergeSharedRows(listing(), {
      "agent-gone": {
        kind: "listed",
        link: SHELL_LINK,
        last_verdict: "admitted",
        last_verdict_at: "2026-11-04T12:00:00.000Z",
        label: "",
      },
    });

    expect(rows).toEqual([]);
  });

  it("makes a pasted link a row with no owner, named by its label", () => {
    const rows = mergeSharedRows(null, {
      abc123: pasted({
        label: "Notes",
        last_verdict: "offline",
        last_verdict_at: "2026-11-04T12:00:00.000Z",
      }),
    });

    expect(rows).toEqual([
      {
        share_key: "abc123",
        host_id: "",
        workspace_domain: "notes-7f3a9c1e.zz9.b2.us1.example.com",
        workspace_name: "Notes",
        owner: null,
        status: "accepted",
        granted_via: "unknown",
        last_seen_at: null,
        latest_grant_at: "",
        targets: [
          {
            app: "system_interface",
            display_name: "Notes",
            link: PASTED_LINK,
            granted_via: "unknown",
            is_granted_as_app: false,
          },
        ],
        verdict: "offline",
        verdict_at: "2026-11-04T12:00:00.000Z",
        is_manual: true,
      },
    ]);
  });

  it("folds a pasted link under a listed share's domain into that share", () => {
    const rows = mergeSharedRows(listing(share()), {
      abc123: pasted({ link: `https://notes-2.${DOMAIN.toUpperCase()}/` }),
      def456: pasted(),
    });

    expect(rows.map((row) => row.share_key)).toEqual([
      share().share_key,
      "def456",
    ]);
  });
});

describe("isLinkUnder", () => {
  it("holds for the domain and for a label under it, and for nothing else", () => {
    expect(isLinkUnder(SHELL_LINK, DOMAIN)).toBe(true);
    expect(isLinkUnder(`https://${DOMAIN}/`, DOMAIN)).toBe(true);
    expect(isLinkUnder(`https://evil${DOMAIN}/`, DOMAIN)).toBe(false);
    expect(isLinkUnder(SHELL_LINK, "")).toBe(false);
    expect(isLinkUnder("not a link", DOMAIN)).toBe(false);
  });
});

describe("linkForApp", () => {
  const notes: SharedWithMeTarget = {
    app: "notes",
    display_name: "Notes",
    link: `https://notes-1.${DOMAIN}/`,
    granted_via: "user",
    is_granted_as_app: true,
  };

  it("opens the shell's link for the whole workspace", () => {
    expect(linkForApp(rowOf({ targets: [notes, SHELL_TARGET] }), null)).toBe(
      SHELL_LINK,
    );
  });

  it("opens the first target that has a link when the shell has none", () => {
    const row = rowOf({ targets: [{ ...SHELL_TARGET, link: null }, notes] });

    expect(linkForApp(row, null)).toBe(notes.link);
    expect(linkForApp(rowOf({ targets: [] }), null)).toBeNull();
  });

  it("opens the link of the app that was asked for, and nothing for an app with no address", () => {
    const row = rowOf({
      targets: [SHELL_TARGET, notes, { ...notes, app: "draw", link: null }],
    });

    expect(linkForApp(row, "notes")).toBe(notes.link);
    expect(linkForApp(row, "draw")).toBeNull();
    expect(linkForApp(row, "absent")).toBeNull();
  });
});

describe("sharedWorkspaceEntry", () => {
  it("is the row the desktop's backend sends for a share, field for field", () => {
    const row = mergeSharedRows(listing(share()), {
      [share().share_key]: {
        kind: "listed",
        link: SHELL_LINK,
        last_verdict: "admitted",
        last_verdict_at: "2026-11-04T12:00:00.000Z",
        label: "",
      },
    })[0];

    expect(sharedWorkspaceEntry(row, ACCOUNT)).toEqual({
      id: share().share_key,
      name: "alpha",
      accent: "#6b7280",
      host_id: share().host_id,
      is_backend_unreachable: false,
      is_device_cannot_connect: false,
      provider_label: "",
      is_network_dependent: true,
      supports_shutdown: false,
      liveness: "",
      stop_kind: "",
      account: "me@example.com",
      account_user_id: "user-me",
      create_attempt_state: "",
      is_remote: false,
      remote_kind: "",
      location: "",
      backup_access: "",
      key_state: "",
      is_owned: false,
      share: {
        share_key: share().share_key,
        host_id: share().host_id,
        workspace_domain: DOMAIN,
        owner: {
          user_id: "11111111-1111-4111-8111-111111111111",
          email: "owner@example.com",
          display_name: "Olive",
          profile_picture_url: null,
        },
        status: "invited",
        granted_via: "user",
        last_seen_at: "2026-11-04T11:45:00Z",
        latest_grant_at: "2026-11-04T09:00:00Z",
        targets: [SHELL_TARGET],
        verdict: "admitted",
        verdict_at: "2026-11-04T12:00:00.000Z",
        is_manual: false,
      },
      apps: [],
      wallpaper_version: "",
    });
  });

  it("names a row by the workspace, else by the owner's address, else by the domain", () => {
    const owner = share().owner;

    expect(sharedWorkspaceEntry(rowOf(), ACCOUNT).name).toBe("alpha");
    expect(
      sharedWorkspaceEntry(rowOf({ workspace_name: null }), ACCOUNT).name,
    ).toBe("owner@example.com");
    expect(
      sharedWorkspaceEntry(
        rowOf({ workspace_name: "", owner: { ...owner, email: null } }),
        ACCOUNT,
      ).name,
    ).toBe(DOMAIN);
  });

  it("gives a pasted link an owner nobody is named by", () => {
    const row = mergeSharedRows(null, { abc123: pasted() })[0];

    const entry = sharedWorkspaceEntry(row, ACCOUNT);

    expect(entry.id).toBe("abc123");
    expect(entry.name).toBe("notes-7f3a9c1e.zz9.b2.us1.example.com");
    expect(entry.host_id).toBe("");
    expect(entry.share?.owner).toEqual({
      user_id: "",
      email: null,
      display_name: null,
      profile_picture_url: null,
    });
    expect(entry.share?.is_manual).toBe(true);
  });

  it("is read by the home page as a shared row, on the tab its status puts it", () => {
    const entries = mergeSharedRows(
      listing(
        share({ share_key: "agent-1", status: "invited" }),
        share({ share_key: "agent-2", status: "accepted" }),
        share({ share_key: "agent-3", status: "declined" }),
      ),
      { abc123: pasted() },
    ).map((row) => sharedWorkspaceEntry(row, ACCOUNT));

    expect(entries.every(isSharedEntry)).toBe(true);
    const home = homeSharedRows(entries, new Set());
    expect(home.invitations.map((entry) => entry.id)).toEqual(["agent-1"]);
    expect(home.workspaceShares.map((entry) => entry.id)).toEqual(["agent-2"]);
    expect(home.settledDeclined.map((entry) => entry.id)).toEqual(["agent-3"]);
    expect(home.sharedApps.map((app) => app.entry.id)).toEqual(["abc123"]);
  });
});
