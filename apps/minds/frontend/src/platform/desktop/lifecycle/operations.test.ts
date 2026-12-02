import { describe, expect, it } from "vitest";
import { settle } from "../../../testing";
import type { LifecycleClient } from "../../lifecycle/client";
import { MAX_CONSECUTIVE_POLL_FAILURES } from "../../lifecycle/operation";
import type { Operation, OperationProgress } from "../../lifecycle/operation";
import { RecordingBackend } from "../recordingBackend.testing";
import { createDesktopLifecycleClient } from "./client";
import {
  READY_WAIT_STATUS_POLL_INTERVAL_MS,
  STATUS_POLL_INTERVAL_MS,
  STATUS_POLL_TIMEOUT_MS,
} from "./createOperation";

const ATTEMPT = "create-attempt-0123abcd";
const WORKSPACE = "agent-22";
const CREATE_STATUS = `/api/v1/workspaces/operations/create/${ATTEMPT}`;
const DESTROY_STATUS = `/api/v1/workspaces/operations/destroy/${WORKSPACE}`;
const RESTART_STATUS = `/api/v1/workspaces/operations/restart/${WORKSPACE}`;

function harness(): { backend: RecordingBackend; lifecycle: LifecycleClient } {
  const backend = new RecordingBackend();
  return {
    backend,
    lifecycle: createDesktopLifecycleClient(
      backend.transport,
      () => null,
      () => undefined,
    ),
  };
}

/** Subscribe to `operation`, keeping every progress it delivers. */
function follow<Step extends string>(
  operation: Operation<Step, unknown>,
): { delivered: OperationProgress<Step>[]; unsubscribe: () => void } {
  const delivered: OperationProgress<Step>[] = [];
  const unsubscribe = operation.subscribe((progress) => {
    delivered.push(progress);
  });
  return { delivered, unsubscribe };
}

/** The steps a run of progress went through, each named once as it was reached. */
function stepsOf<Step extends string>(
  delivered: readonly OperationProgress<Step>[],
): Step[] {
  const steps: Step[] = [];
  for (const progress of delivered)
    if (steps.at(-1) !== progress.step) steps.push(progress.step);
  return steps;
}

function last<T>(items: readonly T[]): T {
  const item = items.at(-1);
  if (item === undefined) throw new Error("nothing was delivered");
  return item;
}

