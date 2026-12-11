// The request-review popup over a machine that keeps its requests: the
// machine records each verdict, with the grant an approval writes, and this
// page tells the agent. `inbox.test.ts` is the same popup over a machine
// whose requests the user's computer keeps.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  DENIAL_NOT_RECORDED_TITLE,
  DENIED_ELSEWHERE_ACCOUNT_CONNECTED_NOTICE,
  DENY_REQUEST,
  agentNotToldNotice,
  alreadyResolvedNotice,
  deniedElsewhereGrantedHereNotice,
  machineFailure,
} from "../machine/wording";
import { catalogScope, catalogService, machineCatalog, machineSnapshot } from "../platform/machine/fixtures.testing";
import type { PermissionRequest } from "../platform/machine/operations";
import { forwardedResponse, jsonResponse, settle } from "../testing";
import type { ErrorDialogRequest } from "./errorDialog";
import { InboxModel } from "./inbox";
import type { InboxDetail, InboxModelOptions, ResolvedRequest } from "./inbox";
import {
  chatMessageRoute,
  doorwayRoute,
  inboxBackend,
  inboxCatalog,
  machineRoute,
  slackRequest,
  slackSnapshot,
  writesOf,
} from "./inbox.testing";
import type { InboxWorld, SentRequest } from "./inbox.testing";
import { forgetWarmedRequestDetails } from "./requestDetailPrefetch";

type Answer = (sent: SentRequest) => Response | Promise<Response> | null;

const WORKSPACE = "agent-alpha";
/** The agent that filed the request, whose chat the notice goes to. */
const CHAT = "agent-1";

const RESOLVE = doorwayRoute(WORKSPACE, "requests/resolve");
const GRANT_LIMITED = doorwayRoute(WORKSPACE, "requests/grant-limited");
const KEPT = doorwayRoute(WORKSPACE, "requests");
const AGREEMENT = machineRoute(WORKSPACE, "device-grants/route-agreement");
const TELL = chatMessageRoute(WORKSPACE, CHAT);

const SLACK_GRANTED = "Your permission request for Slack was granted with the following permissions: slack-read-all.";
const SLACK_GRANTED_ONCE =
  `${SLACK_GRANTED} The grant holds for one request only: each request these permissions let through counts, ` +
  "whether or not the service then answers it, and so does a dry run. Ask again when you need more.";
const SLACK_DENIED = "Your permission request for Slack was denied.";
const SLACK_GRANT = { scope: "slack-api", account: "", permissions: ["slack-read-all"] };

const REQUEST = slackRequest();

const THIS_COMPUTER = {
  device_id: "host-here",
  hostname: "here",
  home_dir: "/home/me",
  is_command_execution_enabled: false,
  is_folder_sync_supported: true,
};

/** A machine that keeps its requests and stores Slack's default account, which works. */
function keptWorld(overrides: Partial<InboxWorld> = {}): InboxWorld {
  return { requests: [REQUEST], isKeptOnMachine: true, ...overrides };
}

/** The same machine, as one of the workspace's own, asked for a proxy from a computer that knows its device id. */
function proxyWorld(overrides: Partial<InboxWorld> = {}): InboxWorld {
  return keptWorld({
    requests: [slackRequest({ payload: { ...REQUEST.payload, proxy: true } })],
    snapshot: slackSnapshot({ is_store_shared: false }),
    thisComputer: THIS_COMPUTER,
    ...overrides,
  });
}

function post(path: string, body: unknown, isKeptAlive = false): SentRequest {
  return { path, method: "POST", body, isKeptAlive };
}

/** The verdict as the machine's doorway records it. A denial outlives the page that sent it. */
function verdict(word: "GRANTED" | "DENIED", grant?: object, requestId = "evt-a"): SentRequest {
  return post(
    RESOLVE,
    { request_id: requestId, verdict: word, ...(grant === undefined ? {} : { grant }) },
    word === "DENIED",
  );
}

/** The notice as the chat app is sent it. */
function told(sentence: string, resolution: "granted" | "denied", requestId = "evt-a"): SentRequest {
  return post(TELL, {
    message: `${sentence} (resolution: ${resolution}, request_id: ${requestId})`,
    message_id: `permission-${requestId}-${resolution}`,
  });
}

function answering(byPath: Record<string, Answer>): Answer {
  return (sent) => (Object.hasOwn(byPath, sent.path) ? byPath[sent.path](sent) : null);
}

function refusal(code: string, status: number, extra: object = {}): Response {
  return forwardedResponse({ code, error: `The operation was refused: ${code}.`, detail: null, ...extra }, status);
}

/** What the machine answers of the requests it keeps: the verdict it recorded for the request, or the request
 * still pending when it recorded none. */
function machineKeeps(word: "GRANTED" | "DENIED" | null, request: PermissionRequest = REQUEST): Response {
  const { request_id, agent_id, kind, payload, rationale, created_at, devices } = request;
  return forwardedResponse(
    word === null
      ? { pending: [{ request_id, agent_id, kind, payload, rationale, created_at, devices }], resolved: [] }
      : { pending: [], resolved: [{ request_id, agent_id, kind, verdict: word, resolved_at: "2026-01-01T00:00:00Z" }] },
  );
}

/** A request that got no answer at all, whatever became of it where it was sent. */
function unanswered(): never {
  throw new TypeError("Failed to fetch");
}

interface Opened {
  model: InboxModel;
  sent: SentRequest[];
  resolved: ResolvedRequest[];
  raised: ErrorDialogRequest[];
  isClosed: () => boolean;
}

/** A model with the request's dialog on screen and the check of its accounts answered. */
async function openRequest(world: InboxWorld, answer?: Answer, options: Partial<InboxModelOptions> = {}): Promise<Opened> {
  const { platform, sent } = inboxBackend(world, answer);
  const resolved: ResolvedRequest[] = [];
  const raised: ErrorDialogRequest[] = [];
  let closed = false;
  const model = new InboxModel({
    platform,
    onResolved: (announced) => resolved.push(announced),
    onClose: () => {
      closed = true;
    },
    errorDialogs: { show: (request) => void raised.push(request) },
    ...options,
  });
  await model.loadList();
  await model.select(world.requests[0].request_id);
  for (let turn = 0; turn < 10 && model.isAccountCheckRunning; turn += 1) await settle();
  return { model, sent, resolved, raised, isClosed: () => closed };
}

/** What a raised notice says, as the queue is handed it. */
function noticeOf(notice: { title: string; message: string }, workspaceAgentId: string | null = WORKSPACE) {
  return {
    title: notice.title,
    error: { message: notice.message, details: "" },
    isBugReportOffered: false,
    workspaceAgentId,
  };
}

