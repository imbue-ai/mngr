// A change to a workspace's backups as the local backend runs it for a
// workspace on a template from before workspaces set up their own backups:
// its status is polled, and its output arrives on a stream.

import {
  MAX_CONSECUTIVE_POLL_FAILURES,
  browserSchedule,
} from "../../lifecycle/operation";
import type { Operation, Schedule } from "../../lifecycle/operation";
import type { EventSourceLike } from "../../streams";
import type {
  BackupChangeEnd,
  BackupChangeStep,
} from "../../workspace/backupService";
import { WatchedOperation } from "../lifecycle/watchedOperation";
import { answerOrNull, lifecycleGet, logFrameOf } from "../lifecycleRequests";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";

const BACKUP_OPERATION_POLL_INTERVAL_MS = 2000;

interface BackupOperationPayload {
  status?: string;
  is_done?: boolean;
  error?: string | null;
  failure_reason?: string | null;
}

// CLEANUP: remove with the backend's configure and disable handlers, once
// SECURITY_FLOOR_VERSION reaches the first template release whose workspaces
// set up their own backups.
export function backupOperation(
  transport: DesktopTransport,
  workspaceId: string,
  schedule: Schedule = browserSchedule,
): Operation<BackupChangeStep, BackupChangeEnd> {
  return new WatchedOperation<BackupChangeStep, BackupChangeEnd>(
    workspaceId,
    "running",
    (operation) => watchBackupOperation(transport, operation, schedule),
  );
}

function watchBackupOperation(
  transport: DesktopTransport,
  operation: WatchedOperation<BackupChangeStep, BackupChangeEnd>,
  schedule: Schedule,
): () => void {
  const path = `/api/v1/workspaces/operations/backup/${segment(operation.id)}`;
  const logLines: string[] = [];
  let consecutivePollFailures = 0;
  let isStopped = false;

  function pollSoon(): void {
    schedule(() => void pollOnce(), BACKUP_OPERATION_POLL_INTERVAL_MS);
  }

  function finish(body: BackupChangeEnd): void {
    operation.report({ step: body.outcome });
    operation.end({ ok: true, status: 200, body });
  }

  async function pollOnce(): Promise<void> {
    if (isStopped) return;
    const payload = answerOrNull(
      await lifecycleGet(transport, path),
    ) as BackupOperationPayload | null;
    if (isStopped) return;
    if (payload === null) {
      // A status that cannot be read is tolerated for a bounded run: one that
      // can never be read must not leave the change shown as running for good.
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
    if (payload.is_done === true) finish({ outcome: "done" });
    else
      finish({
        outcome: "failed",
        error: payload.error ?? "",
        reason: payload.failure_reason ?? null,
      });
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
