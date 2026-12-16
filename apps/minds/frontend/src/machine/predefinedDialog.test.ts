import { describe, expect, it } from "vitest";
import {
  catalogScope,
  catalogService,
  machineCatalog,
  machineSnapshot,
  permissionRequest,
} from "../platform/machine/fixtures.testing";
import type {
  CatalogService,
  CatalogSignIn,
  CredentialsCheckAnswer,
  MachineCatalog,
  MachineSnapshot,
  PermissionRequest,
  SnapshotAccount,
} from "../platform/machine/operations";
import { DEFAULT_ACCOUNT } from "./accounts";
import { WILDCARD_PERMISSION_NAME } from "./catalogReading";
import {
  NEW_ACCOUNT_FORM_VALUE,
  buildAccountChoices,
  buildPredefinedDialog,
  isPredefinedDialogUnanswerable,
} from "./predefinedDialog";
import { NO_COMPUTER } from "./thisComputer";
import type { ThisComputer } from "./thisComputer";
import { thisComputer } from "./thisComputer.testing";
import type { PredefinedPermissionDetail } from "./views";

const THIS_DEVICE_ID = "desktop-this-5820";
const OTHER_DEVICE_ID = "desktop-other-7341";
const THIS_DESKTOP = { device_id: THIS_DEVICE_ID, is_this_computer: true };

const AWS_CREDENTIAL_FIELDS = ["access-key-id", "secret-access-key"];

function slackService(signIn: Partial<CatalogSignIn> = {}): CatalogService {
  return catalogService({
    name: "slack",
    display_name: "Slack",
    scopes: [
      catalogScope({
        scope: "slack-api",
        display_name: "Slack",
        description: "Any interaction with the Slack API.",
        permissions: [
          { name: "slack-read-all", description: "All read operations across the Slack API.", is_implicit: false },
          { name: "slack-write-all", description: null, is_implicit: false },
          { name: "slack-chat-read", description: null, is_implicit: false },
        ],
      }),
    ],
    sign_in: { is_browser_supported: true, is_system_browser_supported: false, credential_fields: [], ...signIn },
  });
}

/** A hosted MCP service: the session handshake every grant carries, beside two permissions the user picks. */
function notionMcpService(): CatalogService {
  return catalogService({
    name: "notion-mcp",
    display_name: "Notion (MCP)",
    scopes: [
      catalogScope({
        scope: "notion-mcp-api",
        display_name: "Notion (MCP)",
        permissions: [
          { name: "notion-mcp-session", description: "Open and maintain an MCP session.", is_implicit: true },
          { name: "notion-mcp-read-all", description: "Read everything.", is_implicit: false },
          { name: "notion-mcp-search", description: "Search the workspace.", is_implicit: false },
        ],
      }),
    ],
  });
}

function slackAccount(account: string): SnapshotAccount {
  return { service: "slack", account, credential_type: "oauth" };
}

function slackRequest(payload: { permissions?: string[]; account?: string; proxy?: boolean } = {}): PermissionRequest {
  return permissionRequest({ payload: { scope: "slack-api", ...payload }, rationale: "need to read a channel" });
}

function checkedAs(statusByAccount: Record<string, string>): CredentialsCheckAnswer {
  return { accounts: Object.entries(statusByAccount).map(([account, status]) => ({ account, status })) };
}

interface DialogInputs {
  request?: PermissionRequest;
  snapshot?: MachineSnapshot;
  catalog?: MachineCatalog;
  computer?: ThisComputer;
  checked?: CredentialsCheckAnswer | null;
  /** Whether the client has a browser to sign in with; true unless given. */
  hasBrowserSignIn?: boolean;
}