beforeEach(() => {
  forgetWarmedRequestDetails();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("approving a request for a third-party service on a machine that keeps its requests", () => {
  it("writes the grant and records the verdict in one change, then tells the agent", async () => {
    const { model, sent, resolved, raised, isClosed } = await openRequest(keptWorld());

    await model.approve();
    await settle();

    // No grant of its own, and no verdict through the backend: the machine takes both at once.
    expect(writesOf(sent)).toEqual([verdict("GRANTED", SLACK_GRANT), told(SLACK_GRANTED, "granted")]);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
    expect(isClosed()).toBe(true);
    expect(raised).toEqual([]);
  });

  it("closes on the verdict, without waiting for the notice to reach the chat", async () => {
    let answerNotice: (response: Response) => void = () => undefined;
    const { model, sent, raised, isClosed } = await openRequest(
      keptWorld(),
      answering({ [TELL]: () => new Promise<Response>((resolve) => (answerNotice = resolve)) }),
    );

    await model.approve();

    expect(isClosed()).toBe(true);
    expect(model.isApproveBusy).toBe(false);
    expect(writesOf(sent).map((request) => request.path)).toEqual([RESOLVE, TELL]);
    expect(raised).toEqual([]);

    answerNotice(forwardedResponse({ detail: "The chat app is not ready." }, 503));
    await settle();
    expect(raised).toEqual([noticeOf(agentNotToldNotice("GRANTED", "NOT_TAKEN"))]);
  });

  it("runs the steps before the grant as for any machine: the sign-in first", async () => {
    const { model, sent } = await openRequest(keptWorld({ snapshot: machineSnapshot() }));

    await model.approve();

    expect(writesOf(sent).map((request) => request.path)).toEqual([
      machineRoute(WORKSPACE, "credentials/sign-in"),
      RESOLVE,
      TELL,
    ]);
  });

  it("has this computer agree to the route, then names it in the grant, in place of a route of its own", async () => {
    const { model, sent } = await openRequest(proxyWorld());
    expect(model.isProxyOn).toBe(true);

    await model.approve();

    expect(writesOf(sent)).toEqual([
      post(AGREEMENT, { service: "slack", is_agreed: true }),
      verdict("GRANTED", { ...SLACK_GRANT, proxy_device_id: "host-here" }),
      told(`${SLACK_GRANTED} Requests to Slack now leave from the desktop host-here, then your machine itself.`, "granted"),
    ]);
  });

  it("agrees to nothing, and names no computer, once the proxy was switched off", async () => {
    const { model, sent } = await openRequest(proxyWorld());

    model.isProxyOn = false;
    await model.approve();

    expect(writesOf(sent)).toEqual([
      verdict("GRANTED", SLACK_GRANT),
      told(`${SLACK_GRANTED} The proxy you asked for was not set up: the user turned it off.`, "granted"),
    ]);
  });

  it("names no computer for a service whose route already names this one", async () => {
    const { model, sent } = await openRequest(
      proxyWorld({ snapshot: slackSnapshot({ is_store_shared: false, routes: [{ service: "slack", route: ["host-here"] }] }) }),
    );

    await model.approve();

    expect(writesOf(sent).map((request) => [request.path, request.body])).toEqual([
      [RESOLVE, { request_id: "evt-a", verdict: "GRANTED", grant: SLACK_GRANT }],
      [TELL, expect.objectContaining({ message_id: "permission-evt-a-granted" })],
    ]);
  });

  it("records nothing when this computer could not agree, and leaves the request pending", async () => {
    const { model, sent, resolved, isClosed } = await openRequest(
      proxyWorld(),
      answering({ [AGREEMENT]: () => jsonResponse({ error: "The agreement could not be written." }, 500) }),
    );

    await model.approve();

    expect(writesOf(sent).map((request) => request.path)).toEqual([AGREEMENT]);
    expect(model.approvalError?.message).toBe("The agreement could not be written.");
    expect(resolved).toEqual([]);
    expect(isClosed()).toBe(false);
    expect(model.isApproveAllowed()).toBe(true);
  });

  it("leaves the request pending when the machine refuses after this computer agreed, and repeats both on the next try", async () => {
    let isRefused = true;
    const { model, sent, resolved, isClosed } = await openRequest(
      proxyWorld(),
      answering({ [RESOLVE]: () => (isRefused ? refusal("UPSTREAM_UNREACHABLE", 502) : null) }),
    );

    await model.approve();

    expect(writesOf(sent).map((request) => request.path)).toEqual([AGREEMENT, RESOLVE]);
    expect(model.approvalError?.message).toBe(
      "Imbue Studio couldn't apply this permission to the workspace, so the agent can't use Slack yet. " +
        "The request is still waiting -- try approving again.",
    );
    expect(resolved).toEqual([]);
    expect(isClosed()).toBe(false);

    isRefused = false;
    await model.approve();

    expect(writesOf(sent).map((request) => request.path)).toEqual([AGREEMENT, RESOLVE, AGREEMENT, RESOLVE, TELL]);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
    expect(isClosed()).toBe(true);
  });

  it("says the workspace can no longer route through this computer when the machine refuses the route", async () => {
    const { model } = await openRequest(proxyWorld(), answering({ [RESOLVE]: () => refusal("INVALID_ROUTE", 422) }));

    await model.approve();

    expect(model.approvalError?.message).toBe(
      'This workspace can\'t send its requests through this computer any more. Turn off "Proxy through my desktop" ' +
        "and approve again.",
    );
  });

  it("closes and says which verdict another client gave first, and tells the agent nothing", async () => {
    const { model, sent, resolved, raised, isClosed } = await openRequest(
      keptWorld(),
      answering({ [RESOLVE]: () => refusal("REQUEST_RESOLVED", 409, { verdict: "DENIED" }) }),
    );

    await model.approve();

    expect(writesOf(sent).map((request) => request.path)).toEqual([RESOLVE]);
    expect(isClosed()).toBe(true);
    // What listens hears the verdict the request has, not the one this page tried to give.
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "denied" }]);
    expect(raised).toEqual([noticeOf(alreadyResolvedNotice("DENIED"))]);
  });

  it("says the account it connected stays when another client denied the request first", async () => {
    let paneReloads = 0;
    const { model, raised, isClosed } = await openRequest(
      keptWorld({ snapshot: machineSnapshot() }),
      answering({ [RESOLVE]: () => refusal("REQUEST_RESOLVED", 409, { verdict: "DENIED" }) }),
      { onPermissionsChangedWithoutVerdict: () => paneReloads++ },
    );

    await model.approve();

    // The sign-in this approval ran stored an account before the machine was asked for the verdict.
    expect(isClosed()).toBe(true);
    expect(raised).toEqual([noticeOf(DENIED_ELSEWHERE_ACCOUNT_CONNECTED_NOTICE)]);
    // The notice sends the user to the Permissions pane, which nothing else has read the account into.
    expect(paneReloads).toBe(1);
  });

  it("says the account a sign-in for another account stored stays when another client denied the request first", async () => {
    let paneReloads = 0;
    const workStored = machineSnapshot({
      accounts: [{ service: "slack", account: "work@x", credential_type: "browser" }],
    });
    const { model, raised, isClosed } = await openRequest(
      keptWorld({
        requests: [slackRequest({ payload: { ...REQUEST.payload, account: "gn@x" } })],
        snapshot: machineSnapshot(),
      }),
      answering({
        [machineRoute(WORKSPACE, "credentials/sign-in")]: () => jsonResponse({ snapshot: workStored, account: "work@x" }),
        [RESOLVE]: () => refusal("REQUEST_RESOLVED", 409, { verdict: "DENIED" }),
      }),
      { onPermissionsChangedWithoutVerdict: () => paneReloads++ },
    );
    await model.approve();
    expect(isClosed()).toBe(false);

    model.selectedAccount = "work@x";
    await model.approve();

    expect(isClosed()).toBe(true);
    expect(raised).toEqual([noticeOf(DENIED_ELSEWHERE_ACCOUNT_CONNECTED_NOTICE)]);
    expect(paneReloads).toBe(1);
  });

  it("ends a request whose verdict the machine no longer names, with only Close to press", async () => {
    const gone: string[] = [];
    const { model, resolved, isClosed } = await openRequest(
      keptWorld(),
      answering({ [RESOLVE]: () => refusal("UNKNOWN_REQUEST", 404) }),
      { onGone: (requestId) => gone.push(requestId) },
    );

    await model.approve();

    expect(model.approvalError?.message).toBe("This request was already answered.");
    expect(model.isRequestGone).toBe(true);
    expect(gone).toEqual(["evt-a"]);
    expect(resolved).toEqual([]);
    expect(isClosed()).toBe(false);
  });

  it("lets the verdict stand when the workspace cannot be reached, says the agent was not told, and does not try again", async () => {
    const { model, sent, resolved, raised, isClosed } = await openRequest(
      keptWorld(),
      answering({ [TELL]: () => jsonResponse({ error: "Couldn't reach this workspace.", code: "UPSTREAM_UNREACHABLE" }, 502) }),
    );

    await model.approve();
    await settle();

    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
    expect(isClosed()).toBe(true);
    expect(raised).toEqual([noticeOf(agentNotToldNotice("GRANTED", "NOT_REACHED"))]);
    expect(writesOf(sent).filter((request) => request.path === TELL)).toHaveLength(1);
  });

  it("says the agent was not told when nothing answered the notice at all", async () => {
    const { model, raised } = await openRequest(
      keptWorld(),
      answering({
        [TELL]: () => {
          throw new TypeError("Failed to fetch");
        },
      }),
    );

    await model.approve();
    await settle();

    expect(raised).toEqual([noticeOf(agentNotToldNotice("GRANTED", "NOT_REACHED"))]);
  });

  describe("when the answer to the verdict never arrived and the request then leaves the pending set", () => {
    const STILL_WAITING =
      "Imbue Studio couldn't apply this permission to the workspace, so the agent can't use Slack yet. " +
      "The request is still waiting -- try approving again.";

    it("closes as approved on the verdict the machine recorded, and tells the agent", async () => {
      const { model, sent, resolved, raised, isClosed } = await openRequest(
        keptWorld(),
        answering({ [RESOLVE]: () => refusal("UPSTREAM_TIMEOUT", 504), [KEPT]: () => machineKeeps("GRANTED") }),
      );

      await model.approve();

      expect(model.approvalError?.message).toBe(STILL_WAITING);
      expect(isClosed()).toBe(false);
      expect(writesOf(sent)).toEqual([verdict("GRANTED", SLACK_GRANT)]);

      await model.refreshIfPendingChanged([]);
      await settle();

      expect(isClosed()).toBe(true);
      expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
      expect(writesOf(sent)).toEqual([verdict("GRANTED", SLACK_GRANT), told(SLACK_GRANTED, "granted")]);
      expect(raised).toEqual([]);
    });

    it("does the same for an approval nothing answered at all", async () => {
      const { model, sent, resolved, isClosed } = await openRequest(
        keptWorld(),
        answering({ [RESOLVE]: unanswered, [KEPT]: () => machineKeeps("GRANTED") }),
      );

      await model.approve();
      expect(isClosed()).toBe(false);

      await model.refreshIfPendingChanged([]);
      await settle();

      expect(isClosed()).toBe(true);
      expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
      expect(writesOf(sent)).toEqual([verdict("GRANTED", SLACK_GRANT), told(SLACK_GRANTED, "granted")]);
    });

    it("tells the agent once, however often the pending set changes while the machine is read", async () => {
      const reads: ((response: Response) => void)[] = [];
      const { model, sent, resolved } = await openRequest(
        keptWorld(),
        answering({
          [RESOLVE]: () => refusal("UPSTREAM_TIMEOUT", 504),
          [KEPT]: () => new Promise<Response>((resolve) => reads.push(resolve)),
        }),
      );
      await model.approve();

      const first = model.refreshIfPendingChanged([]);
      const second = model.refreshIfPendingChanged(["evt-b"]);
      await settle();
      expect(reads).toHaveLength(2);
      for (const answerRead of reads) answerRead(machineKeeps("GRANTED"));
      await Promise.all([first, second]);
      await settle();

      expect(writesOf(sent).filter((request) => request.path === TELL)).toEqual([told(SLACK_GRANTED, "granted")]);
      expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
    });

    it("closes and says the request was denied elsewhere when the machine holds the other verdict, and tells the agent nothing", async () => {
      const { model, sent, resolved, raised, isClosed } = await openRequest(
        keptWorld(),
        answering({ [RESOLVE]: () => refusal("UPSTREAM_TIMEOUT", 504), [KEPT]: () => machineKeeps("DENIED") }),
      );

      await model.approve();
      await model.refreshIfPendingChanged([]);
      await settle();

      expect(isClosed()).toBe(true);
      expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "denied" }]);
      expect(raised).toEqual([noticeOf(alreadyResolvedNotice("DENIED"))]);
      expect(writesOf(sent)).toEqual([verdict("GRANTED", SLACK_GRANT)]);
    });

    it("says another client approved, and tells the agent nothing, when the approval here had sent no verdict", async () => {
      const { model, sent, resolved, raised, isClosed } = await openRequest(
        proxyWorld(),
        answering({
          [AGREEMENT]: () => jsonResponse({ error: "The agreement could not be written." }, 500),
          [KEPT]: () => machineKeeps("GRANTED"),
        }),
      );

      await model.approve();
      await model.refreshIfPendingChanged([]);
      await settle();

      expect(isClosed()).toBe(true);
      expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
      expect(raised).toEqual([noticeOf(alreadyResolvedNotice("GRANTED"))]);
      expect(writesOf(sent).map((request) => request.path)).toEqual([AGREEMENT]);
    });

    it("keeps the failure up, with only Close to press, when the machine holds no verdict for the request", async () => {
      const gone: string[] = [];
      const { model, sent, resolved, raised, isClosed } = await openRequest(
        keptWorld(),
        answering({
          [RESOLVE]: () => refusal("UPSTREAM_TIMEOUT", 504),
          [KEPT]: () => forwardedResponse({ pending: [], resolved: [] }),
        }),
        { onGone: (requestId) => gone.push(requestId) },
      );

      await model.approve();
      await model.refreshIfPendingChanged([]);
      await settle();

      expect(sent.map((request) => request.path)).toContain(KEPT);
      expect(isClosed()).toBe(false);
      expect(model.isRequestGone).toBe(true);
      expect(model.approvalError?.message).toBe(STILL_WAITING);
      expect(gone).toEqual(["evt-a"]);
      expect(resolved).toEqual([]);
      expect(raised).toEqual([]);
      expect(writesOf(sent)).toEqual([verdict("GRANTED", SLACK_GRANT)]);
    });

    it("keeps the failure up when the machine's verdicts could not be read", async () => {
      const { model, sent, resolved, isClosed } = await openRequest(
        keptWorld(),
        answering({
          [RESOLVE]: () => refusal("UPSTREAM_TIMEOUT", 504),
          [KEPT]: () => refusal("UPSTREAM_UNREACHABLE", 502),
        }),
      );

      await model.approve();
      await model.refreshIfPendingChanged([]);
      await settle();

      expect(isClosed()).toBe(false);
      expect(model.isRequestGone).toBe(true);
      expect(model.approvalError?.message).toBe(STILL_WAITING);
      expect(resolved).toEqual([]);
      expect(writesOf(sent)).toEqual([verdict("GRANTED", SLACK_GRANT)]);
    });

    it("reads nothing for a failure that already said the request was answered", async () => {
      const { model, sent, resolved, isClosed } = await openRequest(
        keptWorld(),
        answering({ [RESOLVE]: () => refusal("UNKNOWN_REQUEST", 404), [KEPT]: () => machineKeeps("GRANTED") }),
      );

      await model.approve();
      await model.refreshIfPendingChanged([]);
      await settle();

      expect(sent.map((request) => request.path)).not.toContain(KEPT);
      expect(isClosed()).toBe(false);
      expect(model.approvalError?.message).toBe("This request was already answered.");
      expect(resolved).toEqual([]);
    });
  });
});

