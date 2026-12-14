import { describe, expect, it } from "vitest";
import { forwardedResponse, jsonResponse } from "../../../testing";
import type { PlatformAdapter } from "../../adapter";
import type { RequestResult } from "../../result";
import { NEWER_WORKSPACE_SENTENCE } from "../../workspace/routes";
import {
  SHARED_HOST_ID as HOST,
  SHARED_WORKSPACE_ID as WORKSPACE,
  SHARING_OWNER_ID as OWNER,
  connectorShare,
  grantsDocument,
  grantsPushed,
  sharingStatus,
  sharingSubject,
} from "../../workspace/sharing.testing";
import { createDesktopAdapter } from "../adapter";
import { RecordingBackend } from "../recordingBackend.testing";
import type { SentRequest } from "../recordingBackend.testing";

const SHELL = `/ui/api/passthrough/workspace/${WORKSPACE}/system_interface`;
const CONNECTOR = `/ui/api/passthrough/connector/${OWNER}`;
const STATUS = `GET ${SHELL}/api/workspace/status`;
const ROUTE_READ = `GET ${SHELL}/api/workspace/sharing`;
const ROUTE_WRITE = `PUT ${SHELL}/api/workspace/sharing/grants`;
const CONNECTOR_PUSH = `PUT ${CONNECTOR}/shares/${HOST}/grants`;
const CONNECTOR_STATUS = `GET ${CONNECTOR}/shares/${HOST}/status`;
const BACKEND = `/api/v1/workspace-sharing/${WORKSPACE}`;

const SUBJECT = sharingSubject();

const NO_GRANTS = grantsDocument();

const FRIEND = grantsDocument({ emails: ["friend@example.com"] });

/** The backend's own sharing document, which its handlers answer. */
const BACKEND_DOCUMENT = {
  enabled: true,
  url: "https://backend.relay.example/",
  grants: NO_GRANTS,
};

/** The desktop's adapter over a backend that answers each request by its
 * "METHOD path", and the backend's own sharing document for any other. */
function harness(answers: Record<string, () => Response>) {
  const backend = new RecordingBackend();
  backend.answer = (request: SentRequest) => {
    const answer = answers[`${request.method} ${request.path.split("?")[0]}`];
    return answer === undefined ? jsonResponse(BACKEND_DOCUMENT) : answer();
  };
  const platform = createDesktopAdapter(backend.transport);
  return { backend, sharing: platform.workspace.sharing, platform };
}

/** What the backend does for every workspace, each as what is asked of the
 * workspace and the request its handler is sent. */
const BACKEND_ACTIONS: ReadonlyArray<
  readonly [
    string,
    (platform: PlatformAdapter) => Promise<RequestResult>,
    string,
  ]
> = [
  [
    "be given an address on the web",
    (platform) => platform.workspace.sharing.publish(WORKSPACE),
    `PUT ${BACKEND}`,
  ],
  [
    "have its address on the web taken away",
    (platform) => platform.workspace.sharing.unpublish(WORKSPACE),
    `DELETE ${BACKEND}`,
  ],
  [
    "list its visiting agents",
    (platform) => platform.workspace.visitingAgents.list(WORKSPACE),
    `GET ${BACKEND}/agents`,
  ],
  [
    "invite a visiting agent",
    (platform) => platform.workspace.visitingAgents.invite(WORKSPACE, ["web"]),
    `POST ${BACKEND}/agents/invites`,
  ],
  [
    "revoke a visiting agent",
    (platform) => platform.workspace.visitingAgents.revoke(WORKSPACE, "va-1"),
    `DELETE ${BACKEND}/agents/va-1`,
  ],
  [
    "change a visiting agent's apps",
    (platform) =>
      platform.workspace.visitingAgents.editApps(WORKSPACE, "va-1", {
        addApps: ["web"],
        removeApps: [],
      }),
    `PATCH ${BACKEND}/agents/va-1`,
  ],
  [
    "list the agent invites not used yet",
    (platform) => platform.workspace.visitingAgents.listInvites(WORKSPACE),
    `GET ${BACKEND}/agents/invites`,
  ],
  [
    "cancel an agent invite",
    (platform) =>
      platform.workspace.visitingAgents.cancelInvite(WORKSPACE, "vi-1"),
    `DELETE ${BACKEND}/agents/invites/vi-1`,
  ],
];

