import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { verdictAlreadyGiven } from "../../models/requestApproval";
import { machineSoftwareLinesFor } from "../../models/updateSurfaces";
import { machineUpdateRowOf } from "../workspace/machineUpdateRow";
import { constantOfDoorwaySource, listOfDoorwaySource, wordsOfDoorwayType } from "./doorwaySource.testing";
import {
  catalogService,
  machineCatalog,
  machineSnapshot,
  machineUpdate,
  machineUpdateRun,
  permissionRequest,
} from "./fixtures.testing";
import {
  BROWSER_STATE_TAKE_BACK_LIMIT_BYTES,
  OPERATION_ERROR_CODES,
  OPERATION_NAMES,
} from "./operations";
import {
  isBrowserStateExportAnswer,
  isBrowserStateImportAnswer,
  isCredentialsCheckAnswer,
  isCredentialsSignInAnswer,
  isDeviceGrantsAnswer,
  isDeviceGrantsWriteAnswer,
  isMachineCatalog,
  isMachineRequestResolveAnswer,
  isMachineRequestsAnswer,
  isMachineSnapshot,
  isMachineUpdate,
  isMaybeSnapshotAnswer,
  isOperationError,
  isRequestGetAnswer,
  isRequestsListAnswer,
  isServicesRegisterAnswer,
  isSnapshotAnswer,
} from "./shapes";
import type { Shape } from "./shapes";

/** The cases a doorway, the backend and this front end are held to. */
const VECTORS_DIR = fileURLToPath(
  new URL("../../../../../../libs/doorway/tests/vectors/operations", import.meta.url),
);

/** What stands for a value a case holds no implementation to. */
const ANY_VALUE = "<any>";

/** The shape the machine client reads the answer of each operation in, by the
 * operation's path. */
const ANSWER_SHAPES: Readonly<Record<string, Shape<unknown>>> = {
  snapshot: isMachineSnapshot,
  catalog: isMachineCatalog,
  "credentials/add": isSnapshotAnswer,
  "credentials/clear": isSnapshotAnswer,
  "credentials/check": isCredentialsCheckAnswer,
  "services/register": isServicesRegisterAnswer,
  "services/remove": isSnapshotAnswer,
  "policy/grant": isSnapshotAnswer,
  "policy/toggle": isSnapshotAnswer,
  "policy/revoke": isSnapshotAnswer,
  "policy/route": isMaybeSnapshotAnswer,
  requests: isMachineRequestsAnswer,
  "requests/resolve": isMachineRequestResolveAnswer,
  "requests/grant-limited": isMachineRequestResolveAnswer,
  "browser-state/export": isBrowserStateExportAnswer,
  "browser-state/import": isBrowserStateImportAnswer,
  update: isMachineUpdate,
};

/** The operations of a doorway that no method of the machine client sends. */
const NOT_THE_FRONT_ENDS = new Set(["devices", "devices/announce"]);

interface VectorCase {
  name: string;
  operation: string;
  status: number;
  answer: unknown;
}

const VECTOR_FILES = [
  "browser_state.json",
  "catalog.json",
  "credentials.json",
  "devices.json",
  "policy.json",
  "requests.json",
  "services.json",
  "snapshot.json",
  "update.json",
];

function vectorFiles(): string[] {
  return readdirSync(VECTORS_DIR)
    .filter((name) => name.endsWith(".json"))
    .sort();
}

function casesOf(file: string): VectorCase[] {
  return (JSON.parse(readFileSync(join(VECTORS_DIR, file), "utf8")) as { cases: VectorCase[] }).cases;
}

function vectorCases(): { file: string; vector: VectorCase }[] {
  return vectorFiles().flatMap((file) => casesOf(file).map((vector) => ({ file, vector })));
}

/** Whether the front end reads a refusal: by a code it knows, and with what
 * the refusal carries beside its sentence where a code carries more. */
function isRefusalRead(answer: unknown): boolean {
  if (!isOperationError(answer, ANY_VALUE)) return false;
  if (!(OPERATION_ERROR_CODES as readonly string[]).includes(answer.code)) return false;
  const carried: { readonly [member: string]: unknown } = { ...answer };
  if (answer.code === "REQUEST_RESOLVED") return verdictAlreadyGiven({ ok: false, status: 409, body: carried }) !== null;
  // The registration the machine has is the one its catalog answers for the service.
  if (answer.code === "SERVICE_EXISTS")
    return (
      typeof carried.service === "string" &&
      typeof carried.registration === "object" &&
      carried.registration !== null &&
      isMachineCatalog(
        { version: "v", services: [{ ...catalogService(), registration: carried.registration }] },
        ANY_VALUE,
      )
    );
  return true;
}

