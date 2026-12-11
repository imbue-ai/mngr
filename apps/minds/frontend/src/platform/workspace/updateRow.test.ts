import { describe, expect, it } from "vitest";
import versionCases from "../../../update-version-cases.json";
import type { JsonObject } from "../result";
import {
  IN_FLIGHT_ACTIVITIES,
  isMindsVersionBefore,
  parseMindsVersion,
  parseUpdateState,
  RELEASE_CHANNELS,
  UPDATE_ACTIVITIES,
} from "./updateRecords";
import type {
  ReleaseChannel,
  UpdateDispatchFailure,
  UpdateState,
} from "./updateRecords";
import {
  composeUpdateRow,
  deriveUpdateDetection,
  isBelowInPlaceUpdateFloor,
  OLDEST_IN_PLACE_UPDATABLE_VERSION,
  SECURITY_FLOOR_VERSION,
  shownUpdateActivity,
  START_FAILED_CODE,
  START_FAILED_SENTENCE,
  updateRowOf,
} from "./updateRow";
import type { UpdateRowExtras, UpdateRowParts } from "./updateRow";
import {
  updateRunDocument,
  updateScheduleDocument,
  updateStateDocument,
} from "./updateState.testing";

const RUN_STARTED_AT = 1_799_999_000;

/** One row of update-version-cases.json, which the desktop's backend runs
 * through its own detection (update_version_cases_test.py). */
interface DetectionCase {
  workspace_ref: string | null;
  ceiling_ref: string | null;
  availability: Record<ReleaseChannel, string>;
  unknown_reason: string | null;
}

/** A workspace's account of its updates, as a client reads the document. */
function account(overrides: JsonObject = {}): UpdateState {
  const state = parseUpdateState(updateStateDocument(overrides));
  if (state === null) throw new Error("should read as an account of updates");
  return state;
}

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

/** What the row of a workspace that is behind and was just read is composed from. */
function parts(overrides: Partial<UpdateRowParts> = {}): UpdateRowParts {
  return {
    state: account(),
    detection: {
      availability: "OUT_OF_DATE",
      unknown_reason: null,
      current_version: "minds-v0.3.12",
      supported_version: "minds-v0.4.1",
    },
    isCurrent: true,
    pendingStartTarget: null,
    isApplying: false,
    failure: null,
    ...overrides,
  };
}

/** The parts of a workspace whose account says `overrides`. */
function saying(
  overrides: JsonObject,
  known: Partial<UpdateRowParts> = {},
): UpdateRowParts {
  return parts({ state: account(overrides), ...known });
}

function row(composedFrom: UpdateRowParts) {
  return composeUpdateRow(composedFrom, undefined);
}

const NOT_IN_FLIGHT = UPDATE_ACTIVITIES.filter(
  (activity) => !IN_FLIGHT_ACTIVITIES.has(activity),
);
const IN_FLIGHT = UPDATE_ACTIVITIES.filter((activity) =>
  IN_FLIGHT_ACTIVITIES.has(activity),
);

const UNREACHED_FAILURE: UpdateDispatchFailure = {
  message: "Couldn't reach this workspace to start the update.",
  detail: "connection refused",
  code: "UNREACHABLE",
};

describe("the version constants", () => {
  it("keep the security floor above the in-place cutoff", () => {
    const cutoff = parseMindsVersion(OLDEST_IN_PLACE_UPDATABLE_VERSION);
    const securityFloor = parseMindsVersion(SECURITY_FLOOR_VERSION);
    if (cutoff === null || securityFloor === null)
      throw new Error("Both version floors should parse as minds-v* versions");

    expect(isMindsVersionBefore(cutoff, securityFloor)).toBe(true);
  });
});

