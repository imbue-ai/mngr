import { afterEach, describe, expect, it, vi } from "vitest";
import type { UiWorkspaceUpdate, UiWorkspaceUpdatesMessage } from "../platform/feed/messages";
import {
  UpdatesStore,
  bulkUpdateRefusal,
  devBuildTargetRef,
  displayVersion,
  isDispatchFailureReportable,
  isFailureVerdict,
  isRunInFlight,
  isUpdateDispatchable,
  isUpdateOffered,
  scheduleSkipLine,
  plainScheduleTargetRef,
  recordedDispatchFailure,
  scheduledLine,
  updateActivityNotice,
  updateActionError,
  updateBadgeFor,
  updateRunOutcome,
} from "./updates";
import { machineUpdate, machineUpdateRun } from "../platform/machine/fixtures.testing";
import type { MachineUpdate } from "../platform/machine/operations";
import { updateStateDocument } from "../platform/workspace/updateState.testing";
import {
  OUT_OF_DATE_UPDATE,
  doorwayStatusResponse,
  forwardedResponse,
  isMachineStatusRequest,
  isWorkspaceStatusRequest,
  platformOverFetch,
  settle,
  workspaceStatusResponse,
} from "../testing";
import { machineSoftwareLinesFor, updatePillFor } from "./updateSurfaces";

vi.mock("mithril", () => ({ default: { redraw: () => undefined } }));

afterEach(() => {
  vi.unstubAllGlobals();
});

/** Which titlebar pill a machine earns, "none" for no pill. */
function pillState(update: UiWorkspaceUpdate, isUpdating: boolean, isAutoUpdateEnabled = false): string {
  return updatePillFor(update, isUpdating, isAutoUpdateEnabled, false)?.state ?? "none";
}

function message(
  updates: UiWorkspaceUpdatesMessage["updates"],
): UiWorkspaceUpdatesMessage {
  return {
    type: "workspace_updates",
    updates,
    update_window: "2:00 AM-5:00 AM",
  };
}