describe("the codes of a refusal", () => {
  it("are the doorway's, and the ones only the backend refuses with", () => {
    const doorwayCodes = wordsOfDoorwayType("operations/types.ts", "OperationErrorCode");
    const backendOnlyCodes = [
      "SIGN_IN_CANCELLED",
      "SIGN_IN_FAILED",
      "SIGN_IN_ACCOUNT_UNKNOWN",
      "OPERATION_OWNED_BY_MACHINE",
      "PERMISSION_SERVICE_NOT_RUNNING",
    ];

    expect(doorwayCodes).toContain("BAD_REQUEST");
    expect(OPERATION_ERROR_CODES).toEqual([...doorwayCodes, ...backendOnlyCodes]);
  });
});

describe("the operations this build sends", () => {
  it("are operations a doorway names", () => {
    const doorwayNames = listOfDoorwaySource("operations/types.ts", "OPERATION_NAMES");

    expect(OPERATION_NAMES.filter((name) => !doorwayNames.includes(name))).toEqual([]);
    expect(OPERATION_NAMES).toContain("browser-state.export");
    expect(OPERATION_NAMES).toContain("browser-state.import");
  });
});

describe("the browser state a machine takes back", () => {
  it("is held to the size the doorway takes", () => {
    expect(String(BROWSER_STATE_TAKE_BACK_LIMIT_BYTES)).toBe(
      constantOfDoorwaySource("operations/types.ts", "BROWSER_STATE_TAKE_BACK_LIMIT_BYTES"),
    );
  });
});

describe("how a machine's update ended, against the doorway's words for it", () => {
  it("reads one of the doorway's outcomes as an update that applied, and every other as one that did not", () => {
    const outcomes = wordsOfDoorwayType("operations/types.ts", "UpdateRunOutcome");
    const applied = outcomes.filter((outcome) => {
      const machine = machineUpdateRowOf(machineUpdate({ last_run: machineUpdateRun({ outcome }) }));
      return machineSoftwareLinesFor(machine)?.unappliedLine === null;
    });

    expect(outcomes.length).toBeGreaterThan(1);
    expect(applied).toEqual(["UPDATED"]);
  });

  it("reads one of the doorway's reasons for a failed update as nothing that did not apply, and every other as one that did not", () => {
    const reasons = wordsOfDoorwayType("operations/types.ts", "UpdateRunReason");
    const notUnapplied = reasons.filter((reason) => {
      const machine = machineUpdateRowOf(machineUpdate({ last_run: machineUpdateRun({ outcome: "FAILED", reason }) }));
      return machineSoftwareLinesFor(machine)?.unappliedLine === null;
    });

    expect(reasons.length).toBeGreaterThan(1);
    expect(notUnapplied).toEqual(["NOT_NEWER"]);
  });

  it("reads one of the doorway's activities with no outcome as an update that did not apply, and every other as one under way or none", () => {
    const activities = wordsOfDoorwayType("operations/types.ts", "UpdateActivity");
    const unapplied = activities.filter((activity) => {
      const machine = machineUpdateRowOf(
        machineUpdate({ activity, last_run: machineUpdateRun({ finished_at: null, outcome: null }) }),
      );
      return machineSoftwareLinesFor(machine)?.unappliedLine !== null;
    });

    expect(activities.length).toBeGreaterThan(1);
    expect(unapplied).toEqual(["STALLED"]);
  });
});

describe("the answers the operation cases hold every implementation to", () => {
  it("are in the files the cases are kept in, each of which holds a case", () => {
    expect(vectorFiles()).toEqual(VECTOR_FILES);
    for (const file of VECTOR_FILES) expect(casesOf(file).length, file).toBeGreaterThan(0);
  });

  it("are each read by the machine client's types", () => {
    const unread: string[] = [];
    for (const { file, vector } of vectorCases()) {
      if (NOT_THE_FRONT_ENDS.has(vector.operation)) continue;
      const isRead =
        vector.status >= 400
          ? isRefusalRead(vector.answer)
          : ANSWER_SHAPES[vector.operation]?.(vector.answer, ANY_VALUE) === true;
      if (!isRead) unread.push(`${file}: ${vector.operation}: ${vector.name}`);
    }
    expect(unread).toEqual([]);
  });

  it("hold an answer of every operation the machine client reads one of", () => {
    const answered = new Set(
      vectorCases()
        .filter(({ vector }) => vector.status < 400)
        .map(({ vector }) => vector.operation),
    );
    expect(Object.keys(ANSWER_SHAPES).filter((operation) => !answered.has(operation))).toEqual([]);
  });
});

