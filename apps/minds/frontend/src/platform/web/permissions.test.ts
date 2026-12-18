// The shared permission models over the web's adapter, with a stand-in
// machine origin behind the share gateway: what a client with no computer
// and with a browser to sign in with only in a sandbox it is lent offers for
// a service that takes typed credentials, for a service signed in to through
// a browser and for a request for a computer's own feature, what it says of
// a change that did not reach the machine, and how it tells an agent a
// verdict.

import m from "mithril";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { connectActionFor } from "../../machine/credentialsForm";
import { customServiceName } from "../../machine/customServiceDialog";
import type { ErrorDialogRequest } from "../../models/errorDialog";
import { InboxModel } from "../../models/inbox";
import { forgetWarmedRequestDetails } from "../../models/requestDetailPrefetch";
import {
  PermissionsModel,
  connectionSectionId,
} from "../../models/workspacePermissions";
import { fetchPermissionResolutionEntries } from "../../views/shell/WorkspaceFrame";
import { operationEnd } from "../lifecycle/operation";
import {
  catalogScope,
  catalogService,
  machineCatalog,
  machineRequest,
  machineSnapshot,
} from "../machine/fixtures.testing";
import type { MachineRequest, MachineSnapshot } from "../machine/operations";
import type { SignInSession } from "../machine/signInSession";
import { until } from "./fakeConnector.testing";
import { begun } from "./lifecycle/fakes.testing";
import { testWorkspaceKey } from "./machine/fakeMachine.testing";
import type { FakeMachine } from "./machine/fakeMachine.testing";
import { SERVICE_LABELS } from "./workspace/fakeGateway.testing";
import { WebWorld, count, polled } from "./world.testing";
import type { Browser } from "./world.testing";

// A model draws the page again when it changes, and no page is drawn here.
beforeAll(() => {
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);
});

// What a request's dialog is drawn from is read ahead and kept for the window.
beforeEach(() => {
  forgetWarmedRequestDetails();
});

const CHAT_ID = "agent-chat";
const REQUESTS = "GET /doorway/v1/requests";

const MINT = "POST /auth-sandboxes";

/** A machine's snapshot whose own store holds one account of Slack, with
 * whatever else a test names. */
function snapshotWithSlackAccount(
  more: Partial<MachineSnapshot> = {},
): MachineSnapshot {
  return machineSnapshot({
    is_store_shared: false,
    accounts: [
      {
        service: "slack",
        account: "",
        credential_type: "authorizationBearer",
      },
    ],
    ...more,
  });
}

/** Slack as a catalog names a service that takes a typed token and no browser sign-in. */
const SLACK_WITH_A_FORM = catalogService({
  sign_in: {
    is_browser_supported: false,
    is_system_browser_supported: false,
    credential_fields: ["token"],
  },
});

const SLACK_ACCOUNT = {
  service: "slack",
  account: "",
  credential_type: "authorizationBearer",
};

interface Scene {
  world: WebWorld;
  browser: Browser;
  workspaceId: string;
  machine: FakeMachine;
  /** The dialogs raised over whatever is on screen, oldest first. */
  dialogs: ErrorDialogRequest[];
  /** The sign-in the shell would draw a layer for. */
  session(): SignInSession | null;
  permissions(): PermissionsModel;
  /** The request popup, with how many times it closed. */
  inbox(): { model: InboxModel; closeCount: () => number };
}

async function scene(): Promise<Scene> {
  const world = new WebWorld();
  const browser = world.openBrowser();
  await browser.openAccount();
  const { workspaceId, machine } =
    await world.createWorkspaceWithMachine(browser);
  const dialogs: ErrorDialogRequest[] = [];
  const errorDialogs = {
    show: (dialog: ErrorDialogRequest) => {
      dialogs.push(dialog);
    },
  };
  return {
    world,
    browser,
    workspaceId,
    machine,
    dialogs,
    session: () => browser.platform.machine.credentials.signInSession(),
    permissions: () =>
      new PermissionsModel(workspaceId, {
        platform: browser.platform,
        redraw: () => undefined,
        errorDialogs,
      }),
    inbox: () => {
      let closeCount = 0;
      const model = new InboxModel({
        platform: browser.platform,
        // As the app's own state knows it once the feed has read the machine.
        workspaceIdOf: () => workspaceId,
        errorDialogs,
        onClose: () => {
          closeCount += 1;
        },
        redraw: () => undefined,
      });
      return { model, closeCount: () => closeCount };
    },
  };
}

