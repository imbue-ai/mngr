// A restart of a workspace's machine as the local backend runs it, which is
// also how it runs a recovery: its status is polled, and its output arrives
// on a stream.

import {
  MAX_CONSECUTIVE_POLL_FAILURES,
  browserSchedule,
} from "../../lifecycle/operation";
import type { Operation, Schedule } from "../../lifecycle/operation";
import type { RestartEnd, RestartStep } from "../../lifecycle/workspaces";
import type { EventSourceLike } from "../../streams";
import { answerOrNull, lifecycleGet, logFrameOf } from "../lifecycleRequests";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";
import { WatchedOperation } from "./watchedOperation";

const RESTART_POLL_INTERVAL_MS = 2000;

interface RestartStatusPayload {
  status?: string;
  is_done?: boolean;
  error?: string | null;
  warning?: string | null;
}

export function restartOperation(
  transport: DesktopTransport,
  workspaceId: string,
  schedule: Schedule = browserSchedule,
): Operation<RestartStep, RestartEnd> {
  return new WatchedOperation<RestartStep, RestartEnd>(
    workspaceId,
    "running",
    (operation) => watchRestart(transport, operation, schedule),
  );
}

function watchRestart(
  transport: DesktopTransport,
  operation: WatchedOperation<RestartStep, RestartEnd>,
  schedule: Schedule,
): () => void {
  const path = `/api/v1/workspaces/operations/restart/${segment(operation.id)}`;
  const logLines: string[] = [];
  let consecutivePollFailures = 0;
  let isStopped = false;

  function pollSoon(): void {
    schedule(() => void pollOnce(), RESTART_POLL_INTERVAL_MS);
  }

  function finish(body: RestartEnd): void {
    operation.report({ step: body.outcome });
    operation.end({ ok: true, status: 200, body });
  }

  async function pollOnce(): Promise<void> {
    if (isStopped) return;
    const payload = answerOrNull(
      await lifecycleGet(transport, path),
    ) as RestartStatusPayload | null;
    if (isStopped) return;
    if (payload === null) {
      // A status that cannot be read is tolerated for a bounded run: one that
      // can never be read must not leave the restart shown as running for good.
      consecutivePollFailures += 1;
      if (consecutivePollFailures >= MAX_CONSECUTIVE_POLL_FAILURES) {
        operation.end({
          ok: false,
          status: 0,
          body: null,
          answeredBy: "nobody",
        });
        return;
      }
      pollSoon();
      return;
    }
    consecutivePollFailures = 0;
    if (payload.status === "RUNNING") {
      pollSoon();
      return;
    }
    if (payload.status === "DECLINED")
      finish({ outcome: "declined", reason: payload.warning ?? null });
    else if (payload.is_done === true) finish({ outcome: "done" });
    else finish({ outcome: "failed", error: payload.error ?? "" });
  }

  // The stream ends itself with its last frame, which can come after the
  // poll that reports the end: the lines in between are still delivered.
  const source: EventSourceLike = transport.openEventSource(`${path}/logs`);
  source.onmessage = (event) => {
    const frame = logFrameOf<{ log?: string; done?: boolean }>(event.data);
    if (frame === null) return;
    if (frame.log !== undefined) {
      logLines.push(frame.log);
      operation.report({ logLines });
    }
    if (frame.done === true) source.close();
  };
  source.onerror = () => {
    source.close();
    if (logLines.length === 0) operation.report({ isLogUnavailable: true });
  };
  pollSoon();

  return () => {
    isStopped = true;
    source.close();
  };
}