describe("the shape of a snapshot", () => {
  it("reads a snapshot, and one that says more than this build reads", () => {
    expect(isMachineSnapshot(machineSnapshot())).toBe(true);
    expect(isMachineSnapshot({ ...machineSnapshot(), grants_before_split: [] })).toBe(true);
  });

  it("reads the grants that hold for a number of requests, and refuses one that names no number", () => {
    const limited = { scope: "slack-api", account: "", permissions: ["slack-chat-write"], remaining_uses: 1 };

    expect(isMachineSnapshot(machineSnapshot({ limited_grants: [limited] }))).toBe(true);
    expect(isMachineSnapshot({ ...machineSnapshot(), limited_grants: [{ ...limited, remaining_uses: "1" }] })).toBe(
      false,
    );
  });

  it("refuses one that lacks a member or holds one of another type", () => {
    const { routes, ...withoutRoutes } = machineSnapshot();
    void routes;
    expect(isMachineSnapshot(withoutRoutes)).toBe(false);
    expect(isMachineSnapshot({ ...machineSnapshot(), is_store_shared: "no" })).toBe(false);
    expect(
      isMachineSnapshot({ ...machineSnapshot(), grants: [{ scope: "slack-api", account: "", permissions: [1] }] }),
    ).toBe(false);
    expect(isMachineSnapshot(null)).toBe(false);
    expect(isMachineSnapshot([])).toBe(false);
  });

  it("takes a placeholder for any value only when one is named", () => {
    const withPlaceholder = { ...machineSnapshot(), catalog_version: ANY_VALUE, accounts: ANY_VALUE };
    expect(isMachineSnapshot(withPlaceholder, ANY_VALUE)).toBe(true);
    expect(isMachineSnapshot(withPlaceholder)).toBe(false);
  });
});

describe("the shape of a catalog", () => {
  const LOGIN = { url: "https://example.com/login", flow: "mcp", flow_params: { mcpEndpoint: "https://example.com/mcp" } };
  const registered = catalogService({
    name: "custom_https_example_com",
    kind: "REGISTERED",
    registration: { origin: "https://example.com", login: LOGIN, credential_header: null },
  });

  it("reads a catalog with a registered service", () => {
    expect(isMachineCatalog(machineCatalog([catalogService(), registered]))).toBe(true);
  });

  it("refuses a registered service whose sign-in names no parameters of its flow", () => {
    const { flow_params: flowParams, ...withoutFlowParams } = LOGIN;
    void flowParams;
    const service = { ...registered, registration: { ...registered.registration, login: withoutFlowParams } };
    expect(isMachineCatalog({ version: "v", services: [service] })).toBe(false);
  });

  it("refuses a service with no way to sign in", () => {
    const { sign_in: signIn, ...withoutSignIn } = catalogService();
    void signIn;
    expect(isMachineCatalog({ version: "v", services: [withoutSignIn] })).toBe(false);
  });
});