function carriedBodies(machine: FakeMachine, path: string): unknown[] {
  return machine.carried
    .filter((each) => each.path === `/doorway/v1/${path}`)
    .map((each) => each.body);
}

describe("a service connected by typing its credentials in", () => {
  it("is connected from Add connection by typing its credentials in", async () => {
    const { machine, permissions } = await scene();
    machine.catalog = machineCatalog([SLACK_WITH_A_FORM]);
    const model = permissions();
    await model.load();
    const [slack] = model.data?.available_connections ?? [];

    model.openCredentialForm("slack");
    model.credentialValues["token"] = " xoxb-1 ";
    machine.snapshot = snapshotWithSlackAccount();
    const section = await model.connectWithCredentials("slack");

    expect(slack.sign_in).toEqual({
      is_browser_supported: false,
      credential_parameters: [{ name: "token", label: "Token" }],
      is_account_name_required: false,
      is_browser_sign_in_missing: false,
    });
    expect(connectActionFor(slack.sign_in)).toBe("credential_form");
    expect(carriedBodies(machine, "credentials/add")).toEqual([
      { service: "slack", account: "", values: { token: "xoxb-1" } },
    ]);
    expect(model.credentialError).toBeNull();
    expect(section).toBe(
      connectionSectionId(model.data?.connections[0] ?? ({} as never)),
    );
  });

  it("has its request approved with the typed credentials, the grant and the verdict, and the agent is told", async () => {
    const { world, machine, inbox, session } = await scene();
    machine.catalog = machineCatalog([SLACK_WITH_A_FORM]);
    machine.pending = [machineRequest()];
    const { model, closeCount } = inbox();
    await model.select("req-1");
    const detail = model.detail;
    const isAllowedBeforeTyping = model.isApproveAllowed();

    model.manualCredentialValues["token"] = "xoxb-1";
    await model.approve();
    await until(() => world.shell.chatMessages.length === 1);

    // The form is the dialog's own, with no sign-in to choose in its place.
    expect(detail).toMatchObject({
      kind: "predefined",
      is_browser_auth_supported: false,
    });
    expect(model.isManualCredentialEntryOffered()).toBe(false);
    expect(model.isBrowserSignInPending()).toBe(false);
    // No browser is made ready for a service nobody signs in to through one.
    expect(world.connector.lines()).not.toContain(MINT);
    expect(session()).toBeNull();
    expect(isAllowedBeforeTyping).toBe(false);
    expect(carriedBodies(machine, "credentials/add")).toEqual([
      { service: "slack", account: "", values: { token: "xoxb-1" } },
    ]);
    expect(carriedBodies(machine, "requests/resolve")).toEqual([
      {
        request_id: "req-1",
        verdict: "GRANTED",
        grant: {
          scope: "slack-api",
          account: "",
          permissions: ["slack-chat-read"],
        },
      },
    ]);
    expect(closeCount()).toBe(1);
    expect(world.shell.chatMessages).toEqual([
      {
        chatId: CHAT_ID,
        message:
          "Your permission request for Slack was granted with the following permissions: slack-chat-read. " +
          "(resolution: granted, request_id: req-1)",
        messageId: "permission-req-1-granted",
      },
    ]);
  });
});