describe("UpdatesStore", () => {
  it("reports a machine it has heard nothing about as unknown, never as up to date", () => {
    const store = new UpdatesStore();
    expect(store.forAgent("agent-never-seen").availability).toBe("UNKNOWN");
  });

  it("locks the row the moment an update is dispatched, before any state is pushed", async () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage(message({ "agent-a": OUT_OF_DATE_UPDATE }));
    vi.stubGlobal("fetch", () => Promise.resolve(new Response("{}", { status: 200 })));

    const pending = store.updateNow("agent-a");
    expect(store.isUpdating("agent-a")).toBe(true);
    // The backend publishes the in-flight row well before the request answers.
    store.applyUpdatesMessage(message({ "agent-a": { ...OUT_OF_DATE_UPDATE, activity: "STARTING" } }));
    await pending;
    expect(store.isUpdating("agent-a")).toBe(true);
  });

  it("dismisses a landed run's outcome together with the \"Updated to X\" note behind it", async () => {
    const store = new UpdatesStore();
    const landed = { ...OUT_OF_DATE_UPDATE, availability: "UP_TO_DATE", success_note_version: "minds-v0.5.0" } as const;
    store.applyUpdatesMessage(
      message({
        "agent-noted": { ...landed, verdict: "UPDATED_WITH_REBUILD_ITEMS" },
        "agent-current": { ...landed, verdict: "ALREADY_CURRENT" },
        "agent-failed": { ...OUT_OF_DATE_UPDATE, verdict: "STUCK" },
      }),
    );
    const posted: string[] = [];
    vi.stubGlobal("fetch", (url: string) => {
      posted.push(url.replace("/ui/api/updates/", ""));
      return Promise.resolve(new Response("{}", { status: 200 }));
    });

    await store.dismissOutcome("agent-noted");
    await store.dismissOutcome("agent-current");
    await store.dismissOutcome("agent-failed");

    expect(posted).toEqual([
      "agent-noted/dismiss",
      "agent-noted/note/dismiss",
      "agent-current/dismiss",
      "agent-failed/dismiss",
    ]);
  });

  it("does not hold the optimistic lock past the dispatch it was taken for", async () => {
    // Otherwise a run that finished while the socket was down latches the row
    // on "Updating…" for the rest of the session.
    const store = new UpdatesStore();
    store.applyUpdatesMessage(message({ "agent-a": OUT_OF_DATE_UPDATE }));
    vi.stubGlobal("fetch", () => Promise.resolve(new Response("{}", { status: 200 })));

    await store.updateNow("agent-a");
    store.reset();
    store.applyUpdatesMessage(message({ "agent-a": { ...OUT_OF_DATE_UPDATE, activity: "IDLE" } }));

    expect(store.isUpdating("agent-a")).toBe(false);
  });

  it("unlocks the row when the dispatch is refused, so nothing is left locked with nothing running", async () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage(message({ "agent-a": OUT_OF_DATE_UPDATE }));
    vi.stubGlobal("fetch", () =>
      Promise.resolve(new Response(JSON.stringify({ error: "nope" }), { status: 409 })),
    );

    const result = await store.updateNow("agent-a");

    expect(result.isOk).toBe(false);
    expect(store.isUpdating("agent-a")).toBe(false);
    // A refusal with nothing to quote reports no detail rather than undefined,
    // so nothing renders an empty block under it.
    expect(result.detail).toBe("");
  });

  it("carries the refusing machine's own words back to the caller", async () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage(message({ "agent-a": OUT_OF_DATE_UPDATE }));
    vi.stubGlobal("fetch", () =>
      Promise.resolve(
        new Response(
          JSON.stringify({
            error: "Couldn't start the update agent in this workspace.",
            detail: "Error: Unknown fields in agent_types.opencode",
          }),
          { status: 502 },
        ),
      ),
    );

    const result = await store.updateNow("agent-a");

    expect(result.isOk).toBe(false);
    expect(result.detail).toBe("Error: Unknown fields in agent_types.opencode");
  });

  it("names which refusal it was, so a too-old workspace can be offered its remedies", async () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage(message({ "agent-a": OUT_OF_DATE_UPDATE }));
    vi.stubGlobal("fetch", () =>
      Promise.resolve(
        new Response(
          JSON.stringify({ error: "This workspace is too old to update itself.", code: "UNSUPPORTED" }),
          { status: 409 },
        ),
      ),
    );

    const result = await store.updateNow("agent-a");

    expect(result.code).toBe("UNSUPPORTED");
    expect(result.status).toBe(409);
  });

  it("says Imbue Studio didn't respond to a press that got no answer, without blaming the internet", async () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage(message({ "agent-a": OUT_OF_DATE_UPDATE }));
    vi.stubGlobal("fetch", () => Promise.reject(new TypeError("Failed to fetch")));

    const result = await store.updateNow("agent-a");

    expect(result).toMatchObject({ isOk: false, status: 0, error: "Imbue Studio didn't respond. Try again in a moment." });
  });

  it("hands the optimistic lock over to the pushed state once a run is really in flight", async () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage(message({ "agent-a": OUT_OF_DATE_UPDATE }));
    vi.stubGlobal("fetch", () => Promise.resolve(new Response("{}", { status: 200 })));
    await store.updateNow("agent-a");

    store.applyUpdatesMessage(message({ "agent-a": { ...OUT_OF_DATE_UPDATE, activity: "RUNNING" } }));

    expect(store.isUpdating("agent-a")).toBe(true);
    store.applyUpdatesMessage(message({ "agent-a": { ...OUT_OF_DATE_UPDATE, activity: "IDLE" } }));
    expect(store.isUpdating("agent-a")).toBe(false);
  });

  it("asks the no-backup confirmation only on a positive published reading", () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage(
      message({
        "agent-unbacked": { ...OUT_OF_DATE_UPDATE, is_backup_configured: false },
        "agent-backed": { ...OUT_OF_DATE_UPDATE, is_backup_configured: true },
      }),
    );

    expect(store.needsNoBackupConfirmation("agent-unbacked")).toBe(true);
    expect(store.needsNoBackupConfirmation("agent-backed")).toBe(false);
    expect(store.needsNoBackupConfirmation("agent-unpublished")).toBe(false);
  });

  it("covers only confirmed out-of-date machines in a bulk action", () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage(
      message({
        "agent-stale": OUT_OF_DATE_UPDATE,
        "agent-unknown": { ...OUT_OF_DATE_UPDATE, availability: "UNKNOWN" },
        "agent-current": { ...OUT_OF_DATE_UPDATE, availability: "UP_TO_DATE" },
        "agent-patch": { ...OUT_OF_DATE_UPDATE, availability: "PATCH_AVAILABLE" },
        "agent-running": { ...OUT_OF_DATE_UPDATE, activity: "RUNNING" },
        "agent-deciding": { ...OUT_OF_DATE_UPDATE, verdict: "NEEDS_DECISION", is_decision_pending: true },
        "agent-security": { ...OUT_OF_DATE_UPDATE, availability: "SECURITY_UPDATE" },
        "agent-security-running": { ...OUT_OF_DATE_UPDATE, availability: "SECURITY_UPDATE", activity: "RUNNING" },
      }),
    );

    expect(store.updatableAgentIds()).toEqual(["agent-stale", "agent-security"]);
  });

  it("reports a machine mid-apply so the health surfaces can defer to it", () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage(message({ "agent-a": { ...OUT_OF_DATE_UPDATE, activity: "APPLYING" } }));

    expect(store.isApplying("agent-a")).toBe(true);
    expect(store.isApplying("agent-b")).toBe(false);
  });

  it("leaves a bulk-dispatched machine unlocked until the backend says a run started", async () => {
    // The bulk gate silently skips some machines, so a lock taken on the press
    // could never be released for them.
    const store = new UpdatesStore();
    store.applyUpdatesMessage(message({ "agent-skipped": OUT_OF_DATE_UPDATE }));
    vi.stubGlobal("fetch", () => Promise.resolve(new Response("{}", { status: 200 })));

    await store.updateAllNow(["agent-skipped"]);

    expect(store.isUpdating("agent-skipped")).toBe(false);
    store.applyUpdatesMessage(message({ "agent-skipped": { ...OUT_OF_DATE_UPDATE, activity: "STARTING" } }));
    expect(store.isUpdating("agent-skipped")).toBe(true);
  });

  it("keeps a dispatch this window made across a reconnect", async () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage(message({ "agent-a": OUT_OF_DATE_UPDATE }));
    vi.stubGlobal("fetch", () => Promise.resolve(new Response("{}", { status: 200 })));
    const dispatch = store.updateNow("agent-a");

    store.reset();

    expect(store.isUpdating("agent-a")).toBe(true);
    expect((await dispatch).isOk).toBe(true);
  });
});