function predefinedDetail(inputs: DialogInputs = {}): PredefinedPermissionDetail {
  const detail = buildPredefinedDialog(
    inputs.request ?? slackRequest(),
    inputs.snapshot ?? machineSnapshot(),
    inputs.catalog ?? machineCatalog([slackService()]),
    inputs.computer ?? NO_COMPUTER,
    inputs.checked ?? null,
    inputs.hasBrowserSignIn ?? true,
  );
  if (detail.kind !== "predefined") throw new Error(`expected a predefined detail, got ${detail.kind}`);
  return detail;
}

/** Every permission the dialog offers, in the order its groups draw them. */
function offeredPermissions(detail: PredefinedPermissionDetail): string[] {
  return detail.permission_groups.flatMap((group) => group.rows.map((row) => row.permission));
}

describe("the account choices of a predefined request", () => {
  it("keeps a single sign-in choice when nothing is connected", () => {
    const { choices, selected } = buildAccountChoices([], null, true, null);

    expect(choices.map((choice) => [choice.value, choice.label])).toEqual([[NEW_ACCOUNT_FORM_VALUE, "Sign in"]]);
    expect(choices[0].hint).toBe("");
    expect(selected).toBe(NEW_ACCOUNT_FORM_VALUE);
  });

  it("promises a credential form, not a sign-in, for a service with no browser sign-in", () => {
    const { choices } = buildAccountChoices([], "alice@x", false, null);

    expect(choices.map((choice) => [choice.value, choice.label, choice.hint])).toEqual([
      ["alice@x", "alice@x", "needs credentials"],
      [NEW_ACCOUNT_FORM_VALUE, "Add account", ""],
    ]);
  });

  it.each([
    { isBrowserSupported: true, expectedHint: "needs sign-in" },
    { isBrowserSupported: false, expectedHint: "needs credentials" },
  ])(
    "hints that a stored account whose credentials went bad $expectedHint",
    ({ isBrowserSupported, expectedHint }) => {
      const checked = checkedAs({ [DEFAULT_ACCOUNT]: "INVALID", "alice@x": "VALID" });

      const { choices, selected } = buildAccountChoices([DEFAULT_ACCOUNT, "alice@x"], null, isBrowserSupported, checked);

      const hintByValue = new Map(choices.map((choice) => [choice.value, choice.hint]));
      expect(hintByValue.get(DEFAULT_ACCOUNT)).toBe(expectedHint);
      expect(hintByValue.get("alice@x")).toBe("");
      expect(selected).toBe("alice@x");
    },
  );

  it.each([true, false])(
    "asks to name a second account whether or not the service signs in through a browser (%s)",
    (isBrowserSupported) => {
      const withAccounts = buildAccountChoices(["alice@x"], null, isBrowserSupported, checkedAs({ "alice@x": "VALID" }));
      const withoutAccounts = buildAccountChoices([], null, isBrowserSupported, null);

      const lastWith = withAccounts.choices[withAccounts.choices.length - 1];
      const lastWithout = withoutAccounts.choices[withoutAccounts.choices.length - 1];
      expect(lastWith.value).toBe(NEW_ACCOUNT_FORM_VALUE);
      expect(lastWith.is_account_name_needed).toBe(true);
      expect(lastWithout.value).toBe(NEW_ACCOUNT_FORM_VALUE);
      expect(lastWithout.is_account_name_needed).toBe(false);
    },
  );

  it("marks only the machine's own accounts as stored, a stale one included", () => {
    const checked = checkedAs({ "alice@x": "VALID", "bob@x": "INVALID" });

    const { choices } = buildAccountChoices(["alice@x", "bob@x"], "carol@x", true, checked);

    expect(choices.map((choice) => [choice.value, choice.is_stored])).toEqual([
      ["alice@x", true],
      ["bob@x", true],
      ["carol@x", false],
      [NEW_ACCOUNT_FORM_VALUE, false],
    ]);
  });

  it("offers every stored account and a new one, with the account the agent asked for preselected", () => {
    const detail = predefinedDetail({
      request: slackRequest({ account: "bob@x" }),
      snapshot: machineSnapshot({ accounts: [slackAccount("alice@x"), slackAccount("bob@x")] }),
      checked: checkedAs({ "alice@x": "VALID", "bob@x": "VALID" }),
    });

    const accountValues = detail.account_choices.map((choice) => choice.value);
    expect(accountValues).toContain("alice@x");
    expect(accountValues).toContain("bob@x");
    expect(accountValues).toContain(NEW_ACCOUNT_FORM_VALUE);
    expect(detail.selected_account_value).toBe("bob@x");
  });

  it("offers and preselects an account the agent asked for that is not connected, as one that needs sign-in", () => {
    const detail = predefinedDetail({
      request: slackRequest({ account: "bob@x" }),
      snapshot: machineSnapshot({ accounts: [slackAccount("alice@x")] }),
      checked: checkedAs({ "alice@x": "VALID" }),
    });

    const accountValues = detail.account_choices.map((choice) => choice.value);
    expect(accountValues).toContain("alice@x");
    expect(accountValues).toContain("bob@x");
    expect(detail.selected_account_value).toBe("bob@x");
    const bobChoice = detail.account_choices.find((choice) => choice.value === "bob@x");
    expect(bobChoice?.hint).toBe("needs sign-in");
    expect(bobChoice?.is_credential_setup_needed).toBe(true);
    expect(detail.is_browser_auth_supported).toBe(true);
  });

  it.each([
    { name: "the check could say nothing of", checked: checkedAs({ [DEFAULT_ACCOUNT]: "UNKNOWN" }) },
    { name: "the check has not answered for", checked: null },
  ])("does not promise a sign-in for an account $name", ({ checked }) => {
    const detail = predefinedDetail({
      snapshot: machineSnapshot({ accounts: [slackAccount(DEFAULT_ACCOUNT)] }),
      checked,
    });

    expect(detail.is_browser_auth_supported).toBe(true);
    const selected = detail.account_choices.find((choice) => choice.value === detail.selected_account_value);
    expect(selected?.is_credential_setup_needed).toBe(false);
  });
});

