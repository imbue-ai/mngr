import { beforeEach, describe, expect, it } from "vitest";
import {
  awsCatalogService,
  catalogScope,
  catalogService,
  machineCatalog,
  machineSnapshot,
} from "../platform/machine/fixtures.testing";
import type {
  CatalogService,
  CatalogSignIn,
  CredentialsCheckAnswer,
  MachineCatalog,
  MachineSnapshot,
  PermissionRequest,
} from "../platform/machine/operations";
import { DENIAL_NOT_RECORDED_TITLE, REGISTRATION_NOT_REMOVED_TITLE } from "../machine/wording";
import {
  chromeMissingOutcome,
  jsonResponse,
  settle,
  signInSessionOf,
  withMachineCredentials,
  withoutComputer,
} from "../testing";
import type { ErrorDialogRequest } from "./errorDialog";
import type { InboxModelOptions } from "./inbox";
import {
  inboxBackend,
  inboxCatalog,
  machineRoute,
  slackRequest,
  slackService,
  slackSnapshot,
  writesOf,
} from "./inbox.testing";
import type { InboxWorld, SentRequest } from "./inbox.testing";
import { forgetWarmedRequestDetails, readWarmedRequestDetail, warmRequestDetail } from "./requestDetailPrefetch";
import { PermissionsModel } from "./workspacePermissions";
import { slackConnection } from "./workspacePermissions.testing";
import {
  InboxModel,
  expandSharePathHome,
  isSharePathWithinRoots,
  submittedPermissions,
} from "./inbox";
import type {
  FileSharingPermissionDetail,
  ManualCredentialsPrompt,
  PredefinedPermissionDetail,
  ResolvedRequest,
} from "./inbox";

/** What a suite's backend answers a request with in place of its own answer, or null to leave it its own. */
type Answer = (sent: SentRequest) => Response | Promise<Response> | null;

const WORKSPACE = "agent-alpha";

// The workspace a request belongs to is NOT the agent that filed it --
// latchkey requests come from the workspace's system-services sibling -- so the
// two ids are kept distinct here: "agent-alpha" holds a request "agent-1" filed.
const REQUEST_A = slackRequest();
const REQUEST_B = slackRequest({
  request_id: "evt-b",
  workspace_id: "agent-beta",
  workspace_name: "beta",
  workspace_accent: "#654321",
});

const LIST = "GET /ui/api/requests";

const NEW_ACCOUNT = ":new-account";

const GONE_MESSAGE = "It may have expired, or it was opened from an old link.";

const SLACK_GRANTED = "Your permission request for Slack was granted with the following permissions: slack-read-all.";

const GRANT_NOT_SAVED = "Imbue Studio couldn't save this permission just now. *Try approving again in a moment.*";

const SLACK_NOT_APPLIED =
  "Imbue Studio couldn't apply this permission to the workspace, so the agent can't use Slack yet. " +
  "The request is still waiting -- try approving again.";

function grantedNotice(sentence: string, requestId = "evt-a"): string {
  return `${sentence} (resolution: granted, request_id: ${requestId})`;
}

function deniedNotice(sentence: string, requestId = "evt-a"): string {
  return `${sentence} (resolution: denied, request_id: ${requestId})`;
}

/** One of the machine's operations as the backend records it. */
function operation(name: string, body: unknown, workspaceId = WORKSPACE): SentRequest {
  return { path: machineRoute(workspaceId, name), method: "POST", body, isKeptAlive: false };
}

/** A verdict as the backend records it. A denial outlives the page that sent it. */
function verdict(word: "GRANTED" | "DENIED", notice: string, requestId = "evt-a", workspaceId = WORKSPACE): SentRequest {
  return {
    ...operation(`requests/${requestId}/resolve`, { verdict: word, notice }, workspaceId),
    isKeptAlive: word === "DENIED",
  };
}

/** The key `answering` knows one of the machine's operations by. */
function post(name: string, workspaceId = WORKSPACE): string {
  return `POST ${machineRoute(workspaceId, name)}`;
}

function calls(sent: readonly SentRequest[]): string[] {
  return sent.map((request) => `${request.method} ${request.path}`);
}

/** Answers for the requests named, by method and path; every other request is left to the backend. */
function answering(byRoute: Record<string, Answer>): Answer {
  return (sent) => {
    const key = `${sent.method} ${sent.path}`;
    return Object.hasOwn(byRoute, key) ? byRoute[key](sent) : null;
  };
}

/** An operation's refusal, as a machine or the backend answers one. */
function refusal(code: string, status: number, detail: string | null = null): Response {
  return jsonResponse({ code, error: `The operation was refused: ${code}.`, detail }, status);
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve: (value: T) => void = () => undefined;
  const promise = new Promise<T>((fulfil) => {
    resolve = fulfil;
  });
  return { promise, resolve };
}

interface Opened {
  model: InboxModel;
  sent: SentRequest[];
}

function makeModel(world: InboxWorld, answer?: Answer, options: Partial<InboxModelOptions> = {}): Opened {
  const { platform, sent } = inboxBackend(world, answer);
  return { model: new InboxModel({ ...options, platform }), sent };
}

/** Let the check of the dialog's accounts answer. */
async function checkAnswered(model: InboxModel): Promise<void> {
  for (let turn = 0; turn < 10 && model.isAccountCheckRunning; turn += 1) await settle();
}

/** Let `isTrue` come about, for a step of an approval the test holds open. */
async function until(isTrue: () => boolean): Promise<void> {
  for (let turn = 0; turn < 10 && !isTrue(); turn += 1) await settle();
  expect(isTrue()).toBe(true);
}

/** A model with a request's dialog on screen and the check of its accounts answered. */
async function openRequest(
  world: InboxWorld,
  answer?: Answer,
  options: Partial<InboxModelOptions> = {},
  requestId = "evt-a",
): Promise<Opened> {
  const opened = makeModel(world, answer, options);
  await opened.model.select(requestId);
  await checkAnswered(opened.model);
  return opened;
}

function predefinedDetailOf(model: InboxModel): PredefinedPermissionDetail {
  const detail = model.detail;
  if (detail === null || detail.kind !== "predefined") throw new Error("The dialog on screen is not a predefined one.");
  return detail;
}

/** A machine that stores Slack's default account, which works: the request is granted with no sign-in. */
function slackWorld(overrides: Partial<InboxWorld> = {}): InboxWorld {
  return { requests: [REQUEST_A, REQUEST_B], ...overrides };
}

/** A machine nothing is signed in to: the dialog offers only the sign-in, so Approve opens a browser. */
function signInWorld(overrides: Partial<InboxWorld> = {}): InboxWorld {
  return slackWorld({ snapshot: machineSnapshot(), ...overrides });
}

/** The catalog of these suites with Slack's sign-in changed. */
function slackCatalog(signIn: Partial<CatalogSignIn>): MachineCatalog {
  const slack = slackService();
  return machineCatalog([{ ...slack, sign_in: { ...slack.sign_in, ...signIn } }, awsCatalogService()]);
}

/** What a platform whose sign-in browser takes time to make ready was told and asked. */
interface SignInPreparation {
  /** The workspaces a sign-in was said to be likely for, oldest first. */
  preparedFor: string[];
  /** How many times the session the platform holds was given up. */
  cancelCount: number;
}

/** A model over a platform that records what it is told of sign-ins to come. While `isSignInAsked` is false the
 * platform's session is of a browser nobody has asked a sign-in of. */
function makeModelPreparing(
  world: InboxWorld,
  answer?: Answer,
  isSignInAsked = false,
): Opened & { preparation: SignInPreparation } {
  const { platform, sent } = inboxBackend(world, answer);
  const preparation: SignInPreparation = { preparedFor: [], cancelCount: 0 };
  const session = signInSessionOf({
    service: isSignInAsked ? "Slack" : null,
    phase: isSignInAsked ? "SIGNING_IN" : "PREPARING",
    cancel: () => {
      preparation.cancelCount += 1;
    },
  });
  const preparing = withMachineCredentials(platform, {
    prepareSignIn: (workspaceId: string) => {
      preparation.preparedFor.push(workspaceId);
    },
    signInSession: () => (preparation.preparedFor.length === 0 ? null : session),
  });
  return { model: new InboxModel({ platform: preparing }), sent, preparation };
}

/** A machine that stores two accounts of a service. */
function twoAccountsOf(service: string): MachineSnapshot {
  return machineSnapshot({
    accounts: [
      { service, account: "alice@x", credential_type: "manual" },
      { service, account: "bob@x", credential_type: "manual" },
    ],
  });
}

/** What the check says of those two: the first works, the second does not. */
const SECOND_ACCOUNT_STALE: CredentialsCheckAnswer = {
  accounts: [
    { account: "alice@x", status: "VALID" },
    { account: "bob@x", status: "INVALID" },
  ],
};

const AWS_PROMPT: ManualCredentialsPrompt = {
  parameters: [
    { name: "access-key-id", label: "Access key id" },
    { name: "secret-access-key", label: "Secret access key" },
  ],
  message:
    "AWS does not support browser sign-in, so Imbue Studio needs the access key id and secret access key. " +
    "Get them from AWS, then Approve stores them and grants the permission.",
};

// A service with no browser sign-in: the connected account is fine, the one
// whose credentials went bad and the new-account choice need credentials typed in.
function awsWorld(overrides: Partial<InboxWorld> = {}): InboxWorld {
  return {
    requests: [slackRequest({ payload: { scope: "aws-api", permissions: ["aws-s3"], account: "bob@x" } })],
    snapshot: twoAccountsOf("aws"),
    check: SECOND_ACCOUNT_STALE,
    ...overrides,
  };
}

/** A second request of the same workspace, for a service that is connected by typing its credentials. */
const AWS_REQUEST_B = slackRequest({
  request_id: "evt-b",
  payload: { scope: "aws-api", permissions: ["aws-s3"], account: "bob@x" },
});

const AWS_VALUES = { "access-key-id": "AKIA-4471", "secret-access-key": "shh-9013" };

function typeAwsCredentials(model: InboxModel): void {
  model.manualCredentialValues["access-key-id"] = AWS_VALUES["access-key-id"];
  model.manualCredentialValues["secret-access-key"] = AWS_VALUES["secret-access-key"];
}

const GITHUB_PROMPT: ManualCredentialsPrompt = {
  parameters: [{ name: "token", label: "Token" }],
  message: "Imbue Studio needs a token for GitHub. Get it from GitHub, then Approve stores it and grants the permission.",
};

function githubService(credentialFields: readonly string[] = ["token"]): CatalogService {
  return catalogService({
    name: "github",
    display_name: "GitHub",
    scopes: [
      catalogScope({
        scope: "github-api",
        display_name: "GitHub",
        permissions: [{ name: "github-read", description: null, is_implicit: false }],
      }),
    ],
    sign_in: { is_browser_supported: true, is_system_browser_supported: false, credential_fields: credentialFields },
  });
}

function githubRequest(requestId = "evt-a"): PermissionRequest {
  return slackRequest({
    request_id: requestId,
    payload: { scope: "github-api", permissions: ["github-read"], account: "bob@x" },
  });
}

// A service that can connect either way: the sign-in is the default, and the
// form is there for a user who would rather paste a token.
function githubWorld(overrides: Partial<InboxWorld> = {}): InboxWorld {
  return {
    requests: [githubRequest()],
    snapshot: twoAccountsOf("github"),
    catalog: machineCatalog([githubService()]),
    check: SECOND_ACCOUNT_STALE,
    ...overrides,
  };
}

/** A request that also asks for Slack's requests to leave through this computer. */
function proxyRequest(requestId = "evt-a"): PermissionRequest {
  return slackRequest({ request_id: requestId, payload: { ...REQUEST_A.payload, proxy: true } });
}

/** A computer that knows its own device id. */
const THIS_COMPUTER = {
  device_id: "host-here",
  hostname: "here",
  home_dir: "/home/me",
  is_command_execution_enabled: false,
  is_folder_sync_supported: true,
};

// A proxy can be set only for a workspace on a machine of its own, from a
// computer that knows its own device id.
function proxyWorld(overrides: Partial<InboxWorld> = {}): InboxWorld {
  return {
    requests: [proxyRequest()],
    snapshot: slackSnapshot({ is_store_shared: false }),
    thisComputer: THIS_COMPUTER,
    ...overrides,
  };
}

const FILE_DETAIL: FileSharingPermissionDetail = {
  kind: "file_sharing",
  request_id: "evt-a",
  agent_id: "agent-1",
  ws_name: "alpha",
  rationale: "summarize",
  file_path: "/home/user/doc.txt",
  access: "READ",
  access_human_label: "read-only",
  allowed_roots: ["/home/user", "/tmp/shared"],
  home_dir: "/home/user",
  is_sync_supported: true,
  is_sync_requested: false,
  sync_conflict: "NEWER",
  sync_unavailable_reason: "",
  is_edited_path_shareable: true,
};

const FILE_REQUEST = slackRequest({
  kind: "file-sharing",
  payload: { path: "/home/user/doc.txt", access: "READ" },
  rationale: "summarize",
});

const FILE_GRANT = "POST /requests/evt-a/grant";
const FILE_DENY = "POST /requests/evt-a/deny";

/** A request for a computer's own feature, whose dialog the backend computes. */
function fileWorld(detail: Partial<FileSharingPermissionDetail> = {}): InboxWorld {
  return { requests: [FILE_REQUEST, REQUEST_B], details: { "evt-a": { ...FILE_DETAIL, ...detail } } };
}

beforeEach(() => {
  forgetWarmedRequestDetails();
});

describe("share path helpers", () => {
  it("expands a leading tilde to the home dir but leaves ~user alone", () => {
    expect(expandSharePathHome("~/notes.txt", "/home/u")).toBe(
      "/home/u/notes.txt",
    );
    expect(expandSharePathHome("~", "/home/u")).toBe("/home/u");
    expect(expandSharePathHome("~other/x", "/home/u")).toBe("~other/x");
    expect(expandSharePathHome("~/x", "")).toBe("~/x");
  });

  it("accepts paths at or beneath a root, case-insensitively, and rejects others", () => {
    const roots = ["/home/User", "/tmp/shared/"];
    expect(isSharePathWithinRoots("/home/user/doc.txt", roots)).toBe(true);
    expect(isSharePathWithinRoots("/home/user", roots)).toBe(true);
    expect(isSharePathWithinRoots("/tmp/shared/x", roots)).toBe(true);
    expect(isSharePathWithinRoots("/etc/passwd", roots)).toBe(false);
    expect(isSharePathWithinRoots("/home/username-else", roots)).toBe(false);
    expect(isSharePathWithinRoots("", roots)).toBe(false);
  });
});

describe("wildcard exclusivity", () => {
  it("drops the specific permissions from the submitted set whenever the wildcard is in it", () => {
    expect(
      submittedPermissions(new Set(["slack-read-all", "any"]), "any"),
    ).toEqual(["any"]);
    expect(
      submittedPermissions(new Set(["any", "slack-read-all"]), "any"),
    ).toEqual(["any"]);
    expect(submittedPermissions(new Set(["slack-read-all"]), "any")).toEqual([
      "slack-read-all",
    ]);
    // A detail with no wildcard submits its selection untouched.
    expect(submittedPermissions(new Set(["slack-read-all", ""]), "")).toEqual([
      "slack-read-all",
      "",
    ]);
  });
});

