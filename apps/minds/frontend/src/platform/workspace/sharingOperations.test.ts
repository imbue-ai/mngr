import { describe, expect, it } from "vitest";
import type { MachineSharingResponse } from "../../models/workspaceOptions";
import {
  connectorRefusalResponse,
  forwardedResponse,
  settle,
} from "../../testing";
import { createConnectorSharedMethods } from "../connector/shared";
import type { ClientResult, Fetcher } from "../result";
import { NEWER_WORKSPACE_SENTENCE, createWorkspaceRoutes } from "./routes";
import {
  SHARED_HOST_ID as HOST,
  SHARING_OWNER_ID as OWNER,
  connectorShare,
  grantList,
  grantsPushed,
  sharingStatus,
  sharingSubject,
} from "./sharing.testing";
import { IDENTITY_KEPT_MS, createSharingOperations } from "./sharingOperations";

const STATUS = "workspace GET /api/workspace/status";
const READ = "workspace GET /api/workspace/sharing";
const WRITE = "workspace PUT /api/workspace/sharing/grants";
const SHARE_STATUS = `connector GET /shares/${HOST}/status`;
const PUSH = `connector PUT /shares/${HOST}/grants`;

const SUBJECT = sharingSubject();

type Answers = Record<string, () => Response | Promise<Response>>;

interface Sent {
  line: string;
  body: unknown;
}

function sharingState(extra: Record<string, unknown> = {}): Response {
  return forwardedResponse({
    is_shared: true,
    grants: { workspace: grantList(), services: {} },
    grants_error: "",
    shareable_apps: [
      { name: "web", label: "web-r4nd", display_name: "Web", is_system: false },
      { name: "docs", label: "docs-r4nd", display_name: "", is_system: true },
    ],
    ...extra,
  });
}

const CAROL = {
  user_id: "user-2",
  email: "carol@example.com",
  display_name: "Carol",
  profile_picture_url: null,
};

/** The sharing operations over one recording server for the workspace's shell
 * and one for the connector: every request is recorded as "who METHOD path",
 * and answered by the entry of that name. A request with no entry got no
 * answer. */
function harness(answers: Answers, clock: { now: number } = { now: 0 }) {
  const sent: Sent[] = [];
  const serverOf =
    (who: string): Fetcher =>
    async (path, init) => {
      const line = `${who} ${init?.method ?? "GET"} ${path.split("?")[0]}`;
      sent.push({
        line,
        body:
          typeof init?.body === "string" && init.body !== ""
            ? JSON.parse(init.body)
            : null,
      });
      const answer = answers[line];
      if (answer === undefined) throw new Error(`no answer for ${line}`);
      return answer();
    };
  const routes = createWorkspaceRoutes(
    () => serverOf("workspace"),
    () => null,
    "UPDATE_APP",
    () => clock.now,
  );
  const connector = createConnectorSharedMethods(serverOf("connector"));
  const accountsAsked: string[] = [];
  const operations = createSharingOperations(
    routes,
    (accountId) => {
      accountsAsked.push(accountId);
      return connector;
    },
    () => clock.now,
  );
  return {
    operations,
    sent,
    accountsAsked,
    lines: () => sent.map((request) => request.line),
    bodyOf: (line: string) =>
      sent.filter((request) => request.line === line).at(-1)?.body,
  };
}

function documentOf(
  result: ClientResult<MachineSharingResponse>,
): MachineSharingResponse {
  if (!result.ok)
    throw new Error(`expected a document, got ${JSON.stringify(result)}`);
  return result.body;
}

function failureOf(result: ClientResult<MachineSharingResponse>): {
  status: number;
  body: Record<string, unknown>;
} {
  if (result.ok) throw new Error("expected a failure, got a document");
  return {
    status: result.status,
    body: result.body as Record<string, unknown>,
  };
}