describe("deriving a workspace's verdict against the ceiling", () => {
  const detectionCases = versionCases.detections as DetectionCase[];

  it("runs shared cases that were written for the floors this build holds", () => {
    expect(versionCases.oldest_in_place_updatable_version).toBe(
      OLDEST_IN_PLACE_UPDATABLE_VERSION,
    );
    expect(versionCases.security_floor_version).toBe(SECURITY_FLOOR_VERSION);
  });

  it.each(
    detectionCases.map(
      (testCase) =>
        [
          `${JSON.stringify(testCase.workspace_ref)} against ${JSON.stringify(testCase.ceiling_ref)}`,
          testCase,
        ] as const,
    ),
  )("reads %s as the shared case says, on every channel", (_name, testCase) => {
    expect(Object.keys(testCase.availability).sort()).toEqual(
      [...RELEASE_CHANNELS].sort(),
    );
    for (const channel of RELEASE_CHANNELS)
      expect(
        deriveUpdateDetection(
          testCase.workspace_ref,
          testCase.ceiling_ref,
          channel,
        ),
      ).toEqual({
        availability: testCase.availability[channel],
        unknown_reason: testCase.unknown_reason,
      });
  });

  it("blames a missing ceiling on the workspace's release channel when that is whose version it is", () => {
    expect(
      deriveUpdateDetection("minds-v0.8.7", null, "STABLE", "CHANNEL"),
    ).toEqual({
      availability: "UNKNOWN",
      unknown_reason: "NO_CHANNEL_VERSION",
    });
    // Recreation still comes first, and needs only the workspace's side.
    expect(
      deriveUpdateDetection("minds-v0.3.9", null, "STABLE", "CHANNEL"),
    ).toEqual({ availability: "NEEDS_RECREATION", unknown_reason: null });
  });

  it("blames a missing ceiling on nobody when the workspace was never read", () => {
    expect(
      deriveUpdateDetection("minds-v0.8.7", null, "STABLE", "UNREAD"),
    ).toEqual({ availability: "UNKNOWN", unknown_reason: null });
    expect(
      deriveUpdateDetection("minds-v0.3.9", null, "STABLE", "UNREAD"),
    ).toEqual({ availability: "NEEDS_RECREATION", unknown_reason: null });
  });

  it("needs recreation for a machine that keeps its gateway, however current the template", () => {
    const recreation = { availability: "NEEDS_RECREATION", unknown_reason: null };
    expect(
      deriveUpdateDetection("minds-v0.9.1", "minds-v0.9.1", "STABLE", "CHANNEL", true),
    ).toEqual(recreation);
    // The machine's reason needs no version of either side.
    expect(deriveUpdateDetection(null, null, "STABLE", "UNREAD", true)).toEqual(recreation);
    // Without it the same current template is up to date.
    expect(
      deriveUpdateDetection("minds-v0.9.1", "minds-v0.9.1", "STABLE", "CHANNEL", false),
    ).toEqual({ availability: "UP_TO_DATE", unknown_reason: null });
  });

  it.each([null, "", "main", "gabriel/some-branch", "my-own-template"])(
    "never counts the unreadable version %s as below the in-place floor",
    (workspaceRef) => {
      // The floor refuses changes to the workspace, so an unreadable version must not trip it.
      expect(isBelowInPlaceUpdateFloor(workspaceRef)).toBe(false);
    },
  );

  it("counts a version below the cutoff as below the floor", () => {
    expect(isBelowInPlaceUpdateFloor("minds-v0.3.9")).toBe(true);
  });
});