describe("allowing a request for a third-party service once", () => {
  /** The grant as the machine's doorway is sent it, for one request. */
  const grantedOnce = post(GRANT_LIMITED, { request_id: "evt-a", grant: SLACK_GRANT, use_limit: 1 });

  it("has the machine grant the request for one request, and tells the agent that it holds for one", async () => {
    const { model, sent, resolved, isClosed } = await openRequest(keptWorld({ isLimitedGrantServed: true }));

    await model.approveOnce();
    await settle();

    expect(model.isOnceOffered()).toBe(true);
    expect(writesOf(sent)).toEqual([grantedOnce, told(SLACK_GRANTED_ONCE, "granted")]);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
    expect(isClosed()).toBe(true);
  });

  it.each([
    { name: "whose doorway names no grant for a number of requests", world: keptWorld() },
    { name: "whose requests the user's computer keeps", world: { requests: [REQUEST] } },
  ])("is not offered for a machine $name, and sends nothing", async ({ world }) => {
    const { model, sent } = await openRequest(world);

    await model.approveOnce();
    await settle();

    expect(model.isOnceOffered()).toBe(false);
    expect(writesOf(sent)).toEqual([]);
  });

  it("is not offered for a request to create a connection", async () => {
    const request = slackRequest({
      kind: "custom-service",
      payload: { domain: "api.example.com", scheme: "https" },
    });
    const { model } = await openRequest(keptWorld({ requests: [request], isLimitedGrantServed: true }));

    expect(model.detail?.kind).toBe("custom_service");
    expect(model.isOnceOffered()).toBe(false);
  });

  it("leaves the request pending when the machine refuses, and an Approve after it grants for good", async () => {
    let isRefusing = true;
    const { model, sent, isClosed } = await openRequest(
      keptWorld({ isLimitedGrantServed: true }),
      answering({ [GRANT_LIMITED]: () => (isRefusing ? refusal("INTERNAL_ERROR", 500) : null) }),
    );

    await model.approveOnce();
    await settle();
    const isClosedAfterRefusal = isClosed();
    isRefusing = false;
    await model.approve();
    await settle();

    expect(isClosedAfterRefusal).toBe(false);
    expect(writesOf(sent)).toEqual([grantedOnce, verdict("GRANTED", SLACK_GRANT), told(SLACK_GRANTED, "granted")]);
    expect(isClosed()).toBe(true);
  });

  it("says the once-only approval is the one running while it runs, and of no other approval", async () => {
    const isOnceRunningWhenSent: boolean[] = [];
    const { model } = await openRequest(
      keptWorld({ isLimitedGrantServed: true }),
      answering({
        [GRANT_LIMITED]: () => {
          isOnceRunningWhenSent.push(model.isOnceApprovalRunning());
          return refusal("INTERNAL_ERROR", 500);
        },
        [RESOLVE]: () => {
          isOnceRunningWhenSent.push(model.isOnceApprovalRunning());
          return null;
        },
      }),
    );

    await model.approveOnce();
    await settle();
    const isOnceRunningAfterRefusal = model.isOnceApprovalRunning();
    await model.approve();
    await settle();

    expect(isOnceRunningWhenSent).toEqual([true, false]);
    expect(isOnceRunningAfterRefusal).toBe(false);
  });

  it("closes and says which verdict another client gave first", async () => {
    const { model, sent, raised, isClosed } = await openRequest(
      keptWorld({ isLimitedGrantServed: true }),
      answering({ [GRANT_LIMITED]: () => refusal("REQUEST_RESOLVED", 409, { verdict: "DENIED" }) }),
    );

    await model.approveOnce();
    await settle();

    expect(writesOf(sent)).toEqual([grantedOnce]);
    expect(raised).toEqual([noticeOf(alreadyResolvedNotice("DENIED"))]);
    expect(isClosed()).toBe(true);
  });
});