describe("InboxModel", () => {
  /** A clock the model reads instead of Date.now, so the paced list retry can
   * be moved through without waiting on it. */
  function makeClock(): { nowMs: () => number; advance: (ms: number) => void } {
    let now = 1_000;
    return {
      nowMs: () => now,
      advance: (ms: number) => {
        now += ms;
      },
    };
  }

  function listReads(sent: readonly SentRequest[]): number {
    return calls(sent).filter((call) => call === LIST).length;
  }

  it("opens on a warmed request without reading it again", async () => {
    // The pending set starts this read; the click must spend that, not start a
    // second one -- for a remote machine it is a round trip to it, which is the
    // whole reason it is warmed early.
    const { model, sent } = makeModel(slackWorld());
    warmRequestDetail("evt-a", WORKSPACE, inboxBackend(slackWorld()).platform);

    await model.select("evt-a");
    await checkAnswered(model);

    expect(model.detail?.kind).toBe("predefined");
    expect([...model.checkedPermissions]).toEqual(["slack-read-all"]);
    // No read of its own: the warm answered, and all that is left to ask is
    // whether the accounts it offers still work.
    expect(calls(sent)).toEqual([post("credentials/check")]);
    expect(model.isDetailLoading).toBe(false);
  });

  it("reads the machine again for a dialog opened after the Permissions pane disconnected an account", async () => {
    // The warm was read while Slack's account was stored. A dialog drawn from
    // it would offer that account, and every Approve would be refused.
    const world = slackWorld();
    const { platform, sent } = inboxBackend(world, (request) => {
      if (request.path === machineRoute(WORKSPACE, "credentials/clear")) world.snapshot = machineSnapshot();
      return null;
    });
    warmRequestDetail("evt-a", WORKSPACE, platform);
    await readWarmedRequestDetail("evt-a");
    const pane = new PermissionsModel(WORKSPACE, { platform, redraw: () => undefined });

    await pane.disconnect(slackConnection());
    const before = sent.length;
    const model = new InboxModel({ platform });
    await model.select("evt-a");

    expect(calls(sent.slice(before))).toContain(`GET ${machineRoute(WORKSPACE, "snapshot")}`);
    expect(predefinedDetailOf(model).account_choices.map((choice) => choice.label)).toEqual(["Sign in"]);
  });

  it("reads the machine again for a dialog opened after an approval that stopped", async () => {
    // A dialog drawn from a read made before the approval would not show an
    // account it connected or a service it registered before it stopped.
    const { platform, sent } = inboxBackend(
      slackWorld(),
      answering({ [post("policy/grant")]: () => refusal("STORE_UNAVAILABLE", 503) }),
    );
    warmRequestDetail("evt-a", WORKSPACE, platform);
    await readWarmedRequestDetail("evt-a");
    const first = new InboxModel({ platform });
    await first.select("evt-a");
    await checkAnswered(first);

    await first.approve();
    const before = sent.length;
    const reopened = new InboxModel({ platform });
    await reopened.select("evt-a");

    expect(first.approvalError).not.toBeNull();
    expect(calls(sent.slice(before))).toContain(`GET ${machineRoute(WORKSPACE, "snapshot")}`);
  });

  it("falls back to its own read when the warm failed", async () => {
    // A warm that failed says nothing about why, so the open asks for real and
    // reports whatever it finds rather than showing the warm's silence.
    const { model, sent } = makeModel(slackWorld());
    warmRequestDetail("evt-a", WORKSPACE, inboxBackend({ requests: [] }).platform);

    await model.select("evt-a");

    expect(model.detail?.kind).toBe("predefined");
    expect(calls(sent)).toContain(`GET ${machineRoute(WORKSPACE, "requests/evt-a")}`);
  });

  it("loads the card list and seeds detail state on selection", async () => {
    const { model } = makeModel(slackWorld());
    await model.loadList();
    expect(model.cards).toEqual([
      { id: "evt-a", ws_name: "alpha", accent: "#123456", workspace_agent_id: "agent-alpha", refusal_notice: null },
      { id: "evt-b", ws_name: "beta", accent: "#654321", workspace_agent_id: "agent-beta", refusal_notice: null },
    ]);

    await model.select("evt-a");
    await checkAnswered(model);

    expect(model.detail?.kind).toBe("predefined");
    expect([...model.checkedPermissions]).toEqual(["slack-read-all"]);
    expect(model.selectedAccount).toBe("");
    expect(model.isApproveAllowed()).toBe(true);
  });

  it("builds the dialog from the request and the workspace's machine", async () => {
    const { model, sent } = await openRequest(slackWorld());

    expect(calls(sent)).toEqual(
      expect.arrayContaining([
        LIST,
        `GET ${machineRoute(WORKSPACE, "requests/evt-a")}`,
        `GET ${machineRoute(WORKSPACE, "snapshot")}`,
        `GET ${machineRoute(WORKSPACE, "catalog")}`,
        "GET /ui/api/this-computer",
      ]),
    );
    expect(predefinedDetailOf(model)).toMatchObject({
      request_id: "evt-a",
      agent_id: "agent-1",
      ws_name: "alpha",
      rationale: "read the channel",
      scope: "slack-api",
      display_name: "Slack",
      service_name: "slack",
      checked_permissions: ["slack-read-all"],
      selected_account_value: "",
      proxy: null,
    });
    expect(predefinedDetailOf(model).account_choices.map((choice) => choice.label)).toEqual([
      "Default account",
      "Add account",
    ]);
  });

  it("reads a request through the workspace the app already knows, without waiting for the list", async () => {
    const { model, sent } = makeModel(slackWorld(), undefined, {
      workspaceIdOf: (requestId) => (requestId === "evt-a" ? WORKSPACE : null),
    });

    await model.select("evt-a");

    expect(model.detail?.kind).toBe("predefined");
    expect(listReads(sent)).toBe(0);
  });

  it("opens every request on its summary, including the one after an Adjust", async () => {
    const { model } = await openRequest(slackWorld());
    expect(model.isPermissionEditorShown).toBe(false);

    model.showPermissionEditor();
    expect(model.isPermissionEditorShown).toBe(true);

    await model.select("evt-a");
    expect(model.isPermissionEditorShown).toBe(false);
  });

  it("surfaces a failed list load and retries it, but no faster than its own pace", async () => {
    // The notice promises an automatic retry, and the page reconciles from the
    // requests store on EVERY redraw -- so an unpaced retry is a machine whose
    // gateway is down being asked for its list once per frame.
    let isServerUp = false;
    const clock = makeClock();
    const { model, sent } = makeModel(
      { requests: [REQUEST_A] },
      answering({ [LIST]: () => (isServerUp ? null : jsonResponse({ error: "boom" }, 503)) }),
      { nowMs: clock.nowMs },
    );

    await model.loadList();
    expect(model.listErrorMessage).toBe("Imbue Studio couldn't load your requests.");
    // The load attempt completed, so the page's live-refresh gate must open.
    expect(model.isListLoaded).toBe(true);
    expect(listReads(sent)).toBe(1);

    // Redraw after redraw while it is still down: no further asking.
    await model.refreshIfPendingChanged(["evt-a"]);
    await model.refreshIfPendingChanged(["evt-a"]);
    await model.refreshIfPendingChanged(["evt-b"]);
    expect(listReads(sent)).toBe(1);
    expect(model.listErrorMessage).not.toBeNull();

    // Once the pace allows it, the SAME pending set retries and clears the error.
    clock.advance(5_000);
    isServerUp = true;
    await model.refreshIfPendingChanged(["evt-a"]);
    expect(listReads(sent)).toBe(2);
    expect(model.listErrorMessage).toBeNull();
    expect(model.cards.map((card) => card.id)).toEqual(["evt-a"]);
    model.dispose();
  });

  it("joins a list load already in flight rather than starting a second", async () => {
    const { model, sent } = makeModel(slackWorld());

    await Promise.all([model.loadList(), model.loadList()]);

    expect(listReads(sent)).toBe(1);
  });

  it("marks the list load failed when the fetch itself throws", async () => {
    const { model } = makeModel(
      slackWorld(),
      answering({
        [LIST]: () => {
          throw new Error("network down");
        },
      }),
    );

    await model.loadList();

    expect(model.listErrorMessage).toBe("Imbue Studio couldn't load your requests.");
    expect(model.isListLoaded).toBe(true);
    model.dispose();
  });

  it("offers no button for a refusal's remedy this build does not know", async () => {
    const { model } = makeModel({
      requests: [
        slackRequest({ refusal_notice: { message: "Not from here.", detail: "why", remedy: "DO_A_BACKFLIP" } }),
      ],
    });

    await model.loadList();

    expect(model.cards[0].refusal_notice).toEqual({ message: "Not from here.", detail: "why", remedy: null });
  });

  it("starts a request that asks for the proxy with it on, and routes the service through this computer", async () => {
    const { model, sent } = await openRequest(proxyWorld());
    expect(predefinedDetailOf(model).proxy).toEqual({
      resulting_route: ["host-here", "self"],
      desktops: [{ device_id: "host-here", is_this_computer: true }],
    });
    expect(model.isProxyOn).toBe(true);

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("policy/grant", { scope: "slack-api", account: "", permissions: ["slack-read-all"] }),
      operation("policy/route", { service: "slack", route: ["host-here", "self"] }),
      verdict(
        "GRANTED",
        grantedNotice(
          `${SLACK_GRANTED} Requests to Slack now leave from the desktop host-here, then your machine itself.`,
        ),
      ),
    ]);
  });

  it("puts this computer ahead of the route the service already has", async () => {
    const { model, sent } = await openRequest(
      proxyWorld({
        snapshot: slackSnapshot({ is_store_shared: false, routes: [{ service: "slack", route: ["host-other", "self"] }] }),
      }),
    );

    await model.approve();

    expect(writesOf(sent)).toContainEqual(
      operation("policy/route", { service: "slack", route: ["host-here", "host-other", "self"] }),
    );
  });

  it("sets no route once the proxy was switched off, and tells the agent so", async () => {
    const { model, sent } = await openRequest(proxyWorld());

    model.isProxyOn = false;
    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("policy/grant", { scope: "slack-api", account: "", permissions: ["slack-read-all"] }),
      verdict(
        "GRANTED",
        grantedNotice(`${SLACK_GRANTED} The proxy you asked for was not set up: the user turned it off.`),
      ),
    ]);
  });

  it("sets no route, and says nothing of one, for a request that did not ask for a proxy", async () => {
    const { model, sent } = await openRequest(proxyWorld({ requests: [REQUEST_A] }));
    expect(model.isProxyOn).toBe(false);

    await model.approve();

    expect(calls(writesOf(sent))).toEqual([post("policy/grant"), post("requests/evt-a/resolve")]);
    expect(writesOf(sent)[1]).toEqual(verdict("GRANTED", grantedNotice(SLACK_GRANTED)));
  });

  it("offers no switch where no proxy can be set, and tells the agent why none was", async () => {
    // A workspace whose credentials live in this computer's own store runs
    // here, so there is nothing to send through this computer.
    const { model, sent } = await openRequest(
      proxyWorld({ snapshot: slackSnapshot({ is_store_shared: true }) }),
    );
    expect(predefinedDetailOf(model).proxy).toBeNull();
    expect(model.isProxyOn).toBe(false);

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("policy/grant", { scope: "slack-api", account: "", permissions: ["slack-read-all"] }),
      verdict(
        "GRANTED",
        grantedNotice(
          `${SLACK_GRANTED} The proxy you asked for was not set up: This workspace does not run on a machine of ` +
            "its own that Imbue Studio has set up from this computer, so its requests cannot be sent through this computer.",
        ),
      ),
    ]);
  });

  it("offers no switch for a service whose route already names this computer, and tells the agent nothing changed", async () => {
    const { model, sent } = await openRequest(
      proxyWorld({
        snapshot: slackSnapshot({ is_store_shared: false, routes: [{ service: "slack", route: ["host-here", "self"] }] }),
      }),
    );
    expect(predefinedDetailOf(model).proxy).toBeNull();

    await model.approve();

    expect(calls(writesOf(sent))).toEqual([post("policy/grant"), post("requests/evt-a/resolve")]);
    expect(writesOf(sent)[1]).toEqual(
      verdict(
        "GRANTED",
        grantedNotice(
          `${SLACK_GRANTED} Requests to Slack already leave from the desktop host-here, then your machine itself, ` +
            "so the proxy you asked for changed nothing.",
        ),
      ),
    );
  });

  it("starts each next request's proxy from that request's default", async () => {
    const { model } = makeModel(
      proxyWorld({
        requests: [proxyRequest(), proxyRequest("evt-b"), slackRequest({ request_id: "evt-c" })],
      }),
    );
    await model.select("evt-a");
    model.isProxyOn = false;

    await model.select("evt-b");
    expect(model.isProxyOn).toBe(true);

    await model.select("evt-c");
    expect(model.isProxyOn).toBe(false);
  });

  it("writes the grant, records the verdict with the agent's notice, and closes, leaving the rest alone", async () => {
    // The reader opened THIS request. Swapping the next pending one in under
    // the click that answered it would answer a question nobody had asked yet.
    let closed = false;
    const { model, sent } = await openRequest(slackWorld(), undefined, {
      onClose: () => {
        closed = true;
      },
    });
    const readsBefore = calls(sent).filter((call) => call.startsWith("GET")).length;

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("policy/grant", { scope: "slack-api", account: "", permissions: ["slack-read-all"] }),
      verdict("GRANTED", grantedNotice(SLACK_GRANTED)),
    ]);
    expect(closed).toBe(true);
    // Never re-selected: nothing of evt-b, or of anything else, was read.
    expect(model.selectedId).toBe("evt-a");
    expect(calls(sent).filter((call) => call.startsWith("GET"))).toHaveLength(readsBefore);
  });

  it("grants only the wildcard when a specific permission was ticked before it", async () => {
    const { model, sent } = await openRequest(slackWorld());
    // The dialog arrives with the specific permission already ticked, and it
    // stays in the set under the wildcard.
    expect([...model.checkedPermissions]).toEqual(["slack-read-all"]);
    model.flipPermission("any", true);
    expect([...model.checkedPermissions]).toEqual(["slack-read-all", "any"]);

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("policy/grant", { scope: "slack-api", account: "", permissions: ["any"] }),
      verdict(
        "GRANTED",
        grantedNotice("Your permission request for Slack was granted with the following permissions: any."),
      ),
    ]);
  });

  it("grants every other permission when one is turned off under the wildcard", async () => {
    const { model, sent } = await openRequest(slackWorld());
    model.flipPermission("any", true);

    model.flipPermission("slack-read-all", false);
    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("policy/grant", { scope: "slack-api", account: "", permissions: ["slack-chat-write"] }),
      verdict(
        "GRANTED",
        grantedNotice("Your permission request for Slack was granted with the following permissions: slack-chat-write."),
      ),
    ]);
  });

  it("leaves nothing ticked once the only other permission is turned off under the wildcard", async () => {
    const { model } = await openRequest(awsWorld());
    expect(predefinedDetailOf(model).permission_groups.flatMap((group) => group.rows.map((row) => row.permission))).toEqual([
      "any",
      "aws-s3",
    ]);
    model.flipPermission("any", true);

    model.flipPermission("aws-s3", false);

    expect([...model.checkedPermissions]).toEqual([]);
  });

  it("grants what the user ticked, to the account they picked", async () => {
    const { model, sent } = await openRequest(awsWorld());
    model.selectedAccount = "alice@x";

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("policy/grant", { scope: "aws-api", account: "alice@x", permissions: ["aws-s3"] }),
      verdict(
        "GRANTED",
        grantedNotice(
          "Your permission request for AWS was granted for account 'alice@x' with the following permissions: aws-s3.",
        ),
      ),
    ]);
  });

  it("shows the credential form as soon as an account that needs credentials is selected", async () => {
    const { model, sent } = await openRequest(awsWorld());

    expect(predefinedDetailOf(model).account_choices).toEqual([
      {
        value: "alice@x",
        label: "alice@x",
        hint: "",
        is_credential_setup_needed: false,
        is_account_name_needed: false,
        is_stored: true,
      },
      {
        value: "bob@x",
        label: "bob@x",
        hint: "needs credentials",
        is_credential_setup_needed: true,
        is_account_name_needed: false,
        is_stored: true,
      },
      {
        value: NEW_ACCOUNT,
        label: "Add account",
        hint: "",
        is_credential_setup_needed: true,
        is_account_name_needed: true,
        is_stored: false,
      },
    ]);
    // No Approve click needed: the form is part of the dialog.
    expect(model.manualCredentialsPrompt()).toEqual(AWS_PROMPT);
    expect(model.isManualAccountNameNeeded()).toBe(false);
    // ...and Approve stays disabled while it is empty.
    expect(model.isApproveAllowed()).toBe(false);
    expect(writesOf(sent)).toEqual([]);
  });

  it("hides the credential form when a connected account is selected instead", async () => {
    const { model } = await openRequest(awsWorld());

    model.selectedAccount = "alice@x";

    expect(model.manualCredentialsPrompt()).toBeNull();
    expect(model.isApproveAllowed()).toBe(true);
  });

  it("never shows a credential form for a service that signs in through a browser", async () => {
    const { model } = await openRequest(slackWorld());

    expect(model.manualCredentialsPrompt()).toBeNull();
  });

  it("offers typed credentials beside the sign-in, and starts on the sign-in", async () => {
    const { model } = await openRequest(githubWorld());

    expect(model.isManualCredentialEntryOffered()).toBe(true);
    // The form stays out of the way until asked for, so Approve signs in.
    expect(model.manualCredentialsPrompt()).toBeNull();
    expect(model.isBrowserSignInPending()).toBe(true);
    expect(model.isApproveAllowed()).toBe(true);
  });

  /** GitHub's two accounts, the second of which the machine holds through the GitHub app. */
  function secondAccountThroughTheApp(): MachineSnapshot {
    return machineSnapshot({
      accounts: [
        { service: "github", account: "alice@x", credential_type: "authorizationBearer" },
        { service: "github", account: "bob@x", credential_type: "oauth" },
      ],
    });
  }

  it("signs in to GitHub with a created token unless the GitHub app is chosen", async () => {
    const signInAnswer = answering({
      [post("credentials/sign-in")]: () => jsonResponse({ snapshot: twoAccountsOf("github"), account: "bob@x" }),
    });
    const signInOf = (sent: readonly SentRequest[]): unknown =>
      writesOf(sent).find((write) => write.path === machineRoute(WORKSPACE, "credentials/sign-in"))?.body;

    const byDefault = await openRequest(githubWorld(), signInAnswer);
    expect(byDefault.model.isGithubAppOffered()).toBe(true);
    expect(byDefault.model.isGithubAppSignInPending()).toBe(false);
    await byDefault.model.approve();
    expect(signInOf(byDefault.sent)).toEqual({
      service: "github",
      account: "bob@x",
      is_new_account: false,
      method: null,
    });

    const throughTheApp = await openRequest(githubWorld(), signInAnswer);
    throughTheApp.model.chooseGithubApp(true);
    expect(throughTheApp.model.isGithubAppSignInPending()).toBe(true);
    await throughTheApp.model.approve();
    expect(signInOf(throughTheApp.sent)).toEqual({
      service: "github",
      account: "bob@x",
      is_new_account: false,
      method: "APP",
    });
  });

  it("signs an account held through the GitHub app in through it again, until told otherwise", async () => {
    const { model } = await openRequest(githubWorld({ snapshot: secondAccountThroughTheApp() }));

    // bob@x, the account selected, is the one the app was authorized as.
    expect(model.isGithubAppSignInPending()).toBe(true);
    // Another account starts from the token, as every new one does.
    model.selectedAccount = NEW_ACCOUNT;
    expect(model.isGithubAppSignInPending()).toBe(false);
    model.selectedAccount = "bob@x";

    model.chooseGithubApp(false);
    expect(model.isGithubAppSignInPending()).toBe(false);
  });

  it("offers the GitHub app only for a GitHub sign-in, with or without a computer", async () => {
    // Slack signs in through a browser too, and has no app.
    expect((await openRequest(signInWorld())).model.isGithubAppOffered()).toBe(false);
    // A token typed in is no sign-in.
    const typing = await openRequest(githubWorld());
    typing.model.chooseManualCredentialEntry();
    expect(typing.model.isGithubAppOffered()).toBe(false);
    // An account that works needs none.
    const connected = await openRequest(githubWorld());
    connected.model.selectedAccount = "alice@x";
    expect(connected.model.isGithubAppOffered()).toBe(false);
    // A client with no computer authorizes the app in the browser its sign-in runs in.
    const { platform } = inboxBackend(githubWorld());
    const onTheWeb = new InboxModel({ platform: withoutComputer(platform, { hasServiceSignIn: true }) });
    await onTheWeb.select("evt-a");
    await checkAnswered(onTheWeb);
    expect(onTheWeb.isBrowserSignInPending()).toBe(true);
    expect(onTheWeb.isGithubAppOffered()).toBe(true);
    onTheWeb.chooseGithubApp(true);
    expect(onTheWeb.isGithubAppSignInPending()).toBe(true);
  });

  it("starts each request on its own way of signing in to GitHub", async () => {
    const { model } = await openRequest(githubWorld({ requests: [githubRequest(), githubRequest("evt-b")] }));
    model.chooseGithubApp(true);

    await model.select("evt-b");
    await checkAnswered(model);

    expect(model.isGithubAppSignInPending()).toBe(false);
  });

  it("swaps the sign-in for the credential form on request, and back", async () => {
    const { model } = await openRequest(githubWorld());

    model.chooseManualCredentialEntry();

    expect(model.manualCredentialsPrompt()).toEqual(GITHUB_PROMPT);
    expect(model.isBrowserSignInPending()).toBe(false);
    expect(model.isApproveAllowed(), "nothing typed yet").toBe(false);
    model.manualCredentialValues.token = "ghp-7a1c";
    expect(model.isApproveAllowed()).toBe(true);

    model.chooseBrowserSignIn();

    expect(model.manualCredentialsPrompt()).toBeNull();
    expect(model.isBrowserSignInPending()).toBe(true);
    expect(model.isApproveAllowed()).toBe(true);
  });

  it("stores the typed values only when typing them was chosen, and signs in otherwise", async () => {
    const granted = verdict(
      "GRANTED",
      grantedNotice(
        "Your permission request for GitHub was granted for account 'bob@x' with the following permissions: github-read.",
      ),
    );
    const grant = operation("policy/grant", { scope: "github-api", account: "bob@x", permissions: ["github-read"] });
    const typed = await openRequest(githubWorld());
    typed.model.chooseManualCredentialEntry();
    typed.model.manualCredentialValues.token = " ghp-7a1c ";

    await typed.model.approve();

    expect(writesOf(typed.sent)).toEqual([
      // Pasted credentials are sent trimmed.
      operation("credentials/add", { service: "github", account: "bob@x", values: { token: "ghp-7a1c" } }),
      grant,
      granted,
    ]);

    const signedIn = await openRequest(
      githubWorld(),
      answering({
        [post("credentials/sign-in")]: () => jsonResponse({ snapshot: twoAccountsOf("github"), account: "bob@x" }),
      }),
    );

    await signedIn.model.approve();

    // The sign-in carries no credential form: nothing typed is stored.
    expect(writesOf(signedIn.sent)).toEqual([
      operation("credentials/sign-in", { service: "github", account: "bob@x", is_new_account: false, method: null }),
      grant,
      granted,
    ]);
  });

  it("offers no switch when there is nothing to switch between", async () => {
    const connected = await openRequest(githubWorld());
    connected.model.chooseManualCredentialEntry();
    // A connected account needs neither a sign-in nor credentials...
    connected.model.selectedAccount = "alice@x";
    expect(connected.model.isManualCredentialEntryOffered()).toBe(false);
    expect(connected.model.manualCredentialsPrompt()).toBeNull();
    expect(connected.model.isBrowserSignInPending()).toBe(false);

    // ...a browser service with no form to offer only signs in...
    const signInOnly = await openRequest(githubWorld({ catalog: machineCatalog([githubService([])]) }));
    signInOnly.model.chooseManualCredentialEntry();
    expect(signInOnly.model.isManualCredentialEntryOffered()).toBe(false);
    expect(signInOnly.model.manualCredentialsPrompt()).toBeNull();
    expect(signInOnly.model.isBrowserSignInPending()).toBe(true);

    // ...and a service with no sign-in shows its form outright, choice or not.
    const formOnly = await openRequest(awsWorld());
    expect(formOnly.model.isManualCredentialEntryOffered()).toBe(false);
    expect(formOnly.model.manualCredentialsPrompt()).toEqual(AWS_PROMPT);
  });

  it("asks to name a new account only while typing its credentials in", async () => {
    const { model } = await openRequest(githubWorld());
    model.selectedAccount = NEW_ACCOUNT;

    // A sign-in learns the account's name from the service.
    expect(model.isManualAccountNameNeeded()).toBe(false);
    model.chooseManualCredentialEntry();
    expect(model.isManualAccountNameNeeded()).toBe(true);
    model.manualCredentialValues.token = "ghp-7a1c";
    expect(model.isApproveAllowed()).toBe(false);
    model.manualAccountName = "work";
    expect(model.isApproveAllowed()).toBe(true);
  });

  it("starts the next request on the sign-in again, and forgets a rejection on the way back", async () => {
    const { model } = await openRequest(githubWorld({ requests: [githubRequest(), githubRequest("evt-b")] }));
    model.chooseManualCredentialEntry();
    model.manualCredentialsFeedback = {
      prompt: { ...GITHUB_PROMPT, message: "GitHub did not accept that token." },
      isRejection: true,
      details: "",
    };

    model.chooseBrowserSignIn();
    model.chooseManualCredentialEntry();

    // The rejected attempt is over; the form opens on its instruction again.
    expect(model.manualCredentialsPrompt()).toEqual(GITHUB_PROMPT);

    await model.select("evt-b");
    await checkAnswered(model);

    expect(model.isManualCredentialEntryChosen).toBe(false);
    expect(model.manualCredentialsPrompt()).toBeNull();
  });

  it("drops the failure notice of the way of connecting the user leaves behind", async () => {
    const { model } = await openRequest(githubWorld());

    // A sign-in that did not complete has nothing to say about typing a token in...
    model.approvalError = { message: "The sign-in to GitHub didn't finish.", details: "" };
    model.chooseManualCredentialEntry();
    expect(model.approvalError).toBeNull();

    // ...and a typed attempt's failure nothing about the sign-in.
    model.approvalError = { message: "Imbue Studio couldn't save this permission just now.", details: "" };
    model.chooseBrowserSignIn();
    expect(model.approvalError).toBeNull();
  });

  it("enables Approve once every credential input is filled in", async () => {
    const { model } = await openRequest(awsWorld());

    model.manualCredentialValues["access-key-id"] = "AKIA-4471";
    expect(model.isApproveAllowed()).toBe(false);
    model.manualCredentialValues["secret-access-key"] = "   ";
    expect(model.isApproveAllowed()).toBe(false);
    model.manualCredentialValues["secret-access-key"] = "shh-9013";
    expect(model.isApproveAllowed()).toBe(true);
  });

  it("stores the typed credential values, then grants the account they belong to", async () => {
    const { model, sent } = await openRequest(awsWorld());
    typeAwsCredentials(model);

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("credentials/add", { service: "aws", account: "bob@x", values: AWS_VALUES }),
      operation("policy/grant", { scope: "aws-api", account: "bob@x", permissions: ["aws-s3"] }),
      verdict(
        "GRANTED",
        grantedNotice(
          "Your permission request for AWS was granted for account 'bob@x' with the following permissions: aws-s3.",
        ),
      ),
    ]);
  });

  it("requires a name for the new account when the selected choice needs one, and stores it under that name", async () => {
    const { model, sent } = await openRequest(awsWorld());
    model.selectedAccount = NEW_ACCOUNT;
    typeAwsCredentials(model);

    expect(model.isManualAccountNameNeeded()).toBe(true);
    expect(model.isApproveAllowed()).toBe(false);
    model.manualAccountName = " work ";
    expect(model.isApproveAllowed()).toBe(true);

    await model.approve();

    expect(writesOf(sent).slice(0, 2)).toEqual([
      operation("credentials/add", { service: "aws", account: "work", values: AWS_VALUES }),
      operation("policy/grant", { scope: "aws-api", account: "work", permissions: ["aws-s3"] }),
    ]);
  });

  it("stores a service's first typed account as its unnamed default", async () => {
    const { model, sent } = await openRequest(
      awsWorld({
        requests: [slackRequest({ payload: { scope: "aws-api", permissions: ["aws-s3"] } })],
        snapshot: machineSnapshot(),
      }),
    );
    expect(model.selectedAccount).toBe(NEW_ACCOUNT);
    expect(model.isManualAccountNameNeeded()).toBe(false);
    typeAwsCredentials(model);

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("credentials/add", { service: "aws", account: "", values: AWS_VALUES }),
      operation("policy/grant", { scope: "aws-api", account: "", permissions: ["aws-s3"] }),
      verdict(
        "GRANTED",
        grantedNotice("Your permission request for AWS was granted with the following permissions: aws-s3."),
      ),
    ]);
  });

  it.each([
    [
      "CREDENTIALS_UNUSABLE",
      "AWS did not accept those credentials. They may be mistyped or no longer valid (revoked, rotated or expired), " +
        "or Imbue Studio could not reach AWS to check them. Correct them if needed and approve again.",
    ],
    ["CREDENTIALS_REFUSED", "Imbue Studio couldn't store those AWS credentials. *Check them and approve again.*"],
  ])("replaces the form's instruction with the reason a rejected attempt gives (%s)", async (code, sentence) => {
    const { model, sent } = await openRequest(
      awsWorld(),
      answering({ [post("credentials/add")]: () => refusal(code, 422, "The access key is not valid.") }),
    );
    typeAwsCredentials(model);

    await model.approve();

    expect(model.manualCredentialsPrompt()).toEqual({ ...AWS_PROMPT, message: sentence });
    // What latchkey said goes beside the inputs, as the machine cut it to the part worth showing.
    expect(model.manualCredentialsFeedback?.details).toBe("The access key is not valid.");
    // The typed values survive so one field can be corrected and retried.
    expect(model.manualCredentialValues["access-key-id"]).toBe("AKIA-4471");
    expect(model.isApproveBusy).toBe(false);
    expect(model.approvalError).toBeNull();
    expect(model.isApproveAllowed()).toBe(true);
    // Nothing was granted, and the request still waits.
    expect(calls(writesOf(sent))).toEqual([post("credentials/add")]);
  });

  it("shows a refusal to store credentials that names no cause as a failed approval, not as a rejected value", async () => {
    const { model } = await openRequest(
      awsWorld(),
      answering({ [post("credentials/add")]: () => refusal("STORE_UNAVAILABLE", 503) }),
    );
    typeAwsCredentials(model);

    await model.approve();

    expect(model.approvalError?.message).toBe(
      "Imbue Studio couldn't save this permission just now. *Try approving again in a moment.*",
    );
    expect(model.isManualCredentialsFailureShown()).toBe(false);
    expect(model.manualCredentialsPrompt()).toEqual(AWS_PROMPT);
  });

  it("stores corrected credentials on the next Approve, and goes on to the grant", async () => {
    let isFirstAttempt = true;
    const { model, sent } = await openRequest(
      awsWorld(),
      answering({
        [post("credentials/add")]: () => {
          if (!isFirstAttempt) return null;
          isFirstAttempt = false;
          return refusal("CREDENTIALS_UNUSABLE", 422);
        },
      }),
    );
    typeAwsCredentials(model);
    await model.approve();

    model.manualCredentialValues["secret-access-key"] = "shh-0000";
    await model.approve();

    expect(calls(writesOf(sent))).toEqual([
      post("credentials/add"),
      post("credentials/add"),
      post("policy/grant"),
      post("requests/evt-a/resolve"),
    ]);
    expect(writesOf(sent)[1].body).toEqual({
      service: "aws",
      account: "bob@x",
      values: { ...AWS_VALUES, "secret-access-key": "shh-0000" },
    });
  });

  it("blocks approval when Imbue Studio cannot work out which credentials to ask for", async () => {
    const { model } = await openRequest(
      awsWorld({ catalog: machineCatalog([awsCatalogService({ sign_in: { ...awsCatalogService().sign_in, credential_fields: [] } })]) }),
    );

    expect(model.manualCredentialsPrompt()).toEqual({
      parameters: [],
      message: "Imbue Studio can't set up AWS from here yet. You can deny this request -- the agent is told.",
    });
    // A form with nothing to fill in is the error itself.
    expect(model.isManualCredentialsFailureShown()).toBe(true);
    expect(model.isApproveAllowed()).toBe(false);
  });

  it("drops typed credentials when a request is re-selected", async () => {
    const { model } = await openRequest(awsWorld());
    model.manualCredentialValues["access-key-id"] = "AKIA-4471";
    model.manualAccountName = "work";

    await model.select("evt-a");

    expect(model.manualCredentialValues).toEqual({});
    expect(model.manualAccountName).toBe("");
    expect(model.manualCredentialsFeedback).toBeNull();
  });

  it("asks the view to scroll the reason into view once per failed approval", async () => {
    const { model } = await openRequest(
      awsWorld(),
      answering({ [post("credentials/add")]: () => refusal("CREDENTIALS_REFUSED", 422) }),
    );
    // Nothing to scroll to before an attempt has failed.
    expect(model.takePendingFailureScroll()).toBe(false);
    typeAwsCredentials(model);

    await model.approve();

    expect(model.takePendingFailureScroll()).toBe(true);
    // Handed out once, so later redraws do not fight the user's own scrolling.
    expect(model.takePendingFailureScroll()).toBe(false);
  });

  it("marks the form as showing a failure only after an attempt comes back", async () => {
    const { model } = await openRequest(
      awsWorld(),
      answering({ [post("credentials/add")]: () => refusal("CREDENTIALS_REFUSED", 422) }),
    );
    expect(model.isManualCredentialsFailureShown()).toBe(false);
    typeAwsCredentials(model);

    await model.approve();

    expect(model.isManualCredentialsFailureShown()).toBe(true);
    // Re-selecting the request drops the failure state with the typed values.
    await model.select("evt-a");
    await checkAnswered(model);
    expect(model.isManualCredentialsFailureShown()).toBe(false);
    expect(model.takePendingFailureScroll()).toBe(false);
  });

  it("also asks for a scroll when the approval fails outright", async () => {
    const { model } = await openRequest(
      slackWorld(),
      answering({ [post("policy/grant")]: () => refusal("UPSTREAM_UNREACHABLE", 502) }),
    );

    await model.approve();

    expect(model.approvalError?.message).toBe(SLACK_NOT_APPLIED);
    expect(model.takePendingFailureScroll()).toBe(true);
  });

  it("keeps the request pending and shows the reason when a step fails", async () => {
    let closed = false;
    const { model, sent } = await openRequest(
      slackWorld(),
      answering({ [post("policy/grant")]: () => refusal("UPSTREAM_TIMEOUT", 504) }),
      {
        onClose: () => {
          closed = true;
        },
      },
    );

    await model.approve();

    expect(model.approvalError?.message).toBe(SLACK_NOT_APPLIED);
    // The machine being out of reach is no bug of ours.
    expect(model.isApprovalErrorReportable).toBe(false);
    expect(model.isApproveBusy).toBe(false);
    expect(model.isProgressShown).toBe(false);
    expect(closed).toBe(false);
    // No verdict was recorded: the request waits.
    expect(calls(writesOf(sent))).toEqual([post("policy/grant")]);
  });

  it("closes on a verdict even when the list behind it is already empty", async () => {
    let closed = false;
    const world = slackWorld();
    const { model } = await openRequest(world, undefined, {
      onClose: () => {
        closed = true;
      },
    });
    world.requests = [];

    await model.approve();

    expect(closed).toBe(true);
  });

  it("fires a keepalive denial with the agent's notice and closes", async () => {
    let closed = false;
    const { model, sent } = await openRequest(slackWorld(), undefined, {
      onClose: () => {
        closed = true;
      },
    });

    model.deny();

    expect(closed).toBe(true);
    expect(model.denyingIds.has("evt-a")).toBe(true);
    await settle();
    // The verdict alone, and it outlives the page it was fired from, which is
    // what keepalive is for: closing must not cancel the denial it closes on.
    expect(writesOf(sent)).toEqual([verdict("DENIED", deniedNotice("Your permission request for Slack was denied."))]);
  });

  it("says a denial the backend did not record is still waiting, and has the list read again", async () => {
    const raised: ErrorDialogRequest[] = [];
    const unrecorded: string[] = [];
    const { model, sent } = await openRequest(
      slackWorld(),
      answering({ [post("requests/evt-a/resolve")]: () => refusal("UPSTREAM_UNREACHABLE", 502) }),
      {
        errorDialogs: { show: (request) => void raised.push(request) },
        onDenialNotRecorded: (requestId) => unrecorded.push(requestId),
      },
    );

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([verdict("DENIED", deniedNotice("Your permission request for Slack was denied."))]);
    expect(raised).toEqual([
      {
        title: DENIAL_NOT_RECORDED_TITLE,
        error: {
          message:
            "Imbue Studio couldn't reach this workspace's machine to record that denial, so the request is still " +
            "waiting. Make sure it's running, then deny it again.",
          details: expect.stringContaining("HTTP 502") as string,
        },
        isBugReportOffered: false,
        workspaceAgentId: WORKSPACE,
      },
    ]);
    expect(unrecorded).toEqual(["evt-a"]);
    expect(model.denyingIds.has("evt-a")).toBe(false);
  });

  it("never lands back on a request whose denial is in flight", async () => {
    const { model } = await openRequest(slackWorld());
    model.deny();
    model.selectedId = null;

    await model.select("evt-a");

    expect(model.selectedId).toBeNull();
  });

  it("tells the agent why when it denies a request whose dialog offered nothing but Deny", async () => {
    const { model, sent } = await openRequest(
      awsWorld({
        snapshot: machineSnapshot(),
        catalog: machineCatalog([awsCatalogService({ sign_in: { ...awsCatalogService().sign_in, credential_fields: [] } })]),
      }),
    );
    expect(model.isApproveAllowed()).toBe(false);

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([
      verdict(
        "DENIED",
        deniedNotice(
          "Your permission request for AWS was denied: AWS has no browser sign-in, and Imbue Studio can't tell " +
            "which credentials it needs, so the user cannot set it up from the permission dialog.",
        ),
      ),
    ]);
  });

  it("denies a request for a scope the machine's catalog lacks by the scope's own name", async () => {
    const { model, sent } = await openRequest(
      slackWorld({ requests: [slackRequest({ payload: { scope: "nope-api", permissions: [] } })] }),
    );
    expect(model.detail).toEqual({ kind: "unknown_scope", request_id: "evt-a", scope: "nope-api" });
    expect(model.isApproveAllowed()).toBe(false);

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([verdict("DENIED", deniedNotice("Your permission request for nope-api was denied."))]);
  });

  describe("a request this computer cannot answer", () => {
    // What the backend sends with a request whose workspace runs on a machine
    // a newer Imbue Studio set up.
    const REFUSAL = {
      message: "This workspace's machine was set up by a newer Imbue Studio.",
      detail: "The machine of workspace agent-alpha is recorded as newer.",
      remedy: "UPDATE_APP",
    };

    function refusedWorld(): InboxWorld {
      return { requests: [slackRequest({ refusal_notice: REFUSAL }), REQUEST_B] };
    }

    it("shows why on Deny, sends nothing, and leaves the request pending", async () => {
      let closed = false;
      const resolved: ResolvedRequest[] = [];
      const { model, sent } = await openRequest(refusedWorld(), undefined, {
        onClose: () => {
          closed = true;
        },
        onResolved: (entry) => resolved.push(entry),
      });

      model.deny();
      await settle();

      expect(writesOf(sent)).toEqual([]);
      expect(closed).toBe(false);
      expect(resolved).toEqual([]);
      expect(model.denyingIds.has("evt-a")).toBe(false);
      expect(model.approvalError).toEqual({ message: REFUSAL.message, details: REFUSAL.detail });
      expect(model.approvalRemedy).toBe("UPDATE_APP");
      // Nothing went wrong, so there is no bug to report.
      expect(model.isApprovalErrorReportable).toBe(false);
    });

    it("shows why on Approve, sends nothing, and leaves the request pending", async () => {
      let closed = false;
      const resolved: ResolvedRequest[] = [];
      const { model, sent } = await openRequest(refusedWorld(), undefined, {
        onClose: () => {
          closed = true;
        },
        onResolved: (entry) => resolved.push(entry),
      });

      await model.approve();

      expect(writesOf(sent)).toEqual([]);
      expect(closed).toBe(false);
      expect(resolved).toEqual([]);
      expect(model.approvalError?.message).toBe(REFUSAL.message);
      expect(model.approvalRemedy).toBe("UPDATE_APP");
    });

    it("answers the next request, which this computer can", async () => {
      let closed = false;
      const { model, sent } = await openRequest(
        refusedWorld(),
        undefined,
        {
          onClose: () => {
            closed = true;
          },
        },
        "evt-b",
      );

      model.deny();
      await settle();

      expect(closed).toBe(true);
      expect(writesOf(sent)).toEqual([
        verdict("DENIED", deniedNotice("Your permission request for Slack was denied.", "evt-b"), "evt-b", "agent-beta"),
      ]);
    });
  });

  it("closes once per resolution, however many times the news arrives", async () => {
    // The verdict comes back twice -- from the deny itself, and again from the
    // pending-set reconciliation that same verdict triggers -- and the second
    // would navigate a page already on its way out.
    let closeCount = 0;
    const { model } = await openRequest({ requests: [REQUEST_A] }, undefined, {
      onClose: () => {
        closeCount += 1;
      },
    });

    model.deny();
    await model.refreshIfPendingChanged([]);

    expect(closeCount).toBe(1);
  });

  it("announces the verdict against the workspace the request belongs to", async () => {
    const resolved: ResolvedRequest[] = [];
    const { model } = await openRequest(slackWorld(), undefined, {
      onResolved: (announced) => resolved.push(announced),
    });

    await model.approve();

    // Taken from the request's own card, not from whatever dialog happens to
    // be on screen when the verdict lands: the dialog names the filing sibling
    // ("agent-1"), which is never the workspace the user is looking at.
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: "agent-alpha", verdict: "granted" }]);
  });

  it("announces a deny against its own card too", async () => {
    const resolved: ResolvedRequest[] = [];
    const { model } = await openRequest(
      slackWorld(),
      undefined,
      { onResolved: (announced) => resolved.push(announced) },
      "evt-b",
    );

    model.deny();

    expect(resolved).toEqual([{ requestId: "evt-b", agentId: "agent-beta", verdict: "denied" }]);
  });

  it("says nothing about a request an approval left pending", async () => {
    const resolved: ResolvedRequest[] = [];
    const { model } = await openRequest(
      slackWorld(),
      answering({ [post("requests/evt-a/resolve")]: () => refusal("UPSTREAM_UNREACHABLE", 502) }),
      { onResolved: (announced) => resolved.push(announced) },
    );

    await model.approve();

    expect(model.approvalError).not.toBeNull();
    expect(resolved).toEqual([]);
  });

  it("shows the first pending request once one is read, on a page that opened on none", async () => {
    // Where the pending requests are read and not sent, a page that names no
    // request can open before any is read.
    const world = slackWorld({ requests: [] });
    const { model } = makeModel(world);
    await model.loadList();
    expect(model.selectedId).toBeNull();
    world.requests = [REQUEST_A, REQUEST_B];

    await model.refreshIfPendingChanged(["evt-a", "evt-b"]);
    await checkAnswered(model);

    expect(model.selectedId).toBe("evt-a");
    expect(predefinedDetailOf(model).service_name).toBe("slack");
    model.dispose();
  });

  it("leaves a page that was closed on none closed when a request is read", async () => {
    const world = slackWorld({ requests: [] });
    const { model } = makeModel(world);
    await model.loadList();
    model.close();
    world.requests = [REQUEST_A];

    await model.refreshIfPendingChanged(["evt-a"]);

    expect(model.selectedId).toBeNull();
    model.dispose();
  });

  it("closes on a selection another window resolved, never leaving its form up", async () => {
    // The form can no longer be submitted, and the request the reader came for
    // is answered -- by them, in another window -- so the page is done.
    let closed = false;
    const world = slackWorld();
    const { model } = await openRequest(world, undefined, {
      onClose: () => {
        closed = true;
      },
    });
    world.requests = [REQUEST_B];

    await model.refreshIfPendingChanged(["evt-b"]);

    expect(closed).toBe(true);
    expect(model.selectedId).toBe("evt-a");
  });

  it("ends a request whose verdict could not be recorded because it already has one, with no bug report to file", async () => {
    const gone: string[] = [];
    const { model } = await openRequest(
      slackWorld(),
      answering({ [post("requests/evt-a/resolve")]: () => refusal("UNKNOWN_REQUEST", 404) }),
      { onGone: (requestId) => gone.push(requestId) },
    );

    await model.approve();

    expect(model.approvalError).not.toBeNull();
    expect(model.isApprovalErrorReportable).toBe(false);
    expect(model.isRequestGone).toBe(true);
    expect(model.isApproveAllowed()).toBe(false);
    expect(gone).toEqual(["evt-a"]);
    expect(model.isApproveBusy).toBe(false);
  });

  it("does not ask for another try at a request that turned out to have a verdict already", async () => {
    // Nothing can answer it any more: the dialog keeps only Close, and offers no bug report.
    const { model } = await openRequest(
      slackWorld(),
      answering({ [post("requests/evt-a/resolve")]: () => refusal("UNKNOWN_REQUEST", 404) }),
    );

    await model.approve();

    expect(model.isRequestGone).toBe(true);
    expect(model.approvalError?.message).not.toContain("Try again");
    expect(model.approvalError?.message).not.toContain("report a bug");
  });

  it("leaves a request the popup was re-pointed at untouched by another's refused approval", async () => {
    const gone: string[] = [];
    const opened = makeModel(
      slackWorld(),
      answering({
        [post("requests/evt-a/resolve")]: () => {
          void opened.model.select("evt-b");
          return refusal("UNKNOWN_REQUEST", 404);
        },
      }),
      { onGone: (requestId) => gone.push(requestId) },
    );
    const { model } = opened;
    await model.select("evt-a");
    await checkAnswered(model);

    await model.approve();
    await settle();

    expect(gone).toEqual(["evt-a"]);
    expect(model.selectedId).toBe("evt-b");
    expect(model.isRequestGone).toBe(false);
    expect(model.approvalError).toBeNull();
  });

  it("keeps a request whose approval failed open to another try", async () => {
    const { model } = await openRequest(
      slackWorld(),
      answering({
        [post("policy/grant")]: () =>
          jsonResponse({ error: "Imbue Studio couldn't record this permission just now." }, 502),
      }),
    );

    await model.approve();

    // A refusal that names no code is the backend's own account, in its own words.
    expect(model.approvalError?.message).toBe("Imbue Studio couldn't record this permission just now.");
    expect(model.isRequestGone).toBe(false);
    expect(model.isApproveAllowed()).toBe(true);
  });

  it("never shows a plain-text refusal of a step as the sentence, keeping it behind See details", async () => {
    const { model } = await openRequest(
      slackWorld(),
      answering({
        [post("policy/grant")]: () => new Response("Internal Server Error: KeyError('host')", { status: 500 }),
      }),
    );

    await model.approve();

    expect(model.approvalError).toEqual({
      message: GRANT_NOT_SAVED,
      details: "HTTP 500\nInternal Server Error: KeyError('host')",
    });
    expect(model.approvalRemedy).toBeNull();
  });

  it("offers the restart a refusal names when the permission service is not running", async () => {
    const { model } = await openRequest(
      slackWorld(),
      answering({
        [post("policy/grant")]: () =>
          jsonResponse(
            {
              error: "Imbue Studio's permission service isn't running, so this couldn't be saved.",
              detail: "Timed out after 30.0s waiting for a live forward",
              remedy: "RESTART_APP",
            },
            502,
          ),
      }),
    );

    await model.approve();

    expect(model.approvalError?.message).toBe(
      "Imbue Studio's permission service isn't running, so this couldn't be saved.",
    );
    expect(model.approvalError?.details).toBe("HTTP 502\nTimed out after 30.0s waiting for a live forward");
    expect(model.approvalRemedy).toBe("RESTART_APP");
  });

  it("offers the update a machine set up by a newer Imbue Studio asks for, and no bug report", async () => {
    const { model } = await openRequest(
      slackWorld(),
      answering({ [post("policy/grant")]: () => refusal("POLICY_FORMAT_NEWER", 409) }),
    );

    await model.approve();

    expect(model.approvalError?.message).toBe(
      "This workspace's machine was set up by a newer Imbue Studio. Update Imbue Studio to manage its permissions here.",
    );
    expect(model.approvalRemedy).toBe("UPDATE_APP");
    expect(model.isApprovalErrorReportable).toBe(false);
  });

  it.each([
    [
      "Error: the browser window was closed",
      "Signing in to Slack didn't finish, so nothing was granted. *Try approving again* -- a sign-in window will open.",
    ],
    [
      "The sign-in did not grant all the permissions it asked for.",
      "Slack wasn't given all the access this needs. Approve again and allow everything on Slack's sign-in page.",
    ],
  ])("keeps a failed sign-in's technical account out of the sentence (%s)", async (detail, sentence) => {
    const { model, sent } = await openRequest(
      signInWorld(),
      answering({ [post("credentials/sign-in")]: () => refusal("SIGN_IN_FAILED", 422, detail) }),
    );

    await model.approve();

    expect(model.approvalError?.message).toBe(sentence);
    expect(model.approvalError?.details).toContain(detail);
    expect(model.isApprovalErrorReportable).toBe(false);
    // Nothing was granted.
    expect(calls(writesOf(sent))).toEqual([post("credentials/sign-in")]);
  });

  it("says Imbue Studio did not respond when a step never got an answer", async () => {
    const { model } = await openRequest(
      slackWorld(),
      answering({ [post("policy/grant")]: () => Promise.reject(new TypeError("Failed to fetch")) }),
    );

    await model.approve();

    expect(model.approvalError?.message).toBe("Imbue Studio didn't respond just now. Approve again in a moment.");
    expect(model.approvalError?.details).toBe("No response.");
  });

  it("stays open on a failed approval whose request has left the pending set, with nothing left to press", async () => {
    // The reason the failure gives is what the reader still has to read.
    let closed = false;
    const gone: string[] = [];
    const { model } = await openRequest(
      slackWorld(),
      answering({
        [post("policy/grant")]: () =>
          jsonResponse({ error: "Imbue Studio couldn't apply this permission to the workspace." }, 502),
      }),
      {
        onClose: () => {
          closed = true;
        },
        onGone: (requestId) => gone.push(requestId),
      },
    );
    await model.approve();

    await model.refreshIfPendingChanged([]);

    expect(closed).toBe(false);
    expect(gone).toEqual(["evt-a"]);
    expect(model.isRequestGone).toBe(true);
    expect(model.isApproveAllowed()).toBe(false);
    expect(model.approvalError?.message).toBe("Imbue Studio couldn't apply this permission to the workspace.");

    model.close();
    expect(closed).toBe(true);
  });

  it("leaves a request on screen whose machine could not be read, and closes it once the machine answers without it", async () => {
    let closed = false;
    const gone: string[] = [];
    const { model } = await openRequest({ requests: [REQUEST_A] }, undefined, {
      onClose: () => {
        closed = true;
      },
      onGone: (requestId) => gone.push(requestId),
    });

    await model.refreshIfPendingChanged([], ["evt-a"]);
    const wasClosedWhileUnread = closed;
    const selectedWhileUnread = model.selectedId;
    await model.refreshIfPendingChanged([], []);

    expect(wasClosedWhileUnread).toBe(false);
    expect(selectedWhileUnread).toBe("evt-a");
    expect(gone).toEqual(["evt-a"]);
    expect(closed).toBe(true);
  });

  it("reads the list for a request that arrived while one whose machine went unread was on screen, once it is selected", async () => {
    const world: InboxWorld = { requests: [REQUEST_A] };
    const { model } = await openRequest(world);
    world.requests = [REQUEST_B];

    await model.refreshIfPendingChanged(["evt-b"], ["evt-a"]);
    const workspaceOfTheLapsedWhileSelected = model.workspaceAgentIdOf("evt-a");
    await model.select("evt-b");
    await model.refreshIfPendingChanged(["evt-b"], ["evt-a"]);

    // The lapsed request keeps the card an answer to it reads its workspace from.
    expect(workspaceOfTheLapsedWhileSelected).toBe(REQUEST_A.workspace_id);
    expect(model.workspaceAgentIdOf("evt-b")).toBe("agent-beta");
    expect(model.detail?.kind).toBe("predefined");
  });

  it("tells the list a request is gone before handing the reader back to it", async () => {
    // No verdict was given here, so nothing is announced -- but the row is just
    // as gone, and the list is what the closing page hands the reader back to.
    const gone: string[] = [];
    const resolved: ResolvedRequest[] = [];
    const { model } = await openRequest({ requests: [REQUEST_A] }, undefined, {
      onResolved: (announced) => resolved.push(announced),
      onGone: (requestId) => gone.push(requestId),
    });

    await model.refreshIfPendingChanged([]);

    expect(gone).toEqual(["evt-a"]);
    expect(resolved).toEqual([]);
  });

  it("leaves a stale link on its notice when an unrelated request arrives", async () => {
    // The popup was opened straight onto a request that was already gone (a
    // stale in-chat card), so it is showing "no longer available". A request
    // arriving for some other machine must not swap that for a live
    // Approve/Deny form the user never asked to review.
    const { model } = makeModel({ requests: [REQUEST_B] });
    await model.select("evt-stale");
    expect(model.detail?.kind).toBe("unavailable");

    await model.refreshIfPendingChanged(["evt-b"]);

    expect(model.selectedId).toBe("evt-stale");
    expect(model.detail?.kind).toBe("unavailable");
  });

  it("reads a request it opened on before anything said it was pending, once it is named as waiting", async () => {
    const world = slackWorld({ requests: [] });
    const { model } = makeModel(world);
    await model.select("evt-a");
    expect(model.detail?.kind).toBe("unavailable");
    world.requests = [REQUEST_A];

    await model.refreshIfPendingChanged(["evt-a"]);

    expect(model.selectedId).toBe("evt-a");
    expect(model.detail?.kind).toBe("predefined");
  });

  it("reads a request once when the pending set changes while it loads, after one that read as gone", async () => {
    const readOfB = `GET ${machineRoute("agent-beta", "requests/evt-b")}`;
    const answerOfB = deferred<Response>();
    const { model, sent } = makeModel(slackWorld(), answering({ [readOfB]: () => answerOfB.promise }));
    await model.select("evt-gone");
    expect(model.detail?.kind).toBe("unavailable");
    const selecting = model.select("evt-b");
    await until(() => calls(sent).includes(readOfB));

    const refreshing = model.refreshIfPendingChanged(["evt-a", "evt-b"]);
    for (let turn = 0; turn < 10; turn += 1) await settle();
    answerOfB.resolve(refusal("INTERNAL_ERROR", 500));
    await Promise.all([selecting, refreshing]);

    expect(calls(sent).filter((call) => call === readOfB)).toHaveLength(1);
  });

  it("closes when the only pending request is resolved somewhere else", async () => {
    let closed = false;
    const world: InboxWorld = { requests: [REQUEST_A] };
    const { model } = await openRequest(world, undefined, {
      onClose: () => {
        closed = true;
      },
    });
    world.requests = [];

    await model.refreshIfPendingChanged([]);

    expect(closed).toBe(true);
  });

  it("leaves a running approval's dialog alone and reconciles once it finishes", async () => {
    let closed = false;
    const { model, sent } = await openRequest(slackWorld(), undefined, {
      onClose: () => {
        closed = true;
      },
    });
    const readsOnOpen = listReads(sent);
    // An approval waiting on a browser sign-in must not have the dialog it is
    // submitting swapped out from under it.
    model.isApproveBusy = true;

    await model.refreshIfPendingChanged(["evt-a", "evt-b"]);
    expect(listReads(sent)).toBe(readsOnOpen);

    model.isApproveBusy = false;
    await model.refreshIfPendingChanged(["evt-a", "evt-b"]);
    expect(listReads(sent)).toBe(readsOnOpen + 1);
    // Still pending, so still under review: reconciling is not a reason to go.
    expect(closed).toBe(false);
    expect(model.selectedId).toBe("evt-a");
  });

  it("skips the redundant list load for the pending set an open already showed", async () => {
    const { model, sent } = makeModel({ requests: [REQUEST_A] });
    model.markPendingSetSeen(["evt-a"]);
    await model.loadList();

    await model.refreshIfPendingChanged(["evt-a"]);

    expect(listReads(sent)).toBe(1);
  });
});

