// A backend for the suites of the request-review popup: it answers what the
// popup reads (the pending requests, one request, the machine it would
// change) and each step of an approval, and records what was sent.
// Deliberately NOT named *.test.ts so vitest does not collect it.

import type { PlatformAdapter } from "../platform/adapter";
import {
  awsCatalogService,
  catalogScope,
  catalogService,
  machineCatalog,
  machineSnapshot,
  permissionRequest,
} from "../platform/machine/fixtures.testing";
import type {
  CredentialsCheckAnswer,
  MachineCatalog,
  MachineSnapshot,
  PermissionRequest,
} from "../platform/machine/operations";
import {
  doorwayStatusResponse,
  forwardedResponse,
  isMachineStatusRequest,
  jsonResponse,
  noDoorwayResponse,
  platformOverFetch,
} from "../testing";

/** What one request to the backend carried. */
export interface SentRequest {
  path: string;
  method: string;
  /** The JSON body, the fields of a form, or null. */
  body: unknown;
  isKeptAlive: boolean;
}

/** What the backend of a suite holds. */
export interface InboxWorld {
  /** The pending requests of every workspace, most recent first. */
  requests: PermissionRequest[];
  /** The dialog's content of each request for a computer's own feature, by request id. */
  details?: Record<string, object>;
  snapshot?: MachineSnapshot;
  catalog?: MachineCatalog;
  /** Who this computer says it is; one with no device id when left out. */
  thisComputer?: Record<string, unknown>;
  /** What the check of a service's accounts answers; every stored account as `VALID` when left out. */
  check?: CredentialsCheckAnswer;
  /** Whether the machine keeps its requests itself: its doorway then names a
   * service's route and the two request operations, and answers them. Every
   * other operation still goes to the backend's route. */
  isKeptOnMachine?: boolean;
  /** Whether the doorway of a machine that keeps its requests also names
   * `requests.grant-limited`, and so grants one for a number of requests. */
  isLimitedGrantServed?: boolean;
}

/** A request for Slack's `slack-api` scope, filed by an agent of workspace "alpha". */
export function slackRequest(overrides: Partial<PermissionRequest> = {}): PermissionRequest {
  return permissionRequest({
    request_id: "evt-a",
    workspace_id: "agent-alpha",
    workspace_name: "alpha",
    workspace_accent: "#123456",
    agent_id: "agent-1",
    kind: "predefined",
    payload: { scope: "slack-api", permissions: ["slack-read-all"] },
    rationale: "read the channel",
    ...overrides,
  });
}

/** Slack as a machine's catalog lists it for these suites: one scope, with
 * the whole-scope read and one narrower permission. */
export function slackService() {
  return catalogService({
    scopes: [
      catalogScope({
        permissions: [
          { name: "slack-read-all", description: null, is_implicit: false },
          { name: "slack-chat-write", description: null, is_implicit: false },
        ],
      }),
    ],
  });
}

/** A catalog with Slack (a browser sign-in) and AWS (typed credentials). */
export function inboxCatalog(): MachineCatalog {
  return machineCatalog([slackService(), awsCatalogService()]);
}

/** A machine that stores Slack's default account. */
export function slackSnapshot(overrides: Partial<MachineSnapshot> = {}): MachineSnapshot {
  return machineSnapshot({
    accounts: [{ service: "slack", account: "", credential_type: "browser" }],
    ...overrides,
  });
}

function fieldsOf(form: FormData): Record<string, string[]> {
  const fields: Record<string, string[]> = {};
  form.forEach((value, key) => {
    (fields[key] ??= []).push(String(value));
  });
  return fields;
}

function bodyOf(init: RequestInit | undefined): unknown {
  if (typeof init?.body === "string") return JSON.parse(init.body) as unknown;
  if (init?.body instanceof FormData) return fieldsOf(init.body);
  return null;
}

const MACHINE_ROUTE = /^\/ui\/api\/workspaces\/([^/]+)\/machine\/(.+)$/;
const DOORWAY_ROUTE = /^\/ui\/api\/passthrough\/machine\/([^/]+)\/doorway\/v1\/(.+)$/;
const CHAT_MESSAGE_ROUTE = /^\/ui\/api\/passthrough\/workspace\/([^/]+)\/chat\/api\/chats\/([^/]+)\/message$/;

/** The operations the doorway of a machine that keeps its requests names in these suites. */
const KEPT_ON_MACHINE_OPERATIONS = ["policy.route", "requests", "requests.resolve"];
const GRANT_LIMITED_OPERATION = "requests.grant-limited";

/** The path of a machine route of workspace `workspaceId`, as these suites assert it. */
export function machineRoute(workspaceId: string, operation: string): string {
  return `/ui/api/workspaces/${workspaceId}/machine/${operation}`;
}