describe("a service signed in to through a browser", () => {
  it("is connected from Add connection in a sandbox's browser, claimed only once the sign-in is asked for", async () => {
    const { world, machine, permissions, session } = await scene();
    machine.catalog = machineCatalog([catalogService()]);
    const model = permissions();
    await model.load();
    const [slack] = model.data?.available_connections ?? [];
    const mintsOnOpening = count(world.connector.lines(), MINT);

    const connecting = model.connectService("slack");
    await until(() => session()?.phase === "SIGNING_IN");
    const shown = session();
    machine.snapshot = machineSnapshot({
      is_store_shared: false,
      accounts: [SLACK_ACCOUNT],
    });
    world.connector.sandboxHost.latest.succeed("");
    const section = await world.followed(connecting);

    expect(connectActionFor(slack.sign_in)).toBe("browser_sign_in");
    expect(mintsOnOpening).toBe(0);
    expect(shown).toMatchObject({ service: "Slack", phase: "SIGNING_IN" });
    expect(carriedBodies(machine, "credentials/add")).toMatchObject([
      { service: "slack", account: "", bundle: {} },
    ]);
    expect(section).toBe(
      connectionSectionId(model.data?.connections[0] ?? ({} as never)),
    );
    expect(session()).toBeNull();
  });

  it("has a sandbox made ready when its request's dialog opens, and the request approved through it", async () => {
    const { world, machine, inbox, session } = await scene();
    machine.catalog = machineCatalog([catalogService()]);
    machine.pending = [machineRequest()];
    const { model, closeCount } = inbox();

    await model.select("req-1");
    await until(() => (session()?.frameUrl ?? null) !== null);
    const madeReady = session();
    const approving = model.approve();
    await until(() => session()?.phase === "SIGNING_IN");
    machine.snapshot = machineSnapshot({
      is_store_shared: false,
      accounts: [SLACK_ACCOUNT],
    });
    world.connector.sandboxHost.latest.succeed("");
    await world.followed(approving);
    await until(() => world.shell.chatMessages.length === 1);

    expect(model.isBrowserSignInPending()).toBe(true);
    // The browser is a sandbox's: there is no Chrome of the user's to offer to copy sign-ins from.
    expect(model.isBrowserImportOfferOpen).toBe(false);
    // Made ready where nobody sees it, and with nothing asked of it yet.
    expect(madeReady).toMatchObject({ service: null, phase: "PREPARING" });
    expect(count(world.connector.lines(), MINT)).toBe(1);
    expect(world.connector.sandboxHost.latest.signIns).toHaveLength(1);
    expect(carriedBodies(machine, "requests/resolve")).toEqual([
      {
        request_id: "req-1",
        verdict: "GRANTED",
        grant: {
          scope: "slack-api",
          account: "",
          permissions: ["slack-chat-read"],
        },
      },
    ]);
    expect(closeCount()).toBe(1);
    expect(session()).toBeNull();
    expect(world.shell.chatMessages[0].messageId).toBe(
      "permission-req-1-granted",
    );
  });

  it("has the sandbox given up when the dialog closes with no sign-in asked for", async () => {
    const { world, machine, inbox, session } = await scene();
    machine.catalog = machineCatalog([catalogService()]);
    machine.pending = [machineRequest()];
    const { model } = inbox();
    await model.select("req-1");
    await until(() => (session()?.frameUrl ?? null) !== null);

    model.deny();

    expect(session()).toBeNull();
    await until(() => world.connector.sandboxHost.latest.isDestroyed);
    expect(world.connector.sandboxHost.latest.signIns).toEqual([]);
  });

  it("leaves its request waiting when the sign-in is ended from the layer", async () => {
    const { world, machine, inbox, session } = await scene();
    machine.catalog = machineCatalog([catalogService()]);
    machine.pending = [machineRequest()];
    const { model, closeCount } = inbox();
    await model.select("req-1");
    const approving = model.approve();
    await until(() => session()?.phase === "SIGNING_IN");

    session()?.cancel();
    await approving;

    expect(model.approvalError).toBeNull();
    expect(model.isApproveBusy).toBe(false);
    expect(closeCount()).toBe(0);
    expect(carriedBodies(machine, "credentials/add")).toEqual([]);
    expect(carriedBodies(machine, "requests/resolve")).toEqual([]);
    await until(() => world.connector.sandboxHost.latest.isDestroyed);
  });

  it("says why no sign-in browser could be started, and where the service can be connected", async () => {
    const { world, machine, inbox } = await scene();
    machine.catalog = machineCatalog([catalogService()]);
    machine.pending = [machineRequest()];
    const refused = {
      detail: {
        code: "auth_sandbox_unavailable",
        message: "Sign-in sandboxes are not set up.",
      },
    };
    world.connector.answerNext(MINT, 503, refused);
    world.connector.answerNext(MINT, 503, refused);
    const { model, closeCount } = inbox();
    await model.select("req-1");

    await model.approve();

    expect(model.approvalError?.message).toBe(
      "Imbue Studio couldn't start a sign-in browser just now. Try again in a moment, or connect this service from " +
        "Imbue Studio on a computer.",
    );
    expect(closeCount()).toBe(0);
    expect(carriedBodies(machine, "requests/resolve")).toEqual([]);
  });

  it("has its request approved for an account the machine already holds, which needs no sign-in and no sandbox", async () => {
    const { world, machine, inbox } = await scene();
    machine.catalog = machineCatalog([catalogService()]);
    machine.snapshot = snapshotWithSlackAccount();
    machine.pending = [machineRequest()];
    const { model, closeCount } = inbox();
    await model.select("req-1");
    await until(() => !model.isAccountCheckRunning);

    await model.approve();

    expect(carriedBodies(machine, "requests/resolve")).toEqual([
      {
        request_id: "req-1",
        verdict: "GRANTED",
        grant: {
          scope: "slack-api",
          account: "",
          permissions: ["slack-chat-read"],
        },
      },
    ]);
    expect(closeCount()).toBe(1);
    expect(world.connector.lines()).not.toContain(MINT);
  });

  it("has a request that asked for a proxy approved with none, and the agent is told a computer is what it takes", async () => {
    const { world, machine, inbox } = await scene();
    machine.catalog = machineCatalog([catalogService()]);
    machine.snapshot = snapshotWithSlackAccount();
    machine.pending = [
      machineRequest({
        payload: {
          scope: "slack-api",
          permissions: ["slack-chat-read"],
          proxy: true,
        },
      }),
    ];
    const { model } = inbox();
    await model.select("req-1");
    await until(() => !model.isAccountCheckRunning);

    await model.approve();
    await until(() => world.shell.chatMessages.length === 1);

    expect(carriedBodies(machine, "requests/resolve")).toEqual([
      {
        request_id: "req-1",
        verdict: "GRANTED",
        grant: {
          scope: "slack-api",
          account: "",
          permissions: ["slack-chat-read"],
        },
      },
    ]);
    expect(carriedBodies(machine, "policy/route")).toEqual([]);
    expect(world.shell.chatMessages[0].message).toBe(
      "Your permission request for Slack was granted with the following permissions: slack-chat-read. " +
        "The proxy you asked for was not set up: the client the user approved from has no computer to send " +
        "requests through. The user can set it up by approving from Imbue Studio on a computer, so ask again " +
        "only if they say they are at one. (resolution: granted, request_id: req-1)",
    );
  });

  it("has a custom service registered and signed in to in the sandbox, which is given the machine's registration of it", async () => {
    const { world, machine, inbox, session } = await scene();
    const login = {
      url: "https://api.example.com/sso",
      flow: "cookie-capture",
      flow_params: {},
    };
    machine.pending = [
      machineRequest({
        kind: "custom-service",
        payload: { domain: "api.example.com", scheme: "https", login },
      }),
    ];
    const serviceName = customServiceName("api.example.com", "https");
    const registration = {
      origin: "https://api.example.com",
      login,
      credential_header: null,
    };
    // The machine registers the service, and its catalog lists it from then on.
    machine.onOperation = (inner) => {
      if (inner.path !== "/doorway/v1/services/register") return null;
      machine.catalog = machineCatalog(
        [
          catalogService(),
          catalogService({
            name: serviceName,
            display_name: "https://api.example.com/",
            kind: "REGISTERED",
            scopes: [catalogScope({ scope: serviceName, permissions: [] })],
            registration,
          }),
        ],
        "catalog-2",
      );
      machine.snapshot = machineSnapshot({ catalog_version: "catalog-2" });
      return {
        status: 200,
        body: { snapshot: machine.snapshot, service: serviceName },
      };
    };
    const { model, closeCount } = inbox();
    await model.select("req-1");
    const detail = model.detail;

    const approving = model.approve();
    await until(() => session()?.phase === "SIGNING_IN");
    const shown = session();
    world.connector.sandboxHost.latest.succeed("");
    await world.followed(approving);

    expect(detail).toMatchObject({
      kind: "custom_service",
      login_url: "https://api.example.com/sso",
      unconnectable_reason: null,
    });
    expect(shown?.service).toBe("https://api.example.com/");
    expect(world.connector.sandboxHost.latest.signIns).toEqual([
      {
        service: serviceName,
        account: null,
        is_new_account: false,
        registration,
        method: null,
        browser: "SANDBOX",
      },
    ]);
    expect(carriedBodies(machine, "credentials/add")).toMatchObject([
      { service: serviceName, account: "" },
    ]);
    expect(carriedBodies(machine, "requests/resolve")).toMatchObject([
      { request_id: "req-1", verdict: "GRANTED" },
    ]);
    expect(closeCount()).toBe(1);
  });
});