describe("reading a workspace's sharing", () => {
  it("tells the connector the grants of a shared workspace and answers what it said", async () => {
    const { operations, lines, bodyOf, accountsAsked } = harness({
      [STATUS]: sharingStatus,
      [READ]: () =>
        sharingState({
          grants: {
            workspace: grantList({
              users: ["user-2"],
              emails: ["friend@example.com"],
            }),
            services: { web: grantList({ emails: ["dev@example.com"] }) },
          },
        }),
      [PUSH]: () =>
        grantsPushed({
          identities: [CAROL],
          outcomes: [
            {
              kind: "email",
              value: "friend@example.com",
              app: "system_interface",
              outcome: "invited",
              invited_at: "2026-11-02T00:00:00+00:00",
              joined_at: null,
              last_visited_at: null,
            },
          ],
        }),
    });

    const document = documentOf(await operations.read(SUBJECT));

    expect(lines()).toEqual([STATUS, READ, PUSH]);
    expect(accountsAsked).toEqual([OWNER]);
    expect(bodyOf(PUSH)).toEqual({
      workspace: grantList({
        users: ["user-2"],
        emails: ["friend@example.com"],
      }),
      services: { web: grantList({ emails: ["dev@example.com"] }) },
      workspace_name: "Alpha",
      targets: {
        system_interface: { label: "shell-r4nd", display_name: "Alpha" },
        web: { label: "web-r4nd", display_name: "Web" },
        docs: { label: "docs-r4nd", display_name: "docs" },
      },
    });
    expect(document).toMatchObject({
      host_id: HOST,
      enabled: true,
      url: "https://m.relay.example/",
      workspace_domain: "m.relay.example",
      cert_not_after: "2027-01-01T00:00:00+00:00",
      last_tunnel_login_at: "2026-11-01T00:00:00+00:00",
      service_labels: {
        web: "web-r4nd",
        docs: "docs-r4nd",
        system_interface: "shell-r4nd",
      },
      identities: { "user-2": CAROL },
      grants_synced: true,
      publication_unknown_reason: null,
    });
    expect(document.grants?.workspace.users).toEqual(["user-2"]);
    expect(document.invitation_outcomes).toHaveLength(1);
    expect(document.needs_reshare).toBeUndefined();
    // The apps that can be shared are the workspace's own list.
    expect(document.shareable_apps).toEqual([
      { name: "web", label: "web-r4nd", display_name: "Web", is_system: false },
      { name: "docs", label: "docs-r4nd", display_name: "", is_system: true },
    ]);
  });

  it("names no targets while an app, or the shell, still has no label", async () => {
    const withoutAppLabel = harness({
      [STATUS]: sharingStatus,
      [READ]: () =>
        sharingState({
          shareable_apps: [
            { name: "web", label: "", display_name: "Web", is_system: false },
          ],
        }),
      [PUSH]: grantsPushed,
    });
    await withoutAppLabel.operations.read(SUBJECT);
    expect(withoutAppLabel.bodyOf(PUSH)).not.toHaveProperty("targets");

    const withoutShellLabel = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [PUSH]: grantsPushed,
    });
    const document = documentOf(
      await withoutShellLabel.operations.read({ ...SUBJECT, shellLabel: "" }),
    );
    expect(withoutShellLabel.bodyOf(PUSH)).not.toHaveProperty("targets");
    // The share names the label the shell is entered at, which the workspace does not.
    expect(document.service_labels?.system_interface).toBe("shell-r4nd");
  });

  it("takes a name kept for a workspace's own coordinates as no app of it", async () => {
    const { operations, bodyOf } = harness({
      [STATUS]: sharingStatus,
      [READ]: () =>
        sharingState({
          shareable_apps: [
            {
              name: "web",
              label: "web-r4nd",
              display_name: "Web",
              is_system: false,
            },
            { name: "agent-x", label: "", display_name: "", is_system: false },
            {
              name: "host-y",
              label: "host-r4nd",
              display_name: "",
              is_system: false,
            },
          ],
        }),
      [PUSH]: grantsPushed,
    });

    const document = documentOf(await operations.read(SUBJECT));

    expect((bodyOf(PUSH) as { targets: object }).targets).toEqual({
      system_interface: { label: "shell-r4nd", display_name: "Alpha" },
      web: { label: "web-r4nd", display_name: "Web" },
    });
    expect(document.shareable_apps?.map((app) => app.name)).toEqual(["web"]);
    expect(document.service_labels).toEqual({
      web: "web-r4nd",
      system_interface: "shell-r4nd",
    });
  });

  it("keeps the label and the target of an app, whatever its name", async () => {
    const { operations, bodyOf } = harness({
      [STATUS]: sharingStatus,
      [READ]: () =>
        sharingState({
          shareable_apps: [
            {
              name: "__proto__",
              label: "proto-r4nd",
              display_name: "",
              is_system: false,
            },
          ],
        }),
      [PUSH]: grantsPushed,
    });

    const document = documentOf(await operations.read(SUBJECT));

    expect(
      Object.entries((bodyOf(PUSH) as { targets: object }).targets),
    ).toEqual([
      ["system_interface", { label: "shell-r4nd", display_name: "Alpha" }],
      ["__proto__", { label: "proto-r4nd", display_name: "__proto__" }],
    ]);
    expect(Object.entries(document.service_labels ?? {})).toEqual([
      ["__proto__", "proto-r4nd"],
      ["system_interface", "shell-r4nd"],
    ]);
  });

  it("names no targets, and no list of apps, for a workspace whose answer lists none", async () => {
    const { operations, bodyOf } = harness({
      [STATUS]: sharingStatus,
      [READ]: () => sharingState({ shareable_apps: undefined }),
      [PUSH]: grantsPushed,
    });

    const document = documentOf(await operations.read(SUBJECT));

    // The connector replaces its targets with the set it is sent, and nothing
    // says which apps this workspace has.
    expect(bodyOf(PUSH)).not.toHaveProperty("targets");
    expect(document.shareable_apps).toBeUndefined();
    expect(document.service_labels).toEqual({ system_interface: "shell-r4nd" });
  });

  it("asks the connector for the share of a workspace that holds no share materials, and sends it nothing", async () => {
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: () => sharingState({ is_shared: false }),
      [SHARE_STATUS]: () => forwardedResponse({ detail: "not found" }, 404),
    });

    const document = documentOf(await operations.read(SUBJECT));

    expect(lines()).toEqual([STATUS, READ, SHARE_STATUS]);
    expect(document).toMatchObject({
      enabled: false,
      url: null,
      grants_synced: null,
      invitation_outcomes: null,
      publication_unknown_reason: null,
    });
  });

  it("still tells the connector the grants of a share whose materials are gone", async () => {
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: () => sharingState({ is_shared: false }),
      [SHARE_STATUS]: () => forwardedResponse(connectorShare()),
      [PUSH]: grantsPushed,
    });

    const document = documentOf(await operations.read(SUBJECT));

    expect(lines()).toEqual([STATUS, READ, SHARE_STATUS, PUSH]);
    expect(document.enabled).toBe(true);
    expect(document.grants_synced).toBe(true);
  });

  it("reads an inactive share as none", async () => {
    const { operations } = harness({
      [STATUS]: sharingStatus,
      [READ]: () => sharingState({ is_shared: false }),
      [SHARE_STATUS]: () =>
        forwardedResponse(connectorShare({ state: "inactive" })),
    });

    expect(documentOf(await operations.read(SUBJECT)).enabled).toBe(false);
  });

  it("looks up each granted account of an unshared workspace once, and keeps what it learned", async () => {
    const clock = { now: 0 };
    const { operations, lines } = harness(
      {
        [STATUS]: sharingStatus,
        [READ]: () =>
          sharingState({
            is_shared: false,
            grants: {
              workspace: grantList({ users: ["user-2", "user-9"] }),
              services: { web: grantList({ users: ["user-2"] }) },
            },
          }),
        [SHARE_STATUS]: () => forwardedResponse({ detail: "not found" }, 404),
        "connector GET /users/user-2": () => forwardedResponse(CAROL),
        "connector GET /users/user-9": () =>
          forwardedResponse({ detail: "no such user" }, 404),
      },
      clock,
    );

    const first = documentOf(await operations.read(SUBJECT));
    // An account the connector does not know is left out: its row shows the id.
    expect(first.identities).toEqual({ "user-2": CAROL });
    const lookupsOf = (userId: string): number =>
      lines().filter((line) => line === `connector GET /users/${userId}`)
        .length;
    expect(lookupsOf("user-2")).toBe(1);

    await operations.read(SUBJECT);
    expect(lookupsOf("user-2")).toBe(1);

    clock.now = IDENTITY_KEPT_MS;
    await operations.read(SUBJECT);
    expect(lookupsOf("user-2")).toBe(2);
  });

  it("leaves out an account nobody answers for, whatever its id", async () => {
    const { operations } = harness({
      [STATUS]: sharingStatus,
      [READ]: () =>
        sharingState({
          is_shared: false,
          grants: {
            workspace: grantList({ users: ["toString"] }),
            services: {},
          },
        }),
      [SHARE_STATUS]: () => forwardedResponse({ detail: "not found" }, 404),
      "connector GET /users/toString": () =>
        forwardedResponse({ detail: "no such user" }, 404),
    });

    expect(documentOf(await operations.read(SUBJECT)).identities).toEqual({});
  });

  it.each(["../account", "..", ".", "users/user-2", ""])(
    "asks the connector for no account whose id (%j) is not one segment of a path",
    async (userId) => {
      const { operations, lines } = harness({
        [STATUS]: sharingStatus,
        [READ]: () =>
          sharingState({
            is_shared: false,
            grants: {
              workspace: grantList({ users: [userId, "user-2"] }),
              services: {},
            },
          }),
        [SHARE_STATUS]: () => forwardedResponse({ detail: "not found" }, 404),
        "connector GET /users/user-2": () => forwardedResponse(CAROL),
      });

      const document = documentOf(await operations.read(SUBJECT));

      expect(document.identities).toEqual({ "user-2": CAROL });
      expect(
        lines().filter((line) => line.startsWith("connector GET /users/")),
      ).toEqual(["connector GET /users/user-2"]);
    },
  );

  it("reports grants the connector did not take as not sent, and reads the share by itself", async () => {
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [PUSH]: () => forwardedResponse({ detail: "boom" }, 500),
      [SHARE_STATUS]: () => forwardedResponse(connectorShare()),
    });

    const document = documentOf(await operations.read(SUBJECT));

    expect(lines()).toEqual([STATUS, READ, PUSH, SHARE_STATUS]);
    expect(document.enabled).toBe(true);
    expect(document.grants_synced).toBe(false);
    expect(document.invitation_outcomes).toBeNull();
  });

  it("says the share is not known when the connector cannot be read", async () => {
    const { operations } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [PUSH]: () => forwardedResponse({ detail: "boom" }, 500),
      [SHARE_STATUS]: () => forwardedResponse({ detail: "boom" }, 500),
    });

    const document = documentOf(await operations.read(SUBJECT));

    expect(document.enabled).toBe(false);
    expect(document.publication_unknown_reason).toBe("UNREADABLE");
    // The grants were read: only the share is in doubt.
    expect(document.grants).not.toBeNull();
  });

  it("says the owner is signed out when the account has no session to ask with", async () => {
    const backendsOwn = (): Response =>
      new Response(
        JSON.stringify({ error: "not signed in", code: "UNKNOWN_ACCOUNT" }),
        { status: 404 },
      );
    const { operations } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [PUSH]: backendsOwn,
      [SHARE_STATUS]: backendsOwn,
    });

    expect(
      documentOf(await operations.read(SUBJECT)).publication_unknown_reason,
    ).toBe("OWNER_SIGNED_OUT");
  });

  it("reads a workspace the connector says has no address as unshared", async () => {
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [PUSH]: () => connectorRefusalResponse("not_published"),
    });

    const document = documentOf(await operations.read(SUBJECT));

    expect(lines()).toEqual([STATUS, READ, PUSH]);
    expect(document.enabled).toBe(false);
    expect(document.grants_synced).toBeNull();
    expect(document.publication_unknown_reason).toBeNull();
  });

  it("fails when the connector refuses entries the workspace already holds", async () => {
    const { operations } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [PUSH]: () =>
        connectorRefusalResponse("grants_refused", {
          refusals: [
            {
              scope: "workspace",
              kind: "email_domain",
              value: "gmail.com",
              message: "gmail.com cannot be granted.",
            },
          ],
        }),
    });

    expect(failureOf(await operations.read(SUBJECT)).body).toEqual({
      error: "gmail.com cannot be granted.",
      reason: "GRANTS_REFUSED",
    });
  });

  it("flags a share left on an address its tier has moved away from", async () => {
    const { operations } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [PUSH]: () =>
        grantsPushed({ share: connectorShare({ needs_reshare: true }) }),
    });

    expect(documentOf(await operations.read(SUBJECT)).needs_reshare).toBe(true);
  });

  it("answers grants that are not known, and the connector's share, for a workspace that cannot be asked", async () => {
    const { operations, lines } = harness({
      [SHARE_STATUS]: () => forwardedResponse(connectorShare()),
    });

    const document = documentOf(await operations.read(SUBJECT));

    expect(lines()).toEqual([STATUS, SHARE_STATUS]);
    // Null and not empty: a workspace that was not read is not one that grants nobody.
    expect(document.grants).toBeNull();
    expect(document.enabled).toBe(true);
    expect(document.service_labels).toEqual({ system_interface: "shell-r4nd" });
    // Nothing says which apps the workspace has, which is not that it has none.
    expect(document.shareable_apps).toBeUndefined();
  });

  it("asks the connector nothing about a workspace whose machine is not known", async () => {
    const { operations, lines, accountsAsked } = harness({});
    const unknown = { ...SUBJECT, hostId: "" };
    const expected = {
      status: 404,
      body: {
        error: `Unknown workspace ${SUBJECT.workspaceId}`,
        reason: "WORKSPACE_UNKNOWN",
      },
    };

    expect(failureOf(await operations.read(unknown))).toEqual(expected);
    expect(failureOf(await operations.readUnreached(unknown))).toEqual(
      expected,
    );
    expect(failureOf(await operations.readLocal(unknown))).toEqual(expected);
    expect(failureOf(operations.readLocalUnreached(unknown))).toEqual(expected);
    expect(
      failureOf(
        await operations.saveGrants(
          unknown,
          {
            workspace: grantList({ emails: ["friend@example.com"] }),
            services: {},
          },
          null,
        ),
      ),
    ).toEqual(expected);
    expect(lines()).toEqual([]);
    expect(accountsAsked).toEqual([]);
  });

  it("answers grants that are not known when the workspace cannot read its own", async () => {
    const { operations } = harness({
      [STATUS]: sharingStatus,
      [READ]: () => sharingState({ grants: null, grants_error: "UNREADABLE" }),
      [SHARE_STATUS]: () => forwardedResponse(connectorShare()),
    });

    expect(documentOf(await operations.read(SUBJECT)).grants).toBeNull();
  });

  it("reads a workspace with no grants document as granting nobody", async () => {
    const { operations } = harness({
      [STATUS]: sharingStatus,
      [READ]: () => sharingState({ grants: null }),
      [PUSH]: grantsPushed,
    });

    expect(documentOf(await operations.read(SUBJECT)).grants).toEqual({
      workspace: grantList(),
      services: {},
    });
  });

  it("asks the connector nothing for a workspace no signed-in account shares", async () => {
    const { operations, lines, accountsAsked } = harness({
      [STATUS]: sharingStatus,
      [READ]: () =>
        sharingState({
          grants: {
            workspace: grantList({ emails: ["friend@example.com"] }),
            services: {},
          },
        }),
    });

    const unshared = documentOf(
      await operations.read({ ...SUBJECT, ownerAccountId: null }),
    );
    const unknown = documentOf(
      await operations.read({
        ...SUBJECT,
        ownerAccountId: null,
        ownerAbsence: "OWNER_SIGNED_OUT",
      }),
    );

    expect(lines()).toEqual([STATUS, READ, READ]);
    expect(accountsAsked).toEqual([]);
    expect(unshared.grants?.workspace.emails).toEqual(["friend@example.com"]);
    expect(unshared.enabled).toBe(false);
    expect(unshared.publication_unknown_reason).toBeNull();
    expect(unknown.publication_unknown_reason).toBe("OWNER_SIGNED_OUT");
  });

  it("refuses a workspace on a template this build is too old for, and sends it nothing more", async () => {
    const { operations, lines } = harness({
      [STATUS]: () => sharingStatus({ compatibility: 2 }),
    });

    const failure = failureOf(await operations.read(SUBJECT));

    expect(lines()).toEqual([STATUS]);
    expect(failure).toEqual({
      status: 409,
      body: {
        error: NEWER_WORKSPACE_SENTENCE,
        code: "NEWER_WORKSPACE",
        remedy: "UPDATE_APP",
        reason: "NEWER_WORKSPACE",
      },
    });
  });

  it("says a workspace that serves no sharing route is too old", async () => {
    const { operations, lines } = harness({
      [STATUS]: () => sharingStatus({ operations: [] }),
    });

    const failure = failureOf(await operations.read(SUBJECT));

    expect(lines()).toEqual([STATUS]);
    expect(failure.body.reason).toBe("WORKSPACE_TOO_OLD");
  });
});