describe("reading one request", () => {
  it("shows a request no workspace is known for as unavailable, without asking for it", async () => {
    const { model, sent } = makeModel({ requests: [REQUEST_B] });

    await model.select("evt-stale");

    expect(model.detail).toEqual({ kind: "unavailable", message: GONE_MESSAGE });
    expect(model.isDetailLoading).toBe(false);
    // The pending list was all it took to know: nothing was asked of any machine.
    expect(calls(sent)).toEqual([LIST]);
  });

  it("asks the workspace the page was opened over for a request nothing places, and says when it could not be read", async () => {
    const readOfA = `GET ${machineRoute(WORKSPACE, "requests/evt-a")}`;
    const { model, sent } = makeModel(
      { requests: [REQUEST_B] },
      answering({ [readOfA]: () => Promise.reject(new TypeError("Failed to fetch")) }),
      { openedOverWorkspaceId: () => WORKSPACE },
    );

    await model.select("evt-a");
    const kindOfTheUnplacedRequest = model.detail?.kind;
    // The pending list places this one in another workspace than the page was opened over.
    await model.select("evt-b");

    expect(kindOfTheUnplacedRequest).toBe("request_unread");
    expect(calls(sent).filter((call) => /\/requests\/evt-[ab]$/.test(call))).toEqual([
      readOfA,
      `GET ${machineRoute("agent-beta", "requests/evt-b")}`,
    ]);
  });

  it("shows a request the backend no longer holds as unavailable", async () => {
    const { model, sent } = makeModel({ requests: [] }, undefined, { workspaceIdOf: () => WORKSPACE });

    await model.select("evt-gone");

    expect(model.detail).toEqual({ kind: "unavailable", message: GONE_MESSAGE });
    expect(calls(sent)).toEqual([`GET ${machineRoute(WORKSPACE, "requests/evt-gone")}`]);
  });

  it("says a request that was refused for any other reason could not be read, and not that it is gone", async () => {
    const { model } = makeModel(
      slackWorld(),
      answering({ [`GET ${machineRoute(WORKSPACE, "requests/evt-a")}`]: () => refusal("INTERNAL_ERROR", 500) }),
    );

    await model.select("evt-a");

    expect(model.detail?.kind).toBe("request_unread");
  });

  it("shows a request that already has its verdict as no longer available", async () => {
    const { model } = makeModel(
      slackWorld(),
      answering({ [`GET ${machineRoute(WORKSPACE, "requests/evt-a")}`]: () => refusal("REQUEST_RESOLVED", 409) }),
    );

    await model.select("evt-a");

    expect(model.detail).toEqual({ kind: "unavailable", message: GONE_MESSAGE });
  });

  it("says a request that got no answer at all could not be read, and reads it again on request", async () => {
    let unansweredReads = 3;
    const { model, sent } = makeModel(
      slackWorld(),
      answering({
        [`GET ${machineRoute(WORKSPACE, "requests/evt-a")}`]: () => {
          if (unansweredReads === 0) return null;
          unansweredReads -= 1;
          return Promise.reject(new TypeError("Failed to fetch"));
        },
      }),
    );
    const unread = {
      kind: "request_unread",
      error: { message: "Imbue Studio didn't respond. Try again in a moment.", details: "No response." },
    };

    await model.select("evt-a");

    expect(model.detail).toEqual(unread);
    expect(model.isDetailLoading).toBe(false);
    expect(model.isApproveAllowed()).toBe(false);

    // Trying again fails twice more, and each time the dialog comes off its spinner.
    await model.reloadDetail();
    expect(model.detail).toEqual(unread);
    expect(model.isDetailLoading).toBe(false);
    await model.reloadDetail();
    expect(model.detail).toEqual(unread);
    expect(model.isDetailLoading).toBe(false);

    await model.reloadDetail();
    await checkAnswered(model);

    expect(model.detail?.kind).toBe("predefined");
    expect(model.isDetailLoading).toBe(false);
    expect(model.isApproveAllowed()).toBe(true);
    expect(writesOf(sent)).toEqual([]);
  });

  it("shows a request whose machine cannot be read as such, and reads it again on request", async () => {
    let isMachineUp = false;
    const { model, sent } = makeModel(
      slackWorld(),
      answering({
        [`GET ${machineRoute(WORKSPACE, "snapshot")}`]: () => (isMachineUp ? null : refusal("UPSTREAM_UNREACHABLE", 502)),
      }),
    );

    await model.select("evt-a");

    expect(model.detail).toEqual({
      kind: "machine_unreadable",
      error: {
        message: "Imbue Studio couldn't get this workspace's permissions from its machine. Try again in a moment.",
        details: expect.stringContaining("HTTP 502") as string,
      },
      remedy: null,
      isReportable: false,
    });
    expect(model.isDetailLoading).toBe(false);
    expect(model.isApproveAllowed()).toBe(false);
    expect(writesOf(sent)).toEqual([]);

    isMachineUp = true;
    await model.reloadDetail();
    await checkAnswered(model);

    expect(model.detail?.kind).toBe("predefined");
    expect(model.isApproveAllowed()).toBe(true);
  });

  it("offers the update the machine's refusal asks for when a newer Imbue Studio set it up", async () => {
    const { model } = makeModel(
      slackWorld(),
      answering({ [`GET ${machineRoute(WORKSPACE, "snapshot")}`]: () => refusal("POLICY_FORMAT_NEWER", 409) }),
    );

    await model.select("evt-a");

    expect(model.detail).toMatchObject({ kind: "machine_unreadable", remedy: "UPDATE_APP" });
  });

  it("can still deny a request whose machine cannot be read, naming it by its scope", async () => {
    let closed = false;
    const { model, sent } = makeModel(
      slackWorld(),
      answering({ [`GET ${machineRoute(WORKSPACE, "snapshot")}`]: () => refusal("UPSTREAM_UNREACHABLE", 502) }),
      {
        onClose: () => {
          closed = true;
        },
      },
    );
    await model.select("evt-a");

    model.deny();
    await settle();

    expect(closed).toBe(true);
    expect(writesOf(sent)).toEqual([verdict("DENIED", deniedNotice("Your permission request for slack-api was denied."))]);
  });
});