describe("denying a request on a machine that keeps its requests", () => {
  it("records the denial on the machine, kept alive, and then tells the agent", async () => {
    const { model, sent, resolved, raised, isClosed } = await openRequest(keptWorld());

    model.deny();
    expect(isClosed()).toBe(true);
    await settle();

    expect(writesOf(sent)).toEqual([verdict("DENIED"), told(SLACK_DENIED, "denied")]);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "denied" }]);
    expect(raised).toEqual([]);
  });

  it("says the agent was not told when the chat app did not take the notice", async () => {
    const { model, raised } = await openRequest(
      keptWorld(),
      answering({ [TELL]: () => forwardedResponse({ detail: "The agent's daemon is still starting." }, 503) }),
    );

    model.deny();
    await settle();

    expect(raised).toEqual([noticeOf(agentNotToldNotice("DENIED", "NOT_TAKEN"))]);
  });

  it("says the chat no longer exists when the workspace has no such chat", async () => {
    const { model, raised } = await openRequest(
      keptWorld(),
      answering({ [TELL]: () => forwardedResponse({ detail: "Chat 'agent-gone' not found" }, 404) }),
    );

    model.deny();
    await settle();

    expect(raised).toEqual([noticeOf(agentNotToldNotice("DENIED", "CHAT_NOT_FOUND"))]);
  });

  it("logs a notice that did not get to its chat as one line of text that holds the chat app's answer", async () => {
    const warned = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const { model } = await openRequest(
      keptWorld(),
      answering({ [TELL]: () => forwardedResponse({ detail: "Chat 'agent-gone' not found" }, 404) }),
    );

    model.deny();
    await settle();

    expect(warned.mock.calls).toEqual([
      [
        `The notice of request evt-a did not get to chat ${CHAT} of workspace ${WORKSPACE}: CHAT_NOT_FOUND, ` +
          "answered by upstream: HTTP 404\nChat 'agent-gone' not found",
      ],
    ]);
  });

  it("takes its denial back, and says so, when another client had approved the request first", async () => {
    const { model, sent, resolved, raised } = await openRequest(
      keptWorld(),
      answering({ [RESOLVE]: () => refusal("REQUEST_RESOLVED", 409, { verdict: "GRANTED" }) }),
    );

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([verdict("DENIED")]);
    expect(resolved.map((announced) => announced.verdict)).toEqual(["denied", "granted"]);
    expect(raised).toEqual([noticeOf(alreadyResolvedNotice("GRANTED"))]);
  });

  it("says a denial the machine did not record is still waiting, tells the agent nothing, and has the list read again", async () => {
    const unrecorded: string[] = [];
    const { model, sent, raised } = await openRequest(
      keptWorld(),
      answering({ [RESOLVE]: () => refusal("UPSTREAM_UNREACHABLE", 502) }),
      { onDenialNotRecorded: (requestId) => unrecorded.push(requestId) },
    );

    model.deny();
    expect(model.denyingIds.has("evt-a")).toBe(true);
    await settle();

    expect(writesOf(sent).map((request) => request.path)).toEqual([RESOLVE]);
    expect(raised).toHaveLength(1);
    expect(raised[0].title).toBe(DENIAL_NOT_RECORDED_TITLE);
    expect(raised[0].error.message).toBe(
      "Imbue Studio couldn't reach this workspace's machine to record that denial, so the request is still waiting. " +
        "Make sure it's running, then deny it again.",
    );
    expect(raised[0].workspaceAgentId).toBe(WORKSPACE);
    expect(unrecorded).toEqual(["evt-a"]);
    // The request can be opened again: its denial is no longer on its way.
    expect(model.denyingIds.has("evt-a")).toBe(false);
  });

  it("says a denial nothing answered is still waiting", async () => {
    const unrecorded: string[] = [];
    const { model, sent, raised } = await openRequest(
      keptWorld(),
      answering({
        [RESOLVE]: () => {
          throw new TypeError("Failed to fetch");
        },
      }),
      { onDenialNotRecorded: (requestId) => unrecorded.push(requestId) },
    );

    model.deny();
    await settle();

    expect(writesOf(sent).map((request) => request.path)).toEqual([RESOLVE]);
    expect(raised.map((notice) => notice.error)).toEqual([
      machineFailure(DENY_REQUEST, { status: 0, body: null }).error,
    ]);
    expect(raised[0].error.message).toContain("the request is still waiting");
    expect(unrecorded).toEqual(["evt-a"]);
  });

  it("lets a denial stand that the machine recorded though nothing answered, and tells the agent", async () => {
    const unrecorded: string[] = [];
    const { model, sent, resolved, raised } = await openRequest(
      keptWorld(),
      answering({ [RESOLVE]: unanswered, [KEPT]: () => machineKeeps("DENIED") }),
      { onDenialNotRecorded: (requestId) => unrecorded.push(requestId) },
    );

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([verdict("DENIED"), told(SLACK_DENIED, "denied")]);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "denied" }]);
    expect(raised).toEqual([]);
    expect(unrecorded).toEqual([]);
    // The denial stands, so the request is not one to open again.
    expect(model.denyingIds.has("evt-a")).toBe(true);
  });

  it("lets a denial stand that the machine recorded though its answer was lost on the way back", async () => {
    const { model, sent, raised } = await openRequest(
      keptWorld(),
      answering({ [RESOLVE]: () => refusal("UPSTREAM_TIMEOUT", 504), [KEPT]: () => machineKeeps("DENIED") }),
    );

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([verdict("DENIED"), told(SLACK_DENIED, "denied")]);
    expect(raised).toEqual([]);
  });

  it("takes its denial back when the machine holds an approval and nothing answered the denial", async () => {
    const unrecorded: string[] = [];
    const { model, sent, resolved, raised } = await openRequest(
      keptWorld(),
      answering({ [RESOLVE]: unanswered, [KEPT]: () => machineKeeps("GRANTED") }),
      { onDenialNotRecorded: (requestId) => unrecorded.push(requestId) },
    );

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([verdict("DENIED")]);
    expect(resolved.map((announced) => announced.verdict)).toEqual(["denied", "granted"]);
    expect(raised).toEqual([noticeOf(alreadyResolvedNotice("GRANTED"))]);
    expect(unrecorded).toEqual([]);
  });

  it("says a denial nothing answered is still waiting when the machine still holds the request pending", async () => {
    const unrecorded: string[] = [];
    const { model, sent, raised } = await openRequest(
      keptWorld(),
      answering({ [RESOLVE]: unanswered, [KEPT]: () => machineKeeps(null) }),
      { onDenialNotRecorded: (requestId) => unrecorded.push(requestId) },
    );

    model.deny();
    await settle();

    expect(sent.map((request) => request.path)).toContain(KEPT);
    expect(writesOf(sent)).toEqual([verdict("DENIED")]);
    expect(raised.map((notice) => [notice.title, notice.error])).toEqual([
      [DENIAL_NOT_RECORDED_TITLE, machineFailure(DENY_REQUEST, { status: 0, body: null }).error],
    ]);
    expect(unrecorded).toEqual(["evt-a"]);
    expect(model.denyingIds.has("evt-a")).toBe(false);
  });

  it("says nothing of a denial the machine refused because the request is gone", async () => {
    const unrecorded: string[] = [];
    const { model, sent, raised } = await openRequest(
      keptWorld(),
      answering({ [RESOLVE]: () => refusal("UNKNOWN_REQUEST", 404) }),
      { onDenialNotRecorded: (requestId) => unrecorded.push(requestId) },
    );

    model.deny();
    await settle();

    expect(writesOf(sent).map((request) => request.path)).toEqual([RESOLVE]);
    expect(raised).toEqual([]);
    expect(unrecorded).toEqual([]);
  });

  it("can deny a request whose machine could not be read", async () => {
    const { model, sent } = await openRequest(
      keptWorld(),
      answering({ [machineRoute(WORKSPACE, "snapshot")]: () => refusal("STORE_UNAVAILABLE", 503) }),
    );
    expect(model.detail?.kind).toBe("machine_unreadable");

    model.deny();
    await settle();

    // Named by its scope, since no catalog was read to name it by.
    expect(writesOf(sent)).toEqual([
      verdict("DENIED"),
      told("Your permission request for slack-api was denied.", "denied"),
    ]);
  });
});

