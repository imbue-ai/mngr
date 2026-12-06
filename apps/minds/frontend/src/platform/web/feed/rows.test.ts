// How the web derives the home page's rows, one case for each thing the web
// can find of a workspace.

import { describe, expect, it } from "vitest";
import type { UiWorkspaceEntry } from "../../feed/messages";
import { remoteLocationBadgeFor } from "../../../views/pages/landing-controls";
import type { WorkspaceRecord } from "../account/workspaceRecords";
import type { Machine } from "../../connector/machines";
import type {
  WorkspaceReachProbe,
  WorkspaceReachState,
} from "../workspace/reach";
import {
  deriveWorkspaceRows,
  MANAGED_FROM_DESKTOP_LOCATION,
  workspacesToProbe,
} from "./rows";
import type { WorkspaceReading } from "./rows";

const ACCOUNT = { userId: "user-1", email: "owner@example.com" };
const ID = "agent-1";
const HOST = "host-1";
const CONNECTION_HEX = "0123456789abcdef0123456789abcdef";
/** The provider a record names for a workspace on an AWS account of the user's own. */
const OWN_AWS = `aws_${CONNECTION_HEX}`;

function record(overrides: Partial<WorkspaceRecord> = {}): WorkspaceRecord {
  return {
    agent_id: ID,
    host_id: HOST,
    display_name: "Alpha",
    color: "#336699",
    provider_kind: "imbue_cloud_owner-example-com",
    hosting_device_id: null,
    device_label: "web",
    state: "active",
    destroyed_at: null,
    restored_from_host_id: null,
    encrypted_secrets: "sealed",
    revision: 3,
    created_at: "2026-11-01T00:00:00Z",
    updated_at: "2026-11-01T00:00:00Z",
    ...overrides,
  };
}

function machine(status: string, overrides: Partial<Machine> = {}): Machine {
  return {
    agent_id: ID,
    host_id: HOST,
    host_db_id: "db-1",
    host_name: "alpha",
    status,
    leased_at: "2026-11-01T00:00:00Z",
    ...overrides,
  } as Machine;
}

function probe(
  state: WorkspaceReachState,
  isShellReady: boolean | null = true,
  isHandoffDue = state === "NO_SESSION",
): WorkspaceReachProbe {
  return {
    state,
    address:
      state === "NO_WEB_ACCESS" || state === "UNKNOWN"
        ? null
        : { hostId: HOST, domain: "w.example", entryLabel: "shell-1" },
    isShellReady,
    isHandoffDue,
    serviceLabels: {},
    detail: "",
  };
}

function reading(overrides: Partial<WorkspaceReading>): WorkspaceReading {
  return {
    account: ACCOUNT,
    records: [],
    machines: [],
    probes: new Map(),
    shared: [],
    isSharedListingRead: true,
    isCreating: () => false,
    isDestroying: () => false,
    wasRemote: () => false,
    isUpdating: () => false,
    bringingUp: () => null,
    appsOf: () => [],
    hasReadApps: () => false,
    hasUnansweredAppsRead: () => false,
    hasFailedHandoff: () => false,
    wallpaperVersionOf: () => "",
    ...overrides,
  };
}

function rowsOf(overrides: Partial<WorkspaceReading>) {
  return deriveWorkspaceRows(reading(overrides));
}

function onlyRow(overrides: Partial<WorkspaceReading>): UiWorkspaceEntry {
  const { message } = rowsOf(overrides);
  expect(message.workspaces).toHaveLength(1);
  return message.workspaces[0];
}

/** A record as the connector writes one for a lease: a desktop's create. */
function bareRecord(): WorkspaceRecord {
  return record({ revision: 1, encrypted_secrets: null, device_label: "" });
}