describe("a request for a computer's own feature", () => {
  it.each<{
    name: string;
    devices: MachineRequest["devices"];
    named: string[];
  }>([
    { name: "every computer", devices: "*", named: [] },
    { name: "no computer in particular", devices: null, named: [] },
    {
      name: "one computer",
      devices: ["device-office"],
      named: ["device-office"],
    },
  ])(
    "addressed to $name is drawn with the denial alone",
    async ({ devices, named }) => {
      const { machine, inbox } = await scene();
      machine.pending = [
        machineRequest({
          kind: "file-sharing",
          payload: { path: "/home/me/notes", access: "READ" },
          devices,
        }),
      ];
      const { model } = inbox();

      await model.select("req-1");

      expect(model.detail).toEqual({
        kind: "other_computer",
        rationale: "I need to read the channel.",
        device_ids: named,
        is_client_without_computer: true,
      });
      expect(model.isApproveAllowed()).toBe(false);
    },
  );

  it("is denied on the machine that keeps it, and the agent is then told", async () => {
    const { world, machine, inbox } = await scene();
    machine.pending = [
      machineRequest({
        kind: "file-sharing",
        payload: { path: "/home/me/notes", access: "READ" },
        devices: "*",
      }),
    ];
    const { model, closeCount } = inbox();
    await model.select("req-1");

    model.deny();
    await until(() => world.shell.chatMessages.length === 1);

    expect(closeCount()).toBe(1);
    expect(carriedBodies(machine, "requests/resolve")).toEqual([
      { request_id: "req-1", verdict: "DENIED" },
    ]);
    expect(world.shell.chatMessages).toEqual([
      {
        chatId: CHAT_ID,
        message:
          "Your read-only file-sharing permission request for '/home/me/notes' was denied. " +
          "(resolution: denied, request_id: req-1)",
        messageId: "permission-req-1-denied",
      },
    ]);
  });
});