describe("the dialog of a predefined request", () => {
  it("carries the request, the scope and a sign-in choice for a service with no account yet", () => {
    const request = slackRequest({ permissions: ["slack-read-all"] });

    const detail = predefinedDetail({ request });

    expect(detail.request_id).toBe(request.request_id);
    expect(detail.scope).toBe("slack-api");
    expect(offeredPermissions(detail)).toContain("slack-read-all");
    expect(detail.checked_permissions).toContain("slack-read-all");
    expect(detail.rationale).toBe("need to read a channel");
    expect(detail.is_browser_auth_supported).toBe(true);
    expect(detail.selected_account_value).toBe(NEW_ACCOUNT_FORM_VALUE);
    expect(detail.new_account_value).not.toBe("");
    expect(detail.account_choices.map((choice) => choice.value)).toContain(detail.selected_account_value);
  });

  it("marks only a plugin's service experimental", () => {
    const strava = catalogService({
      name: "strava",
      display_name: "Strava",
      kind: "PLUGIN",
      scopes: [catalogScope({ scope: "strava", display_name: "Strava", permissions: [] })],
    });
    const catalog = machineCatalog([slackService(), strava]);

    const stravaDetail = predefinedDetail({ catalog, request: permissionRequest({ payload: { scope: "strava" } }) });

    expect(stravaDetail.is_experimental).toBe(true);
    expect(predefinedDetail({ catalog }).is_experimental).toBe(false);
  });

  it("groups the offered permissions, labelled, full access first and the wildcard last", () => {
    const detail = predefinedDetail({
      request: slackRequest({ permissions: ["slack-chat-read"] }),
      snapshot: machineSnapshot({ accounts: [slackAccount(DEFAULT_ACCOUNT)] }),
    });

    expect(detail.permission_groups.map((group) => [group.heading, group.is_extras])).toEqual([
      ["Full access", false],
      ["Chat", false],
      ["Extras", true],
    ]);
    const offered = offeredPermissions(detail);
    expect([...offered].sort()).toEqual(["any", "slack-chat-read", "slack-read-all", "slack-write-all"]);
    expect(new Set(offered).size).toBe(offered.length);
    const lastGroup = detail.permission_groups[detail.permission_groups.length - 1];
    expect(lastGroup.rows.map((row) => row.permission)).toEqual([WILDCARD_PERMISSION_NAME]);
    const rows = detail.permission_groups.flatMap((group) => group.rows);
    const rowByPermission = new Map(rows.map((row) => [row.permission, row]));
    expect(rowByPermission.get("slack-chat-read")?.label).toBe("Read chat");
    expect(rowByPermission.get(WILDCARD_PERMISSION_NAME)?.label).toBe("Everything (unrestricted)");
    expect(rows.every((row) => row.label !== row.permission)).toBe(true);
    expect(rows.filter((row) => row.is_wildcard).map((row) => row.permission)).toEqual([WILDCARD_PERMISSION_NAME]);
    expect(detail.wildcard_permission).toBe(WILDCARD_PERMISSION_NAME);
  });

  it("carries a permission's catalog description on its own row, and an empty one where the catalog has none", () => {
    const detail = predefinedDetail({ request: slackRequest({ permissions: ["slack-read-all"] }) });

    const rows = detail.permission_groups.flatMap((group) => group.rows);
    const rowByPermission = new Map(rows.map((row) => [row.permission, row]));
    expect(rowByPermission.get("slack-read-all")?.description).toBe("All read operations across the Slack API.");
    expect(rowByPermission.get("slack-write-all")?.description).toBe("");
  });

  it("ticks what the selected account already holds together with what the agent asked for, in the catalog's order", () => {
    const detail = predefinedDetail({
      request: slackRequest({ permissions: ["slack-write-all"] }),
      snapshot: machineSnapshot({
        accounts: [slackAccount(DEFAULT_ACCOUNT)],
        grants: [{ scope: "slack-api", account: DEFAULT_ACCOUNT, permissions: ["slack-chat-read"] }],
      }),
    });

    expect(detail.checked_permissions).toEqual(["slack-write-all", "slack-chat-read"]);
  });

  it("offers the wildcard but never ticks it on account of a specific request or grant", () => {
    const detail = predefinedDetail({
      request: slackRequest({ permissions: ["slack-read-all"] }),
      snapshot: machineSnapshot({
        accounts: [slackAccount(DEFAULT_ACCOUNT)],
        grants: [{ scope: "slack-api", account: DEFAULT_ACCOUNT, permissions: ["slack-chat-read"] }],
      }),
    });

    expect(offeredPermissions(detail)).toContain(WILDCARD_PERMISSION_NAME);
    expect(detail.checked_permissions).not.toContain(WILDCARD_PERMISSION_NAME);
    expect(new Set(detail.checked_permissions)).toEqual(new Set(["slack-read-all", "slack-chat-read"]));
  });

  it("ticks nothing when nothing is granted and nothing was asked for", () => {
    const detail = predefinedDetail({
      request: slackRequest({ permissions: [] }),
      snapshot: machineSnapshot({ accounts: [slackAccount(DEFAULT_ACCOUNT)] }),
    });

    expect(detail.checked_permissions).toEqual([]);
  });

  it("reports a scope the catalog does not have", () => {
    const request = permissionRequest({ payload: { scope: "not-a-real-scope" }, rationale: "whatever" });

    const detail = buildPredefinedDialog(request, machineSnapshot(), machineCatalog([slackService()]), NO_COMPUTER, null, true);

    expect(detail).toEqual({ kind: "unknown_scope", request_id: request.request_id, scope: "not-a-real-scope" });
  });

  it("keeps a scope's handshake out of the rows and the ticks, and notes that every grant carries it", () => {
    const detail = predefinedDetail({
      catalog: machineCatalog([notionMcpService()]),
      request: permissionRequest({
        payload: { scope: "notion-mcp-api", permissions: ["notion-mcp-session", "notion-mcp-search"] },
        rationale: "need to search the workspace",
      }),
    });

    expect(offeredPermissions(detail)).not.toContain("notion-mcp-session");
    expect(detail.checked_permissions).toEqual(["notion-mcp-search"]);
    expect(detail.implicit_note).toBe("Granted along with anything below: Open and maintain an MCP session.");
  });

  it.each([true, false])("reports whether the sign-in opens the system browser (%s)", (isSystemBrowserSupported) => {
    const catalog = machineCatalog([slackService({ is_system_browser_supported: isSystemBrowserSupported })]);

    expect(predefinedDetail({ catalog }).is_system_browser_login_supported).toBe(isSystemBrowserSupported);
  });

  it.each([
    { name: "the service asks there which account to use", services: ["slack"], isSupported: true, expected: true },
    { name: "the service takes the account logged in there", services: ["aws"], isSupported: true, expected: false },
    { name: "the sign-in cannot run there", services: ["slack"], isSupported: false, expected: false },
  ])("reports whether adding an account opens the system browser when $name", ({ services, isSupported, expected }) => {
    const catalog = machineCatalog([slackService({ is_system_browser_supported: isSupported })]);
    const computer = thisComputer("", { accountChoosingSignInServices: services });

    expect(predefinedDetail({ catalog, computer }).is_system_browser_add_account_supported).toBe(expected);
  });
});