describe("reading a workspace's sharing without the connector", () => {
  it("answers what the workspace holds, marked as waiting on the connector", async () => {
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: () =>
        sharingState({
          grants: {
            workspace: grantList({ users: ["user-2"] }),
            services: {},
          },
        }),
    });

    const document = documentOf(await operations.readLocal(SUBJECT));

    expect(lines()).toEqual([STATUS, READ]);
    expect(document).toMatchObject({
      enabled: true,
      url: null,
      is_connector_pending: true,
      identities: {},
      grants_synced: null,
    });
    expect(document.grants?.workspace.users).toEqual(["user-2"]);
  });

  it("builds the link from the domain the connector last named, and names who it already learned of", async () => {
    const { operations } = harness({
      [STATUS]: sharingStatus,
      [READ]: () =>
        sharingState({
          grants: {
            workspace: grantList({ users: ["user-2"] }),
            services: {},
          },
        }),
      [PUSH]: () => grantsPushed({ identities: [CAROL] }),
    });
    await operations.read(SUBJECT);

    const document = documentOf(await operations.readLocal(SUBJECT));

    expect(document.url).toBe("https://m.relay.example/");
    expect(document.identities).toEqual({ "user-2": CAROL });
  });

  it("answers grants that are not known for a workspace that cannot be asked", async () => {
    const { operations } = harness({});

    const document = documentOf(await operations.readLocal(SUBJECT));

    expect(document.grants).toBeNull();
    expect(document.is_connector_pending).toBe(true);
  });
});

