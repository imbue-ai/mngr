import { describe, expect, it } from "vitest";
import {
  awsCatalogService,
  catalogPermission,
  catalogScope,
  catalogService,
  machineCatalog,
  machineSnapshot,
  permissionRequest,
} from "../platform/machine/fixtures.testing";
import type {
  MachineCatalog,
  MachineSnapshot,
  SnapshotOwnPermission,
} from "../platform/machine/operations";
import {
  buildFileSharingToggles,
  buildPermissionsView,
  buildRemoteExecutionToggles,
  buildWaitingRequests,
  buildWorkspaceToggles,
  collapseHome,
} from "./permissionsView";
import type { PermissionsViewContext } from "./permissionsView";
import { thisComputer } from "./thisComputer.testing";
import type {
  DesktopEgressSetting,
  PathSync,
  PermissionScopePanel,
  SelfPermissionToggle,
  WorkspacePermissionsView,
} from "./views";
import { WORKSPACE_VERBS } from "./workspaceVerbs";

const ACCOUNT = "alice@example.com";
const DEVICE_ID = "device-7f3a91";
const OTHER_DEVICE_ID = "device-c04e55";
const THIRD_DEVICE_ID = "device-19bd02";
const WORKSPACE_ID = "agent-" + "c".repeat(8);
const SIBLING_AGENT_ID = "agent-" + "d".repeat(8);

const SHARED_PATH_PERMISSION = `minds-file-server-read-${DEVICE_ID}:/Users/me/notes`;
// A name of the policy's own rule that no row of the tab stands for.
const BASELINE_PERMISSION = "minds-api-proxy-call-agent-123";
// CLEANUP: drop this name and the cases that use it with the code they cover, once no policy
// carries a device-less file-sharing grant.
const LEGACY_SHARED_PATH_PERMISSION = "minds-file-server-read-/Users/me/notes";
const THIS_DESKTOP_REMOTE_EXECUTION = `remote-execution-${DEVICE_ID}`;
const OTHER_DESKTOP_REMOTE_EXECUTION = `remote-execution-${OTHER_DEVICE_ID}`;

const SLACK = catalogService({
  scopes: [
    catalogScope({
      permissions: [
        catalogPermission("slack-read-all", "All reads."),
        catalogPermission("slack-write-all", "All writes."),
        catalogPermission("slack-chat-read", "Get permalinks."),
        catalogPermission("slack-chat-write", "Send messages."),
      ],
    }),
  ],
});

const GITHUB = catalogService({
  name: "github",
  display_name: "GitHub",
  scopes: [
    catalogScope({
      scope: "github-rest-api",
      display_name: "GitHub",
      permissions: [catalogPermission("github-read-all")],
    }),
  ],
});

// A multi-permission scope with descriptions (Slack), a service with no
// account to offer under Add connection (GitHub), and one connected by typing
// credentials in (AWS).
const PERMISSIONS_CATALOG = machineCatalog([SLACK, GITHUB, awsCatalogService()]);

const DESKTOP_EGRESS_CATALOG = machineCatalog([
  catalogService({ scopes: [catalogScope({ permissions: [catalogPermission("slack-read-all")] })] }),
  catalogService({
    name: "github",
    display_name: "GitHub",
    scopes: [
      catalogScope({
        scope: "github-rest-api",
        display_name: "GitHub",
        permissions: [catalogPermission("github-read-all")],
      }),
      catalogScope({
        scope: "github-git",
        display_name: "GitHub Git",
        permissions: [catalogPermission("github-git-read")],
      }),
    ],
  }),
]);

// A hosted MCP service: the session handshake every grant carries, beside two
// permissions the user picks.
const IMPLICIT_PERMISSIONS_CATALOG = machineCatalog([
  catalogService({
    name: "notion-mcp",
    display_name: "Notion (MCP)",
    scopes: [
      catalogScope({
        scope: "notion-mcp-api",
        display_name: "Notion (MCP)",
        permissions: [
          catalogPermission("notion-mcp-session", "Open and maintain an MCP session.", true),
          catalogPermission("notion-mcp-read-all", "Read everything."),
          catalogPermission("notion-mcp-search", "Search the workspace."),
        ],
      }),
    ],
  }),
]);

/** What a snapshot lists for a policy whose own rule holds `granted` and
 * whose definitions hold `defined`. */
function ownPermissions(granted: readonly string[], defined: readonly string[] = []): SnapshotOwnPermission[] {
  return [...new Set([...granted, ...defined])].map((name) => ({
    name,
    is_granted: granted.includes(name),
    is_defined: defined.includes(name),
  }));
}

function ownSnapshot(granted: readonly string[], defined: readonly string[] = []): MachineSnapshot {
  return machineSnapshot({ own_permissions: ownPermissions(granted, defined) });
}

function storedAccounts(accountsByService: Readonly<Record<string, readonly string[]>>): MachineSnapshot["accounts"] {
  return Object.keys(accountsByService)
    .sort()
    .flatMap((service) =>
      accountsByService[service].map((account) => ({ service, account, credential_type: "authorizationBearer" })),
    );
}

function viewOf(
  snapshot: MachineSnapshot,
  catalog: MachineCatalog = PERMISSIONS_CATALOG,
  context: Partial<PermissionsViewContext> = {},
): WorkspacePermissionsView {
  return buildPermissionsView(snapshot, catalog, {
    thisComputer: thisComputer(DEVICE_ID),
    computerGrants: null,
    folderSyncs: [],
    requests: [],
    workspaceId: WORKSPACE_ID,
    workspaceNameOf: () => null,
    hasBrowserSignIn: true,
    hasComputer: true,
    ...context,
  });
}

