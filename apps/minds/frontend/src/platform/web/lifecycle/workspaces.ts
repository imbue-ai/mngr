// A workspace's machine on the web, where every operation is the connector's
// alone: a stop and a start are one request each, which the connector answers
// at once, and the operation then reads the machine until it has stopped or
// runs. Nothing is done inside the workspace before a stop: the machine's own
// power-down stops its services, and its boot starts them again.
//
// A restart is a stop followed by a start. The connector counts a machine as
// stopped only once its disks are uploaded, and accepts a start from stopped
// alone, so the restart waits for that.

import {
  MACHINE_CRASHED,
  MACHINE_RUNNING,
  MACHINE_STARTING,
  MACHINE_STOPPED,
  MACHINE_STOPPING,
} from "../../connector/machines";
import type { Machine } from "../../connector/machines";
import { readMachineSize } from "../../lifecycle/machineSize";
import type {
  Operation,
  OperationOptions,
  Schedule,
} from "../../lifecycle/operation";
import type {
  DestroyEnd,
  DestroyStep,
  LifecycleWorkspaces,
} from "../../lifecycle/workspaces";
import type { ClientResult } from "../../result";
import type {
  LifecycleContext,
  MachineFollowEnd,
  MachineOperations,
  MachineRunEnd,
  MachineRunStep,
} from "./context";
import { MACHINE_POLL_INTERVAL_MS } from "./context";
import {
  duplicateNameRefusal,
  hostNameSlugOf,
  nameWithoutHostNameRefusal,
} from "./duplicateName";
import {
  connectorRefusal,
  recordRefusal,
  refused,
  resizeRefusalOf,
  sentenceOf,
} from "./failures";
import type { FailedResult } from "./failures";
import { mappedOperation, runOperation, waitOn } from "./runningOperation";

const ACTIVE_STATE = "active";
const DESTROYED_STATE = "destroyed";
const HTTP_ACCEPTED = 202;
const HTTP_BAD_REQUEST = 400;
const HTTP_NOT_FOUND = 404;
const HTTP_CONFLICT = 409;
const HTTP_BAD_GATEWAY = 502;

/** How long a destroy this tab did not start is waited on before the page is
 * told it failed, and may ask for it again. */
export const DESTROY_CONFIRM_LIMIT_MS = 60_000;

export const NO_MACHINE_SENTENCE =
  "This workspace has no machine on Imbue Cloud under this account, so there is nothing to act on from here.";
export const BEING_CREATED_SENTENCE =
  "This workspace is still being created. Wait until it has been, then try again.";
const START_FAILED_SENTENCE = "The machine did not start.";
const STOP_LIMIT_SENTENCE =
  "The machine has not finished stopping. It may still be saving its disks: look again in a few minutes.";
const START_LIMIT_SENTENCE =
  "The machine has not finished starting. Look again in a few minutes.";
const CRASHED_SENTENCE =
  "The machine has failed and will not run again. Its backups can be restored into a new workspace from the Imbue Studio desktop app.";
const GONE_SENTENCE = "The machine is gone: the workspace was destroyed.";
/** What a start says of a machine that runs with a workspace that stays silent. */
export const NOT_ANSWERING_AFTER_START_SENTENCE =
  "The machine started, but the workspace is not answering. Restart it. A workspace created with an older version of Imbue Studio may need the desktop app to start it.";
const DESTROY_NOT_SEEN_SENTENCE =
  "The workspace's machine is still there. Destroy it again.";

type MachineRun = Promise<ClientResult<MachineRunEnd>>;
type StartedRun = Promise<
  ClientResult<Operation<MachineRunStep, MachineRunEnd>>
>;

function done<T>(body: T): ClientResult<T> {
  return { ok: true, status: 200, body };
}

function lastRunStep(result: ClientResult<MachineRunEnd>): MachineRunStep {
  return result.ok ? result.body.outcome : "failed";
}

/** A followed machine's end as an operation's: a lost connector is a failed
 * request, and everything else is how the operation itself ended. */
function runEndOf(followed: MachineFollowEnd): ClientResult<MachineRunEnd> {
  if (followed.kind === "ARRIVED") return done({ outcome: "done" });
  if (followed.kind === "LOST") return { ok: false, ...followed.outcome };
  return done({
    outcome: "failed",
    error: followed.kind === "GONE" ? GONE_SENTENCE : followed.error,
  });
}

/** A start's or a stop's end as the result the interface gives one: no body,
 * or the failure a page words. */
function plainEnd(end: ClientResult<MachineRunEnd>): ClientResult<null> {
  if (!end.ok) return end;
  return end.body.outcome === "done"
    ? done(null)
    : refused(HTTP_BAD_GATEWAY, end.body.error);
}