describe("telling the agent a verdict", () => {
  const DENIAL_NOT_TAKEN_DIALOG = {
    title: "Couldn't tell the agent",
    error: {
      message:
        "Your denial was saved, but the agent couldn't be told. If it's still waiting, tell it yourself.",
    },
  };

  it("says the agent was not told for a workspace on a template from before the route", async () => {
    const { world, browser, workspaceId, machine, inbox, dialogs } =
      await scene();
    world.shell.operations = world.shell.operations.filter(
      (name) => name !== "chats.message.send",
    );
    // As a tab that has not read the workspace's status yet.
    browser.platform.workspace.routes.forgetStatus(workspaceId);
    machine.catalog = machineCatalog([catalogService()]);
    machine.pending = [machineRequest()];
    const { model } = inbox();
    await model.select("req-1");

    model.deny();
    await until(() => dialogs.length === 1);

    expect(machine.resolved).toMatchObject([
      { request_id: "req-1", verdict: "DENIED" },
    ]);
    expect(dialogs[0]).toMatchObject(DENIAL_NOT_TAKEN_DIALOG);
    // A workspace that does not name the route is sent nothing for it.
    expect(world.shell.lines).not.toContain(
      `POST /api/workspace/chats/${CHAT_ID}/message`,
    );
  });

  it("says the same for a workspace that stops answering once the verdict is recorded", async () => {
    const { world, machine, inbox, dialogs } = await scene();
    machine.catalog = machineCatalog([catalogService()]);
    machine.pending = [machineRequest()];
    const { model } = inbox();
    await model.select("req-1");
    world.gateway.shellAnswer = () => new Response("gone", { status: 500 });

    model.deny();
    await until(() => dialogs.length === 1);

    expect(dialogs[0]).toMatchObject(DENIAL_NOT_TAKEN_DIALOG);
  });

  it("says the chat no longer exists when the workspace has no such chat", async () => {
    const { world, machine, inbox, dialogs } = await scene();
    machine.catalog = machineCatalog([catalogService()]);
    machine.pending = [machineRequest()];
    const { model } = inbox();
    await model.select("req-1");
    const shell = world.gateway.shellAnswer;
    world.gateway.shellAnswer = (request) =>
      new URL(request.url).pathname ===
      `/api/workspace/chats/${CHAT_ID}/message`
        ? new Response(
            JSON.stringify({ detail: `Chat '${CHAT_ID}' not found` }),
            { status: 404 },
          )
        : shell(request);

    model.deny();
    await until(() => dialogs.length === 1);

    expect(machine.resolved).toMatchObject([
      { request_id: "req-1", verdict: "DENIED" },
    ]);
    expect(dialogs[0]).toMatchObject({
      title: "Couldn't tell the agent",
      error: {
        message:
          "Your denial was saved. The chat that asked for it no longer exists, so there was no agent to tell.",
      },
    });
  });
});