describe("the credentials form of a predefined request's dialog", () => {
  it("offers typed credentials beside the browser sign-in, as the alternative", () => {
    const detail = predefinedDetail({ catalog: machineCatalog([slackService({ credential_fields: ["token"] })]) });

    expect(detail.is_browser_auth_supported).toBe(true);
    expect(detail.manual_credentials?.parameters).toEqual([{ name: "token", label: "Token" }]);
    const message = detail.manual_credentials?.message ?? "";
    expect(message).not.toContain("does not support browser sign-in");
    expect(message).toContain("needs a token for Slack");
    expect(message).not.toContain("credentials");
    expect(message).not.toContain("latchkey");
  });

  it("offers no typed credentials for a browser service with nothing to type", () => {
    const detail = predefinedDetail({ catalog: machineCatalog([slackService({ credential_fields: [] })]) });

    expect(detail.is_browser_auth_supported).toBe(true);
    expect(detail.manual_credentials).toBeNull();
  });

  it("keeps the form with nothing to ask for when the service has no browser sign-in, as the error to show", () => {
    const catalog = machineCatalog([slackService({ is_browser_supported: false, credential_fields: [] })]);

    const detail = predefinedDetail({ catalog });

    expect(detail.is_browser_auth_supported).toBe(false);
    expect(detail.manual_credentials).toEqual({
      parameters: [],
      message: "Imbue Studio can't set up Slack from here yet. You can deny this request -- the agent is told.",
    });
  });

  it("names the values a service with no browser sign-in asks for", () => {
    const catalog = machineCatalog([
      slackService({ is_browser_supported: false, credential_fields: AWS_CREDENTIAL_FIELDS }),
    ]);

    const message = predefinedDetail({ catalog }).manual_credentials?.message ?? "";

    expect(message).toContain(
      "Slack does not support browser sign-in, so Imbue Studio needs the access key id and secret access key",
    );
    expect(message).not.toContain("credentials");
  });
});

