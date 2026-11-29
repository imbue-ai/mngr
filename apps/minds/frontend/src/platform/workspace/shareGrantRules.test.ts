// The cases of share_grant_validation_test.py, which holds the backend's copy
// of these rules to the same answers.

import { describe, expect, it } from "vitest";
import type {
  SharingGrantList,
  SharingGrantsDocument,
} from "../../models/workspaceOptions";
import {
  grantableEmailDomain,
  normalizedGrantsDocument,
  validateGrantsDocument,
} from "./shareGrantRules";
import type { GrantRefusal } from "./shareGrantRules";

const PUBLIC_EMAIL_DOMAINS: ReadonlySet<string> = new Set([
  "gmail.com",
  "yahoo.com",
]);

function grantList(entries: Partial<SharingGrantList> = {}): SharingGrantList {
  return { users: [], emails: [], email_domains: [], ...entries };
}

function grantsDocument(
  workspace: Partial<SharingGrantList> = {},
  services: Record<string, Partial<SharingGrantList>> = {},
): SharingGrantsDocument {
  return {
    workspace: grantList(workspace),
    services: Object.fromEntries(
      Object.entries(services).map(([name, entry]) => [name, grantList(entry)]),
    ),
  };
}

// The workspace holds no grants yet, so every entry under test is a new one.
const NOTHING_STORED = grantsDocument();

function refusalsOf(
  document: SharingGrantsDocument,
  granterEmail = "owner@example.com",
  stored: SharingGrantsDocument = NOTHING_STORED,
): GrantRefusal[] {
  return validateGrantsDocument(document, stored, {
    granterEmail,
    publicEmailDomains: PUBLIC_EMAIL_DOMAINS,
  });
}

function valuesAndMessages(refusals: GrantRefusal[]): [string, string][] {
  return refusals.map((refusal) => [refusal.value, refusal.message]);
}