describe("a workspace this tab is creating", () => {
  it("is a create under way, which the tab's creating page follows", () => {
    const row = onlyRow({
      records: [record()],
      machines: [machine("running")],
      isCreating: (id) => id === ID,
    });

    expect(row).toMatchObject({
      id: ID,
      name: "Alpha",
      accent: "#336699",
      create_attempt_state: "creating",
    });
    expect(row.is_remote).toBeUndefined();
  });

  it("is a create under way while its claim still runs, too", () => {
    const row = onlyRow({
      records: [record({ revision: 1 })],
      machines: [machine("running", { is_claim_running: true })],
      isCreating: (id) => id === ID,
    });

    expect(row.create_attempt_state).toBe("creating");
    expect(row.is_remote).toBeUndefined();
  });

  it("is not asked at its share address, and is no workspace to restore a window onto", () => {
    const found = reading({
      records: [record()],
      machines: [machine("running")],
      isCreating: (id) => id === ID,
    });

    expect(workspacesToProbe(found)).toEqual([]);
    expect(deriveWorkspaceRows(found).message.restorable_workspace_ids).toEqual(
      [],
    );
  });
});

describe("a machine whose claim the connector says is running, which is not this tab's", () => {
  const found = reading({
    records: [record({ revision: 1 })],
    machines: [machine("running", { is_claim_running: true })],
    // Whatever else is true of it: an answer at its address changes nothing.
    probes: new Map([[ID, probe("OWNER")]]),
  });

  it("is being created, under its record's name and colour, and is a row this tab cannot enter", () => {
    const { message } = deriveWorkspaceRows(found);

    expect(message.workspaces).toHaveLength(1);
    expect(message.workspaces[0]).toMatchObject({
      id: ID,
      name: "Alpha",
      accent: "#336699",
      create_attempt_state: "creating",
      is_remote: true,
    });
  });

  it("offers nothing: it is not asked at its address, not acted on, and no window is restored onto it", () => {
    const rows = deriveWorkspaceRows(found);

    expect(workspacesToProbe(found)).toEqual([]);
    expect(rows.ownerIds).toEqual([]);
    expect(rows.actableIds).toEqual([]);
    expect(rows.health.size).toBe(0);
    expect(rows.message.restorable_workspace_ids).toEqual([]);
  });

  it("is a workspace like any other once the claim has ended", () => {
    const row = onlyRow({
      records: [record({ revision: 1 })],
      machines: [machine("running")],
      probes: new Map([[ID, probe("OWNER")]]),
    });

    expect(row.create_attempt_state).toBeUndefined();
    expect(row.liveness).toBe("RUNNING");
  });
});

describe("a machine whose record is bare, as a lease writes it", () => {
  it("is no row: it is a desktop's create, under way or yet to be discarded", () => {
    const found = reading({
      records: [bareRecord()],
      machines: [machine("running")],
    });

    expect(deriveWorkspaceRows(found).message.workspaces).toEqual([]);
    expect(workspacesToProbe(found)).toEqual([]);
  });

  it("is no row however long ago the machine was leased", () => {
    const { message } = rowsOf({
      records: [bareRecord()],
      machines: [machine("running", { leased_at: "2020-01-01T00:00:00Z" })],
    });

    expect(message.workspaces).toEqual([]);
  });
});