describe("a create the desktop's backend runs", () => {
  const WEIGHTED = {
    percent: 40,
    percent_cap: 55,
    percent_per_second: 0.5,
    remaining_text: "About a minute left",
    is_over_a_minute_left: false,
    current_label: "Installing your tools",
    steps: [],
  };

  it("asks the backend nothing until something subscribes, then reads the status and opens the log stream", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ status: "INITIALIZING" });
    const operation = lifecycle.creation.resume(ATTEMPT, {
      schedule: backend.schedule,
    });
    await settle();
    expect(operation.id).toBe(ATTEMPT);
    expect(backend.sent).toEqual([]);
    expect(backend.sources).toEqual([]);

    const { delivered, unsubscribe } = follow(operation);
    // The progress so far arrives with the subscription, before any answer.
    expect(delivered).toEqual([
      {
        step: "initializing",
        earlierSteps: [],
        logLines: [],
        isLogUnavailable: false,
        weighted: null,
      },
    ]);
    await settle();
    expect(backend.sent).toEqual([
      { method: "GET", path: CREATE_STATUS, credentials: "same-origin" },
    ]);
    expect(backend.sources.map((source) => source.path)).toEqual([
      `${CREATE_STATUS}/logs`,
    ]);
    unsubscribe();
  });

  it("reports the steps in order with the log lines and the measured progress, and ends with the way into the workspace", async () => {
    const { backend, lifecycle } = harness();
    backend.answerInTurn(
      { payload: { status: "CLONING_REPO" } },
      { payload: { status: "CREATING_WORKSPACE", progress: WEIGHTED } },
      { payload: { status: "WAITING_FOR_READY" } },
      { payload: { status: "DONE", redirect_url: "/goto/agent-0123abcd/" } },
    );
    const operation = lifecycle.creation.resume(ATTEMPT, {
      schedule: backend.schedule,
    });
    const { delivered, unsubscribe } = follow(operation);
    await settle();
    backend.sources[0].emit({ log: "cloning" });
    backend.sources[0].emit({ log: "building" });
    await backend.endWaits();
    expect(last(delivered).weighted?.progress).toEqual(WEIGHTED);
    await backend.endWaits();
    await backend.endWaits();

    expect(stepsOf(delivered)).toEqual([
      "initializing",
      "cloning-repo",
      "creating-workspace",
      "waiting-for-ready",
      "done",
    ]);
    expect(last(delivered).earlierSteps).toEqual([
      "initializing",
      "cloning-repo",
      "creating-workspace",
      "waiting-for-ready",
    ]);
    expect(last(delivered).logLines).toEqual(["cloning", "building"]);
    // A status that carries no measure leaves the last one standing.
    expect(last(delivered).weighted?.progress).toEqual(WEIGHTED);
    expect(await operation.result).toEqual({
      ok: true,
      status: 200,
      body: { outcome: "done", redirectUrl: "/goto/agent-0123abcd/" },
    });
    expect(backend.lines()).toEqual([
      `GET ${CREATE_STATUS}`,
      `GET ${CREATE_STATUS}`,
      `GET ${CREATE_STATUS}`,
      `GET ${CREATE_STATUS}`,
    ]);
    // Two seconds between reads while the workspace is built, a quarter of
    // one once it boots; the other waits are each read's own time limit.
    expect(
      backend.waitDelays.filter((delay) => delay !== STATUS_POLL_TIMEOUT_MS),
    ).toEqual([
      STATUS_POLL_INTERVAL_MS,
      STATUS_POLL_INTERVAL_MS,
      STATUS_POLL_INTERVAL_MS,
      READY_WAIT_STATUS_POLL_INTERVAL_MS,
      READY_WAIT_STATUS_POLL_INTERVAL_MS,
    ]);

    // The create is over: no read follows the one that saw it end.
    await backend.endWaits();
    expect(backend.sent).toHaveLength(4);
    unsubscribe();
  });

  it("tolerates a read that is refused and one that is not answered, and still sees the create end", async () => {
    const { backend, lifecycle } = harness();
    const operation = lifecycle.creation.resume(ATTEMPT, {
      schedule: backend.schedule,
    });
    backend.answerJson({ error: "boom" }, 500);
    const { delivered, unsubscribe } = follow(operation);
    await settle();
    backend.answerNothing();
    await backend.endWaits();
    expect(stepsOf(delivered)).toEqual(["initializing"]);

    backend.answerJson({ status: "DONE", redirect_url: "/goto/agent-1/" });
    await backend.endWaits();
    expect(stepsOf(delivered)).toEqual(["initializing", "done"]);
    expect(await operation.result).toMatchObject({
      ok: true,
      body: { outcome: "done", redirectUrl: "/goto/agent-1/" },
    });
    expect(backend.sent).toHaveLength(3);
    unsubscribe();
  });

  it("ends a create that failed with what the backend said went wrong, and reads its status no more", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({
      status: "FAILED",
      error: "mngr create failed",
      error_kind: "NAME_TAKEN",
      quota_refusal: { entitlement: "workspaces", limit: 3 },
      provider_remediation: "start Docker",
    });
    const operation = lifecycle.creation.resume(ATTEMPT, {
      schedule: backend.schedule,
    });
    const { delivered, unsubscribe } = follow(operation);
    await settle();

    expect(last(delivered).step).toBe("failed");
    expect(await operation.result).toEqual({
      ok: true,
      status: 200,
      body: {
        outcome: "failed",
        failure: {
          error: "mngr create failed",
          errorKind: "NAME_TAKEN",
          quotaRefusal: { entitlement: "workspaces", limit: 3 },
          providerRemediation: "start Docker",
        },
      },
    });
    await backend.endWaits();
    expect(backend.sent).toHaveLength(1);
    // The output that arrives after the failure is still delivered.
    backend.sources[0].emit({ log: "cleaning up" });
    expect(last(delivered).logLines).toEqual(["cleaning up"]);
    unsubscribe();
  });

  it("stops asking, closes the stream and delivers nothing once nothing is subscribed", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ status: "CREATING_WORKSPACE" });
    const operation = lifecycle.creation.resume(ATTEMPT, {
      schedule: backend.schedule,
    });
    const { delivered, unsubscribe } = follow(operation);
    await settle();
    const deliveredCount = delivered.length;

    unsubscribe();
    expect(backend.sources[0].isClosed).toBe(true);
    backend.sources[0].emit({ log: "late" });
    await backend.endWaits();
    await backend.endWaits();

    expect(backend.sent).toHaveLength(1);
    expect(delivered).toHaveLength(deliveredCount);
  });

  it("gives a late subscriber the progress so far, over the one stream and the one run of reads", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ status: "CREATING_WORKSPACE" });
    const operation = lifecycle.creation.resume(ATTEMPT, {
      schedule: backend.schedule,
    });
    const first = follow(operation);
    await settle();
    backend.sources[0].emit({ log: "cloning" });

    const late = follow(operation);
    expect(late.delivered).toHaveLength(1);
    expect(late.delivered[0].step).toBe("creating-workspace");
    expect(late.delivered[0].earlierSteps).toEqual(["initializing"]);
    expect(late.delivered[0].logLines).toEqual(["cloning"]);
    expect(backend.sources).toHaveLength(1);
    expect(backend.sent).toHaveLength(1);

    // One of two leaving changes nothing for the other.
    first.unsubscribe();
    backend.sources[0].emit({ log: "building" });
    expect(last(late.delivered).logLines).toEqual(["cloning", "building"]);
    expect(backend.sources[0].isClosed).toBe(false);
    late.unsubscribe();
    expect(backend.sources[0].isClosed).toBe(true);
  });

  it("starts its output over when it is followed again after everyone left, so a replayed line is held once", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ status: "CREATING_WORKSPACE" });
    const operation = lifecycle.creation.resume(ATTEMPT, {
      schedule: backend.schedule,
    });
    const first = follow(operation);
    await settle();
    backend.sources[0].emit({ log: "cloning" });
    first.unsubscribe();

    const again = follow(operation);
    // The step reached is kept; the lines are the new stream's to replay.
    expect(again.delivered).toHaveLength(1);
    expect(again.delivered[0].step).toBe("creating-workspace");
    expect(again.delivered[0].logLines).toEqual([]);
    await settle();
    expect(backend.sources).toHaveLength(2);
    expect(backend.sent).toHaveLength(2);

    backend.sources[1].emit({ log: "cloning" });
    backend.sources[1].emit({ log: "building" });
    expect(last(again.delivered).logLines).toEqual(["cloning", "building"]);
    // Only the watch under way reads again: the one that was left asks nothing.
    await backend.endWaits();
    expect(backend.sent).toHaveLength(3);
    again.unsubscribe();
    expect(backend.sources[1].isClosed).toBe(true);
  });

  it("tells a subscriber nothing more once it has left, even when it leaves while another is being told", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ status: "CREATING_WORKSPACE" });
    const operation = lifecycle.creation.resume(ATTEMPT, {
      schedule: backend.schedule,
    });
    const leaver: { unsubscribe: () => void } = {
      unsubscribe: () => undefined,
    };
    // Subscribed first, so it is told first and ends the other's subscription.
    const unsubscribeFirst = operation.subscribe((progress) => {
      if (progress.logLines.length > 0) leaver.unsubscribe();
    });
    const second = follow(operation);
    leaver.unsubscribe = second.unsubscribe;
    await settle();
    const deliveredCount = second.delivered.length;

    backend.sources[0].emit({ log: "cloning" });

    expect(second.delivered).toHaveLength(deliveredCount);
    expect(backend.sources[0].isClosed).toBe(false);
    unsubscribeFirst();
    expect(backend.sources[0].isClosed).toBe(true);
  });

  it("says the log is unavailable when its stream failed before delivering a line", async () => {
    const { backend, lifecycle } = harness();
    const operation = lifecycle.creation.resume(ATTEMPT, {
      schedule: backend.schedule,
    });
    const { delivered, unsubscribe } = follow(operation);
    backend.sources[0].fail();
    expect(last(delivered).isLogUnavailable).toBe(true);
    expect(backend.sources[0].isClosed).toBe(true);
    unsubscribe();
  });
});