describe("the check of a dialog's accounts", () => {
  const CHECK = post("credentials/check");
  const DEFAULT_STALE: CredentialsCheckAnswer = { accounts: [{ account: "", status: "INVALID" }] };

  it("draws the dialog before the check answers, and stops waiting when it does", async () => {
    const check = deferred<Response>();
    const { model, sent } = makeModel(slackWorld(), answering({ [CHECK]: () => check.promise }));

    await model.select("evt-a");

    expect(model.detail?.kind).toBe("predefined");
    expect(model.isDetailLoading).toBe(false);
    expect(model.isAccountCheckRunning).toBe(true);
    // Each account is offered as it is meanwhile, and Approve waits for the answer.
    expect(predefinedDetailOf(model).account_choices[0]).toMatchObject({ hint: "", is_credential_setup_needed: false });
    expect(model.isApproveAllowed()).toBe(false);

    check.resolve(jsonResponse({ accounts: [{ account: "", status: "VALID" }] }));
    await checkAnswered(model);

    expect(model.isAccountCheckRunning).toBe(false);
    expect(model.isApproveAllowed()).toBe(true);
    expect(sent).toContainEqual(operation("credentials/check", { service: "slack" }));
    expect(predefinedDetailOf(model).account_choices[0]).toMatchObject({ hint: "", is_credential_setup_needed: false });
  });

  it("asks nothing of a service that has no stored account", async () => {
    const { model, sent } = makeModel(signInWorld());

    await model.select("evt-a");
    await settle();

    expect(model.isAccountCheckRunning).toBe(false);
    expect(calls(sent)).not.toContain(CHECK);
  });

  it("gives an account that does not work its hint, and Approve then signs it in again first", async () => {
    const { model, sent } = await openRequest(slackWorld({ check: DEFAULT_STALE }));

    expect(predefinedDetailOf(model).account_choices[0]).toEqual({
      value: "",
      label: "Default account",
      hint: "needs sign-in",
      is_credential_setup_needed: true,
      is_account_name_needed: false,
      is_stored: true,
    });
    expect(model.isBrowserSignInPending()).toBe(true);

    await model.approve();

    expect(writesOf(sent)).toEqual([
      // The stored account by its name, where the user is already logged in.
      operation("credentials/sign-in", { service: "slack", account: "", is_new_account: false, method: null }),
      operation("policy/grant", { scope: "slack-api", account: "", permissions: ["slack-read-all"] }),
      verdict("GRANTED", grantedNotice(SLACK_GRANTED)),
    ]);
  });

  it("words the hint for a service whose credentials are typed in", async () => {
    const { model } = await openRequest(awsWorld());

    expect(predefinedDetailOf(model).account_choices.map((choice) => choice.hint)).toEqual(["", "needs credentials", ""]);
  });

  it("leaves an account the check could say nothing of as it was", async () => {
    const { model } = await openRequest(slackWorld({ check: { accounts: [{ account: "", status: "UNKNOWN" }] } }));

    expect(predefinedDetailOf(model).account_choices[0]).toMatchObject({ hint: "", is_credential_setup_needed: false });
    expect(model.isBrowserSignInPending()).toBe(false);
  });

  it("keeps what the user ticked and picked when the check answers", async () => {
    const check = deferred<Response>();
    const { model } = makeModel(awsWorld(), answering({ [CHECK]: () => check.promise }));
    await model.select("evt-a");
    model.selectedAccount = "alice@x";
    model.checkedPermissions.add("any");
    model.showPermissionEditor();

    check.resolve(jsonResponse(SECOND_ACCOUNT_STALE));
    await checkAnswered(model);

    expect(predefinedDetailOf(model).account_choices[1].hint).toBe("needs credentials");
    expect(model.selectedAccount).toBe("alice@x");
    expect([...model.checkedPermissions]).toEqual(["aws-s3", "any"]);
    expect(model.isPermissionEditorShown).toBe(true);
  });

  it("holds Approve for a stored account until the check answers, so one that does not work is signed in again first", async () => {
    const check = deferred<Response>();
    const { model, sent } = makeModel(slackWorld(), answering({ [CHECK]: () => check.promise }));
    await model.select("evt-a");
    expect(model.isAccountCheckRunning).toBe(true);

    await model.approve();

    expect(writesOf(sent)).toEqual([]);

    check.resolve(jsonResponse(DEFAULT_STALE));
    await checkAnswered(model);
    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("credentials/sign-in", { service: "slack", account: "", is_new_account: false, method: null }),
      operation("policy/grant", { scope: "slack-api", account: "", permissions: ["slack-read-all"] }),
      verdict("GRANTED", grantedNotice(SLACK_GRANTED)),
    ]);
  });

  it("does not hold Approve for a new account, which the check says nothing of", async () => {
    const check = deferred<Response>();
    const { model } = makeModel(slackWorld(), answering({ [CHECK]: () => check.promise }));
    await model.select("evt-a");
    model.selectedAccount = NEW_ACCOUNT;

    expect(model.isAccountCheckRunning).toBe(true);
    expect(model.isApproveAllowed()).toBe(true);

    check.resolve(jsonResponse({ accounts: [{ account: "", status: "VALID" }] }));
    await checkAnswered(model);
  });

  it.each([
    ["was refused", (): Response => refusal("UPSTREAM_UNREACHABLE", 502)],
    ["got no answer", (): Promise<Response> => Promise.reject(new TypeError("Failed to fetch"))],
  ])("leaves the dialog as it was when the check %s", async (_how, answer) => {
    const { model, sent } = await openRequest(slackWorld({ check: DEFAULT_STALE }), answering({ [CHECK]: answer }));

    expect(model.isAccountCheckRunning).toBe(false);
    expect(predefinedDetailOf(model).account_choices[0]).toMatchObject({ hint: "", is_credential_setup_needed: false });
    expect(model.approvalError).toBeNull();

    await model.approve();

    expect(calls(writesOf(sent))).toEqual([post("policy/grant"), post("requests/evt-a/resolve")]);
  });

  it("drops a check's answer for a request the popup has moved on from", async () => {
    // The first request's check is slow and says the account is stale; the
    // second's answers at once that it works.
    const slowCheck = deferred<Response>();
    let checksAsked = 0;
    const { model } = makeModel(
      slackWorld({ requests: [REQUEST_A, slackRequest({ request_id: "evt-c" })] }),
      answering({
        [CHECK]: () => {
          checksAsked += 1;
          return checksAsked === 1 ? slowCheck.promise : null;
        },
      }),
    );
    await model.select("evt-a");

    await model.select("evt-c");
    await checkAnswered(model);
    slowCheck.resolve(jsonResponse(DEFAULT_STALE));
    await settle();

    expect(checksAsked).toBe(2);
    expect(predefinedDetailOf(model).request_id).toBe("evt-c");
    expect(predefinedDetailOf(model).account_choices[0]).toMatchObject({ hint: "", is_credential_setup_needed: false });
    expect(model.isAccountCheckRunning).toBe(false);
  });
});

