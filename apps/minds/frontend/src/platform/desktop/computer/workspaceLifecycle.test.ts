import { describe, expect, it } from "vitest";
import { settle } from "../../../testing";
import { RecordingBackend } from "../recordingBackend.testing";
import { createDesktopComputerClient } from "./client";

const WORKSPACE = "agent-22";
const ATTEMPT = "create-attempt-0123abcd";

function harness() {
  const backend = new RecordingBackend();
  return { backend, computer: createDesktopComputerClient(backend.transport) };
}

describe("what the computer client asks the backend about a workspace's lifecycle, which only the desktop has", () => {
  it("reads a create attempt as its page shows it", async () => {
    const { backend, computer } = harness();
    backend.answerJson({ kind: "gone", live: null, record: null });

    const detail = await computer.createAttempts.detail(ATTEMPT);

    expect(backend.sent).toEqual([
      {
        method: "GET",
        path: `/ui/api/create/attempts/${ATTEMPT}`,
        credentials: "same-origin",
      },
    ]);
    expect(detail).toMatchObject({ ok: true, body: { kind: "gone" } });
  });

  it("deletes a create attempt's record to dismiss it", async () => {
    const { backend, computer } = harness();

    await computer.createAttempts.dismiss(ATTEMPT);

    expect(backend.sent).toEqual([
      {
        method: "DELETE",
        path: `/api/v1/workspaces/create-attempts/${ATTEMPT}`,
        credentials: "same-origin",
      },
    ]);
  });

  it("reads the create form's options prefilled from the attempt a retry names", async () => {
    const { backend, computer } = harness();

    await computer.createAttempts.retryFormOptions("user-1", ATTEMPT);

    expect(backend.sent).toEqual([
      {
        method: "GET",
        path: `/ui/api/create/form-defaults?account=user-1&retry=${ATTEMPT}`,
        credentials: "same-origin",
      },
    ]);
  });

  it("reads the home page's extras under the account", async () => {
    const { backend, computer } = harness();

    await computer.landing.extras("user-1");

    expect(backend.sent).toEqual([
      {
        method: "GET",
        path: "/ui/api/create/landing-extras?account=user-1",
        credentials: "same-origin",
      },
    ]);
  });

  it.each([false, true])(
    "posts the kernel fix, forced or not (%s)",
    async (isForced) => {
      const { backend, computer } = harness();

      await computer.kernelFix.apply(WORKSPACE, isForced);

      expect(backend.sent).toEqual([
        {
          method: "POST",
          path: `/ui/api/updates/${WORKSPACE}/kernel-fix`,
          body: { force: isForced },
          credentials: "same-origin",
          contentType: "application/json",
        },
      ]);
    },
  );

  it("deletes a failed destroy's operation to dismiss it", async () => {
    const { backend, computer } = harness();

    await computer.failedDestroys.dismiss(WORKSPACE);

    expect(backend.sent).toEqual([
      {
        method: "DELETE",
        path: `/api/v1/workspaces/operations/destroy/${WORKSPACE}`,
        credentials: "same-origin",
      },
    ]);
  });

  it("reads how a workspace's backup operation stands, and opens its log stream", async () => {
    const { backend, computer } = harness();
    backend.answerJson({ status: "RUNNING", kind: "backup_restore" });

    const operation = await computer.backups.operation(WORKSPACE);
    const source = computer.backups.operationLogs(WORKSPACE);

    expect(backend.sent).toEqual([
      {
        method: "GET",
        path: `/api/v1/workspaces/operations/backup/${WORKSPACE}`,
        credentials: "same-origin",
      },
    ]);
    expect(operation).toMatchObject({
      ok: true,
      body: { status: "RUNNING", kind: "backup_restore" },
    });
    expect(backend.sources).toEqual([source]);
    expect(backend.sources[0].path).toBe(
      `/api/v1/workspaces/operations/backup/${WORKSPACE}/logs`,
    );
  });

  it.each([["user-1"], [null]])(
    "patches the workspace with the account it is linked to, or null to unlink it (%s)",
    async (accountId) => {
      const { backend, computer } = harness();

      await computer.workspaceSettings.linkAccount(WORKSPACE, accountId);

      expect(backend.sent).toEqual([
        {
          method: "PATCH",
          path: `/api/v1/workspaces/${WORKSPACE}`,
          body: { account_id: accountId },
          credentials: "same-origin",
          contentType: "application/json",
        },
      ]);
    },
  );
});

