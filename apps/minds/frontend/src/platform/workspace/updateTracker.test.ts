import { describe, expect, it, vi } from "vitest";
import type * as Backend from "../../generated/ui";
import { jsonResponse, settle } from "../../testing";
import type {
  UiWorkspaceUpdateFacts,
  UiWorkspaceUpdateFactsMessage,
} from "../feed/messages";
import type { DoorwayStatus } from "../machine/doorway";
import { machineUpdate, machineUpdateRun } from "../machine/fixtures.testing";
import type { MachineUpdate } from "../machine/operations";
import type { ClientResult, JsonObject } from "../result";
import { BACKUP_LEASE_WAIT_MAX_MS } from "./backups";
import type { BackupState, BackupStorageSupply } from "./backups";
import { awaitingStorageState, backupState } from "./backups.testing";
import type { HeldSettingsPartOutcome } from "./heldSettings";
import {
  CARRIER_REFUSED_LOGIN,
  NEWER_WORKSPACE_SENTENCE,
  createWorkspaceRoutes,
} from "./routes";
import type { CarrierAnswerReader } from "./routes";
import {
  updateRunDocument,
  updateScheduleDocument,
  updateStateDocument,
} from "./updateState.testing";
import {
  CLOSE_READ_INTERVAL_MS,
  REFRESH_FLOOR_MS,
  SETTLING_SWEEP_DELAY_MS,
  STORAGE_SUPPLY_RETRY_AFTER_MS,
  UPDATE_POLL_INTERVAL_MS,
  UPDATE_SWEEP_INTERVAL_MS,
  WorkspaceUpdateTracker,
} from "./updateTracker";
import type { MachineUpdateSource, UpdateTrackerDeps } from "./updateTracker";

const AGENT = "agent-" + "d".repeat(8);
const OTHER = "agent-" + "e".repeat(8);
const STATUS = "/api/workspace/status";
const UPDATE = "/api/workspace/update";
const START = "/api/workspace/update/start";
const SCHEDULE = "/api/workspace/update/schedule";
const SKIP = "/api/workspace/update/skip";
const DISMISSALS = "/api/workspace/update/dismissals";
const BACKUPS = "/api/workspace/backups";

const EVERY_OPERATION = [
  "update.read",
  "update.start",
  "update.settings.write",
  "update.schedule.write",
  "update.schedule.cancel",
  "update.skip",
  "update.dismiss",
];

const EVERY_ACTION = [
  "START",
  "SCHEDULE",
  "CANCEL_SCHEDULE",
  "SKIP",
  "DISMISS_OUTCOME",
  "DISMISS_NOTE",
];

const SETTINGS = updateStateDocument().settings as JsonObject;

let lastAsOf = 1_800_000_000;

/** What a workspace that is behind its channel's version answers about its
 * updates, worked out later than every answer built before it unless
 * `overrides` says when. */
function updateState(overrides: JsonObject = {}): JsonObject {
  lastAsOf += 1;
  return updateStateDocument({ as_of: lastAsOf, ...overrides });
}

// With digits past the microsecond, as a run stamps its start.
const RUN_STARTED_AT = 1_764_451_277.7648332;

/** The run of the chat `update`, begun by a press of "Update now". */
function run(overrides: JsonObject = {}): JsonObject {
  return updateRunDocument({
    started_at: RUN_STARTED_AT,
    chat_agent_name: "update",
    chat_id: "chat-1",
    started_by: "IMMEDIATE",
    target_ref: "minds-v0.4.1",
    ...overrides,
  });
}

/** What a workspace says of its updates while that run is under way. */
const RUNNING = { activity: "RUNNING", run: run(), allowed_actions: [] };
/** Once the run's update landed. */
const LANDED = {
  installed_version: "minds-v0.4.1",
  run: run({ verdict: "UPDATED", updated_to: "minds-v0.4.1" }),
  allowed_actions: ["DISMISS_OUTCOME", "DISMISS_NOTE"],
};
/** Once the run got stuck. */
const STUCK = {
  run: run({ verdict: "STUCK", verdict_detail: "the merge failed" }),
  allowed_actions: ["START", "SCHEDULE", "SKIP", "DISMISS_OUTCOME"],
};
/** Once the run ended waiting on the user's decision. */
const DECIDING = {
  run: run({ chat_agent_name: "update-deciding", verdict: "NEEDS_DECISION" }),
  allowed_actions: ["SKIP", "DISMISS_OUTCOME"],
};
/** Right after it accepted a start, with the run's chat still to be created. */
const ACCEPTED = {
  activity: "STARTING",
  run: updateRunDocument({ started_by: "IMMEDIATE" }),
  allowed_actions: [],
};

/** What a workspace says of its updates with a schedule armed. */
function armed(schedule: JsonObject = {}): JsonObject {
  return {
    schedule: updateScheduleDocument(schedule),
    allowed_actions: ["START", "SCHEDULE", "CANCEL_SCHEDULE", "SKIP"],
  };
}

interface Sent {
  workspaceId: string;
  method: string;
  path: string;
  body: unknown;
}

/** What one workspace's shell answers a request with, and when. */
type Answer = (workspaceId: string) => Response | Promise<Response>;

/** The answer of the start route and of the schedule route: how the request
 * went, and the workspace's updates as it left them. */
function outcomeAnswer(
  outcome: string,
  state: JsonObject,
  detail = "",
): Response {
  return jsonResponse(
    { outcome, detail, attempt_id: "try-1", state },
    outcome === "STARTING" ? 202 : 200,
  );
}

/** The start route's answer to a start it took. */
const STARTING: Answer = () => outcomeAnswer("STARTING", updateState(ACCEPTED));
/** The schedule route's answer to an arm it took. */
const ARMED: Answer = () => outcomeAnswer("ARMED", updateState(armed()));

const NEVER_REACHED: Answer = () => {
  throw new Error("connection refused");
};

interface HarnessOptions {
  status?: Answer;
  isStarted?: boolean;
  startWorkspace?: UpdateTrackerDeps["startWorkspace"];
  /** How each supply of a workspace's backup storage ends, in turn and then
   * the last; with none, the tracker is given no way to supply any. */
  supplies?: (BackupStorageSupply | Promise<BackupStorageSupply>)[];
  /** Which answers are whatever carried the request's own; none, when not given. */
  carriersOwnAnswer?: CarrierAnswerReader;
  /** The machine client; with none, the tracker reads no machine. */
  machine?: MachineUpdateSource;
}

/** The status of a workspace on `templateRef` that serves every update route. */
function statusNaming(templateRef: string): Response {
  return jsonResponse({
    schema: 1,
    template_ref: templateRef,
    operations: EVERY_OPERATION,
  });
}

/** A tracker over workspaces whose shells answer what `answers` holds for
 * each `METHOD path`, with every request recorded and a clock and a
 * scheduler the test drives. */
function harness(
  answers: Record<string, Answer | Answer[]>,
  options: HarnessOptions = {},
) {
  const sent: Sent[] = [];
  const served = new Map<string, number>();
  const clock = { now: 1_800_000_000_000, isVisible: true };
  const scheduled: { tick: () => void; milliseconds: number }[] = [];
  const written: string[] = [];
  const started: string[] = [];
  const supplied: string[] = [];
  const underWay: { workspaceId: string; chatAgentName: string }[] = [];
  const supplies = [...(options.supplies ?? [])];
  const status = options.status ?? (() => statusNaming("minds-v0.3.12"));
  const routes = createWorkspaceRoutes(
    (workspaceId) => async (path, init) => {
      const method = init?.method ?? "GET";
      const route = path.split("?")[0];
      sent.push({
        workspaceId,
        method,
        path,
        body: typeof init?.body === "string" ? JSON.parse(init.body) : null,
      });
      if (route === STATUS) return status(workspaceId);
      const key = `${method} ${route}`;
      const held = answers[key];
      if (held === undefined) throw new Error(`no answer for ${key}`);
      if (!Array.isArray(held)) return held(workspaceId);
      const count = served.get(key) ?? 0;
      served.set(key, count + 1);
      return held[Math.min(count, held.length - 1)](workspaceId);
    },
    options.carriersOwnAnswer ?? (() => null),
    "UPDATE_APP",
    () => clock.now,
  );
  const tracker = new WorkspaceUpdateTracker({
    routes,
    heldSettings: {
      write: async (workspaceId) => {
        written.push(workspaceId);
        return {
          reach: "ASKED",
          profile: { outcome: "WRITTEN", detail: "" },
          timezone: { outcome: "WRITTEN", detail: "" },
          updateSettings: { outcome: "WRITTEN", detail: "" },
          failureDetail: "",
        };
      },
    },
    startWorkspace: async (workspaceId) => {
      started.push(workspaceId);
      if (options.startWorkspace !== undefined)
        return options.startWorkspace(workspaceId);
      return options.isStarted === false
        ? { isStarted: false, failureDetail: "the host would not boot" }
        : { isStarted: true, failureDetail: "" };
    },
    now: () => new Date(clock.now),
    schedule: (tick, milliseconds) => {
      const forget = () => {
        const index = scheduled.indexOf(entry);
        if (index >= 0) scheduled.splice(index, 1);
      };
      const entry = {
        tick: () => {
          forget();
          tick();
        },
        milliseconds,
      };
      scheduled.push(entry);
      return forget;
    },
    isVisible: () => clock.isVisible,
    supplyStorage:
      options.supplies === undefined
        ? undefined
        : async (workspaceId) => {
            supplied.push(workspaceId);
            return supplies.length > 1 ? supplies.shift()! : supplies[0];
          },
    onRunUnderWay: (workspaceId, runUnderWay) => {
      underWay.push({
        workspaceId,
        chatAgentName: runUnderWay.chat_agent_name,
      });
    },
    machine: options.machine,
  });
  const requests = () =>
    sent
      .filter((request) => !request.path.startsWith(STATUS))
      .map((request) => `${request.method} ${request.path}`);
  const statusesAsked = () =>
    sent
      .filter((request) => request.path === STATUS)
      .map((request) => request.workspaceId);
  const bodiesSent = (route: string) =>
    sent.filter((request) => request.path === route).map(({ body }) => body);
  return {
    tracker,
    routes,
    sent,
    requests,
    statusesAsked,
    bodiesSent,
    clock,
    scheduled,
    written,
    started,
    supplied,
    underWay,
  };
}

function facts(
  byWorkspace: Record<string, Partial<UiWorkspaceUpdateFacts>>,
): UiWorkspaceUpdateFactsMessage {
  return {
    facts: Object.fromEntries(
      Object.entries(byWorkspace).map(([workspaceId, known]) => [
        workspaceId,
        { row_state: null, ...known },
      ]),
    ),
    update_window: "1:00 AM-3:00 AM",
    update_window_start_hour: 1,
    update_window_end_hour: 3,
    is_auto_update_enabled: false,
  };
}

/** What the backend's sweep hands over of a workspace on an older template
 * that says `state` of its updates and is behind. */
function handedOver(
  state: JsonObject,
  overrides: Partial<Backend.UiUpdateRowState> = {},
): Backend.UiUpdateRowState {
  return {
    state: state as unknown as Backend.WorkspaceUpdateState,
    availability: "OUT_OF_DATE",
    unknown_reason: null,
    supported_version: "minds-v0.4.1",
    is_current: true,
    dispatch_failure: null,
    ...overrides,
  };
}

describe("a workspace whose machine keeps its gateway", () => {
  it("needs recreation by the platform's own word, however current its template reads", async () => {
    const { tracker } = await readOnce(
      {
        [`GET ${UPDATE}`]: () =>
          jsonResponse(updateState({ installed_version: "minds-v0.4.1" })),
      },
      { is_machine_recreation_required: true },
    );

    expect(tracker.current().updates[AGENT]).toMatchObject({
      availability: "NEEDS_RECREATION",
      unknown_reason: null,
      current_version: "minds-v0.4.1",
    });

    // The record is dropped once a pass finds the machine running the doorway.
    tracker.setFacts(facts({ [AGENT]: { is_machine_recreation_required: false } }));
    expect(tracker.current().updates[AGENT].availability).toBe("UP_TO_DATE");
  });
});

/** The tracker with `AGENT` tracked and its update state read once. */
async function readOnce(
  answers: Record<string, Answer | Answer[]>,
  known: Partial<UiWorkspaceUpdateFacts> = {},
  options: HarnessOptions = {},
) {
  const built = harness(answers, options);
  built.tracker.setFacts(facts({ [AGENT]: known }));
  await built.tracker.sweep(AGENT);
  return built;
}

/** The tracker with each of `workspaceIds` tracked and its update state read once. */
async function readEach(
  workspaceIds: readonly string[],
  answers: Record<string, Answer | Answer[]>,
  options: HarnessOptions = {},
) {
  const built = harness(answers, options);
  built.tracker.setFacts(
    facts(Object.fromEntries(workspaceIds.map((id) => [id, {}]))),
  );
  for (const workspaceId of workspaceIds)
    await built.tracker.sweep(workspaceId);
  return built;
}

/** A promise the test resolves when it chooses. */
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolveDeferred: (value: T) => void = () => undefined;
  const promise = new Promise<T>((resolve) => {
    resolveDeferred = resolve;
  });
  return { promise, resolve: (value) => resolveDeferred(value) };
}

/** How often `tracker` told a listener of a change, from now on. */
function countingChanges(tracker: WorkspaceUpdateTracker): () => number {
  let changes = 0;
  tracker.subscribe(() => {
    changes += 1;
  });
  return () => changes;
}