describe("validating a grants document", () => {
  it("refuses each bad entry exactly once", () => {
    const refusals = refusalsOf(
      grantsDocument({
        emails: [
          "not-an-address",
          "friend@example.com",
          "friend@example.com",
          "owner@example.com",
        ],
        email_domains: ["not a domain", "gmail.com", "partner.org"],
      }),
    );

    expect(valuesAndMessages(refusals)).toEqual([
      ["not-an-address", "not-an-address is not an email address."],
      ["friend@example.com", "friend@example.com is already granted here."],
      ["owner@example.com", "owner@example.com is your own address."],
      ["not a domain", "not a domain is not a domain."],
      [
        "gmail.com",
        "gmail.com cannot be granted permissions because it is a public email provider.",
      ],
      [
        "partner.org",
        "partner.org is not your domain; you can only share with everyone at example.com.",
      ],
    ]);
  });

  it("accepts a document that grants nobody", () => {
    expect(refusalsOf(grantsDocument())).toEqual([]);
  });

  it("names the scope and kind of every refusal", () => {
    const refusals = refusalsOf(
      grantsDocument(
        { emails: ["nope"] },
        { notes: { email_domains: ["yahoo.com"] } },
      ),
    );

    expect(refusals.map((refusal) => [refusal.scope, refusal.kind])).toEqual([
      ["workspace", "email"],
      ["notes", "email_domain"],
    ]);
  });

  it("compares case-insensitively after trimming, and carries the entry as it was typed", () => {
    const refusals = refusalsOf(
      grantsDocument({
        emails: [
          "friend@example.com",
          " Friend@Example.com ",
          "  OWNER@example.com",
        ],
        email_domains: ["example.com", "EXAMPLE.COM", " GMail.com "],
      }),
      "Owner@Example.com",
    );

    expect(valuesAndMessages(refusals)).toEqual([
      [" Friend@Example.com ", "friend@example.com is already granted here."],
      ["  OWNER@example.com", "owner@example.com is your own address."],
      ["EXAMPLE.COM", "example.com is already granted here."],
      [
        " GMail.com ",
        "gmail.com cannot be granted permissions because it is a public email provider.",
      ],
    ]);
  });

  it("allows one person's address at a public provider", () => {
    expect(
      refusalsOf(grantsDocument({ emails: ["someone@gmail.com"] })),
    ).toEqual([]);
  });

  it("judges a user id by emptiness and duplication alone", () => {
    const refusals = refusalsOf(
      grantsDocument({ users: ["user-1", " user-1 ", "", "   "] }),
    );

    expect(
      refusals.map((refusal) => [refusal.kind, refusal.value, refusal.message]),
    ).toEqual([
      ["user", " user-1 ", "user-1 is already granted here."],
      ["user", "", "This entry is empty."],
      ["user", "   ", "This entry is empty."],
    ]);
  });

  it("never refuses a user id the workspace already grants", () => {
    expect(
      refusalsOf(
        grantsDocument({ users: ["user-1", "user-2"] }),
        "owner@example.com",
        grantsDocument({ users: ["user-1"] }),
      ),
    ).toEqual([]);
  });

  it("refuses malformed addresses and domains", () => {
    const refusals = refusalsOf(
      grantsDocument({
        emails: [
          "a@b@example.com",
          "no-domain@",
          "@example.com",
          "spaced out@example.com",
          "a@localhost",
        ],
        email_domains: [
          "example",
          "-bad.org",
          "bad-.org",
          "example.c",
          "under_score.org",
        ],
      }),
    );

    expect(refusals.map((refusal) => refusal.value)).toEqual([
      "a@b@example.com",
      "no-domain@",
      "@example.com",
      "spaced out@example.com",
      "a@localhost",
      "example",
      "-bad.org",
      "bad-.org",
      "example.c",
      "under_score.org",
    ]);
  });

  it("accepts ordinary addresses and domains", () => {
    expect(
      refusalsOf(
        grantsDocument({
          emails: ["first.last+tag@sub.example.co.uk", "a@b.io"],
          email_domains: ["sub.example.co.uk"],
        }),
        "owner@sub.example.co.uk",
      ),
    ).toEqual([]);
  });

  it("never refuses an entry the document already carries", () => {
    // A stored entry is in force: sending it again in a whole-document save
    // must not refuse the save, or one bad stored entry would block every
    // later edit.
    const stored = grantsDocument({
      emails: ["owner@example.com", "not-an-address"],
      email_domains: ["gmail.com", "partner.org"],
    });
    const document = grantsDocument({
      emails: ["Owner@Example.com ", "not-an-address", "friend@example.com"],
      email_domains: ["gmail.com", "partner.org", "example.com"],
    });

    expect(refusalsOf(document, "owner@example.com", stored)).toEqual([]);
  });

  it("refuses a new copy of an entry the document already carries", () => {
    const refusals = refusalsOf(
      grantsDocument({ emails: ["owner@example.com", "OWNER@example.com"] }),
      "owner@example.com",
      grantsDocument({ emails: ["owner@example.com"] }),
    );

    expect(valuesAndMessages(refusals)).toEqual([
      ["OWNER@example.com", "owner@example.com is already granted here."],
    ]);
  });

  it("holds a stored entry in force only in the list that holds it", () => {
    // Widening a grant from one app to the whole workspace is a new grant.
    const refusals = refusalsOf(
      grantsDocument(
        { email_domains: ["gmail.com"] },
        { notes: { email_domains: ["gmail.com"] } },
      ),
      "owner@example.com",
      grantsDocument({}, { notes: { email_domains: ["gmail.com"] } }),
    );

    expect(refusals.map((refusal) => [refusal.scope, refusal.value])).toEqual([
      ["workspace", "gmail.com"],
    ]);
  });

  it("judges an app whose name every object has a member of like any other", () => {
    const refusals = refusalsOf(
      grantsDocument({}, { constructor: { email_domains: ["gmail.com"] } }),
    );

    expect(refusals.map((refusal) => [refusal.scope, refusal.value])).toEqual([
      ["constructor", "gmail.com"],
    ]);
  });

  it("reads a domain written with a leading at sign", () => {
    const refusals = refusalsOf(
      grantsDocument({
        email_domains: ["@example.com", "example.com", "@gmail.com"],
      }),
    );

    expect(valuesAndMessages(refusals)).toEqual([
      ["example.com", "example.com is already granted here."],
      [
        "@gmail.com",
        "gmail.com cannot be granted permissions because it is a public email provider.",
      ],
    ]);
  });

  it("accepts internationalized labels", () => {
    expect(
      refusalsOf(
        grantsDocument({
          emails: ["私@例え.テスト"],
          email_domains: ["Müller-KG.example"],
        }),
        "owner@müller-kg.example",
      ),
    ).toEqual([]);
  });

  it("refuses a domain other than the granter's own", () => {
    const refusals = refusalsOf(
      grantsDocument(
        { email_domains: ["partner.org"] },
        { notes: { email_domains: ["example.com", "sub.example.com"] } },
      ),
    );

    expect(
      refusals.map((refusal) => [refusal.scope, refusal.value, refusal.message]),
    ).toEqual([
      [
        "workspace",
        "partner.org",
        "partner.org is not your domain; you can only share with everyone at example.com.",
      ],
      [
        "notes",
        "sub.example.com",
        "sub.example.com is not your domain; you can only share with everyone at example.com.",
      ],
    ]);
  });

  it("tells a granter at a public provider that no domain can be granted", () => {
    const refusals = refusalsOf(
      grantsDocument({ email_domains: ["partner.org", "gmail.com"] }),
      "owner@gmail.com",
    );

    expect(valuesAndMessages(refusals)).toEqual([
      [
        "partner.org",
        "partner.org cannot be granted: domain grants need an account at a non-public email domain, and yours is at a public provider.",
      ],
      [
        "gmail.com",
        "gmail.com cannot be granted permissions because it is a public email provider.",
      ],
    ]);
  });
});

describe("the domain a granter may grant", () => {
  it("is the lowercased domain of the granter's address", () => {
    expect(grantableEmailDomain("Owner@Example.COM", PUBLIC_EMAIL_DOMAINS)).toBe(
      "example.com",
    );
  });

  it("is none for an address at a public provider", () => {
    expect(grantableEmailDomain("owner@gmail.com", PUBLIC_EMAIL_DOMAINS)).toBe(
      "",
    );
  });
});

describe("the form a grants document is stored in", () => {
  it("is the form the rules compared", () => {
    // A user id is opaque, so it is only trimmed: lowercasing it would name nobody.
    const normalized = normalizedGrantsDocument(
      grantsDocument(
        {
          users: [" user-1 "],
          emails: [" Friend@Example.COM "],
          email_domains: ["@Partner.ORG", "MÜLLER-kg.example"],
        },
        { notes: { emails: ["Carol@Example.com"] } },
      ),
    );

    expect(normalized.workspace.emails).toEqual(["friend@example.com"]);
    expect(normalized.workspace.email_domains).toEqual([
      "partner.org",
      "müller-kg.example",
    ]);
    expect(normalized.workspace.users).toEqual(["user-1"]);
    expect(normalized.services["notes"].emails).toEqual(["carol@example.com"]);
  });
});
