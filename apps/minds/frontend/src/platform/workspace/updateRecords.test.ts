import { describe, expect, it } from "vitest";
import versionCases from "../../../update-version-cases.json";
import type * as Backend from "../../generated/ui";
import type { JsonObject } from "../result";
import {
  describeSkipReason,
  formatUpdateWindow,
  isEveryReleaseOffered,
  isMindsVersionBefore,
  isSameMinorRelease,
  parseMindsVersion,
  parseUpdateState,
  UPDATE_ACTIVITIES,
  UPDATE_SKIP_REASONS,
} from "./updateRecords";
import type {
  MindsVersion,
  UpdateAction,
  UpdateActivity,
  UpdateDispatchFailure,
  UpdateRun,
  UpdateSchedule,
  UpdateSkipReason,
  UpdateStartFailure,
  UpdateStartedBy,
  UpdateState,
  UpdateVerdict,
  UpdateWorkspaceSettings,
} from "./updateRecords";
import {
  updateRunDocument,
  updateScheduleDocument,
  updateStateDocument,
} from "./updateState.testing";

function version(tag: string): MindsVersion {
  const parsed = parseMindsVersion(tag);
  if (parsed === null) throw new Error(`${tag} should parse as a version`);
  return parsed;
}

/** The account `raw` is read as, which must be one. */
function read(raw: unknown): UpdateState {
  const state = parseUpdateState(raw);
  if (state === null) throw new Error("should read as an account of updates");
  return state;
}

describe("a minds-v* version", () => {
  // The cases of update-version-cases.json, which the desktop's backend runs
  // through its own version rules (update_version_cases_test.py).
  it.each(
    versionCases.ascending.map(
      (tags) => [`${tags[0]} to ${tags[tags.length - 1]}`, tags] as const,
    ),
  )("sorts the shared ascending list %s in that order", (_name, tags) => {
    const versions = tags.map(version);

    for (const [lowerIndex, lower] of versions.entries())
      for (const [upperIndex, upper] of versions.entries())
        expect(
          isMindsVersionBefore(lower, upper),
          `${tags[lowerIndex]} before ${tags[upperIndex]}`,
        ).toBe(lowerIndex < upperIndex);
  });

  it.each(versionCases.same_version.map((refs) => [refs[0], refs] as const))(
    "reads every shared ref of %s as the same version",
    (_name, refs) => {
      const versions = refs.map(version);

      for (const first of versions)
        for (const second of versions) {
          expect(first).toEqual(second);
          expect(isMindsVersionBefore(first, second)).toBe(false);
        }
    },
  );

  it.each(
    versionCases.not_versions.map((ref) => [JSON.stringify(ref), ref] as const),
  )("is none for the shared ref %s, which is no release", (_name, ref) => {
    expect(parseMindsVersion(ref)).toBeNull();
  });

  it("shares a minor release whatever its patch or prerelease", () => {
    expect(
      isSameMinorRelease(version("minds-v0.8.0"), version("minds-v0.8.4-rc.1")),
    ).toBe(true);
    expect(
      isSameMinorRelease(version("minds-v0.8.4"), version("minds-v0.9.0")),
    ).toBe(false);
    expect(
      isSameMinorRelease(version("minds-v0.8.4"), version("minds-v1.8.4")),
    ).toBe(false);
  });
});

describe("a release channel", () => {
  it("is offered every release only when it is alpha", () => {
    expect(isEveryReleaseOffered("ALPHA")).toBe(true);
    expect(isEveryReleaseOffered("BETA")).toBe(false);
    expect(isEveryReleaseOffered("STABLE")).toBe(false);
  });
});

describe("the update window", () => {
  it("reads as a clock", () => {
    expect(formatUpdateWindow([2, 5])).toBe("2:00 AM-5:00 AM");
    expect(formatUpdateWindow([23, 3])).toBe("11:00 PM-3:00 AM");
    expect(formatUpdateWindow([0, 12])).toBe("12:00 AM-12:00 PM");
  });
});

