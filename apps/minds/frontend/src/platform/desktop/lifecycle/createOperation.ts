// A create as the local backend runs it: the attempt's status is polled, and
// its output arrives on a stream.

import type {
  AppInstallStatus,
  CreateAttemptQuotaRefusal,
} from "../../../models/create";
import type { OperationProgress as WeightedProgress } from "../../../models/progress";
import type { CreateEnd, CreateStep } from "../../lifecycle/creation";
import { browserSchedule } from "../../lifecycle/operation";
import type { Operation, Schedule } from "../../lifecycle/operation";
import { TextResponseBody } from "../../result";
import type { EventSourceLike } from "../../streams";
import { logFrameOf } from "../lifecycleRequests";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";
import { WatchedOperation } from "./watchedOperation";

/** What a poll of a create attempt's status answers. */
export interface CreateOperationStatus {
  status?: string;
  redirect_url?: string;
  error?: string;
  error_kind?: string;
  quota_refusal?: CreateAttemptQuotaRefusal | null;
  provider_remediation?: string | null;
  progress?: WeightedProgress | null;
  app_install?: AppInstallStatus | null;
}

/** How often an attempt's status is polled while it is being built. */
export const STATUS_POLL_INTERVAL_MS = 2000;
/**
 * How often it is polled while the new workspace boots or its app is installed: DONE comes the moment
 * that ends, and the way into the workspace starts on the poll that sees it.
 */
export const READY_WAIT_STATUS_POLL_INTERVAL_MS = 250;
/** A status read that has not answered by now is dropped, so one hung request cannot end the polling. */
export const STATUS_POLL_TIMEOUT_MS = 10_000;

/** How often the status is polled after a poll that answered `status`. */
export function statusPollIntervalMs(status: string | undefined): number {
  return status === "WAITING_FOR_READY" || status === "INSTALLING_APP"
    ? READY_WAIT_STATUS_POLL_INTERVAL_MS
    : STATUS_POLL_INTERVAL_MS;
}

const STEP_BY_STATUS: Record<string, CreateStep> = {
  INITIALIZING: "initializing",
  CLONING_REPO: "cloning-repo",
  CHECKING_OUT_BRANCH: "checking-out-branch",
  CREATING_WORKSPACE: "creating-workspace",
  WAITING_FOR_READY: "waiting-for-ready",
  INSTALLING_APP: "installing-app",
};

function operationPath(createAttemptId: string): string {
  return `/api/v1/workspaces/operations/create/${segment(createAttemptId)}`;
}

/** The progress a status carries, when it is one a page can draw. */
function weightedOf(data: CreateOperationStatus): WeightedProgress | null {
  const progress = data.progress ?? null;
  if (progress === null || typeof progress.percent !== "number") return null;
  return progress;
}

export function createOperation(
  transport: DesktopTransport,
  createAttemptId: string,
  schedule: Schedule = browserSchedule,
): Operation<CreateStep, CreateEnd> {
  return new WatchedOperation<CreateStep, CreateEnd>(
    createAttemptId,
    "initializing",
    (operation) => watchCreate(transport, operation, schedule),
  );
}

function watchCreate(
  transport: DesktopTransport,
  operation: WatchedOperation<CreateStep, CreateEnd>,
  schedule: Schedule,
): () => void {
  const path = operationPath(operation.id);
  const logLines: string[] = [];
  let source: EventSourceLike | null = null;
  let isStopped = false;
  let isPolling = false;
  let pollIntervalMs = STATUS_POLL_INTERVAL_MS;
  /** Which run of ticks is current: a tick of an earlier run does nothing. */
  let pollRun = 0;
  /** One status read at a time, so answers apply in order and none lands after the terminal one. */
  let isPollInFlight = false;

  function closeSource(): void {
    source?.close();
    source = null;
  }

  function stopPolling(): void {
    isPolling = false;
    pollRun += 1;
  }

  function pollEvery(intervalMs: number): void {
    stopPolling();
    isPolling = true;
    pollIntervalMs = intervalMs;
    const run = pollRun;
    const tick = (): void => {
      if (run !== pollRun) return;
      schedule(tick, intervalMs);
      pollOnce();
    };
    schedule(tick, intervalMs);
  }

  function applyStatus(data: CreateOperationStatus | null): void {
    if (isStopped || data === null) return;
    const progress = weightedOf(data);
    const weighted =
      progress === null
        ? operation.progress.weighted
        : { progress, readAtMs: Date.now() };
    if (data.status === "DONE" && data.redirect_url) {
      stopPolling();
      operation.report({ step: "done", weighted });
      operation.end({
        ok: true,
        status: 200,
        body: {
          outcome: "done",
          redirectUrl: data.redirect_url,
          ...(data.app_install ? { appInstall: data.app_install } : {}),
        },
      });
      return;
    }
    if (data.status === "FAILED") {
      stopPolling();
      operation.report({ step: "failed", weighted });
      operation.end({
        ok: true,
        status: 200,
        body: {
          outcome: "failed",
          failure: {
            error: data.error ?? "",
            errorKind: data.error_kind ?? "",
            quotaRefusal: data.quota_refusal ?? null,
            providerRemediation: data.provider_remediation ?? "",
          },
        },
      });
      return;
    }
    operation.report({
      step: STEP_BY_STATUS[data.status ?? ""] ?? operation.progress.step,
      weighted,
    });
    const intervalMs = statusPollIntervalMs(data.status);
    if (isPolling && intervalMs !== pollIntervalMs) pollEvery(intervalMs);
  }

  function pollOnce(): void {
    if (isPollInFlight) return;
    isPollInFlight = true;
    const abort = new AbortController();
    let isAnswered = false;
    schedule(() => {
      if (!isAnswered) abort.abort();
    }, STATUS_POLL_TIMEOUT_MS);
    transport
      .request(path, { credentials: "same-origin", signal: abort.signal })
      .then((result) => {
        // A read that got no response, or answered something that is not JSON, says nothing about the attempt.
        if (
          result.status === 0 ||
          (result.ok && result.body instanceof TextResponseBody)
        )
          return;
        applyStatus(
          result.ok ? (result.body as CreateOperationStatus | null) : null,
        );
      })
      .catch(() => undefined)
      .finally(() => {
        isAnswered = true;
        isPollInFlight = false;
      });
  }

  pollOnce();
  pollEvery(STATUS_POLL_INTERVAL_MS);
  source = transport.openEventSource(`${path}/logs`);
  source.onmessage = (event) => {
    const frame = logFrameOf<{ done?: boolean; log?: string }>(event.data);
    if (frame === null) return;
    if (frame.done) {
      closeSource();
    } else if (typeof frame.log === "string") {
      logLines.push(frame.log);
      operation.report({ logLines });
    }
  };
  source.onerror = () => {
    closeSource();
    if (logLines.length === 0) operation.report({ isLogUnavailable: true });
  };

  return () => {
    isStopped = true;
    stopPolling();
    closeSource();
  };
}