describe("a stopped machine's update state", () => {
  function storeWith(liveness: Record<string, string>, updates: UiWorkspaceUpdatesMessage["updates"]): UpdatesStore {
    const store = new UpdatesStore((agentId) => liveness[agentId] ?? "");
    store.applyUpdatesMessage(message(updates));
    return store;
  }

  it.each(["STOPPED", "STOPPING"])(
    "shows nothing while %s that needs the machine to answer, and all of it again once it runs",
    (stoppedLiveness) => {
      const liveness: Record<string, string> = { "agent-a": stoppedLiveness };
      const store = storeWith(liveness, {
        "agent-a": {
          ...OUT_OF_DATE_UPDATE,
          verdict: "NEEDS_DECISION",
          is_decision_pending: true,
          is_scheduled: true,
          needs_sign_in: true,
          chat_agent_id: "agent-chat",
          success_note_version: "minds-v0.4.0",
        },
      });

      expect(store.publishedFor("agent-a")).toBeNull();
      expect(updateBadgeFor(store.publishedFor("agent-a"), store.isUpdating("agent-a"))).toBeNull();
      expect(pillState(store.forAgent("agent-a"), false)).toBe("none");
      expect(store.updatableAgentIds()).toEqual([]);

      liveness["agent-a"] = "RUNNING";
      expect(updateBadgeFor(store.publishedFor("agent-a"), false)?.state).toBe("needs-decision");
    },
  );

  it("hides a run that reads as in progress, since nothing can be running in a stopped machine", () => {
    const store = storeWith({ "agent-a": "STOPPED" }, { "agent-a": { ...OUT_OF_DATE_UPDATE, activity: "RUNNING" } });
    expect(store.isUpdating("agent-a")).toBe(false);
  });

  it("keeps a landing apply whole, whose restart can read as a stop", () => {
    const applying = { ...OUT_OF_DATE_UPDATE, activity: "APPLYING" as const, chat_agent_id: "agent-chat" };
    const store = storeWith({ "agent-a": "STOPPING" }, { "agent-a": applying });
    expect(store.publishedFor("agent-a")).toEqual(applying);
    expect(store.isApplying("agent-a")).toBe(true);
  });

  it("keeps the facts that need nothing from the machine: an update that never went out, and recreation", () => {
    const store = storeWith(
      { "agent-a": "STOPPED", "agent-b": "STOPPED" },
      {
        "agent-a": {
          ...OUT_OF_DATE_UPDATE,
          dispatch_failure: "Couldn't start this workspace.",
          dispatch_failure_code: "NOT_RUNNING",
          verdict: "STUCK",
        },
        "agent-b": { ...OUT_OF_DATE_UPDATE, availability: "NEEDS_RECREATION", is_scheduled: true },
      },
    );

    expect(updateBadgeFor(store.publishedFor("agent-a"), false)).toMatchObject({
      state: "failed",
      tooltip: "Couldn't start this workspace.",
    });
    expect(store.publishedFor("agent-a")?.verdict).toBeUndefined();
    // The code decides whether the failure asks for a bug report and which remedies it offers.
    expect(recordedDispatchFailure(store.publishedFor("agent-a")!, false).code).toBe("NOT_RUNNING");
    expect(updateBadgeFor(store.publishedFor("agent-b"), false)?.state).toBe("needs-recreation");
    expect(store.publishedFor("agent-b")?.is_scheduled).toBeUndefined();
  });

  it("shows a press on a stopped machine as updating while the press starts it, past the claim's push", () => {
    const store = storeWith({ "agent-a": "STOPPED" }, { "agent-a": OUT_OF_DATE_UPDATE });
    vi.stubGlobal("fetch", () => new Promise<Response>(() => undefined));
    void store.updateNow("agent-a");
    expect(updateBadgeFor(store.publishedFor("agent-a"), store.isUpdating("agent-a"))?.state).toBe("updating");

    // The claim's push releases the press's optimistic hold before the machine reads as started.
    store.applyUpdatesMessage(message({ "agent-a": { ...OUT_OF_DATE_UPDATE, activity: "STARTING" } }));
    expect(store.isQuietWhileStopped("agent-a")).toBe(false);
    expect(updateBadgeFor(store.publishedFor("agent-a"), store.isUpdating("agent-a"))?.state).toBe("updating");
  });
});

describe("a dispatch failure's bug report", () => {
  it("offers none for a busy Updates chat, whose sentence says to try again once it is idle", () => {
    expect(isDispatchFailureReportable("CHAT_BUSY")).toBe(false);
  });

  it("offers none for a start the Updates chat did not answer, which may have started and is repeated by trying again", () => {
    expect(isDispatchFailureReportable("NO_ANSWER")).toBe(false);
  });
});

describe("update state predicates", () => {
  it("counts every live phase of a run as in flight, waiting included", () => {
    for (const activity of ["STARTING", "RUNNING", "WAITING", "APPLYING", "FINISHING"] as const) {
      expect(isRunInFlight({ ...OUT_OF_DATE_UPDATE, activity })).toBe(true);
    }
    for (const activity of ["IDLE", "STALLED"] as const) {
      expect(isRunInFlight({ ...OUT_OF_DATE_UPDATE, activity })).toBe(false);
    }
  });

  it("claims a machine has an update available only when it has read that it does", () => {
    expect(isUpdateOffered(OUT_OF_DATE_UPDATE)).toBe(true);
    expect(isUpdateOffered({ ...OUT_OF_DATE_UPDATE, availability: "SECURITY_UPDATE" })).toBe(true);
    for (const availability of ["UP_TO_DATE", "UNKNOWN", "APP_BEHIND", "PATCH_AVAILABLE", "NEEDS_RECREATION"] as const) {
      expect(isUpdateOffered({ ...OUT_OF_DATE_UPDATE, availability })).toBe(false);
    }
  });

  it("stops saying a machine is behind once its run is in flight", () => {
    expect(pillState(OUT_OF_DATE_UPDATE, false)).toBe("out-of-date");
    expect(pillState(OUT_OF_DATE_UPDATE, true)).toBe("updating");
    expect(pillState({ ...OUT_OF_DATE_UPDATE, availability: "UNKNOWN" }, false)).toBe("none");
  });

  it("says a machine below the security floor has a security update, until its run is in flight", () => {
    const security = { ...OUT_OF_DATE_UPDATE, current_version: "minds-v0.9.0-rc.1", supported_version: "minds-v0.9.0", availability: "SECURITY_UPDATE" as const };
    expect(pillState(security, false)).toBe("security-update");
    expect(pillState(security, true)).toBe("updating");
    expect(isUpdateDispatchable(security)).toBe(true);
  });

  it("says a machine needs recreating, below a run in flight", () => {
    const tooOld = { ...OUT_OF_DATE_UPDATE, availability: "NEEDS_RECREATION" as const };
    expect(pillState(tooOld, false)).toBe("needs-recreation");
    expect(pillState(tooOld, true)).toBe("updating");
  });

  it("never prompts for a patch, but still lets the user take it", () => {
    const patch = { ...OUT_OF_DATE_UPDATE, availability: "PATCH_AVAILABLE" as const };
    expect(isUpdateOffered(patch)).toBe(false);
    expect(pillState(patch, false)).toBe("none");
    expect(isUpdateDispatchable(patch)).toBe(true);
  });

  it("will still send the update agent into a machine it could not read", () => {
    // From unknown, the offer is the check: the agent reads the machine's own upstream.
    expect(isUpdateDispatchable({ ...OUT_OF_DATE_UPDATE, availability: "UNKNOWN" })).toBe(true);
    expect(isUpdateDispatchable(OUT_OF_DATE_UPDATE)).toBe(true);
    for (const availability of ["UP_TO_DATE", "APP_BEHIND", "NEEDS_RECREATION"] as const) {
      expect(isUpdateDispatchable({ ...OUT_OF_DATE_UPDATE, availability })).toBe(false);
    }
  });

  it("reports every way a run can end short as one outcome: check in with the agent", () => {
    for (const verdict of ["STUCK", "REFUSED", "NEEDS_RECREATION"] as const) {
      expect(updateRunOutcome({ ...OUT_OF_DATE_UPDATE, verdict })).toBe("failed");
    }
    expect(updateRunOutcome({ ...OUT_OF_DATE_UPDATE, activity: "STALLED" })).toBe("failed");
  });

  it("reports an update that never went out ahead of an earlier run's outcome", () => {
    const update = { ...OUT_OF_DATE_UPDATE, verdict: "STUCK" as const, dispatch_failure: "Couldn't start this workspace." };
    expect(updateRunOutcome(update)).toBe("not-started");
  });
});