/** The operations on a machine that the workspaces group and the recovery
 * group share. Each is sent before its operation is handed out, so a request
 * the connector refuses is a refusal to begin. */
export interface MachineRuns {
  /** Start a machine, follow it until it runs, and wait for its workspace to
   * answer. */
  start(workspaceId: string, options?: OperationOptions): StartedRun;
  /** Stop a machine and follow it until it has stopped. */
  stop(workspaceId: string, options?: OperationOptions): StartedRun;
  /** Stop a machine that runs, then start it. A machine that is already
   * stopping, stopped or starting is taken from where it is. */
  restart(workspaceId: string, options?: OperationOptions): StartedRun;
  /** Follow a start this tab did not ask for, another tab's or another
   * client's, until the workspace answers. Null for a machine that is
   * neither starting nor running, which nothing is bringing up. */
  startUnderWay(
    workspaceId: string,
    options?: OperationOptions,
  ): Promise<Operation<MachineRunStep, MachineRunEnd> | null>;
}

/** The refusal of anything asked of a machine whose claim is still running,
 * or null for any other: the connector is still at work on it, and a stop or
 * a release would fail the create that is making it. */
function beingCreatedRefusal(machine: Machine | null): FailedResult | null {
  return machine?.is_claim_running === true
    ? refused(HTTP_CONFLICT, BEING_CREATED_SENTENCE)
    : null;
}

export function createMachineRuns(context: LifecycleContext): MachineRuns {
  const { machines } = context.deps;

  async function machineFor(
    workspaceId: string,
  ): Promise<ClientResult<Machine>> {
    const found = await machines.find(workspaceId);
    if (!found.ok) return connectorRefusal(found);
    if (found.body === null)
      return refused(HTTP_NOT_FOUND, NO_MACHINE_SENTENCE);
    return beingCreatedRefusal(found.body) ?? { ...found, body: found.body };
  }

  async function untilStopped(
    workspaceId: string,
    machine: Machine,
    schedule: Schedule,
    change: "stopped" | "stopped-to-restart",
  ): MachineRun {
    const stopped = runEndOf(
      await context.followMachine(
        machine.host_db_id,
        (read) => {
          if (read.status === MACHINE_STOPPED) return true;
          return read.status === MACHINE_CRASHED ? CRASHED_SENTENCE : null;
        },
        schedule,
        STOP_LIMIT_SENTENCE,
      ),
    );
    if (stopped.ok && stopped.body.outcome === "done")
      context.changed(workspaceId, change);
    return stopped;
  }

  /** Follow a machine that was asked to start, then its workspace. */
  async function untilAnswering(
    workspaceId: string,
    machine: Machine,
    schedule: Schedule,
  ): MachineRun {
    const followed = await context.followMachine(
      machine.host_db_id,
      (read) => {
        if (read.status === MACHINE_RUNNING) return true;
        // A start that fails puts the machine back to stopped, with why.
        if (read.status === MACHINE_STOPPED)
          return read.transition_error || START_FAILED_SENTENCE;
        return read.status === MACHINE_CRASHED ? CRASHED_SENTENCE : null;
      },
      schedule,
      START_LIMIT_SENTENCE,
    );
    if (followed.kind !== "ARRIVED") return runEndOf(followed);
    context.changed(workspaceId, "started");
    const reached = await context.waitForOwner(workspaceId, schedule);
    // A workspace that cannot be asked from here is not one that is known
    // not to answer: the machine runs, which is all that can be seen.
    return !reached.isOwner && reached.state === "NOT_ANSWERING"
      ? done({ outcome: "failed", error: NOT_ANSWERING_AFTER_START_SENTENCE })
      : done({ outcome: "done" });
  }

  function started<Kind extends "start" | "stop" | "restart">(
    workspaceId: string,
    kind: Kind,
    run: () => MachineRun,
  ): ClientResult<MachineOperations[Kind]> {
    return {
      ok: true,
      status: HTTP_ACCEPTED,
      body: context.track(
        workspaceId,
        kind,
        runOperation<MachineRunStep, MachineRunEnd>(
          workspaceId,
          "running",
          run,
          lastRunStep,
        ),
      ),
    };
  }

  return {
    async start(workspaceId, options) {
      const found = await machineFor(workspaceId);
      if (!found.ok) return found;
      const machine = found.body;
      const sent = await machines.start(machine.host_db_id);
      if (!sent.ok) return connectorRefusal(sent);
      const schedule = context.scheduleOf(options);
      return started(workspaceId, "start", () =>
        untilAnswering(workspaceId, machine, schedule),
      );
    },

    async stop(workspaceId, options) {
      const found = await machineFor(workspaceId);
      if (!found.ok) return found;
      const machine = found.body;
      const sent = await machines.stop(machine.host_db_id);
      if (!sent.ok) return connectorRefusal(sent);
      const schedule = context.scheduleOf(options);
      return started(workspaceId, "stop", () =>
        untilStopped(workspaceId, machine, schedule, "stopped"),
      );
    },

    async startUnderWay(workspaceId, options) {
      const found = await machines.find(workspaceId);
      const machine = found.ok ? found.body : null;
      if (
        machine === null ||
        (machine.status !== MACHINE_STARTING &&
          machine.status !== MACHINE_RUNNING)
      )
        return null;
      const schedule = context.scheduleOf(options);
      return runOperation<MachineRunStep, MachineRunEnd>(
        workspaceId,
        "running",
        () => untilAnswering(workspaceId, machine, schedule),
        lastRunStep,
      );
    },

    async restart(workspaceId, options) {
      const found = await machineFor(workspaceId);
      if (!found.ok) return found;
      const machine = found.body;
      if (machine.status === MACHINE_RUNNING) {
        const sent = await machines.stop(machine.host_db_id);
        if (!sent.ok) return connectorRefusal(sent);
      }
      const isStopFollowed =
        machine.status === MACHINE_RUNNING ||
        machine.status === MACHINE_STOPPING;
      const schedule = context.scheduleOf(options);
      return started(workspaceId, "restart", async () => {
        if (isStopFollowed) {
          const stopped = await untilStopped(
            workspaceId,
            machine,
            schedule,
            "stopped-to-restart",
          );
          if (!stopped.ok || stopped.body.outcome === "failed") return stopped;
        }
        if (machine.status !== MACHINE_STARTING) {
          const sent = await machines.start(machine.host_db_id);
          // The machine was stopped by now, so a start the connector refuses
          // is how the restart ended and not a refusal of it.
          if (!sent.ok)
            return sent.status === 0
              ? sent
              : done({
                  outcome: "failed",
                  error: sentenceOf(sent, START_FAILED_SENTENCE),
                });
        }
        return untilAnswering(workspaceId, machine, schedule);
      });
    },
  };
}