function toggleStates(panel: PermissionScopePanel): Record<string, boolean> {
  return Object.fromEntries(
    panel.groups.flatMap((group) => group.toggles.map((toggle) => [toggle.permission, toggle.is_granted])),
  );
}

function selfToggleStates(toggles: readonly SelfPermissionToggle[]): [string, boolean, boolean][] {
  return toggles.map((toggle) => [toggle.permission, toggle.is_granted, toggle.can_enable]);
}

function desktopEgressSettings(view: WorkspacePermissionsView): [string, DesktopEgressSetting][] {
  return view.connections.map((connection) => [connection.service_name, connection.desktop_egress]);
}

const UNSUPPORTED_SETTING: DesktopEgressSetting = { is_supported: false, mode: "OFF", route: ["self"] };
const OFF_SETTING: DesktopEgressSetting = { is_supported: true, mode: "OFF", route: ["self"] };
const ON_SETTING: DesktopEgressSetting = { is_supported: true, mode: "ON", route: [DEVICE_ID] };

describe("the Local files grants as rows", () => {
  it("includes a path that was turned off while the policy still defines it", () => {
    const writePermission = `minds-file-server-write-${DEVICE_ID}:/Users/me/notes`;
    const snapshot = ownSnapshot(
      [BASELINE_PERMISSION, SHARED_PATH_PERMISSION],
      [SHARED_PATH_PERMISSION, writePermission],
    );

    const toggles = buildFileSharingToggles(snapshot, DEVICE_ID);

    expect(selfToggleStates(toggles)).toEqual([
      [SHARED_PATH_PERMISSION, true, true],
      [writePermission, false, true],
    ]);
    expect(toggles[0].label).toBe("/Users/me/notes");
    expect(toggles[0].detail).toBe("read");
    expect(toggles[1].detail).toBe("read and write");
  });

  it("lists only this computer's paths", () => {
    const otherDesktopsPermission = `minds-file-server-read-${OTHER_DEVICE_ID}:/Users/other/notes`;
    const names = [SHARED_PATH_PERMISSION, otherDesktopsPermission];
    const snapshot = ownSnapshot(names, names);

    const toggles = buildFileSharingToggles(snapshot, DEVICE_ID);

    expect(toggles.map((toggle) => toggle.permission)).toEqual([SHARED_PATH_PERMISSION]);
    expect(buildFileSharingToggles(snapshot, "")).toEqual([]);
  });

  it("lists a granted path from before grants named a desktop as one that can only be turned off", () => {
    const revokedLegacyPermission = "minds-file-server-write-/Users/me/notes";
    const snapshot = ownSnapshot(
      [BASELINE_PERMISSION, LEGACY_SHARED_PATH_PERMISSION],
      [LEGACY_SHARED_PATH_PERMISSION, revokedLegacyPermission],
    );

    const toggles = buildFileSharingToggles(snapshot, DEVICE_ID);

    expect(
      toggles.map((toggle) => [toggle.permission, toggle.label, toggle.detail, toggle.is_granted, toggle.can_enable]),
    ).toEqual([[LEGACY_SHARED_PATH_PERMISSION, "/Users/me/notes", "read", true, false]]);
  });

  it("reports a grant the policy no longer defines as one that cannot be turned back on", () => {
    const snapshot = ownSnapshot([BASELINE_PERMISSION, SHARED_PATH_PERMISSION]);

    expect(selfToggleStates(buildFileSharingToggles(snapshot, DEVICE_ID))).toEqual([
      [SHARED_PATH_PERMISSION, true, false],
    ]);
  });
});

describe("the Other workspaces grants as rows", () => {
  const targetedVerb = WORKSPACE_VERBS.find((verb) => verb.isTargeted);
  const untargetedVerb = WORKSPACE_VERBS.find((verb) => !verb.isTargeted);
  if (targetedVerb === undefined || untargetedVerb === undefined)
    throw new Error("expected the verbs to hold both a targeted and an untargeted one");
  const target = "agent-" + "a".repeat(32);
  const otherTarget = "agent-" + "b".repeat(32);
  const unknownWorkspace = () => null;

  function byPermission(toggles: readonly SelfPermissionToggle[]): Map<string, SelfPermissionToggle> {
    return new Map(toggles.map((toggle) => [toggle.permission, toggle]));
  }

  it("labels each row by its verb and names what it is granted for", () => {
    const targetedName = `${targetedVerb.permission}-${target}`;
    const snapshot = ownSnapshot([untargetedVerb.permission, targetedName]);

    const toggles = byPermission(buildWorkspaceToggles(snapshot, unknownWorkspace));

    expect(toggles.get(untargetedVerb.permission)?.detail).toBe("All workspaces");
    expect(toggles.get(untargetedVerb.permission)?.label).toBe(untargetedVerb.displayName);
    // The app knows no workspace, so the target falls back to its id.
    expect(toggles.get(targetedName)?.detail).toBe(target);
    expect(toggles.get(targetedName)?.description).toBe(targetedVerb.description);
  });

  it("names a target by its workspace's name when the app knows it", () => {
    const targetedName = `${targetedVerb.permission}-${target}`;
    const snapshot = ownSnapshot([targetedName]);

    const toggles = buildWorkspaceToggles(snapshot, (workspaceId) => (workspaceId === target ? "Alpha" : null));

    expect(toggles.map((toggle) => [toggle.permission, toggle.detail])).toEqual([[targetedName, "Alpha"]]);
  });

  it("includes a verb that was turned off while the policy still defines it", () => {
    const grantedName = `${targetedVerb.permission}-${target}`;
    const revokedName = `${targetedVerb.permission}-${otherTarget}`;
    const snapshot = ownSnapshot([grantedName], [grantedName, revokedName]);

    const toggles = byPermission(buildWorkspaceToggles(snapshot, unknownWorkspace));

    expect([toggles.get(grantedName)?.is_granted, toggles.get(grantedName)?.can_enable]).toEqual([true, true]);
    expect([toggles.get(revokedName)?.is_granted, toggles.get(revokedName)?.can_enable]).toEqual([false, true]);
    expect(toggles.get(revokedName)?.detail).toBe(otherTarget);
  });

  it("reports a grant the policy no longer defines as one that cannot be turned back on", () => {
    const snapshot = ownSnapshot([BASELINE_PERMISSION, SHARED_PATH_PERMISSION, untargetedVerb.permission]);

    expect(selfToggleStates(buildWorkspaceToggles(snapshot, unknownWorkspace))).toEqual([
      [untargetedVerb.permission, true, false],
    ]);
  });
});