describe("discarding what an interrupted create attempt left", () => {
  const DISCARD = `POST /api/v1/workspaces/create-attempts/${ATTEMPT}/discard`;
  const DISCARD_STATUS = `GET /api/v1/workspaces/operations/create-attempt-discard/${ATTEMPT}`;

  it("starts the removal, then reads how it stands each second until it is done", async () => {
    const { backend, computer } = harness();
    backend.answerInTurn(
      { payload: { operation_id: ATTEMPT }, status: 202 },
      { payload: { status: "RUNNING", is_done: false } },
      { payload: { status: "DONE", is_done: true } },
    );
    let result: unknown = null;
    void computer.createAttempts
      .discard(ATTEMPT, { schedule: backend.schedule })
      .then((answer) => {
        result = answer;
      });
    await settle();
    expect(backend.lines()).toEqual([DISCARD, DISCARD_STATUS]);
    expect(backend.sent[0]).toEqual({
      method: "POST",
      path: `/api/v1/workspaces/create-attempts/${ATTEMPT}/discard`,
      credentials: "same-origin",
    });
    expect(result).toBeNull();

    await backend.endWaits();

    expect(backend.lines()).toEqual([DISCARD, DISCARD_STATUS, DISCARD_STATUS]);
    expect(backend.waitDelays).toEqual([1000]);
    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { isDiscarded: true },
    });
  });

  it("reads an attempt the backend no longer knows as already discarded", async () => {
    const { backend, computer } = harness();
    backend.answerJson({ error: "Unknown create attempt" }, 404);

    const result = await computer.createAttempts.discard(ATTEMPT, {
      schedule: backend.schedule,
    });

    expect(result).toMatchObject({ ok: true, body: { isDiscarded: true } });
    expect(backend.lines()).toEqual([DISCARD]);
  });

  it("answers a removal that failed with its output", async () => {
    const { backend, computer } = harness();
    backend.answerInTurn(
      { payload: {}, status: 202 },
      { payload: { status: "FAILED", is_done: false, log: "host busy" } },
    );

    const result = await computer.createAttempts.discard(ATTEMPT, {
      schedule: backend.schedule,
    });

    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { isDiscarded: false, log: "host busy" },
    });
  });

  it("answers a refusal to start, and a status that cannot be read, as the failure it was", async () => {
    const { backend, computer } = harness();
    backend.answerJson({ error: "busy" }, 409);
    expect(
      await computer.createAttempts.discard(ATTEMPT, { schedule: backend.schedule }),
    ).toMatchObject({ ok: false, status: 409, body: { error: "busy" } });

    backend.answerInTurn(
      { payload: {}, status: 202 },
      { payload: { error: "broken" }, status: 500 },
    );
    expect(
      await computer.createAttempts.discard(ATTEMPT, { schedule: backend.schedule }),
    ).toMatchObject({ ok: false, status: 500, body: { error: "broken" } });
  });

  it("asks no more once its wait is called off", async () => {
    const { backend, computer } = harness();
    backend.answerInTurn(
      { payload: {}, status: 202 },
      { payload: { status: "RUNNING", is_done: false } },
    );
    const wait = new AbortController();
    const discarding = computer.createAttempts.discard(ATTEMPT, {
      schedule: backend.schedule,
      signal: wait.signal,
    });
    await settle();
    expect(backend.pendingWaitCount).toBe(1);

    wait.abort();
    await backend.endWaits();

    expect(backend.lines()).toEqual([DISCARD, DISCARD_STATUS]);
    expect(await discarding).toMatchObject({ ok: false, status: 0 });
  });
});