describe("asking the desktop's backend for a create", () => {
  it("posts what the form asks for, and answers the attempt's operation without following it", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ operation_id: ATTEMPT }, 202);

    const started = await lifecycle.creation.create({
      git_url: "https://example/repo",
    });

    expect(started.ok && started.status).toBe(202);
    expect(started.ok && started.body.id).toBe(ATTEMPT);
    await settle();
    expect(backend.sent).toEqual([
      {
        method: "POST",
        path: "/api/v1/workspaces",
        body: { git_url: "https://example/repo" },
        credentials: "same-origin",
        contentType: "application/json",
      },
    ]);
    expect(backend.sources).toEqual([]);
  });

  it("answers the backend's refusal as it is", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ error: "no capacity", field: "region" }, 409);

    const started = await lifecycle.creation.create({});

    expect(started).toMatchObject({
      ok: false,
      status: 409,
      body: { error: "no capacity", field: "region" },
    });
  });

  it("answers an acceptance that names no attempt as a failure that keeps what was said", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ note: "queued" }, 202);

    const started = await lifecycle.creation.create({});

    expect(started).toEqual({
      ok: false,
      status: 202,
      body: { note: "queued" },
    });
  });
});

describe("a destroy the desktop's backend runs", () => {
  it("follows a destroy already under way without asking for one, through to done", async () => {
    const { backend, lifecycle } = harness();
    backend.answerInTurn(
      { payload: { status: "RUNNING" } },
      { payload: { status: "CONFIRMING" } },
      { payload: { status: "DONE" } },
    );
    const operation = lifecycle.workspaces.destroyUnderWay(WORKSPACE, {
      schedule: backend.schedule,
    });
    expect(operation.id).toBe(WORKSPACE);
    await settle();
    expect(backend.sent).toEqual([]);

    const { delivered, unsubscribe } = follow(operation);
    await settle();
    expect(backend.sent).toEqual([
      { method: "GET", path: DESTROY_STATUS, credentials: "same-origin" },
    ]);
    expect(backend.sources.map((source) => source.path)).toEqual([
      `${DESTROY_STATUS}/logs`,
    ]);
    // The stream delivers the output in pieces cut anywhere.
    backend.sources[0].emit({ log: "stopping host\nremov" });
    backend.sources[0].emit({ log: "ing volume\n" });
    await backend.endWaits();
    await backend.endWaits();

    expect(stepsOf(delivered)).toEqual(["running", "confirming", "done"]);
    expect(last(delivered).earlierSteps).toEqual(["running", "confirming"]);
    expect(last(delivered).logLines.join("\n")).toBe(
      "stopping host\nremoving volume\n",
    );
    expect(await operation.result).toEqual({
      ok: true,
      status: 200,
      body: { outcome: "done" },
    });
    expect(backend.waitDelays).toEqual([1000, 1000]);
    expect(backend.sources[0].isClosed).toBe(true);
    expect(backend.pendingWaitCount).toBe(0);
    unsubscribe();
  });

  it("takes the end its log stream names, as soon as the stream names it", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ status: "RUNNING" });
    const operation = lifecycle.workspaces.destroyUnderWay(WORKSPACE, {
      schedule: backend.schedule,
    });
    const { delivered, unsubscribe } = follow(operation);
    await settle();

    backend.sources[0].emit({ done: true, status: "DONE" });

    expect(last(delivered).step).toBe("done");
    expect(backend.sources[0].isClosed).toBe(true);
    // The read that was waiting its turn is not made.
    await backend.endWaits();
    expect(backend.sent).toHaveLength(1);
    expect(await operation.result).toMatchObject({ body: { outcome: "done" } });
    unsubscribe();
  });

  it("ends a destroy that failed as failed, and reads its status no more", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ status: "FAILED" });
    const operation = lifecycle.workspaces.destroyUnderWay(WORKSPACE, {
      schedule: backend.schedule,
    });
    const { delivered, unsubscribe } = follow(operation);
    await settle();

    expect(last(delivered).step).toBe("failed");
    expect(await operation.result).toEqual({
      ok: true,
      status: 200,
      body: { outcome: "failed" },
    });
    expect(backend.pendingWaitCount).toBe(0);
    unsubscribe();
  });

  it("tolerates a bounded run of unreadable reads, then reports the destroy failed and its result a failure", async () => {
    const { backend, lifecycle } = harness();
    backend.answerInTurn(
      { payload: { error: "boom" }, status: 500 },
      { payload: { status: "RUNNING" } },
      { payload: { error: "boom" }, status: 500 },
    );
    const operation = lifecycle.workspaces.destroyUnderWay(WORKSPACE, {
      schedule: backend.schedule,
    });
    const { delivered, unsubscribe } = follow(operation);
    await settle();
    // A read that answers starts the count over.
    await backend.endWaits();
    for (let read = 0; read < MAX_CONSECUTIVE_POLL_FAILURES - 1; read += 1) {
      expect(last(delivered).step).toBe("running");
      await backend.endWaits();
    }
    expect(last(delivered).step).toBe("running");
    await backend.endWaits();

    expect(last(delivered).step).toBe("failed");
    expect(await operation.result).toMatchObject({ ok: false, status: 0 });
    expect(backend.pendingWaitCount).toBe(0);
    expect(backend.sent).toHaveLength(MAX_CONSECUTIVE_POLL_FAILURES + 2);
    unsubscribe();
  });

  it("says the log is unavailable only when its stream failed before delivering anything", () => {
    const { backend, lifecycle } = harness();
    const silent = follow(
      lifecycle.workspaces.destroyUnderWay(WORKSPACE, {
        schedule: backend.schedule,
      }),
    );
    backend.sources[0].fail();
    expect(last(silent.delivered).isLogUnavailable).toBe(true);

    const heard = follow(
      lifecycle.workspaces.destroyUnderWay("agent-23", {
        schedule: backend.schedule,
      }),
    );
    backend.sources[1].emit({ log: "stopping host\n" });
    backend.sources[1].fail();
    expect(last(heard.delivered).isLogUnavailable).toBe(false);
    silent.unsubscribe();
    heard.unsubscribe();
  });

  it("stops asking and delivering once nothing is subscribed", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ status: "RUNNING" });
    const { delivered, unsubscribe } = follow(
      lifecycle.workspaces.destroyUnderWay(WORKSPACE, {
        schedule: backend.schedule,
      }),
    );
    await settle();
    const deliveredCount = delivered.length;

    unsubscribe();
    backend.sources[0].emit({ log: "late" });
    await backend.endWaits();

    expect(backend.sources[0].isClosed).toBe(true);
    expect(backend.sent).toHaveLength(1);
    expect(delivered).toHaveLength(deliveredCount);
  });

  it("asks for a destroy with one post, and follows it only once something subscribes", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ operation_id: WORKSPACE }, 202);

    const started = await lifecycle.workspaces.destroy(WORKSPACE, {
      schedule: backend.schedule,
    });
    await settle();

    expect(backend.sent).toEqual([
      {
        method: "POST",
        path: `/api/v1/workspaces/${WORKSPACE}/destroy`,
        body: {},
        credentials: "same-origin",
        contentType: "application/json",
      },
    ]);
    if (!started.ok) throw new Error("the destroy was refused");
    backend.answerJson({ status: "RUNNING" });
    const { unsubscribe } = follow(started.body);
    await settle();
    expect(backend.lines()).toEqual([
      `POST /api/v1/workspaces/${WORKSPACE}/destroy`,
      `GET ${DESTROY_STATUS}`,
    ]);
    unsubscribe();
  });

  it("answers a refused destroy as the backend's refusal, with nothing to follow", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ error: "too new", code: "RECORD_TOO_NEW" }, 409);

    const started = await lifecycle.workspaces.destroy(WORKSPACE);

    expect(started).toMatchObject({
      ok: false,
      status: 409,
      body: { error: "too new", code: "RECORD_TOO_NEW" },
    });
    expect(backend.sources).toEqual([]);
  });
});