describe("a row read through the workspace's routes", () => {
  it("is composed from the workspace's account of its updates", async () => {
    const { tracker, requests } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
    });
    const row = tracker.current().updates[AGENT];
    expect(row).toMatchObject({
      availability: "OUT_OF_DATE",
      unknown_reason: null,
      current_version: "minds-v0.3.12",
      supported_version: "minds-v0.4.1",
      is_workspace_readable: true,
      activity: "IDLE",
      is_auto_update_enabled: true,
      update_window: "2:00 AM-5:00 AM",
      auto_update_override: null,
      release_channel: "stable",
    });
    expect(requests()).toEqual([`GET ${UPDATE}`]);
  });

  it("names the release channel the workspace's own settings name, whatever this client is on", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () =>
        jsonResponse(
          updateState({ settings: { ...SETTINGS, channel: "alpha" } }),
        ),
    });
    expect(tracker.current().updates[AGENT].release_channel).toBe("alpha");
  });

  it("says nothing of a workspace before its first read", () => {
    const { tracker } = harness({});
    tracker.setFacts(facts({ [AGENT]: {} }));
    expect(tracker.current().updates).toEqual({});
  });

  it("says of the run, the schedule and the rest what the workspace says of them", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () =>
        jsonResponse(
          updateState({
            ...RUNNING,
            schedule: updateScheduleDocument({
              override_ref: "minds-v0.5.0",
              is_auto_armed: true,
              window_opens_at: 1_800_003_600,
              window_closes_at: 1_800_014_400,
            }),
            needs_sign_in: true,
            is_update_skipped: true,
            will_self_arm: true,
          }),
        ),
    });
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "RUNNING",
      run_started_at: new Date(RUN_STARTED_AT * 1000).toISOString(),
      chat_agent_name: "update",
      chat_agent_id: "chat-1",
      started_by: "IMMEDIATE",
      is_scheduled: true,
      override_ref: "minds-v0.5.0",
      is_schedule_auto_armed: true,
      schedule_window_opens_at: 1_800_003_600,
      schedule_window_closes_at: 1_800_014_400,
      needs_sign_in: true,
      is_update_skipped: true,
      will_self_arm: true,
    });
  });

  it("takes the version the workspace's account names over the one its status names", async () => {
    const { tracker } = await readOnce(
      {
        [`GET ${UPDATE}`]: () =>
          jsonResponse(updateState({ installed_version: "minds-v0.4.0" })),
      },
      {},
      { status: () => statusNaming("minds-v0.3.12") },
    );
    expect(tracker.current().updates[AGENT]).toMatchObject({
      availability: "PATCH_AVAILABLE",
      current_version: "minds-v0.4.0",
    });
  });

  it("takes the version its status names for a workspace whose account names none", async () => {
    const { tracker } = await readOnce(
      {
        [`GET ${UPDATE}`]: () =>
          jsonResponse(updateState({ installed_version: "" })),
      },
      {},
      { status: () => statusNaming("minds-v0.4.1") },
    );
    expect(tracker.current().updates[AGENT]).toMatchObject({
      availability: "UP_TO_DATE",
      current_version: "minds-v0.4.1",
    });
  });

  it("offers a workspace on the alpha channel a release that is a patch ahead", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () =>
        jsonResponse(
          updateState({
            installed_version: "minds-v0.4.0",
            settings: { ...SETTINGS, channel: "alpha" },
          }),
        ),
    });
    expect(tracker.current().updates[AGENT].availability).toBe("OUT_OF_DATE");
  });

  it("takes the workspace's own auto-update answer over the account's", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () =>
        jsonResponse(
          updateState({
            settings: { ...SETTINGS, is_auto_update_enabled_here: false },
          }),
        ),
    });
    const row = tracker.current().updates[AGENT];
    expect(row.is_auto_update_enabled).toBe(false);
    expect(row.auto_update_override).toMatchObject({ mode: "manual" });
  });

  it("gives a workspace that holds no update settings its settings, and reads it again a minute and a half on, once", async () => {
    const { tracker, written, requests, clock } = await readOnce({
      [`GET ${UPDATE}`]: () =>
        jsonResponse(updateState({ settings: null, channel_version: null })),
    });
    expect(written).toEqual([AGENT]);

    clock.now += SETTLING_SWEEP_DELAY_MS - 1;
    tracker.tick();
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`]);

    clock.now += 1;
    tracker.tick();
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);

    // A workspace whose channel publishes no version stays without one.
    clock.now += SETTLING_SWEEP_DELAY_MS;
    tracker.tick();
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);
  });

  it("gives a workspace its settings again when the account's settings moved", () => {
    const { tracker, written } = harness({});
    tracker.setFacts(facts({ [AGENT]: { held_settings_fingerprint: "one" } }));
    tracker.setFacts(facts({ [AGENT]: { held_settings_fingerprint: "one" } }));
    expect(written).toEqual([]);
    tracker.setFacts(facts({ [AGENT]: { held_settings_fingerprint: "two" } }));
    expect(written).toEqual([AGENT]);
  });

  it("reads a workspace again once the account's settings were written into it", async () => {
    const { tracker, requests, written } = await readOnce(
      {
        [`GET ${UPDATE}`]: [
          () => jsonResponse(updateState()),
          () =>
            jsonResponse(
              updateState({
                settings: { ...SETTINGS, is_auto_update_enabled: false },
              }),
            ),
        ],
      },
      { held_settings_fingerprint: "one" },
    );
    expect(tracker.current().updates[AGENT].is_auto_update_enabled).toBe(true);

    tracker.setFacts(facts({ [AGENT]: { held_settings_fingerprint: "two" } }));
    await settle();

    expect(written).toEqual([AGENT]);
    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);
    expect(tracker.current().updates[AGENT].is_auto_update_enabled).toBe(false);
  });

  it("reads a workspace again once a page's write changed its update settings, and not after one that changed nothing", async () => {
    const { tracker, requests } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState()),
        () =>
          jsonResponse(
            updateState({
              settings: { ...SETTINGS, is_auto_update_enabled: false },
            }),
          ),
      ],
    });
    const outcomes: HeldSettingsPartOutcome[] = ["UNCHANGED", "WRITTEN"];
    const forPages = tracker.readingAfterWrites({
      write: async () => ({
        reach: "ASKED",
        profile: { outcome: "UNCHANGED", detail: "" },
        timezone: { outcome: "UNCHANGED", detail: "" },
        updateSettings: { outcome: outcomes.shift() ?? "WRITTEN", detail: "" },
        failureDetail: "",
      }),
      setOwnUpdateSettings: () => {
        throw new Error("not asked for here");
      },
      setChannel: () => {
        throw new Error("not asked for here");
      },
    });

    await forPages.write(AGENT);
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`]);

    await forPages.write(AGENT);
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);
    expect(tracker.current().updates[AGENT].is_auto_update_enabled).toBe(false);
  });

  it("gives a workspace whose row the backend hands over its settings too when the account's settings moved", () => {
    // Such a workspace may serve the route of its profile, which the write decides part by part.
    const { tracker, written } = harness({});
    const rowState = handedOver(updateState());
    tracker.setFacts(
      facts({
        [AGENT]: { row_state: rowState, held_settings_fingerprint: "one" },
      }),
    );
    expect(written).toEqual([]);
    tracker.setFacts(
      facts({
        [AGENT]: { row_state: rowState, held_settings_fingerprint: "two" },
      }),
    );
    expect(written).toEqual([AGENT]);
    expect(tracker.tracks(AGENT)).toBe(false);
  });

  it("reads a workspace that has never answered as unknown, once it has been asked", async () => {
    const { tracker } = harness({
      [`GET ${UPDATE}`]: () => new Response("down", { status: 502 }),
    });
    tracker.setFacts(
      facts({
        [AGENT]: { is_backup_configured: true, is_auto_update_enabled: true },
      }),
    );
    expect(tracker.current().updates).toEqual({});
    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      availability: "UNKNOWN",
      // Not that it has read no version for its channel: it said nothing at all.
      unknown_reason: null,
      current_version: "minds-v0.3.12",
      is_workspace_readable: false,
      activity: "IDLE",
      // What the platform's own source says of it stands until it answers.
      is_backup_configured: true,
      is_auto_update_enabled: true,
      update_window: "1:00 AM-3:00 AM",
    });
  });

  it.each<[string, Answer]>([
    ["cannot be reached", NEVER_REACHED],
    ["answers with a fault", () => new Response("down", { status: 502 })],
    [
      "answers what is no account of its updates",
      () => jsonResponse({ activity: "IDLE", run: null }),
    ],
  ])(
    "keeps a workspace's row while it %s, and says the row is not current",
    async (_name, silence) => {
      const { tracker } = await readOnce({
        [`GET ${UPDATE}`]: [
          () => jsonResponse(updateState({ ...STUCK, ...armed() })),
          silence,
        ],
      });
      const answered = tracker.current().updates[AGENT];
      expect(answered).toMatchObject({
        availability: "OUT_OF_DATE",
        verdict: "STUCK",
        is_scheduled: true,
        is_workspace_readable: true,
      });

      await tracker.sweep(AGENT);

      expect(tracker.current().updates[AGENT]).toEqual({
        ...answered,
        is_workspace_readable: false,
      });
    },
  );

  it("goes on saying a workspace has read no version for its channel when it stops answering", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState({ channel_version: null })),
        () => new Response("down", { status: 502 }),
      ],
    });
    expect(tracker.current().updates[AGENT].unknown_reason).toBe(
      "NO_CHANNEL_VERSION",
    );
    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      availability: "UNKNOWN",
      unknown_reason: "NO_CHANNEL_VERSION",
    });
  });

  it("drops everything it knew of a workspace that is no longer among the facts", async () => {
    let isAnswering = true;
    const answering = (answer: Response): Response => {
      if (!isAnswering) throw new Error("connection refused");
      return answer;
    };
    const { tracker } = await readOnce(
      {
        [`GET ${UPDATE}`]: () => answering(jsonResponse(updateState(RUNNING))),
      },
      {},
      { status: () => answering(statusNaming("minds-v0.3.12")) },
    );
    expect(tracker.current().updates[AGENT]).toMatchObject({
      current_version: "minds-v0.3.12",
      activity: "RUNNING",
    });

    tracker.setFacts(facts({}));
    expect(tracker.tracks(AGENT)).toBe(false);
    expect(tracker.current().updates).toEqual({});

    // The workspace is back, and says nothing of itself.
    isAnswering = false;
    tracker.setFacts(facts({ [AGENT]: {} }));
    expect(tracker.current().updates).toEqual({});
    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      availability: "UNKNOWN",
      current_version: "",
      activity: "IDLE",
      chat_agent_name: "",
    });
  });

  it("tells its listeners when the workspace's account moved, and not when only its time did", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState()),
        () => jsonResponse(updateState()),
        () => jsonResponse(updateState(RUNNING)),
      ],
    });
    const changes = countingChanges(tracker);

    await tracker.sweep(AGENT);
    expect(changes()).toBe(0);

    await tracker.sweep(AGENT);
    expect(changes()).toBe(1);
    expect(tracker.current().updates[AGENT].activity).toBe("RUNNING");
  });
});

describe("of two answers of a workspace, the one it worked out later", () => {
  it("is kept when the earlier one arrives after it", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState({ ...RUNNING, as_of: 2_000_000_000 })),
        () => jsonResponse(updateState({ as_of: 1_999_999_999 })),
        () => jsonResponse(updateState({ as_of: 2_000_000_001 })),
      ],
    });
    const changes = countingChanges(tracker);

    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "RUNNING",
      is_workspace_readable: true,
    });
    expect(changes()).toBe(0);

    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT].activity).toBe("IDLE");
    expect(changes()).toBe(1);
  });

  it("stands when a read that began before a write answers after it, and the write is followed by no read", async () => {
    const laterRead = deferred<Response>();
    const { tracker, requests } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState(STUCK)),
        () => laterRead.promise,
      ],
      [`POST ${DISMISSALS}`]: () => jsonResponse({ state: updateState() }),
    });
    expect(tracker.current().updates[AGENT].verdict).toBe("STUCK");
    const workedOutBeforeTheDismissal = updateState(STUCK);

    const reading = tracker.sweep(AGENT);
    await settle();
    expect((await tracker.dismissOutcome(AGENT)).ok).toBe(true);
    expect(tracker.current().updates[AGENT].verdict).toBeNull();
    laterRead.resolve(jsonResponse(workedOutBeforeTheDismissal));
    await reading;

    expect(tracker.current().updates[AGENT].verdict).toBeNull();
    expect(requests()).toEqual([
      `GET ${UPDATE}`,
      `GET ${UPDATE}`,
      `POST ${DISMISSALS}`,
    ]);
  });
});

describe("a row whose state is handed over", () => {
  it("is composed with no request to the workspace", () => {
    const { tracker, sent, scheduled } = harness({});
    tracker.subscribe(() => undefined);
    tracker.setFacts(
      facts({
        [AGENT]: {
          row_state: handedOver(
            updateState({
              ...RUNNING,
              is_update_skipped: true,
              is_backup_configured: false,
            }),
          ),
          is_backup_configured: true,
          is_auto_update_enabled: true,
          update_window: "9:00 PM-11:00 PM",
          auto_update_override: {
            mode: "custom_window",
            window_start_hour: 21,
            window_end_hour: 23,
          },
        },
      }),
    );
    expect(tracker.current()).toMatchObject({
      update_window: "1:00 AM-3:00 AM",
      update_window_start_hour: 1,
      updates: {
        [AGENT]: {
          availability: "OUT_OF_DATE",
          unknown_reason: null,
          current_version: "minds-v0.3.12",
          supported_version: "minds-v0.4.1",
          activity: "RUNNING",
          chat_agent_name: "update",
          chat_agent_id: "chat-1",
          is_workspace_readable: true,
          is_backup_configured: true,
          is_update_skipped: true,
          is_auto_update_enabled: true,
          update_window: "9:00 PM-11:00 PM",
          auto_update_override: {
            mode: "custom_window",
            window_start_hour: 21,
          },
          dispatch_failure: "",
          // A workspace whose row is handed over holds no update settings.
          release_channel: null,
        },
      },
    });
    expect(tracker.tracks(AGENT)).toBe(false);
    expect(sent).toEqual([]);
    expect(scheduled).toEqual([]);
  });

  it("takes the backend's word on what is available, on whether the account is current and on why an update never went out", () => {
    const { tracker } = harness({});
    tracker.setFacts(
      facts({
        [AGENT]: {
          row_state: handedOver(updateState({ installed_version: "" })),
        },
        [OTHER]: {
          row_state: handedOver(updateState(), {
            availability: "UNKNOWN",
            unknown_reason: "NO_APP_VERSION",
            supported_version: "",
            is_current: false,
            dispatch_failure: {
              message: "Couldn't reach this workspace to start the update.",
              detail: "connection refused",
              code: "UNREACHABLE",
            },
          }),
        },
      }),
    );
    const rows = tracker.current().updates;
    expect(rows[AGENT]).toMatchObject({
      availability: "OUT_OF_DATE",
      current_version: "",
      is_workspace_readable: true,
      update_window: "",
      auto_update_override: null,
    });
    expect(rows[OTHER]).toMatchObject({
      availability: "UNKNOWN",
      unknown_reason: "NO_APP_VERSION",
      supported_version: "",
      is_workspace_readable: false,
      dispatch_failure: "Couldn't reach this workspace to start the update.",
      dispatch_failure_detail: "connection refused",
      dispatch_failure_code: "UNREACHABLE",
    });
  });

  it("asks the status afresh of a workspace that starts holding its own settings, and of one that stops", async () => {
    const { tracker, statusesAsked, routes } = harness({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
    });
    const rowState = handedOver(updateState());
    tracker.setFacts(facts({ [AGENT]: { row_state: rowState } }));
    await routes.status(AGENT);
    await routes.status(AGENT);
    // The status is kept between two asks.
    expect(statusesAsked()).toHaveLength(1);

    tracker.setFacts(facts({ [AGENT]: {} }));
    expect(tracker.tracks(AGENT)).toBe(true);
    await routes.status(AGENT);
    expect(statusesAsked()).toHaveLength(2);

    tracker.setFacts(facts({ [AGENT]: { row_state: rowState } }));
    expect(tracker.tracks(AGENT)).toBe(false);
    await routes.status(AGENT);
    expect(statusesAsked()).toHaveLength(3);
  });
});

describe("when the tracker reads", () => {
  it("reads nothing while nobody listens, and nothing while the page is hidden", async () => {
    const { tracker, sent, scheduled, clock } = harness({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
    });
    tracker.setFacts(facts({ [AGENT]: {} }));
    expect(scheduled).toEqual([]);
    expect(sent).toEqual([]);
    clock.isVisible = false;
    const unsubscribe = tracker.subscribe(() => undefined);
    expect(scheduled.map((entry) => entry.milliseconds)).toEqual([
      UPDATE_POLL_INTERVAL_MS,
    ]);
    scheduled[0].tick();
    expect(sent).toEqual([]);
    unsubscribe();
    expect(scheduled).toEqual([]);
  });

  it("reads a workspace's update state again once five minutes have passed, and not before", async () => {
    const { tracker, requests, clock, scheduled } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
    });
    tracker.subscribe(() => undefined);
    clock.now += UPDATE_POLL_INTERVAL_MS;
    scheduled[0].tick();
    // A whole turn of the event loop: a read takes several steps to go out.
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`]);
    clock.now += UPDATE_SWEEP_INTERVAL_MS;
    // The tick the tracker armed after the last one.
    scheduled[0].tick();
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);
  });

  it("reads a workspace that did not answer again as soon as the platform's own source says something new of it", async () => {
    let isUp = false;
    const { tracker, requests } = harness({
      [`GET ${UPDATE}`]: () => {
        if (!isUp) throw new Error("connection refused");
        return jsonResponse(updateState());
      },
    });
    tracker.subscribe(() => undefined);
    tracker.setFacts(facts({ [AGENT]: {} }));
    await settle();
    expect(tracker.current().updates[AGENT].availability).toBe("UNKNOWN");
    expect(requests()).toEqual([`GET ${UPDATE}`]);

    // The same word of it once more is no news, whatever is said of another.
    tracker.setFacts(
      facts({
        [AGENT]: {},
        [OTHER]: { row_state: handedOver(updateState()) },
      }),
    );
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`]);

    // Its machine came up, and the source read its kernel.
    isUp = true;
    tracker.setFacts(
      facts({ [AGENT]: { kernel: { running_kernel: "6.8.0-31" } } }),
    );
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);
    expect(tracker.current().updates[AGENT].availability).toBe("OUT_OF_DATE");

    // A workspace that answered is read at its own moments.
    tracker.setFacts(
      facts({ [AGENT]: { kernel: { running_kernel: "6.8.0-45" } } }),
    );
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);
  });

  it("keeps the version of a workspace whose status goes unanswered", async () => {
    const answers = [
      () => statusNaming("minds-v0.3.12"),
      () => {
        throw new Error("connection refused");
      },
    ];
    const { tracker } = await readOnce(
      {
        [`GET ${UPDATE}`]: () =>
          jsonResponse(updateState({ installed_version: "" })),
      },
      {},
      { status: () => (answers.length > 1 ? answers.shift() : answers[0])!() },
    );
    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      availability: "OUT_OF_DATE",
      current_version: "minds-v0.3.12",
    });
  });
});