describe("saving a workspace's grants", () => {
  const FRIEND = {
    workspace: grantList({ emails: [" Friend@Example.com "] }),
    services: {},
  };
  /** The workspace's answer to a write of `FRIEND`: what it stored. */
  const friendStored = (): Response =>
    forwardedResponse({
      grants: {
        workspace: grantList({ emails: ["friend@example.com"] }),
        services: {},
      },
    });

  it("checks the new entries, resolves the accounts, writes the workspace, then tells the connector", async () => {
    const { operations, lines, bodyOf } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      "connector GET /users/user-2": () => forwardedResponse(CAROL),
      [WRITE]: () =>
        forwardedResponse({
          grants: {
            workspace: grantList({
              users: ["user-2"],
              emails: ["friend@example.com"],
            }),
            services: {},
          },
        }),
      [PUSH]: () => grantsPushed({ identities: [CAROL] }),
    });

    const document = documentOf(
      await operations.saveGrants(
        SUBJECT,
        {
          workspace: grantList({
            users: [" user-2 "],
            emails: [" Friend@Example.com "],
          }),
          services: {},
        },
        null,
      ),
    );

    expect(lines()).toEqual([
      STATUS,
      READ,
      "connector GET /users/user-2",
      WRITE,
      PUSH,
    ]);
    // The workspace is written the form the rules compared, with what is
    // known of each granted account beside it.
    expect(bodyOf(WRITE)).toEqual({
      grants: {
        workspace: grantList({
          users: ["user-2"],
          emails: ["friend@example.com"],
        }),
        services: {},
      },
      identities: {
        "user-2": { email: "carol@example.com", display_name: "Carol" },
      },
    });
    // The connector is told what the workspace stored.
    expect(bodyOf(PUSH)).toMatchObject({
      workspace: grantList({
        users: ["user-2"],
        emails: ["friend@example.com"],
      }),
    });
    expect(document).toMatchObject({
      enabled: true,
      grants_synced: true,
      identities: { "user-2": CAROL },
    });
    expect(document.grants?.workspace.emails).toEqual(["friend@example.com"]);
  });

  it("writes the workspace the name it last read of an account the connector no longer answers for", async () => {
    const clock = { now: 0 };
    const UNAVAILABLE = () => forwardedResponse({ detail: "unavailable" }, 500);
    const carols = [() => forwardedResponse(CAROL)];
    const granted = {
      workspace: grantList({ users: ["user-2"] }),
      services: {},
    };
    const { operations, lines, bodyOf } = harness(
      {
        [STATUS]: sharingStatus,
        // Unshared, so each read and save looks the account up itself.
        [READ]: () => sharingState({ is_shared: false, grants: granted }),
        [SHARE_STATUS]: () => forwardedResponse({ detail: "not found" }, 404),
        "connector GET /users/user-2": () => (carols.shift() ?? UNAVAILABLE)(),
        [WRITE]: () => forwardedResponse({ grants: granted }),
      },
      clock,
    );
    expect(documentOf(await operations.read(SUBJECT)).identities).toEqual({
      "user-2": CAROL,
    });

    // Long enough after for the record read then to be asked for again.
    clock.now = IDENTITY_KEPT_MS;
    await operations.saveGrants(SUBJECT, granted, null);

    expect(
      lines().filter((line) => line === "connector GET /users/user-2"),
    ).toHaveLength(2);
    expect(bodyOf(WRITE)).toMatchObject({
      identities: {
        "user-2": { email: "carol@example.com", display_name: "Carol" },
      },
    });
  });

  it("refuses a new entry the rules forbid, and writes nothing", async () => {
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
    });

    const failure = failureOf(
      await operations.saveGrants(
        SUBJECT,
        {
          workspace: grantList({
            emails: ["owner@example.com"],
            email_domains: ["gmail.com"],
          }),
          services: {},
        },
        null,
      ),
    );

    expect(lines()).toEqual([STATUS, READ]);
    expect(failure).toEqual({
      status: 400,
      body: {
        error: "grant_refused",
        refusals: [
          {
            scope: "workspace",
            kind: "email",
            value: "owner@example.com",
            message: "owner@example.com is your own address.",
          },
          {
            scope: "workspace",
            kind: "email_domain",
            value: "gmail.com",
            message:
              "gmail.com cannot be granted permissions because it is a public email provider.",
          },
        ],
      },
    });
  });

  it("never refuses an entry the workspace already holds", async () => {
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: () =>
        sharingState({
          is_shared: false,
          grants: {
            workspace: grantList({ email_domains: ["gmail.com"] }),
            services: {},
          },
        }),
      [WRITE]: () =>
        forwardedResponse({
          grants: {
            workspace: grantList({ email_domains: ["gmail.com"] }),
            services: {},
          },
        }),
    });

    const result = await operations.saveGrants(
      SUBJECT,
      {
        workspace: grantList({ email_domains: ["gmail.com"] }),
        services: {},
      },
      null,
    );

    expect(result.ok).toBe(true);
    expect(lines()).toEqual([STATUS, READ, WRITE]);
  });

  it("tells the connector nothing of a workspace with no address on the web", async () => {
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: () => sharingState({ is_shared: false }),
      [WRITE]: friendStored,
    });

    const document = documentOf(
      await operations.saveGrants(SUBJECT, FRIEND, null),
    );

    expect(lines()).toEqual([STATUS, READ, WRITE]);
    expect(document.enabled).toBe(false);
    expect(document.grants_synced).toBeNull();
    expect(document.grants?.workspace.emails).toEqual(["friend@example.com"]);
  });

  it("answers a save whose push the connector says has no address as stored, with nothing out of step", async () => {
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [WRITE]: friendStored,
      [PUSH]: () => connectorRefusalResponse("not_published"),
    });

    const document = documentOf(
      await operations.saveGrants(SUBJECT, FRIEND, null),
    );

    // The share's status is not read: the connector has said there is none.
    expect(lines()).toEqual([STATUS, READ, WRITE, PUSH]);
    expect(document.enabled).toBe(false);
    expect(document.grants_synced).toBeNull();
    expect(document.grants?.workspace.emails).toEqual(["friend@example.com"]);
  });

  it("reports a save that reached the workspace and not the connector, and sends both again on the next save", async () => {
    let isConnectorDown = true;
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [WRITE]: friendStored,
      [PUSH]: () =>
        isConnectorDown
          ? forwardedResponse({ detail: "boom" }, 500)
          : grantsPushed(),
      [SHARE_STATUS]: () => forwardedResponse(connectorShare()),
    });

    const first = documentOf(
      await operations.saveGrants(SUBJECT, FRIEND, null),
    );

    expect(lines()).toEqual([STATUS, READ, WRITE, PUSH, SHARE_STATUS]);
    expect(first.grants_synced).toBe(false);
    expect(first.enabled).toBe(true);

    isConnectorDown = false;
    const second = documentOf(
      await operations.saveGrants(SUBJECT, FRIEND, null),
    );

    expect(lines().slice(5)).toEqual([READ, WRITE, PUSH]);
    expect(second.grants_synced).toBe(true);
  });

  it("starts a save only once the read of the same workspace before it has ended", async () => {
    const OTHER_HOST = "host-" + "b".repeat(32);
    const OTHER_PUSH = `connector PUT /shares/${OTHER_HOST}/grants`;
    let answerHeldPush: (response: Response) => void = () => undefined;
    let isPushHeld = true;
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [WRITE]: friendStored,
      [PUSH]: () =>
        isPushHeld
          ? new Promise<Response>((resolve) => {
              answerHeldPush = resolve;
            })
          : grantsPushed(),
      [OTHER_PUSH]: grantsPushed,
    });

    const reading = operations.read(SUBJECT);
    const saving = operations.saveGrants(SUBJECT, FRIEND, null);
    await settle();
    expect(lines()).toEqual([STATUS, READ, PUSH]);

    // Another workspace's machine waits on nothing of this one's.
    await operations.read({
      ...SUBJECT,
      workspaceId: "agent-" + "d".repeat(32),
      hostId: OTHER_HOST,
    });
    expect(lines().slice(3)).toEqual([STATUS, READ, OTHER_PUSH]);

    isPushHeld = false;
    answerHeldPush(grantsPushed());
    await reading;
    const saved = documentOf(await saving);

    expect(lines().slice(6)).toEqual([READ, WRITE, PUSH]);
    expect(saved.grants_synced).toBe(true);
  });

  it("fails a save whose grants the connector did not take when the share cannot be read either", async () => {
    const { operations } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [WRITE]: () =>
        forwardedResponse({ grants: { workspace: grantList(), services: {} } }),
      [PUSH]: () => forwardedResponse({ detail: "boom" }, 500),
      [SHARE_STATUS]: () => forwardedResponse({ detail: "boom" }, 500),
    });

    expect(
      failureOf(await operations.saveGrants(SUBJECT, FRIEND, null)),
    ).toEqual({
      status: 502,
      body: {
        error: "Could not read the workspace's sharing status: boom",
        reason: "CONNECTOR_FAILED",
      },
    });
  });

  it("names the entries the connector refuses, which stays the authority, and the grants the workspace stored before it did", async () => {
    const refusals = [
      {
        scope: "workspace",
        kind: "email_domain",
        value: "partner.org",
        message: "partner.org is not your domain.",
      },
    ];
    const { operations } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [WRITE]: friendStored,
      [PUSH]: () => connectorRefusalResponse("grants_refused", { refusals }),
    });

    expect(
      failureOf(await operations.saveGrants(SUBJECT, FRIEND, null)),
    ).toEqual({
      status: 400,
      body: {
        error: "grant_refused",
        refusals,
        grants: {
          workspace: grantList({ emails: ["friend@example.com"] }),
          services: {},
        },
      },
    });
  });

  it("names the entries the workspace refuses for their shape", async () => {
    const refusals = [
      {
        scope: "workspace",
        kind: "email",
        value: "friend@example.com",
        message: "friend@example.com is already granted here.",
      },
    ];
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [WRITE]: () =>
        forwardedResponse(
          { detail: "refused", code: "INVALID_GRANTS", refusals },
          400,
        ),
    });

    const failure = failureOf(
      await operations.saveGrants(SUBJECT, FRIEND, null),
    );

    expect(lines()).toEqual([STATUS, READ, WRITE]);
    expect(failure).toEqual({
      status: 400,
      body: { error: "grant_refused", refusals },
    });
  });

  it("says the write failed when the workspace did not take it", async () => {
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: sharingState,
      [WRITE]: () =>
        forwardedResponse(
          {
            detail: "The grants could not be written: disk full",
            code: "WRITE_FAILED",
          },
          500,
        ),
    });

    const failure = failureOf(
      await operations.saveGrants(SUBJECT, FRIEND, null),
    );

    expect(lines()).toEqual([STATUS, READ, WRITE]);
    expect(failure.body).toEqual({
      error:
        "Could not write this workspace's grants: The grants could not be written: disk full",
      reason: "WRITE_FAILED",
    });
  });

  it("writes nothing to a workspace it cannot ask what it holds", async () => {
    const { operations, lines } = harness({ [STATUS]: sharingStatus });

    const failure = failureOf(
      await operations.saveGrants(SUBJECT, FRIEND, null),
    );

    expect(lines()).toEqual([STATUS, READ]);
    expect(failure.body.reason).toBe("WORKSPACE_UNREACHABLE");
  });

  it("writes nothing over grants the workspace cannot read", async () => {
    const { operations, lines } = harness({
      [STATUS]: sharingStatus,
      [READ]: () => sharingState({ grants: null, grants_error: "UNREADABLE" }),
    });

    const failure = failureOf(
      await operations.saveGrants(SUBJECT, FRIEND, null),
    );

    expect(lines()).toEqual([STATUS, READ]);
    expect(failure.body.reason).toBe("GRANTS_UNREADABLE");
  });

  it("refuses a workspace no signed-in account shares before it asks anything", async () => {
    const { operations, lines } = harness({});

    const unlinked = failureOf(
      await operations.saveGrants(
        { ...SUBJECT, ownerAccountId: null },
        FRIEND,
        null,
      ),
    );
    const signedOut = failureOf(
      await operations.saveGrants(
        { ...SUBJECT, ownerAccountId: null, ownerAbsence: "OWNER_SIGNED_OUT" },
        FRIEND,
        null,
      ),
    );

    expect(lines()).toEqual([]);
    expect(unlinked.body.reason).toBe("NOT_LINKED");
    expect(signedOut.body.reason).toBe("OWNER_SIGNED_OUT");
  });

  it.each([
    {
      ownerFailure: "NOT_SIGNED_IN",
      error: "Nobody is signed in to Imbue Cloud.",
    },
    {
      ownerFailure: "UNAVAILABLE",
      error: "This app keeps no accounts to share this workspace as.",
    },
    {
      ownerFailure: "NOT_LINKED",
      error: "This workspace is not associated with any signed-in account.",
    },
  ] as const)(
    "refuses a save with $ownerFailure when that is why no account shares the workspace, whatever its absence leaves of the share",
    async ({ ownerFailure, error }) => {
      const { operations, lines } = harness({});

      const failure = failureOf(
        await operations.saveGrants(
          // The absence a signed-out user and an unlinked workspace share:
          // the workspace reads as plainly unshared.
          { ...SUBJECT, ownerAccountId: null, ownerAbsence: null, ownerFailure },
          FRIEND,
          null,
        ),
      );

      expect(lines()).toEqual([]);
      expect(failure).toEqual({
        status: 502,
        body: { error, reason: ownerFailure },
      });
    },
  );

  it("says the signed-in accounts could not be read when that is why nobody shares the workspace here", async () => {
    const { operations, lines } = harness({});

    const failure = failureOf(
      await operations.saveGrants(
        { ...SUBJECT, ownerAccountId: null, ownerAbsence: "UNREADABLE" },
        FRIEND,
        null,
      ),
    );

    expect(lines()).toEqual([]);
    expect(failure).toEqual({
      status: 502,
      body: {
        error:
          "Could not read the signed-in accounts to find this workspace's owner.",
        reason: "ACCOUNTS_UNREADABLE",
      },
    });
  });

  it.each([
    {
      name: "is too new for this build",
      status: (): Response => sharingStatus({ compatibility: 2 }),
      reason: "NEWER_WORKSPACE",
    },
    {
      name: "is on a template from before its sharing was served this way",
      status: (): Response => forwardedResponse({ detail: "Not Found" }, 404),
      reason: "WORKSPACE_TOO_OLD",
    },
  ])(
    "reads nothing of what is known here from a workspace that $name, nor writes to it",
    async ({ status, reason }) => {
      const { operations, lines } = harness({ [STATUS]: status });

      const local = failureOf(await operations.readLocal(SUBJECT));
      const saved = failureOf(
        await operations.saveGrants(SUBJECT, FRIEND, null),
      );

      expect(local.body.reason).toBe(reason);
      expect(saved.body.reason).toBe(reason);
      expect(lines()).toEqual([STATUS]);
    },
  );

  it("refuses a workspace on a template this build is too old for, and writes nothing", async () => {
    const { operations, lines } = harness({
      [STATUS]: () => sharingStatus({ compatibility: 2 }),
    });

    const failure = failureOf(
      await operations.saveGrants(SUBJECT, FRIEND, null),
    );

    expect(lines()).toEqual([STATUS]);
    expect(failure.body).toEqual({
      error: NEWER_WORKSPACE_SENTENCE,
      code: "NEWER_WORKSPACE",
      remedy: "UPDATE_APP",
      reason: "NEWER_WORKSPACE",
    });
  });

  describe("a save that says which grants it was built on", () => {
    const BOB = {
      workspace: grantList({ emails: ["bob@example.com"] }),
      services: {},
    };
    const BOB_AND_FRIEND = {
      workspace: grantList({
        emails: ["bob@example.com", "friend@example.com"],
      }),
      services: {},
    };
    const GRANTS_MOVED = {
      status: 409,
      body: {
        error:
          "Who this workspace is shared with changed somewhere else, so this change was not saved over it.",
        reason: "GRANTS_MOVED",
      },
    };

    it("names the revision the workspace read answered, while the workspace still holds those grants", async () => {
      const { operations, lines, bodyOf } = harness({
        [STATUS]: sharingStatus,
        [READ]: () =>
          sharingState({
            is_shared: false,
            grants: BOB,
            grants_revision: "rev-1",
          }),
        [WRITE]: () =>
          forwardedResponse({
            grants: BOB_AND_FRIEND,
            grants_revision: "rev-2",
          }),
      });

      const document = documentOf(
        await operations.saveGrants(SUBJECT, BOB_AND_FRIEND, BOB),
      );

      expect(lines()).toEqual([STATUS, READ, WRITE]);
      expect(bodyOf(WRITE)).toEqual({
        grants: BOB_AND_FRIEND,
        identities: {},
        expected_revision: "rev-1",
      });
      expect(document.grants).toEqual(BOB_AND_FRIEND);
    });

    it("reads grants listed in another order, and an app with nobody granted, as the same grants", async () => {
      const { operations, lines } = harness({
        [STATUS]: sharingStatus,
        [READ]: () =>
          sharingState({
            is_shared: false,
            grants: {
              workspace: grantList({
                emails: ["friend@example.com", "bob@example.com"],
              }),
              services: { web: grantList() },
            },
            grants_revision: "rev-1",
          }),
        [WRITE]: () =>
          forwardedResponse({
            grants: BOB_AND_FRIEND,
            grants_revision: "rev-2",
          }),
      });

      await operations.saveGrants(SUBJECT, BOB_AND_FRIEND, BOB_AND_FRIEND);

      expect(lines()).toEqual([STATUS, READ, WRITE]);
    });

    it("writes nothing over grants that changed since the ones it was built on", async () => {
      // Another client admitted carol after this one read the grants.
      const { operations, lines } = harness({
        [STATUS]: sharingStatus,
        [READ]: () =>
          sharingState({
            is_shared: false,
            grants: {
              workspace: grantList({
                emails: ["bob@example.com", "carol@example.com"],
              }),
              services: {},
            },
            grants_revision: "rev-2",
          }),
      });

      const failure = failureOf(
        await operations.saveGrants(SUBJECT, BOB_AND_FRIEND, BOB),
      );

      expect(failure).toEqual(GRANTS_MOVED);
      expect(lines()).toEqual([STATUS, READ]);
    });

    it("answers the same when the workspace refuses the write for grants that changed after its read", async () => {
      const { operations, lines } = harness({
        [STATUS]: sharingStatus,
        [READ]: () =>
          sharingState({
            is_shared: false,
            grants: BOB,
            grants_revision: "rev-1",
          }),
        [WRITE]: () =>
          forwardedResponse(
            {
              detail:
                "The grants changed after they were read, so this save was not written.",
              code: "GRANTS_MOVED",
              grants: BOB,
              grants_revision: "rev-2",
            },
            409,
          ),
      });

      const failure = failureOf(
        await operations.saveGrants(SUBJECT, BOB_AND_FRIEND, BOB),
      );

      expect(failure).toEqual(GRANTS_MOVED);
      expect(lines()).toEqual([STATUS, READ, WRITE]);
    });

    it("names no revision to a workspace whose read answers none, and still writes nothing over grants that changed", async () => {
      const unchanged = harness({
        [STATUS]: sharingStatus,
        [READ]: () => sharingState({ is_shared: false, grants: BOB }),
        [WRITE]: () => forwardedResponse({ grants: BOB_AND_FRIEND }),
      });
      const changed = harness({
        [STATUS]: sharingStatus,
        [READ]: () =>
          sharingState({ is_shared: false, grants: BOB_AND_FRIEND }),
      });

      await unchanged.operations.saveGrants(SUBJECT, BOB_AND_FRIEND, BOB);
      const failure = failureOf(
        await changed.operations.saveGrants(SUBJECT, BOB_AND_FRIEND, BOB),
      );

      expect(unchanged.bodyOf(WRITE)).not.toHaveProperty("expected_revision");
      expect(failure).toEqual(GRANTS_MOVED);
      expect(changed.lines()).toEqual([STATUS, READ]);
    });

    it("replaces whatever the workspace holds for a caller that says nothing of what it built on", async () => {
      const { operations, lines, bodyOf } = harness({
        [STATUS]: sharingStatus,
        [READ]: () =>
          sharingState({
            is_shared: false,
            grants: BOB,
            grants_revision: "rev-1",
          }),
        [WRITE]: () =>
          forwardedResponse({ grants: FRIEND, grants_revision: "rev-2" }),
      });

      await operations.saveGrants(SUBJECT, FRIEND, null);

      expect(lines()).toEqual([STATUS, READ, WRITE]);
      expect(bodyOf(WRITE)).not.toHaveProperty("expected_revision");
    });
  });
});