describe("what a row's run is shown as doing", () => {
  it.each(UPDATE_ACTIVITIES)(
    "is the workspace's own word (%s) when this client knows nothing more",
    (activity) => {
      expect(shownUpdateActivity(saying({ activity }))).toBe(activity);
    },
  );

  it("is nothing for a workspace that gave no account", () => {
    expect(shownUpdateActivity(parts({ state: null }))).toBe("IDLE");
  });

  it.each(NOT_IN_FLIGHT)(
    "is starting once a start is sent to a workspace that says %s",
    (activity) => {
      expect(
        shownUpdateActivity(saying({ activity }, { pendingStartTarget: "" })),
      ).toBe("STARTING");
    },
  );

  it("is starting for a start sent to a workspace that gave no account", () => {
    expect(
      shownUpdateActivity(parts({ state: null, pendingStartTarget: "" })),
    ).toBe("STARTING");
  });

  it.each(IN_FLIGHT)(
    "stays the workspace's own %s under a start that is on its way",
    (activity) => {
      expect(
        shownUpdateActivity(
          saying({ activity }, { pendingStartTarget: "minds-v0.5.0" }),
        ),
      ).toBe(activity);
    },
  );

  it.each(UPDATE_ACTIVITIES.filter((activity) => activity !== "STARTING"))(
    "is applying over the workspace's %s while an apply it cannot report is under way",
    (activity) => {
      expect(
        shownUpdateActivity(saying({ activity }, { isApplying: true })),
      ).toBe("APPLYING");
    },
  );

  it("is applying for a workspace that gave no account while an apply is under way", () => {
    expect(shownUpdateActivity(parts({ state: null, isApplying: true }))).toBe(
      "APPLYING",
    );
  });

  it("stays starting under an apply when the workspace says its run's chat is still being created", () => {
    expect(
      shownUpdateActivity(
        saying({ activity: "STARTING" }, { isApplying: true }),
      ),
    ).toBe("STARTING");
  });

  it("is starting, not applying, for a start on its way to a workspace that shows no run", () => {
    const known = { pendingStartTarget: "", isApplying: true };

    expect(shownUpdateActivity(saying({ activity: "IDLE" }, known))).toBe(
      "STARTING",
    );
    // A run the workspace shows is past its start, so the apply is its own.
    expect(shownUpdateActivity(saying({ activity: "RUNNING" }, known))).toBe(
      "APPLYING",
    );
  });
});