describe("updateBadgeFor", () => {
  const UNKNOWN = {
    ...OUT_OF_DATE_UPDATE,
    availability: "UNKNOWN" as const,
    current_version: "",
    unknown_reason: "NO_MACHINE_VERSION" as const,
  };

  it("says the machine is unreadable only when the machine is the side with no version", () => {
    const devBuild = updateBadgeFor(
      { ...UNKNOWN, current_version: "minds-v0.3.9", unknown_reason: "NO_APP_VERSION" },
      false,
    );
    expect(devBuild?.label).toBe("Version unknown");
    expect(devBuild?.tooltip).not.toContain("this workspace");

    const unreadable = updateBadgeFor(UNKNOWN, false);
    expect(unreadable?.tooltip).toContain("this workspace");
  });

  it("does not blame the app's build for a workspace that has read no version for its release channel", () => {
    const justContacted = updateBadgeFor(
      { ...UNKNOWN, current_version: "minds-v0.3.9", unknown_reason: "NO_CHANNEL_VERSION" },
      false,
    );

    expect(justContacted?.label).toBe("Version unknown");
    expect(justContacted?.tooltip).toBe(
      "This workspace hasn't read which version its release channel is on yet — open to check",
    );
  });

  it("shows the run in flight ahead of everything the detection sweep says", () => {
    const badge = updateBadgeFor({ ...OUT_OF_DATE_UPDATE, activity: "APPLYING" }, true);
    expect(badge).toMatchObject({ state: "updating", label: "Updating…", isSpinnerShown: true });
  });

  it("tells the prepare phase from the apply, which are the two things a run does", () => {
    const preparing = updateBadgeFor({ ...OUT_OF_DATE_UPDATE, activity: "RUNNING" }, true);
    const applying = updateBadgeFor({ ...OUT_OF_DATE_UPDATE, activity: "APPLYING" }, true);
    expect(preparing?.label).toBe("Preparing update…");
    expect(applying?.label).toBe("Updating…");
  });

  it("says a landed update is finishing, not preparing again, until its verdict", () => {
    const badge = updateBadgeFor({ ...OUT_OF_DATE_UPDATE, activity: "FINISHING" }, true);
    expect(badge).toMatchObject({ state: "updating", label: "Finishing update…", isSpinnerShown: true });
  });

  it("says a recorded hold is waiting on a decision, and leads with the run's own line", () => {
    const held = {
      ...OUT_OF_DATE_UPDATE,
      activity: "WAITING" as const,
      is_hold_recorded: true,
      hold_detail: "Waiting for you to confirm minds-v0.9.1, which is newer than Imbue Studio.",
    };
    const badge = updateBadgeFor(held, true);
    expect(badge?.state).toBe("waiting");
    expect(badge?.tooltip).toContain("waiting for your go-ahead");
    const notice = updateActivityNotice(held);
    expect(notice.message.startsWith("Waiting for you to confirm minds-v0.9.1, which is newer than Imbue Studio.")).toBe(true);
    expect(notice.message).toContain("waiting for your go-ahead");
    expect(notice.isWaiting).toBe(false);
  });

  it("says a waiting run is the reader's move, not a spinner", () => {
    const badge = updateBadgeFor({ ...OUT_OF_DATE_UPDATE, activity: "WAITING" }, true);
    expect(badge).toMatchObject({ state: "waiting", tone: "warn", label: "Update needs a decision", isSpinnerShown: false });
  });

  it("keeps a failed run visible over a machine that is still out of date", () => {
    const badge = updateBadgeFor({ ...OUT_OF_DATE_UPDATE, verdict: "STUCK" }, false);
    expect(badge).toMatchObject({ state: "failed", tone: "error", label: "Update didn't finish" });
  });

  it("says an update that never went out didn't start, ahead of an earlier run's outcome", () => {
    const badge = updateBadgeFor(
      { ...OUT_OF_DATE_UPDATE, verdict: "STUCK", dispatch_failure: "Couldn't reach this workspace to start the update." },
      false,
    );
    expect(badge).toMatchObject({
      state: "failed",
      tone: "error",
      label: "Update didn't start",
      tooltip: "Couldn't reach this workspace to start the update.",
    });
  });

  it("badges a machine below the in-place cutoff as needing recreation, not as an update offer", () => {
    const badge = updateBadgeFor({ ...OUT_OF_DATE_UPDATE, availability: "NEEDS_RECREATION", is_scheduled: true }, false);
    expect(badge).toMatchObject({ state: "needs-recreation", tone: "warn", label: "Recreate to update" });
  });

  it("badges a security update more strongly than an ordinary offer, and an armed one not at all", () => {
    const security = { ...OUT_OF_DATE_UPDATE, availability: "SECURITY_UPDATE" as const };
    expect(updateBadgeFor(security, false)).toMatchObject({ state: "security-update", tone: "error" });
    expect(updateBadgeFor(OUT_OF_DATE_UPDATE, false)?.tone).toBe("warn");
    expect(updateBadgeFor({ ...security, is_scheduled: true }, false)).toBeNull();
    expect(updateBadgeFor({ ...security, activity: "RUNNING" }, true)?.state).toBe("updating");
  });

  it("badges a standing offer, and a scheduled one not at all", () => {
    expect(updateBadgeFor(OUT_OF_DATE_UPDATE, false)?.state).toBe("out-of-date");
    expect(updateBadgeFor({ ...OUT_OF_DATE_UPDATE, is_scheduled: true }, false)).toBeNull();
    expect(updateBadgeFor({ ...OUT_OF_DATE_UPDATE, availability: "UP_TO_DATE", is_scheduled: true }, false)).toBeNull();
    // A version it cannot read is still said, scheduled or not.
    expect(updateBadgeFor({ ...OUT_OF_DATE_UPDATE, availability: "UNKNOWN", is_scheduled: true }, false)?.state).toBe(
      "unknown",
    );
  });

  it("shows nothing for a machine that is simply up to date", () => {
    expect(updateBadgeFor({ ...OUT_OF_DATE_UPDATE, availability: "UP_TO_DATE" }, false)).toBeNull();
  });

  it("shows nothing for a machine behind only by a patch", () => {
    expect(updateBadgeFor({ ...OUT_OF_DATE_UPDATE, availability: "PATCH_AVAILABLE" }, false)).toBeNull();
  });
});