describe("the steps of an approval", () => {
  const SIGN_IN = post("credentials/sign-in");
  const GRANT = post("policy/grant");
  const ROUTE = post("policy/route");
  const RESOLVE = post("requests/evt-a/resolve");

  it("signs in to a service nothing is connected to, in the browser the user is already logged in to", async () => {
    const { model, sent } = await openRequest(signInWorld());
    expect(predefinedDetailOf(model).account_choices.map((choice) => choice.label)).toEqual(["Sign in"]);

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("credentials/sign-in", { service: "slack", account: null, is_new_account: false, method: null }),
      operation("policy/grant", { scope: "slack-api", account: "", permissions: ["slack-read-all"] }),
      verdict("GRANTED", grantedNotice(SLACK_GRANTED)),
    ]);
  });

  it("signs a further account in as a new one, and grants the account the sign-in stored", async () => {
    const { model, sent } = await openRequest(
      slackWorld(),
      answering({ [SIGN_IN]: () => jsonResponse({ snapshot: slackSnapshot(), account: "work@x" }) }),
    );
    model.selectedAccount = NEW_ACCOUNT;

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("credentials/sign-in", { service: "slack", account: null, is_new_account: true, method: null }),
      operation("policy/grant", { scope: "slack-api", account: "work@x", permissions: ["slack-read-all"] }),
      verdict(
        "GRANTED",
        grantedNotice(
          "Your permission request for Slack was granted for account 'work@x' with the following permissions: slack-read-all.",
        ),
      ),
    ]);
  });

  describe("a request for an account that is not connected here", () => {
    const ASKED = slackRequest({ payload: { scope: "slack-api", permissions: ["slack-read-all"], account: "gn@x" } });

    function storingSlack(...accounts: string[]): MachineSnapshot {
      return machineSnapshot({
        accounts: accounts.map((account) => ({ service: "slack", account, credential_type: "browser" })),
      });
    }

    /** The first sign-in to Slack, which stores `account`. */
    function signingInAs(account: string): Answer {
      return () => jsonResponse({ snapshot: storingSlack(account), account });
    }

    function grantedFor(account: string): string {
      return grantedNotice(
        `Your permission request for Slack was granted for account '${account}' with the following permissions: slack-read-all.`,
      );
    }

    it("grants nothing when the sign-in stores another account, and offers that account beside the one asked for", async () => {
      const resolved: ResolvedRequest[] = [];
      const { model, sent } = await openRequest(
        signInWorld({ requests: [ASKED] }),
        answering({ [SIGN_IN]: signingInAs("work@x") }),
        { onResolved: (entry) => resolved.push(entry) },
      );
      expect(model.selectedAccount).toBe("gn@x");

      await model.approve();

      expect(writesOf(sent)).toEqual([
        operation("credentials/sign-in", { service: "slack", account: null, is_new_account: false, method: null }),
      ]);
      expect(resolved).toEqual([]);
      expect(model.approvalError?.message).toBe(
        "You signed in to Slack as work@x, but this request is for gn@x. *Approve again and sign in as gn@x*, " +
          "or choose work@x to grant that instead.",
      );
      expect(model.isApprovalErrorReportable).toBe(false);
      expect(model.selectedAccount).toBe("gn@x");
      expect(predefinedDetailOf(model).account_choices.map((choice) => [choice.value, choice.is_stored])).toEqual([
        ["work@x", true],
        ["gn@x", false],
        [NEW_ACCOUNT, false],
      ]);
    });

    it("signs in afresh on the next Approve, and grants the account asked for once the sign-in stores it", async () => {
      const signedInInTurn = ["work@x", "other@x", "gn@x"];
      const stored: string[] = [];
      const { model, sent } = await openRequest(
        signInWorld({ requests: [ASKED] }),
        answering({
          [SIGN_IN]: () => {
            const account = signedInInTurn.shift() ?? "";
            stored.push(account);
            return jsonResponse({ snapshot: storingSlack(...stored), account });
          },
        }),
      );

      await model.approve();
      await model.approve();
      expect(model.approvalError?.message).toContain("You signed in to Slack as other@x");
      await model.approve();

      expect(writesOf(sent)).toEqual([
        operation("credentials/sign-in", { service: "slack", account: null, is_new_account: false, method: null }),
        operation("credentials/sign-in", { service: "slack", account: null, is_new_account: true, method: null }),
        operation("credentials/sign-in", { service: "slack", account: null, is_new_account: true, method: null }),
        operation("policy/grant", { scope: "slack-api", account: "gn@x", permissions: ["slack-read-all"] }),
        verdict("GRANTED", grantedFor("gn@x")),
      ]);
    });

    it("grants the account the sign-in stored when the user then chooses it, with no sign-in", async () => {
      const { model, sent } = await openRequest(
        signInWorld({ requests: [ASKED] }),
        answering({ [SIGN_IN]: signingInAs("work@x") }),
      );
      await model.approve();

      model.selectedAccount = "work@x";
      await model.approve();

      expect(writesOf(sent)).toEqual([
        operation("credentials/sign-in", { service: "slack", account: null, is_new_account: false, method: null }),
        operation("policy/grant", { scope: "slack-api", account: "work@x", permissions: ["slack-read-all"] }),
        verdict("GRANTED", grantedFor("work@x")),
      ]);
    });

    it("grants with no sign-in a stored account the check found stale once the sign-in stored it again", async () => {
      const { model, sent } = await openRequest(
        signInWorld({
          requests: [ASKED],
          snapshot: storingSlack("work@x"),
          check: { accounts: [{ account: "work@x", status: "INVALID" }] },
        }),
        answering({ [SIGN_IN]: signingInAs("work@x") }),
      );
      await model.approve();

      expect(predefinedDetailOf(model).account_choices[0]).toMatchObject({
        value: "work@x",
        is_credential_setup_needed: false,
      });
      model.selectedAccount = "work@x";
      await model.approve();

      expect(writesOf(sent)).toEqual([
        operation("credentials/sign-in", { service: "slack", account: null, is_new_account: true, method: null }),
        operation("policy/grant", { scope: "slack-api", account: "work@x", permissions: ["slack-read-all"] }),
        verdict("GRANTED", grantedFor("work@x")),
      ]);
    });

    it("grants the account asked for when the sign-in stores it", async () => {
      const { model, sent } = await openRequest(
        signInWorld({ requests: [ASKED] }),
        answering({ [SIGN_IN]: signingInAs("gn@x") }),
      );

      await model.approve();

      expect(writesOf(sent)).toEqual([
        operation("credentials/sign-in", { service: "slack", account: null, is_new_account: false, method: null }),
        operation("policy/grant", { scope: "slack-api", account: "gn@x", permissions: ["slack-read-all"] }),
        verdict("GRANTED", grantedFor("gn@x")),
      ]);
    });

    it("grants whatever account an Add account sign-in stores", async () => {
      const { model, sent } = await openRequest(
        signInWorld({ requests: [ASKED] }),
        answering({ [SIGN_IN]: signingInAs("work@x") }),
      );
      model.selectedAccount = NEW_ACCOUNT;

      await model.approve();

      expect(writesOf(sent)).toEqual([
        operation("credentials/sign-in", { service: "slack", account: null, is_new_account: false, method: null }),
        operation("policy/grant", { scope: "slack-api", account: "work@x", permissions: ["slack-read-all"] }),
        verdict("GRANTED", grantedFor("work@x")),
      ]);
    });
  });

  it("reads the machine again after a sign-in that answers no snapshot", async () => {
    const { model, sent } = await openRequest(
      signInWorld(),
      answering({ [SIGN_IN]: () => jsonResponse({ snapshot: null, account: "" }) }),
    );
    const before = sent.length;

    await model.approve();

    expect(calls(sent.slice(before))).toContain(`GET ${machineRoute(WORKSPACE, "snapshot")}`);
    expect(calls(writesOf(sent))).toEqual([SIGN_IN, GRANT, RESOLVE]);
  });

  it("keeps a sign-in whose snapshot could not be read afterwards, and does not sign in again", async () => {
    const SNAPSHOT = `GET ${machineRoute(WORKSPACE, "snapshot")}`;
    let isSignedIn = false;
    let isMachineReachable = false;
    const { model, sent } = await openRequest(
      signInWorld(),
      answering({
        [SIGN_IN]: () => {
          isSignedIn = true;
          return jsonResponse({ snapshot: null, account: "" });
        },
        [SNAPSHOT]: () => (isSignedIn ? refusal("UPSTREAM_UNREACHABLE", 502) : null),
        [GRANT]: () => (isMachineReachable ? null : refusal("UPSTREAM_UNREACHABLE", 502)),
      }),
    );
    const before = sent.length;

    await model.approve();
    // The step that failed is the grant: the sign-in stands.
    expect(model.approvalError?.message).toBe(SLACK_NOT_APPLIED);
    isMachineReachable = true;
    await model.approve();

    expect(model.approvalError).toBeNull();
    const sentToMachine = calls(sent.slice(before)).filter((call) => call.includes(machineRoute(WORKSPACE, "")));
    expect(sentToMachine).toEqual([SIGN_IN, SNAPSHOT, GRANT, GRANT, RESOLVE]);
  });

  it("offers to cancel a sign-in while it runs, and a cancelled one leaves the request pending with no error", async () => {
    const signIn = deferred<Response>();
    let closed = false;
    const resolved: ResolvedRequest[] = [];
    const { model, sent } = await openRequest(signInWorld(), answering({ [SIGN_IN]: () => signIn.promise }), {
      onClose: () => {
        closed = true;
      },
      onResolved: (entry) => resolved.push(entry),
    });
    expect(model.isSignInRunning).toBe(false);

    const approval = model.approve();
    await until(() => model.isSignInRunning);
    expect(model.isApproveBusy).toBe(true);
    await model.cancelSignIn();

    expect(writesOf(sent)).toEqual([
      operation("credentials/sign-in", { service: "slack", account: null, is_new_account: false, method: null }),
      operation("credentials/sign-in/cancel", {}),
    ]);

    signIn.resolve(refusal("SIGN_IN_CANCELLED", 409));
    await approval;

    expect(model.isSignInRunning).toBe(false);
    expect(model.isApproveBusy).toBe(false);
    expect(model.isProgressShown).toBe(false);
    expect(model.approvalError).toBeNull();
    expect(model.takePendingFailureScroll()).toBe(false);
    expect(closed).toBe(false);
    expect(resolved).toEqual([]);
    expect(model.isApproveAllowed()).toBe(true);
    // Nothing was granted and no verdict recorded.
    expect(calls(writesOf(sent))).toEqual([SIGN_IN, post("credentials/sign-in/cancel")]);
  });

  it("says so when the sign-in could not be cancelled, and stops saying so once the sign-in has ended", async () => {
    const signIn = deferred<Response>();
    const { model } = await openRequest(
      signInWorld(),
      answering({
        [SIGN_IN]: () => signIn.promise,
        [post("credentials/sign-in/cancel")]: () => refusal("UPSTREAM_UNREACHABLE", 502),
      }),
    );
    const approval = model.approve();
    await until(() => model.isSignInRunning);

    await model.cancelSignIn();

    expect(model.approvalError?.message).toBe(
      "Couldn't reach this workspace's machine. Make sure it's running, then try again.",
    );
    expect(model.takePendingFailureScroll()).toBe(true);
    // The sign-in still runs, so the approval is still busy and can be cancelled again.
    expect(model.isSignInRunning).toBe(true);
    expect(model.isApproveBusy).toBe(true);

    signIn.resolve(refusal("SIGN_IN_CANCELLED", 409));
    await approval;

    expect(model.approvalError).toBeNull();
    expect(model.isApproveBusy).toBe(false);
  });

  it("still offers to cancel a sign-in once the popup is pointed at another workspace's request, and ends it where it runs", async () => {
    const signIn = deferred<Response>();
    const { model, sent } = await openRequest(signInWorld(), answering({ [SIGN_IN]: () => signIn.promise }));
    const approval = model.approve();
    await until(() => model.isSignInRunning);

    await model.select("evt-b");

    // The approval that waits on the sign-in keeps the page busy, so the sign-in has to stay endable.
    expect(model.isApproveBusy).toBe(true);
    expect(model.isSignInRunning).toBe(true);
    await model.cancelSignIn();

    expect(writesOf(sent).at(-1)).toEqual(operation("credentials/sign-in/cancel", {}, WORKSPACE));

    signIn.resolve(refusal("SIGN_IN_CANCELLED", 409));
    await approval;
    expect(model.isSignInRunning).toBe(false);
    expect(model.isApproveBusy).toBe(false);
  });

  it("cancels nothing when no sign-in is running", async () => {
    const { model, sent } = await openRequest(signInWorld());

    await model.cancelSignIn();

    expect(writesOf(sent)).toEqual([]);
  });

  it("does not sign in again when Approve is pressed after a grant that failed", async () => {
    let isMachineReachable = false;
    const { model, sent } = await openRequest(
      signInWorld(),
      answering({ [GRANT]: () => (isMachineReachable ? null : refusal("UPSTREAM_UNREACHABLE", 502)) }),
    );
    await model.approve();
    expect(model.approvalError?.message).toBe(SLACK_NOT_APPLIED);
    expect(calls(writesOf(sent))).toEqual([SIGN_IN, GRANT]);

    isMachineReachable = true;
    await model.approve();

    expect(model.approvalError).toBeNull();
    expect(calls(writesOf(sent))).toEqual([SIGN_IN, GRANT, GRANT, RESOLVE]);
  });

  it("stores the credentials typed for an account the check says does not work, with Approve held until it answered", async () => {
    const check = deferred<Response>();
    const { model, sent } = makeModel(awsWorld(), answering({ [post("credentials/check")]: () => check.promise }));
    await model.select("evt-a");
    expect(model.selectedAccount).toBe("bob@x");
    await model.approve();
    expect(writesOf(sent)).toEqual([]);

    check.resolve(jsonResponse(SECOND_ACCOUNT_STALE));
    await checkAnswered(model);
    expect(model.manualCredentialsPrompt()).not.toBeNull();
    typeAwsCredentials(model);
    await model.approve();

    expect(calls(writesOf(sent))).toEqual([post("credentials/add"), GRANT, RESOLVE]);
    expect(writesOf(sent)[0]).toEqual(
      operation("credentials/add", { service: "aws", account: "bob@x", values: AWS_VALUES }),
    );
  });

  it("sends only the verdict when Approve is pressed after a verdict that could not be recorded", async () => {
    let isBackendUp = false;
    let closed = false;
    const { model, sent } = await openRequest(
      slackWorld(),
      answering({ [RESOLVE]: () => (isBackendUp ? null : jsonResponse({ error: "boom" }, 502)) }),
      {
        onClose: () => {
          closed = true;
        },
      },
    );
    await model.approve();
    expect(calls(writesOf(sent))).toEqual([GRANT, RESOLVE]);
    expect(model.approvalError).not.toBeNull();
    expect(closed).toBe(false);

    isBackendUp = true;
    await model.approve();

    expect(calls(writesOf(sent))).toEqual([GRANT, RESOLVE, RESOLVE]);
    expect(closed).toBe(true);
  });

  it("says the verdict got no answer in the words of an approval", async () => {
    const { model } = await openRequest(
      slackWorld(),
      answering({ [RESOLVE]: () => Promise.reject(new TypeError("Failed to fetch")) }),
    );

    await model.approve();

    expect(model.approvalError).toEqual({
      message: "Imbue Studio didn't respond just now. Approve again in a moment.",
      details: "No response.",
    });
  });

  it("writes the grant again when the user changes what is granted between attempts", async () => {
    let isBackendUp = false;
    const { model, sent } = await openRequest(
      slackWorld(),
      answering({ [RESOLVE]: () => (isBackendUp ? null : jsonResponse({ error: "boom" }, 502)) }),
    );
    await model.approve();

    isBackendUp = true;
    model.checkedPermissions.add("slack-chat-write");
    await model.approve();

    expect(calls(writesOf(sent))).toEqual([GRANT, RESOLVE, GRANT, RESOLVE]);
    expect(writesOf(sent)[2].body).toEqual({
      scope: "slack-api",
      account: "",
      permissions: ["slack-read-all", "slack-chat-write"],
    });
  });

  it("establishes the account again when the user picks another one between attempts", async () => {
    let isMachineReachable = false;
    const { model, sent } = await openRequest(
      awsWorld(),
      answering({ [GRANT]: () => (isMachineReachable ? null : refusal("UPSTREAM_UNREACHABLE", 502)) }),
    );
    model.selectedAccount = "alice@x";
    await model.approve();

    isMachineReachable = true;
    model.selectedAccount = "bob@x";
    typeAwsCredentials(model);
    await model.approve();

    expect(calls(writesOf(sent))).toEqual([GRANT, post("credentials/add"), GRANT, RESOLVE]);
    expect(writesOf(sent)[2].body).toMatchObject({ account: "bob@x" });
  });

  it("stops at a route that was refused, and approves without it once the switch is turned off", async () => {
    const { model, sent } = await openRequest(
      proxyWorld(),
      answering({ [ROUTE]: () => refusal("INVALID_ROUTE", 422) }),
    );
    await model.approve();

    expect(model.approvalError?.message).toBe(
      'This workspace can\'t send its requests through this computer any more. Turn off "Proxy through my desktop" ' +
        "and approve again.",
    );
    expect(calls(writesOf(sent))).toEqual([GRANT, ROUTE]);

    model.isProxyOn = false;
    await model.approve();

    // The grant stands; only the verdict was left to record.
    expect(calls(writesOf(sent))).toEqual([GRANT, ROUTE, RESOLVE]);
    expect(writesOf(sent)[2]).toEqual(
      verdict(
        "GRANTED",
        grantedNotice(`${SLACK_GRANTED} The proxy you asked for was not set up: the user turned it off.`),
      ),
    );
  });

  it("does not set the route again when Approve is pressed after a verdict that could not be recorded", async () => {
    let isBackendUp = false;
    const { model, sent } = await openRequest(
      proxyWorld(),
      answering({ [RESOLVE]: () => (isBackendUp ? null : jsonResponse({ error: "boom" }, 502)) }),
    );
    await model.approve();

    isBackendUp = true;
    await model.approve();

    expect(calls(writesOf(sent))).toEqual([GRANT, ROUTE, RESOLVE, RESOLVE]);
    // The agent is still told what the first attempt did about its proxy.
    expect((writesOf(sent)[3].body as { notice: string }).notice).toContain("Requests to Slack now leave from");
  });
});