describe("the composed row", () => {
  it("of a workspace that gave no account says nothing but what the client worked out", () => {
    const composed = row(
      parts({
        state: null,
        detection: {
          availability: "UNKNOWN",
          unknown_reason: "NO_MACHINE_VERSION",
          current_version: "",
          supported_version: "",
        },
        isCurrent: false,
      }),
    );

    expect(composed).toEqual({
      availability: "UNKNOWN",
      unknown_reason: "NO_MACHINE_VERSION",
      current_version: "",
      supported_version: "",
      is_workspace_readable: false,
      activity: "IDLE",
      run_started_at: null,
      is_hold_recorded: false,
      hold_detail: "",
      target_override: "",
      verdict: null,
      verdict_detail: "",
      in_place_compatible_ref: "",
      is_scheduled: false,
      override_ref: "",
      is_schedule_auto_armed: false,
      schedule_window_opens_at: null,
      schedule_window_closes_at: null,
      last_skip_reason: "",
      needs_sign_in: false,
      is_update_skipped: false,
      is_decision_pending: false,
      started_by: null,
      dispatch_failure: "",
      dispatch_failure_detail: "",
      dispatch_failure_code: "",
      success_note_version: "",
      chat_agent_name: "",
      chat_agent_id: "",
      is_chat_gone: false,
      will_self_arm: false,
      is_backup_configured: false,
      is_auto_update_enabled: false,
      update_window: "",
      auto_update_override: null,
      release_channel: null,
      quiet_hours: null,
      kernel: undefined,
      machine: null,
    });
  });

  it("takes each of its fields from the member of the account that holds it", () => {
    const composed = row(
      saying({
        activity: "RUNNING",
        run: run({
          started_at: 1_799_999_000.5,
          started_by: "SCHEDULED",
          override_ref: "minds-v0.4.0",
          hold_detail: "A conflict",
          verdict_detail: "Still going.",
          in_place_compatible_ref: "minds-v0.4.0",
          updated_to: "minds-v0.3.12",
        }),
        schedule: updateScheduleDocument({
          override_ref: "minds-v0.5.0",
          is_auto_armed: true,
          window_opens_at: 1_800_003_600,
          window_closes_at: 1_800_014_400,
          last_skip_reason: "WINDOW_CLOSED",
          last_skip_code: "WINDOW_CLOSED",
        }),
        needs_sign_in: true,
        is_update_skipped: true,
        will_self_arm: true,
        is_backup_configured: true,
      }),
    );

    expect(composed).toEqual({
      availability: "OUT_OF_DATE",
      unknown_reason: null,
      current_version: "minds-v0.3.12",
      supported_version: "minds-v0.4.1",
      is_workspace_readable: true,
      activity: "RUNNING",
      run_started_at: new Date(1_799_999_000_500).toISOString(),
      is_hold_recorded: false,
      hold_detail: "",
      target_override: "minds-v0.4.0",
      verdict: null,
      verdict_detail: "Still going.",
      in_place_compatible_ref: "minds-v0.4.0",
      is_scheduled: true,
      override_ref: "minds-v0.5.0",
      is_schedule_auto_armed: true,
      schedule_window_opens_at: 1_800_003_600,
      schedule_window_closes_at: 1_800_014_400,
      last_skip_reason:
        "Quiet hours ended before the update could start.",
      needs_sign_in: true,
      is_update_skipped: true,
      is_decision_pending: false,
      started_by: "SCHEDULED",
      dispatch_failure: "",
      dispatch_failure_detail: "",
      dispatch_failure_code: "",
      success_note_version: "minds-v0.3.12",
      chat_agent_name: "update",
      chat_agent_id: "chat-1",
      is_chat_gone: false,
      will_self_arm: true,
      is_backup_configured: true,
      is_auto_update_enabled: false,
      update_window: "",
      auto_update_override: null,
      release_channel: null,
      quiet_hours: null,
      kernel: undefined,
      machine: null,
    });
  });

  it("carries the client's own reading of the versions, whatever the account says of them", () => {
    const composed = row(
      saying(
        { installed_version: "minds-v0.4.1" },
        {
          detection: {
            availability: "UNKNOWN",
            unknown_reason: "NO_CHANNEL_VERSION",
            current_version: "minds-v0.8.7",
            supported_version: "",
          },
        },
      ),
    );

    expect(composed).toMatchObject({
      availability: "UNKNOWN",
      unknown_reason: "NO_CHANNEL_VERSION",
      current_version: "minds-v0.8.7",
      supported_version: "",
    });
  });

  it("says whether the account is what the workspace last answered", () => {
    expect(row(parts({ isCurrent: true })).is_workspace_readable).toBe(true);
    expect(row(parts({ isCurrent: false })).is_workspace_readable).toBe(false);
  });

  it("has no start for a run whose chat is still being created", () => {
    const composed = row(
      saying({ activity: "STARTING", run: run({ started_at: null }) }),
    );

    expect(composed.run_started_at).toBeNull();
  });

  it("quotes a hold only while the row is waiting on one its run recorded", () => {
    const holding = run({ is_holding: true, hold_detail: "A conflict" });
    const held = { is_hold_recorded: true, hold_detail: "A conflict" };
    const unheld = { is_hold_recorded: false, hold_detail: "" };

    expect(row(saying({ activity: "WAITING", run: holding }))).toMatchObject(
      held,
    );
    expect(row(saying({ activity: "RUNNING", run: holding }))).toMatchObject(
      unheld,
    );
    // Waiting because nothing but the user will move the run, with no hold recorded.
    expect(
      row(
        saying({
          activity: "WAITING",
          run: run({ is_holding: false, hold_detail: "A conflict" }),
        }),
      ),
    ).toMatchObject(unheld);
    // An apply this client knows of is not a wait.
    expect(
      row(saying({ activity: "WAITING", run: holding }, { isApplying: true })),
    ).toMatchObject({ activity: "APPLYING", ...unheld });
  });

  it("has no chat to open once the run's chat is gone, and still names it", () => {
    const composed = row(
      saying({ activity: "STALLED", run: run({ is_chat_gone: true }) }),
    );

    expect(composed).toMatchObject({
      chat_agent_name: "update",
      chat_agent_id: "",
      is_chat_gone: true,
    });
  });

  it("carries how the last run ended, with the refusal's in-place alternative", () => {
    const composed = row(
      saying({
        run: run({
          verdict: "REFUSED",
          verdict_detail: "Too far behind.",
          in_place_compatible_ref: "minds-v0.4.0",
        }),
      }),
    );

    expect(composed).toMatchObject({
      activity: "IDLE",
      verdict: "REFUSED",
      verdict_detail: "Too far behind.",
      in_place_compatible_ref: "minds-v0.4.0",
      is_decision_pending: false,
    });
  });

  it("says a decision is pending only for a run that ended needing one", () => {
    const ended = (verdict: string) =>
      row(saying({ run: run({ verdict }) })).is_decision_pending;

    expect(ended("NEEDS_DECISION")).toBe(true);
    expect(ended("STUCK")).toBe(false);
  });

  it("shows no schedule for a workspace that has none armed", () => {
    expect(row(saying({ schedule: null }))).toMatchObject({
      is_scheduled: false,
      override_ref: "",
      is_schedule_auto_armed: false,
      schedule_window_opens_at: null,
      schedule_window_closes_at: null,
      last_skip_reason: "",
    });
  });

  it("passes the kernel slice through", () => {
    const kernel = { status: "VULNERABLE", is_fix_offered: true } as const;

    expect(composeUpdateRow(parts(), kernel).kernel).toBe(kernel);
  });
});

