// The connector's shared-with-me listing as a window reads it: a newer
// connector's extra fields and unknown values never empty the listing, only
// an entry a row cannot be drawn from is dropped, and the listing is read
// again only when it may have changed.

import { afterEach, describe, expect, it, vi } from "vitest";
import {
  isListingRereadNeeded,
  LIVENESS_REREAD_INTERVAL_MS,
  parseSharedWithMeListing,
  parseSharedWithMeMatches,
  parseSharedWithMeShare,
} from "./sharedWithMeListing";
import type { ReadListing, SharedWithMeMatch } from "./sharedWithMeListing";

const NOW_MS = Date.parse("2026-11-04T12:00:00Z");

const SHARE_ENTRY = {
  host_id: "host-" + "a".repeat(32),
  workspace_id: "agent-" + "a".repeat(32),
  share_key: "agent-" + "a".repeat(32),
  workspace_domain: "k3j9.a1b2.us1.example.com",
  workspace_name: "alpha",
  owner: {
    user_id: "11111111-1111-4111-8111-111111111111",
    email: "o@example.com",
  },
  status: "invited",
  granted_via: "domain",
  last_seen_at: null,
  latest_grant_at: "2026-11-04T09:00:00+00:00",
  targets: [
    {
      app: "system_interface",
      display_name: "alpha",
      link: "https://shell-1.k3j9.a1b2.us1.example.com/",
      granted_via: "domain",
    },
    { not_an_app: true },
  ],
  a_field_from_a_newer_connector: 1,
};

afterEach(() => {
  vi.restoreAllMocks();
});

describe("parseSharedWithMeShare", () => {
  it("keeps what a row needs and drops a malformed target", () => {
    const parsed = parseSharedWithMeShare(SHARE_ENTRY);

    expect(parsed).toEqual({
      host_id: SHARE_ENTRY.host_id,
      share_key: SHARE_ENTRY.share_key,
      workspace_domain: "k3j9.a1b2.us1.example.com",
      workspace_name: "alpha",
      owner: {
        user_id: "11111111-1111-4111-8111-111111111111",
        email: "o@example.com",
        display_name: null,
        profile_picture_url: null,
      },
      status: "invited",
      granted_via: "domain",
      last_seen_at: null,
      latest_grant_at: "2026-11-04T09:00:00+00:00",
      targets: [
        {
          app: "system_interface",
          display_name: "alpha",
          link: "https://shell-1.k3j9.a1b2.us1.example.com/",
          granted_via: "domain",
          is_granted_as_app: false,
        },
      ],
    });
  });

  it("reads an app a grant names in its own right", () => {
    const parsed = parseSharedWithMeShare({
      ...SHARE_ENTRY,
      targets: [{ app: "notes", is_granted_as_app: true }],
    });

    expect(parsed?.targets).toEqual([
      {
        app: "notes",
        display_name: null,
        link: null,
        granted_via: "unknown",
        is_granted_as_app: true,
      },
    ]);
  });

  it("reads a value this build does not know as unknown", () => {
    const odd = parseSharedWithMeShare({
      ...SHARE_ENTRY,
      status: "brand-new",
      granted_via: "telepathy",
    });

    expect(odd?.status).toBe("unknown");
    expect(odd?.granted_via).toBe("unknown");
  });

  it("refuses an entry without a share key, a domain or an owner", () => {
    expect(
      parseSharedWithMeShare({ ...SHARE_ENTRY, share_key: "" }),
    ).toBeNull();
    expect(
      parseSharedWithMeShare({ ...SHARE_ENTRY, workspace_domain: 7 }),
    ).toBeNull();
    expect(parseSharedWithMeShare({ ...SHARE_ENTRY, owner: null })).toBeNull();
    expect(
      parseSharedWithMeShare({ ...SHARE_ENTRY, owner: { email: "o@x.io" } }),
    ).toBeNull();
    expect(parseSharedWithMeShare("nope")).toBeNull();
  });

  it("reads a share with no grant time and no target list", () => {
    const { latest_grant_at: _grant, targets: _targets, ...bare } = SHARE_ENTRY;

    const parsed = parseSharedWithMeShare(bare);

    expect(parsed?.latest_grant_at).toBe("");
    expect(parsed?.targets).toEqual([]);
  });
});

