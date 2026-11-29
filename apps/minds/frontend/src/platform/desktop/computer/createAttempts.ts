import type {
  ComputerCreateAttempts,
  DiscardEnd,
  DiscardOptions,
} from "../../computer/createAttempts";
import { browserSchedule } from "../../lifecycle/operation";
import type { ClientResult } from "../../result";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";

/** How often a running discard is checked on. */
const DISCARD_POLL_MS = 1000;

const DISCARDED: ClientResult<DiscardEnd> = {
  ok: true,
  status: 200,
  body: { isDiscarded: true },
};

const WAIT_ABANDONED: ClientResult<DiscardEnd> = {
  ok: false,
  status: 0,
  body: null,
  answeredBy: "nobody",
};

async function discard(
  transport: DesktopTransport,
  createAttemptId: string,
  options: DiscardOptions,
): Promise<ClientResult<DiscardEnd>> {
  const schedule = options.schedule ?? browserSchedule;
  const isAbandoned = (): boolean => options.signal?.aborted === true;
  const attempt = segment(createAttemptId);
  const started = await transport.json(
    `/api/v1/workspaces/create-attempts/${attempt}/discard`,
    { method: "POST" },
  );
  if (isAbandoned()) return WAIT_ABANDONED;
  // A 404 means the record is already gone: the attempt was discarded from
  // another window, or the destroy of the workspace it made has begun.
  if (!started.ok) return started.status === 404 ? DISCARDED : started;
  for (;;) {
    const polled = await transport.json(
      `/api/v1/workspaces/operations/create-attempt-discard/${attempt}`,
    );
    if (isAbandoned()) return WAIT_ABANDONED;
    // A discard with no more to tell answers 404. The read of a removal that
    // is DONE clears the record, and the record of an attempt that made its
    // workspace is deleted as that workspace's destroy starts.
    if (!polled.ok) return polled.status === 404 ? DISCARDED : polled;
    const body = polled.body as {
      is_done?: boolean;
      status?: string;
      log?: string;
    } | null;
    if (body?.is_done === true) return DISCARDED;
    if (body?.status === "FAILED")
      return {
        ok: true,
        status: polled.status,
        body: { isDiscarded: false, log: body.log ?? "" },
      };
    await new Promise<void>((resolve) => schedule(resolve, DISCARD_POLL_MS));
    if (isAbandoned()) return WAIT_ABANDONED;
  }
}

export function createDesktopCreateAttempts(
  transport: DesktopTransport,
): ComputerCreateAttempts {
  return {
    detail: (createAttemptId) =>
      transport.request(`/ui/api/create/attempts/${segment(createAttemptId)}`, {
        credentials: "same-origin",
      }),
    dismiss: (createAttemptId) =>
      transport.request(
        `/api/v1/workspaces/create-attempts/${segment(createAttemptId)}`,
        { method: "DELETE", credentials: "same-origin" },
      ),
    discard: (createAttemptId, options) =>
      discard(transport, createAttemptId, options ?? {}),
    retryFormOptions: (accountId, retryId) => {
      const params = new URLSearchParams({
        account: accountId,
        retry: retryId,
      });
      return transport.request(
        `/ui/api/create/form-defaults?${params.toString()}`,
        { credentials: "same-origin" },
      );
    },
  };
}