describe("the proxy of a predefined request's dialog", () => {
  const ownMachine = (overrides: Partial<MachineSnapshot> = {}) =>
    machineSnapshot({ is_store_shared: false, ...overrides });

  it("carries the proxy for a workspace that can be routed", () => {
    const detail = predefinedDetail({
      request: slackRequest({ permissions: ["slack-read-all"], proxy: true }),
      snapshot: ownMachine(),
      computer: thisComputer(THIS_DEVICE_ID),
    });

    expect(detail.proxy).toEqual({ resulting_route: [THIS_DEVICE_ID, "self"], desktops: [THIS_DESKTOP] });
  });

  it.each([
    { name: "another desktop only", route: [OTHER_DEVICE_ID] },
    { name: "another desktop, then the machine", route: [OTHER_DEVICE_ID, "self"] },
  ])("puts this computer ahead of the service's route of $name", ({ route }) => {
    const detail = predefinedDetail({
      request: slackRequest({ permissions: ["slack-read-all"], proxy: true }),
      snapshot: ownMachine({ routes: [{ service: "slack", route }] }),
      computer: thisComputer(THIS_DEVICE_ID),
    });

    expect(detail.proxy).toEqual({
      resulting_route: [THIS_DEVICE_ID, ...route],
      desktops: [THIS_DESKTOP, { device_id: OTHER_DEVICE_ID, is_this_computer: false }],
    });
  });

  it("does not list a desktop only another service's route names", () => {
    const detail = predefinedDetail({
      request: slackRequest({ permissions: ["slack-read-all"], proxy: true }),
      snapshot: ownMachine({ routes: [{ service: "github", route: [OTHER_DEVICE_ID, "self"] }] }),
      computer: thisComputer(THIS_DEVICE_ID),
    });

    expect(detail.proxy).toEqual({ resulting_route: [THIS_DEVICE_ID, "self"], desktops: [THIS_DESKTOP] });
  });

  it.each([
    { name: "alone", route: [THIS_DEVICE_ID] },
    { name: "first", route: [THIS_DEVICE_ID, OTHER_DEVICE_ID, "self"] },
    { name: "later", route: [OTHER_DEVICE_ID, THIS_DEVICE_ID] },
  ])("carries no proxy when the route already names this computer ($name)", ({ route }) => {
    const detail = predefinedDetail({
      request: slackRequest({ permissions: ["slack-read-all"], proxy: true }),
      snapshot: ownMachine({ routes: [{ service: "slack", route }] }),
      computer: thisComputer(THIS_DEVICE_ID),
    });

    expect(detail.proxy).toBeNull();
  });

  it("carries no proxy when the request asks for none", () => {
    const detail = predefinedDetail({
      request: slackRequest({ permissions: ["slack-read-all"], proxy: false }),
      snapshot: ownMachine(),
      computer: thisComputer(THIS_DEVICE_ID),
    });

    expect(detail.proxy).toBeNull();
  });

  it.each([
    { name: "has no machine of its own", deviceId: THIS_DEVICE_ID, isStoreShared: true },
    { name: "is asked from a computer with no device id", deviceId: "", isStoreShared: false },
  ])("carries no proxy for a workspace that $name", ({ deviceId, isStoreShared }) => {
    const detail = predefinedDetail({
      request: slackRequest({ permissions: ["slack-read-all"], proxy: true }),
      snapshot: machineSnapshot({ is_store_shared: isStoreShared }),
      computer: thisComputer(deviceId),
    });

    expect(detail.proxy).toBeNull();
  });
});