describe("a recorded skip", () => {
  it("has no line when none was recorded", () => {
    expect(describeSkipReason("")).toBe("");
  });

  it("has a line of its own for every reason a dispatcher records", () => {
    expect(describeSkipReason("LEASE_HELD")).toBe(
      "An agent was already updating this workspace during the last quiet hours.",
    );
    const lines = UPDATE_SKIP_REASONS.map(describeSkipReason);

    expect(lines).not.toContain("");
    expect(new Set(lines).size).toBe(UPDATE_SKIP_REASONS.length);
  });

  it("has one general line for a code this build does not know", () => {
    expect(describeSkipReason("A_CODE_FROM_A_NEWER_WORKSPACE")).toBe(
      "The last quiet hours passed without the update starting.",
    );
  });

  it("reads the closed reason of a workspace that sends no code, as before", () => {
    const { last_skip_code: _, ...withoutTheCode } = updateScheduleDocument({
      last_skip_reason: "LEASE_HELD",
    });

    const schedule = read(
      updateStateDocument({ schedule: withoutTheCode }),
    ).schedule;

    expect(schedule?.last_skip_code).toBe("LEASE_HELD");
  });

  it("reads a window skipped for a busy Updates chat from its code, and says so", () => {
    // The closed list has no such reason, so a workspace sends it null there.
    const schedule = read(
      updateStateDocument({
        schedule: updateScheduleDocument({
          last_skip_reason: null,
          last_skip_code: "CHAT_BUSY",
        }),
      }),
    ).schedule;

    expect(describeSkipReason(schedule?.last_skip_code ?? "")).toBe(
      "The Updates chat was in use, so the update did not start during the last quiet hours.",
    );
  });
});

/** `true` where two types name the same members, so a member that one side
 * gains, loses or renames fails the type check where this is used. */
type NamesTheSameMembers<Ours, Theirs> = [keyof Ours] extends [keyof Theirs]
  ? [keyof Theirs] extends [keyof Ours]
    ? true
    : false
  : false;

/** `true` where two vocabularies hold the same words, so a word that one side
 * gains or loses fails the type check where this is used. */
type HoldsTheSameWords<Ours, Theirs> = [Ours] extends [Theirs]
  ? [Theirs] extends [Ours]
    ? true
    : false
  : false;