describe("a custom-service request on a machine that keeps its requests", () => {
  const SERVICE = "custom_https_api_example_com";
  const BASE_URL = "https://api.example.com/";
  const CUSTOM_PAYLOAD = { domain: "api.example.com", scheme: "https" };
  const LOGIN = { url: "https://api.example.com/login", flow: "cookie-capture", flow_params: {} };
  const REGISTER = machineRoute(WORKSPACE, "services/register");

  it("denies a request whose sign-in the server does not vouch for on the machine, and tells the agent why", async () => {
    const mismatched = slackRequest({
      kind: "custom-service",
      payload: {
        ...CUSTOM_PAYLOAD,
        login: { ...LOGIN, flow: "mcp", flow_params: { mcpEndpoint: "https://api.example.com/mcp" } },
      },
    });
    const { model, sent, resolved } = await openRequest(
      keptWorld({ requests: [mismatched] }),
      answering({
        [REGISTER]: () =>
          jsonResponse({ code: "LOGIN_MISMATCH", error: "The endpoints differ.", detail: "no metadata", published: [] }, 422),
      }),
    );

    await model.approve();

    const writes = writesOf(sent);
    expect(writes.map((request) => request.path)).toEqual([REGISTER, RESOLVE, TELL]);
    expect(writes[1]).toEqual(verdict("DENIED"));
    expect((writes[2].body as { message: string }).message).toContain("was denied because its sign-in could not be trusted");
    expect((writes[2].body as { message_id: string }).message_id).toBe("permission-evt-a-denied");
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "denied" }]);
  });

  it("signs in to a service the machine already has, and grants the whole of its scope with the verdict", async () => {
    const service = catalogService({
      name: SERVICE,
      display_name: BASE_URL,
      kind: "REGISTERED",
      scopes: [catalogScope({ scope: SERVICE, display_name: BASE_URL, permissions: [] })],
      sign_in: { is_browser_supported: true, is_system_browser_supported: false, credential_fields: [] },
      registration: { origin: "https://api.example.com", login: LOGIN, credential_header: null },
    });
    const { model, sent, resolved } = await openRequest(
      keptWorld({
        requests: [slackRequest({ kind: "custom-service", payload: { ...CUSTOM_PAYLOAD, login: LOGIN } })],
        snapshot: machineSnapshot(),
        catalog: machineCatalog([...inboxCatalog().services, service]),
      }),
    );

    await model.approve();

    expect(writesOf(sent)).toEqual([
      post(machineRoute(WORKSPACE, "credentials/sign-in"), { service: SERVICE, account: null, is_new_account: false, method: null }),
      verdict("GRANTED", { scope: SERVICE, account: "", permissions: ["any"] }),
      told(
        `Your request to store credentials for ${BASE_URL} was granted. They are stored securely and ` +
          `this workspace can use them; requests to ${BASE_URL} will have them attached.`,
        "granted",
      ),
    ]);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
  });
});