describe("the This computer grants as rows", () => {
  function labelled(toggles: readonly SelfPermissionToggle[]): [string, string, string][] {
    return toggles.map((toggle) => [toggle.permission, toggle.label, toggle.detail]);
  }

  it("lists every desktop's grant, this computer's first", () => {
    const names = [OTHER_DESKTOP_REMOTE_EXECUTION, THIS_DESKTOP_REMOTE_EXECUTION];
    const snapshot = ownSnapshot([BASELINE_PERMISSION, ...names], names);

    const toggles = buildRemoteExecutionToggles(snapshot, DEVICE_ID);

    expect(labelled(toggles)).toEqual([
      [THIS_DESKTOP_REMOTE_EXECUTION, "This computer", ""],
      [OTHER_DESKTOP_REMOTE_EXECUTION, OTHER_DEVICE_ID, "another device"],
    ]);
    expect(toggles.every((toggle) => toggle.is_granted && !toggle.can_enable)).toBe(true);
  });

  it("lists a desktop's program grants after its any-command row", () => {
    const thisRsync = `remote-execution-${DEVICE_ID}:rsync`;
    const thisScript = `remote-execution-${DEVICE_ID}:~/.studio/custom-scripts/deploy.sh`;
    const otherGh = `remote-execution-${OTHER_DEVICE_ID}:gh`;
    const names = [thisRsync, THIS_DESKTOP_REMOTE_EXECUTION, otherGh, thisScript];
    const snapshot = ownSnapshot([BASELINE_PERMISSION, ...names], names);

    const toggles = buildRemoteExecutionToggles(snapshot, DEVICE_ID);

    expect(labelled(toggles)).toEqual([
      [THIS_DESKTOP_REMOTE_EXECUTION, "This computer", ""],
      [thisRsync, "rsync", "This computer"],
      [thisScript, "~/.studio/custom-scripts/deploy.sh", "This computer"],
      [otherGh, "gh", `${OTHER_DEVICE_ID}, another device`],
    ]);
    expect(toggles.every((toggle) => toggle.is_granted && !toggle.can_enable)).toBe(true);
    expect(toggles[1].description).toContain("one program");
  });

  it("drops a grant that was turned off even while the policy still defines it", () => {
    const snapshot = ownSnapshot([BASELINE_PERMISSION], [THIS_DESKTOP_REMOTE_EXECUTION]);

    expect(buildRemoteExecutionToggles(snapshot, DEVICE_ID)).toEqual([]);
  });

  it("reaches the tab with whether agents may run commands here at all", () => {
    const snapshot = ownSnapshot(
      [BASELINE_PERMISSION, OTHER_DESKTOP_REMOTE_EXECUTION],
      [OTHER_DESKTOP_REMOTE_EXECUTION],
    );

    const view = viewOf(snapshot);

    expect(view.remote_execution_toggles.map((toggle) => toggle.permission)).toEqual([OTHER_DESKTOP_REMOTE_EXECUTION]);
    expect(view.is_remote_execution_enabled).toBe(false);
    expect(
      viewOf(snapshot, PERMISSIONS_CATALOG, {
        thisComputer: thisComputer(DEVICE_ID, { isCommandExecutionAllowed: true }),
      }).is_remote_execution_enabled,
    ).toBe(true);
  });
});