describe("a start this client sent that has no answer yet", () => {
  it("reads as starting, toward the version the press named", () => {
    const composed = row(parts({ pendingStartTarget: "minds-v0.5.0" }));

    expect(composed).toMatchObject({
      activity: "STARTING",
      target_override: "minds-v0.5.0",
    });
  });

  it("names no version when the press named none, whatever the last run was asked for", () => {
    const composed = row(
      saying(
        { run: run({ verdict: "STUCK", override_ref: "minds-v0.4.0" }) },
        { pendingStartTarget: "" },
      ),
    );

    expect(composed.target_override).toBe("");
  });
});

describe("a run this client knows of that the workspace has not shown yet", () => {
  const lastRun = run({
    verdict: "NEEDS_DECISION",
    verdict_detail: "The update cannot keep your sidebar.",
    in_place_compatible_ref: "minds-v0.4.0",
    override_ref: "minds-v0.4.0",
    updated_to: "minds-v0.3.12",
  });
  const lastRunsStory = {
    run_started_at: new Date(RUN_STARTED_AT * 1000).toISOString(),
    verdict: "NEEDS_DECISION",
    verdict_detail: "The update cannot keep your sidebar.",
    in_place_compatible_ref: "minds-v0.4.0",
    is_decision_pending: true,
    started_by: "IMMEDIATE",
    chat_agent_name: "update",
    chat_agent_id: "chat-1",
  };
  const noStory = {
    run_started_at: null,
    verdict: null,
    verdict_detail: "",
    in_place_compatible_ref: "",
    is_decision_pending: false,
    started_by: null,
    chat_agent_name: "",
    chat_agent_id: "",
    is_chat_gone: false,
    is_hold_recorded: false,
    hold_detail: "",
  };

  it("does not read the last run's outcome or chat as its own (a start on its way)", () => {
    expect(row(saying({ run: lastRun }))).toMatchObject(lastRunsStory);

    expect(
      row(saying({ run: lastRun }, { pendingStartTarget: "" })),
    ).toMatchObject({ activity: "STARTING", target_override: "", ...noStory });
  });

  it("does not read the last run's outcome or chat as its own (an apply the workspace cannot report)", () => {
    expect(row(saying({ run: lastRun }, { isApplying: true }))).toMatchObject({
      activity: "APPLYING",
      target_override: "",
      ...noStory,
    });
  });

  it("shows no failure, of this client's or of the workspace's", () => {
    const failed = {
      run: lastRun,
      start_failure: { attempt_id: "try-1", code: "CREATE_FAILED", detail: "" },
    };
    const noFailure = {
      dispatch_failure: "",
      dispatch_failure_detail: "",
      dispatch_failure_code: "",
    };

    expect(
      row(
        saying(failed, { pendingStartTarget: "", failure: UNREACHED_FAILURE }),
      ),
    ).toMatchObject(noFailure);
    expect(row(saying(failed, { isApplying: true }))).toMatchObject(noFailure);
  });

  it("keeps the note of the version the last run left the workspace on", () => {
    expect(
      row(saying({ run: lastRun }, { pendingStartTarget: "" }))
        .success_note_version,
    ).toBe("minds-v0.3.12");
  });

  it("keeps what the account says that is no part of a run", () => {
    const composed = row(
      saying(
        {
          run: lastRun,
          schedule: updateScheduleDocument({ override_ref: "minds-v0.5.0" }),
          needs_sign_in: true,
          is_update_skipped: true,
        },
        { pendingStartTarget: "" },
      ),
    );

    expect(composed).toMatchObject({
      is_scheduled: true,
      override_ref: "minds-v0.5.0",
      needs_sign_in: true,
      is_update_skipped: true,
    });
  });

  it("is the workspace's own run again as soon as the workspace says one is in flight", () => {
    const composed = row(
      saying(
        { activity: "RUNNING", run: run({ chat_agent_name: "update-next" }) },
        { isApplying: true, failure: UNREACHED_FAILURE },
      ),
    );

    expect(composed).toMatchObject({
      activity: "APPLYING",
      chat_agent_name: "update-next",
      chat_agent_id: "chat-1",
      dispatch_failure: UNREACHED_FAILURE.message,
    });
  });
});