describe("a workspace's apps and pictures", () => {
  /** The one row of a workspace whose machine is `status` and that answered
   * `state` when asked, or was not asked yet for `null`. */
  function rowThatAnswered(
    state: WorkspaceReachState | null,
    overrides: Partial<WorkspaceReading> = {},
    status = "running",
  ): UiWorkspaceEntry {
    return onlyRow({
      records: [record()],
      machines: [machine(status)],
      probes: new Map(state === null ? [] : [[ID, probe(state)]]),
      ...overrides,
    });
  }

  it("are on its row as they were last read, and absent from one never read", () => {
    const apps = [
      {
        name: "web",
        display_name: "Web",
        label: "web-r4nd",
        icon_version: "abc",
      },
    ];
    const read = onlyRow({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("OWNER")]]),
      appsOf: () => apps,
      hasReadApps: () => true,
      wallpaperVersionOf: () => "0123456789ab",
    });
    const unread = onlyRow({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("OWNER")]]),
    });

    expect(read.apps).toEqual(apps);
    expect(read.wallpaper_version).toBe("0123456789ab");
    expect(unread.apps).toBeUndefined();
    expect(unread.wallpaper_version).toBeUndefined();
  });

  it("are an empty list on the row of a workspace that was read and has none, which is not one still to be read", () => {
    const read = rowThatAnswered("OWNER", { hasReadApps: () => true });

    expect(read.apps).toEqual([]);
  });

  it("are waited for before a running workspace has been asked how it is, and while a handoff may still sign this browser in to it", () => {
    expect(rowThatAnswered(null).apps).toBeUndefined();
    expect(rowThatAnswered("NO_SESSION").apps).toBeUndefined();
  });

  it.each([
    ["does not answer", "NOT_ANSWERING", {}, "running"],
    ["answers to someone who is not its owner", "NOT_OWNER", {}, "running"],
    [
      "is in a browser that carries no session of it",
      "BROWSER_UNSUPPORTED",
      {},
      "running",
    ],
    ["the connector could not say the address of", "UNKNOWN", {}, "running"],
    [
      "left a read of its apps unanswered",
      "OWNER",
      { hasUnansweredAppsRead: () => true },
      "running",
    ],
    [
      "a handoff could not sign this browser in to",
      "NO_SESSION",
      { hasFailedHandoff: () => true },
      "running",
    ],
    ["is stopped and has not been asked yet", null, {}, "stopped"],
  ] satisfies [
    string,
    WorkspaceReachState | null,
    Partial<WorkspaceReading>,
    string,
  ][])(
    "are not waited for of a workspace that %s, whose row says it has none",
    (_name, state, overrides, status) => {
      expect(rowThatAnswered(state, overrides, status).apps).toEqual([]);
    },
  );

  it("are not waited for on a row the web cannot act on", () => {
    const remote = rowThatAnswered("NO_WEB_ACCESS");

    expect(remote.is_remote).toBe(true);
    expect(remote.apps).toEqual([]);
  });

  it("are what was last read of a workspace that has stopped answering since", () => {
    const apps = [
      { name: "web", display_name: "Web", label: "web-r4nd", icon_version: "" },
    ];

    const silent = rowThatAnswered("NOT_ANSWERING", {
      appsOf: () => apps,
      hasReadApps: () => true,
    });

    expect(silent.apps).toEqual(apps);
  });
});

describe("a record with a running machine", () => {
  it("is running and healthy when its owner answered", () => {
    const rows = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("OWNER")]]),
    });

    expect(rows.message.workspaces[0]).toMatchObject({
      id: ID,
      liveness: "RUNNING",
      supports_shutdown: true,
      provider_label: "Imbue Cloud",
      is_owned: true,
    });
    expect(rows.health.get(ID)).toBe("healthy");
    expect(rows.ownerIds).toEqual([ID]);
    expect(rows.message.restorable_workspace_ids).toEqual([ID, HOST]);
  });

  it("is not answering, which the recovery page is offered for, when nothing answers at its address", () => {
    const rows = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("NOT_ANSWERING", null)]]),
    });

    expect(rows.message.workspaces[0].liveness).toBe("RUNNING");
    expect(rows.health.get(ID)).toBe("stuck");
    expect(rows.ownerIds).toEqual([]);
  });

  it("is not answering when its gateway is up and its shell behind it is not", () => {
    const rows = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("OWNER", false)]]),
    });

    expect(rows.health.get(ID)).toBe("stuck");
  });

  it("is not called unwell while it applies an update, which takes its services down", () => {
    const rows = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("NOT_ANSWERING", null)]]),
      isUpdating: (id) => id === ID,
    });

    expect(rows.health.get(ID)).toBe("healthy");
  });

  it("is not called unwell while it applies an update behind a gateway that still answers", () => {
    const rows = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("OWNER", false)]]),
      isUpdating: (id) => id === ID,
    });

    expect(rows.health.get(ID)).toBe("healthy");
    expect(rows.ownerIds).toEqual([ID]);
  });

  it.each(["start", "restart"] as const)(
    "is being brought back, and not unwell, while this tab's %s has not got its workspace to answer",
    (kind) => {
      const silent = rowsOf({
        records: [record()],
        machines: [machine("running")],
        probes: new Map([[ID, probe("NOT_ANSWERING", null)]]),
        bringingUp: (id) => (id === ID ? kind : null),
      });
      const shellDown = rowsOf({
        records: [record()],
        machines: [machine("running")],
        probes: new Map([[ID, probe("OWNER", false)]]),
        bringingUp: (id) => (id === ID ? kind : null),
      });

      expect(silent.health.get(ID)).toBe("recovering");
      expect(silent.recoveryKinds.get(ID)).toBe(kind);
      expect(shellDown.health.get(ID)).toBe("recovering");
      expect(shellDown.recoveryKinds.get(ID)).toBe(kind);
    },
  );

  it("names no recovery for a workspace that answers while this tab brings it up, or that is unwell with none running", () => {
    const answering = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("OWNER", true)]]),
      bringingUp: () => "start",
    });
    const unwell = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("NOT_ANSWERING", null)]]),
    });

    expect(answering.health.get(ID)).toBe("healthy");
    expect(answering.recoveryKinds.size).toBe(0);
    expect(unwell.health.get(ID)).toBe("stuck");
    expect(unwell.recoveryKinds.size).toBe(0);
  });

  it.each([
    ["names no session", probe("NO_SESSION", null)],
    ["holds another account's session", probe("NOT_OWNER", true, true)],
  ])(
    "is one to sign this browser in to, and waits for its apps, when its gateway answers and %s",
    (_name, answered) => {
      const reading = {
        records: [record()],
        machines: [machine("running")],
        probes: new Map([[ID, answered]]),
      };
      const rows = rowsOf(reading);

      expect(rows.handoffDueIds).toEqual([ID]);
      expect(rows.health.get(ID)).toBe("healthy");
      expect(rows.ownerIds).toEqual([]);
      expect(onlyRow(reading).apps).toBeUndefined();
    },
  );

  it("keeps whatever was last said of its health when the connector could not say where it is", () => {
    const rows = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("UNKNOWN", null)]]),
    });

    expect(rows.message.workspaces[0].liveness).toBe("RUNNING");
    expect(rows.health.has(ID)).toBe(false);
    expect(rows.unreadIds).toEqual([ID]);
  });

  it("is named as being removed while this tab destroys it", () => {
    const rows = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("OWNER")]]),
      isDestroying: (id) => id === ID,
    });

    expect(rows.message.destroying_agent_ids).toEqual([ID]);
  });
});