describe("which services are connected and which are offered", () => {
  it("marks what each connected account was granted", () => {
    const snapshot = machineSnapshot({
      accounts: storedAccounts({ slack: [ACCOUNT] }),
      grants: [{ scope: "slack-api", account: ACCOUNT, permissions: ["slack-chat-read"] }],
    });

    const view = viewOf(snapshot);

    // Slack is connected, so it is a connection; GitHub and AWS have no
    // account and no grants, so they are offered under Add connection.
    expect(view.connections.map((connection) => connection.service_name)).toEqual(["slack"]);
    expect(view.available_connections.map((service) => service.service_name)).toEqual(["aws", "github"]);
    const connection = view.connections[0];
    expect(connection.display_name).toBe("Slack");
    expect(connection.account).toBe(ACCOUNT);
    expect(connection.is_connected).toBe(true);
    expect(connection.granted_count).toBe(1);
    expect(connection.is_experimental).toBe(false);
    expect(connection.scopes[0].scope).toBe("slack-api");
    // `any` covers the whole scope; it is always offered.
    expect(toggleStates(connection.scopes[0])).toEqual({
      any: false,
      "slack-read-all": false,
      "slack-write-all": false,
      "slack-chat-read": true,
      "slack-chat-write": false,
    });
    expect(view.permissions_unavailable).toBe(false);
    expect(view.waiting_requests).toEqual([]);
  });

  it.each([
    ["alone", ["any"]],
    ["beside permissions of its own", ["any", "slack-chat-read"]],
  ])("turns every switch of a scope on while the wildcard is held %s", (_how, permissions) => {
    const snapshot = machineSnapshot({
      accounts: storedAccounts({ slack: [ACCOUNT] }),
      grants: [{ scope: "slack-api", account: ACCOUNT, permissions }],
      limited_grants: [{ scope: "slack-api", account: ACCOUNT, permissions: ["slack-chat-write"], remaining_uses: 2 }],
    });

    const toggles = viewOf(snapshot).connections[0].scopes[0].groups.flatMap((group) => group.toggles);

    expect(toggles.map((toggle) => [toggle.permission, toggle.is_granted, toggle.is_covered_by_wildcard])).toEqual([
      ["any", true, false],
      ["slack-read-all", true, true],
      ["slack-write-all", true, true],
      ["slack-chat-read", true, true],
      ["slack-chat-write", true, true],
    ]);
    // A switch that is on needs no badge for the requests it is allowed for besides.
    expect(toggles.map((toggle) => toggle.limited_uses_left)).toEqual(toggles.map(() => 0));
  });

  it("says the wildcard covers nothing while it is not held", () => {
    const snapshot = machineSnapshot({
      accounts: storedAccounts({ slack: [ACCOUNT] }),
      grants: [{ scope: "slack-api", account: ACCOUNT, permissions: ["slack-chat-read"] }],
    });

    const toggles = viewOf(snapshot).connections[0].scopes[0].groups.flatMap((group) => group.toggles);

    expect(toggles.filter((toggle) => toggle.is_covered_by_wildcard)).toEqual([]);
  });

  it("says how many more requests a permission that is off is allowed for, by the grants for a number of requests", () => {
    const snapshot = machineSnapshot({
      accounts: storedAccounts({ slack: [ACCOUNT, "bob@example.com"] }),
      grants: [{ scope: "slack-api", account: ACCOUNT, permissions: ["slack-chat-read"] }],
      limited_grants: [
        { scope: "slack-api", account: ACCOUNT, permissions: ["slack-chat-write", "slack-chat-read"], remaining_uses: 1 },
        { scope: "slack-api", account: ACCOUNT, permissions: ["slack-chat-write"], remaining_uses: 2 },
        { scope: "slack-api", account: "bob@example.com", permissions: ["any"], remaining_uses: 5 },
      ],
    });

    const usesLeftOf = (account: string): Record<string, number> => {
      const connection = viewOf(snapshot).connections.find((entry) => entry.account === account);
      return Object.fromEntries(
        (connection?.scopes[0].groups ?? []).flatMap((group) =>
          group.toggles.map((toggle) => [toggle.permission, toggle.limited_uses_left]),
        ),
      );
    };

    // Two grants name the write permission, and the read one is on already, which needs none.
    expect(usesLeftOf(ACCOUNT)).toEqual({
      any: 0,
      "slack-read-all": 0,
      "slack-write-all": 0,
      "slack-chat-read": 0,
      "slack-chat-write": 3,
    });
    expect(usesLeftOf("bob@example.com")).toMatchObject({ any: 5, "slack-chat-write": 0 });
  });

  it("allows no permission for a number of requests on a machine whose snapshot names no such grants", () => {
    const view = viewOf(machineSnapshot({ accounts: storedAccounts({ slack: [ACCOUNT] }) }));

    const toggles = view.connections[0].scopes[0].groups.flatMap((group) => group.toggles);
    expect(toggles.map((toggle) => toggle.limited_uses_left)).toEqual(toggles.map(() => 0));
  });

  it("carries the grouped, human-readable wording of every permission", () => {
    const view = viewOf(machineSnapshot({ accounts: storedAccounts({ slack: [ACCOUNT] }) }));

    const panel = view.connections[0].scopes[0];
    expect(panel.heading).toBe("Slack");
    const toggles = panel.groups.flatMap((group) => group.toggles);
    expect(Object.fromEntries(toggles.map((toggle) => [toggle.permission, toggle.label]))).toEqual({
      any: "Everything (unrestricted)",
      "slack-read-all": "Read everything",
      "slack-write-all": "Change everything",
      "slack-chat-read": "Read chat",
      "slack-chat-write": "Manage chat",
    });
    expect(panel.groups[0].heading).toBe("Full access");
    expect(toggles[0].permission).toBe("any");
    expect(toggles.find((toggle) => toggle.permission === "slack-chat-read")?.description).toBe("Get permalinks.");
    expect(toggles.find((toggle) => toggle.permission === "any")?.description).toBe("");
  });

  it("lists an account that holds a grant and is no longer connected, so the grant can be revoked", () => {
    const snapshot = machineSnapshot({
      grants: [{ scope: "slack-api", account: ACCOUNT, permissions: ["slack-read-all"] }],
    });

    const view = viewOf(snapshot);

    expect(view.connections.map((connection) => connection.service_name)).toEqual(["slack"]);
    expect(view.connections[0].is_connected).toBe(false);
    // A service that is granted and not connected is not also offered.
    expect(view.available_connections.map((service) => service.service_name)).toEqual(["aws", "github"]);
  });

  it("leads a service with its connected accounts, then the ones that only hold a grant, the default last", () => {
    const snapshot = machineSnapshot({
      accounts: storedAccounts({ slack: ["zoe@x"] }),
      grants: [
        { scope: "slack-api", account: "", permissions: ["slack-chat-read"] },
        { scope: "slack-api", account: "alice@x", permissions: ["slack-chat-read"] },
      ],
    });

    const view = viewOf(snapshot);

    expect(view.connections.map((connection) => connection.account)).toEqual(["zoe@x", "alice@x", ""]);
    expect(view.connections.map((connection) => connection.account_label)).toEqual([
      "zoe@x",
      "alice@x",
      "Default account",
    ]);
    expect(view.connections.map((connection) => connection.is_connected)).toEqual([true, false, false]);
    expect(view.connections.every((connection) => connection.show_account_label)).toBe(true);
  });

  it("orders a service's connected accounts by name whatever their case, the default last", () => {
    const snapshot = machineSnapshot({
      // The order a machine lists them in: by code point.
      accounts: storedAccounts({ slack: ["", "Bob@x", "alice@x"] }),
      grants: [
        { scope: "slack-api", account: "Zed@x", permissions: ["slack-chat-read"] },
        { scope: "slack-api", account: "carol@x", permissions: ["slack-chat-read"] },
      ],
    });

    const view = viewOf(snapshot);

    expect(view.connections.map((connection) => connection.account)).toEqual([
      "alice@x",
      "Bob@x",
      "",
      "carol@x",
      "Zed@x",
    ]);
    expect(view.connections.map((connection) => connection.is_connected)).toEqual([true, true, true, false, false]);
  });

  it("shows no account label for a service with one account", () => {
    const view = viewOf(machineSnapshot({ accounts: storedAccounts({ slack: [ACCOUNT] }) }));

    expect(view.connections.map((connection) => connection.show_account_label)).toEqual([false]);
  });

  it("reports whether the machine's credential store is one other workspaces read", () => {
    expect(viewOf(machineSnapshot({ is_store_shared: true })).is_credential_store_shared).toBe(true);
    expect(viewOf(machineSnapshot({ is_store_shared: false })).is_credential_store_shared).toBe(false);
  });

  it("carries how each service is connected", () => {
    const view = viewOf(machineSnapshot({ accounts: storedAccounts({ slack: [ACCOUNT] }) }));

    const signInByService = new Map(view.available_connections.map((entry) => [entry.service_name, entry.sign_in]));
    expect(signInByService.get("github")?.is_browser_supported).toBe(true);
    expect(signInByService.get("github")?.credential_parameters).toEqual([]);
    const awsSignIn = signInByService.get("aws");
    expect(awsSignIn?.is_browser_supported).toBe(false);
    expect(awsSignIn?.credential_parameters).toEqual([
      { name: "access-key-id", label: "Access key id" },
      { name: "secret-access-key", label: "Secret access key" },
    ]);
    // AWS has no account yet, so the next one is the unnamed default.
    expect(awsSignIn?.is_account_name_required).toBe(false);
    // A connected service carries the same answer, for the account after this one.
    expect(view.connections[0].sign_in.is_browser_supported).toBe(true);
  });

  it("asks a further account of a service that is typed in for a name", () => {
    const view = viewOf(machineSnapshot({ accounts: storedAccounts({ aws: ["work"] }) }));

    const aws = view.connections.find((connection) => connection.service_name === "aws");
    expect(aws?.sign_in.is_browser_supported).toBe(false);
    expect(aws?.sign_in.is_account_name_required).toBe(true);
  });

  it("offers no form for a service with no browser sign-in and nothing to type", () => {
    const unusableAws = awsCatalogService({
      sign_in: { is_browser_supported: false, is_system_browser_supported: false, credential_fields: [] },
    });

    const view = viewOf(machineSnapshot(), machineCatalog([SLACK, GITHUB, unusableAws]));

    const aws = view.available_connections.find((entry) => entry.service_name === "aws");
    expect(aws?.sign_in.is_browser_supported).toBe(false);
    expect(aws?.sign_in.credential_parameters).toEqual([]);
  });

  it("gives the handshake no toggle and no count, and a note on the scope instead", () => {
    const snapshot = machineSnapshot({
      accounts: storedAccounts({ "notion-mcp": [ACCOUNT] }),
      grants: [
        { scope: "notion-mcp-api", account: ACCOUNT, permissions: ["notion-mcp-search", "notion-mcp-session"] },
      ],
    });

    const view = viewOf(snapshot, IMPLICIT_PERMISSIONS_CATALOG);

    const connection = view.connections[0];
    expect(connection.granted_count).toBe(1);
    const panel = connection.scopes[0];
    expect(toggleStates(panel)).toEqual({ any: false, "notion-mcp-read-all": false, "notion-mcp-search": true });
    expect(panel.implicit_note).toBe("Granted along with anything below: Open and maintain an MCP session.");
  });

  it("marks the services a plugin adds as experimental, connected or offered", () => {
    const pluginService = (name: string, displayName: string) =>
      catalogService({
        name,
        display_name: displayName,
        kind: "PLUGIN",
        scopes: [catalogScope({ scope: name, display_name: displayName, permissions: [] })],
      });
    const catalog = machineCatalog([
      SLACK,
      pluginService("garmin", "Garmin Connect"),
      pluginService("spotify", "Spotify"),
      pluginService("strava", "Strava"),
    ]);
    const snapshot = machineSnapshot({
      accounts: storedAccounts({ strava: [ACCOUNT] }),
      grants: [{ scope: "strava", account: ACCOUNT, permissions: ["any"] }],
    });

    const view = viewOf(snapshot, catalog);

    const experimental = view.available_connections.filter((entry) => entry.is_experimental);
    expect(experimental.map((entry) => entry.service_name)).toEqual(["garmin", "spotify"]);
    expect(view.available_connections.find((entry) => entry.service_name === "slack")?.is_experimental).toBe(false);
    expect(view.connections.map((connection) => [connection.service_name, connection.is_experimental])).toEqual([
      ["strava", true],
    ]);
  });
});