const SERVED_STATE = (): Response =>
  forwardedResponse({
    is_shared: true,
    grants: NO_GRANTS,
    grants_error: "",
    shareable_apps: [],
  });

describe("a workspace that serves the sharing routes", () => {
  it("is read through its route and the connector, and never through the backend's handler", async () => {
    const { backend, sharing } = harness({
      [STATUS]: sharingStatus,
      [ROUTE_READ]: SERVED_STATE,
      [CONNECTOR_PUSH]: grantsPushed,
    });

    const result = await sharing.get(SUBJECT);

    expect(backend.lines()).toEqual([STATUS, ROUTE_READ, CONNECTOR_PUSH]);
    expect(result).toMatchObject({
      ok: true,
      body: { enabled: true, url: "https://m.relay.example/" },
    });
  });

  it("has its grants saved through its route and then the connector", async () => {
    const { backend, sharing } = harness({
      [STATUS]: sharingStatus,
      [ROUTE_READ]: SERVED_STATE,
      [ROUTE_WRITE]: () => forwardedResponse({ grants: FRIEND }),
      [CONNECTOR_PUSH]: grantsPushed,
    });

    const result = await sharing.putGrants(SUBJECT, FRIEND, null);

    expect(backend.lines()).toEqual([
      STATUS,
      ROUTE_READ,
      ROUTE_WRITE,
      CONNECTOR_PUSH,
    ]);
    expect(result).toMatchObject({ ok: true, body: { grants: FRIEND } });
  });

  it("is read without the connector for the panel's first draw", async () => {
    const { backend, sharing } = harness({
      [STATUS]: sharingStatus,
      [ROUTE_READ]: SERVED_STATE,
    });

    const result = await sharing.local(SUBJECT);

    expect(backend.lines()).toEqual([STATUS, ROUTE_READ]);
    expect(result).toMatchObject({
      ok: true,
      body: { enabled: true, is_connector_pending: true },
    });
  });

  it("hands a share left on an old address to the backend, which moves it over SSH", async () => {
    const { backend, sharing } = harness({
      [STATUS]: sharingStatus,
      [ROUTE_READ]: SERVED_STATE,
      [CONNECTOR_PUSH]: () =>
        grantsPushed({ share: connectorShare({ needs_reshare: true }) }),
    });

    const result = await sharing.get(SUBJECT);

    expect(backend.lines()).toEqual([
      STATUS,
      ROUTE_READ,
      CONNECTOR_PUSH,
      `GET ${BACKEND}`,
    ]);
    expect(result).toMatchObject({ ok: true, body: BACKEND_DOCUMENT });
  });
});

describe("a workspace on a template from before the sharing routes", () => {
  const OLDER_STATUS = (): Response =>
    forwardedResponse({ detail: "Not Found" }, 404);

  it("is read, and has its grants saved, through the backend's handlers", async () => {
    const { backend, sharing } = harness({ [STATUS]: OLDER_STATUS });

    const read = await sharing.get(SUBJECT);
    await sharing.local(SUBJECT);
    await sharing.putGrants(SUBJECT, FRIEND, null);

    expect(backend.lines()).toEqual([
      STATUS,
      `GET ${BACKEND}`,
      `GET ${BACKEND}/local`,
      `PUT ${BACKEND}/grants`,
    ]);
    expect(read).toMatchObject({ ok: true, body: BACKEND_DOCUMENT });
    expect(backend.sent.at(-1)?.body).toEqual({ grants: FRIEND });
  });

  it("takes the backend's handler for an operation its status does not name", async () => {
    const { backend, sharing } = harness({
      [STATUS]: () => sharingStatus({ operations: ["sharing.read"] }),
      [ROUTE_READ]: SERVED_STATE,
    });

    await sharing.putGrants(SUBJECT, FRIEND, null);

    expect(backend.lines()).toEqual([STATUS, `PUT ${BACKEND}/grants`]);
  });
});