describe("a request for a computer's own feature", () => {
  function openFile(
    detail: Partial<FileSharingPermissionDetail> = {},
    answers: Record<string, Answer> = {},
    options: Partial<InboxModelOptions> = {},
  ): Promise<Opened> {
    return openRequest(fileWorld(detail), answering(answers), options);
  }

  const GRANTED: Record<string, Answer> = { [FILE_GRANT]: () => jsonResponse({ outcome: "GRANTED", message: "done" }) };

  it("shows the dialog the backend computed, and asks nothing of the machine", async () => {
    const { model, sent } = await openFile();

    expect(model.detail).toEqual(FILE_DETAIL);
    expect(calls(sent)).toEqual([LIST, `GET ${machineRoute(WORKSPACE, "requests/evt-a")}`]);
  });

  it("says so when the backend computed no dialog for the request", async () => {
    const { model } = await openRequest({ requests: [FILE_REQUEST] });

    expect(model.detail).toEqual({ kind: "unsupported", message: "Unsupported request type" });
    expect(model.isApproveAllowed()).toBe(false);
  });

  it("gates approve on the file-sharing path being inside a shared root", async () => {
    const { model } = await openFile();

    expect(model.isApproveAllowed()).toBe(true);
    model.filePathValue = "/etc/passwd";
    expect(model.isApproveAllowed()).toBe(false);
    expect(model.isSharePathHintShown()).toBe(true);
    model.filePathValue = "~/ok.txt";
    expect(model.isApproveAllowed()).toBe(true);
    expect(model.isSharePathHintShown()).toBe(false);
  });

  it("starts the sync switch where the agent asked, and submits the choice with the path", async () => {
    const { model, sent } = await openFile({ is_sync_requested: true, sync_conflict: "WORKSPACE" }, GRANTED);

    expect(model.isSharePathSynced).toBe(true);
    expect(model.sharePathSyncConflict).toBe("WORKSPACE");
    model.sharePathSyncConflict = "THIS_COMPUTER";
    await model.approve();

    expect(writesOf(sent)).toEqual([
      {
        path: "/requests/evt-a/grant",
        method: "POST",
        body: {
          permissions: ["file-sharing"],
          file_path: ["/home/user/doc.txt"],
          sync: ["true"],
          sync_conflict: ["THIS_COMPUTER"],
        },
        isKeptAlive: false,
      },
    ]);
  });

  it("holds Approve on an edited path when this desktop cannot share one", async () => {
    const { model } = await openFile({ is_edited_path_shareable: false });
    expect(model.isApproveAllowed()).toBe(true);

    model.filePathValue = "~/other.txt";

    expect(model.isEditedPathUnshareable()).toBe(true);
    expect(model.isApproveAllowed()).toBe(false);
  });

  it("leaves the sync switch off when the agent did not ask, or the folder cannot be synced", async () => {
    const notAsked = await openFile();
    expect(notAsked.model.isSharePathSynced).toBe(false);

    // A switch that is on and greyed out would promise a copy Approve then
    // refuses to make.
    const unsyncable = await openFile({
      is_sync_requested: true,
      sync_unavailable_reason: "Only folders can be synced.",
    });
    expect(unsyncable.model.isSharePathSynced).toBe(false);
  });

  it("closes on the grant route's verdict and announces it against the request's workspace", async () => {
    let closed = false;
    const resolved: ResolvedRequest[] = [];
    const { model } = await openFile({}, GRANTED, {
      onClose: () => {
        closed = true;
      },
      onResolved: (announced) => resolved.push(announced),
    });

    await model.approve();

    expect(closed).toBe(true);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: "agent-alpha", verdict: "granted" }]);
  });

  it("fires a keepalive deny at the route the backend has, and closes", async () => {
    let closed = false;
    const { model, sent } = await openFile(
      {},
      { [FILE_DENY]: () => jsonResponse({ outcome: "DENIED" }) },
      {
        onClose: () => {
          closed = true;
        },
      },
    );

    model.deny();
    await settle();

    expect(closed).toBe(true);
    // The POST outlives the page it was fired from, which is what keepalive is
    // for: closing must not cancel the deny it closes on.
    expect(model.denyingIds.has("evt-a")).toBe(true);
    expect(writesOf(sent)).toEqual([{ path: "/requests/evt-a/deny", method: "POST", body: null, isKeptAlive: true }]);
  });

  it("keeps the request pending and shows the reason on FAILED", async () => {
    const resolved: ResolvedRequest[] = [];
    const { model } = await openFile(
      {},
      { [FILE_GRANT]: () => jsonResponse({ outcome: "FAILED", message: "The folder could not be shared." }) },
      { onResolved: (announced) => resolved.push(announced) },
    );

    await model.approve();

    expect(model.approvalError?.message).toBe("The folder could not be shared.");
    expect(model.isApproveBusy).toBe(false);
    expect(model.takePendingFailureScroll()).toBe(true);
    expect(resolved).toEqual([]);
  });

  it("keeps a FAILED approval's technical account out of the sentence", async () => {
    const { model } = await openFile(
      {},
      {
        [FILE_GRANT]: () =>
          jsonResponse({ outcome: "FAILED", message: "The folder could not be shared.", detail: "Error: EACCES" }),
      },
    );

    await model.approve();

    expect(model.approvalError).toEqual({ message: "The folder could not be shared.", details: "Error: EACCES" });
  });

  it("ends a request someone else already answered at once, with no bug report to file", async () => {
    const gone: string[] = [];
    const { model } = await openFile(
      {},
      {
        [FILE_GRANT]: () => jsonResponse({ error: "This request was already answered.", is_request_resolved: true }, 409),
      },
      { onGone: (requestId) => gone.push(requestId) },
    );

    await model.approve();

    expect(model.approvalError).toEqual({ message: "This request was already answered.", details: "HTTP 409" });
    expect(model.isApprovalErrorReportable).toBe(false);
    expect(model.isRequestGone).toBe(true);
    expect(gone).toEqual(["evt-a"]);
    expect(model.isApproveBusy).toBe(false);
  });

  it("leaves a request the popup was re-pointed at untouched by another's refused approval", async () => {
    const gone: string[] = [];
    const opened = makeModel(
      fileWorld(),
      answering({
        [FILE_GRANT]: () => {
          void opened.model.select("evt-b");
          return jsonResponse({ error: "This request was already answered.", is_request_resolved: true }, 409);
        },
      }),
      { onGone: (requestId) => gone.push(requestId) },
    );
    const { model } = opened;
    await model.select("evt-a");

    await model.approve();
    await settle();

    expect(gone).toEqual(["evt-a"]);
    expect(model.selectedId).toBe("evt-b");
    expect(model.isRequestGone).toBe(false);
    expect(model.approvalError).toBeNull();
  });

  it("ends the request at once when the workspace refused an approval the gateway took, keeping the bug report", async () => {
    // The verdict is already written, so nothing waits for the pending set to catch up.
    let closed = false;
    const { model } = await openFile(
      {},
      {
        [FILE_GRANT]: () =>
          jsonResponse(
            {
              error: "Imbue Studio couldn't apply this permission to the workspace.",
              detail: "push refused",
              is_request_resolved: true,
            },
            502,
          ),
      },
      {
        onClose: () => {
          closed = true;
        },
      },
    );

    await model.approve();

    expect(model.isRequestGone).toBe(true);
    expect(model.isApproveAllowed()).toBe(false);
    expect(model.isApprovalErrorReportable).toBe(true);
    expect(closed).toBe(false);

    model.close();
    expect(closed).toBe(true);
  });

  it.each([
    [true, "Imbue Studio couldn't answer this request. If this persists, report a bug."],
    [false, "Imbue Studio couldn't answer this request. Try again. If this persists, report a bug."],
  ])(
    "asks for another try at a refused approval with no sentence only while the request can still be answered (ended: %s)",
    async (isResolved, sentence) => {
      const { model } = await openFile(
        {},
        {
          [FILE_GRANT]: () =>
            jsonResponse({ detail: "push refused", ...(isResolved ? { is_request_resolved: true } : {}) }, 502),
        },
      );

      await model.approve();

      expect(model.approvalError?.message).toBe(sentence);
      expect(model.isApproveAllowed()).toBe(!isResolved);
    },
  );

  it("keeps a request whose approval failed open to another try", async () => {
    const { model } = await openFile(
      {},
      { [FILE_GRANT]: () => jsonResponse({ error: "Imbue Studio couldn't record this permission just now." }, 502) },
    );

    await model.approve();

    expect(model.isRequestGone).toBe(false);
    expect(model.isApproveAllowed()).toBe(true);
  });

  it("never shows a plain-text refusal of Approve as the sentence, keeping it behind See details", async () => {
    const { model } = await openFile(
      {},
      { [FILE_GRANT]: () => new Response("Internal Server Error: KeyError('host')", { status: 500 }) },
    );

    await model.approve();

    expect(model.approvalError).toEqual({
      message: "Imbue Studio couldn't answer this request. Try again. If this persists, report a bug.",
      details: "HTTP 500\nInternal Server Error: KeyError('host')",
    });
    expect(model.approvalRemedy).toBeNull();
  });

  it("offers the restart a refusal names when the permission service is not running", async () => {
    const { model } = await openFile(
      {},
      {
        [FILE_GRANT]: () =>
          jsonResponse(
            {
              error: "Imbue Studio's permission service isn't running, so this couldn't be saved.",
              detail: "Timed out after 30.0s waiting for a live forward",
              remedy: "RESTART_APP",
            },
            502,
          ),
      },
    );

    await model.approve();

    expect(model.approvalError?.message).toBe(
      "Imbue Studio's permission service isn't running, so this couldn't be saved.",
    );
    expect(model.approvalError?.details).toBe("HTTP 502\nTimed out after 30.0s waiting for a live forward");
    expect(model.approvalRemedy).toBe("RESTART_APP");
  });

  it.each([
    ["never got an answer", (): Promise<Response> => Promise.reject(new TypeError("Failed to fetch"))],
    ["was answered with something that is not JSON", (): Response => new Response("<html>ok</html>")],
  ])("says Imbue Studio did not respond when the Approve %s", async (_how, answer) => {
    const { model } = await openFile({}, { [FILE_GRANT]: answer });

    await model.approve();

    expect(model.approvalError?.message).toBe("Imbue Studio didn't respond just now. Approve again in a moment.");
    expect(model.approvalError?.details).toBe("No response.");
  });
});

