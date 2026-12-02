import { describe, expect, it } from "vitest";
import {
  connectorPassthroughUrl,
  forwardedResponse,
  jsonResponse,
} from "../../../testing";
import {
  LISTED_MACHINE_HOST_ID,
  LISTED_MACHINE_ID,
  listedMachine,
  machineSizeOptions,
} from "../../connector/machines.testing";
import { createDesktopConnectorClient } from "../connector/client";
import { RecordingBackend, requestLine } from "../recordingBackend.testing";
import type { SentRequest } from "../recordingBackend.testing";
import { createDesktopLifecycleClient } from "./client";

const WORKSPACE = "agent-22";
const ACCOUNT = "user-owner-9c21";
const HOST = LISTED_MACHINE_HOST_ID;
const MACHINE = LISTED_MACHINE_ID;

function harness() {
  const backend = new RecordingBackend();
  return {
    backend,
    lifecycle: createDesktopLifecycleClient(
      backend.transport,
      (accountId) => createDesktopConnectorClient(backend.transport, accountId),
      () => undefined,
    ),
  };
}

const SIZE_PATH = `/ui/api/workspaces/${WORKSPACE}/machine-size`;
const MACHINES_PATH = connectorPassthroughUrl(ACCOUNT, "/workspaces");
const SIZE_OPTIONS_PATH = connectorPassthroughUrl(
  ACCOUNT,
  `/machines/${MACHINE}/size-options`,
);

/** A backend whose workspace runs on an Imbue Cloud machine: it names whom
 * to ask the connector as, and the pass-through forwards what `connector`
 * answers each of the connector's own paths. */
function leasedMachineAnswers(
  connector: Record<string, Response | undefined>,
  isRestartInProgress = false,
): (request: SentRequest) => Response {
  return (request) => {
    if (request.path === SIZE_PATH)
      return jsonResponse({
        is_available: false,
        is_read_failed: false,
        connector_machine: { account_id: ACCOUNT, host_id: HOST },
        is_restart_in_progress: isRestartInProgress,
      });
    return (
      connector[request.path]?.clone() ??
      forwardedResponse({ detail: "Bad gateway" }, 502)
    );
  };
}

const LISTED_MACHINE = listedMachine({
  agent_id: "agent-of-the-pool-host",
  target_memory_units: 16,
});

const SIZE_OPTIONS = machineSizeOptions("ally");