export function createWebWorkspaces(
  context: LifecycleContext,
  runs: MachineRuns,
): LifecycleWorkspaces {
  const { machines, records, reach } = context.deps;
  // workspace id -> the machine a release of this tab's did not succeed for.
  // The connector takes a machine off its list once it has begun to release
  // it, and answers a failure when the teardown then fails, so a destroy that
  // is tried again finds that machine only here.
  const unreleased = new Map<string, string>();

  /** Write the workspace's record destroyed when it is still found active:
   * the connector retires the record itself when it releases the machine. */
  async function recordDestroyed(
    workspaceId: string,
  ): Promise<ClientResult<null>> {
    const listed = await records.list();
    if (!listed.ok) return recordRefusal(listed.failure);
    const isStillActive = listed.value.some(
      (record) =>
        record.agent_id === workspaceId && record.state === ACTIVE_STATE,
    );
    if (isStillActive) {
      const written = await records.applyChange(workspaceId, {
        fields: { state: DESTROYED_STATE },
      });
      if (!written.ok) return recordRefusal(written.failure);
    }
    return done(null);
  }

  async function finishDestroy(
    workspaceId: string,
    report: (step: DestroyStep) => void,
  ): Promise<ClientResult<DestroyEnd>> {
    report("confirming");
    const recorded = await recordDestroyed(workspaceId);
    if (!recorded.ok) return recorded;
    reach.forget(workspaceId);
    context.changed(workspaceId, "destroyed");
    return done({ outcome: "done" });
  }

  function destroyOperation(
    workspaceId: string,
    run: (
      report: (step: DestroyStep) => void,
    ) => Promise<ClientResult<DestroyEnd>>,
  ): Operation<DestroyStep, DestroyEnd> {
    return context.track(
      workspaceId,
      "destroy",
      runOperation<DestroyStep, DestroyEnd>(
        workspaceId,
        "running",
        run,
        (result) => (result.ok ? result.body.outcome : "failed"),
      ),
    );
  }

  /** The refusal of a change to the record of a workspace whose claim is
   * still running, or null. A workspace the connector lists no machine for
   * runs where a desktop put it, and its record is changed as any is. */
  async function recordChangeRefusal(
    workspaceId: string,
  ): Promise<FailedResult | null> {
    const found = await machines.find(workspaceId);
    return found.ok ? beingCreatedRefusal(found.body) : connectorRefusal(found);
  }

  async function changeFields(
    workspaceId: string,
    fields: { display_name: string } | { color: string },
    change: "renamed" | "recoloured",
  ): Promise<ClientResult<unknown>> {
    const written = await records.applyChange(workspaceId, { fields });
    if (!written.ok) return recordRefusal(written.failure);
    context.changed(workspaceId, change);
    return done({});
  }

  return {
    // The interface hands a start and a stop no scheduler. They take one
    // here all the same, so that a test decides when their waits end.
    start: async (workspaceId: string, options?: OperationOptions) => {
      const begun = await runs.start(workspaceId, options);
      return begun.ok
        ? { ...begun, body: mappedOperation(begun.body, plainEnd) }
        : begun;
    },

    stop: async (workspaceId: string, options?: OperationOptions) => {
      const begun = await runs.stop(workspaceId, options);
      return begun.ok
        ? { ...begun, body: mappedOperation(begun.body, plainEnd) }
        : begun;
    },

    restart: runs.restart,

    async destroy(workspaceId) {
      const found = await machines.find(workspaceId);
      if (!found.ok) return connectorRefusal(found);
      const beingCreated = beingCreatedRefusal(found.body);
      if (beingCreated !== null) return beingCreated;
      const machineId =
        found.body?.host_db_id ?? unreleased.get(workspaceId) ?? null;
      if (machineId === null) {
        const refusal = await context.removalRefusal(workspaceId);
        if (refusal !== null) return refusal;
      }
      return {
        ok: true,
        status: HTTP_ACCEPTED,
        body: destroyOperation(workspaceId, async (report) => {
          // An Imbue Cloud workspace whose machine is already gone has only
          // its record left.
          if (machineId !== null) {
            const released = await machines.release(machineId);
            if (!released.ok) {
              unreleased.set(workspaceId, machineId);
              return connectorRefusal(released);
            }
            unreleased.delete(workspaceId);
          }
          return finishDestroy(workspaceId, report);
        }),
      };
    },

    destroyUnderWay(workspaceId, options) {
      const running = context.underWay(workspaceId, "destroy");
      if (running !== null) return running;
      // A destroy this tab is not running: another tab's, or this one's
      // before a reload. The release is one request, which goes on without
      // the tab, so the machine is watched for until it is gone.
      const schedule = context.scheduleOf(options);
      return destroyOperation(workspaceId, async (report) => {
        const deadline = context.now() + DESTROY_CONFIRM_LIMIT_MS;
        for (;;) {
          const found = await machines.find(workspaceId);
          if (found.ok && found.body === null)
            return (
              (await context.removalRefusal(workspaceId)) ??
              finishDestroy(workspaceId, report)
            );
          if (context.now() >= deadline)
            return found.ok
              ? refused(HTTP_BAD_GATEWAY, DESTROY_NOT_SEEN_SENTENCE)
              : connectorRefusal(found);
          await waitOn(schedule, MACHINE_POLL_INTERVAL_MS);
        }
      });
    },

    async resize(workspaceId, change) {
      const found = await machines.find(workspaceId);
      if (!found.ok) return connectorRefusal(found);
      if (found.body === null)
        return refused(HTTP_NOT_FOUND, NO_MACHINE_SENTENCE);
      const beingCreated = beingCreatedRefusal(found.body);
      if (beingCreated !== null) return beingCreated;
      const resized = await machines.resize(found.body.host_db_id, {
        ...(change.memory_gb === undefined
          ? {}
          : { target_memory_units: change.memory_gb }),
        ...(change.disk_gb === undefined
          ? {}
          : { target_disk_gb: change.disk_gb }),
      });
      if (!resized.ok) return resizeRefusalOf(resized);
      context.changed(workspaceId, "resized");
      // The connector only records the size: it applies at the machine's
      // next start, and nothing is restarted for it.
      return done({ is_restart_dispatched: false, operation_id: null });
    },

    async rename(workspaceId, name) {
      const trimmed = name.trim();
      if (trimmed === "")
        return refused(HTTP_BAD_REQUEST, "A workspace name is required.", {
          field: "name",
        });
      if (hostNameSlugOf(trimmed) === null)
        return nameWithoutHostNameRefusal("name");
      const beingCreated = await recordChangeRefusal(workspaceId);
      if (beingCreated !== null) return beingCreated;
      const duplicate = await duplicateNameRefusal(
        { records, machines },
        trimmed,
        workspaceId,
        "name",
      );
      if (duplicate !== null) return duplicate;
      return changeFields(workspaceId, { display_name: trimmed }, "renamed");
    },

    async recolour(workspaceId, color) {
      return (
        (await recordChangeRefusal(workspaceId)) ??
        changeFields(workspaceId, { color }, "recoloured")
      );
    },

    async machineSize(workspaceId, isResizeOfferIncluded) {
      return done(
        await readMachineSize(
          machines,
          workspaceId,
          isResizeOfferIncluded,
          context.underWay(workspaceId, "restart") !== null,
        ),
      );
    },
  };
}