describe("a change that did not reach the machine", () => {
  async function connected(): Promise<Scene & { model: PermissionsModel }> {
    const made = await scene();
    made.machine.catalog = machineCatalog([catalogService()]);
    made.machine.snapshot = snapshotWithSlackAccount({
      grants: [
        { scope: "slack-api", account: "", permissions: ["slack-chat-read"] },
      ],
    });
    const model = made.permissions();
    await model.load();
    return { ...made, model };
  }

  const NOT_CONFIRMED =
    "This workspace's machine didn't confirm that change, so agents may still have this access. Try again, or stop " +
    "the workspace to cut their access off now.";

  it("is said of a revocation the machine did not confirm, with the offer to stop the workspace", async () => {
    const { machine, model } = await connected();
    machine.isClosed = true;

    await model.revokeAll("slack", "", "Slack");

    expect(model.writeError?.message).toBe(NOT_CONFIRMED);
    expect(model.isStopOffered).toBe(true);
  });

  it("is said of a permission turned off and of an account signed out", async () => {
    const { machine, model } = await connected();
    machine.isClosed = true;

    await model.toggleConnector("slack-api", "", "slack-chat-read", false);
    const afterToggle = [model.writeError?.message, model.isStopOffered];
    const section = await model.disconnect(
      model.data?.connections[0] ?? ({} as never),
    );

    expect(afterToggle).toEqual([NOT_CONFIRMED, true]);
    expect(section).toBeNull();
    expect([model.writeError?.message, model.isStopOffered]).toEqual([
      NOT_CONFIRMED,
      true,
    ]);
  });

  it.each<[string, (scene: Scene) => Promise<void>]>([
    [
      "an answer something other than the machine signed",
      async ({ machine }) => {
        machine.impostorKey = (await testWorkspaceKey(8)).keypair;
      },
    ],
    [
      "a refusal of the machine's listener, which signs one for any request that carried a signature",
      ({ machine }) => {
        machine.refusing = { code: "SIGNATURE_REFUSED", detail: "BAD_DIGEST" };
        return Promise.resolve();
      },
    ],
    [
      "a share gateway that names its machine no more, which is the container's own word",
      async ({ world, browser }) => {
        world.gateway.serviceLabels = SERVICE_LABELS;
        browser.startFeed();
        await polled(browser);
      },
    ],
  ])(
    "is said of a revocation that ended in %s, which whoever carries the request can bring about",
    async (_name, withhold) => {
      const made = await connected();
      const { model } = made;
      await withhold(made);

      await model.revokeAll("slack", "", "Slack");

      expect(model.writeError?.message).toBe(NOT_CONFIRMED);
      expect(model.isStopOffered).toBe(true);
    },
  );

  it("offers no stop for a change that gives access, which leaves nothing in doubt", async () => {
    const { machine, model } = await connected();
    machine.isClosed = true;

    await model.toggleConnector("slack-api", "", "slack-chat-write", true);

    expect(model.writeError?.message).toBe(
      "Imbue Studio couldn't apply that change to the workspace. Try again.",
    );
    expect(model.isStopOffered).toBe(false);
  });

  it("offers no stop for a revocation the machine itself refused", async () => {
    const { machine, model } = await connected();
    machine.onOperation = (inner) =>
      inner.path.endsWith("/policy/revoke")
        ? {
            status: 409,
            body: {
              code: "ACCOUNT_NOT_STORED",
              error: "No such account.",
              detail: null,
            },
          }
        : null;

    await model.revokeAll("slack", "", "Slack");

    expect(model.writeError?.message).toBe(
      "That account isn't connected to this workspace any more. Connect it again first.",
    );
    expect(model.isStopOffered).toBe(false);
  });

  it("stops the workspace through the connector, and not through its container", async () => {
    const { world, machine, model, workspaceId } = await connected();
    machine.isClosed = true;
    await model.revokeAll("slack", "", "Slack");
    const machineId = world.connector.machineOf(workspaceId).host_db_id;
    const gatewayLinesBefore = world.gateway.lines().length;

    const stopping = model.stopWorkspace();
    await until(() =>
      world.connector.lines().includes(`POST /workspaces/${machineId}/stop`),
    );
    world.connector.finishStop(workspaceId);
    await world.clock.advance(5_000);
    await stopping;

    expect(model.isStopping).toBe(false);
    expect(model.isStopOffered).toBe(false);
    expect(model.writeError).toBeNull();
    expect(world.gateway.lines()).toHaveLength(gatewayLinesBefore);
  });

  it("goes on offering the stop when the stop itself is refused", async () => {
    const { world, machine, model, workspaceId } = await connected();
    machine.isClosed = true;
    await model.revokeAll("slack", "", "Slack");
    const machineId = world.connector.machineOf(workspaceId).host_db_id;
    world.connector.answerNext(`POST /workspaces/${machineId}/stop`, 503, {
      detail: "not now",
    });

    await model.stopWorkspace();

    // The refusal is said in the words whoever stops a machine gave it.
    expect(model.writeError?.message).toBe("not now");
    expect(model.isStopping).toBe(false);
    expect(model.isStopOffered).toBe(true);
  });

  it("does not offer the stop again when it is refused after the machine went on to take the change", async () => {
    const { world, machine, model, workspaceId } = await connected();
    machine.isClosed = true;
    await model.revokeAll("slack", "", "Slack");
    const machineId = world.connector.machineOf(workspaceId).host_db_id;
    world.connector.answerNext(`POST /workspaces/${machineId}/stop`, 503, {
      detail: "not now",
    });
    machine.isClosed = false;

    const stopping = model.stopWorkspace();
    await model.revokeAll("slack", "", "Slack");
    await stopping;

    expect(machine.lines()).toContain("POST /doorway/v1/policy/revoke");
    expect(model.writeError?.message).toBe("not now");
    expect(model.isStopOffered).toBe(false);
  });

  it("takes the offer back for a workspace the connector holds no machine for, which this client cannot stop", async () => {
    const { world, machine, model, workspaceId } = await connected();
    machine.isClosed = true;
    await model.revokeAll("slack", "", "Slack");
    const machines = world.connector.machines;
    machines.splice(
      machines.indexOf(world.connector.machineOf(workspaceId)),
      1,
    );

    await model.stopWorkspace();

    expect(model.writeError?.message).toBe(
      "This workspace has no machine on Imbue Cloud under this account, so there is nothing to act on from here.",
    );
    expect(model.isStopOffered).toBe(false);
  });
});