describe("a workspace on a template this build is too old for", () => {
  const NEWER_STATUS = (): Response => sharingStatus({ compatibility: 2 });
  const REFUSAL = {
    ok: false,
    status: 409,
    body: {
      error: NEWER_WORKSPACE_SENTENCE,
      code: "NEWER_WORKSPACE",
      remedy: "UPDATE_APP",
      reason: "NEWER_WORKSPACE",
    },
    answeredBy: "upstream",
  };

  it("is refused every sharing operation that acts inside it, with nothing sent and no older path taken", async () => {
    const { backend, sharing, platform } = harness({ [STATUS]: NEWER_STATUS });
    const agents = platform.workspace.visitingAgents;

    expect(await sharing.get(SUBJECT)).toEqual(REFUSAL);
    expect(await sharing.local(SUBJECT)).toEqual(REFUSAL);
    expect(await sharing.putGrants(SUBJECT, FRIEND, null)).toEqual(REFUSAL);
    expect(await sharing.publish(WORKSPACE)).toEqual(REFUSAL);
    expect(await sharing.unpublish(WORKSPACE)).toEqual(REFUSAL);
    expect(await agents.list(WORKSPACE)).toEqual(REFUSAL);
    expect(await agents.invite(WORKSPACE, "workspace")).toEqual(REFUSAL);
    expect(await agents.revoke(WORKSPACE, "va-1")).toEqual(REFUSAL);
    expect(
      await agents.editApps(WORKSPACE, "va-1", {
        addApps: ["web"],
        removeApps: [],
      }),
    ).toEqual(REFUSAL);
    expect(await agents.listInvites(WORKSPACE)).toEqual(REFUSAL);
    expect(await agents.cancelInvite(WORKSPACE, "vi-1")).toEqual(REFUSAL);

    expect(backend.lines()).toEqual([STATUS]);
  });

  it.each(BACKEND_ACTIONS)(
    "is refused when asked to %s, with its status asked and nothing sent to the backend's handler",
    async (_name, act) => {
      const { backend, platform } = harness({ [STATUS]: NEWER_STATUS });

      expect(await act(platform)).toEqual(REFUSAL);

      expect(backend.lines()).toEqual([STATUS]);
    },
  );
});

describe("a workspace that cannot be asked what it serves", () => {
  const UNREACHED_STATUS = (): Response => {
    throw new TypeError("Failed to fetch");
  };

  it("is read as grants that are not known beside the connector's share, without the backend's command", async () => {
    const { backend, sharing } = harness({
      [STATUS]: UNREACHED_STATUS,
      [CONNECTOR_STATUS]: () => forwardedResponse(connectorShare()),
    });

    const result = await sharing.get(SUBJECT);

    expect(backend.lines()).toEqual([STATUS, CONNECTOR_STATUS]);
    expect(result).toMatchObject({
      ok: true,
      body: { enabled: true, grants: null },
    });
  });

  it("is read as grants that are not known for what is known here, as the shared method reads it, and the backend's command is not run", async () => {
    const { backend, sharing } = harness({ [STATUS]: UNREACHED_STATUS });

    const result = await sharing.local(SUBJECT);

    expect(backend.lines()).toEqual([STATUS]);
    expect(result).toMatchObject({
      ok: true,
      body: { enabled: false, grants: null, is_connector_pending: true },
    });
  });

  it("has nothing written to it", async () => {
    const { backend, sharing } = harness({ [STATUS]: UNREACHED_STATUS });

    const result = await sharing.putGrants(SUBJECT, FRIEND, null);

    expect(backend.lines()).toEqual([STATUS]);
    expect(result).toMatchObject({
      ok: false,
      status: 502,
      body: { reason: "WORKSPACE_UNREACHABLE" },
    });
  });

  it.each(BACKEND_ACTIONS)(
    "is left to the backend when asked to %s, and what the backend answers is the answer",
    async (_name, act, handled) => {
      const refusal = { error: "The workspace could not be reached over SSH." };
      const { backend, platform } = harness({
        [STATUS]: UNREACHED_STATUS,
        [handled]: () => jsonResponse(refusal, 502),
      });

      const result = await act(platform);

      expect(backend.lines()).toEqual([STATUS, handled]);
      expect(result).toMatchObject({ ok: false, status: 502, body: refusal });
    },
  );
});