describe("a recovery the desktop's backend runs", () => {
  it("asks for a start or a restart by the kind, with the fields the backend's route takes", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({}, 202);

    await lifecycle.recovery.recover(WORKSPACE, "start");
    await lifecycle.recovery.recover(WORKSPACE, "restart");

    expect(backend.sent).toEqual([
      {
        method: "POST",
        path: `/api/v1/workspaces/${WORKSPACE}/restart`,
        body: { scope: "host", start_only: true },
        credentials: "same-origin",
        contentType: "application/json",
      },
      {
        method: "POST",
        path: `/api/v1/workspaces/${WORKSPACE}/restart`,
        body: { scope: "host", start_only: false },
        credentials: "same-origin",
        contentType: "application/json",
      },
    ]);
  });

  it("answers a refused recovery as the backend's refusal", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson(
      { error: "busy", operation_kind: "BACKUP_RESTORE" },
      409,
    );

    expect(
      await lifecycle.recovery.recover(WORKSPACE, "restart"),
    ).toMatchObject({
      ok: false,
      status: 409,
      body: { error: "busy", operation_kind: "BACKUP_RESTORE" },
    });
  });

  it("opens the log stream at once and reads the status two seconds later, through to done", async () => {
    const { backend, lifecycle } = harness();
    backend.answerInTurn(
      { payload: { status: "RUNNING" } },
      { payload: { status: "DONE", is_done: true } },
    );
    const operation = lifecycle.recovery.recoveryUnderWay(WORKSPACE, {
      schedule: backend.schedule,
    });
    await settle();
    expect(backend.sent).toEqual([]);

    const { delivered, unsubscribe } = follow(operation);
    await settle();
    expect(backend.sources.map((source) => source.path)).toEqual([
      `${RESTART_STATUS}/logs`,
    ]);
    expect(backend.sent).toEqual([]);
    expect(backend.waitDelays).toEqual([2000]);

    backend.sources[0].emit({ log: "Starting host recovery." });
    await backend.endWaits();
    expect(backend.sent).toEqual([
      { method: "GET", path: RESTART_STATUS, credentials: "same-origin" },
    ]);
    await backend.endWaits();

    expect(stepsOf(delivered)).toEqual(["running", "done"]);
    expect(await operation.result).toEqual({
      ok: true,
      status: 200,
      body: { outcome: "done" },
    });
    expect(backend.waitDelays).toEqual([2000, 2000]);
    // The output that arrives after the read that saw the end is still delivered.
    backend.sources[0].emit({ log: "Host is back." });
    expect(last(delivered).logLines).toEqual([
      "Starting host recovery.",
      "Host is back.",
    ]);
    backend.sources[0].emit({ done: true });
    expect(backend.sources[0].isClosed).toBe(true);
    unsubscribe();
  });

  it("ends a declined recovery with the reason, and a failed one with what the backend reported", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({
      status: "DECLINED",
      is_done: false,
      warning: "This workspace is undergoing maintenance.",
    });
    const declined = lifecycle.recovery.recoveryUnderWay(WORKSPACE, {
      schedule: backend.schedule,
    });
    const first = follow(declined);
    await backend.endWaits();
    expect(last(first.delivered).step).toBe("declined");
    expect(await declined.result).toMatchObject({
      ok: true,
      body: {
        outcome: "declined",
        reason: "This workspace is undergoing maintenance.",
      },
    });
    first.unsubscribe();

    backend.answerJson({
      status: "FAILED",
      is_done: false,
      error: "host did not come back",
    });
    const failed = lifecycle.recovery.recoveryUnderWay(WORKSPACE, {
      schedule: backend.schedule,
    });
    const second = follow(failed);
    await backend.endWaits();
    expect(last(second.delivered).step).toBe("failed");
    expect(await failed.result).toMatchObject({
      ok: true,
      body: { outcome: "failed", error: "host did not come back" },
    });
    second.unsubscribe();
  });

  it("tolerates a bounded run of unreadable reads, then answers a failure and reads no more", async () => {
    const { backend, lifecycle } = harness();
    backend.answerNothing();
    const operation = lifecycle.recovery.recoveryUnderWay(WORKSPACE, {
      schedule: backend.schedule,
    });
    const { delivered, unsubscribe } = follow(operation);
    let isEnded = false;
    void operation.result.then(() => {
      isEnded = true;
    });
    for (let read = 0; read < MAX_CONSECUTIVE_POLL_FAILURES; read += 1) {
      expect(isEnded).toBe(false);
      await backend.endWaits();
    }

    expect(await operation.result).toMatchObject({ ok: false, status: 0 });
    expect(last(delivered).step).toBe("running");
    expect(backend.pendingWaitCount).toBe(0);
    expect(backend.sent).toHaveLength(MAX_CONSECUTIVE_POLL_FAILURES);
    unsubscribe();
  });

  it("stops asking and delivering once nothing is subscribed", async () => {
    const { backend, lifecycle } = harness();
    const { delivered, unsubscribe } = follow(
      lifecycle.recovery.recoveryUnderWay(WORKSPACE, {
        schedule: backend.schedule,
      }),
    );
    const deliveredCount = delivered.length;

    unsubscribe();
    backend.sources[0].emit({ log: "late" });
    await backend.endWaits();

    expect(backend.sources[0].isClosed).toBe(true);
    expect(backend.sent).toEqual([]);
    expect(delivered).toHaveLength(deliveredCount);
  });
});