describe("parseSharedWithMeListing", () => {
  it("keeps the readable matches and entries, and says how many it skipped", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);

    const listing = parseSharedWithMeListing({
      matches: [
        { share_key: "agent-1", version: 2, response: "accepted" },
        { share_key: "agent-2", version: "nope" },
        "x",
      ],
      shares: [SHARE_ENTRY, {}, "x"],
    });

    expect(listing?.matches).toEqual([
      {
        share_key: "agent-1",
        version: 2,
        response: "accepted",
        is_visited: false,
      },
    ]);
    expect(listing?.shares).toHaveLength(1);
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0][0])).toContain("skipped 2");
  });

  it("answers null for a body without a match list, and for no object", () => {
    expect(parseSharedWithMeListing({ shares: [] })).toBeNull();
    expect(parseSharedWithMeListing(null)).toBeNull();
    expect(parseSharedWithMeListing([])).toBeNull();
  });
});

describe("parseSharedWithMeMatches", () => {
  it("reads a response this build does not know as none", () => {
    expect(
      parseSharedWithMeMatches([
        {
          share_key: "agent-1",
          version: 1,
          response: "muted",
          is_visited: true,
        },
      ]),
    ).toEqual([
      { share_key: "agent-1", version: 1, response: null, is_visited: true },
    ]);
  });

  it("answers null for anything that is no list", () => {
    expect(parseSharedWithMeMatches(undefined)).toBeNull();
    expect(parseSharedWithMeMatches({})).toBeNull();
  });
});

describe("isListingRereadNeeded", () => {
  function matchesAt(version: number): SharedWithMeMatch[] {
    return [
      { share_key: "agent-1", version, response: null, is_visited: false },
    ];
  }

  function heldAt(version: number, readAtMs: number): ReadListing {
    return { listing: { matches: matchesAt(version), shares: [] }, readAtMs };
  }

  it("reads before the first listing, on a moved match set, and after the liveness interval", () => {
    expect(isListingRereadNeeded(null, matchesAt(1), NOW_MS)).toBe(true);
    expect(isListingRereadNeeded(heldAt(1, NOW_MS), matchesAt(1), NOW_MS)).toBe(
      false,
    );
    expect(isListingRereadNeeded(heldAt(1, NOW_MS), matchesAt(2), NOW_MS)).toBe(
      true,
    );
    expect(isListingRereadNeeded(heldAt(1, NOW_MS), [], NOW_MS)).toBe(true);
    expect(
      isListingRereadNeeded(
        heldAt(1, NOW_MS),
        matchesAt(1),
        NOW_MS + LIVENESS_REREAD_INTERVAL_MS - 1,
      ),
    ).toBe(false);
    expect(
      isListingRereadNeeded(
        heldAt(1, NOW_MS),
        matchesAt(1),
        NOW_MS + LIVENESS_REREAD_INTERVAL_MS,
      ),
    ).toBe(true);
  });

  it("reads again when a response or a visit moved, and not for another order of the same set", () => {
    const held: ReadListing = {
      listing: {
        matches: [
          {
            share_key: "agent-1",
            version: 1,
            response: null,
            is_visited: false,
          },
          {
            share_key: "agent-2",
            version: 4,
            response: "declined",
            is_visited: true,
          },
        ],
        shares: [],
      },
      readAtMs: NOW_MS,
    };
    const [first, second] = held.listing.matches;

    expect(isListingRereadNeeded(held, [second, first], NOW_MS)).toBe(false);
    expect(
      isListingRereadNeeded(
        held,
        [{ ...first, response: "accepted" }, second],
        NOW_MS,
      ),
    ).toBe(true);
    expect(
      isListingRereadNeeded(
        held,
        [{ ...first, is_visited: true }, second],
        NOW_MS,
      ),
    ).toBe(true);
  });
});