describe("an update that landed with a note for the reader", () => {
  it("keeps a neutral badge of its own, since detection puts the machine back at up to date", () => {
    // Not a failure, and detection reads the machine as current again, so
    // nothing else would open the Updates tab carrying the note.
    const badge = updateBadgeFor(
      { ...OUT_OF_DATE_UPDATE, availability: "UP_TO_DATE", verdict: "UPDATED_WITH_REBUILD_ITEMS" },
      false,
    );
    expect(badge).not.toBeNull();
    expect(badge?.tone).toBe("neutral");
    expect(badge?.state).toBe("needs-attention");
  });
});

describe("updateActivityNotice", () => {
  // STARTING can last minutes for a stopped machine, and its chat does not
  // exist yet.
  it("waits while the agent is still being created", () => {
    expect(updateActivityNotice({ ...OUT_OF_DATE_UPDATE, activity: "STARTING" }).isWaiting).toBe(true);
  });

  it("says a landed update is in place while its agent finishes, not that it is preparing again", () => {
    const notice = updateActivityNotice({ ...OUT_OF_DATE_UPDATE, activity: "FINISHING" });
    expect(notice.isWaiting).toBe(false);
    expect(notice.message).toContain("is in place");
    expect(notice.message).not.toContain("Preparing");
  });

  it.each(["RUNNING", "WAITING", "FINISHING", "STALLED"] as const)(
    "never names a %s run's chat by its agent's internal name, which the chat list does not show",
    (activity) => {
      const notice = updateActivityNotice({ ...OUT_OF_DATE_UPDATE, activity, chat_agent_name: "Update-to-v041" });
      expect(notice.isWaiting).toBe(false);
      expect(notice.message).not.toContain("Update-to-v041");
    },
  );

  it("names the version a run was given an explicit target for", () => {
    const running = updateActivityNotice({
      ...OUT_OF_DATE_UPDATE,
      activity: "RUNNING",
      target_override: "main",
    });
    expect(running.message).toContain("Preparing the update to main");
    const applying = updateActivityNotice({ ...OUT_OF_DATE_UPDATE, activity: "APPLYING", target_override: "main" });
    expect(applying.message).toContain("to main");
  });

  it("says nothing at all for a machine with no run in flight", () => {
    expect(updateActivityNotice(OUT_OF_DATE_UPDATE).message).toBe("");
  });

  it("waits from the press, not from the first frame that agrees", () => {
    // The Updates tab drops its buttons the moment the row locks, so the press itself
    // must already show something.
    expect(updateActivityNotice(OUT_OF_DATE_UPDATE, true)).toEqual(updateActivityNotice({ ...OUT_OF_DATE_UPDATE, activity: "STARTING" }));
  });

  it("lets the pushed state win once it has something more specific to say", () => {
    const applying = updateActivityNotice({ ...OUT_OF_DATE_UPDATE, activity: "APPLYING" }, true);
    expect(applying.message).toContain("services restart");
    expect(applying.isWaiting).toBe(false);
  });
});

describe("updateBadgeFor before the backend has read a machine", () => {
  // The map is empty for the first seconds after launch; badging "Version
  // unknown" there states a verdict nobody reached.
  it("says nothing about a machine the backend has not published a reading for", () => {
    const store = new UpdatesStore();
    expect(store.publishedFor("agent-never-seen")).toBeNull();
    expect(updateBadgeFor(store.publishedFor("agent-never-seen"), false)).toBeNull();
  });

  it("still locks the row on a dispatch this window just made", () => {
    expect(updateBadgeFor(null, true)).toMatchObject({ state: "updating", label: "Preparing update…" });
  });
});

describe("choosing a specific version", () => {
  it("sends the chosen ref with the dispatch", async () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage(message({ "agent-a": OUT_OF_DATE_UPDATE }));
    const bodies: unknown[] = [];
    vi.stubGlobal("fetch", (_url: string, init?: RequestInit) => {
      bodies.push(JSON.parse(String(init?.body)));
      return Promise.resolve(new Response("{}", { status: 200 }));
    });

    await store.updateNow("agent-a", "minds-v0.5.0");

    expect(bodies[0]).toMatchObject({ target_ref: "minds-v0.5.0" });
  });

  it("names a build pinned to a branch the way the agent's fetch sees it, and a release not at all", () => {
    // A dev build's branch only resolves in the workspace as upstream/<branch>
    // (main is understood bare).
    expect(devBuildTargetRef("minds-v0.4.1")).toBe("");
    expect(devBuildTargetRef("")).toBe("");
    expect(devBuildTargetRef("main")).toBe("main");
    expect(devBuildTargetRef("gabriel/some-branch")).toBe("upstream/gabriel/some-branch");
  });
});

describe("displayVersion", () => {
  it("drops the tag prefix from a release and leaves every other ref as it is", () => {
    expect(displayVersion("minds-v0.8.2")).toBe("v0.8.2");
    expect(displayVersion("minds-v0.4.0-rc1")).toBe("v0.4.0-rc1");
    expect(displayVersion("main")).toBe("main");
    expect(displayVersion("upstream/gabriel/some-branch")).toBe("upstream/gabriel/some-branch");
    expect(displayVersion("minds-feature")).toBe("minds-feature");
    expect(displayVersion("")).toBe("");
  });
});

describe("a refused bulk update", () => {
  it("names the action that failed and keeps the route's words for the details", () => {
    const refusal = bulkUpdateRefusal("schedule", {
      isOk: false,
      status: 500,
      error: "HTTP 500",
      detail: "",
      code: "",
    });

    expect(refusal.isReconnectNeeded).toBe(false);
    expect(refusal.error.message).toBe("Couldn't schedule these updates. Try again. If this persists, report a bug.");
    expect(refusal.error.details).toContain("HTTP 500");
    expect(bulkUpdateRefusal("now", { isOk: false, status: 503, error: "Updates are not available", detail: "", code: "" }).error.message).toBe(
      "Couldn't start these updates. Try again. If this persists, report a bug.",
    );
  });

  it("asks for a restart when this window's own login with the app has lapsed", () => {
    const refusal = bulkUpdateRefusal("now", { isOk: false, status: 401, error: "Not authenticated", detail: "", code: "" });

    expect(refusal.isReconnectNeeded).toBe(true);
    expect(refusal.error.message).toBe("Imbue Studio needs to restart to reconnect this window.");
    expect(refusal.error.details).toContain("Not authenticated");
  });
});