describe("InboxModel custom-service requests", () => {
  const SERVICE = "custom_https_api_example_com";
  const BASE_URL = "https://api.example.com/";
  const LOGIN = { url: "https://api.example.com/login", flow: "cookie-capture", flow_params: {} };

  const REGISTER = post("services/register");
  const REMOVE = post("services/remove");
  const SIGN_IN = post("credentials/sign-in");
  const ADD = post("credentials/add");
  const GRANT = post("policy/grant");
  const ROUTE = post("policy/route");
  const RESOLVE = post("requests/evt-a/resolve");

  const FORM_PROMPT: ManualCredentialsPrompt = {
    parameters: [{ name: "token", label: "Token" }],
    message:
      "api.example.com has no browser sign-in, so Imbue Studio needs its credentials. Get them from the " +
      "provider and fill them in -- Approve stores them and creates the connection.",
    instructions: null,
  };

  const GRANTED_SENTENCE =
    `Your request to store credentials for ${BASE_URL} was granted. They are stored securely and ` +
    `this workspace can use them; requests to ${BASE_URL} will have them attached.`;

  const SIGN_IN_OPERATION = operation("credentials/sign-in", { service: SERVICE, account: null, is_new_account: false, method: null });
  const GRANT_OPERATION = operation("policy/grant", { scope: SERVICE, account: "", permissions: ["any"] });

  /** The service as a machine's catalog lists it once registered: with the
   * sign-in it was described with, or the one field its typed token goes in. */
  function registeredService(
    login: NonNullable<CatalogService["registration"]>["login"],
    credentialFields: readonly string[] = ["token"],
  ): CatalogService {
    return catalogService({
      name: SERVICE,
      display_name: BASE_URL,
      kind: "REGISTERED",
      scopes: [catalogScope({ scope: SERVICE, display_name: BASE_URL, permissions: [] })],
      sign_in: {
        is_browser_supported: login !== null,
        is_system_browser_supported: false,
        credential_fields: login === null ? credentialFields : [],
      },
      registration: { origin: "https://api.example.com", login, credential_header: null },
    });
  }

  function customRequest(payload: Record<string, unknown> = {}): PermissionRequest {
    return slackRequest({
      kind: "custom-service",
      payload: { domain: "api.example.com", scheme: "https", ...payload },
      rationale: "needs the widget API",
    });
  }

  /** The world's machine with its catalog replaced, under a version of its own. */
  function setCatalog(world: InboxWorld, services: readonly CatalogService[], version: string): void {
    world.snapshot = { ...(world.snapshot ?? machineSnapshot()), catalog_version: version };
    world.catalog = machineCatalog(services, version);
  }

  interface CustomSetup {
    /** What the agent sent beside the domain and the scheme. */
    payload?: Record<string, unknown>;
    world?: Partial<InboxWorld>;
    answers?: Record<string, Answer>;
    options?: Partial<InboxModelOptions>;
  }

  /** A model with a `custom-service` request on screen, over a machine that
   * keeps its catalog as a real one does: a service that is registered joins
   * it under a new version, and one that is removed leaves it. */
  async function openCustomService(setup: CustomSetup = {}): Promise<Opened & { world: InboxWorld }> {
    const { payload = {}, answers = {}, options = {} } = setup;
    const world: InboxWorld = {
      requests: [customRequest(payload)],
      snapshot: machineSnapshot(),
      catalog: inboxCatalog(),
      ...setup.world,
    };
    const builtIn = inboxCatalog().services;
    const login = (payload.login as NonNullable<CatalogService["registration"]>["login"] | undefined) ?? null;
    const answer = answering(answers);
    let version = 1;
    const opened = makeModel(
      world,
      (sent) => {
        const own = answer(sent);
        if (own !== null) return own;
        if (sent.path.endsWith("/services/register") || sent.path.endsWith("/services/remove")) {
          version += 1;
          const isRegistered = sent.path.endsWith("/services/register");
          setCatalog(world, isRegistered ? [...builtIn, registeredService(login)] : builtIn, `catalog-${version}`);
        }
        return null;
      },
      options,
    );
    await opened.model.select("evt-a");
    return { ...opened, world };
  }

  it("allows Approve, which is the only thing that can create the connection", async () => {
    // There is nothing to pick and nothing to fill in, so a disabled Approve
    // would leave the dialog able to deny and nothing else -- the feature would
    // render correctly and be unreachable.
    const { model, sent } = await openCustomService({ payload: { login: LOGIN } });

    expect(model.detail).toEqual({
      kind: "custom_service",
      request_id: "evt-a",
      agent_id: "agent-1",
      ws_name: "alpha",
      domain: "api.example.com",
      is_already_registered: false,
      domain_warning: "unreachable",
      base_api_url: BASE_URL,
      login_url: "https://api.example.com/login",
      is_system_browser_login_supported: false,
      is_capture_login: true,
      credential_header: null,
      unconnectable_reason: null,
      rationale: "needs the widget API",
      proxy: null,
    });
    expect(model.isApproveAllowed()).toBe(true);
    // No account is checked: the service has none yet.
    expect(model.isAccountCheckRunning).toBe(false);
    expect(calls(sent)).not.toContain(post("credentials/check"));
  });

  it("registers the service, signs in to it, grants it, and records the verdict", async () => {
    let closed = false;
    const resolved: ResolvedRequest[] = [];
    const { model, sent } = await openCustomService({
      payload: { login: LOGIN },
      options: {
        onClose: () => {
          closed = true;
        },
        onResolved: (entry) => resolved.push(entry),
      },
    });
    expect(model.isBrowserSignInPending()).toBe(true);

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("services/register", { domain: "api.example.com", scheme: "https", login: LOGIN }),
      SIGN_IN_OPERATION,
      GRANT_OPERATION,
      verdict("GRANTED", grantedNotice(GRANTED_SENTENCE)),
    ]);
    expect(closed).toBe(true);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: "agent-alpha", verdict: "granted" }]);
  });

  it("reads the catalog again once the service is registered, which is where the service is", async () => {
    const { model, sent } = await openCustomService({ payload: { login: LOGIN } });
    const before = sent.length;

    await model.approve();

    const since = calls(sent.slice(before));
    expect(since.indexOf(REGISTER)).toBeLessThan(since.indexOf(`GET ${machineRoute(WORKSPACE, "catalog")}`));
    expect(since.indexOf(`GET ${machineRoute(WORKSPACE, "catalog")}`)).toBeLessThan(since.indexOf(SIGN_IN));
  });

  it("shows no credential form until the service is registered", async () => {
    // The service does not exist until Approve registers it, so it has no
    // fields to build inputs from on the first render.
    const { model } = await openCustomService();
    expect(model.isBrowserSignInPending()).toBe(false);
    expect(model.manualCredentialsPrompt()).toBeNull();
  });

  it("registers on the first Approve and comes back with the credential form, blocking Approve until it is filled", async () => {
    const { model, sent } = await openCustomService({ payload: { header: "X-Api-Key: {token}" } });

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("services/register", { domain: "api.example.com", scheme: "https", header: "X-Api-Key: {token}" }),
    ]);
    // Still pending, now asking: not an error, and not a denial.
    expect(model.manualCredentialsPrompt()).toEqual(FORM_PROMPT);
    expect(model.approvalError).toBeNull();
    expect(model.isManualCredentialsFailureShown()).toBe(false);
    expect(model.takePendingFailureScroll()).toBe(false);
    expect(model.isApproveBusy).toBe(false);
    expect(model.isApproveAllowed()).toBe(false);

    model.manualCredentialValues.token = "secret-token";
    expect(model.isApproveAllowed()).toBe(true);
  });

  it("hands the form the agent's note on where the credential is found", async () => {
    const { model } = await openCustomService({ payload: { credential_instructions: "Settings > API keys" } });

    await model.approve();

    expect(model.manualCredentialsPrompt()).toEqual({ ...FORM_PROMPT, instructions: "Settings > API keys" });
  });

  it("sends the typed credentials on the second approve, without registering again", async () => {
    const { model, sent } = await openCustomService();

    await model.approve();
    model.manualCredentialValues.token = " secret-token ";
    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("services/register", { domain: "api.example.com", scheme: "https" }),
      operation("credentials/add", { service: SERVICE, account: "", values: { token: "secret-token" } }),
      GRANT_OPERATION,
      verdict("GRANTED", grantedNotice(GRANTED_SENTENCE)),
    ]);
  });

  it("starts a request that asks for the proxy with it on, and keeps the choice across the credential form", async () => {
    const proxied: CustomSetup = {
      payload: { proxy: true },
      world: { snapshot: machineSnapshot({ is_store_shared: false }), thisComputer: THIS_COMPUTER },
    };
    const switchedOff = await openCustomService(proxied);
    expect(switchedOff.model.isProxyOn).toBe(true);

    await switchedOff.model.approve();
    switchedOff.model.isProxyOn = false;
    switchedOff.model.manualCredentialValues.token = "secret-token";
    await switchedOff.model.approve();

    expect(calls(writesOf(switchedOff.sent))).toEqual([REGISTER, ADD, GRANT, RESOLVE]);
    expect(writesOf(switchedOff.sent)[3]).toEqual(
      verdict(
        "GRANTED",
        grantedNotice(`${GRANTED_SENTENCE} The proxy you asked for was not set up: the user turned it off.`),
      ),
    );

    const leftOn = await openCustomService(proxied);

    await leftOn.model.approve();
    leftOn.model.manualCredentialValues.token = "secret-token";
    await leftOn.model.approve();

    expect(writesOf(leftOn.sent).slice(3)).toEqual([
      operation("policy/route", { service: SERVICE, route: ["host-here", "self"] }),
      verdict(
        "GRANTED",
        grantedNotice(
          `${GRANTED_SENTENCE} Requests to ${BASE_URL} now leave from the desktop host-here, then your machine itself.`,
        ),
      ),
    ]);
  });

  it("sets no route for a custom-service request that did not ask for a proxy", async () => {
    const { model, sent } = await openCustomService({
      payload: { login: LOGIN },
      world: { snapshot: machineSnapshot({ is_store_shared: false }), thisComputer: THIS_COMPUTER },
    });
    expect(model.isProxyOn).toBe(false);

    await model.approve();

    expect(calls(writesOf(sent))).not.toContain(ROUTE);
    expect(writesOf(sent)[3]).toEqual(verdict("GRANTED", grantedNotice(GRANTED_SENTENCE)));
  });

  it("reports a rejected token as a failure, unlike the form's first appearance", async () => {
    const { model, sent } = await openCustomService({
      answers: { [ADD]: () => refusal("CREDENTIALS_REFUSED", 422, "not a token") },
    });

    await model.approve();
    expect(model.isManualCredentialsFailureShown()).toBe(false);
    expect(model.takePendingFailureScroll()).toBe(false);
    model.manualCredentialValues.token = "wrong-token";
    await model.approve();

    expect(model.manualCredentialsPrompt()?.message).toBe(
      "Imbue Studio couldn't store those credentials for api.example.com. *Check them and approve again.*",
    );
    expect(model.manualCredentialsFeedback?.details).toBe("not a token");
    expect(model.isManualCredentialsFailureShown()).toBe(true);
    expect(model.takePendingFailureScroll()).toBe(true);
    // What was typed is kept, and nothing was granted.
    expect(model.manualCredentialValues.token).toBe("wrong-token");
    expect(calls(writesOf(sent))).toEqual([REGISTER, ADD]);
  });

  it("connects a service the machine already has as it is, without registering it", async () => {
    const { model, sent } = await openCustomService({
      payload: { login: LOGIN },
      world: { catalog: machineCatalog([...inboxCatalog().services, registeredService(null)]) },
    });
    // The machine's own registration decides: it has no sign-in, whatever the request guessed.
    expect(model.detail).toMatchObject({ is_already_registered: true, login_url: null });

    await model.approve();
    expect(writesOf(sent)).toEqual([]);
    expect(model.manualCredentialsPrompt()).toEqual(FORM_PROMPT);
    model.manualCredentialValues.token = "secret-token";
    await model.approve();

    expect(calls(writesOf(sent))).toEqual([ADD, GRANT, RESOLVE]);
  });

  it("treats a service registered meanwhile as registered, reads it as the machine has it, and leaves it there", async () => {
    let isFirstSignIn = true;
    const { model, sent, world } = await openCustomService({
      payload: { login: LOGIN },
      answers: {
        [REGISTER]: () => refusal("SERVICE_EXISTS", 409),
        [SIGN_IN]: () => {
          if (!isFirstSignIn) return null;
          isFirstSignIn = false;
          return refusal("SIGN_IN_CANCELLED", 409);
        },
      },
    });
    // Another window registered it after this dialog read the machine.
    setCatalog(world, [...inboxCatalog().services, registeredService(LOGIN)], "catalog-elsewhere");
    const before = sent.length;

    await model.approve();

    expect(model.approvalError).toBeNull();
    expect(calls(sent.slice(before))).toEqual(
      expect.arrayContaining([
        `GET ${machineRoute(WORKSPACE, "snapshot")}`,
        `GET ${machineRoute(WORKSPACE, "catalog")}`,
      ]),
    );
    // The registration is not this approval's to take back when its sign-in is abandoned.
    expect(calls(writesOf(sent))).toEqual([REGISTER, SIGN_IN]);

    await model.approve();

    expect(calls(writesOf(sent))).toEqual([REGISTER, SIGN_IN, SIGN_IN, GRANT, RESOLVE]);
  });

  it("denies a request whose sign-in the server does not vouch for, telling the agent what the server publishes", async () => {
    let closed = false;
    const resolved: ResolvedRequest[] = [];
    const login = {
      url: "https://auth.elsewhere.com/authorize",
      flow: "mcp",
      flow_params: { mcpEndpoint: "https://api.example.com/mcp" },
    };
    const { model, sent } = await openCustomService({
      payload: { login },
      answers: {
        [REGISTER]: () =>
          jsonResponse(
            {
              code: "LOGIN_MISMATCH",
              error: "The server publishes other endpoints.",
              detail: null,
              published: [
                {
                  issuer: "https://api.example.com",
                  authorization_endpoint: "https://api.example.com/oauth/authorize",
                  token_endpoint: "https://api.example.com/oauth/token",
                  registration_endpoint: null,
                },
              ],
            },
            422,
          ),
      },
      options: {
        onClose: () => {
          closed = true;
        },
        onResolved: (entry) => resolved.push(entry),
      },
    });

    await model.approve();

    expect(writesOf(sent)).toEqual([
      operation("services/register", { domain: "api.example.com", scheme: "https", login }),
      verdict(
        "DENIED",
        deniedNotice(
          `Your request to store credentials for ${BASE_URL} was denied because its sign-in could not be trusted: ` +
            "https://api.example.com/mcp publishes different OAuth endpoints than the request names. Published:\n" +
            "https://api.example.com: authorization endpoint https://api.example.com/oauth/authorize, token endpoint " +
            "https://api.example.com/oauth/token, registration endpoint none published Nothing was stored. " +
            "You can ask again with a corrected sign-in.",
        ),
      ),
    ]);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: "agent-alpha", verdict: "denied" }]);
    expect(closed).toBe(true);
    expect(model.approvalError).toBeNull();
  });

  it("tells the agent why the endpoints had to stay with the domain when the server publishes none", async () => {
    const { model, sent } = await openCustomService({
      payload: { login: { url: "https://auth.elsewhere.com/authorize", flow: "mcp", flow_params: {} } },
      answers: {
        [REGISTER]: () =>
          jsonResponse(
            {
              code: "LOGIN_MISMATCH",
              error: "The sign-in is not on the request's domain.",
              detail: "auth.elsewhere.com is not api.example.com.",
              published: [],
            },
            422,
          ),
      },
    });

    await model.approve();

    expect((writesOf(sent)[1].body as { notice: string }).notice).toBe(
      deniedNotice(
        `Your request to store credentials for ${BASE_URL} was denied because its sign-in could not be trusted: ` +
          `${BASE_URL} publishes no OAuth metadata to check the sign-in against, so its endpoints have to stay ` +
          "with api.example.com: auth.elsewhere.com is not api.example.com. Nothing was stored. " +
          "You can ask again with a corrected sign-in.",
      ),
    );
  });

  it("takes back the registration it made when its sign-in is cancelled, and registers again on the next Approve", async () => {
    let isFirstSignIn = true;
    let closed = false;
    const { model, sent } = await openCustomService({
      payload: { login: LOGIN },
      answers: {
        [SIGN_IN]: () => {
          if (!isFirstSignIn) return null;
          isFirstSignIn = false;
          return refusal("SIGN_IN_CANCELLED", 409);
        },
      },
      options: {
        onClose: () => {
          closed = true;
        },
      },
    });

    await model.approve();

    // Nothing is connected to it, so it does not stay behind.
    expect(writesOf(sent)).toEqual([
      operation("services/register", { domain: "api.example.com", scheme: "https", login: LOGIN }),
      SIGN_IN_OPERATION,
      operation("services/remove", { service: SERVICE }),
    ]);
    expect(model.approvalError).toBeNull();
    expect(model.isApproveBusy).toBe(false);
    expect(model.isApproveAllowed()).toBe(true);
    expect(closed).toBe(false);

    await model.approve();

    expect(calls(writesOf(sent))).toEqual([REGISTER, SIGN_IN, REMOVE, REGISTER, SIGN_IN, GRANT, RESOLVE]);
    expect(closed).toBe(true);
  });

  it("registers again after a cancelled sign-in even when the catalog could not be read once it was taken back", async () => {
    const CATALOG = `GET ${machineRoute(WORKSPACE, "catalog")}`;
    let isFirstSignIn = true;
    let isCatalogReadable = true;
    const { model, sent } = await openCustomService({
      payload: { login: LOGIN },
      answers: {
        [SIGN_IN]: () => {
          if (!isFirstSignIn) return null;
          isFirstSignIn = false;
          return refusal("SIGN_IN_CANCELLED", 409);
        },
        [REMOVE]: () => {
          isCatalogReadable = false;
          return null;
        },
        [CATALOG]: () => (isCatalogReadable ? null : refusal("UPSTREAM_UNREACHABLE", 502)),
      },
    });
    await model.approve();
    expect(calls(writesOf(sent))).toEqual([REGISTER, SIGN_IN, REMOVE]);

    isCatalogReadable = true;
    await model.approve();

    expect(calls(writesOf(sent))).toEqual([REGISTER, SIGN_IN, REMOVE, REGISTER, SIGN_IN, GRANT, RESOLVE]);
  });

  it("takes back on Deny a registration whose catalog could not be read", async () => {
    const CATALOG = `GET ${machineRoute(WORKSPACE, "catalog")}`;
    let isRegistered = false;
    const { model, sent } = await openCustomService({
      answers: {
        [REGISTER]: () => {
          isRegistered = true;
          return null;
        },
        [CATALOG]: () => (isRegistered ? refusal("UPSTREAM_UNREACHABLE", 502) : null),
      },
    });
    await model.approve();
    expect(model.approvalError).not.toBeNull();
    expect(calls(writesOf(sent))).toEqual([REGISTER]);

    model.deny();
    await settle();

    expect(calls(writesOf(sent))).toEqual([REGISTER, RESOLVE, REMOVE]);
  });

  it("keeps the registration when its sign-in fails, and signs in again on the next Approve", async () => {
    let isFirstSignIn = true;
    const { model, sent } = await openCustomService({
      payload: { login: LOGIN },
      answers: {
        [SIGN_IN]: () => {
          if (!isFirstSignIn) return null;
          isFirstSignIn = false;
          return refusal("SIGN_IN_FAILED", 422, "Error: closed");
        },
      },
    });

    await model.approve();

    expect(model.approvalError?.message).toBe(
      "Could not sign in to api.example.com, so the connection was not granted. You can try approving again.",
    );
    expect(calls(writesOf(sent))).toEqual([REGISTER, SIGN_IN]);

    await model.approve();

    expect(calls(writesOf(sent))).toEqual([REGISTER, SIGN_IN, SIGN_IN, GRANT, RESOLVE]);
  });

  it("shows why the connection could not be set up when the registration is refused", async () => {
    const { model, sent } = await openCustomService({ answers: { [REGISTER]: () => refusal("INVALID_DOMAIN", 422) } });

    await model.approve();

    expect(model.approvalError?.message).toBe(
      "Imbue Studio couldn't set up the connection to api.example.com. Try again. If this persists, report a bug.",
    );
    expect(model.manualCredentialsPrompt()).toBeNull();
    expect(calls(writesOf(sent))).toEqual([REGISTER]);
  });

  it("does not sign in again when Approve is pressed after a grant that failed", async () => {
    let isMachineReachable = false;
    const { model, sent } = await openCustomService({
      payload: { login: LOGIN },
      answers: { [GRANT]: () => (isMachineReachable ? null : refusal("UPSTREAM_UNREACHABLE", 502)) },
    });
    await model.approve();
    expect(model.approvalError?.message).toBe(
      "Connected to api.example.com here, but the workspace didn't take the change. Try approving again.",
    );

    isMachineReachable = true;
    await model.approve();

    expect(calls(writesOf(sent))).toEqual([REGISTER, SIGN_IN, GRANT, GRANT, RESOLVE]);
  });

  it("denies with the notice for the origin, alone", async () => {
    const { model, sent } = await openCustomService({ payload: { login: LOGIN } });

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([
      verdict("DENIED", deniedNotice(`Your request to store credentials for ${BASE_URL} was denied.`)),
    ]);
  });

  it("takes back a registration that connected nothing when the request is then denied", async () => {
    const { model, sent } = await openCustomService();
    await model.approve();
    expect(model.manualCredentialsPrompt()).not.toBeNull();

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([
      operation("services/register", { domain: "api.example.com", scheme: "https" }),
      // The verdict goes first and is kept alive: it has to outlive the page.
      verdict("DENIED", deniedNotice(`Your request to store credentials for ${BASE_URL} was denied.`)),
      operation("services/remove", { service: SERVICE }),
    ]);
  });

  it("says so when the registration a denied request left behind could not be taken back", async () => {
    const raised: ErrorDialogRequest[] = [];
    const { model, sent } = await openCustomService({
      answers: { [REMOVE]: () => refusal("UPSTREAM_UNREACHABLE", 502) },
      options: { errorDialogs: { show: (request) => void raised.push(request) } },
    });
    await model.approve();

    model.deny();
    await settle();

    expect(calls(writesOf(sent))).toEqual([REGISTER, RESOLVE, REMOVE]);
    expect(raised).toHaveLength(1);
    expect(raised[0]).toMatchObject({
      title: REGISTRATION_NOT_REMOVED_TITLE,
      error: {
        message:
          "Imbue Studio couldn't remove the connection to api.example.com that approving this request set up. " +
          "It stays on the workspace's machine with nothing signed in to it.",
      },
      workspaceAgentId: WORKSPACE,
    });
  });

  it("says so when the registration a cancelled sign-in left behind could not be taken back, and keeps it for the next Approve", async () => {
    let isFirstSignIn = true;
    const { model, sent } = await openCustomService({
      payload: { login: LOGIN },
      answers: {
        [SIGN_IN]: () => {
          if (!isFirstSignIn) return null;
          isFirstSignIn = false;
          return refusal("SIGN_IN_CANCELLED", 409);
        },
        [REMOVE]: () => refusal("UPSTREAM_UNREACHABLE", 502),
      },
    });

    await model.approve();

    expect(model.approvalError?.message).toBe(
      "Imbue Studio couldn't remove the connection to api.example.com that approving this request set up. " +
        "It stays on the workspace's machine with nothing signed in to it.",
    );
    expect(calls(writesOf(sent))).toEqual([REGISTER, SIGN_IN, REMOVE]);

    await model.approve();

    // The service is still registered, so the next Approve signs in to it.
    expect(calls(writesOf(sent))).toEqual([REGISTER, SIGN_IN, REMOVE, SIGN_IN, GRANT, RESOLVE]);
  });

  it("tells the agent why when it denies a service the dialog had no way to connect", async () => {
    const { model, sent } = await openCustomService({
      world: { catalog: machineCatalog([...inboxCatalog().services, registeredService(null, [])]) },
    });
    await model.approve();
    // A form with nothing to fill in is the error itself, and Approve can do nothing about it.
    expect(model.manualCredentialsPrompt()).toEqual({
      parameters: [],
      message: "Imbue Studio can't set up api.example.com from here yet. You can deny this request -- the agent is told.",
    });
    expect(model.isManualCredentialsFailureShown()).toBe(true);
    expect(model.isApproveAllowed()).toBe(false);

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([
      verdict(
        "DENIED",
        deniedNotice(
          `Your request to store credentials for ${BASE_URL} was denied: it has no browser sign-in, and Imbue ` +
            "Studio can't tell which credentials it needs, so the user cannot set it up from the permission dialog.",
        ),
      ),
    ]);
  });
});