describe("a workspace this window's lapsed login with the backend keeps it from", () => {
  const NOT_AUTHENTICATED = (): Response =>
    jsonResponse({ error: "Not authenticated", code: "NOT_AUTHENTICATED" }, 401);
  // With no code, which is how a page knows to offer the restart that
  // reconnects the window.
  const LOGIN_LAPSED = {
    ok: false,
    status: 401,
    body: { error: "Not authenticated" },
    answeredBy: "backend",
  };
  type Sharing = ReturnType<typeof harness>["sharing"];
  const OPERATIONS: ReadonlyArray<
    readonly [string, (sharing: Sharing) => Promise<RequestResult>]
  > = [
    ["a read of its sharing", (sharing) => sharing.get(SUBJECT)],
    ["the panel's first draw", (sharing) => sharing.local(SUBJECT)],
    [
      "a save of its grants",
      (sharing) => sharing.putGrants(SUBJECT, FRIEND, null),
    ],
  ];

  it.each(OPERATIONS)(
    "answers %s as that refusal, and asks neither the connector nor the backend's handler",
    async (_name, act) => {
      const { backend, sharing } = harness({ [STATUS]: NOT_AUTHENTICATED });

      expect(await act(sharing)).toEqual(LOGIN_LAPSED);
      expect(backend.lines()).toEqual([STATUS]);
    },
  );

  it.each(OPERATIONS)(
    "answers %s as that refusal when the login lapsed after the workspace said what it serves",
    async (_name, act) => {
      const { backend, sharing } = harness({
        [STATUS]: sharingStatus,
        [ROUTE_READ]: NOT_AUTHENTICATED,
      });

      expect(await act(sharing)).toEqual(LOGIN_LAPSED);
      expect(backend.lines()).toEqual([STATUS, ROUTE_READ]);
    },
  );
});

describe("what only the desktop does to a workspace's sharing", () => {
  it("goes to the backend whatever the workspace serves", async () => {
    const { backend, sharing, platform } = harness({
      [STATUS]: sharingStatus,
    });
    const agents = platform.workspace.visitingAgents;

    await sharing.publish(WORKSPACE);
    await sharing.unpublish(WORKSPACE);
    await sharing.readiness(WORKSPACE);
    await agents.list(WORKSPACE);
    await agents.invite(WORKSPACE, ["web"]);
    await agents.revoke(WORKSPACE, "va-1");
    await agents.editApps(WORKSPACE, "va-1", {
      addApps: ["web"],
      removeApps: ["docs"],
    });
    await agents.listInvites(WORKSPACE);
    await agents.cancelInvite(WORKSPACE, "vi-1");

    expect(backend.lines()).toEqual([
      STATUS,
      `PUT ${BACKEND}`,
      `DELETE ${BACKEND}`,
      `GET ${BACKEND}/readiness`,
      `GET ${BACKEND}/agents`,
      `POST ${BACKEND}/agents/invites`,
      `DELETE ${BACKEND}/agents/va-1`,
      `PATCH ${BACKEND}/agents/va-1`,
      `GET ${BACKEND}/agents/invites`,
      `DELETE ${BACKEND}/agents/invites/vi-1`,
    ]);
    expect(backend.sent[5].body).toEqual({ scope: ["web"] });
    expect(backend.sent[7].body).toEqual({
      add_apps: ["web"],
      remove_apps: ["docs"],
    });
  });
});