describe("whether a predefined request's dialog offers nothing but Deny", () => {
  const noWayIn = machineCatalog([slackService({ is_browser_supported: false, credential_fields: [] })]);

  it("does when the service has no sign-in, no form and no stored account", () => {
    expect(isPredefinedDialogUnanswerable(predefinedDetail({ catalog: noWayIn }))).toBe(true);
  });

  it("does not when a usable stored account can be approved", () => {
    const detail = predefinedDetail({
      catalog: noWayIn,
      snapshot: machineSnapshot({ accounts: [slackAccount(DEFAULT_ACCOUNT)] }),
      checked: checkedAs({ [DEFAULT_ACCOUNT]: "VALID" }),
    });

    expect(isPredefinedDialogUnanswerable(detail)).toBe(false);
  });

  it("does when every stored account's credentials are known not to work", () => {
    const detail = predefinedDetail({
      catalog: noWayIn,
      snapshot: machineSnapshot({ accounts: [slackAccount(DEFAULT_ACCOUNT)] }),
      checked: checkedAs({ [DEFAULT_ACCOUNT]: "INVALID" }),
    });

    expect(isPredefinedDialogUnanswerable(detail)).toBe(true);
  });

  it("does not for a service with a browser sign-in", () => {
    expect(isPredefinedDialogUnanswerable(predefinedDetail())).toBe(false);
  });

  it("does not for a service with a form to fill in", () => {
    const catalog = machineCatalog([
      slackService({ is_browser_supported: false, credential_fields: AWS_CREDENTIAL_FIELDS }),
    ]);

    expect(isPredefinedDialogUnanswerable(predefinedDetail({ catalog }))).toBe(false);
  });
});