describe("auto-update's quiet surfaces", () => {
  it("says nothing about a behind machine auto-update will arm itself, on the row or the titlebar", () => {
    // Behind and not armed yet: the next sweep arms it, and saying "Update
    // available" meanwhile would offer the user a job the app has taken on.
    expect(updateBadgeFor(OUT_OF_DATE_UPDATE, false, true)).toBeNull();
    expect(pillState(OUT_OF_DATE_UPDATE, false, true)).toBe("none");
    // The same machine without auto-update is an offer.
    expect(updateBadgeFor(OUT_OF_DATE_UPDATE, false, false)?.state).toBe("out-of-date");
    expect(pillState(OUT_OF_DATE_UPDATE, false, false)).toBe("out-of-date");
  });

  it.each([true, false])(
    "keeps a skipped release quiet, with a neutral badge into the Updates tab (auto-update %s)",
    (isAutoUpdateEnabled) => {
      const skipped = { ...OUT_OF_DATE_UPDATE, is_update_skipped: true, needs_sign_in: true };
      expect(updateBadgeFor(skipped, false, isAutoUpdateEnabled)).toMatchObject({
        state: "skipped",
        tone: "neutral",
        label: "Skipped v0.4.1",
      });
      expect(pillState(skipped, false, isAutoUpdateEnabled)).toBe("none");
    },
  );

  it("still says a machine read behind earlier and stopped since is behind, since the sweep cannot arm it", () => {
    const stopped = { ...OUT_OF_DATE_UPDATE, is_workspace_readable: false };
    expect(updateBadgeFor(stopped, false, true)?.state).toBe("out-of-date");
    expect(pillState(stopped, false, true)).toBe("out-of-date");
  });

  it("says a machine is behind when its update will not be armed with nobody asking", () => {
    // A release a run already went out for is not armed again, so nothing else would ever say it is behind.
    const attempted = { ...OUT_OF_DATE_UPDATE, will_self_arm: false };
    expect(updateBadgeFor(attempted, false, true)?.state).toBe("out-of-date");
    expect(pillState(attempted, false, true)).toBe("out-of-date");
  });

  it("says a machine that cannot be armed needs a sign-in", () => {
    const refused = { ...OUT_OF_DATE_UPDATE, needs_sign_in: true };
    const badge = updateBadgeFor(refused, false, true);
    expect(badge).toMatchObject({ state: "needs-sign-in", label: "Needs sign-in to auto-update" });
    expect(pillState(refused, false, true)).toBe("needs-sign-in");
    // A run in flight is the newer news.
    expect(pillState(refused, true, true)).toBe("updating");
  });

  it("keeps the standing facts auto-update cannot fix: recreation and a landed update's note", () => {
    const tooOld = { ...OUT_OF_DATE_UPDATE, availability: "NEEDS_RECREATION" as const };
    expect(updateBadgeFor(tooOld, false, true)?.state).toBe("needs-recreation");
    expect(pillState(tooOld, false, true)).toBe("needs-recreation");
    const withNote = { ...OUT_OF_DATE_UPDATE, availability: "UP_TO_DATE" as const, verdict: "UPDATED_WITH_REBUILD_ITEMS" as const };
    expect(updateBadgeFor(withNote, false, true)?.state).toBe("needs-attention");
  });

  it("treats a security update as auto-update's to schedule, unless it cannot", () => {
    const security = { ...OUT_OF_DATE_UPDATE, availability: "SECURITY_UPDATE" as const, is_workspace_readable: true };
    expect(updateBadgeFor(security, false, true)).toBeNull();
    expect(pillState(security, false, true)).toBe("none");
    const unarmable = { ...security, needs_sign_in: true };
    expect(updateBadgeFor(unarmable, false, true)?.state).toBe("needs-sign-in");
    expect(updateBadgeFor(security, false, false)).toMatchObject({ state: "security-update", tone: "error" });
    expect(pillState(security, false, false)).toBe("security-update");
  });

  it("keeps a failed run visible under auto-update", () => {
    const failed = { ...OUT_OF_DATE_UPDATE, verdict: "STUCK" as const, chat_agent_id: "agent-chat" };
    expect(updateBadgeFor(failed, false, true)?.state).toBe("failed");
  });

  it("says why a machine the workspace would not let auto-update arm is still behind", () => {
    const refused = { ...OUT_OF_DATE_UPDATE, dispatch_failure: "This workspace can't run scheduled updates. Update it now instead." };
    expect(updateBadgeFor(refused, false, true)?.state).toBe("failed");
    expect(pillState(refused, false, true)).toBe("not-started");
  });
});

describe("a run that ended needing the user's decision", () => {
  const PENDING = {
    ...OUT_OF_DATE_UPDATE,
    verdict: "NEEDS_DECISION" as const,
    is_decision_pending: true,
    chat_agent_id: "agent-lead",
  };

  it("is its own state, not a failure", () => {
    expect(isFailureVerdict("NEEDS_DECISION")).toBe(false);
    expect(updateRunOutcome(PENDING)).toBe("needs-decision");
    expect(updateBadgeFor(PENDING, false)).toMatchObject({ state: "needs-decision", tone: "warn" });
  });

  it("outranks the machine still reading behind", () => {
    expect(updateBadgeFor(PENDING, false, true)?.state).toBe("needs-decision");
  });
});

