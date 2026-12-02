// A destroy as the local backend runs it: its status is polled, and its
// output arrives on a stream whose last frame names how it ended.

import {
  MAX_CONSECUTIVE_POLL_FAILURES,
  browserSchedule,
} from "../../lifecycle/operation";
import type { Operation, Schedule } from "../../lifecycle/operation";
import type { DestroyEnd, DestroyStep } from "../../lifecycle/workspaces";
import type { EventSourceLike } from "../../streams";
import { answerOrNull, lifecycleGet, logFrameOf } from "../lifecycleRequests";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";
import { WatchedOperation } from "./watchedOperation";

const DESTROY_POLL_INTERVAL_MS = 1000;

const STEPS: readonly string[] = ["running", "confirming", "done", "failed"];

function isDestroyStep(status: string): status is DestroyStep {
  return STEPS.includes(status);
}

export function destroyOperation(
  transport: DesktopTransport,
  workspaceId: string,
  schedule: Schedule = browserSchedule,
): Operation<DestroyStep, DestroyEnd> {
  return new WatchedOperation<DestroyStep, DestroyEnd>(
    workspaceId,
    "running",
    (operation) => watchDestroy(transport, operation, schedule),
  );
}

function watchDestroy(
  transport: DesktopTransport,
  operation: WatchedOperation<DestroyStep, DestroyEnd>,
  schedule: Schedule,
): () => void {
  const path = `/api/v1/workspaces/operations/destroy/${segment(operation.id)}`;
  let source: EventSourceLike | null = null;
  let logText = "";
  let consecutivePollFailures = 0;
  let isStopped = false;

  function closeSource(): void {
    source?.close();
    source = null;
  }

  function applyStatus(status: string): void {
    if (isStopped && status !== "done") return;
    if (!isDestroyStep(status) || status === operation.progress.step) return;
    if (status === "done") {
      closeSource();
      isStopped = true;
    } else if (status === "failed") {
      closeSource();
    }
    operation.report({ step: status });
    if (status === "done" || status === "failed")
      operation.end({ ok: true, status: 200, body: { outcome: status } });
  }

  async function pollOnce(): Promise<void> {
    if (isStopped) return;
    const payload = answerOrNull(await lifecycleGet(transport, path)) as {
      status?: string;
    } | null;
    if (isStopped) return;
    if (payload?.status !== undefined) {
      consecutivePollFailures = 0;
      applyStatus(payload.status.toLowerCase());
    } else {
      // Unreadable status: tolerate a bounded run of failures, then mark
      // the destroy failed rather than showing "running" forever.
      consecutivePollFailures += 1;
      if (consecutivePollFailures >= MAX_CONSECUTIVE_POLL_FAILURES) {
        operation.end({
          ok: false,
          status: 0,
          body: null,
          answeredBy: "nobody",
        });
        applyStatus("failed");
        return;
      }
    }
    const step = operation.progress.step;
    if (step === "running" || step === "confirming")
      schedule(() => void pollOnce(), DESTROY_POLL_INTERVAL_MS);
  }

  source = transport.openEventSource(`${path}/logs`);
  source.onmessage = (event) => {
    const frame = logFrameOf<{ log?: string; done?: boolean; status?: string }>(
      event.data,
    );
    if (frame === null) return;
    if (frame.log !== undefined) {
      // A frame is a piece of the output wherever the backend cut it, not a line.
      logText += frame.log;
      operation.report({ logLines: logText.split("\n") });
    }
    if (frame.done === true) {
      closeSource();
      if (frame.status !== undefined) applyStatus(frame.status.toLowerCase());
    }
  };
  source.onerror = () => {
    closeSource();
    if (logText === "") operation.report({ isLogUnavailable: true });
  };
  void pollOnce();

  return () => {
    isStopped = true;
    closeSource();
  };
}