/** The path one of a machine's own operations travels to its doorway by. */
export function doorwayRoute(workspaceId: string, operation: string): string {
  return `/ui/api/passthrough/machine/${workspaceId}/doorway/v1/${operation}`;
}

/** The path a message for the chat `chatId` of a workspace travels to its chat app by. */
export function chatMessageRoute(workspaceId: string, chatId: string): string {
  return `/ui/api/passthrough/workspace/${workspaceId}/chat/api/chats/${chatId}/message`;
}

/** The desktop's adapter over a backend that holds `world`. Every machine
 * runs no doorway, so each operation goes to the backend's route.
 *
 * `answer` is asked first for every request but the reads of a doorway's
 * status: what it returns is the answer, and null falls through to the
 * world's own. */
export function inboxBackend(
  world: InboxWorld,
  answer: (sent: SentRequest) => Response | Promise<Response> | null = () => null,
): { platform: PlatformAdapter; sent: SentRequest[] } {
  const sent: SentRequest[] = [];
  const snapshot = (): MachineSnapshot => world.snapshot ?? slackSnapshot();
  // The backend says where each request is kept, as it knows from what the machine listed.
  const listed = (entry: PermissionRequest): PermissionRequest => ({
    ...entry,
    is_kept_on_machine: entry.is_kept_on_machine || world.isKeptOnMachine === true,
  });
  const ownAnswer = (request: SentRequest): Response => {
    if (request.path === "/ui/api/requests") return jsonResponse({ requests: world.requests.map(listed) });
    if (request.path === "/ui/api/this-computer")
      return jsonResponse(
        world.thisComputer ?? {
          device_id: "",
          hostname: "this-computer",
          home_dir: "/home/me",
          is_command_execution_enabled: false,
          is_folder_sync_supported: true,
        },
      );
    if (DOORWAY_ROUTE.test(request.path)) return forwardedResponse({ snapshot: snapshot() });
    if (CHAT_MESSAGE_ROUTE.test(request.path)) return forwardedResponse({ status: "ok" });
    const operation = MACHINE_ROUTE.exec(request.path)?.[2];
    if (operation === undefined) return jsonResponse({ error: `no route for ${request.path}` }, 404);
    if (operation === "device-grants/route-agreement") return jsonResponse({ snapshot: null, own_permissions: [] });
    if (operation === "snapshot") return jsonResponse(snapshot());
    if (operation === "catalog") return jsonResponse(world.catalog ?? inboxCatalog());
    if (operation === "credentials/check") {
      const service = (request.body as { service: string }).service;
      return jsonResponse(
        world.check ?? {
          accounts: snapshot()
            .accounts.filter((entry) => entry.service === service)
            .map((entry) => ({ account: entry.account, status: "VALID" })),
        },
      );
    }
    if (operation === "credentials/sign-in") return jsonResponse({ snapshot: snapshot(), account: "" });
    if (operation === "services/register") {
      const { domain, scheme } = request.body as { domain: string; scheme: string };
      return jsonResponse({ snapshot: snapshot(), service: `custom_${scheme}_${domain.replaceAll(".", "_")}` });
    }
    const requestRoute = /^requests\/([^/]+)(\/resolve)?$/.exec(operation);
    if (requestRoute !== null) {
      if (requestRoute[2] !== undefined) return jsonResponse({});
      const found = world.requests.find((entry) => entry.request_id === requestRoute[1]);
      if (found === undefined)
        return jsonResponse({ code: "UNKNOWN_REQUEST", error: "No such request.", detail: null }, 404);
      return jsonResponse({ request: listed(found), detail: world.details?.[found.request_id] ?? null });
    }
    if (operation === "credentials/sign-in/cancel") return jsonResponse({});
    return jsonResponse({ snapshot: snapshot() });
  };
  const platform = platformOverFetch(async (path, init) => {
    if (isMachineStatusRequest(path))
      return world.isKeptOnMachine === true
        ? doorwayStatusResponse([
            ...KEPT_ON_MACHINE_OPERATIONS,
            ...(world.isLimitedGrantServed === true ? [GRANT_LIMITED_OPERATION] : []),
          ])
        : noDoorwayResponse();
    const request: SentRequest = {
      path,
      method: init?.method ?? "GET",
      body: bodyOf(init),
      isKeptAlive: init?.keepalive === true,
    };
    sent.push(request);
    return (await answer(request)) ?? ownAnswer(request);
  });
  return { platform, sent };
}

/** The requests of `sent` that changed something: everything but the reads. */
export function writesOf(sent: readonly SentRequest[]): SentRequest[] {
  return sent.filter((request) => request.method !== "GET" && !request.path.endsWith("/credentials/check"));
}