describe("a record with a machine that is not running", () => {
  it.each([
    ["stopping", "STOPPING"],
    ["stopped", "STOPPED"],
    ["starting", "STARTING"],
    ["something-newer", "UNKNOWN"],
  ])("shows a machine that is %s as %s", (status, liveness) => {
    const rows = rowsOf({
      records: [record()],
      machines: [machine(status, { stop_kind: "owner" })],
      probes: new Map([[ID, probe("NOT_ANSWERING", null)]]),
    });

    expect(rows.message.workspaces[0]).toMatchObject({
      liveness,
      stop_kind: "owner",
      supports_shutdown: true,
    });
    // A machine that is not running is not one that fails to answer.
    expect(rows.health.get(ID)).toBe("healthy");
  });
});

describe("a record of a workspace with no web access", () => {
  it("is managed from the desktop app when it is an Imbue Cloud machine", () => {
    const rows = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("NO_WEB_ACCESS", null)]]),
    });

    expect(rows.message.workspaces[0]).toMatchObject({
      is_remote: true,
      remote_kind: "cloud",
      location: MANAGED_FROM_DESKTOP_LOCATION,
    });
    expect(rows.message.workspaces[0].liveness).toBeUndefined();
    expect(rows.message.remote_workspace_states).toEqual({
      [ID]: { state: "" },
    });
    expect(rows.message.restorable_workspace_ids).toEqual([]);
  });

  it("is named by the computer it runs on when it is a desktop's own", () => {
    const local = record({
      provider_kind: "docker",
      device_label: "Josh's laptop",
    });
    const found = reading({
      records: [local],
      probes: new Map([[ID, probe("NO_WEB_ACCESS", null)]]),
    });

    expect(workspacesToProbe(found)).toEqual([ID]);
    expect(deriveWorkspaceRows(found).message.workspaces[0]).toMatchObject({
      is_remote: true,
      remote_kind: "other_device",
      location: "Josh's laptop",
    });
    expect(
      remoteLocationBadgeFor(deriveWorkspaceRows(found).message.workspaces[0]),
    ).toBe("on Josh's laptop");
  });

  it.each([
    ["aws", "AWS"],
    ["gcp", "GCP"],
    ["azure", "Azure"],
    ["modal", "Modal"],
  ])(
    "is named by the cloud account it runs on, and by no computer, when its record names a connection to %s",
    (backend, label) => {
      const row = onlyRow({
        records: [
          record({
            provider_kind: `${backend}_${CONNECTION_HEX}`,
            device_label: "ip-172-31-13-53",
          }),
        ],
        probes: new Map([[ID, probe("NO_WEB_ACCESS", null)]]),
      });

      expect(row.is_remote).toBe(true);
      expect(remoteLocationBadgeFor(row)).toBe(`on your ${label} account`);
    },
  );

  it.each(["aws", "aws-us-east-1", `lima_${CONNECTION_HEX}`, "aws_0123"])(
    "is named by its computer when its record names %s, which is no connection to a cloud account",
    (providerKind) => {
      const row = onlyRow({
        records: [
          record({ provider_kind: providerKind, device_label: "laptop" }),
        ],
        probes: new Map([[ID, probe("NO_WEB_ACCESS", null)]]),
      });

      expect(remoteLocationBadgeFor(row)).toBe("on laptop");
    },
  );

  it("is named by the cloud account it runs on through a poll in which the connector could not say where it is", () => {
    const row = onlyRow({
      records: [record({ provider_kind: OWN_AWS, device_label: "laptop" })],
      probes: new Map([[ID, probe("UNKNOWN", null)]]),
      wasRemote: (id) => id === ID,
    });

    expect(remoteLocationBadgeFor(row)).toBe("on your AWS account");
  });

  it("stays so through a poll in which the connector could not say where it is", () => {
    const rows = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("UNKNOWN", null)]]),
      wasRemote: (id) => id === ID,
    });

    expect(rows.message.workspaces[0]).toMatchObject({
      is_remote: true,
      remote_kind: "cloud",
      location: MANAGED_FROM_DESKTOP_LOCATION,
    });
    expect(rows.message.remote_workspace_states).toEqual({
      [ID]: { state: "" },
    });
    expect(rows.actableIds).toEqual([]);
    expect(rows.message.restorable_workspace_ids).toEqual([]);
    expect(rows.unreadIds).toEqual([ID]);
  });

  it("is a row the web can open, with no machine of its own to stop, when a desktop gave it web access", () => {
    const rows = rowsOf({
      records: [record({ provider_kind: "docker", device_label: "laptop" })],
      probes: new Map([[ID, probe("OWNER")]]),
    });

    expect(rows.message.workspaces[0]).toMatchObject({
      supports_shutdown: false,
      // The web has no machine of it to restart either.
      supports_restart: false,
      liveness: "",
    });
    expect(rows.message.workspaces[0].is_remote).toBeUndefined();
    expect(rows.ownerIds).toEqual([ID]);
  });

  it("names the computer that runs such a row, which alone starts, stops, resizes and removes it", () => {
    const named = onlyRow({
      records: [record({ provider_kind: "docker", device_label: "laptop" })],
      probes: new Map([[ID, probe("OWNER")]]),
    });
    expect(named).toMatchObject({
      remote_kind: "other_device",
      location: "laptop",
      provider_label: "",
      supports_restart: false,
    });

    const unnamed = onlyRow({
      records: [
        record({ provider_kind: "docker", device_label: "", revision: 2 }),
      ],
      probes: new Map([[ID, probe("OWNER")]]),
    });
    expect(unnamed.location).toBe("another computer");

    // A machine of Imbue Cloud's is the web's own to act on, and names no other computer.
    const cloud = onlyRow({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("OWNER")]]),
    });
    expect(cloud.provider_label).toBe("Imbue Cloud");
    expect(cloud.remote_kind).toBeUndefined();
    expect(cloud.location).toBeUndefined();
    expect(cloud.supports_restart).toBeUndefined();
  });

  it("stays a row the web opens, with no restart offered, while such a workspace does not answer", () => {
    const rows = rowsOf({
      records: [record({ provider_kind: "docker", device_label: "laptop" })],
      probes: new Map([[ID, probe("NOT_ANSWERING", null)]]),
    });

    expect(rows.message.workspaces[0]).toMatchObject({
      remote_kind: "other_device",
      location: "laptop",
      supports_restart: false,
    });
    expect(rows.message.workspaces[0].is_remote).toBeUndefined();
    expect(rows.health.get(ID)).toBe("stuck");
    expect(rows.actableIds).toEqual([ID]);
  });

  it("stays a row the web follows while such a workspace applies an update, which takes its services down", () => {
    const rows = rowsOf({
      records: [record({ provider_kind: "docker", device_label: "laptop" })],
      probes: new Map([[ID, probe("NOT_ANSWERING", null)]]),
      isUpdating: (id) => id === ID,
    });

    expect(rows.message.workspaces[0].is_remote).toBeUndefined();
    expect(rows.message.remote_workspace_states).toEqual({});
    expect(rows.health.get(ID)).toBe("healthy");
    // The update facts are named from these, and keep the update in flight.
    expect(rows.actableIds).toEqual([ID]);
  });

  it.each(["OWNER", "NOT_ANSWERING"] as const)(
    "is a row the web can open and cannot restart, on no computer, when it runs on a cloud account of the user's own and is %s",
    (state) => {
      const rows = rowsOf({
        records: [record({ provider_kind: OWN_AWS, device_label: "laptop" })],
        probes: new Map([[ID, probe(state)]]),
      });

      expect(rows.message.workspaces[0]).toMatchObject({
        supports_shutdown: false,
        supports_restart: false,
        liveness: "",
      });
      expect(rows.message.workspaces[0].is_remote).toBeUndefined();
      expect(rows.message.workspaces[0].remote_kind).toBeUndefined();
      expect(rows.message.workspaces[0].location).toBeUndefined();
      expect(rows.actableIds).toEqual([ID]);
    },
  );
});