describe("a workspace that says an update is running", () => {
  it("is asked how the update stands at every tick, with its update read alone", async () => {
    const { tracker, requests, statusesAsked, clock, scheduled } =
      await readOnce({
        [`GET ${UPDATE}`]: [
          () => jsonResponse(updateState(RUNNING)),
          () =>
            jsonResponse(
              updateState({
                activity: "WAITING",
                run: run({ is_holding: true, hold_detail: "A conflict" }),
              }),
            ),
        ],
      });
    tracker.subscribe(() => undefined);

    clock.now += UPDATE_POLL_INTERVAL_MS;
    scheduled[0].tick();
    await settle();

    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);
    expect(statusesAsked()).toEqual([AGENT]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "WAITING",
      is_hold_recorded: true,
      hold_detail: "A conflict",
    });
  });

  it("is not asked how the update stands just because facts arrived", async () => {
    const { tracker, requests } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(RUNNING)),
    });
    tracker.subscribe(() => undefined);
    tracker.setFacts(facts({ [AGENT]: {} }));
    tracker.setFacts(facts({ [AGENT]: {} }));
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`]);
  });

  it("is read anew at once when it says the run is no longer in flight", async () => {
    const { tracker, requests, statusesAsked } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState(RUNNING)),
        () => jsonResponse(updateState(LANDED)),
      ],
    });

    await tracker.poll(AGENT);

    expect(tracker.current().updates[AGENT]).toMatchObject({
      availability: "UP_TO_DATE",
      current_version: "minds-v0.4.1",
      activity: "IDLE",
      verdict: "UPDATED",
      success_note_version: "minds-v0.4.1",
    });
    expect(requests()).toEqual([
      `GET ${UPDATE}`,
      `GET ${UPDATE}`,
      `GET ${UPDATE}`,
    ]);
    // The update may have given the workspace routes it did not have.
    expect(statusesAsked()).toEqual([AGENT, AGENT]);
  });

  it("keeps its row, as one that is current, while it does not answer how the update stands", async () => {
    const { tracker, requests } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState(RUNNING)),
        NEVER_REACHED,
      ],
    });
    const changes = countingChanges(tracker);

    await tracker.poll(AGENT);

    // An apply takes the workspace's services down for as long as it lasts.
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "RUNNING",
      chat_agent_name: "update",
      is_workspace_readable: true,
    });
    expect(changes()).toBe(0);
    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);
  });

  it("is asked nothing between its sweeps once it says no update is running", async () => {
    const { tracker, requests } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(STUCK)),
    });

    await tracker.poll(AGENT);

    expect(requests()).toEqual([`GET ${UPDATE}`]);
  });

  it("has the platform told of each run once, when the run's chat has a name", async () => {
    const { tracker, underWay } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState(ACCEPTED)),
        () => jsonResponse(updateState(RUNNING)),
        () => jsonResponse(updateState({ ...RUNNING, activity: "FINISHING" })),
        () => jsonResponse(updateState(LANDED)),
        () =>
          jsonResponse(
            updateState({
              activity: "RUNNING",
              run: run({
                started_at: RUN_STARTED_AT + 3600,
                chat_agent_name: "update-again",
              }),
            }),
          ),
      ],
    });
    expect(underWay).toEqual([]);

    await tracker.sweep(AGENT);
    expect(underWay).toEqual([{ workspaceId: AGENT, chatAgentName: "update" }]);

    await tracker.sweep(AGENT);
    await tracker.sweep(AGENT);
    expect(underWay).toHaveLength(1);

    await tracker.sweep(AGENT);
    expect(underWay).toEqual([
      { workspaceId: AGENT, chatAgentName: "update" },
      { workspaceId: AGENT, chatAgentName: "update-again" },
    ]);
  });

  it("a run is told to the backend once per recurrence, even under one chat name", async () => {
    const recurrenceRun = (recurrenceId: string, startedAt: number | null) =>
      updateState({
        activity: "RUNNING",
        run: run({
          chat_agent_name: "Updates",
          started_at: startedAt,
          recurrence_id: recurrenceId,
        }),
      });
    const { tracker, underWay } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState(STUCK)),
        () => jsonResponse(recurrenceRun("recurrence-1", null)),
        // Its lead has written its record, which names its start.
        () => jsonResponse(recurrenceRun("recurrence-1", RUN_STARTED_AT)),
        () => jsonResponse(recurrenceRun("recurrence-2", null)),
      ],
    });

    await tracker.sweep(AGENT);
    await tracker.sweep(AGENT);
    expect(underWay).toEqual([
      { workspaceId: AGENT, chatAgentName: "Updates" },
    ]);

    await tracker.sweep(AGENT);
    expect(underWay).toHaveLength(2);
  });
});

describe("an apply the platform's own source reports", () => {
  it("is the row's activity until the workspace has given an account of its updates since", async () => {
    const { tracker, clock } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState(RUNNING)),
        () => jsonResponse(updateState({ ...RUNNING, activity: "FINISHING" })),
      ],
    });

    clock.now += 1_000;
    tracker.setFacts(facts({ [AGENT]: { is_applying: true } }));
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "APPLYING",
      chat_agent_name: "update",
    });
    // The source's word stands, however often its facts arrive.
    clock.now += 1_000;
    tracker.setFacts(facts({ [AGENT]: { is_applying: true }, [OTHER]: {} }));
    expect(tracker.current().updates[AGENT].activity).toBe("APPLYING");

    await tracker.poll(AGENT);
    expect(tracker.current().updates[AGENT].activity).toBe("FINISHING");
  });

  it("tells of the row leaving it for the account the workspace gave before", async () => {
    // An apply that rolled back leaves the run as the workspace last told it.
    const { tracker, clock } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(RUNNING)),
    });
    clock.now += 1_000;
    tracker.setFacts(facts({ [AGENT]: { is_applying: true } }));
    const told = vi.fn();
    tracker.subscribe(told);
    await settle();
    told.mockClear();

    clock.now += 1_000;
    await tracker.poll(AGENT);

    expect(tracker.current().updates[AGENT].activity).toBe("RUNNING");
    expect(told).toHaveBeenCalledTimes(1);
  });

  it("shows in a workspace this window has seen no run of", async () => {
    // A window opened while the apply has the workspace's services down.
    const { tracker } = harness({ [`GET ${UPDATE}`]: NEVER_REACHED });
    tracker.setFacts(facts({ [AGENT]: { is_applying: true } }));
    expect(tracker.current().updates).toEqual({});
    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "APPLYING",
      is_workspace_readable: false,
    });
  });

  it("has the workspace read at once when the source says it ended", async () => {
    const { tracker, requests, clock } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState(RUNNING)),
        () => jsonResponse(updateState(LANDED)),
      ],
    });
    tracker.subscribe(() => undefined);

    clock.now += 1_000;
    tracker.setFacts(facts({ [AGENT]: { is_applying: true } }));
    await settle();
    expect(requests()).toEqual([`GET ${UPDATE}`]);

    tracker.setFacts(facts({ [AGENT]: { is_applying: false } }));
    expect(tracker.current().updates[AGENT].activity).toBe("RUNNING");
    await settle();

    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      verdict: "UPDATED",
      success_note_version: "minds-v0.4.1",
    });
  });

  it("holds the row against a start, with nothing asked of the workspace", async () => {
    const { tracker, requests, clock } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
    });
    clock.now += 1_000;
    tracker.setFacts(facts({ [AGENT]: { is_applying: true } }));

    expect(await tracker.start(AGENT, "")).toMatchObject({
      ok: false,
      status: 409,
      body: { code: "ALREADY_RUNNING" },
    });
    expect(requests()).toEqual([`GET ${UPDATE}`]);
  });
});

describe("starting an update", () => {
  const UNREACHABLE_SENTENCE =
    "Couldn't reach this workspace to start the update. Try again in a moment.";
  const SPAWN_FAILED_SENTENCE =
    "Couldn't start the update agent in this workspace. Try again. If this persists, report a bug.";
  const ALREADY_RUNNING_SENTENCE =
    "An update is already running in this workspace.";

  /** A workspace behind its channel whose start route takes a start. */
  const STARTABLE = {
    [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
    [`POST ${START}`]: STARTING,
  };

  it("names the version asked for and nothing else, and answers as soon as the workspace accepts, with no read after", async () => {
    const { tracker, bodiesSent, requests } = await readOnce(STARTABLE);

    expect(await tracker.start(AGENT, "")).toEqual({
      ok: true,
      status: 200,
      body: { ok: true },
    });

    expect(bodiesSent(START)).toEqual([{ override_ref: "" }]);
    expect(requests()).toEqual([`GET ${UPDATE}`, `POST ${START}`]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "STARTING",
      dispatch_failure: "",
    });
  });

  it("reads as starting from the press until the workspace answers, and never as the last run's outcome", async () => {
    const answer = deferred<Response>();
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(STUCK)),
      [`POST ${START}`]: () => answer.promise,
    });
    const changes = countingChanges(tracker);

    const starting = tracker.start(AGENT, "minds-v0.5.0");

    expect(changes()).toBe(1);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "STARTING",
      target_override: "minds-v0.5.0",
      verdict: null,
      chat_agent_name: "",
    });

    answer.resolve(
      outcomeAnswer(
        "STARTING",
        updateState({
          activity: "RUNNING",
          run: run({
            chat_agent_name: "update-to-v0.5.0",
            override_ref: "minds-v0.5.0",
          }),
        }),
      ),
    );
    expect((await starting).ok).toBe(true);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "RUNNING",
      target_override: "minds-v0.5.0",
      chat_agent_name: "update-to-v0.5.0",
    });
  });

  it("starts a workspace that could not be reached, then starts the update", async () => {
    const { tracker, started, statusesAsked, bodiesSent } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`POST ${START}`]: [NEVER_REACHED, STARTING],
    });
    expect((await tracker.start(AGENT, "")).ok).toBe(true);
    expect(started).toEqual([AGENT]);
    expect(bodiesSent(START)).toHaveLength(2);
    // A machine that was started may serve other routes than it did.
    expect(statusesAsked()).toEqual([AGENT, AGENT]);
  });

  it("records on the row why an update never went out, and asks no more of a machine that would not start", async () => {
    const { tracker, bodiesSent } = await readOnce(
      {
        [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
        [`POST ${START}`]: NEVER_REACHED,
      },
      {},
      { isStarted: false },
    );
    const sentence =
      "Couldn't start this workspace to run the update. Try again. If this persists, report a bug.";
    const result = await tracker.start(AGENT, "");
    expect(result).toMatchObject({
      ok: false,
      status: 502,
      body: {
        error: sentence,
        code: "START_FAILED",
        detail: "the host would not boot",
      },
    });
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      dispatch_failure: sentence,
      dispatch_failure_code: "START_FAILED",
      dispatch_failure_detail: "the host would not boot",
    });
    expect(bodiesSent(START)).toHaveLength(1);
  });

  it("says what was said of a workspace still not reached once its machine was started, and hands the row back", async () => {
    const { tracker, bodiesSent, started } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`POST ${START}`]: NEVER_REACHED,
    });
    const refusal = {
      ok: false,
      status: 502,
      body: {
        error: UNREACHABLE_SENTENCE,
        detail: "connection refused",
        code: "UNREACHABLE",
      },
    };

    expect(await tracker.start(AGENT, "")).toMatchObject(refusal);

    expect(started).toEqual([AGENT]);
    expect(bodiesSent(START)).toHaveLength(2);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      dispatch_failure: UNREACHABLE_SENTENCE,
      dispatch_failure_detail: "connection refused",
      dispatch_failure_code: "UNREACHABLE",
    });
    // A workspace that is merely down can be tried again.
    expect(await tracker.start(AGENT, "")).toMatchObject(refusal);
  });

  it("marks the row for sign-in as the workspace says, with no failure beside it", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`POST ${START}`]: () =>
        outcomeAnswer("NEEDS_SIGN_IN", updateState({ needs_sign_in: true })),
    });
    expect(await tracker.start(AGENT, "")).toMatchObject({
      ok: false,
      status: 409,
      body: {
        error: "Sign in to an AI account in this workspace, then try again.",
        code: "NEEDS_SIGN_IN",
      },
    });
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      needs_sign_in: true,
      dispatch_failure: "",
    });
  });

  it("refuses a second start while the first is on its way, without asking the workspace", async () => {
    const { tracker, bodiesSent } = await readOnce(STARTABLE);
    const [first, second] = await Promise.all([
      tracker.start(AGENT, ""),
      tracker.start(AGENT, ""),
    ]);
    expect(first.ok).toBe(true);
    expect(second).toMatchObject({
      ok: false,
      status: 409,
      body: { error: ALREADY_RUNNING_SENTENCE, code: "ALREADY_RUNNING" },
    });
    expect(bodiesSent(START)).toHaveLength(1);
  });

  it("refuses a start while an update runs, without asking the workspace, and records no failure over the run", async () => {
    const { tracker, requests } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(RUNNING)),
    });

    expect(await tracker.start(AGENT, "")).toMatchObject({
      ok: false,
      status: 409,
      body: { error: ALREADY_RUNNING_SENTENCE, code: "ALREADY_RUNNING" },
    });

    expect(requests()).toEqual([`GET ${UPDATE}`]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "RUNNING",
      dispatch_failure: "",
    });
  });

  it("refuses a start while the machine restarts for its kernel, without asking the workspace", async () => {
    const { tracker, requests } = await readOnce(STARTABLE, {
      kernel: { activity: "RESTARTING" },
    });

    expect(await tracker.start(AGENT, "")).toMatchObject({
      ok: false,
      status: 409,
      body: {
        error:
          "This workspace's machine is restarting for a kernel security update. Try again once it is back.",
        code: "KERNEL_RESTART_IN_FLIGHT",
      },
    });

    expect(requests()).toEqual([`GET ${UPDATE}`]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      dispatch_failure: "",
    });
  });

  it.each([
    [
      "that names no version of its own",
      { installed_version: "" },
      { availability: "UNKNOWN", unknown_reason: "NO_MACHINE_VERSION" },
    ],
    [
      "that has read no version for its channel",
      { channel_version: null },
      { availability: "UNKNOWN", unknown_reason: "NO_CHANNEL_VERSION" },
    ],
    [
      "behind by a patch alone",
      { installed_version: "minds-v0.4.0" },
      { availability: "PATCH_AVAILABLE" },
    ],
    [
      "missing a security fix",
      {
        installed_version: "minds-v0.9.0-rc.1",
        channel_version: { channel: "stable", template_ref: "minds-v0.9.0" },
      },
      { availability: "SECURITY_UPDATE" },
    ],
    [
      "that last said it would take no start",
      { allowed_actions: [] },
      { availability: "OUT_OF_DATE" },
    ],
  ])(
    "starts the update of a workspace %s when asked",
    async (_name, state, reading) => {
      const { tracker, bodiesSent } = await readOnce(
        {
          ...STARTABLE,
          [`GET ${UPDATE}`]: () => jsonResponse(updateState(state)),
        },
        {},
        { status: () => statusNaming("") },
      );
      expect(tracker.current().updates[AGENT]).toMatchObject(reading);

      expect((await tracker.start(AGENT, "")).ok).toBe(true);

      expect(tracker.current().updates[AGENT].activity).toBe("STARTING");
      expect(bodiesSent(START)).toEqual([{ override_ref: "" }]);
    },
  );

  it.each([
    ["at its channel's version", "minds-v0.4.1", "UP_TO_DATE"],
    ["ahead of its channel's version", "minds-v0.5.0", "APP_BEHIND"],
    ["too old to update in place", "minds-v0.3.9", "NEEDS_RECREATION"],
  ])(
    "refuses to start or schedule the update of a workspace %s, without asking it",
    async (_name, installedVersion, availability) => {
      const { tracker, requests } = await readOnce({
        [`GET ${UPDATE}`]: () =>
          jsonResponse(updateState({ installed_version: installedVersion })),
      });
      expect(tracker.current().updates[AGENT].availability).toBe(availability);

      expect(await tracker.start(AGENT, "")).toMatchObject({
        ok: false,
        status: 409,
        body: {
          error: "This workspace has no update to run.",
          code: "NOTHING_TO_UPDATE",
        },
      });
      expect(await tracker.scheduleUpdate(AGENT, "")).toMatchObject({
        ok: false,
        status: 409,
        body: {
          error: "This workspace has no update to schedule.",
          code: "NOTHING_TO_UPDATE",
        },
      });
      expect(requests()).toEqual([`GET ${UPDATE}`]);
    },
  );

  it("sends a version the user named to a workspace with nothing else to run, without starting its machine", async () => {
    const { tracker, bodiesSent, started } = await readOnce({
      ...STARTABLE,
      [`GET ${UPDATE}`]: () =>
        jsonResponse(updateState({ installed_version: "minds-v0.4.1" })),
    });
    expect(tracker.current().updates[AGENT].availability).toBe("UP_TO_DATE");

    expect((await tracker.start(AGENT, " minds-v0.5.0 ")).ok).toBe(true);

    expect(bodiesSent(START)).toEqual([{ override_ref: "minds-v0.5.0" }]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "STARTING",
      dispatch_failure: "",
    });
    expect(started).toEqual([]);
  });

  it.each(["start", "scheduleUpdate"] as const)(
    "refuses a ref that could read as shell text (%s), and claims no run for it",
    async (action) => {
      const { tracker, requests } = await readOnce(STARTABLE);

      expect(await tracker[action](AGENT, "--force; rm -rf /")).toMatchObject({
        ok: false,
        status: 400,
        body: {
          error: "That doesn't look like a version, branch, or git ref.",
          code: "INVALID_REF",
        },
      });

      expect(requests()).toEqual([`GET ${UPDATE}`]);
      expect(tracker.current().updates[AGENT].activity).toBe("IDLE");
    },
  );

  it("keeps the version the schedule is armed with for a press that names none", async () => {
    const pointed = armed({ override_ref: "minds-v0.5.0" });
    const { tracker, bodiesSent } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(pointed)),
      [`PUT ${SCHEDULE}`]: () => outcomeAnswer("ARMED", updateState(pointed)),
      [`POST ${START}`]: STARTING,
    });

    expect((await tracker.scheduleUpdate(AGENT, "")).ok).toBe(true);
    expect((await tracker.start(AGENT, "")).ok).toBe(true);

    expect(bodiesSent(SCHEDULE)).toEqual([
      { override_ref: "minds-v0.5.0", is_auto_armed: false },
    ]);
    expect(bodiesSent(START)).toEqual([{ override_ref: "minds-v0.5.0" }]);
  });

  it("takes the run the workspace says is already under way as the row's own, and not the version the press named", async () => {
    const { tracker, underWay } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`POST ${START}`]: () =>
        outcomeAnswer(
          "ALREADY_RUNNING",
          updateState({
            activity: "RUNNING",
            run: run({ chat_agent_name: "update-to-minds-v0-8-9" }),
          }),
          ALREADY_RUNNING_SENTENCE,
        ),
    });

    expect(await tracker.start(AGENT, "minds-v0.9.1")).toMatchObject({
      ok: false,
      status: 409,
      body: { error: ALREADY_RUNNING_SENTENCE, code: "ALREADY_RUNNING" },
    });

    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "RUNNING",
      chat_agent_name: "update-to-minds-v0-8-9",
      chat_agent_id: "chat-1",
      run_started_at: new Date(RUN_STARTED_AT * 1000).toISOString(),
      target_override: "",
      dispatch_failure: "",
    });
    expect(underWay).toEqual([
      { workspaceId: AGENT, chatAgentName: "update-to-minds-v0-8-9" },
    ]);
  });

  it.each([
    [
      "is held by something that shows no run",
      "ALREADY_RUNNING",
      409,
      "ALREADY_RUNNING",
      ALREADY_RUNNING_SENTENCE,
      "Another update flow is working in this workspace.",
    ],
    [
      "has read no version for its channel",
      "NO_CHANNEL_VERSION",
      409,
      "NO_CHANNEL_VERSION",
      "This workspace hasn't yet read which version its release channel is on. Try again in a few minutes, or name a version.",
      "no version read",
    ],
    [
      "is too old to update itself",
      "TOO_OLD_TO_UPDATE",
      409,
      "UNSUPPORTED",
      "This workspace is too old to update itself.",
      "",
    ],
    [
      "answers an outcome this build does not know",
      "AN_OUTCOME_FROM_A_NEWER_WORKSPACE",
      502,
      "SPAWN_FAILED",
      SPAWN_FAILED_SENTENCE,
      "The workspace's own words.",
    ],
  ])(
    "says why on the row, and hands the row back, when the workspace %s",
    async (_name, outcome, status, code, error, detail) => {
      const { tracker, started } = await readOnce({
        [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
        [`POST ${START}`]: () =>
          outcomeAnswer(
            outcome,
            updateState(),
            detail || "This workspace predates the update-self skill.",
          ),
      });
      const refusal = { ok: false, status, body: { error, detail, code } };

      expect(await tracker.start(AGENT, "")).toMatchObject(refusal);

      expect(tracker.current().updates[AGENT]).toMatchObject({
        activity: "IDLE",
        dispatch_failure: error,
        dispatch_failure_detail: detail,
        dispatch_failure_code: code,
      });
      expect(started).toEqual([]);
      // Refused again on its merits, not as an update already in flight.
      expect(await tracker.start(AGENT, "")).toMatchObject(refusal);
    },
  );

  it("gives a workspace that says it holds no update settings its settings", async () => {
    const { tracker, written } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`POST ${START}`]: () =>
        outcomeAnswer("NO_UPDATE_SETTINGS", updateState(), "none held"),
    });

    expect(await tracker.start(AGENT, "")).toMatchObject({
      ok: false,
      status: 409,
      body: {
        error:
          "This workspace was only now given its update settings. Try again in a moment.",
        detail: "none held",
        code: "NO_UPDATE_SETTINGS",
      },
    });
    expect(written).toEqual([AGENT]);
  });

  it("reports a start route that failed as a chat that could not be created, without starting the machine", async () => {
    const { tracker, started } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`POST ${START}`]: () =>
        jsonResponse(
          { detail: "the start could not be recorded", code: "WRITE_FAILED" },
          500,
        ),
    });

    expect(await tracker.start(AGENT, "")).toMatchObject({
      ok: false,
      status: 502,
      body: {
        error: SPAWN_FAILED_SENTENCE,
        detail: "the start could not be recorded",
        code: "SPAWN_FAILED",
      },
    });
    expect(started).toEqual([]);
  });

  it("shows a start whose chat could not be created once the workspace says so, and puts it away by its attempt", async () => {
    const detail = "The chat app said: no harness is installed.";
    const { tracker, bodiesSent } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState()),
        () =>
          jsonResponse(
            updateState({
              start_failure: {
                attempt_id: "try-1",
                code: "CREATE_FAILED",
                detail,
              },
              allowed_actions: ["START", "DISMISS_OUTCOME"],
            }),
          ),
      ],
      [`POST ${START}`]: STARTING,
      [`POST ${DISMISSALS}`]: () => jsonResponse({ state: updateState() }),
    });
    expect((await tracker.start(AGENT, "")).ok).toBe(true);
    expect(tracker.current().updates[AGENT].activity).toBe("STARTING");

    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      dispatch_failure: SPAWN_FAILED_SENTENCE,
      dispatch_failure_detail: detail,
      dispatch_failure_code: "SPAWN_FAILED",
    });

    expect((await tracker.dismissOutcome(AGENT)).ok).toBe(true);
    expect(bodiesSent(DISMISSALS)).toEqual([
      { start_failure_attempt_id: "try-1" },
    ]);
    expect(tracker.current().updates[AGENT].dispatch_failure).toBe("");
    // The row is free for the next start.
    expect((await tracker.start(AGENT, "")).ok).toBe(true);
  });

  it("clears why the last update never went out once one does", async () => {
    const { tracker } = await readOnce({
      ...STARTABLE,
      [`POST ${START}`]: [NEVER_REACHED, NEVER_REACHED, STARTING],
    });
    await tracker.start(AGENT, "");
    expect(tracker.current().updates[AGENT].dispatch_failure).toBe(
      UNREACHABLE_SENTENCE,
    );

    expect((await tracker.start(AGENT, "")).ok).toBe(true);

    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "STARTING",
      dispatch_failure: "",
      dispatch_failure_detail: "",
    });
  });

  it("drops why an update never went out once the workspace says a run is under way, for good", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState()),
        () => jsonResponse(updateState(RUNNING)),
        () => jsonResponse(updateState(STUCK)),
      ],
      [`POST ${START}`]: NEVER_REACHED,
    });
    await tracker.start(AGENT, "");
    expect(tracker.current().updates[AGENT].dispatch_failure).toBe(
      UNREACHABLE_SENTENCE,
    );

    // The window's own dispatcher started the run meanwhile.
    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "RUNNING",
      dispatch_failure: "",
    });

    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      verdict: "STUCK",
      dispatch_failure: "",
    });
  });

  it("puts away an update that never went out with nothing sent to the workspace", async () => {
    const { tracker, bodiesSent } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`POST ${START}`]: NEVER_REACHED,
    });
    await tracker.start(AGENT, "");
    expect(tracker.current().updates[AGENT].dispatch_failure).toBe(
      UNREACHABLE_SENTENCE,
    );

    expect((await tracker.dismissOutcome(AGENT)).ok).toBe(true);

    expect(tracker.current().updates[AGENT]).toMatchObject({
      dispatch_failure: "",
      dispatch_failure_detail: "",
    });
    expect(bodiesSent(DISMISSALS)).toEqual([]);
  });

  it.each(["scheduleUpdate", "scheduleEvery"] as const)(
    "clears why the last update never went out once its update is scheduled (%s)",
    async (action) => {
      const { tracker } = await readOnce({
        [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
        [`POST ${START}`]: NEVER_REACHED,
        [`PUT ${SCHEDULE}`]: ARMED,
      });
      await tracker.start(AGENT, "");
      expect(tracker.current().updates[AGENT].dispatch_failure).toBe(
        UNREACHABLE_SENTENCE,
      );

      if (action === "scheduleUpdate") await tracker.scheduleUpdate(AGENT, "");
      else await tracker.scheduleEvery([AGENT]);

      expect(tracker.current().updates[AGENT]).toMatchObject({
        is_scheduled: true,
        dispatch_failure: "",
        dispatch_failure_detail: "",
      });
    },
  );

  it("answers a start that raised with what went wrong, and unlocks the row and says so on it", async () => {
    const { tracker } = await readOnce(
      {
        [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
        [`POST ${START}`]: NEVER_REACHED,
      },
      {},
      {
        startWorkspace: async () => {
          throw new Error("the start did not come back");
        },
      },
    );

    const sentence =
      "Something went wrong starting the update. Try again. If this persists, report a bug.";

    expect(await tracker.start(AGENT, "")).toMatchObject({
      ok: false,
      status: 502,
      body: {
        error: sentence,
        detail: "the start did not come back",
        code: "DISPATCH_RAISED",
      },
    });

    // The surface that pressed may be gone by then, so the row says the same.
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      dispatch_failure: sentence,
      dispatch_failure_detail: "the start did not come back",
      dispatch_failure_code: "DISPATCH_RAISED",
    });
  });

  it.each(["start", "scheduleUpdate"] as const)(
    "sends no fresh run to a workspace whose last run waits on a decision (%s)",
    async (action) => {
      const { tracker, requests } = await readOnce({
        [`GET ${UPDATE}`]: () =>
          jsonResponse(
            updateState({ ...DECIDING, allowed_actions: EVERY_ACTION }),
          ),
      });

      expect(await tracker[action](AGENT, "minds-v0.4.1")).toMatchObject({
        ok: false,
        status: 409,
        body: {
          error:
            "This workspace's update is waiting on your decision in its chat.",
          code: "DECISION_PENDING",
        },
      });

      expect(requests()).toEqual([`GET ${UPDATE}`]);
      expect(tracker.current().updates[AGENT].is_decision_pending).toBe(true);
    },
  );

  it("answers a start of a workspace it does not read as one it cannot reach", async () => {
    const { tracker, sent } = harness({});

    expect(await tracker.start(OTHER, "")).toMatchObject({
      ok: false,
      body: { error: UNREACHABLE_SENTENCE, code: "UNREACHABLE" },
    });
    expect(sent).toEqual([]);
  });
});

describe("scheduling, skipping and dismissing", () => {
  it("arms the schedule with the version asked for, and shows it as the workspace's answer holds it, with no read after", async () => {
    const { tracker, bodiesSent, requests, started } = await readOnce({
      [`GET ${UPDATE}`]: () =>
        jsonResponse(updateState({ installed_version: "minds-v0.4.1" })),
      [`PUT ${SCHEDULE}`]: () =>
        outcomeAnswer(
          "ARMED",
          updateState({
            installed_version: "minds-v0.4.1",
            ...armed({
              override_ref: "minds-v0.5.0",
              window_opens_at: 1_800_003_600,
              window_closes_at: 1_800_014_400,
            }),
          }),
        ),
    });
    // A workspace with nothing else to run may still be pointed at a named version.
    expect(tracker.current().updates[AGENT].availability).toBe("UP_TO_DATE");

    expect(await tracker.scheduleUpdate(AGENT, "minds-v0.5.0")).toEqual({
      ok: true,
      status: 200,
      body: { ok: true },
    });

    expect(bodiesSent(SCHEDULE)).toEqual([
      { override_ref: "minds-v0.5.0", is_auto_armed: false },
    ]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      is_scheduled: true,
      override_ref: "minds-v0.5.0",
      schedule_window_opens_at: 1_800_003_600,
      schedule_window_closes_at: 1_800_014_400,
      is_schedule_auto_armed: false,
    });
    expect(started).toEqual([]);
    expect(requests()).toEqual([`GET ${UPDATE}`, `PUT ${SCHEDULE}`]);
  });

  it("answers a schedule the workspace could not be reached for as not running, and never starts its machine", async () => {
    const { tracker, started } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`PUT ${SCHEDULE}`]: NEVER_REACHED,
    });
    expect(await tracker.scheduleUpdate(AGENT, "")).toMatchObject({
      ok: false,
      status: 409,
      body: {
        error:
          "Couldn't reach this workspace to schedule its update. Make sure it's running, then try again. It has to be running during the update window too.",
        detail: "connection refused",
        code: "NOT_RUNNING",
      },
    });
    expect(started).toEqual([]);
    expect(tracker.current().updates[AGENT].is_scheduled).toBe(false);
  });

  it("schedules the update of a workspace behind by a patch alone when asked", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () =>
        jsonResponse(updateState({ installed_version: "minds-v0.4.0" })),
      [`PUT ${SCHEDULE}`]: ARMED,
    });
    expect(tracker.current().updates[AGENT].availability).toBe(
      "PATCH_AVAILABLE",
    );

    expect((await tracker.scheduleUpdate(AGENT, "")).ok).toBe(true);
  });

  const SCHEDULE_FAILED_SENTENCE =
    "Couldn't schedule the update in this workspace. Try again. If this persists, report a bug.";

  it.each<[string, Answer, number, string, string]>([
    [
      "a workspace with no AI account signed in",
      () => outcomeAnswer("NEEDS_SIGN_IN", updateState(), "no cron program"),
      409,
      "NEEDS_SIGN_IN",
      "Sign in to an AI account in this workspace so it can update itself.",
    ],
    [
      "a workspace with no cron",
      () => outcomeAnswer("NO_CRON", updateState(), "no cron program"),
      409,
      "NO_CRON",
      "This workspace can't run scheduled updates. Update it now instead.",
    ],
    [
      "a workspace too old to update itself",
      () =>
        outcomeAnswer("TOO_OLD_TO_UPDATE", updateState(), "no cron program"),
      409,
      "UNSUPPORTED",
      "This workspace is too old to update itself.",
    ],
    [
      "a workspace that has read no version for its channel",
      () =>
        outcomeAnswer("NO_CHANNEL_VERSION", updateState(), "no cron program"),
      409,
      "NO_CHANNEL_VERSION",
      "This workspace hasn't yet read which version its release channel is on. Try again in a few minutes, or name a version.",
    ],
    [
      "an answer that is no arm",
      () => outcomeAnswer("STARTING", updateState(), "no cron program"),
      502,
      "FAILED",
      SCHEDULE_FAILED_SENTENCE,
    ],
    [
      "a schedule route that failed",
      () => jsonResponse({ detail: "no cron program" }, 500),
      502,
      "FAILED",
      SCHEDULE_FAILED_SENTENCE,
    ],
  ])(
    "arms nothing for %s, and carries the workspace's words",
    async (_name, answer, status, code, error) => {
      const { tracker, started } = await readOnce({
        [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
        [`PUT ${SCHEDULE}`]: answer,
      });

      expect(await tracker.scheduleUpdate(AGENT, "")).toMatchObject({
        ok: false,
        status,
        body: { error, detail: "no cron program", code },
      });

      expect(tracker.current().updates[AGENT].is_scheduled).toBe(false);
      expect(started).toEqual([]);
    },
  );

  it("schedules nothing more for a workspace whose update is running", async () => {
    const { tracker, requests } = await readOnce({
      [`GET ${UPDATE}`]: () =>
        jsonResponse(
          updateState({ ...RUNNING, allowed_actions: EVERY_ACTION }),
        ),
    });

    expect(await tracker.scheduleUpdate(AGENT, "")).toMatchObject({
      ok: false,
      status: 409,
      body: {
        error: "An update is already running in this workspace.",
        detail: "",
        code: "ALREADY_RUNNING",
      },
    });

    expect(requests()).toEqual([`GET ${UPDATE}`]);
    expect(tracker.current().updates[AGENT].is_scheduled).toBe(false);
  });

  it("schedules nothing where the workspace says it would take no schedule, without asking it", async () => {
    const { tracker, requests } = await readOnce({
      [`GET ${UPDATE}`]: () =>
        jsonResponse(updateState({ allowed_actions: ["START", "SKIP"] })),
    });

    expect(await tracker.scheduleUpdate(AGENT, "")).toMatchObject({
      ok: false,
      status: 409,
      body: {
        error:
          "This workspace can't run scheduled updates. Update it now instead.",
        detail: "",
        code: "NO_CRON",
      },
    });

    expect(requests()).toEqual([`GET ${UPDATE}`]);
  });

  it("cancels a schedule, and leaves the row scheduled when the workspace is not reached", async () => {
    const { tracker, requests } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(armed())),
      [`DELETE ${SCHEDULE}`]: [
        NEVER_REACHED,
        () => jsonResponse({ is_cancelled: true, state: updateState() }),
      ],
    });
    expect(await tracker.cancelSchedule(AGENT)).toMatchObject({
      ok: false,
      status: 502,
      body: {
        error:
          "Couldn't reach this workspace to cancel its scheduled update. Make sure it's running, then try again.",
        detail: "connection refused",
        code: "CANCEL_UNREACHED",
      },
    });
    expect(tracker.current().updates[AGENT].is_scheduled).toBe(true);
    expect((await tracker.cancelSchedule(AGENT)).ok).toBe(true);
    expect(tracker.current().updates[AGENT].is_scheduled).toBe(false);
    expect(requests()).toEqual([
      `GET ${UPDATE}`,
      `DELETE ${SCHEDULE}`,
      `DELETE ${SCHEDULE}`,
    ]);
  });

  it("skips the version the channel is on, which takes its schedule off the row", async () => {
    const { tracker, bodiesSent, clock } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(armed())),
      [`POST ${SKIP}`]: () =>
        jsonResponse({
          is_cancelled: true,
          state: updateState({ is_update_skipped: true }),
        }),
    });
    expect(tracker.current().updates[AGENT].is_scheduled).toBe(true);

    expect((await tracker.skip(AGENT)).ok).toBe(true);

    expect(bodiesSent(SKIP)).toEqual([
      { target_ref: "minds-v0.4.1", skipped_at: clock.now / 1000 },
    ]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      is_scheduled: false,
      is_update_skipped: true,
    });
  });

  it("refuses a skip of a workspace that cannot be reached, skips nothing and leaves its schedule on the row", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(armed())),
      [`POST ${SKIP}`]: NEVER_REACHED,
    });
    expect(await tracker.skip(AGENT)).toMatchObject({
      ok: false,
      status: 502,
      body: {
        error:
          "Couldn't reach this workspace to skip its update. Make sure it's running, then try again.",
        detail: "connection refused",
        code: "SKIP_UNREACHED",
      },
    });
    expect(tracker.current().updates[AGENT]).toMatchObject({
      is_update_skipped: false,
      is_scheduled: true,
    });
  });

  it.each([
    ["has read nothing for its channel", null],
    [
      "has yet to read its channel's version",
      { channel: "stable", template_ref: "" },
    ],
  ])(
    "refuses a skip where the workspace %s, and says that is why",
    async (_name, channelVersion) => {
      const { tracker, bodiesSent } = await readOnce({
        [`GET ${UPDATE}`]: () =>
          jsonResponse(updateState({ channel_version: channelVersion })),
      });

      expect(await tracker.skip(AGENT)).toMatchObject({
        ok: false,
        status: 409,
        body: {
          error:
            "This workspace hasn't read which version its release channel is on yet, so there is no version to skip. Try again in a moment.",
          code: "NO_CHANNEL_VERSION",
        },
      });
      expect(bodiesSent(SKIP)).toEqual([]);
    },
  );

  it("puts away the decision a run waits on when its version is skipped", async () => {
    const { tracker, bodiesSent, requests } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(DECIDING)),
      [`POST ${SKIP}`]: () =>
        jsonResponse({
          is_cancelled: false,
          state: updateState({ ...DECIDING, is_update_skipped: true }),
        }),
      [`POST ${DISMISSALS}`]: () =>
        jsonResponse({ state: updateState({ is_update_skipped: true }) }),
    });
    expect(tracker.current().updates[AGENT].is_decision_pending).toBe(true);

    expect((await tracker.skip(AGENT)).ok).toBe(true);

    expect(requests()).toEqual([
      `GET ${UPDATE}`,
      `POST ${SKIP}`,
      `POST ${DISMISSALS}`,
    ]);
    expect(bodiesSent(DISMISSALS)).toEqual([
      { outcome_run_started_at: RUN_STARTED_AT },
    ]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      is_decision_pending: false,
      verdict: null,
      is_update_skipped: true,
    });
  });

  it("records a dismissed note that the workspace was updated, by the run's start exactly as the workspace gave it", async () => {
    const { tracker, bodiesSent } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(LANDED)),
      [`POST ${DISMISSALS}`]: () =>
        jsonResponse({
          state: updateState({
            ...LANDED,
            run: run({ verdict: "UPDATED" }),
            allowed_actions: ["DISMISS_OUTCOME"],
          }),
        }),
    });
    expect(tracker.current().updates[AGENT].success_note_version).toBe(
      "minds-v0.4.1",
    );

    expect((await tracker.dismissNote(AGENT)).ok).toBe(true);

    expect(bodiesSent(DISMISSALS)).toEqual([
      { note_run_started_at: RUN_STARTED_AT },
    ]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      success_note_version: "",
      verdict: "UPDATED",
    });
    // The workspace would take no second dismissal of it, and is sent none.
    expect((await tracker.dismissNote(AGENT)).ok).toBe(true);
    expect(bodiesSent(DISMISSALS)).toHaveLength(1);
  });

  it("keeps the note showing when the workspace cannot be reached to dismiss it", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(LANDED)),
      [`POST ${DISMISSALS}`]: NEVER_REACHED,
    });

    expect(await tracker.dismissNote(AGENT)).toMatchObject({
      ok: false,
      status: 502,
      body: {
        error:
          "Couldn't reach this workspace to put this away. Make sure it's running, then try again.",
        detail: "connection refused",
        code: "DISMISS_UNREACHED",
      },
    });
    expect(tracker.current().updates[AGENT].success_note_version).toBe(
      "minds-v0.4.1",
    );
  });

  const START_FAILURE = {
    attempt_id: "try-7",
    code: "CREATE_FAILED",
    detail: "The chat app said no.",
  };

  it.each([
    ["a run that ended", STUCK, { outcome_run_started_at: RUN_STARTED_AT }],
    [
      "a run that stalled",
      { activity: "STALLED", run: run(), allowed_actions: EVERY_ACTION },
      { outcome_run_started_at: RUN_STARTED_AT },
    ],
    [
      "a start that made no chat",
      { start_failure: START_FAILURE, allowed_actions: EVERY_ACTION },
      { start_failure_attempt_id: "try-7" },
    ],
    [
      "a start that made no chat over the outcome of the run before it",
      { ...STUCK, start_failure: START_FAILURE },
      {
        start_failure_attempt_id: "try-7",
        outcome_run_started_at: RUN_STARTED_AT,
      },
    ],
  ])(
    "records the dismissal of %s in the workspace, in one request that names it",
    async (_name, state, body) => {
      const { tracker, bodiesSent } = await readOnce({
        [`GET ${UPDATE}`]: () => jsonResponse(updateState(state)),
        [`POST ${DISMISSALS}`]: () => jsonResponse({ state: updateState() }),
      });

      expect((await tracker.dismissOutcome(AGENT)).ok).toBe(true);

      expect(bodiesSent(DISMISSALS)).toEqual([body]);
      expect(tracker.current().updates[AGENT]).toMatchObject({
        activity: "IDLE",
        verdict: null,
        dispatch_failure: "",
      });
    },
  );

  it("sends no dismissal of an outcome the workspace says it would not take", async () => {
    const { tracker, bodiesSent } = await readOnce({
      [`GET ${UPDATE}`]: () =>
        jsonResponse(updateState({ ...STUCK, allowed_actions: ["START"] })),
    });

    expect((await tracker.dismissOutcome(AGENT)).ok).toBe(true);

    expect(bodiesSent(DISMISSALS)).toEqual([]);
    expect(tracker.current().updates[AGENT].verdict).toBe("STUCK");
  });

  it("keeps an outcome showing when the workspace cannot be reached to dismiss it", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(STUCK)),
      [`POST ${DISMISSALS}`]: NEVER_REACHED,
    });
    expect(await tracker.dismissOutcome(AGENT)).toMatchObject({
      ok: false,
      status: 502,
      body: { code: "DISMISS_UNREACHED" },
    });
    expect(tracker.current().updates[AGENT].verdict).toBe("STUCK");
  });
});

describe("an action on every listed workspace", () => {
  const BULK_ACTIONS = [
    ["starts", "startEvery", START],
    ["schedules", "scheduleEvery", SCHEDULE],
  ] as const;

  /** Workspaces that say `stateOf` of their updates, whose start route takes
   * a start and whose schedule route arms. */
  function everyActionAnswered(
    stateOf: (workspaceId: string) => JsonObject = () => ({}),
  ): Record<string, Answer> {
    return {
      [`GET ${UPDATE}`]: (workspaceId) =>
        jsonResponse(updateState(stateOf(workspaceId))),
      [`POST ${START}`]: STARTING,
      [`PUT ${SCHEDULE}`]: ARMED,
    };
  }

  function workspacesSent(sent: readonly Sent[], route: string): string[] {
    return sent
      .filter((request) => request.path === route)
      .map((request) => request.workspaceId);
  }

  it.each(BULK_ACTIONS)(
    "%s only the listed workspaces that are read as behind, with no run under way and no decision waiting",
    async (_name, action, route) => {
      const unread = "agent-" + "1".repeat(8);
      const unreadable = "agent-" + "2".repeat(8);
      const running = "agent-" + "3".repeat(8);
      const patch = "agent-" + "4".repeat(8);
      const deciding = "agent-" + "5".repeat(8);
      const absentFromTheFacts = "agent-" + "6".repeat(8);
      const states: Record<string, JsonObject> = {
        [unreadable]: { installed_version: "" },
        [running]: { ...RUNNING, allowed_actions: EVERY_ACTION },
        [patch]: { installed_version: "minds-v0.4.0" },
        [deciding]: { ...DECIDING, allowed_actions: EVERY_ACTION },
      };
      const read = [AGENT, unreadable, running, patch, deciding];
      const { tracker, sent } = await readEach(
        read,
        everyActionAnswered((workspaceId) => states[workspaceId] ?? {}),
        { status: () => statusNaming("") },
      );
      tracker.setFacts(
        facts(Object.fromEntries([...read, unread].map((id) => [id, {}]))),
      );
      const rows = tracker.current().updates;
      expect(rows[AGENT].availability).toBe("OUT_OF_DATE");
      expect(rows[unread]).toBeUndefined();
      expect(rows[unreadable].availability).toBe("UNKNOWN");
      expect(rows[running].activity).toBe("RUNNING");
      expect(rows[patch].availability).toBe("PATCH_AVAILABLE");
      expect(rows[deciding].is_decision_pending).toBe(true);

      await tracker[action]([
        unread,
        unreadable,
        running,
        patch,
        deciding,
        absentFromTheFacts,
        AGENT,
      ]);

      expect(workspacesSent(sent, route)).toEqual([AGENT]);
    },
  );

  it.each(BULK_ACTIONS)(
    "%s a workspace missing a security fix however small the gap, and none behind by a patch alone",
    async (_name, action, route) => {
      const versions: Record<string, string> = {
        [AGENT]: "minds-v0.9.0-rc.1",
        [OTHER]: "minds-v0.9.1",
      };
      const { tracker, sent } = await readEach(
        [AGENT, OTHER],
        everyActionAnswered((workspaceId) => ({
          installed_version: versions[workspaceId],
          channel_version: { channel: "stable", template_ref: "minds-v0.9.2" },
        })),
      );
      const rows = tracker.current().updates;
      expect(rows[AGENT].availability).toBe("SECURITY_UPDATE");
      expect(rows[OTHER].availability).toBe("PATCH_AVAILABLE");

      await tracker[action]([OTHER, AGENT]);

      expect(workspacesSent(sent, route)).toEqual([AGENT]);
    },
  );

  it("starts every listed workspace that is behind, each with the one start", async () => {
    const { tracker, sent, started } = await readEach(
      [AGENT, OTHER],
      everyActionAnswered(),
    );

    await tracker.startEvery([AGENT, OTHER]);

    expect(workspacesSent(sent, START)).toEqual([AGENT, OTHER]);
    for (const workspaceId of [AGENT, OTHER])
      expect(tracker.current().updates[workspaceId].activity).toBe("STARTING");
    expect(started).toEqual([]);
  });

  it("goes on to the next listed workspace when starting one raised", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const { tracker, sent } = await readEach(
      [AGENT, OTHER],
      {
        ...everyActionAnswered(),
        [`POST ${START}`]: (workspaceId) => {
          if (workspaceId === AGENT) throw new Error("connection refused");
          return STARTING(workspaceId);
        },
      },
      {
        startWorkspace: async () => {
          throw new Error("the start did not come back");
        },
      },
    );

    await tracker.startEvery([AGENT, OTHER]);

    expect(workspacesSent(sent, START)).toEqual([AGENT, OTHER]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      dispatch_failure_detail: "the start did not come back",
      dispatch_failure_code: "DISPATCH_RAISED",
    });
    expect(tracker.current().updates[OTHER].activity).toBe("STARTING");
    // Nobody waits on a bulk start, so what it raised is said where a developer reads.
    expect(warn.mock.calls.map((call) => call.map(String).join(" "))).toEqual([
      `Starting the update of ${AGENT} raised: Error: the start did not come back`,
    ]);
    warn.mockRestore();
  });

  it("schedules every listed workspace that is behind", async () => {
    const { tracker, sent } = await readEach(
      [AGENT, OTHER],
      everyActionAnswered(),
    );

    await tracker.scheduleEvery([AGENT, OTHER]);

    expect(workspacesSent(sent, SCHEDULE)).toEqual([AGENT, OTHER]);
    for (const workspaceId of [AGENT, OTHER])
      expect(tracker.current().updates[workspaceId].is_scheduled).toBe(true);
  });

  it("leaves the version a scheduled workspace is pointed at alone when it schedules every workspace", async () => {
    const pointed = armed({ override_ref: "minds-v0.5.0" });
    const { tracker, bodiesSent } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState(pointed)),
      [`PUT ${SCHEDULE}`]: () => outcomeAnswer("ARMED", updateState(pointed)),
    });

    await tracker.scheduleEvery([AGENT]);

    expect(bodiesSent(SCHEDULE)).toEqual([
      { override_ref: "minds-v0.5.0", is_auto_armed: false },
    ]);
  });

  it.each([
    [
      "starts",
      "startEvery",
      START,
      "Couldn't reach this workspace to start the update. Try again in a moment.",
      "UNREACHABLE",
    ],
    [
      "schedules",
      "scheduleEvery",
      SCHEDULE,
      "Couldn't reach this workspace to schedule its update. Make sure it's running, then try again. It has to be running during the update window too.",
      "NOT_RUNNING",
    ],
  ] as const)(
    "says why on the row of a workspace it could not reach, and %s the rest",
    async (_name, action, route, sentence, code) => {
      const answers = everyActionAnswered();
      const method = route === START ? "POST" : "PUT";
      const answered = answers[`${method} ${route}`];
      const { tracker } = await readEach([AGENT, OTHER], {
        ...answers,
        [`${method} ${route}`]: (workspaceId) => {
          if (workspaceId === AGENT) throw new Error("connection refused");
          return answered(workspaceId);
        },
      });

      await tracker[action]([AGENT, OTHER]);

      expect(tracker.current().updates[AGENT]).toMatchObject({
        activity: "IDLE",
        is_scheduled: false,
        dispatch_failure: sentence,
        dispatch_failure_detail: "connection refused",
        dispatch_failure_code: code,
      });
      expect(tracker.current().updates[OTHER]).toMatchObject(
        action === "startEvery"
          ? { activity: "STARTING", dispatch_failure: "" }
          : { is_scheduled: true, dispatch_failure: "" },
      );
    },
  );

  it("says on the row why a workspace refused the schedule, with the refusal's code, until an arm lands", async () => {
    const detail =
      "This workspace has no cron program, so nothing in it could start a scheduled update.";
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`PUT ${SCHEDULE}`]: [
        () => outcomeAnswer("NO_CRON", updateState(), detail),
        ARMED,
      ],
    });

    await tracker.scheduleEvery([AGENT]);

    // The code is what the surfaces key the refusal's remedies and bug report on.
    expect(tracker.current().updates[AGENT]).toMatchObject({
      is_scheduled: false,
      dispatch_failure:
        "This workspace can't run scheduled updates. Update it now instead.",
      dispatch_failure_detail: detail,
      dispatch_failure_code: "NO_CRON",
    });

    await tracker.scheduleEvery([AGENT]);

    expect(tracker.current().updates[AGENT]).toMatchObject({
      is_scheduled: true,
      dispatch_failure: "",
    });
  });
});

describe("a workspace too new for this build", () => {
  const tooNew = () =>
    jsonResponse({
      schema: 1,
      template_ref: "minds-v9.0.0",
      operations: [],
      compatibility: 99,
    });

  it("is asked for its status and nothing else, and its row says why nothing is known of it", async () => {
    const { tracker, requests } = await readOnce({}, {}, { status: tooNew });
    expect(requests()).toEqual([]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      availability: "UNKNOWN",
      unknown_reason: "NEWER_WORKSPACE",
      current_version: "minds-v9.0.0",
      activity: "IDLE",
    });
  });

  it.each([
    [
      "at its five-minute read",
      (built: ReturnType<typeof harness>) => {
        built.clock.now += UPDATE_SWEEP_INTERVAL_MS;
        built.scheduled[0].tick();
      },
    ],
    [
      "when the window regains focus",
      (built: ReturnType<typeof harness>) => {
        built.clock.now += REFRESH_FLOOR_MS;
        built.tracker.refreshAll();
      },
    ],
  ])(
    "reads a workspace as it is again once its status reads as one this build knows, %s",
    async (_name, readAgain) => {
      let isTooNew = true;
      const built = await readOnce(
        { [`GET ${UPDATE}`]: () => jsonResponse(updateState()) },
        {},
        {
          status: () => (isTooNew ? tooNew() : statusNaming("minds-v0.3.12")),
        },
      );
      const { tracker, requests } = built;
      tracker.subscribe(() => undefined);
      expect(tracker.current().updates[AGENT].unknown_reason).toBe(
        "NEWER_WORKSPACE",
      );

      isTooNew = false;
      readAgain(built);
      await settle();

      expect(tracker.current().updates[AGENT]).toMatchObject({
        availability: "OUT_OF_DATE",
        unknown_reason: null,
        current_version: "minds-v0.3.12",
      });
      expect(requests()).toEqual([`GET ${UPDATE}`]);
    },
  );

  it("refuses a start, a schedule, a cancel and a skip with the sentence and the app's own update as the remedy", async () => {
    const { tracker, requests, started } = await readOnce(
      {},
      {},
      { status: tooNew },
    );
    const refusal = {
      ok: false,
      status: 409,
      body: {
        error: NEWER_WORKSPACE_SENTENCE,
        code: "NEWER_WORKSPACE",
        remedy: "UPDATE_APP",
      },
    };
    expect(await tracker.start(AGENT, "minds-v9.0.1")).toMatchObject(refusal);
    expect(await tracker.scheduleUpdate(AGENT, "minds-v9.0.1")).toMatchObject(
      refusal,
    );
    expect(await tracker.cancelSchedule(AGENT)).toMatchObject(refusal);
    // Not that it has read no version for its channel: nothing was read of it at all.
    expect(await tracker.skip(AGENT)).toMatchObject(refusal);
    expect(requests()).toEqual([]);
    expect(started).toEqual([]);
  });

  it.each([
    ["was running an update", RUNNING],
    ["waited on a decision", DECIDING],
  ])(
    "refuses a start and a schedule as too new, though it %s when it was last read",
    async (_name, said) => {
      let isTooNew = false;
      const { tracker, requests, started } = await readOnce(
        { [`GET ${UPDATE}`]: () => jsonResponse(updateState(said)) },
        {},
        {
          status: () => (isTooNew ? tooNew() : statusNaming("minds-v0.3.12")),
        },
      );
      isTooNew = true;
      await tracker.sweep(AGENT);

      const refusal = {
        ok: false,
        status: 409,
        body: { error: NEWER_WORKSPACE_SENTENCE, code: "NEWER_WORKSPACE" },
      };
      expect(await tracker.start(AGENT, "")).toMatchObject(refusal);
      expect(await tracker.scheduleUpdate(AGENT, "")).toMatchObject(refusal);
      expect(requests()).toEqual([`GET ${UPDATE}`]);
      expect(started).toEqual([]);
    },
  );

  it("has nothing to put away, and is sent nothing for a dismissal", async () => {
    const { tracker, sent } = await readOnce({}, {}, { status: tooNew });
    const statusReads = sent.length;

    // Its row shows no outcome and no note, so a dismissal is done as it is
    // for any row that shows none.
    expect((await tracker.dismissOutcome(AGENT)).ok).toBe(true);
    expect((await tracker.dismissNote(AGENT)).ok).toBe(true);

    expect(sent).toHaveLength(statusReads);
  });

  it("refuses to put away a run that was read before the workspace became too new", async () => {
    let isTooNew = false;
    const { tracker, requests } = await readOnce(
      { [`GET ${UPDATE}`]: () => jsonResponse(updateState(LANDED)) },
      {},
      {
        status: () => (isTooNew ? tooNew() : statusNaming("minds-v0.4.1")),
      },
    );
    expect(tracker.current().updates[AGENT].success_note_version).toBe(
      "minds-v0.4.1",
    );
    const changes = countingChanges(tracker);
    // A later update left it on a template this build is too old for.
    isTooNew = true;
    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      unknown_reason: "NEWER_WORKSPACE",
      success_note_version: "",
    });
    expect(changes()).toBe(1);

    const refusal = {
      ok: false,
      status: 409,
      body: { error: NEWER_WORKSPACE_SENTENCE, code: "NEWER_WORKSPACE" },
    };
    expect(await tracker.dismissNote(AGENT)).toMatchObject(refusal);
    expect(await tracker.dismissOutcome(AGENT)).toMatchObject(refusal);
    expect(requests()).toEqual([`GET ${UPDATE}`]);
  });

  it("is left out of an action on every listed workspace, though it read as behind before it became too new", async () => {
    // A status in a shape this build does not read names no version.
    const unreadable = () => jsonResponse({ schema: 2 });
    let isTooNew = false;
    const { tracker, requests, started } = await readOnce(
      { [`GET ${UPDATE}`]: () => jsonResponse(updateState()) },
      {},
      {
        status: () => (isTooNew ? unreadable() : statusNaming("minds-v0.3.12")),
      },
    );
    expect(tracker.current().updates[AGENT].availability).toBe("OUT_OF_DATE");
    isTooNew = true;
    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT].unknown_reason).toBe(
      "NEWER_WORKSPACE",
    );

    await tracker.startEvery([AGENT]);
    await tracker.scheduleEvery([AGENT]);

    expect(requests()).toEqual([`GET ${UPDATE}`]);
    expect(started).toEqual([]);
    // Nothing was claimed for it or recorded on the row it shows once this build knows it again.
    isTooNew = false;
    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      availability: "OUT_OF_DATE",
      activity: "IDLE",
      dispatch_failure: "",
    });
  });
});

describe("an action that this window's lapsed login kept from the workspace", () => {
  /** The carrier's own refusal of a window whose login with it has lapsed. */
  const refused = (): Response =>
    jsonResponse({ error: "Not authenticated" }, 401);
  const LAPSED: HarnessOptions = {
    carriersOwnAnswer: (response) =>
      response.status === 401 ? CARRIER_REFUSED_LOGIN : null,
  };
  // In the carrier's own shape, with no code: a page words it as any such
  // refusal, and offers what reconnects the window.
  const REFUSAL = {
    ok: false,
    status: 401,
    body: { error: "Not authenticated" },
    answeredBy: "backend",
  };

  it("answers a start as that refusal, starts no machine and records nothing on the row", async () => {
    const { tracker, bodiesSent, started } = await readOnce(
      {
        [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
        [`POST ${START}`]: refused,
      },
      {},
      LAPSED,
    );

    expect(await tracker.start(AGENT, "")).toEqual(REFUSAL);

    expect(started).toEqual([]);
    expect(bodiesSent(START)).toHaveLength(1);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      dispatch_failure: "",
    });
  });

  it.each([
    [
      "a schedule",
      `PUT ${SCHEDULE}`,
      (tracker: WorkspaceUpdateTracker) => tracker.scheduleUpdate(AGENT, ""),
    ],
    [
      "a cancelled schedule",
      `DELETE ${SCHEDULE}`,
      (tracker: WorkspaceUpdateTracker) => tracker.cancelSchedule(AGENT),
    ],
    [
      "a skip",
      `POST ${SKIP}`,
      (tracker: WorkspaceUpdateTracker) => tracker.skip(AGENT),
    ],
    [
      "a dismissal",
      `POST ${DISMISSALS}`,
      (tracker: WorkspaceUpdateTracker) => tracker.dismissOutcome(AGENT),
    ],
  ])("answers %s as that refusal", async (_name, route, act) => {
    const { tracker, requests } = await readOnce(
      {
        [`GET ${UPDATE}`]: () =>
          jsonResponse(
            updateState({
              ...STUCK,
              ...armed(),
              allowed_actions: EVERY_ACTION,
            }),
          ),
        [route]: refused,
      },
      {},
      LAPSED,
    );

    expect(await act(tracker)).toEqual(REFUSAL);

    expect(requests()).toEqual([`GET ${UPDATE}`, route]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      verdict: "STUCK",
      is_scheduled: true,
      is_update_skipped: false,
      dispatch_failure: "",
    });
  });

  it("refuses an action on every listed workspace whole, from one status asked afresh", async () => {
    let isLapsed = false;
    const { tracker, statusesAsked, requests } = await readEach(
      [AGENT, OTHER],
      { [`GET ${UPDATE}`]: () => jsonResponse(updateState()) },
      {
        ...LAPSED,
        status: () => (isLapsed ? refused() : statusNaming("minds-v0.3.12")),
      },
    );
    expect(statusesAsked()).toEqual([AGENT, OTHER]);

    // The login stands: the action goes ahead.
    expect(await tracker.loginLapsedRefusal([AGENT, OTHER])).toBeNull();
    expect(statusesAsked()).toEqual([AGENT, OTHER, AGENT]);

    isLapsed = true;
    expect(await tracker.loginLapsedRefusal([AGENT, OTHER])).toEqual(REFUSAL);
    expect(statusesAsked()).toEqual([AGENT, OTHER, AGENT, AGENT]);

    // Nothing is asked for a list the action would act on none of.
    expect(await tracker.loginLapsedRefusal(["agent-unknown"])).toBeNull();
    expect(statusesAsked()).toHaveLength(4);
    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);
  });

  it("records nothing on the row of a workspace a bulk action could not reach for it", async () => {
    const { tracker, started } = await readOnce(
      {
        [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
        [`POST ${START}`]: refused,
        [`PUT ${SCHEDULE}`]: refused,
      },
      {},
      LAPSED,
    );

    await tracker.startEvery([AGENT]);
    await tracker.scheduleEvery([AGENT]);

    expect(started).toEqual([]);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      is_scheduled: false,
      dispatch_failure: "",
    });
  });
});

describe("a workspace's own update window", () => {
  const rowHolding = async (own: JsonObject) =>
    (
      await readOnce({
        [`GET ${UPDATE}`]: () =>
          jsonResponse(updateState({ settings: { ...SETTINGS, ...own } })),
      })
    ).tracker.current().updates[AGENT];

  it("is the row's window and its override when the workspace holds hours of its own", async () => {
    const row = await rowHolding({
      is_auto_update_enabled_here: true,
      window_start_hour_here: 21,
      window_end_hour_here: 23,
    });

    expect(row.update_window).toBe("9:00 PM-11:00 PM");
    expect(row.auto_update_override).toEqual({
      mode: "custom_window",
      window_start_hour: 21,
      window_end_hour: 23,
    });
    expect(row.is_auto_update_enabled).toBe(true);
  });

  it("is the account's for a workspace that answers for itself and holds no hours", async () => {
    const row = await rowHolding({ is_auto_update_enabled_here: true });

    expect(row.update_window).toBe("2:00 AM-5:00 AM");
    expect(row.auto_update_override).toEqual({
      mode: "custom_window",
      window_start_hour: 2,
      window_end_hour: 5,
    });
  });

  it("is no override for a workspace that follows its account on whether to update", async () => {
    const row = await rowHolding({
      window_start_hour_here: 21,
      window_end_hour_here: 23,
    });

    // The hours still win over the account's, whoever set them.
    expect(row.update_window).toBe("9:00 PM-11:00 PM");
    expect(row.auto_update_override).toBeNull();
  });
});

/** The status of a workspace that serves the update routes and the backup read. */
const servingBackups = (): Response =>
  jsonResponse({
    schema: 1,
    template_ref: "minds-v0.3.12",
    operations: [...EVERY_OPERATION, "backups.read"],
  });

const NO_ROOM: BackupStorageSupply = {
  outcome: "NO_ROOM",
  detail: "The account's plan has no room.",
};

const INITIALIZING = backupState({
  is_configured: false,
  credentials_digest: "",
  setup: { state: "INITIALIZING", finished_at: null },
});

/** A tracker over one listened-to workspace that serves its backup state,
 * read once. `backups` answers each read of that state in turn. */
async function readBackups(
  backups: BackupState[],
  options: HarnessOptions = {},
  known: Partial<UiWorkspaceUpdateFacts> = {},
) {
  const built = harness(
    {
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`GET ${BACKUPS}`]: backups.map((state) => () => jsonResponse(state)),
    },
    { status: servingBackups, ...options },
  );
  built.tracker.subscribe(() => undefined);
  built.tracker.setFacts(facts({ [AGENT]: known }));
  await settle();
  return built;
}

/** The scheduled waits of `milliseconds`. */
function waitsOf(
  scheduled: readonly { tick: () => void; milliseconds: number }[],
  milliseconds: number,
) {
  return scheduled.filter((wait) => wait.milliseconds === milliseconds);
}

describe("what a window reads of a workspace's backups", () => {
  it("is read with the workspace's update state, and kept", async () => {
    const { tracker, requests } = await readBackups([backupState()]);

    expect(requests()).toEqual([`GET ${UPDATE}`, `GET ${BACKUPS}`]);
    expect(tracker.backupsOf(AGENT)).toEqual({
      state: backupState(),
      isCurrent: true,
      storageSupplyFailure: null,
    });
  });

  it("is nothing for a workspace on a template from before it set up its own backups", async () => {
    const { tracker, requests } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
    });

    expect(tracker.backupsOf(AGENT)).toBeNull();
    expect(tracker.backupsOf(OTHER)).toBeNull();
    expect(requests()).toEqual([`GET ${UPDATE}`]);
  });

  it("says whether the workspace has backups, over what its account of its updates and the platform's own source say", async () => {
    const built = harness(
      {
        [`GET ${UPDATE}`]: () =>
          jsonResponse(updateState({ is_backup_configured: true })),
        [`GET ${BACKUPS}`]: () =>
          jsonResponse(backupState({ is_configured: false })),
      },
      { status: servingBackups },
    );
    built.tracker.setFacts(facts({ [AGENT]: { is_backup_configured: true } }));
    await built.tracker.sweep(AGENT);

    expect(built.tracker.current().updates[AGENT].is_backup_configured).toBe(
      false,
    );
  });

  it("takes the account of its updates' word on its backups, over the platform's own source, for a workspace that serves no backup read", async () => {
    const { tracker } = await readOnce(
      {
        [`GET ${UPDATE}`]: () =>
          jsonResponse(updateState({ is_backup_configured: true })),
      },
      { is_backup_configured: false },
    );

    expect(tracker.current().updates[AGENT].is_backup_configured).toBe(true);
  });

  it("tells its listeners when what it read of the backups moved, and not when it did not", async () => {
    const { tracker, clock } = await readBackups([
      backupState(),
      backupState(),
      INITIALIZING,
    ]);
    const changes = countingChanges(tracker);

    clock.now += REFRESH_FLOOR_MS;
    tracker.refreshAll();
    await settle();
    const afterTheSame = changes();
    clock.now += REFRESH_FLOOR_MS;
    tracker.refreshAll();
    await settle();

    expect(afterTheSame).toBe(0);
    expect(tracker.backupsOf(AGENT)?.state).toEqual(INITIALIZING);
    expect(changes()).toBe(1);
  });

  it("keeps what it last read while the workspace does not answer, as a reading that is not current", async () => {
    const built = harness(
      {
        [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
        [`GET ${BACKUPS}`]: [
          () => jsonResponse(backupState()),
          () => new Response("down", { status: 502 }),
          () => new Response("down", { status: 502 }),
          () => jsonResponse(backupState()),
        ],
      },
      { status: servingBackups },
    );
    built.tracker.setFacts(facts({ [AGENT]: {} }));
    await built.tracker.sweep(AGENT);
    const changes = countingChanges(built.tracker);

    await built.tracker.sweep(AGENT);
    const unanswered = built.tracker.backupsOf(AGENT);
    const afterTheFirstSilence = changes();
    await built.tracker.sweep(AGENT);
    const afterTheSecondSilence = changes();
    await built.tracker.sweep(AGENT);

    expect(unanswered).toEqual({
      state: backupState(),
      isCurrent: false,
      storageSupplyFailure: null,
    });
    // A page is told when the reading stops being current, and when it is
    // current again, and not of a silence that goes on.
    expect(afterTheFirstSilence).toBe(1);
    expect(afterTheSecondSilence).toBe(1);
    expect(built.tracker.backupsOf(AGENT)?.isCurrent).toBe(true);
    expect(changes()).toBe(2);
  });
});

describe("supplying the storage of a workspace that awaits it", () => {
  it("is done without anyone asking, once for each time the workspace is read as awaiting", async () => {
    const { tracker, supplied } = await readBackups(
      [awaitingStorageState(), backupState(), awaitingStorageState()],
      { supplies: [{ outcome: "SUPPLIED", state: INITIALIZING }] },
    );

    expect(supplied).toEqual([AGENT]);
    // What the workspace answered the storage with is what is now known of it.
    expect(tracker.backupsOf(AGENT)).toEqual({
      state: INITIALIZING,
      isCurrent: true,
      storageSupplyFailure: null,
    });

    // Its setup ended with storage that works, which the store later refuses.
    await tracker.sweep(AGENT);
    await settle();
    expect(supplied).toEqual([AGENT]);
    await tracker.sweep(AGENT);
    await settle();
    expect(supplied).toEqual([AGENT, AGENT]);
  });

  it("is not asked for a workspace that holds storage, sets itself up, or awaits storage of the user's own", async () => {
    for (const state of [
      backupState(),
      INITIALIZING,
      { ...awaitingStorageState(), destination: "OWN_STORAGE" as const },
    ]) {
      const { supplied } = await readBackups([state], {
        supplies: [{ outcome: "NO_ACCOUNT" }],
      });

      expect(supplied).toEqual([]);
    }
  });

  it("says why the workspace still has none, and leaves it alone for five minutes before trying again", async () => {
    const { tracker, supplied, clock } = await readBackups(
      [awaitingStorageState()],
      { supplies: [NO_ROOM] },
    );
    expect(tracker.backupsOf(AGENT)?.storageSupplyFailure).toEqual(NO_ROOM);

    clock.now += STORAGE_SUPPLY_RETRY_AFTER_MS - 1;
    await tracker.sweep(AGENT);
    await settle();
    expect(supplied).toEqual([AGENT]);

    clock.now += 1;
    await tracker.sweep(AGENT);
    await settle();
    expect(supplied).toEqual([AGENT, AGENT]);
  });

  it("reads the workspace again when a read answered before it took its storage arrives after the supply", async () => {
    const supply = deferred<BackupStorageSupply>();
    const answeredBeforeTheStorage = deferred<Response>();
    const { tracker, requests } = harness(
      {
        [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
        [`GET ${BACKUPS}`]: [
          () => jsonResponse(awaitingStorageState()),
          () => answeredBeforeTheStorage.promise,
          () => jsonResponse(INITIALIZING),
        ],
      },
      { status: servingBackups, supplies: [supply.promise] },
    );
    tracker.subscribe(() => undefined);
    tracker.setFacts(facts({ [AGENT]: {} }));
    await settle();
    const reading = tracker.sweep(AGENT);
    await settle();

    supply.resolve({ outcome: "SUPPLIED", state: INITIALIZING });
    await settle();
    answeredBeforeTheStorage.resolve(jsonResponse(awaitingStorageState()));
    await reading;

    expect(tracker.backupsOf(AGENT)?.state).toEqual(INITIALIZING);
    expect(
      requests().filter((request) => request === `GET ${BACKUPS}`),
    ).toHaveLength(3);
  });

  it("leaves a workspace alone for five minutes when the storage it was supplied did not last through its setup", async () => {
    const { tracker, supplied, clock } = await readBackups(
      [awaitingStorageState(), awaitingStorageState()],
      { supplies: [{ outcome: "SUPPLIED", state: INITIALIZING }] },
    );
    expect(tracker.backupsOf(AGENT)?.state).toEqual(INITIALIZING);

    // The store refused the token, so the workspace awaits storage again.
    clock.now += STORAGE_SUPPLY_RETRY_AFTER_MS - 1;
    await tracker.sweep(AGENT);
    await settle();
    expect(supplied).toEqual([AGENT]);

    clock.now += 1;
    await tracker.sweep(AGENT);
    await settle();
    expect(supplied).toEqual([AGENT, AGENT]);
  });

  it("counts the five minutes from the end of an attempt, and begins no other while it waits out a lease", async () => {
    const attempt = deferred<BackupStorageSupply>();
    const { tracker, supplied, clock } = await readBackups(
      [awaitingStorageState()],
      { supplies: [attempt.promise, { outcome: "NO_ACCOUNT" }] },
    );
    expect(supplied).toEqual([AGENT]);

    clock.now += BACKUP_LEASE_WAIT_MAX_MS;
    await tracker.sweep(AGENT);
    await settle();
    expect(supplied).toEqual([AGENT]);

    const leaseHeld: BackupStorageSupply = {
      outcome: "LEASE_HELD",
      lease: null,
      detail: "The backup lease is held by restore.",
    };
    attempt.resolve(leaseHeld);
    await settle();
    expect(tracker.backupsOf(AGENT)?.storageSupplyFailure).toEqual(leaseHeld);

    clock.now += STORAGE_SUPPLY_RETRY_AFTER_MS - 1;
    await tracker.sweep(AGENT);
    await settle();
    expect(supplied).toEqual([AGENT]);

    clock.now += 1;
    await tracker.sweep(AGENT);
    await settle();
    expect(supplied).toEqual([AGENT, AGENT]);
  });

  it("reads the workspace again by itself as soon as the five minutes after a failed attempt are over", async () => {
    const attempt = deferred<BackupStorageSupply>();
    const { tracker, supplied, clock } = await readBackups(
      [awaitingStorageState()],
      { supplies: [attempt.promise, { outcome: "NO_ACCOUNT" }] },
    );
    const attemptLastedMs = 5_000;
    clock.now += attemptLastedMs;
    attempt.resolve(NO_ROOM);
    await settle();

    // When the sweep that began the attempt would next have come round.
    clock.now += UPDATE_SWEEP_INTERVAL_MS - attemptLastedMs;
    tracker.tick();
    await settle();
    expect(supplied).toEqual([AGENT]);

    clock.now += attemptLastedMs;
    tracker.tick();
    await settle();
    expect(supplied).toEqual([AGENT, AGENT]);
  });

  it("leaves a read that is due sooner than the five minutes after a failed attempt when it was due", async () => {
    // A workspace that has read no version for its channel is read again soon after.
    const { tracker, requests, clock } = harness(
      {
        [`GET ${UPDATE}`]: () =>
          jsonResponse(updateState({ channel_version: null })),
        [`GET ${BACKUPS}`]: () => jsonResponse(awaitingStorageState()),
      },
      { status: servingBackups, supplies: [NO_ROOM] },
    );
    tracker.subscribe(() => undefined);
    tracker.setFacts(facts({ [AGENT]: {} }));
    await settle();
    expect(tracker.backupsOf(AGENT)?.storageSupplyFailure).toEqual(NO_ROOM);
    const firstRead = [`GET ${UPDATE}`, `GET ${BACKUPS}`];
    expect(requests()).toEqual(firstRead);

    clock.now += SETTLING_SWEEP_DELAY_MS;
    tracker.tick();
    await settle();

    expect(requests()).toEqual([...firstRead, ...firstRead]);
  });

  it("begins no other supply while one is under way, whatever the workspace is read as meanwhile", async () => {
    const attempt = deferred<BackupStorageSupply>();
    const { tracker, supplied } = await readBackups(
      [awaitingStorageState(), backupState(), awaitingStorageState()],
      { supplies: [attempt.promise, { outcome: "NO_ACCOUNT" }] },
    );
    expect(supplied).toEqual([AGENT]);

    // Read as holding storage that works, and then as awaiting it again,
    // with the first attempt still on its way.
    await tracker.sweep(AGENT);
    await settle();
    await tracker.sweep(AGENT);
    await settle();

    expect(supplied).toEqual([AGENT]);
  });

  it("leaves a workspace alone for five minutes after a supply a page asked for left it without storage", async () => {
    const { tracker, supplied, clock } = await readBackups(
      [backupState(), awaitingStorageState()],
      { supplies: [NO_ROOM] },
    );
    const pageSupplies: string[] = [];
    const supplyForPage = tracker.countingSupplies(async (workspaceId) => {
      pageSupplies.push(workspaceId);
      return NO_ROOM;
    });

    // The page turned backups on, supplied, and has the workspace read again.
    expect(await supplyForPage(AGENT)).toEqual(NO_ROOM);
    tracker.refresh(AGENT);
    await settle();

    expect(pageSupplies).toEqual([AGENT]);
    expect(tracker.backupsOf(AGENT)).toEqual({
      state: awaitingStorageState(),
      isCurrent: true,
      storageSupplyFailure: NO_ROOM,
    });
    expect(supplied).toEqual([]);

    clock.now += STORAGE_SUPPLY_RETRY_AFTER_MS;
    await tracker.sweep(AGENT);
    await settle();
    expect(supplied).toEqual([AGENT]);
  });

  it("forgets why once the workspace no longer awaits storage", async () => {
    const { tracker } = await readBackups(
      [awaitingStorageState(), backupState()],
      { supplies: [{ outcome: "NO_ACCOUNT" }] },
    );
    expect(tracker.backupsOf(AGENT)?.storageSupplyFailure).toEqual({
      outcome: "NO_ACCOUNT",
    });

    await tracker.sweep(AGENT);

    expect(tracker.backupsOf(AGENT)).toEqual({
      state: backupState(),
      isCurrent: true,
      storageSupplyFailure: null,
    });
  });

  it("supplies nothing on a platform that gives no way to", async () => {
    const { tracker, supplied } = await readBackups([awaitingStorageState()]);

    expect(supplied).toEqual([]);
    expect(tracker.backupsOf(AGENT)?.storageSupplyFailure).toBeNull();
  });
});

describe("how current a window's reading is", () => {
  const READ = [`GET ${UPDATE}`, `GET ${BACKUPS}`];

  it("reads every workspace again when the window regains focus or becomes visible", async () => {
    const { tracker, requests, clock } = await readBackups([backupState()]);
    expect(requests()).toEqual(READ);

    clock.now += 60_000;
    tracker.refreshAll();
    await settle();

    expect(requests()).toEqual([...READ, ...READ]);
  });

  it("reads once for a window told twice at once that it has the user's attention", async () => {
    const { tracker, requests, clock } = await readBackups([backupState()]);

    clock.now += REFRESH_FLOOR_MS - 1;
    tracker.refreshAll();
    await settle();
    expect(requests()).toEqual(READ);

    clock.now += 1;
    tracker.refreshAll();
    tracker.refreshAll();
    await settle();
    expect(requests()).toEqual([...READ, ...READ]);
  });

  it("reads nothing for a page that is hidden, or that nothing listens to", async () => {
    const hidden = await readBackups([backupState()]);
    hidden.clock.now += 60_000;
    hidden.clock.isVisible = false;
    hidden.tracker.refreshAll();
    await settle();
    expect(hidden.requests()).toEqual(READ);

    const unheard = harness(
      { [`GET ${UPDATE}`]: () => jsonResponse(updateState()) },
      { status: servingBackups },
    );
    unheard.tracker.setFacts(facts({ [AGENT]: {} }));
    unheard.tracker.refreshAll();
    await settle();
    expect(unheard.requests()).toEqual([]);
  });

  it("reads a workspace again at once after the window acted on it", async () => {
    const { tracker, requests } = await readBackups([
      backupState(),
      INITIALIZING,
    ]);

    tracker.refresh(AGENT);
    await settle();

    expect(requests()).toEqual([...READ, ...READ]);
    expect(tracker.backupsOf(AGENT)?.state).toEqual(INITIALIZING);
  });

  it("reads the workspace whose settings page is open every thirty seconds, and no other", async () => {
    const { tracker, requests, clock, scheduled, sent } = await readBackups([
      backupState(),
    ]);
    tracker.setFacts(facts({ [AGENT]: {}, [OTHER]: {} }));
    await settle();
    const before = requests().length;
    expect(waitsOf(scheduled, CLOSE_READ_INTERVAL_MS)).toEqual([]);

    const stopWatching = tracker.watch(AGENT);
    const [wait] = waitsOf(scheduled, CLOSE_READ_INTERVAL_MS);
    clock.now += CLOSE_READ_INTERVAL_MS;
    wait.tick();
    await settle();

    expect(requests().slice(before)).toEqual(READ);
    expect(sent.at(-1)?.workspaceId).toBe(AGENT);
    // The next read is thirty seconds on, for as long as the page is open.
    expect(waitsOf(scheduled, CLOSE_READ_INTERVAL_MS)).toHaveLength(1);

    stopWatching();
    expect(waitsOf(scheduled, CLOSE_READ_INTERVAL_MS)).toEqual([]);
  });

  it("goes on watching a workspace until every page that watches it has gone", async () => {
    const { tracker, scheduled } = await readBackups([backupState()]);
    const stopFirst = tracker.watch(AGENT);
    const stopSecond = tracker.watch(AGENT);

    stopFirst();
    stopFirst();
    expect(waitsOf(scheduled, CLOSE_READ_INTERVAL_MS)).toHaveLength(1);

    stopSecond();
    expect(waitsOf(scheduled, CLOSE_READ_INTERVAL_MS)).toEqual([]);
  });

  it("does not read a watched workspace while the page is hidden", async () => {
    const { tracker, requests, clock, scheduled } = await readBackups([
      backupState(),
    ]);
    tracker.watch(AGENT);
    clock.isVisible = false;
    clock.now += CLOSE_READ_INTERVAL_MS;
    waitsOf(scheduled, CLOSE_READ_INTERVAL_MS)[0].tick();
    await settle();

    expect(requests()).toEqual(READ);
    expect(waitsOf(scheduled, CLOSE_READ_INTERVAL_MS)).toHaveLength(1);
  });

  it("reads a workspace that is setting up its backups every thirty seconds until the setup has ended", async () => {
    const { tracker, requests, clock, scheduled } = await readBackups([
      INITIALIZING,
      backupState(),
    ]);
    const [wait] = waitsOf(scheduled, CLOSE_READ_INTERVAL_MS);
    expect(wait).toBeDefined();

    clock.now += CLOSE_READ_INTERVAL_MS;
    wait.tick();
    await settle();

    expect(requests()).toEqual([...READ, ...READ]);
    expect(tracker.backupsOf(AGENT)?.state.setup.state).toBe("READY");
    expect(waitsOf(scheduled, CLOSE_READ_INTERVAL_MS)).toEqual([]);
  });

  it("reads a workspace that is taking a backup every thirty seconds until the backup has ended", async () => {
    const backingUp = backupState({
      runs: {
        state: "RUNNING",
        last_success_at: 1_700_000_000,
        last_failure_at: null,
        failure_detail: "",
      },
    });
    const failed = backupState({
      runs: {
        state: "FAILING",
        last_success_at: 1_700_000_000,
        last_failure_at: 1_700_003_600,
        failure_detail: "the store refused the upload",
      },
    });
    const { tracker, requests, clock, scheduled } = await readBackups([
      backingUp,
      failed,
    ]);
    const [wait] = waitsOf(scheduled, CLOSE_READ_INTERVAL_MS);
    expect(wait).toBeDefined();

    clock.now += CLOSE_READ_INTERVAL_MS;
    wait.tick();
    await settle();

    expect(requests()).toEqual([...READ, ...READ]);
    expect(tracker.backupsOf(AGENT)?.state.runs?.state).toBe("FAILING");
    expect(waitsOf(scheduled, CLOSE_READ_INTERVAL_MS)).toEqual([]);
  });

  it("stops reading a workspace closely once it no longer answers what its setup is doing", async () => {
    const built = harness(
      {
        [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
        [`GET ${BACKUPS}`]: [
          () => jsonResponse(INITIALIZING),
          () => new Response("down", { status: 502 }),
        ],
      },
      { status: servingBackups },
    );
    built.tracker.subscribe(() => undefined);
    built.tracker.setFacts(facts({ [AGENT]: {} }));
    await settle();
    built.clock.now += CLOSE_READ_INTERVAL_MS;
    waitsOf(built.scheduled, CLOSE_READ_INTERVAL_MS)[0].tick();
    await settle();

    // What it last said is kept, and it is left to the five-minute sweep.
    expect(built.tracker.backupsOf(AGENT)?.state).toEqual(INITIALIZING);
    expect(waitsOf(built.scheduled, CLOSE_READ_INTERVAL_MS)).toEqual([]);
  });

  it("leaves a workspace nobody watches to the five-minute sweep", async () => {
    const { tracker, requests, clock, scheduled } = await readBackups([
      backupState(),
    ]);
    const tick = () => waitsOf(scheduled, UPDATE_POLL_INTERVAL_MS)[0].tick();

    clock.now += UPDATE_SWEEP_INTERVAL_MS - 1;
    tick();
    await settle();
    expect(requests()).toEqual(READ);

    clock.now += 1;
    tick();
    await settle();
    expect(requests()).toEqual([...READ, ...READ]);
    expect(tracker.backupsOf(AGENT)).not.toBeNull();
  });
});

describe("a workspace that left the facts while it was being asked, and came back", () => {
  /** The workspace is gone and then listed again, as one this tracker has yet to read. */
  function leaveAndComeBack(tracker: WorkspaceUpdateTracker): void {
    tracker.setFacts(facts({}));
    tracker.setFacts(facts({ [AGENT]: {} }));
  }

  it("does nothing a read of it asks for once the read answers", async () => {
    const read = deferred<Response>();
    const { tracker, written, supplied } = harness(
      {
        [`GET ${UPDATE}`]: () => read.promise,
        [`GET ${BACKUPS}`]: () => jsonResponse(awaitingStorageState()),
      },
      { status: servingBackups, supplies: [{ outcome: "NO_ACCOUNT" }] },
    );
    tracker.setFacts(facts({ [AGENT]: {} }));
    const reading = tracker.sweep(AGENT);

    leaveAndComeBack(tracker);
    // It holds no update settings and awaits storage, each of which a read acts on.
    read.resolve(
      jsonResponse(updateState({ settings: null, channel_version: null })),
    );
    await reading;
    await settle();

    expect(written).toEqual([]);
    expect(supplied).toEqual([]);
    expect(tracker.current().updates).toEqual({});
    expect(tracker.backupsOf(AGENT)).toBeNull();
  });

  it("keeps the run a poll of it saw off the row it is read into afresh", async () => {
    const polled = deferred<Response>();
    const { tracker, underWay } = await readOnce({
      [`GET ${UPDATE}`]: [
        () => jsonResponse(updateState(RUNNING)),
        () => polled.promise,
        () => jsonResponse(updateState({ as_of: 1 })),
      ],
    });
    expect(tracker.current().updates[AGENT].activity).toBe("RUNNING");
    const polling = tracker.poll(AGENT);

    leaveAndComeBack(tracker);
    polled.resolve(
      jsonResponse(
        updateState({
          activity: "RUNNING",
          run: run({ chat_agent_name: "update-another" }),
        }),
      ),
    );
    await polling;
    expect(tracker.current().updates).toEqual({});
    expect(underWay).toEqual([{ workspaceId: AGENT, chatAgentName: "update" }]);

    // Read afresh, it holds no earlier answer to set this one aside for.
    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      chat_agent_name: "",
    });
  });

  it("puts no failure of a start on the row it is read into afresh", async () => {
    const answer = deferred<Response>();
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`POST ${START}`]: () => answer.promise,
    });
    const starting = tracker.start(AGENT, "");

    leaveAndComeBack(tracker);
    answer.resolve(
      jsonResponse({ detail: "the start could not be recorded" }, 500),
    );

    expect(await starting).toMatchObject({
      ok: false,
      body: { code: "SPAWN_FAILED" },
    });
    expect(tracker.current().updates).toEqual({});

    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      activity: "IDLE",
      dispatch_failure: "",
    });
  });

  it("puts no refusal of a bulk schedule on the row it is read into afresh", async () => {
    const refusal = deferred<Response>();
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
      [`PUT ${SCHEDULE}`]: () => refusal.promise,
    });
    const scheduling = tracker.scheduleEvery([AGENT]);

    leaveAndComeBack(tracker);
    refusal.resolve(jsonResponse({ detail: "No cron." }, 500));
    await scheduling;

    expect(tracker.current().updates).toEqual({});

    // Read afresh, the row says nothing of the refusal the one that left was given.
    await tracker.sweep(AGENT);
    expect(tracker.current().updates[AGENT].dispatch_failure).toBe("");
  });

  it("says nothing of a supply of its storage once the supply ends", async () => {
    const supply = deferred<BackupStorageSupply>();
    const { tracker, supplied, clock } = await readBackups(
      [awaitingStorageState()],
      { supplies: [supply.promise] },
    );
    expect(supplied).toEqual([AGENT]);
    const changes = countingChanges(tracker);

    // Hidden, so that coming back does not read it again.
    clock.isVisible = false;
    leaveAndComeBack(tracker);
    supply.resolve({ outcome: "NO_ACCOUNT" });
    await settle();

    expect(changes()).toBe(0);
    expect(tracker.backupsOf(AGENT)).toBeNull();
  });
});

/** One workspace's machine as the machine client reaches it: what it
 * answers a test moves, and each ask of it is recorded. */
function standInMachine(operations: string[] = ["snapshot", "update"]) {
  const refused = <T>(code: string, status = 502): ClientResult<T> => ({
    ok: false,
    status,
    body: { code, error: `A plain sentence about ${code}.`, detail: null },
    answeredBy: "upstream",
  });
  const answered = <T>(body: T): ClientResult<T> => ({
    ok: true,
    status: 200,
    body,
  });
  const status: DoorwayStatus = {
    doorway_version: "0.2.0",
    package_version: "0.2.0",
    latchkey_version: "3.27.0",
    generation: 2,
    role: "machine",
    operations,
    catalog_version: null,
    agent_listener: { state: "SERVING", reason: null },
    signed_listener: { state: "CLOSED" },
    credential_store: "READABLE",
    plugins: [],
  };
  const held: {
    status: ClientResult<DoorwayStatus>;
    update: ClientResult<MachineUpdate> | Promise<ClientResult<MachineUpdate>>;
  } = { status: answered(status), update: answered(machineUpdate()) };
  const asked: string[] = [];
  const source: MachineUpdateSource = {
    doorway: {
      keptStatus: async (workspaceId) => {
        asked.push(`status ${workspaceId}`);
        return held.status;
      },
    },
    update: {
      read: async (workspaceId) => {
        asked.push(`update ${workspaceId}`);
        return held.update;
      },
    },
  };
  return {
    source,
    asked,
    held,
    holds: (update: MachineUpdate): void => {
      held.update = answered(update);
    },
    names: (named: string[]): void => {
      held.status = answered({ ...status, operations: named });
    },
    refused,
  };
}

/** The tracker with `AGENT` tracked, over `machine`, and both read once. */
async function readWithMachine(machine: ReturnType<typeof standInMachine>) {
  const built = await readOnce(
    { [`GET ${UPDATE}`]: () => jsonResponse(updateState()) },
    {},
    { machine: machine.source },
  );
  await settle();
  return built;
}

describe("what a workspace's machine says of its own software", () => {
  const BOTH = [`status ${AGENT}`, `update ${AGENT}`];
  const WENT_BACK = machineUpdate({
    last_run: machineUpdateRun({
      outcome: "ROLLED_BACK",
      reason: "NOT_SERVING_AFTER_INSTALL",
      log_tail: "the update to 0.3.0 ended as ROLLED_BACK\n",
    }),
  });

  it("is read with the workspace's own row, and put beside it", async () => {
    const machine = standInMachine();
    const { tracker } = await readWithMachine(machine);

    expect(machine.asked).toEqual(BOTH);
    expect(tracker.current().updates[AGENT]).toMatchObject({
      current_version: "minds-v0.3.12",
      machine: {
        installed_version: "0.2.0",
        activity: "IDLE",
        last_outcome: null,
        last_reason: null,
        last_log_tail: "",
      },
    });
  });

  it("names how the machine's last update ended, with the end of what it printed", async () => {
    const machine = standInMachine();
    machine.holds(WENT_BACK);
    const { tracker } = await readWithMachine(machine);

    expect(tracker.current().updates[AGENT].machine).toEqual({
      installed_version: "0.2.0",
      activity: "IDLE",
      last_outcome: "ROLLED_BACK",
      last_reason: "NOT_SERVING_AFTER_INSTALL",
      last_log_tail: "the update to 0.3.0 ended as ROLLED_BACK\n",
    });
  });

  it("names no outcome while an update of the machine is under way", async () => {
    const machine = standInMachine();
    machine.holds(
      machineUpdate({
        activity: "INSTALLING",
        last_run: machineUpdateRun({ finished_at: null, outcome: null }),
      }),
    );
    const { tracker } = await readWithMachine(machine);

    expect(tracker.current().updates[AGENT].machine).toMatchObject({
      activity: "INSTALLING",
      last_outcome: null,
    });
  });

  it("is not read for a workspace whose doorway names no update", async () => {
    const machine = standInMachine(["snapshot", "catalog"]);
    const { tracker } = await readWithMachine(machine);

    expect(machine.asked).toEqual([`status ${AGENT}`]);
    expect(tracker.current().updates[AGENT].machine).toBeNull();
  });

  it("is not read for a workspace whose machine runs no doorway", async () => {
    const machine = standInMachine();
    machine.held.status = machine.refused("NO_DOORWAY", 409);
    const { tracker } = await readWithMachine(machine);

    expect(machine.asked).toEqual([`status ${AGENT}`]);
    expect(tracker.current().updates[AGENT].machine).toBeNull();
  });

  it("is not read for a workspace whose row is handed over", async () => {
    const machine = standInMachine();
    const { tracker } = harness({}, { machine: machine.source });
    tracker.subscribe(() => undefined);
    tracker.setFacts(
      facts({ [AGENT]: { row_state: handedOver(updateState()) } }),
    );
    await settle();

    expect(machine.asked).toEqual([]);
    expect(tracker.current().updates[AGENT].machine).toBeNull();
  });

  it("is not read for a workspace too new for this build", async () => {
    const machine = standInMachine();
    const { tracker } = await readOnce(
      {},
      {},
      {
        machine: machine.source,
        status: () =>
          jsonResponse({
            schema: 1,
            template_ref: "minds-v9.0.0",
            operations: [],
            compatibility: 99,
          }),
      },
    );
    await settle();

    expect(machine.asked).toEqual([]);
    expect(tracker.current().updates[AGENT].machine).toBeNull();
  });

  it("is not read while the page is hidden", async () => {
    const machine = standInMachine();
    const built = harness(
      { [`GET ${UPDATE}`]: () => jsonResponse(updateState()) },
      { machine: machine.source },
    );
    built.tracker.setFacts(facts({ [AGENT]: {} }));
    built.clock.isVisible = false;

    // The read that follows an action on the workspace, which is made either way.
    await built.tracker.sweep(AGENT);
    await settle();

    expect(built.requests()).toEqual([`GET ${UPDATE}`]);
    expect(machine.asked).toEqual([]);
  });

  it("is read again with each read of everything of its workspace, and at no other moment", async () => {
    const machine = standInMachine();
    const built = harness(
      { [`GET ${UPDATE}`]: () => jsonResponse(updateState(RUNNING)) },
      { machine: machine.source },
    );
    built.tracker.subscribe(() => undefined);
    built.tracker.setFacts(facts({ [AGENT]: {} }));
    await settle();
    expect(machine.asked).toEqual(BOTH);
    // Nothing waits on the machine: the one wait is the tracker's own.
    expect(built.scheduled.map((wait) => wait.milliseconds)).toEqual([
      UPDATE_POLL_INTERVAL_MS,
    ]);

    // The workspace is asked about the update it says is running, and its machine is not.
    built.clock.now += UPDATE_POLL_INTERVAL_MS;
    built.scheduled[0].tick();
    await settle();
    expect(built.requests()).toEqual([`GET ${UPDATE}`, `GET ${UPDATE}`]);
    expect(machine.asked).toEqual(BOTH);

    built.clock.now += UPDATE_SWEEP_INTERVAL_MS;
    built.scheduled[0].tick();
    await settle();
    expect(machine.asked).toEqual([...BOTH, ...BOTH]);
  });

  it("tells its listeners when what the machine says moves, and not when it says the same again", async () => {
    const machine = standInMachine();
    const { tracker } = await readWithMachine(machine);
    const changes = countingChanges(tracker);

    await tracker.sweep(AGENT);
    await settle();
    const changesOfTheSame = changes();
    expect(changesOfTheSame).toBe(0);

    machine.holds(WENT_BACK);
    await tracker.sweep(AGENT);
    await settle();

    expect(changes()).toBe(changesOfTheSame + 1);
    expect(tracker.current().updates[AGENT].machine?.last_outcome).toBe(
      "ROLLED_BACK",
    );
  });

  it("drops the line of an update that did not apply once a later one applied", async () => {
    const machine = standInMachine();
    machine.holds(WENT_BACK);
    const { tracker } = await readWithMachine(machine);

    machine.holds(
      machineUpdate({
        installed_version: "0.3.0",
        last_run: machineUpdateRun(),
      }),
    );
    await tracker.sweep(AGENT);
    await settle();

    expect(tracker.current().updates[AGENT].machine).toMatchObject({
      installed_version: "0.3.0",
      last_outcome: "UPDATED",
    });
  });

  it.each([
    [
      "does not answer the read",
      (machine: ReturnType<typeof standInMachine>) => {
        machine.held.update = machine.refused("MACHINE_NOT_REACHED");
      },
    ],
    [
      "cannot be asked for its status",
      (machine: ReturnType<typeof standInMachine>) => {
        machine.held.status = machine.refused("UPSTREAM_UNREACHABLE");
      },
    ],
  ])("keeps what a machine last said when it %s", async (_what, lose) => {
    const machine = standInMachine();
    machine.holds(WENT_BACK);
    const { tracker } = await readWithMachine(machine);
    const changes = countingChanges(tracker);
    const changesBefore = changes();

    lose(machine);
    await tracker.sweep(AGENT);
    await settle();

    expect(tracker.current().updates[AGENT].machine).toMatchObject({
      installed_version: "0.2.0",
      last_outcome: "ROLLED_BACK",
    });
    expect(changes()).toBe(changesBefore);
  });

  it("says nothing more of a machine whose doorway comes to name no update", async () => {
    const machine = standInMachine();
    const { tracker } = await readWithMachine(machine);
    expect(tracker.current().updates[AGENT].machine).not.toBeNull();

    machine.names(["snapshot"]);
    await tracker.sweep(AGENT);
    await settle();

    expect(tracker.current().updates[AGENT].machine).toBeNull();
  });

  it("does not hold the workspace's own row back for a machine that has not answered, nor ask it twice at once", async () => {
    const machine = standInMachine();
    const answer = deferred<ClientResult<MachineUpdate>>();
    machine.held.update = answer.promise;
    const { tracker } = await readWithMachine(machine);

    expect(tracker.current().updates[AGENT]).toMatchObject({
      current_version: "minds-v0.3.12",
      machine: null,
    });
    await tracker.sweep(AGENT);
    await settle();
    expect(machine.asked).toEqual(BOTH);

    answer.resolve({ ok: true, status: 200, body: machineUpdate() });
    await settle();
    expect(tracker.current().updates[AGENT].machine).toMatchObject({
      installed_version: "0.2.0",
    });
  });

  it("keeps nothing of a machine whose workspace left the facts while it was being read", async () => {
    const machine = standInMachine();
    const answer = deferred<ClientResult<MachineUpdate>>();
    machine.held.update = answer.promise;
    const { tracker } = await readWithMachine(machine);

    tracker.setFacts(facts({}));
    tracker.setFacts(facts({ [AGENT]: {} }));
    const changes = countingChanges(tracker);
    answer.resolve({ ok: true, status: 200, body: machineUpdate() });
    await settle();

    expect(changes()).toBe(0);
    expect(tracker.current().updates).toEqual({});
  });

  it("reads no machine when it is given no machine client", async () => {
    const { tracker } = await readOnce({
      [`GET ${UPDATE}`]: () => jsonResponse(updateState()),
    });
    await settle();

    expect(tracker.current().updates[AGENT].machine).toBeNull();
  });
});