describe("where each connected service's requests leave from", () => {
  it.each([
    ["", true],
    [DEVICE_ID, false],
  ])(
    "offers no route and no desktops for the device id %j on a machine of its own: %j",
    (deviceId, isMachineOfItsOwn) => {
      const snapshot = machineSnapshot({
        is_store_shared: !isMachineOfItsOwn,
        accounts: storedAccounts({ slack: [ACCOUNT] }),
        routes: [{ service: "slack", route: [OTHER_DEVICE_ID] }],
      });

      const view = viewOf(snapshot, PERMISSIONS_CATALOG, { thisComputer: thisComputer(deviceId) });

      expect(desktopEgressSettings(view)).toEqual([["slack", UNSUPPORTED_SETTING]]);
      expect(view.desktops).toEqual([]);
    },
  );

  it("offers no route and no desktops for a workspace whose credentials live in this computer's store", () => {
    const view = viewOf(machineSnapshot({ accounts: storedAccounts({ slack: [ACCOUNT] }) }));

    expect(view.permissions_unavailable).toBe(false);
    expect(view.desktops).toEqual([]);
    expect(desktopEgressSettings(view)).toEqual([["slack", UNSUPPORTED_SETTING]]);
  });

  it("carries each service's setting on every one of its accounts", () => {
    const accounts = storedAccounts({ slack: [ACCOUNT, "bob@example.com"], github: [ACCOUNT] });
    const settingsFor = (routes: MachineSnapshot["routes"]) =>
      desktopEgressSettings(
        viewOf(machineSnapshot({ is_store_shared: false, accounts, routes }), DESKTOP_EGRESS_CATALOG),
      );

    expect(settingsFor([])).toEqual([
      ["github", OFF_SETTING],
      ["slack", OFF_SETTING],
      ["slack", OFF_SETTING],
    ]);

    const slackSetting: DesktopEgressSetting = { is_supported: true, mode: "CUSTOM", route: [OTHER_DEVICE_ID, "self"] };
    expect(
      settingsFor([
        { service: "github", route: [DEVICE_ID] },
        { service: "slack", route: [OTHER_DEVICE_ID, "self"] },
      ]),
    ).toEqual([
      ["github", ON_SETTING],
      ["slack", slackSetting],
      ["slack", slackSetting],
    ]);
  });

  it.each([
    ["a route through this computer alone is on", "slack", ON_SETTING],
    ["another service's route is not Slack's", "github", OFF_SETTING],
  ])("reads Slack's setting off the machine's routes: %s", (_case, routedService, expectedSetting) => {
    const snapshot = machineSnapshot({
      is_store_shared: false,
      accounts: storedAccounts({ slack: [ACCOUNT] }),
      routes: [{ service: routedService, route: [DEVICE_ID] }],
    });

    expect(desktopEgressSettings(viewOf(snapshot))).toEqual([["slack", expectedSetting]]);
  });

  it("lists this computer, then the desktops the machine's routes name", () => {
    const thisComputer = { device_id: DEVICE_ID, is_this_computer: true };
    const ownMachine = { is_store_shared: false, accounts: storedAccounts({ slack: [ACCOUNT] }) };

    expect(viewOf(machineSnapshot(ownMachine)).desktops).toEqual([thisComputer]);

    const routed = machineSnapshot({
      ...ownMachine,
      routes: [{ service: "slack", route: [OTHER_DEVICE_ID, DEVICE_ID, "self"] }],
    });
    expect(viewOf(routed).desktops).toEqual([thisComputer, { device_id: OTHER_DEVICE_ID, is_this_computer: false }]);
  });

  it("lists the other desktops by their services' names, not in the order the routes are listed", () => {
    // Slack's route is listed first, so listing the desktops in that order would put them the other way round.
    const snapshot = machineSnapshot({
      is_store_shared: false,
      accounts: storedAccounts({ slack: [ACCOUNT] }),
      routes: [
        { service: "slack", route: [DEVICE_ID, OTHER_DEVICE_ID, "self"] },
        { service: "github", route: [THIRD_DEVICE_ID, OTHER_DEVICE_ID] },
      ],
    });

    expect(viewOf(snapshot).desktops).toEqual([
      { device_id: DEVICE_ID, is_this_computer: true },
      { device_id: THIRD_DEVICE_ID, is_this_computer: false },
      { device_id: OTHER_DEVICE_ID, is_this_computer: false },
    ]);
  });
});