describe("the Chrome sign-in import offer", () => {
  const IMPORT_STATUS = "GET /ui/api/settings/browser-import";
  const IMPORT_MARK = "POST /ui/api/settings/browser-import/offered";
  const IMPORT_RUN = "POST /ui/api/settings/browser-import";
  const SIGN_IN = post("credentials/sign-in");

  const OFFER_DUE: Record<string, Answer> = {
    [IMPORT_STATUS]: () => jsonResponse({ is_offered: false, is_available: true }),
    [IMPORT_MARK]: () => jsonResponse({ is_offered: true, is_available: true }),
  };

  // Nothing signed in: the picker offers only the sign-in, so Approve is about
  // to open a browser.
  function openSignIn(answers: Record<string, Answer> = {}, world: InboxWorld = signInWorld()): Promise<Opened> {
    return openRequest(world, answering(answers));
  }

  /** A request that names an account the machine does not store. */
  function requestFor(account: string): PermissionRequest {
    return slackRequest({ payload: { ...REQUEST_A.payload, account } });
  }

  const USERS_OWN_BROWSER = slackCatalog({ is_system_browser_supported: true });

  it("knows when Approve is about to sign in", async () => {
    expect((await openSignIn()).model.isBrowserSignInPending()).toBe(true);
    // A stored account rides without a browser...
    const staged = await openRequest(slackWorld());
    expect(staged.model.isBrowserSignInPending()).toBe(false);
    // ...until the picker is moved to "Add account".
    staged.model.selectedAccount = NEW_ACCOUNT;
    expect(staged.model.isBrowserSignInPending()).toBe(true);
    // An account with no usable credentials -- one the agent asked for that is
    // not connected here, or a stored one gone stale -- signs in just like
    // "Add account" does.
    const unconnected = await openRequest(slackWorld({ requests: [requestFor("personal")] }));
    expect(unconnected.model.selectedAccount).toBe("personal");
    expect(unconnected.model.isBrowserSignInPending()).toBe(true);
    unconnected.model.selectedAccount = "";
    expect(unconnected.model.isBrowserSignInPending()).toBe(false);
    const stale = await openRequest(slackWorld({ check: { accounts: [{ account: "", status: "INVALID" }] } }));
    expect(stale.model.isBrowserSignInPending()).toBe(true);
    // A service with no browser flow connects by typed credentials instead.
    expect((await openRequest(awsWorld())).model.isBrowserSignInPending()).toBe(false);
  });

  it("knows when that sign-in opens latchkey's browser rather than the user's own", async () => {
    expect((await openSignIn()).model.isLatchkeyBrowserSignInPending()).toBe(true);
    // The first sign-in to a service that can use the user's own browser does.
    const first = await openSignIn({}, signInWorld({ catalog: USERS_OWN_BROWSER }));
    expect(first.model.isLatchkeyBrowserSignInPending()).toBe(false);
    // Adding an account keeps latchkey's browser where the sign-in takes the account logged in.
    const adding = await openRequest(slackWorld({ catalog: USERS_OWN_BROWSER }));
    adding.model.selectedAccount = NEW_ACCOUNT;
    expect(adding.model.isBrowserSignInPending()).toBe(true);
    expect(adding.model.isLatchkeyBrowserSignInPending()).toBe(true);
    // A stale account's re-sign-in goes to the user's own browser.
    const stale = await openRequest(
      slackWorld({
        catalog: USERS_OWN_BROWSER,
        snapshot: machineSnapshot({
          accounts: [
            { service: "slack", account: "", credential_type: "browser" },
            { service: "slack", account: "personal", credential_type: "browser" },
          ],
        }),
        check: {
          accounts: [
            { account: "", status: "VALID" },
            { account: "personal", status: "INVALID" },
          ],
        },
      }),
    );
    stale.model.selectedAccount = "personal";
    expect(stale.model.isBrowserSignInPending()).toBe(true);
    expect(stale.model.isLatchkeyBrowserSignInPending()).toBe(false);
    // An account the agent asked for that is not connected here is added, like
    // "Add account": latchkey's browser once the service has an account, the
    // user's own for the service's first.
    const addingRequested = await openRequest(
      slackWorld({ catalog: USERS_OWN_BROWSER, requests: [requestFor("personal")] }),
    );
    expect(addingRequested.model.isLatchkeyBrowserSignInPending()).toBe(true);
    const firstRequested = await openRequest(
      signInWorld({ catalog: USERS_OWN_BROWSER, requests: [requestFor("personal")] }),
    );
    expect(firstRequested.model.isBrowserSignInPending()).toBe(true);
    expect(firstRequested.model.isLatchkeyBrowserSignInPending()).toBe(false);
  });

  it("knows a GitHub sign-in opens latchkey's browser unless it goes through the GitHub app", async () => {
    const { model } = await openRequest(githubWorld());
    expect(model.isBrowserSignInPending()).toBe(true);
    expect(model.isLatchkeyBrowserSignInPending()).toBe(true);

    // The app is authorized in the user's own browser, which the import has nothing to give.
    model.chooseGithubApp(true);
    expect(model.isLatchkeyBrowserSignInPending()).toBe(false);
    // Another account of it is authorized there as well.
    model.selectedAccount = NEW_ACCOUNT;
    expect(model.isBrowserSignInPending()).toBe(true);
    expect(model.isLatchkeyBrowserSignInPending()).toBe(false);

    model.chooseGithubApp(false);
    expect(model.isLatchkeyBrowserSignInPending()).toBe(true);
  });

  it("knows that adding an account opens the user's own browser where the service asks there which account to use", async () => {
    // Said of this suite's Slack, as a computer says it of Google's services.
    const accountChoosing: Partial<InboxWorld> = {
      catalog: USERS_OWN_BROWSER,
      thisComputer: { device_id: "", account_choosing_sign_in_services: ["slack"] },
    };
    const adding = await openRequest(slackWorld(accountChoosing));
    adding.model.selectedAccount = NEW_ACCOUNT;
    expect(adding.model.isBrowserSignInPending()).toBe(true);
    expect(adding.model.isLatchkeyBrowserSignInPending()).toBe(false);
    const addingRequested = await openRequest(slackWorld({ ...accountChoosing, requests: [requestFor("personal")] }));
    expect(addingRequested.model.isBrowserSignInPending()).toBe(true);
    expect(addingRequested.model.isLatchkeyBrowserSignInPending()).toBe(false);
    // The capability is latchkey's to report: without it the sign-in stays in latchkey's browser.
    const withoutCapability = await openRequest(slackWorld({ thisComputer: accountChoosing.thisComputer }));
    withoutCapability.model.selectedAccount = NEW_ACCOUNT;
    expect(withoutCapability.model.isLatchkeyBrowserSignInPending()).toBe(true);
  });

  it("goes straight to the approval when the sign-in opens the user's own browser", async () => {
    const { model, sent } = await openSignIn(OFFER_DUE, signInWorld({ catalog: USERS_OWN_BROWSER }));

    await model.approve();
    await settle();

    expect(model.isBrowserImportOfferOpen).toBe(false);
    expect(calls(sent)).not.toContain(IMPORT_STATUS);
    expect(calls(sent)).toContain(SIGN_IN);
  });

  it("holds the first sign-in Approve behind the offer, and marks it as made", async () => {
    const { model, sent } = await openSignIn(OFFER_DUE);
    const before = sent.length;

    await model.approve();
    await settle();

    expect(model.isBrowserImportOfferOpen).toBe(true);
    expect(model.isApproveBusy).toBe(false);
    expect(calls(sent.slice(before))).toEqual([IMPORT_STATUS, IMPORT_MARK]);
  });

  it("goes straight to the approval when the offer was already made, or cannot be checked", async () => {
    const made = await openSignIn({
      [IMPORT_STATUS]: () => jsonResponse({ is_offered: true, is_available: true }),
    });
    await made.model.approve();
    expect(made.model.isBrowserImportOfferOpen).toBe(false);
    expect(calls(made.sent)).toContain(SIGN_IN);

    const unknowable = await openSignIn({ [IMPORT_STATUS]: () => new Response("", { status: 500 }) });
    await unknowable.model.approve();
    expect(unknowable.model.isBrowserImportOfferOpen).toBe(false);
    expect(calls(unknowable.sent)).toContain(SIGN_IN);
  });

  it("never asks on an Approve that opens no browser", async () => {
    const { model, sent } = await openRequest(slackWorld(), answering(OFFER_DUE));

    await model.approve();

    expect(calls(sent)).not.toContain(IMPORT_STATUS);
    expect(calls(writesOf(sent))).toEqual([post("policy/grant"), post("requests/evt-a/resolve")]);
  });

  it("declining goes on to the approval, and the offer is not made again on this page", async () => {
    const { model, sent } = await openSignIn({
      ...OFFER_DUE,
      [SIGN_IN]: () => refusal("SIGN_IN_FAILED", 422, "Error: closed"),
    });
    const countOf = (call: string): number => calls(sent).filter((entry) => entry === call).length;
    await model.approve();
    await settle();

    model.declineBrowserImport();
    await settle();

    expect(model.isBrowserImportOfferOpen).toBe(false);
    expect(countOf(SIGN_IN)).toBe(1);
    // A failed approval leaves the request pending; the next Approve must not
    // ask again.
    expect(model.approvalError).not.toBeNull();
    await model.approve();
    expect(model.isBrowserImportOfferOpen).toBe(false);
    expect(countOf(SIGN_IN)).toBe(2);
    expect(countOf(IMPORT_STATUS)).toBe(1);
  });

  it("accepting runs the import and then the approval", async () => {
    const { model, sent } = await openSignIn({
      ...OFFER_DUE,
      [IMPORT_RUN]: () => jsonResponse({ is_success: true, detail: "" }),
    });
    await model.approve();
    await settle();

    await model.acceptBrowserImport();

    expect(model.isBrowserImportOfferOpen).toBe(false);
    const order = calls(writesOf(sent));
    expect(order).toContain(IMPORT_RUN);
    expect(order.indexOf(IMPORT_RUN)).toBeLessThan(order.indexOf(SIGN_IN));
    expect(order[order.length - 1]).toBe(post("requests/evt-a/resolve"));
  });

  it("a failed import keeps the offer up with the reason, and approves nothing yet", async () => {
    const { model, sent } = await openSignIn({
      ...OFFER_DUE,
      [IMPORT_RUN]: () => jsonResponse(chromeMissingOutcome()),
    });
    await model.approve();
    await settle();

    await model.acceptBrowserImport();

    expect(model.isBrowserImportOfferOpen).toBe(true);
    expect(model.browserImport.error?.message).toBe(
      "Imbue Studio couldn't find Google Chrome's cookies on this computer.",
    );
    expect(calls(sent)).not.toContain(SIGN_IN);
  });

  it("dismissing the offer approves nothing, and holds while the import runs", async () => {
    const { model, sent } = await openSignIn({
      ...OFFER_DUE,
      [IMPORT_RUN]: () => new Promise<Response>(() => undefined),
    });
    await model.approve();
    await settle();

    model.dismissBrowserImportOffer();
    expect(model.isBrowserImportOfferOpen).toBe(false);
    expect(calls(sent)).not.toContain(SIGN_IN);

    model.isBrowserImportOfferOpen = true;
    void model.acceptBrowserImport();
    model.dismissBrowserImportOffer();
    expect(model.isBrowserImportOfferOpen).toBe(true);
  });

  it("answers given after the popup moved to another request approve nothing", async () => {
    const declined = await openSignIn(OFFER_DUE);
    await declined.model.approve();
    await settle();
    declined.model.selectedId = "evt-b";

    declined.model.declineBrowserImport();
    await settle();

    expect(declined.model.isBrowserImportOfferOpen).toBe(false);
    expect(calls(writesOf(declined.sent))).toEqual([IMPORT_MARK]);

    const imported = await openSignIn({
      ...OFFER_DUE,
      [IMPORT_RUN]: () => jsonResponse({ is_success: true, detail: "" }),
    });
    await imported.model.approve();
    await settle();
    imported.model.selectedId = "evt-b";

    await imported.model.acceptBrowserImport();

    expect(imported.model.isBrowserImportOfferOpen).toBe(false);
    expect(calls(writesOf(imported.sent))).toEqual([IMPORT_MARK, IMPORT_RUN]);
  });
});

describe("a remote-execution detail", () => {
  const detail = {
    kind: "remote_execution" as const,
    request_id: "evt-rx",
    agent_id: "agent-1",
    ws_name: "alpha",
    rationale: "install the CLI",
    device_hostname: "kims-laptop",
    program: null,
    resolved_program_path: null,
    is_program_interpreter: false,
    is_setting_enabled: false,
    is_workspace_shared: false,
  };

  it("allows Approve only while this device's switch is on, and submits no parameters", async () => {
    const world: InboxWorld = {
      requests: [slackRequest({ request_id: "evt-rx", kind: "remote-execution", payload: {} })],
      details: { "evt-rx": detail },
    };
    const { model, sent } = await openRequest(
      world,
      answering({ "POST /requests/evt-rx/grant": () => jsonResponse({ outcome: "GRANTED" }) }),
      {},
      "evt-rx",
    );
    expect(model.detail).toEqual(detail);
    expect(model.isApproveAllowed()).toBe(false);

    world.details = { "evt-rx": { ...detail, is_setting_enabled: true } };
    await model.reloadDetail();

    expect(model.isApproveAllowed()).toBe(true);
    await model.approve();
    expect(writesOf(sent)).toEqual([{ path: "/requests/evt-rx/grant", method: "POST", body: {}, isKeptAlive: false }]);
  });
});

describe("a sign-in that is likely to follow a request's dialog", () => {
  it("is said to the platform when the dialog opens on a service with nothing signed in", async () => {
    const { model, preparation } = makeModelPreparing(signInWorld());

    await model.select("evt-a");
    await checkAnswered(model);

    expect(model.isBrowserSignInPending()).toBe(true);
    expect(preparation.preparedFor).toEqual([WORKSPACE]);
  });

  it("is not said for a stored account that works, nor for a service connected by typing its credentials", async () => {
    const connected = makeModelPreparing(slackWorld());
    const typed = makeModelPreparing(awsWorld());

    await connected.model.select("evt-a");
    await checkAnswered(connected.model);
    await typed.model.select("evt-a");
    await checkAnswered(typed.model);

    expect(connected.preparation.preparedFor).toEqual([]);
    expect(typed.preparation.preparedFor).toEqual([]);
  });

  it("is said once the check of the dialog's accounts says the selected one does not work", async () => {
    const check = deferred<Response>();
    const { model, preparation } = makeModelPreparing(
      slackWorld(),
      answering({ [post("credentials/check")]: () => check.promise }),
    );
    await model.select("evt-a");
    const preparedWhileUnchecked = [...preparation.preparedFor];

    check.resolve(jsonResponse({ accounts: [{ account: "", status: "INVALID" }] }));
    await checkAnswered(model);

    expect(preparedWhileUnchecked).toEqual([]);
    expect(preparation.preparedFor).toEqual([WORKSPACE]);
  });

  it("has the browser that was made ready given up when the dialog closes with no sign-in asked for", async () => {
    const { model, preparation } = makeModelPreparing(signInWorld());
    await model.select("evt-a");
    await checkAnswered(model);

    model.close();

    expect(preparation.cancelCount).toBe(1);
  });

  it("has the browser that was made ready given up when the dialog moves on to a request that runs no sign-in", async () => {
    const { model, preparation } = makeModelPreparing(signInWorld({ requests: [REQUEST_A, AWS_REQUEST_B] }));
    await model.select("evt-a");
    await checkAnswered(model);

    await model.select("evt-b");
    await checkAnswered(model);

    expect(preparation.preparedFor).toEqual([WORKSPACE]);
    expect(model.isBrowserSignInPending()).toBe(false);
    expect(preparation.cancelCount).toBe(1);
  });

  it("has the browser that was made ready given up when the dialog moves on to a request that cannot be read", async () => {
    const { model, preparation } = makeModelPreparing(
      signInWorld(),
      answering({
        [`GET ${machineRoute("agent-beta", "requests/evt-b")}`]: () => Promise.reject(new TypeError("Failed to fetch")),
      }),
    );
    await model.select("evt-a");
    await checkAnswered(model);

    await model.select("evt-b");

    expect(model.detail?.kind).toBe("request_unread");
    expect(preparation.preparedFor).toEqual([WORKSPACE]);
    expect(preparation.cancelCount).toBe(1);
  });

  it("keeps the browser that was made ready until the check of the next dialog's accounts has answered", async () => {
    const check = deferred<Response>();
    const { model, preparation } = makeModelPreparing(
      { requests: [REQUEST_A, AWS_REQUEST_B], snapshot: twoAccountsOf("aws") },
      answering({ [post("credentials/check")]: () => check.promise }),
    );
    await model.select("evt-a");
    await checkAnswered(model);

    await model.select("evt-b");
    const cancelCountWhileUnchecked = preparation.cancelCount;
    check.resolve(jsonResponse(SECOND_ACCOUNT_STALE));
    await checkAnswered(model);

    expect(preparation.preparedFor).toEqual([WORKSPACE]);
    expect(cancelCountWhileUnchecked).toBe(0);
    expect(preparation.cancelCount).toBe(1);
  });

  it("is not said by a check of the dialog's accounts that answers after the dialog closed", async () => {
    const check = deferred<Response>();
    const { model, preparation } = makeModelPreparing(
      slackWorld(),
      answering({ [post("credentials/check")]: () => check.promise }),
    );
    await model.select("evt-a");

    model.close();
    check.resolve(jsonResponse({ accounts: [{ account: "", status: "INVALID" }] }));
    await checkAnswered(model);

    expect(preparation.preparedFor).toEqual([]);
  });

  it("leaves a sign-in that was asked for alone when the dialog is torn down", async () => {
    const { model, preparation } = makeModelPreparing(signInWorld(), undefined, true);
    await model.select("evt-a");
    await checkAnswered(model);

    model.dispose();

    expect(preparation.cancelCount).toBe(0);
  });
});