describe("a record of a workspace a desktop runs itself, before it has been asked", () => {
  it.each([
    ["a desktop's own", "docker"],
    ["on a cloud account of the user's own", OWN_AWS],
  ])(
    "says only that it is being checked when it is %s, and is a row the web cannot enter",
    (_name, providerKind) => {
      const found = reading({
        records: [
          record({ provider_kind: providerKind, device_label: "laptop" }),
        ],
      });

      expect(workspacesToProbe(found)).toEqual([ID]);
      const rows = deriveWorkspaceRows(found);
      expect(rows.message.workspaces).toHaveLength(1);
      expect(rows.message.workspaces[0].is_remote).toBe(true);
      expect(remoteLocationBadgeFor(rows.message.workspaces[0])).toBe(
        "Checking…",
      );
      expect(rows.message.remote_workspace_states).toEqual({
        [ID]: { state: "" },
      });
      expect(rows.actableIds).toEqual([]);
      expect(rows.message.restorable_workspace_ids).toEqual([]);
    },
  );
});

describe("a record with nothing left to show", () => {
  it("has no row when its Imbue Cloud machine is gone", () => {
    const found = reading({ records: [record()] });

    expect(workspacesToProbe(found)).toEqual([]);
    expect(deriveWorkspaceRows(found).message.workspaces).toEqual([]);
  });

  it("has no row when it is destroyed", () => {
    const found = reading({
      records: [record({ state: "destroyed" })],
      machines: [machine("running")],
    });

    expect(workspacesToProbe(found)).toEqual([]);
    expect(deriveWorkspaceRows(found).message.workspaces).toEqual([]);
  });
});

describe("a workspace someone else shared with the account", () => {
  it("is listed after the account's own rows, as the listing gave it, and not counted among them", () => {
    const shared: UiWorkspaceEntry = {
      id: "shared-agent-9",
      name: "Theirs",
      accent: "#000000",
      is_owned: false,
    };

    const { message } = rowsOf({
      records: [record()],
      machines: [machine("running")],
      probes: new Map([[ID, probe("OWNER")]]),
      shared: [shared],
    });

    expect(message.workspaces.map((row) => row.id)).toEqual([
      ID,
      "shared-agent-9",
    ]);
    expect(message.workspaces[1]).toBe(shared);
    expect(message.workspace_count_by_account_id).toEqual({
      [ACCOUNT.userId]: 1,
    });
    expect(message.account_id).toBe(ACCOUNT.userId);
  });
});