describe("a machine that leaves each computer its own grants", () => {
  const untargetedVerb = WORKSPACE_VERBS.find((verb) => !verb.isTargeted);
  if (untargetedVerb === undefined) throw new Error("expected an untargeted verb");
  const computerGrants = ownPermissions(
    [SHARED_PATH_PERMISSION, THIS_DESKTOP_REMOTE_EXECUTION, untargetedVerb.permission],
    [SHARED_PATH_PERMISSION, untargetedVerb.permission],
  );

  it("draws Local files, Other workspaces and This computer from this computer's list", () => {
    // The machine's own policy holds none of them any more.
    const view = viewOf(machineSnapshot(), PERMISSIONS_CATALOG, { computerGrants });

    expect(view.shared_paths.map((row) => [row.path, row.access])).toEqual([["/Users/me/notes", "READ"]]);
    expect(view.workspace_toggles.map((toggle) => toggle.permission)).toEqual([untargetedVerb.permission]);
    expect(view.remote_execution_toggles.map((toggle) => toggle.permission)).toEqual([THIS_DESKTOP_REMOTE_EXECUTION]);
  });

  it("draws them from this computer's list alone, whatever the snapshot still names", () => {
    const stale = ownSnapshot([OTHER_DESKTOP_REMOTE_EXECUTION, `minds-file-server-write-${DEVICE_ID}:/Users/me/old`]);

    const view = viewOf(stale, PERMISSIONS_CATALOG, { computerGrants: [] });

    expect(view.shared_paths).toEqual([]);
    expect(view.remote_execution_toggles).toEqual([]);
  });

  it("draws them from the snapshot when this computer keeps no list", () => {
    const view = viewOf(ownSnapshot([SHARED_PATH_PERMISSION], [SHARED_PATH_PERMISSION]));

    expect(view.shared_paths.map((row) => row.path)).toEqual(["/Users/me/notes"]);
  });

  it("offers a route this computer alone, since another computer's agreement is its own to give", () => {
    const routed = machineSnapshot({
      is_store_shared: false,
      accounts: storedAccounts({ slack: [ACCOUNT] }),
      routes: [{ service: "slack", route: [OTHER_DEVICE_ID, DEVICE_ID, "self"] }],
    });

    const view = viewOf(routed, PERMISSIONS_CATALOG, { computerGrants: [] });

    expect(view.desktops).toEqual([{ device_id: DEVICE_ID, is_this_computer: true }]);
    // The route itself still names the other computer, which the editor reorders or removes.
    expect(desktopEgressSettings(view)).toEqual([
      ["slack", { is_supported: true, mode: "CUSTOM", route: [OTHER_DEVICE_ID, DEVICE_ID, "self"] }],
    ]);
  });
});