describe("the schedule's lines", () => {
  /** A reader's clock at a fixed offset (minutes east of UTC). */
  function readerAt(utcOffsetMinutes: number): { utcOffsetMinutesAt: () => number } {
    return { utcOffsetMinutesAt: () => utcOffsetMinutes };
  }
  /** The window fields of a schedule whose three-hour window opens at `opensAt`. */
  function windowOpeningAt(opensAt: string): { schedule_window_opens_at: number; schedule_window_closes_at: number } {
    const opensAtSeconds = Date.parse(opensAt) / 1000;
    return { schedule_window_opens_at: opensAtSeconds, schedule_window_closes_at: opensAtSeconds + 3 * 60 * 60 };
  }
  // 1:00 AM-4:00 AM in Los Angeles under daylight saving (UTC-7).
  const PACIFIC_DAYLIGHT = readerAt(-7 * 60);
  const ARMED = {
    ...OUT_OF_DATE_UPDATE,
    is_scheduled: true,
    ...windowOpeningAt("2026-10-21T08:00:00Z"),
  };

  it("names the window written into the workspace in the reader's own local time", () => {
    expect(scheduledLine(ARMED, "2:00 AM-5:00 AM", false, PACIFIC_DAYLIGHT)).toBe(
      "Scheduled to update during the next quiet hours (1:00 AM-4:00 AM).",
    );
    // A half-hour zone east of UTC reads the same window in the afternoon.
    expect(scheduledLine(ARMED, "2:00 AM-5:00 AM", false, readerAt(5 * 60 + 30))).toContain("(1:30 PM-4:30 PM)");
    // A window that runs past the reader's midnight.
    expect(
      scheduledLine({ ...ARMED, ...windowOpeningAt("2026-10-21T06:00:00Z") }, "", false, PACIFIC_DAYLIGHT),
    ).toContain("(11:00 PM-2:00 AM)");
    // A schedule read with no window falls back to the app's.
    expect(
      scheduledLine({ ...ARMED, schedule_window_opens_at: null }, "2:00 AM-5:00 AM", false, PACIFIC_DAYLIGHT),
    ).toContain("(2:00 AM-5:00 AM)");
  });

  it("reads the window at the reader's offset when it opens, across a daylight-saving change", () => {
    // Los Angeles falls back at 09:00 UTC: a window that opens at 10:00 UTC opens at 2:00 AM, past the change.
    const fallBack = new Date("2026-11-01T09:00:00Z");
    const reader = { utcOffsetMinutesAt: (instant: Date) => (instant < fallBack ? -7 * 60 : -8 * 60) };
    expect(scheduledLine({ ...ARMED, ...windowOpeningAt("2026-11-01T10:00:00Z") }, "", false, reader)).toContain(
      "(2:00 AM-5:00 AM)",
    );
  });

  it("names a version the user typed, and says of auto-update's own schedule that nothing is asked", () => {
    const autoArmed = { ...ARMED, is_schedule_auto_armed: true };
    const line = scheduledLine({ ...autoArmed, override_ref: "minds-v0.9.1" }, "", true, PACIFIC_DAYLIGHT);
    expect(line).toContain("to v0.9.1");
    expect(line).toContain("No action is needed.");
    // A sign-in is asked of the reader, beside this line.
    expect(scheduledLine({ ...autoArmed, needs_sign_in: true }, "", true, PACIFIC_DAYLIGHT)).not.toContain(
      "No action is needed.",
    );
    // One the user armed is theirs, under auto-update too.
    expect(scheduledLine(ARMED, "", true, PACIFIC_DAYLIGHT)).toBe(
      "Scheduled to update during the next quiet hours (1:00 AM-4:00 AM).",
    );
  });

  it.each([
    ["nothing is armed", { ...OUT_OF_DATE_UPDATE }, ""],
    ["the supported version is armed", { ...ARMED }, null],
    ["the supported version is armed by name", { ...ARMED, override_ref: "minds-v0.4.1" }, null],
    ["another version is armed", { ...ARMED, override_ref: "upstream/some-branch" }, "minds-v0.4.1"],
    [
      "another version is armed on a dev build",
      { ...ARMED, supported_version: "gabe/some-branch", override_ref: "main" },
      "upstream/gabe/some-branch",
    ],
    [
      "another version is armed on a dev build, by its branch",
      { ...ARMED, supported_version: "gabe/some-branch", override_ref: "upstream/gabe/some-branch" },
      null,
    ],
    [
      "another version is armed in a workspace already on the supported version",
      { ...ARMED, availability: "UP_TO_DATE", override_ref: "upstream/some-branch" },
      null,
    ],
    [
      "another version is armed in a workspace ahead of the supported version",
      { ...ARMED, availability: "APP_BEHIND", override_ref: "upstream/some-branch" },
      null,
    ],
  ] as const)("names what the plain schedule sends when %s", (_case, update, expected) => {
    expect(plainScheduleTargetRef(update as UiWorkspaceUpdate)).toBe(expected);
  });

  it("adds the skip line only after a window passed without a start", () => {
    expect(scheduleSkipLine(ARMED)).toBe("");
    const skipped = scheduleSkipLine({
      ...ARMED,
      last_skip_reason: "No AI account was signed in to this workspace during the last quiet hours.",
    });
    expect(skipped.startsWith("No AI account was signed in")).toBe(true);
    expect(skipped).toContain("try again during the next quiet hours");
  });
});

describe("UpdatesStore's auto-update and sign-in", () => {
  it("reads whether auto-update is on from every frame", () => {
    const store = new UpdatesStore();
    store.applyUpdatesMessage({ ...message({}), is_auto_update_enabled: true });
    expect(store.isAutoUpdateEnabled).toBe(true);
    store.applyUpdatesMessage(message({}));
    expect(store.isAutoUpdateEnabled).toBe(false);
  });

  it("keeps a refused sign-in for the next surface to say, until the next ask", async () => {
    const store = new UpdatesStore();
    let status = 502;
    vi.stubGlobal("fetch", () =>
      Promise.resolve(new Response(JSON.stringify({ error: "Couldn't open a chat in this workspace." }), { status })),
    );

    await store.signIn("agent-a");
    expect(store.signInFailureFor("agent-a")?.error).toBe("Couldn't open a chat in this workspace.");
    expect(store.signInFailureFor("agent-b")).toBeNull();

    status = 200;
    await store.signIn("agent-a");
    expect(store.signInFailureFor("agent-a")).toBeNull();
  });
});