describe("a workspace's account of its updates", () => {
  it("names the members the backend's models of it name, apart from those no client of this build reads", () => {
    const isNamingTheSameMembers: [
      NamesTheSameMembers<
        UpdateState,
        Omit<Backend.WorkspaceUpdateState, "run_record" | "last_start">
      >,
      NamesTheSameMembers<UpdateRun, Backend.WorkspaceUpdateRun>,
      NamesTheSameMembers<
        UpdateSchedule,
        Omit<Backend.WorkspaceUpdateSchedule, "last_skip_reason">
      >,
      NamesTheSameMembers<
        UpdateStartFailure,
        Backend.WorkspaceUpdateStartFailure
      >,
      NamesTheSameMembers<
        UpdateWorkspaceSettings,
        Backend.WorkspaceUpdateSettings
      >,
      NamesTheSameMembers<UpdateDispatchFailure, Backend.UpdateDispatchFailure>,
    ] = [true, true, true, true, true, true];

    expect(isNamingTheSameMembers).not.toContain(false);
  });

  it("is written in the words the backend's models of it take", () => {
    const isHoldingTheSameWords: [
      HoldsTheSameWords<
        UpdateActivity,
        Backend.WorkspaceUpdateState["activity"]
      >,
      HoldsTheSameWords<
        UpdateAction,
        Backend.WorkspaceUpdateState["allowed_actions"][number]
      >,
      HoldsTheSameWords<
        UpdateVerdict,
        NonNullable<Backend.WorkspaceUpdateRun["verdict"]>
      >,
      HoldsTheSameWords<
        UpdateStartedBy,
        NonNullable<Backend.WorkspaceUpdateRun["started_by"]>
      >,
      HoldsTheSameWords<
        UpdateSkipReason,
        NonNullable<Backend.WorkspaceUpdateSchedule["last_skip_reason"]>
      >,
    ] = [true, true, true, true, true];

    expect(isHoldingTheSameWords).not.toContain(false);
  });

  it.each([
    ["nothing", null],
    ["a list", [updateStateDocument()]],
    ["text", "IDLE"],
    [
      "a document that does not say when it was worked out",
      { activity: "IDLE" },
    ],
    [
      "a document whose time is no number",
      updateStateDocument({ as_of: "1800000000" }),
    ],
    [
      "a document whose time is not finite",
      updateStateDocument({ as_of: Number.POSITIVE_INFINITY }),
    ],
    ["a document that does not say what the run is doing", { as_of: 1 }],
    [
      "a document whose activity this build does not know",
      updateStateDocument({ activity: "REWINDING" }),
    ],
  ])("is none for %s", (_name, raw) => {
    expect(parseUpdateState(raw)).toBeNull();
  });

  it.each(UPDATE_ACTIVITIES)("is one whatever it says (%s)", (activity) => {
    expect(read({ as_of: 0, activity }).activity).toBe(activity);
  });

  it("reads every member a document leaves out as its empty value", () => {
    expect(read({ as_of: 1_800_000_000.25, activity: "IDLE" })).toEqual({
      as_of: 1_800_000_000.25,
      installed_version: "",
      settings: null,
      channel_version: null,
      activity: "IDLE",
      run: null,
      start_failure: null,
      schedule: null,
      needs_sign_in: false,
      is_update_skipped: false,
      will_self_arm: false,
      is_backup_configured: false,
      allowed_actions: [],
    });
  });

  it("reads a member of another type as its empty value", () => {
    const state = read(
      updateStateDocument({
        installed_version: 12,
        settings: "stable",
        channel_version: ["stable", "minds-v0.4.1"],
        run: "update",
        start_failure: "try-1",
        schedule: true,
        needs_sign_in: "yes",
        is_update_skipped: 1,
        will_self_arm: "true",
        is_backup_configured: {},
        allowed_actions: "START",
      }),
    );

    expect(state).toMatchObject({
      installed_version: "",
      settings: null,
      channel_version: null,
      run: null,
      start_failure: null,
      schedule: null,
      needs_sign_in: false,
      is_update_skipped: false,
      will_self_arm: false,
      is_backup_configured: false,
      allowed_actions: [],
    });
  });

  it("leaves out the allowed actions this build does not know, and keeps the rest in order", () => {
    const state = read(
      updateStateDocument({
        allowed_actions: ["SKIP", "REWIND", 7, "START", null, "DISMISS_NOTE"],
      }),
    );

    expect(state.allowed_actions).toEqual(["SKIP", "START", "DISMISS_NOTE"]);
  });

  it("keeps a full document as it is, apart from what no client reads", () => {
    const document = updateStateDocument({
      as_of: 1_800_000_123.456789,
      settings: {
        channel: "beta",
        feed_base_url: "",
        is_auto_update_enabled: false,
        is_auto_update_enabled_here: true,
        window_start_hour: 23,
        window_end_hour: 0,
        window_start_hour_here: 21,
        window_end_hour_here: 4,
      },
      activity: "WAITING",
      run: updateRunDocument({
        started_at: 1_799_999_000.7648332,
        chat_agent_name: "update-to-minds-v0-4-1",
        chat_id: "chat-1",
        is_chat_gone: true,
        started_by: "SCHEDULED",
        target_ref: "minds-v0.4.1",
        override_ref: "minds-v0.4.1",
        is_holding: true,
        hold_detail: "A conflict in the settings page.",
        verdict: "REFUSED",
        verdict_detail: "Too far behind.",
        in_place_compatible_ref: "minds-v0.4.0",
        updated_to: "minds-v0.4.0",
      }),
      start_failure: {
        attempt_id: "try-1",
        code: "CREATE_FAILED",
        detail: "The chat app said no.",
      },
      schedule: updateScheduleDocument({
        override_ref: "minds-v0.4.1",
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
      allowed_actions: [
        "START",
        "SCHEDULE",
        "CANCEL_SCHEDULE",
        "SKIP",
        "DISMISS_OUTCOME",
        "DISMISS_NOTE",
      ],
      run_record: { chat_agent_name: "update-to-minds-v0-4-1" },
      last_start: { attempt_id: "try-1" },
    });
    const { run_record, last_start, ...kept } = document;
    // Read only from a workspace that sends no last_skip_code.
    const { last_skip_reason, ...keptSchedule } = updateScheduleDocument(
      kept.schedule as JsonObject,
    );

    const state = read(JSON.parse(JSON.stringify(document)));

    expect(run_record).toBeDefined();
    expect(last_start).toBeDefined();
    expect(last_skip_reason).toBeDefined();
    expect(state).toEqual({
      ...kept,
      schedule: keptSchedule,
      channel_version: { channel: "stable", template_ref: "minds-v0.4.1" },
    });
  });
});

describe("the update settings in a workspace's account", () => {
  const SETTINGS = {
    channel: "stable",
    feed_base_url: "https://updates.example",
    is_auto_update_enabled: true,
    window_start_hour: 2,
    window_end_hour: 5,
  };
  const settingsOf = (settings: unknown) =>
    read(updateStateDocument({ settings })).settings;

  it("hold no answer and no hours of the workspace's own when the document names none", () => {
    expect(settingsOf(SETTINGS)).toEqual({
      ...SETTINGS,
      is_auto_update_enabled_here: null,
      window_start_hour_here: null,
      window_end_hour_here: null,
    });
  });

  it.each([
    ["no channel", { channel: "" }],
    ["a channel that is no text", { channel: 3 }],
    ["no place its channel is read from", { feed_base_url: null }],
    ["no answer on auto-update", { is_auto_update_enabled: "yes" }],
    [
      "an answer of its own that is no answer",
      { is_auto_update_enabled_here: 0 },
    ],
    ["an hour past the end of the day", { window_end_hour: 24 }],
    ["an hour before its start", { window_start_hour: -1 }],
    ["half an hour", { window_start_hour: 2.5 }],
    ["an hour of its own that is no hour", { window_end_hour_here: "5" }],
  ])("are none when they name %s", (_name, member) => {
    expect(settingsOf({ ...SETTINGS, ...member })).toBeNull();
  });
});

describe("the channel's version in a workspace's account", () => {
  const channelVersionOf = (version: unknown) =>
    read(updateStateDocument({ channel_version: version })).channel_version;

  it("is the channel with no version when the workspace's read of it has not succeeded", () => {
    expect(channelVersionOf({ channel: "beta", error: "timed out" })).toEqual({
      channel: "beta",
      template_ref: "",
    });
  });

  it("is none when it names no channel", () => {
    expect(channelVersionOf({ template_ref: "minds-v0.4.1" })).toBeNull();
  });
});

describe("the run in a workspace's account", () => {
  const runOf = (run: unknown) => read(updateStateDocument({ run })).run;

  it("reads what it cannot make sense of as the member's empty value", () => {
    expect(
      runOf({
        started_at: "soon",
        chat_agent_name: 7,
        is_chat_gone: "no",
        started_by: "BY_A_NEWER_WORKSPACE",
        is_holding: 1,
        verdict: "A_VERDICT_FROM_A_NEWER_WORKSPACE",
      }),
    ).toEqual(updateRunDocument());
  });

  it("reads a start no date can be made of as no start", () => {
    const stampedInMicroseconds = 1_764_451_277_764_833;

    expect(
      runOf(updateRunDocument({ started_at: stampedInMicroseconds }))
        ?.started_at,
    ).toBeNull();
    expect(
      runOf(updateRunDocument({ started_at: Number.POSITIVE_INFINITY }))
        ?.started_at,
    ).toBeNull();
  });

  it("reads the run's recurrence id, '' when absent", () => {
    const { recurrence_id: _, ...withoutTheId } = updateRunDocument();

    expect(
      runOf(updateRunDocument({ recurrence_id: "recurrence-agent-1" }))
        ?.recurrence_id,
    ).toBe("recurrence-agent-1");
    expect(runOf(withoutTheId)?.recurrence_id).toBe("");
  });

  it("keeps the run's start exactly as the workspace gave it", () => {
    const startedAt = 1_764_451_277.7648332;

    expect(
      runOf(updateRunDocument({ started_at: startedAt }))?.started_at,
    ).toBe(startedAt);
  });
});

describe("a start failure in a workspace's account", () => {
  const startFailureOf = (failure: unknown) =>
    read(updateStateDocument({ start_failure: failure })).start_failure;

  it("is none when it does not name the attempt a dismissal would", () => {
    expect(startFailureOf({ code: "CREATE_FAILED", detail: "no" })).toBeNull();
  });

  it("needs only the attempt", () => {
    expect(startFailureOf({ attempt_id: "try-1" })).toEqual({
      attempt_id: "try-1",
      code: "",
      detail: "",
    });
  });
});

describe("the schedule in a workspace's account", () => {
  it("reads what it cannot make sense of as the member's empty value", () => {
    const schedule = read(
      updateStateDocument({
        schedule: {
          target_ref: 4,
          is_auto_armed: "yes",
          window_opens_at: "tonight",
          window_closes_at: Number.NaN,
          last_skip_reason: "A_REASON_FROM_A_NEWER_WORKSPACE",
        },
      }),
    ).schedule;

    const { last_skip_reason: _, ...emptySchedule } = updateScheduleDocument({
      target_ref: "",
    });
    expect(schedule).toEqual(emptySchedule);
  });
});