describe("the paths this computer shares", () => {
  function sharedRows(view: WorkspacePermissionsView): [string, string][] {
    return view.shared_paths.map((row) => [row.path, row.access]);
  }

  it("shows a path held at both access modes as one row with the wider", () => {
    const names = [
      `minds-file-server-read-${DEVICE_ID}:/Users/me/notes`,
      `minds-file-server-write-${DEVICE_ID}:/Users/me/notes`,
    ];

    const view = viewOf(ownSnapshot(names, names));

    expect(view.shared_paths).toHaveLength(1);
    expect(view.shared_paths[0].access).toBe("WRITE");
  });

  it("shows a path shared before grants named a desktop, with or without this computer's twin", () => {
    const migratedNames = [
      "minds-file-server-write-/Users/me/notes",
      `minds-file-server-write-${DEVICE_ID}:/Users/me/notes`,
    ];
    const names = [...migratedNames, "minds-file-server-read-/Users/me/drafts"];

    const view = viewOf(ownSnapshot(names, names));

    expect(sharedRows(view)).toEqual([
      ["/Users/me/drafts", "READ"],
      ["/Users/me/notes", "WRITE"],
    ]);
  });

  it("drops an access mode that was turned off, and a path with none left", () => {
    const readNotes = `minds-file-server-read-${DEVICE_ID}:/Users/me/notes`;
    const writeNotes = `minds-file-server-write-${DEVICE_ID}:/Users/me/notes`;
    const readDrafts = `minds-file-server-read-${DEVICE_ID}:/Users/me/drafts`;

    const view = viewOf(ownSnapshot([readNotes], [readNotes, writeNotes, readDrafts]));

    expect(sharedRows(view)).toEqual([["/Users/me/notes", "READ"]]);
  });

  it("writes the home directory as ~ in the label of a path under it", () => {
    const view = viewOf(ownSnapshot([SHARED_PATH_PERMISSION], [SHARED_PATH_PERMISSION]), PERMISSIONS_CATALOG, {
      thisComputer: thisComputer(DEVICE_ID, { homeDirectory: "/Users/me" }),
    });

    expect(view.shared_paths.map((row) => [row.path, row.path_label])).toEqual([["/Users/me/notes", "~/notes"]]);
  });

  it("collapses the home directory itself and what is under it, and nothing else", () => {
    expect(collapseHome("/Users/me", "/Users/me")).toBe("~");
    expect(collapseHome("/Users/me/notes/2024", "/Users/me")).toBe("~/notes/2024");
    expect(collapseHome("/Users/melissa/notes", "/Users/me")).toBe("/Users/melissa/notes");
    expect(collapseHome("/Users/me/notes", "")).toBe("/Users/me/notes");
  });

  it("joins each row with how this computer says its sync stands", () => {
    const outer = "/Users/me/work";
    const inner = "/Users/me/work/subfolder";
    const names = [outer, inner].map((path) => `minds-file-server-read-${DEVICE_ID}:${path}`);
    const sync: PathSync = {
      activity: "ACTIVE",
      state: "SYNCED",
      message: "",
      direction: "TO_WORKSPACE",
      conflict: "NEWER",
      workspace_path: `~/synced_folders/${DEVICE_ID}${outer}`,
    };
    const reason = "This folder cannot be synced while another is: one folder is inside the other.";

    const view = viewOf(ownSnapshot(names, names), PERMISSIONS_CATALOG, {
      folderSyncs: [
        { path: inner, sync: null, sync_unavailable_reason: reason },
        { path: outer, sync, overlap_warning: "", sync_unavailable_reason: "" },
      ],
    });

    const rowByPath = new Map(view.shared_paths.map((row) => [row.path, row]));
    expect(rowByPath.get(inner)?.sync_unavailable_reason).toContain("one folder is inside the other");
    expect(rowByPath.get(inner)?.sync).toBeNull();
    // The folder that is syncing is still offered.
    expect(rowByPath.get(outer)?.sync_unavailable_reason).toBe("");
    expect(rowByPath.get(outer)?.sync).toEqual(sync);
  });

  it("gives a row this computer reports no sync for no sync, no warning and no reason", () => {
    const view = viewOf(ownSnapshot([SHARED_PATH_PERMISSION], [SHARED_PATH_PERMISSION]));

    expect(view.shared_paths).toEqual([
      {
        path: "/Users/me/notes",
        path_label: "/Users/me/notes",
        access: "READ",
        sync: null,
        sync_overlap_warning: "",
        sync_unavailable_reason: "",
      },
    ]);
  });

  it("says whether this computer can sync a folder at all", () => {
    expect(viewOf(machineSnapshot()).is_sync_supported).toBe(false);
    expect(
      viewOf(machineSnapshot(), PERMISSIONS_CATALOG, {
        thisComputer: thisComputer(DEVICE_ID, { isFolderSyncSupported: true }),
      }).is_sync_supported,
    ).toBe(true);
  });

  it("says a computer with no device id cannot share its files", () => {
    expect(viewOf(machineSnapshot()).can_share_files).toBe(true);
    expect(
      viewOf(machineSnapshot(), PERMISSIONS_CATALOG, { thisComputer: thisComputer("") }).can_share_files,
    ).toBe(false);
  });
});

