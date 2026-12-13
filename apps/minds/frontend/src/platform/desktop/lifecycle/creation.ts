import type { LifecycleCreation } from "../../lifecycle/creation";
import { outcomeOf } from "../../result";
import { JSON_HEADERS } from "../paths";
import type { DesktopTransport } from "../transport";
import { createOperation } from "./createOperation";

/** The id of the create the front door accepted; null when its answer names none. */
function createAttemptIdOf(body: unknown): string | null {
  const id = (body as { operation_id?: unknown } | null)?.operation_id;
  return typeof id === "string" ? id : null;
}

export function createDesktopCreation(
  transport: DesktopTransport,
): LifecycleCreation {
  return {
    channelChoice: null,
    formOptions: (accountId, isImbueCloudOnly) => {
      const params = new URLSearchParams({ account: accountId });
      // The local backends are probed for unless the caller has no use for them.
      if (isImbueCloudOnly) params.set("skip_local_probes", "1");
      return transport.request(
        `/ui/api/create/form-defaults?${params.toString()}`,
        { credentials: "same-origin" },
      );
    },
    create: async (request, options) => {
      const sent = await transport.request("/api/v1/workspaces", {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify(request),
      });
      if (!sent.ok) return sent;
      const createAttemptId = createAttemptIdOf(sent.body);
      // An acceptance that names no attempt leaves nothing to follow.
      if (createAttemptId === null) return { ok: false, ...outcomeOf(sent) };
      return {
        ok: true,
        status: sent.status,
        body: createOperation(transport, createAttemptId, options?.schedule),
      };
    },
    resume: (operationId, options) =>
      createOperation(transport, operationId, options?.schedule),
    entryWhileCreating: () => null,
  };
}