describe("a machine that cannot be read from the web", () => {
  it("has its Permissions say the machine was not reached, with nothing drawn as granted", async () => {
    const { machine, permissions } = await scene();
    machine.isClosed = true;
    const model = permissions();

    await model.load();

    expect(model.data).toMatchObject({
      permissions_unavailable: true,
      unavailable_notice: {
        message:
          "Imbue Studio couldn't get this workspace's permissions from its machine. Try again in a moment.",
        remedy: null,
      },
    });
  });

  /** The Permissions of a workspace whose claim named no answer key, so that
   * its record gets none. */
  async function permissionsWithNoAnswerKey(
    world: WebWorld,
    browser: Browser,
  ): Promise<PermissionsModel> {
    world.connector.doorwayAnswerKeyLine = null;
    await operationEnd(
      begun(
        await browser.platform.lifecycle.creation.create({
          host_name: "Alpha",
        }),
      ),
    );
    return new PermissionsModel(world.connector.machines[0].agent_id, {
      platform: browser.platform,
      redraw: () => undefined,
    });
  }

  it("has its Permissions say they are managed from a computer when its record names no answer key", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    const machine = await world.addMachine();
    const model = await permissionsWithNoAnswerKey(world, browser);

    await model.load();

    expect(machine.received).toEqual([]);
    expect(model.data?.unavailable_notice?.message).toBe(
      "This workspace's permissions can't be managed from here yet. Open it in Imbue Studio on a computer and " +
        "manage them there.",
    );
  });

  it("has its Permissions say they can't be reached yet when its gateway names no machine, though its record names no answer key either", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    const model = await permissionsWithNoAnswerKey(world, browser);

    await model.load();

    expect(model.data?.unavailable_notice?.message).toBe(
      "This workspace's permissions can't be reached from here yet. Update the workspace, and make sure it has web " +
        "access, then try again.",
    );
  });

  it("is read again with the key a desktop wrote into the record once the machine's doorway made another, with no poll in between", async () => {
    const { world, browser, workspaceId, machine, permissions } = await scene();
    const model = permissions();
    await model.load();
    // The doorway lost its answer key and made another. The record goes on
    // naming the old key until a desktop's next record sync.
    await machine.remakeAnswerKey();

    await model.load();
    const noticeBeforeTheRecordIsWritten =
      model.data?.unavailable_notice?.message;
    await world.writeRecordSecrets(browser, workspaceId, (held) => ({
      ...held,
      doorway_answer_key: machine.answerKeyLine,
    }));
    await model.load();

    expect(noticeBeforeTheRecordIsWritten).toBe(
      "An answer came that Imbue Studio couldn't verify as this workspace's machine's, so it wasn't used. Open the " +
        "workspace once in Imbue Studio on a computer, then try again.",
    );
    expect(model.data?.permissions_unavailable).toBe(false);
  });

  it("has a request's dialog say the request could not be read, and offer to read it again", async () => {
    const { machine, inbox } = await scene();
    machine.pending = [machineRequest()];
    machine.isClosed = true;
    const { model } = inbox();

    await model.select("req-1");
    const kindBeforeTheReload = model.detail?.kind;
    machine.isClosed = false;
    await model.reloadDetail();

    expect(kindBeforeTheReload).toBe("request_unread");
    expect(model.detail).toMatchObject({
      kind: "predefined",
      request_id: "req-1",
    });
  });

  it("words a request that could not be read from the code its read was refused with", async () => {
    const { machine, inbox } = await scene();
    machine.pending = [machineRequest()];
    machine.isClosed = true;
    const { model } = inbox();

    await model.select("req-1");

    expect(model.detail).toEqual({
      kind: "request_unread",
      error: expect.objectContaining({
        message:
          "Imbue Studio couldn't get this workspace's permissions from its machine. Try again in a moment.",
      }) as unknown,
    });
  });
});