describe("what a dialog ticks for a scope with a handshake", () => {
  it("leaves the handshake an account already holds out of what it ticks, since a grant may name only a choice", () => {
    const service = catalogService({
      name: "notion",
      display_name: "Notion",
      scopes: [
        catalogScope({
          scope: "notion-mcp",
          display_name: "Notion (MCP)",
          permissions: [
            { name: "notion-mcp-session", description: null, is_implicit: true },
            { name: "notion-mcp-search", description: null, is_implicit: false },
          ],
        }),
      ],
    });
    const snapshot = machineSnapshot({
      accounts: [{ service: "notion", account: "", credential_type: "browser" }],
      grants: [{ scope: "notion-mcp", account: "", permissions: ["notion-mcp-search", "notion-mcp-session"] }],
    });
    const request = permissionRequest({ payload: { scope: "notion-mcp", permissions: ["notion-mcp-session"] } });

    const detail = buildPredefinedDialog(request, snapshot, machineCatalog([service]), NO_COMPUTER, null, true);

    expect(detail).toMatchObject({ kind: "predefined", checked_permissions: ["notion-mcp-search"] });
  });
});

describe("the dialog of a predefined request on a client with no browser to sign in with", () => {
  it("offers the form of a service that also takes typed credentials, as the only way in", () => {
    const detail = predefinedDetail({
      catalog: machineCatalog([slackService({ credential_fields: ["token"] })]),
      hasBrowserSignIn: false,
    });

    expect(detail.is_browser_auth_supported).toBe(false);
    expect(detail.is_system_browser_login_supported).toBe(false);
    expect(detail.manual_credentials?.parameters).toEqual([{ name: "token", label: "Token" }]);
    // The choice of a first account reads as a connection, and not as a sign-in.
    expect(detail.account_choices.map((choice) => choice.label)).toEqual(["Connect"]);
    expect(isPredefinedDialogUnanswerable(detail)).toBe(false);
  });

  it("offers nothing but the denial for a service that takes no typed value, and says it cannot be set up from there", () => {
    const detail = predefinedDetail({ hasBrowserSignIn: false });

    expect(detail.manual_credentials).toEqual({
      parameters: [],
      message: "Imbue Studio can't set up Slack from here yet. You can deny this request -- the agent is told.",
    });
    expect(isPredefinedDialogUnanswerable(detail)).toBe(true);
  });

  it("can still grant an account the machine already holds, which needs no sign-in", () => {
    const detail = predefinedDetail({
      snapshot: machineSnapshot({
        accounts: [{ service: "slack", account: "", credential_type: "authorizationBearer" }],
      }),
      hasBrowserSignIn: false,
    });

    expect(isPredefinedDialogUnanswerable(detail)).toBe(false);
    expect(detail.selected_account_value).toBe("");
  });
});