describe("a restart, a start and a stop on the desktop", () => {
  it("asks for a restart with one post, and reads nothing more unless something subscribes", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ operation_id: WORKSPACE }, 202);

    const started = await lifecycle.workspaces.restart(WORKSPACE, {
      schedule: backend.schedule,
    });
    await settle();

    expect(started.ok && started.body.id).toBe(WORKSPACE);
    expect(backend.sent).toEqual([
      {
        method: "POST",
        path: `/api/v1/workspaces/${WORKSPACE}/restart`,
        body: { scope: "host" },
        credentials: "same-origin",
        contentType: "application/json",
      },
    ]);
    expect(backend.sources).toEqual([]);
    expect(backend.pendingWaitCount).toBe(0);
  });

  it.each(["start", "stop"] as const)(
    "is over when the backend answers a %s, which it does once the machine has got there",
    async (action) => {
      const { backend, lifecycle } = harness();
      backend.answerJson({ agent_id: WORKSPACE, action, host_state: null });

      const started = await lifecycle.workspaces[action](WORKSPACE);

      expect(backend.sent).toEqual([
        {
          method: "POST",
          path: `/api/v1/workspaces/${WORKSPACE}/${action}`,
          credentials: "same-origin",
        },
      ]);
      if (!started.ok) throw new Error(`the ${action} was refused`);
      const { delivered, unsubscribe } = follow(started.body);
      expect(delivered.map((progress) => progress.step)).toEqual(["done"]);
      expect(await started.body.result).toEqual({
        ok: true,
        status: 200,
        body: null,
      });
      unsubscribe();
      expect(backend.sent).toHaveLength(1);
    },
  );

  it("answers a start the backend could not carry out as its refusal", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ error: "Could not start the workspace host" }, 502);

    expect(await lifecycle.workspaces.start(WORKSPACE)).toMatchObject({
      ok: false,
      status: 502,
      body: { error: "Could not start the workspace host" },
    });
  });
});