describe("the requests the Permissions tab and a chat's cards read", () => {
  it("lists a workspace's waiting requests from what the feed holds, and asks the machine for none", async () => {
    const { browser, machine, permissions } = await scene();
    machine.catalog = machineCatalog([catalogService()]);
    machine.pending = [machineRequest()];
    browser.startFeed();
    await polled(browser);
    const readBefore = count(machine.lines(), REQUESTS);
    const model = permissions();

    await model.load();

    expect(model.data?.waiting_requests).toEqual([
      {
        id: "req-1",
        title: "Slack",
        reason: "I need to read the channel.",
        service_name: "slack",
      },
    ]);
    expect(count(machine.lines(), REQUESTS)).toBe(readBefore);
  });

  it("answers a chat's cards the verdicts its workspace's machine recorded", async () => {
    const { browser, workspaceId, machine } = await scene();
    machine.resolved = [
      {
        request_id: "req-a",
        agent_id: CHAT_ID,
        kind: "predefined",
        verdict: "GRANTED",
        resolved_at: "2026-11-25T10:00:00Z",
      },
      {
        request_id: "req-b",
        agent_id: CHAT_ID,
        kind: "predefined",
        verdict: "DENIED",
        resolved_at: "2026-11-25T10:01:00Z",
      },
    ];

    const entries = await fetchPermissionResolutionEntries(
      workspaceId,
      browser.platform,
    );

    expect(entries).toEqual([
      { requestId: "req-a", resolution: "granted" },
      { requestId: "req-b", resolution: "denied" },
    ]);
  });
});