describe("why the last update asked for never went out", () => {
  const startFailure = {
    attempt_id: "try-1",
    code: "CREATE_FAILED",
    detail: "The chat app said: no harness is installed.",
  };

  it("is nothing when neither this client nor the workspace holds a failure", () => {
    expect(row(parts())).toMatchObject({
      dispatch_failure: "",
      dispatch_failure_detail: "",
      dispatch_failure_code: "",
    });
  });

  it("is this client's own failure, as it recorded it", () => {
    expect(row(parts({ failure: UNREACHED_FAILURE }))).toMatchObject({
      dispatch_failure: UNREACHED_FAILURE.message,
      dispatch_failure_detail: "connection refused",
      dispatch_failure_code: "UNREACHABLE",
    });
  });

  it("is the workspace's own start that made no chat, in the one sentence for it and the workspace's detail", () => {
    expect(row(saying({ start_failure: startFailure }))).toMatchObject({
      dispatch_failure: START_FAILED_SENTENCE,
      dispatch_failure_detail: "The chat app said: no harness is installed.",
      dispatch_failure_code: START_FAILED_CODE,
    });
    expect(START_FAILED_CODE).toBe("SPAWN_FAILED");
  });

  it("is a start the busy Updates chat refused, which says so under the code that offers no bug report", () => {
    expect(
      row(
        saying({
          start_failure: { attempt_id: "try-1", code: "CHAT_BUSY", detail: "" },
        }),
      ),
    ).toMatchObject({
      dispatch_failure: "The Updates chat is busy. Try again once it is idle.",
      dispatch_failure_code: "CHAT_BUSY",
    });
  });

  it("is a start the Updates chat was already starting another for, which says so under the code that offers no bug report", () => {
    expect(
      row(
        saying({
          start_failure: {
            attempt_id: "try-1",
            code: "ALREADY_RUNNING",
            detail: "",
          },
        }),
      ),
    ).toMatchObject({
      dispatch_failure: "An update is already starting in this workspace.",
      dispatch_failure_code: "ALREADY_RUNNING",
    });
  });

  it.each([
    [
      "its call was cut off at its bound",
      "The call timed out after 630 seconds.",
    ],
    [
      "the process making it is gone",
      "The process that was starting the update is gone.",
    ],
  ])(
    "ends a start the workspace showed as starting once it says the attempt got no answer, as when %s",
    (_case, detail) => {
      // No limit of the client's ends it.
      const starting = row(saying({ activity: "STARTING", run: null }));
      const ended = row(
        saying({
          activity: "IDLE",
          run: null,
          start_failure: { attempt_id: "try-1", code: "NO_ANSWER", detail },
        }),
      );

      expect(starting.activity).toBe("STARTING");
      expect(ended).toMatchObject({
        activity: "IDLE",
        dispatch_failure:
          "The Updates chat did not answer in time. Try again; if the update did start, it will show here.",
        dispatch_failure_detail: detail,
        dispatch_failure_code: "NO_ANSWER",
      });
    },
  );

  it("is this client's own failure over the workspace's", () => {
    expect(
      row(
        saying({ start_failure: startFailure }, { failure: UNREACHED_FAILURE }),
      ),
    ).toMatchObject({
      dispatch_failure: UNREACHED_FAILURE.message,
      dispatch_failure_detail: "connection refused",
      dispatch_failure_code: "UNREACHABLE",
    });
  });

  it("stands beside the outcome of the last run", () => {
    expect(
      row(
        saying({ run: run({ verdict: "STUCK" }), start_failure: startFailure }),
      ),
    ).toMatchObject({
      verdict: "STUCK",
      dispatch_failure: START_FAILED_SENTENCE,
    });
  });
});