describe("the requests waiting on the user", () => {
  it("lists the workspace's requests oldest first, whichever of its agents filed them", () => {
    const older = permissionRequest({
      request_id: "req-older",
      workspace_id: WORKSPACE_ID,
      agent_id: SIBLING_AGENT_ID,
      kind: "predefined",
      payload: { scope: "slack-api", permissions: ["slack-chat-read"] },
      rationale: "post the standup summary",
    });
    const newer = permissionRequest({
      request_id: "req-newer",
      workspace_id: WORKSPACE_ID,
      agent_id: SIBLING_AGENT_ID,
      kind: "file-sharing",
      payload: { path: "/Users/me/notes", access: "READ" },
      rationale: "read the design notes",
    });

    // The requests arrive most recent first.
    const view = viewOf(machineSnapshot(), PERMISSIONS_CATALOG, { requests: [newer, older] });

    expect(view.waiting_requests.map((row) => [row.id, row.title, row.service_name])).toEqual([
      ["req-older", "Slack", "slack"],
      ["req-newer", "Local files", ""],
    ]);
    expect(view.waiting_requests[0].reason).toBe("post the standup summary");
  });

  it.each([
    ["predefined", { scope: "not-in-the-catalog", permissions: [] }, "not-in-the-catalog"],
    ["workspace", { permissions: ["minds-workspaces-read"] }, "Other workspaces"],
    ["accounts", {}, "Device accounts"],
    ["remote-execution", { device_id: DEVICE_ID }, "This computer"],
    ["custom-service", { domain: "api.example.com", scheme: "https" }, "api.example.com"],
  ])("titles a %s request by the name its dialog uses, with no service's mark", (kind, payload, expectedTitle) => {
    const request = permissionRequest({ workspace_id: WORKSPACE_ID, kind, payload, rationale: "why" });

    const waiting = buildWaitingRequests([request], WORKSPACE_ID, PERMISSIONS_CATALOG, true);

    expect(waiting.map((row) => [row.title, row.service_name, row.reason])).toEqual([[expectedTitle, "", "why"]]);
  });

  it("titles a request to run commands by no computer of its own on a client that is none", () => {
    const request = permissionRequest({
      workspace_id: WORKSPACE_ID,
      kind: "remote-execution",
      payload: { device_id: DEVICE_ID },
    });
    const titlesOn = (context: Partial<PermissionsViewContext>): string[] =>
      viewOf(machineSnapshot(), PERMISSIONS_CATALOG, { requests: [request], ...context }).waiting_requests.map(
        (row) => row.title,
      );

    expect(titlesOn({ hasComputer: false, thisComputer: thisComputer("") })).toEqual(["One of your computers"]);
    // A computer is one before its device id is known.
    expect(titlesOn({ hasComputer: true, thisComputer: thisComputer("") })).toEqual(["This computer"]);
  });

  it("leaves out the requests of other workspaces", () => {
    const otherRequest = permissionRequest({
      workspace_id: "agent-" + "e".repeat(8),
      kind: "file-sharing",
      payload: { path: "/Users/me/elsewhere", access: "READ" },
      rationale: "not this machine",
    });

    expect(viewOf(machineSnapshot(), PERMISSIONS_CATALOG, { requests: [otherRequest] }).waiting_requests).toEqual([]);
  });
});