describe("a request for a computer's own feature on a machine that keeps its requests", () => {
  const FILE_REQUEST = slackRequest({
    kind: "file-sharing",
    payload: { path: "/home/user/doc.txt", access: "READ" },
    rationale: "summarize",
  });
  const FILE_DETAIL = {
    kind: "file_sharing",
    request_id: "evt-a",
    agent_id: "agent-1",
    ws_name: "alpha",
    rationale: "summarize",
    file_path: "/home/user/doc.txt",
    access: "READ",
    access_human_label: "read-only",
    allowed_roots: ["/home/user"],
    home_dir: "/home/user",
    is_sync_supported: true,
    is_sync_requested: false,
    sync_conflict: "NEWER",
    sync_unavailable_reason: "",
    is_edited_path_shareable: true,
  };
  const GRANT = "/requests/evt-a/grant";
  const DENY = "/requests/evt-a/deny";
  const FILE_GRANTED = "Your read-only file-sharing permission request for '/home/user/doc.txt' on device host-here was granted.";

  function fileWorld(request: PermissionRequest = FILE_REQUEST, overrides: Partial<InboxWorld> = {}): InboxWorld {
    return keptWorld({ requests: [request], details: { "evt-a": FILE_DETAIL }, thisComputer: THIS_COMPUTER, ...overrides });
  }

  const granting = (message: string | undefined, outcome = "GRANTED"): Record<string, Answer> => ({
    [GRANT]: () => jsonResponse({ outcome, ...(message === undefined ? {} : { message }) }),
  });

  it("has the backend do the computer's part, then records the verdict on the machine and tells the agent what the backend worded", async () => {
    let paneReloads = 0;
    const { model, sent, resolved, raised, isClosed } = await openRequest(fileWorld(), answering(granting(FILE_GRANTED)), {
      onPermissionsChangedWithoutVerdict: () => paneReloads++,
    });

    await model.approve();
    await settle();

    // The verdict changes the pending set, which is what has the pane read again.
    expect(paneReloads).toBe(0);

    const writes = writesOf(sent);
    expect(writes.map((request) => request.path)).toEqual([GRANT, RESOLVE, TELL]);
    // No grant travels with the verdict: this computer keeps what it granted.
    expect(writes[1]).toEqual(verdict("GRANTED"));
    expect(writes[2]).toEqual(told(FILE_GRANTED, "granted"));
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
    expect(isClosed()).toBe(true);
    expect(raised).toEqual([]);
  });

  it("sends a notice that already carries the request's tag as it stands", async () => {
    const tagged = `${FILE_GRANTED} (resolution: granted, request_id: evt-a)`;
    const { model, sent } = await openRequest(fileWorld(), answering(granting(tagged)));

    await model.approve();

    expect(writesOf(sent)[2]).toEqual(post(TELL, { message: tagged, message_id: "permission-evt-a-granted" }));
  });

  it("tells the agent the answer in general words when the backend worded none", async () => {
    const { model, sent } = await openRequest(fileWorld(), answering(granting(undefined)));

    await model.approve();

    expect(writesOf(sent)[2]).toEqual(told("Your permission request was granted.", "granted"));
  });

  it("records the denial the backend's grant route came to", async () => {
    const notApplied = "Your request was approved, but the grant could not be written.";
    const { model, sent, resolved } = await openRequest(fileWorld(), answering(granting(notApplied, "DENIED")));

    await model.approve();

    expect(writesOf(sent).slice(1)).toEqual([verdict("DENIED"), told(notApplied, "denied")]);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "denied" }]);
  });

  it("records nothing on the machine for an approval the backend could not carry out", async () => {
    const { model, sent, isClosed } = await openRequest(
      fileWorld(),
      answering({ [GRANT]: () => jsonResponse({ outcome: "FAILED", message: "The folder could not be shared." }) }),
    );

    await model.approve();

    expect(writesOf(sent).map((request) => request.path)).toEqual([GRANT]);
    expect(model.approvalError?.message).toBe("The folder could not be shared.");
    expect(isClosed()).toBe(false);
  });

  it("leaves the request pending, with the reason, when the machine could not record the verdict", async () => {
    let paneReloads = 0;
    const { model, sent, resolved, isClosed } = await openRequest(
      fileWorld(),
      answering({ ...granting(FILE_GRANTED), [RESOLVE]: () => refusal("UPSTREAM_TIMEOUT", 504) }),
      { onPermissionsChangedWithoutVerdict: () => paneReloads++ },
    );

    await model.approve();

    // The pending set did not change, so nothing else has the Permissions pane read the grant.
    expect(paneReloads).toBe(1);

    expect(writesOf(sent).map((request) => request.path)).toEqual([GRANT, RESOLVE]);
    // The grant this computer wrote is in force, which a user who then denies has to know.
    expect(model.approvalError?.message).toBe(
      "This workspace's machine took too long to answer. Try again in a moment. The permission is already on for " +
        "this computer. You can turn it off in the workspace's Permissions.",
    );
    expect(resolved).toEqual([]);
    expect(isClosed()).toBe(false);
    expect(model.isApproveAllowed()).toBe(true);
  });

  it("closes as approved, and tells the agent what the backend worded, when the machine recorded a verdict it never answered", async () => {
    const { model, sent, resolved, raised, isClosed } = await openRequest(
      fileWorld(),
      answering({
        ...granting(FILE_GRANTED),
        [RESOLVE]: () => refusal("UPSTREAM_TIMEOUT", 504),
        [KEPT]: () => machineKeeps("GRANTED", FILE_REQUEST),
      }),
    );

    await model.approve();
    expect(isClosed()).toBe(false);
    expect(writesOf(sent).map((request) => request.path)).toEqual([GRANT, RESOLVE]);

    await model.refreshIfPendingChanged([]);
    await settle();

    expect(isClosed()).toBe(true);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
    expect(writesOf(sent).slice(1)).toEqual([verdict("GRANTED"), told(FILE_GRANTED, "granted")]);
    expect(raised).toEqual([]);
  });

  it("says the permission is on for this computer when the machine holds another client's denial in place of the approval it never answered", async () => {
    const { model, sent, resolved, raised, isClosed } = await openRequest(
      fileWorld(),
      answering({
        ...granting(FILE_GRANTED),
        [RESOLVE]: () => refusal("UPSTREAM_TIMEOUT", 504),
        [KEPT]: () => machineKeeps("DENIED", FILE_REQUEST),
      }),
    );

    await model.approve();
    await model.refreshIfPendingChanged([]);
    await settle();

    expect(isClosed()).toBe(true);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "denied" }]);
    expect(raised).toEqual([noticeOf(deniedElsewhereGrantedHereNotice("file-sharing"))]);
    expect(writesOf(sent).map((request) => request.path)).toEqual([GRANT, RESOLVE]);
  });

  it("says the permission is on for this computer when the machine no longer names the request", async () => {
    const { model, isClosed } = await openRequest(
      fileWorld(),
      answering({ ...granting(FILE_GRANTED), [RESOLVE]: () => refusal("UNKNOWN_REQUEST", 404) }),
    );

    await model.approve();

    expect(model.approvalError?.message).toBe(
      "This request was already answered. The permission is already on for this computer. You can turn it off in " +
        "the workspace's Permissions.",
    );
    expect(model.isRequestGone).toBe(true);
    expect(isClosed()).toBe(false);
  });

  it("says nothing of a permission when the denial the backend's grant route came to was not recorded", async () => {
    let paneReloads = 0;
    const { model } = await openRequest(
      fileWorld(),
      answering({
        ...granting("Your request was approved, but the grant could not be written.", "DENIED"),
        [RESOLVE]: () => refusal("UPSTREAM_TIMEOUT", 504),
      }),
      { onPermissionsChangedWithoutVerdict: () => paneReloads++ },
    );

    await model.approve();

    expect(paneReloads).toBe(0);

    expect(model.approvalError?.message).toBe("This workspace's machine took too long to answer. Try again in a moment.");
  });

  it("says the permission is on for this computer when another client denied the request first", async () => {
    let paneReloads = 0;
    const { model, sent, resolved, raised, isClosed } = await openRequest(
      fileWorld(),
      answering({ ...granting(FILE_GRANTED), [RESOLVE]: () => refusal("REQUEST_RESOLVED", 409, { verdict: "DENIED" }) }),
      { onPermissionsChangedWithoutVerdict: () => paneReloads++ },
    );

    await model.approve();
    await settle();

    // The notice sends the user to the Permissions pane, which has to show the permission it names.
    expect(paneReloads).toBe(1);

    // The grant this computer wrote stands, and nothing takes it back or tells the agent.
    expect(writesOf(sent).map((request) => request.path)).toEqual([GRANT, RESOLVE]);
    expect(isClosed()).toBe(true);
    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "denied" }]);
    expect(raised).toEqual([noticeOf(deniedElsewhereGrantedHereNotice("file-sharing"))]);
  });

  it("sends nobody to the workspace's Permissions when the permission that stands is one it has no switch for", async () => {
    const accountsRequest = slackRequest({ kind: "accounts", payload: {}, rationale: "pick an account" });
    const accountsDetail = {
      kind: "accounts",
      request_id: "evt-a",
      agent_id: "agent-1",
      ws_name: "alpha",
      rationale: "pick an account",
    };
    const accountsGranted = "Your request to list this device's signed-in accounts was granted.";
    const accountsWorld = (): InboxWorld => fileWorld(accountsRequest, { details: { "evt-a": accountsDetail } });

    const deniedElsewhere = await openRequest(
      accountsWorld(),
      answering({ ...granting(accountsGranted), [RESOLVE]: () => refusal("REQUEST_RESOLVED", 409, { verdict: "DENIED" }) }),
    );
    await deniedElsewhere.model.approve();
    await settle();

    expect(deniedElsewhere.raised).toEqual([
      noticeOf({
        title: "Already denied elsewhere",
        message:
          "This request was already denied from another window or device. Your approval still turned the permission " +
          "on for this computer.",
      }),
    ]);

    const notRecorded = await openRequest(
      accountsWorld(),
      answering({ ...granting(accountsGranted), [RESOLVE]: () => refusal("UPSTREAM_TIMEOUT", 504) }),
    );
    await notRecorded.model.approve();

    expect(notRecorded.model.approvalError?.message).toBe(
      "This workspace's machine took too long to answer. Try again in a moment. The permission is already on for " +
        "this computer.",
    );
  });

  it("says another client approved first when the backend's grant route came to a denial", async () => {
    const { model, resolved, raised } = await openRequest(
      fileWorld(),
      answering({
        ...granting("Your request was approved, but the grant could not be written.", "DENIED"),
        [RESOLVE]: () => refusal("REQUEST_RESOLVED", 409, { verdict: "GRANTED" }),
      }),
    );

    await model.approve();

    expect(resolved).toEqual([{ requestId: "evt-a", agentId: WORKSPACE, verdict: "granted" }]);
    expect(raised).toEqual([noticeOf(alreadyResolvedNotice("GRANTED"))]);
  });

  it("says the chat no longer exists when the workspace has no such chat", async () => {
    const { model, raised, isClosed } = await openRequest(
      fileWorld(),
      answering({ ...granting(FILE_GRANTED), [TELL]: () => forwardedResponse({ detail: "No such chat." }, 404) }),
    );

    await model.approve();
    await settle();

    expect(isClosed()).toBe(true);
    expect(raised).toEqual([noticeOf(agentNotToldNotice("GRANTED", "CHAT_NOT_FOUND"))]);
  });

  it("denies on the machine, not through the backend's deny route, and words the denial itself", async () => {
    const { model, sent } = await openRequest(fileWorld());

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([
      verdict("DENIED"),
      told("Your read-only file-sharing permission request for '/home/user/doc.txt' was denied.", "denied"),
    ]);
    expect(sent.map((request) => request.path)).not.toContain(DENY);
  });

  describe("addressed to computers", () => {
    const addressedTo = (devices: PermissionRequest["devices"]): PermissionRequest => ({ ...FILE_REQUEST, devices });
    const otherComputer = (model: InboxModel): InboxDetail | null => model.detail;

    it("says a request that names other computers is for another computer, which this one can deny and cannot approve", async () => {
      const { model, sent, isClosed } = await openRequest(fileWorld(addressedTo(["host-office", "host-studio"])));

      expect(otherComputer(model)).toEqual({
        kind: "other_computer",
        is_client_without_computer: false,
        rationale: "summarize",
        device_ids: ["host-office", "host-studio"],
      });
      expect(model.isApproveAllowed()).toBe(false);

      await model.approve();
      expect(writesOf(sent)).toEqual([]);
      expect(isClosed()).toBe(false);

      model.deny();
      await settle();
      expect(writesOf(sent)).toEqual([
        verdict("DENIED"),
        told("Your read-only file-sharing permission request for '/home/user/doc.txt' was denied.", "denied"),
      ]);
    });

    it("shows the request's own dialog on a computer the request names, and on any computer for one that names every one", async () => {
      const named = await openRequest(fileWorld(addressedTo(["host-office", "host-here"])));
      const everyone = await openRequest(fileWorld(addressedTo("*")));
      const unaddressed = await openRequest(fileWorld(addressedTo(null)));

      for (const { model } of [named, everyone, unaddressed]) {
        expect(model.detail).toEqual(FILE_DETAIL);
        expect(model.isApproveAllowed()).toBe(true);
      }
    });

    it("reads a computer with no device id as none of the computers a request names", async () => {
      const { model } = await openRequest(
        fileWorld(addressedTo(["host-office"]), { thisComputer: { ...THIS_COMPUTER, device_id: "" } }),
      );

      expect(model.detail?.kind).toBe("other_computer");
    });
  });
});

describe("a request the backend says its machine keeps, when the machine's own status cannot be read", () => {
  it("is denied on the machine all the same, and not through the backend's routes", async () => {
    // The backend holds what the machine last listed, so the page does not have to reach the machine to know.
    const { model, sent } = await openRequest({ requests: [slackRequest({ is_kept_on_machine: true })] });

    model.deny();
    await settle();

    expect(writesOf(sent)).toEqual([verdict("DENIED"), told(SLACK_DENIED, "denied")]);
  });
});

describe("a machine that keeps none of its requests", () => {
  it("is asked nothing of its doorway: the grant, then the verdict with its notice, through the backend", async () => {
    const { model, sent } = await openRequest({ requests: [REQUEST] });

    await model.approve();

    expect(writesOf(sent).map((request) => request.path)).toEqual([
      machineRoute(WORKSPACE, "policy/grant"),
      machineRoute(WORKSPACE, "requests/evt-a/resolve"),
    ]);
  });
});