describe("what the desktop's lifecycle client asks its backend, for the methods that answer a result", () => {
  it("reads the create form's options under the account, leaving the local probes out for an Imbue Cloud create", async () => {
    const { backend, lifecycle } = harness();

    await lifecycle.creation.formOptions("user 1", false);
    await lifecycle.creation.formOptions("user 1", true);

    expect(backend.sent).toEqual([
      {
        method: "GET",
        path: "/ui/api/create/form-defaults?account=user+1",
        credentials: "same-origin",
      },
      {
        method: "GET",
        path: "/ui/api/create/form-defaults?account=user+1&skip_local_probes=1",
        credentials: "same-origin",
      },
    ]);
  });

  it("posts a resize with the change as its body", async () => {
    const { backend, lifecycle } = harness();

    await lifecycle.workspaces.resize(WORKSPACE, {
      cpu_count: 4,
      memory_gb: 8,
    });

    expect(backend.sent).toEqual([
      {
        method: "POST",
        path: `/api/v1/workspaces/${WORKSPACE}/machine-size`,
        body: { cpu_count: 4, memory_gb: 8 },
        credentials: "same-origin",
        contentType: "application/json",
      },
    ]);
  });

  it("posts a rename with the name", async () => {
    const { backend, lifecycle } = harness();

    await lifecycle.workspaces.rename(WORKSPACE, "alpha");

    expect(backend.sent).toEqual([
      {
        method: "POST",
        path: `/api/v1/workspaces/${WORKSPACE}/rename`,
        body: { name: "alpha" },
        credentials: "same-origin",
        contentType: "application/json",
      },
    ]);
  });

  it("patches the workspace with its new colour", async () => {
    const { backend, lifecycle } = harness();

    await lifecycle.workspaces.recolour(WORKSPACE, "#aabbcc");

    expect(backend.sent).toEqual([
      {
        method: "PATCH",
        path: `/api/v1/workspaces/${WORKSPACE}`,
        body: { color: "#aabbcc" },
        credentials: "same-origin",
        contentType: "application/json",
      },
    ]);
  });

  it("answers the size the backend reads for a machine on this computer's own providers, and asks the connector nothing", async () => {
    const { backend, lifecycle } = harness();
    const recorded = {
      is_available: true,
      cpu_count: 4,
      memory_gb: 8,
      disk_gb: 100,
      is_resizable: true,
      is_disk_resizable: true,
      connector_machine: null,
      is_restart_in_progress: false,
    };
    backend.answerJson(recorded);

    const size = await lifecycle.workspaces.machineSize(WORKSPACE, false);
    const offered = await lifecycle.workspaces.machineSize(WORKSPACE, true);

    expect(size).toEqual({ ok: true, status: 200, body: recorded });
    expect(offered).toEqual(size);
    expect(backend.sent).toEqual([
      { method: "GET", path: SIZE_PATH, credentials: "same-origin" },
      { method: "GET", path: SIZE_PATH, credentials: "same-origin" },
    ]);
  });

  it("reads an Imbue Cloud machine's size from the connector, as the account the backend names", async () => {
    const { backend, lifecycle } = harness();
    backend.answer = leasedMachineAnswers({
      [MACHINES_PATH]: forwardedResponse([LISTED_MACHINE]),
    });

    const size = await lifecycle.workspaces.machineSize(WORKSPACE, false);

    // The machine is found by the host id the backend named, which is not
    // the workspace's own id.
    expect(size).toMatchObject({
      ok: true,
      body: {
        is_available: true,
        cpu_count: null,
        memory_gb: 8,
        disk_gb: 28,
        target_memory_gb: 16,
        is_restart_needed_to_apply: true,
        is_running: true,
        is_resize_offer_pending: true,
        is_resizable: false,
        is_restart_in_progress: false,
      },
    });
    expect(backend.sent.map(requestLine)).toEqual([
      `GET ${SIZE_PATH}`,
      `GET ${MACHINES_PATH}`,
    ]);
  });

  it("offers an Imbue Cloud machine the sizes the connector says it may be given", async () => {
    const { backend, lifecycle } = harness();
    backend.answer = leasedMachineAnswers({
      [MACHINES_PATH]: forwardedResponse([LISTED_MACHINE]),
      [SIZE_OPTIONS_PATH]: forwardedResponse(SIZE_OPTIONS),
    });

    const size = await lifecycle.workspaces.machineSize(WORKSPACE, true);

    expect(size).toMatchObject({
      ok: true,
      body: {
        is_resizable: true,
        is_disk_resizable: true,
        memory_choices_gb: [8, 16, 24, 32, 40, 48, 56, 64, 72],
        is_memory_capped_by_plan: true,
        plan_memory_limit_gb: 80,
        other_machines_memory_gb: 8,
        max_disk_gb: 1372,
        plan_disk_limit_gb: 1400,
        other_machines_disk_gb: 28,
      },
    });
    expect(backend.sent.map(requestLine)).toEqual([
      `GET ${SIZE_PATH}`,
      `GET ${MACHINES_PATH}`,
      `GET ${SIZE_OPTIONS_PATH}`,
    ]);
  });

  it("shows an Imbue Cloud machine's size read-only when the connector does not say what it may be given", async () => {
    const { backend, lifecycle } = harness();
    backend.answer = leasedMachineAnswers({
      [MACHINES_PATH]: forwardedResponse([LISTED_MACHINE]),
    });

    const size = await lifecycle.workspaces.machineSize(WORKSPACE, true);

    expect(size).toMatchObject({
      body: { is_available: true, memory_gb: 8, is_resizable: false },
    });
    expect(size.ok && size.body).not.toHaveProperty("is_resize_offer_pending");
  });

  it.each([
    ["the connector does not list the account's machines", {}],
    [
      "the connector lists no machine for the workspace",
      { [MACHINES_PATH]: forwardedResponse([]) },
    ],
  ])(
    "says an Imbue Cloud machine's size could not be read when %s, and still whether the app is restarting it",
    async (_case, connector) => {
      const { backend, lifecycle } = harness();
      backend.answer = leasedMachineAnswers(connector, true);

      expect(await lifecycle.workspaces.machineSize(WORKSPACE, false)).toEqual({
        ok: true,
        status: 200,
        body: {
          is_available: false,
          is_read_failed: true,
          is_restart_in_progress: true,
        },
      });
    },
  );

  it("reads what is wrong with a workspace from its recovery state", async () => {
    const { backend, lifecycle } = harness();
    backend.answerJson({ agent_id: WORKSPACE, health: "stuck" });

    const state = await lifecycle.recovery.state("host-abc");

    expect(backend.sent).toEqual([
      {
        method: "GET",
        path: "/ui/api/workspaces/host-abc/recovery-info",
        credentials: "same-origin",
      },
    ]);
    expect(state).toEqual({
      ok: true,
      status: 200,
      body: { agent_id: WORKSPACE, health: "stuck" },
    });
  });
});
