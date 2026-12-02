// What the request that asks the local backend for an operation answers.

import type { Operation } from "../../lifecycle/operation";
import type { ClientResult, RequestResult } from "../../result";

/** The operation once the backend has accepted the request for it, and the
 * backend's refusal otherwise. */
export function startedOperation<Step extends string, Result>(
  sent: RequestResult,
  operation: () => Operation<Step, Result>,
): ClientResult<Operation<Step, Result>> {
  return sent.ok ? { ok: true, status: sent.status, body: operation() } : sent;
}
