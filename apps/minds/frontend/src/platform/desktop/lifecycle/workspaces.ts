import type { ConnectorClient } from "../../connector/client";
import { readMachineSize } from "../../lifecycle/machineSize";
import type { LifecycleWorkspaces } from "../../lifecycle/workspaces";
import type { StartedOperation } from "../../lifecycle/operation";
import type { JsonObject, RequestResult } from "../../result";
import { lifecyclePost } from "../lifecycleRequests";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";
import { destroyOperation } from "./destroyOperation";
import { restartOperation } from "./restartOperation";
import { startedOperation } from "./started";
import { endedOperation } from "./watchedOperation";

function workspacePath(workspaceId: string): string {
  return `/api/v1/workspaces/${segment(workspaceId)}`;
}

function settingsPath(workspaceId: string): string {
  return `/ui/api/workspaces/${segment(workspaceId)}`;
}

function jsonInit(method: string, body: unknown): RequestInit {
  return { method, headers: JSON_HEADERS, body: JSON.stringify(body) };
}

/** Whom the backend says to ask the connector as, and about which machine,
 * for the size of a machine that is Imbue Cloud's to answer for. */
interface ConnectorMachineReference {
  readonly account_id: string;
  readonly host_id: string;
}

function connectorMachineOf(answer: unknown): ConnectorMachineReference | null {
  const reference = (answer as { connector_machine?: unknown } | null)
    ?.connector_machine;
  if (reference === null || typeof reference !== "object") return null;
  const { account_id: accountId, host_id: hostId } = reference as JsonObject;
  return typeof accountId === "string" && typeof hostId === "string"
    ? { account_id: accountId, host_id: hostId }
    : null;
}

/** `connector` answers the connector for an account, or null for the
 * device's own. `onMachineRun` is told of each workspace whose machine a
 * start or a restart made here has just run, so that what is shown of the
 * workspace is read again. */
export function createDesktopWorkspaces(
  transport: DesktopTransport,
  connector: (accountId: string) => ConnectorClient | null,
  onMachineRun: (workspaceId: string) => void,
): LifecycleWorkspaces {
  function post(path: string, body: unknown): Promise<RequestResult> {
    return transport.json(path, jsonInit("POST", body));
  }
  // The backend answers a start or a stop only once the machine has started
  // or stopped, so the request is the whole operation.
  async function runToEnd(
    workspaceId: string,
    action: "start" | "stop",
  ): StartedOperation<"done", null> {
    const sent = await transport.json(
      `${workspacePath(workspaceId)}/${action}`,
      { method: "POST" },
    );
    if (sent.ok && action === "start") onMachineRun(workspaceId);
    return startedOperation(sent, () =>
      endedOperation(workspaceId, "done", {
        ok: true,
        status: sent.status,
        body: null,
      }),
    );
  }
  return {
    start: (workspaceId) => runToEnd(workspaceId, "start"),
    stop: (workspaceId) => runToEnd(workspaceId, "stop"),
    restart: async (workspaceId, options) =>
      startedOperation(
        await post(`${workspacePath(workspaceId)}/restart`, { scope: "host" }),
        () => {
          const operation = restartOperation(
            transport,
            workspaceId,
            options?.schedule,
          );
          // A restart that was declined changed nothing. The end arrives
          // only while something follows the operation.
          void operation.result.then((end) => {
            if (!end.ok || end.body.outcome !== "declined")
              onMachineRun(workspaceId);
          });
          return operation;
        },
      ),
    destroy: async (workspaceId, options) =>
      startedOperation(
        await lifecyclePost(
          transport,
          `${workspacePath(workspaceId)}/destroy`,
          {},
        ),
        () => destroyOperation(transport, workspaceId, options?.schedule),
      ),
    destroyUnderWay: (workspaceId, options) =>
      destroyOperation(transport, workspaceId, options?.schedule),
    resize: (workspaceId, change) =>
      post(`${workspacePath(workspaceId)}/machine-size`, change),
    rename: (workspaceId, name) =>
      post(`${workspacePath(workspaceId)}/rename`, { name }),
    recolour: (workspaceId, color) =>
      transport.json(workspacePath(workspaceId), jsonInit("PATCH", { color })),
    // The backend answers the size of a machine on this computer's own
    // providers. An Imbue Cloud machine's is the connector's to say, with
    // what it may be resized to, so the backend names whom to ask instead.
    machineSize: async (workspaceId, isResizeOfferIncluded) => {
      const answered = await transport.json(
        `${settingsPath(workspaceId)}/machine-size`,
      );
      const reference = answered.ok ? connectorMachineOf(answered.body) : null;
      if (!answered.ok || reference === null) return answered;
      const isRestartInProgress =
        (answered.body as JsonObject)["is_restart_in_progress"] === true;
      const machines = connector(reference.account_id)?.machines ?? null;
      const size =
        machines === null
          ? null
          : await readMachineSize(
              machines,
              reference.host_id,
              isResizeOfferIncluded,
              isRestartInProgress,
            );
      // Every leased machine has a size, so one the connector did not show
      // is one that could not be read.
      return {
        ...answered,
        body:
          size !== null && size["is_available"] === true
            ? size
            : {
                is_available: false,
                is_read_failed: true,
                is_restart_in_progress: isRestartInProgress,
              },
      };
    },
  };
}