describe("the shapes of the answers", () => {
  it("reads a write's answer with its snapshot, and one with none only where that is allowed", () => {
    expect(isSnapshotAnswer({ snapshot: machineSnapshot() })).toBe(true);
    expect(isSnapshotAnswer({ snapshot: null })).toBe(false);
    expect(isMaybeSnapshotAnswer({ snapshot: null })).toBe(true);
    expect(isMaybeSnapshotAnswer({})).toBe(false);
  });

  it("reads the other answers", () => {
    expect(isCredentialsCheckAnswer({ accounts: [{ account: "", status: "VALID" }] })).toBe(true);
    expect(isCredentialsSignInAnswer({ snapshot: null, account: "me" })).toBe(true);
    expect(isCredentialsSignInAnswer({ snapshot: machineSnapshot() })).toBe(false);
    expect(isServicesRegisterAnswer({ snapshot: machineSnapshot(), service: "custom_https_example_com" })).toBe(true);
    expect(isRequestsListAnswer({ requests: [permissionRequest()] })).toBe(true);
    expect(isRequestGetAnswer({ request: permissionRequest(), detail: { kind: "accounts" } })).toBe(true);
    expect(isRequestGetAnswer({ request: { ...permissionRequest(), payload: "none" }, detail: null })).toBe(false);
  });

  it("reads a pending request with the computers it was addressed to, or with none named", () => {
    const addressed = { ...permissionRequest(), kind: "file-sharing", devices: ["host-here"] };
    expect(isRequestsListAnswer({ requests: [addressed, { ...addressed, devices: "*" }] })).toBe(true);
    expect(isRequestGetAnswer({ request: { ...addressed, devices: null }, detail: null })).toBe(true);
    expect(isRequestGetAnswer({ request: { ...addressed, devices: "host-here" }, detail: null })).toBe(false);
    expect(isRequestGetAnswer({ request: { ...addressed, devices: [1] }, detail: null })).toBe(false);
  });

  it("reads the grants a computer keeps, and what a write of them answers", () => {
    const own = [{ name: "remote-execution-host-here", is_granted: true, is_defined: false }];
    expect(isDeviceGrantsAnswer({ own_permissions: own })).toBe(true);
    expect(isDeviceGrantsAnswer({ own_permissions: null })).toBe(true);
    expect(isDeviceGrantsAnswer({})).toBe(false);
    expect(isDeviceGrantsAnswer({ own_permissions: [{ name: "remote-execution-host-here" }] })).toBe(false);
    expect(isDeviceGrantsWriteAnswer({ snapshot: null, own_permissions: own })).toBe(true);
    expect(isDeviceGrantsWriteAnswer({ snapshot: machineSnapshot(), own_permissions: null })).toBe(true);
    expect(isDeviceGrantsWriteAnswer({ snapshot: null })).toBe(false);
    expect(isDeviceGrantsWriteAnswer({ own_permissions: own })).toBe(false);
  });

  it("reads the requests a machine keeps, and what a verdict answers", () => {
    const pending = {
      request_id: "req-1",
      agent_id: "agent-1",
      kind: "remote-execution",
      payload: {},
      rationale: "",
      created_at: "2026-11-28T00:54:44.270Z",
      devices: "*",
    };
    const verdict = { request_id: "req-0", agent_id: "agent-1", kind: "predefined", verdict: "DENIED", resolved_at: "x" };
    expect(isMachineRequestsAnswer({ pending: [pending, { ...pending, devices: null }], resolved: [verdict] })).toBe(true);
    expect(isMachineRequestsAnswer({ pending: [{ ...pending, devices: undefined }], resolved: [] })).toBe(false);
    expect(isMachineRequestsAnswer({ pending: [] })).toBe(false);
    expect(isMachineRequestResolveAnswer({ snapshot: machineSnapshot(), verdict: "GRANTED" })).toBe(true);
    expect(isMachineRequestResolveAnswer({ verdict: "GRANTED" })).toBe(false);
  });

  it("reads what a machine holds of its update, with a run or with none", () => {
    expect(isMachineUpdate(machineUpdate())).toBe(true);
    expect(isMachineUpdate(machineUpdate({ last_run: machineUpdateRun() }))).toBe(true);
    // A run under way has no end, no outcome and no reason yet.
    expect(
      isMachineUpdate(machineUpdate({ last_run: machineUpdateRun({ finished_at: null, outcome: null, reason: null }) })),
    ).toBe(true);
  });

  it("reads a word of an update that this build does not know, since it acts on none", () => {
    const newer = machineUpdate({
      activity: "REBOOTING",
      last_run: machineUpdateRun({ outcome: "PARTLY_UPDATED", reason: "DISK_FULL" }),
    });
    expect(isMachineUpdate(newer)).toBe(true);
    expect(isMachineUpdate({ ...newer, something_new: 7 })).toBe(true);
  });

  it("refuses an update that lacks a member or holds one of another type", () => {
    const { activity, ...withoutActivity } = machineUpdate();
    void activity;
    expect(isMachineUpdate(withoutActivity)).toBe(false);
    expect(isMachineUpdate({ ...machineUpdate(), installed_version: 3 })).toBe(false);
    expect(isMachineUpdate({ ...machineUpdate(), last_run: { ...machineUpdateRun(), log_tail: null } })).toBe(false);
  });

  it("reads a refusal by its code, its sentence and its detail", () => {
    expect(isOperationError({ code: "ACCOUNT_NOT_STORED", error: "No credential is stored.", detail: null })).toBe(true);
    expect(isOperationError({ error: "No credential is stored." })).toBe(false);
  });
});