describe("the kernel fix action", () => {
  it("reads a refusal the reader may go past, with the chats in the way", async () => {
    const store = new UpdatesStore();
    const bodies: string[] = [];
    vi.stubGlobal("fetch", (_url: string, init: RequestInit) => {
      bodies.push(String(init.body));
      return Promise.resolve(
        new Response(
          JSON.stringify({ error: "A chat is still working.", is_force_offered: true, running_chats: ["chat-one"] }),
          { status: 409 },
        ),
      );
    });

    const refused = await store.applyKernelFix("agent-a");

    expect(refused).toEqual({
      isOk: false,
      status: 409,
      error: "A chat is still working.",
      detail: "",
      code: "",
      isForceOffered: true,
      runningChats: ["chat-one"],
    });
    expect(bodies).toEqual([JSON.stringify({ force: false })]);
  });

  it("shows a refusal the route worded as its own sentence, asking for no report", async () => {
    const store = new UpdatesStore();
    const inFlight = "An update is running in this workspace. Restart the machine once it finishes.";
    vi.stubGlobal("fetch", () =>
      Promise.resolve(
        new Response(
          JSON.stringify({ error: inFlight, code: "UPDATE_IN_FLIGHT", is_force_offered: false, running_chats: [] }),
          { status: 409 },
        ),
      ),
    );

    const error = updateActionError(await store.applyKernelFix("agent-a"), "Couldn't restart this machine");

    expect(error.message).toBe(inFlight);
    expect(isDispatchFailureReportable(error.code)).toBe(false);
  });

  it("shows nothing but the status and the route's words when the route sent no detail", async () => {
    const store = new UpdatesStore();
    vi.stubGlobal("fetch", () =>
      Promise.resolve(
        new Response(JSON.stringify({ error: "No space left on device" }), { status: 500 }),
      ),
    );

    const error = updateActionError(
      await store.setAutoUpdateOverride("agent-a", null),
      "Couldn't save the auto-update setting",
    );

    expect(error.detail).toBe("HTTP 500\nNo space left on device");
  });

  it("sends the go-ahead past the chats as a forced press", async () => {
    const store = new UpdatesStore();
    const bodies: string[] = [];
    vi.stubGlobal("fetch", (_url: string, init: RequestInit) => {
      bodies.push(String(init.body));
      return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    });

    const result = await store.applyKernelFix("agent-a", true);

    expect(result.isOk).toBe(true);
    expect(bodies).toEqual([JSON.stringify({ force: true })]);
  });

  it("badges the kernel restart on offer only once the template is settled", () => {
    const kernel = {
      status: "VULNERABLE" as const,
      running_kernel: "6.12.96+deb13-cloud-arm64",
      fixed_version: "6.12.113-1",
      is_fix_offered: true,
      activity: "IDLE" as const,
    };
    const current = { ...OUT_OF_DATE_UPDATE, availability: "UP_TO_DATE" as const, kernel };
    expect(updateBadgeFor(current, false)).toMatchObject({ state: "kernel-update", tone: "error", label: "Security update" });
    expect(updateBadgeFor({ ...OUT_OF_DATE_UPDATE, kernel }, false)?.state).toBe("out-of-date");
    expect(updateBadgeFor({ ...current, kernel: { ...kernel, activity: "INSTALLING" } }, false)?.state).toBe(
      "kernel-restarting",
    );
  });
});

describe("what a workspace's machine says of its own software, from the machine to the store", () => {
  const AGENT = "agent-" + "c".repeat(32);
  const MACHINE = `/ui/api/passthrough/machine/${AGENT}/doorway/v1`;

  /** A store over the desktop's adapter, whose one workspace holds its own update settings, and whose machine's
   * doorway names `operations` and holds `update`. Its first read of the workspace has ended. */
  async function harness(update: MachineUpdate, operations: string[]) {
    const world = { liveness: "RUNNING" };
    const sent: string[] = [];
    const platform = platformOverFetch(async (path, init) => {
      const route = path.split("?")[0];
      if (isWorkspaceStatusRequest(path)) return workspaceStatusResponse(["update.read"], { compatibility: 1 });
      if (route.endsWith("/api/workspace/update")) return forwardedResponse(updateStateDocument());
      if (isMachineStatusRequest(path))
        return doorwayStatusResponse(operations, { package_version: update.installed_version });
      if (!route.startsWith(MACHINE)) return forwardedResponse({ detail: "Not Found" }, 404);
      sent.push(`${init?.method ?? "GET"} ${route.slice(MACHINE.length)}`);
      return route === `${MACHINE}/update` ? forwardedResponse(update) : forwardedResponse({ detail: "Not Found" }, 404);
    });
    const store = new UpdatesStore(() => world.liveness, platform);
    store.applyUpdateFactsMessage({
      type: "workspace_update_facts",
      facts: { [AGENT]: { row_state: null } },
      update_window: "2:00 AM-5:00 AM",
    });
    for (let turn = 0; turn < 10; turn += 1) await settle();
    return { store, world, sent };
  }

  it("is read with the workspace's row, by the one read of the machine's update, and worded from what it said", async () => {
    const wentBack = machineUpdate({
      last_run: machineUpdateRun({ outcome: "ROLLED_BACK", log_tail: "the update to 0.3.0 ended as ROLLED_BACK\n" }),
    });
    const { store, sent } = await harness(wentBack, ["snapshot", "update"]);

    expect(store.forAgent(AGENT).release_channel).toBe("stable");
    expect(machineSoftwareLinesFor(store.forAgent(AGENT).machine ?? null)).toEqual({
      versionLine: "This workspace's machine software is on version 0.2.0.",
      unappliedLine: "Its last update didn't apply.",
      details: "the update to 0.3.0 ended as ROLLED_BACK\n",
    });
    expect(sent).toEqual(["GET /update"]);
  });

  it("is nothing for a workspace whose machine's doorway names no update, and its machine is sent nothing", async () => {
    const { store, sent } = await harness(machineUpdate(), ["snapshot", "catalog"]);

    expect(store.forAgent(AGENT).release_channel).toBe("stable");
    expect(store.forAgent(AGENT).machine).toBeNull();
    expect(machineSoftwareLinesFor(store.forAgent(AGENT).machine ?? null)).toBeNull();
    expect(sent).toEqual([]);
  });

  it("is not shown for a stopped workspace, whose update state is held back until it starts", async () => {
    const { store, world } = await harness(machineUpdate(), ["snapshot", "update"]);
    expect(store.forAgent(AGENT).machine).toMatchObject({ installed_version: "0.2.0" });

    world.liveness = "STOPPED";

    expect(store.forAgent(AGENT).machine ?? null).toBeNull();
  });
});