describe("the row with what the workspace's account does not hold", () => {
  const EXTRAS: UpdateRowExtras = {
    kernel: undefined,
    isBackupConfigured: false,
    isAutoUpdateEnabled: false,
    updateWindow: [2, 5],
    autoUpdateOverride: null,
    releaseChannel: null,
    quietHours: null,
    machine: null,
  };

  it("keeps everything the account composes", () => {
    const composedFrom = saying({ activity: "RUNNING", run: run() });

    expect(updateRowOf(composedFrom, EXTRAS)).toEqual({
      ...row(composedFrom),
      update_window: "2:00 AM-5:00 AM",
    });
  });

  it("names the release channel the workspace follows, and none for a workspace that follows none", () => {
    expect(updateRowOf(saying({}), EXTRAS).release_channel).toBeNull();
    expect(
      updateRowOf(saying({}), { ...EXTRAS, releaseChannel: "beta" })
        .release_channel,
    ).toBe("beta");
  });

  it("says whether the workspace has backups as the extras do, over the account's word", () => {
    // The confirmation of an update without backups keys on this.
    expect(
      updateRowOf(saying({ is_backup_configured: true }), EXTRAS)
        .is_backup_configured,
    ).toBe(false);
    expect(
      updateRowOf(saying({ is_backup_configured: false }), {
        ...EXTRAS,
        isBackupConfigured: true,
      }).is_backup_configured,
    ).toBe(true);
  });

  it("passes the kernel slice through", () => {
    const kernel = { status: "VULNERABLE", is_fix_offered: true } as const;

    expect(updateRowOf(parts(), { ...EXTRAS, kernel }).kernel).toBe(kernel);
  });

  it("carries a window of the workspace's own", () => {
    const published = updateRowOf(parts(), {
      ...EXTRAS,
      isAutoUpdateEnabled: true,
      updateWindow: [1, 7],
      autoUpdateOverride: { mode: "custom_window", window: [1, 7] },
    });

    expect(published).toMatchObject({
      is_auto_update_enabled: true,
      update_window: "1:00 AM-7:00 AM",
      auto_update_override: {
        mode: "custom_window",
        window_start_hour: 1,
        window_end_hour: 7,
      },
    });
  });

  it("carries a workspace set to manual, in the account's window", () => {
    const published = updateRowOf(parts(), {
      ...EXTRAS,
      autoUpdateOverride: { mode: "manual", window: null },
    });

    expect(published).toMatchObject({
      is_auto_update_enabled: false,
      update_window: "2:00 AM-5:00 AM",
      auto_update_override: {
        mode: "manual",
        window_start_hour: null,
        window_end_hour: null,
      },
    });
  });

  it("carries no setting of its own for a workspace that follows the account's", () => {
    const published = updateRowOf(parts(), {
      ...EXTRAS,
      isAutoUpdateEnabled: true,
    });

    expect(published.auto_update_override).toBeNull();
    expect(published.is_auto_update_enabled).toBe(true);
  });
});
