import m from "mithril";
import { describe, expect, it } from "vitest";
import { GITHUB_APP_INSTALL_URL } from "../../../machine/githubApp";
import { InboxModel } from "../../../models/inbox";
import type { PredefinedPermissionDetail } from "../../../models/inbox";
import {
  inboxBackend,
  machineRoute,
  slackRequest,
  slackSnapshot,
  writesOf,
} from "../../../models/inbox.testing";
import type { SentRequest } from "../../../models/inbox.testing";
import { getPlatform } from "../../../platform/current";
import type {
  CredentialsCheckAnswer,
  MachineSnapshot,
  PermissionRequest,
} from "../../../platform/machine/operations";
import { panelIdFor } from "../../components/Collapsible";
import {
  EXPERIMENTAL_CONNECTOR_RISK_ATTR,
  EXPERIMENTAL_CONNECTOR_RISK_DETAIL,
} from "../../components/ConnectorRisk";
import { Select } from "../../components/FormControls";
import { IMPLICIT_PERMISSIONS_HINT_ATTR } from "../../components/ImplicitPermissionsHint";
import { PredefinedPermissionDetailView } from "./PredefinedPermissionDetail";
import type { AnyVnode } from "../../../testing";
import {
  allText,
  attrsOf,
  byId,
  classesOf,
  collapsibleTrigger,
  collectText,
  collectVnodes,
  jsonResponse,
  pressCollapsible,
  renderDeep,
  required,
  settle,
  withAttr,
  withoutComputer,
} from "../../../testing";

const DETAIL: PredefinedPermissionDetail = {
  kind: "predefined",
  request_id: "evt-a",
  agent_id: "agent-1",
  ws_name: "alpha",
  rationale: "post the standup summary",
  scope: "slack-api",
  display_name: "Slack",
  service_name: "slack",
  is_experimental: false,
  permission_groups: [
    {
      heading: "Full access",
      rows: [
        {
          permission: "any",
          label: "Everything (unrestricted)",
          description: "",
          is_wildcard: true,
        },
        {
          permission: "slack-read-all",
          label: "Read everything",
          description: "Read every Slack resource",
          is_wildcard: false,
        },
      ],
    },
    {
      heading: "Chat",
      rows: [
        {
          permission: "slack-chat-read",
          label: "Read chat",
          description: "",
          is_wildcard: false,
        },
        {
          permission: "slack-chat-write",
          label: "Manage chat",
          description: "Post messages",
          is_wildcard: false,
        },
      ],
    },
  ],
  checked_permissions: ["slack-chat-write"],
  account_choices: [
    { value: "alice@x", label: "alice@x", hint: "", is_credential_setup_needed: false, is_account_name_needed: false, is_stored: true },
    { value: "bob@x", label: "bob@x", hint: "needs sign-in", is_credential_setup_needed: true, is_account_name_needed: false, is_stored: true },
    {
      value: ":new-account",
      label: "Add account",
      hint: "",
      is_credential_setup_needed: true,
      is_account_name_needed: false,
      is_stored: false,
    },
  ],
  selected_account_value: "alice@x",
  new_account_value: ":new-account",
  wildcard_permission: "any",
  implicit_note: "",
  proxy: null,
  is_browser_auth_supported: true,
  is_system_browser_login_supported: false,
  is_system_browser_add_account_supported: false,
  manual_credentials: null,
};

// GitHub signs in through a browser and also takes a pasted token; bob@x,
// the selected account, needs one or the other before the grant.
const GITHUB: PredefinedPermissionDetail = {
  ...DETAIL,
  display_name: "GitHub",
  service_name: "github",
  selected_account_value: "bob@x",
  manual_credentials: { parameters: [{ name: "token", label: "Token" }], message: "" },
};

// Every schema name the dialog may submit. None of them may appear as text.
const SCHEMA_NAMES = DETAIL.permission_groups.flatMap((group) =>
  group.rows.map((row) => row.permission),
);

// Render the view without a DOM: instantiate the closure component and call
// view() directly, the same idiom as views/components/components.test.ts. The
// root is a PermissionsShell vnode, so each region of the dialog is one of its
// attrs (`body`, `account`, `mark`, `headerLabel`).
interface ShellAttrs {
  headerLabel: string;
  mark: m.Children;
  headerNotice: m.Children;
  account: m.Children;
  credentialEntrySwitch?: m.Children;
  footer?: m.Children;
  approveLabel?: string;
  onceLabel?: string;
  progressLabel: string;
  body: m.Children;
}

/** One mounted view, drawing whichever request it is handed, as Mithril does
 * with the same instance when the request changes. */
function mountShell(): (
  model: InboxModel,
  detail: PredefinedPermissionDetail,
) => ShellAttrs {
  const instance = PredefinedPermissionDetailView() as unknown as m.Component;
  return (model, detail) => {
    const vnode = m(instance, {
      model,
      detail,
    } as unknown as m.Attributes) as m.Vnode;
    const root = (instance.view as unknown as (v: m.Vnode) => m.Vnode).call(
      instance,
      vnode,
    );
    return root.attrs as unknown as ShellAttrs;
  };
}

function renderShell(
  model: InboxModel,
  detail: PredefinedPermissionDetail,
): ShellAttrs {
  return mountShell()(model, detail);
}

function renderBody(
  model: InboxModel,
  detail: PredefinedPermissionDetail,
): m.Children {
  return renderShell(model, detail).body;
}

function findById(node: unknown, id: string): AnyVnode | undefined {
  return collectVnodes(node).find((vnode) => (vnode.attrs ?? {}).id === id);
}

function editorSwitches(node: unknown): AnyVnode[] {
  return collectVnodes(node).filter(
    (vnode) => attrsOf(vnode)["data-grant-permission"] !== undefined,
  );
}

function makeModel(detail: PredefinedPermissionDetail = DETAIL): InboxModel {
  const model = new InboxModel();
  model.detail = detail;
  model.selectedId = detail.request_id;
  model.checkedPermissions = new Set(detail.checked_permissions);
  model.selectedAccount = detail.selected_account_value;
  return model;
}

/** The dialog a model that read its request through the backend has on screen. */
function shownDetail(model: InboxModel): PredefinedPermissionDetail {
  const detail = model.detail;
  if (detail === null || detail.kind !== "predefined") throw new Error("no predefined dialog is on screen");
  return detail;
}

/** Run one closure component's view, so its own markup can be asserted on. */
function renderComponent(vnode: m.Vnode): m.Children {
  const factory = vnode.tag as unknown as () => m.Component;
  const instance = factory();
  const mounted = m(instance, vnode.attrs as m.Attributes, vnode.children) as m.Vnode;
  return (instance.view as unknown as (v: m.Vnode) => m.Children).call(instance, mounted);
}

function optionsOf(node: unknown): { value: unknown; label: string }[] {
  return collectVnodes(node)
    .filter((vnode) => vnode.tag === "option")
    .map((vnode) => ({
      value: (vnode.attrs ?? {}).value,
      label: collectText(vnode).join(""),
    }));
}

describe("PredefinedPermissionDetailView summary", () => {
  it("leads with the plain-English summary of what approving grants", () => {
    const text = collectText(renderBody(makeModel(), DETAIL));

    expect(text).toContain("Approving will let the agent");
    expect(text).toContain("Manage chat");
    expect(text).toContain("Post messages");
    // Permissions the agent did not ask for stay out of the summary.
    expect(text).not.toContain("Read everything");
    expect(text).toContain("Adjust");
  });

  it("keeps the editor -- headings, switches and all -- hidden until Adjust", () => {
    const body = renderBody(makeModel(), DETAIL);

    expect(findById(body, "permissions-simple-view")).toBeDefined();
    expect(findById(body, "permissions-editor-view")).toBeUndefined();
    expect(editorSwitches(body)).toHaveLength(0);
    expect(collectText(body)).not.toContain("Full access");
  });

  it("swaps the summary for the grouped editor when Adjust is clicked", () => {
    const model = makeModel();
    const adjust = findById(
      renderBody(model, DETAIL),
      "permissions-adjust-link",
    );
    expect(adjust).toBeDefined();

    ((adjust?.attrs ?? {}).onclick as () => void)();

    const body = renderBody(model, DETAIL);
    expect(findById(body, "permissions-editor-view")).toBeDefined();
    expect(findById(body, "permissions-simple-view")).toBeUndefined();
    // Every offered permission is now a switch, under its group heading.
    expect(editorSwitches(body)).toHaveLength(SCHEMA_NAMES.length);
    const text = collectText(body);
    expect(text).toContain("Full access");
    expect(text).toContain("Chat");
  });

  it("points at Adjust, quietly, when the agent asked for nothing specific", () => {
    const model = makeModel();
    model.checkedPermissions = new Set();

    const body = renderBody(model, DETAIL);

    expect(collectText(body).join(" ")).toContain("Nothing yet — use");
    expect(findById(body, "permissions-adjust-link")).toBeDefined();
    // The heading stays: the empty line is the answer to it, not a warning.
    expect(collectText(body)).toContain("Approving will let the agent");
  });

  it("returns to the agent's picks from the editor, discarding what was changed there", () => {
    const model = makeModel();
    model.showPermissionEditor();
    model.checkedPermissions.add("slack-read-all");
    const back = findById(renderBody(model, DETAIL), "permissions-adjust-back-link");
    expect(back).toBeDefined();

    ((back?.attrs ?? {}).onclick as () => void)();

    const body = renderBody(model, DETAIL);
    expect(findById(body, "permissions-simple-view")).toBeDefined();
    expect([...model.checkedPermissions]).toEqual(["slack-chat-write"]);
  });

  it("summarizes only the wildcard once it is checked alongside a specific permission", () => {
    const model = makeModel();
    model.checkedPermissions = new Set(["slack-chat-write", "any"]);

    const text = collectText(renderBody(model, DETAIL));

    expect(text).toContain("Everything (unrestricted)");
    expect(text).not.toContain("Manage chat");
  });
});

describe("PredefinedPermissionDetailView experimental connector", () => {
  const STRAVA: PredefinedPermissionDetail = {
    ...DETAIL,
    service_name: "strava",
    display_name: "Strava",
    is_experimental: true,
  };
  const RISK_ID = "permissions-experimental-risk";

  /** One mounted view, drawn for whichever request is shown: the warning under
   * the header as a reader would see it. */
  function mountRisk(): (shown: PredefinedPermissionDetail) => AnyVnode {
    const shellFor = mountShell();
    return (shown) => {
      const notice = renderDeep(shellFor(makeModel(shown), shown).headerNotice);
      return withAttr(notice, EXPERIMENTAL_CONNECTOR_RISK_ATTR)[0];
    };
  }

  it("warns under the header that the service is used at one's own risk, with why behind See more", () => {
    const riskFor = mountRisk();

    const shut = riskFor(STRAVA);
    expect(collectText(shut)).toEqual(["This is an experimental connector. Use at your own risk.", " ", "See more"]);
    expect(attrsOf(collapsibleTrigger(shut, RISK_ID))["aria-expanded"]).toBe("false");
    // The detail is reached by the press alone: no tooltip repeats it.
    expect(withAttr(shut, "data-tooltip")).toEqual([]);

    pressCollapsible(shut, RISK_ID);
    const opened = riskFor(STRAVA);
    expect(attrsOf(collapsibleTrigger(opened, RISK_ID))["aria-expanded"]).toBe("true");
    expect(collectText(required(byId(opened, panelIdFor(RISK_ID))))).toEqual([EXPERIMENTAL_CONNECTOR_RISK_DETAIL]);
    expect(EXPERIMENTAL_CONNECTOR_RISK_DETAIL).toContain("suspend your account");

    pressCollapsible(opened, RISK_ID);
    expect(allText(riskFor(STRAVA))).not.toContain(EXPERIMENTAL_CONNECTOR_RISK_DETAIL);
  });

  it("starts the next request's warning shut after one was opened", () => {
    const riskFor = mountRisk();
    pressCollapsible(riskFor(STRAVA), RISK_ID);
    expect(allText(riskFor(STRAVA))).toContain(EXPERIMENTAL_CONNECTOR_RISK_DETAIL);

    const next = riskFor({ ...STRAVA, request_id: "evt-b" });
    expect(allText(next)).not.toContain(EXPERIMENTAL_CONNECTOR_RISK_DETAIL);
    // Going back finds the first one as it was left.
    expect(allText(riskFor(STRAVA))).toContain(EXPERIMENTAL_CONNECTOR_RISK_DETAIL);
  });

  it("says nothing of the kind for a built-in service", () => {
    expect(renderShell(makeModel(), DETAIL).headerNotice).toBeNull();
  });
});

describe("PredefinedPermissionDetailView Advanced section", () => {
  const ADVANCED_ID = "permissions-advanced";
  const SWITCH_ID = "permissions-github-app-switch";

  /** One mounted view: the dialog's footer as a reader sees it. */
  function mountFooter(): (model: InboxModel, shown: PredefinedPermissionDetail) => unknown {
    const shellFor = mountShell();
    return (model, shown) => renderDeep(shellFor(model, shown).footer);
  }

  /** Press the app's switch, as a click on it would. */
  function flip(footer: unknown): void {
    (attrsOf(required(byId(footer, SWITCH_ID))).onclick as () => void)();
  }

  it("ends a GitHub dialog whose Approve signs in on an Advanced section that starts shut", () => {
    const footerFor = mountFooter();
    const model = makeModel(GITHUB);

    const shut = footerFor(model, GITHUB);

    expect(attrsOf(collapsibleTrigger(shut, ADVANCED_ID))["aria-expanded"]).toBe("false");
    expect(collectText(collapsibleTrigger(shut, ADVANCED_ID))).toEqual(["Advanced"]);
    expect(byId(shut, SWITCH_ID)).toBeUndefined();
    expect(allText(shut)).not.toContain("GitHub app");
    // Under the offer to paste a token, so it is the last thing in the dialog.
    const ids = collectVnodes(shut).map((vnode) => attrsOf(vnode).id);
    expect(ids.indexOf(ADVANCED_ID)).toBeGreaterThan(ids.indexOf("permissions-credential-entry-offer"));
    // A token is created unless the section is opened and the app chosen.
    expect(model.isGithubAppSignInPending()).toBe(false);
  });

  it("offers the sign-in through the GitHub app once opened, off, and says where the app is installed", () => {
    const footerFor = mountFooter();
    const model = makeModel(GITHUB);

    pressCollapsible(footerFor(model, GITHUB), ADVANCED_ID);
    const opened = footerFor(model, GITHUB);

    expect(attrsOf(collapsibleTrigger(opened, ADVANCED_ID))["aria-expanded"]).toBe("true");
    const toggle = required(byId(opened, SWITCH_ID));
    expect(attrsOf(toggle)["aria-checked"]).toBe("false");
    expect(attrsOf(toggle)["aria-label"]).toBe("Sign in with the Imbue Studio GitHub app");
    const panel = required(byId(opened, panelIdFor(ADVANCED_ID)));
    expect(allText(panel)).toContain("It reaches only the accounts, organizations and repositories you install it on");
    expect(collectVnodes(panel).map((vnode) => attrsOf(vnode).href)).toContain(GITHUB_APP_INSTALL_URL);
  });

  it("signs in through the app once its switch is on, and keeps the section open while it is", () => {
    const footerFor = mountFooter();
    const model = makeModel(GITHUB);
    pressCollapsible(footerFor(model, GITHUB), ADVANCED_ID);

    flip(footerFor(model, GITHUB));

    expect(model.isGithubAppSignInPending()).toBe(true);
    const chosen = footerFor(model, GITHUB);
    expect(attrsOf(required(byId(chosen, SWITCH_ID)))["aria-checked"]).toBe("true");
    // A press on the heading does not put a choice of the app out of sight.
    pressCollapsible(chosen, ADVANCED_ID);
    expect(byId(footerFor(model, GITHUB), SWITCH_ID)).toBeDefined();

    flip(footerFor(model, GITHUB));
    expect(model.isGithubAppSignInPending()).toBe(false);
    // The switch stays where it was turned off, whatever the heading was pressed to.
    expect(attrsOf(required(byId(footerFor(model, GITHUB), SWITCH_ID)))["aria-checked"]).toBe("false");
  });

  it("keeps the switch on screen when the app is turned off in a section that was never opened by hand", () => {
    const footerFor = mountFooter();
    const model = makeModel(GITHUB);
    // As an account held through the app starts the dialog: on, with the heading never pressed.
    model.chooseGithubApp(true);
    expect(attrsOf(required(byId(footerFor(model, GITHUB), SWITCH_ID)))["aria-checked"]).toBe("true");

    flip(footerFor(model, GITHUB));

    expect(model.isGithubAppSignInPending()).toBe(false);
    expect(attrsOf(required(byId(footerFor(model, GITHUB), SWITCH_ID)))["aria-checked"]).toBe("false");
  });

  it("holds the choice while an approval runs", () => {
    const footerFor = mountFooter();
    const model = makeModel(GITHUB);
    pressCollapsible(footerFor(model, GITHUB), ADVANCED_ID);
    model.isApproveBusy = true;

    expect(attrsOf(required(byId(footerFor(model, GITHUB), SWITCH_ID))).disabled).toBe(true);
  });

  it("starts the next request's section shut after one was opened", () => {
    const footerFor = mountFooter();
    const model = makeModel(GITHUB);
    pressCollapsible(footerFor(model, GITHUB), ADVANCED_ID);

    const next = { ...GITHUB, request_id: "evt-b" };
    expect(byId(footerFor(makeModel(next), next), SWITCH_ID)).toBeUndefined();
  });

  it("offers no Advanced section where the app's sign-in cannot be what Approve runs", () => {
    const footerFor = mountFooter();
    const isOffered = (model: InboxModel, shown: PredefinedPermissionDetail): boolean =>
      byId(footerFor(model, shown), ADVANCED_ID) !== undefined;
    expect(isOffered(makeModel(GITHUB), GITHUB)).toBe(true);

    // Another service than GitHub...
    const slack = { ...GITHUB, service_name: "slack", display_name: "Slack" };
    expect(isOffered(makeModel(slack), slack)).toBe(false);
    // ...an account that needs no sign-in...
    const connected = makeModel(GITHUB);
    connected.selectedAccount = "alice@x";
    expect(isOffered(connected, GITHUB)).toBe(false);
    // ...a token typed in place of the sign-in...
    const typing = makeModel(GITHUB);
    typing.chooseManualCredentialEntry();
    expect(isOffered(typing, GITHUB)).toBe(false);
  });

  it("offers the section on a client with no computer too, where the app is authorized in the sign-in browser", () => {
    const footerFor = mountFooter();
    const onTheWeb = new InboxModel({ platform: withoutComputer(getPlatform(), { hasServiceSignIn: true }) });
    onTheWeb.detail = GITHUB;
    onTheWeb.selectedId = GITHUB.request_id;
    onTheWeb.selectedAccount = GITHUB.selected_account_value;

    pressCollapsible(footerFor(onTheWeb, GITHUB), ADVANCED_ID);
    const opened = footerFor(onTheWeb, GITHUB);

    expect(byId(opened, SWITCH_ID)).toBeDefined();
    // Nothing of a browser of the user's own, which such a client does not open.
    expect(allText(opened)).not.toContain("your own browser");
  });
});

describe("PredefinedPermissionDetailView account states", () => {
  const NEW_ACCOUNT = DETAIL.account_choices[2];
  const ALICE = DETAIL.account_choices[0];

  function withChoices(choices: PredefinedPermissionDetail["account_choices"]): PredefinedPermissionDetail {
    return { ...DETAIL, account_choices: choices };
  }

  // Two states, not three: nothing signed in, or something signed in. A single
  // account is NOT a third arrangement -- it gets the same picker as several.
  it("shows the picker for one account, naming it rather than riding silently", () => {
    const detail = withChoices([ALICE, NEW_ACCOUNT]);
    const account = renderShell(makeModel(detail), detail).account;

    expect(collectVnodes(account).find((vnode) => vnode.tag === Select)).toBeDefined();
    expect(optionsOf(account)).toEqual([
      { value: "alice@x", label: "alice@x" },
      { value: ":new-account", label: "Add account" },
    ]);
  });

  it("offers no picker before the first sign-in, and says Approve will sign in", () => {
    const detail = withChoices([NEW_ACCOUNT]);
    const shell = renderShell(makeModel(detail), detail);

    expect(shell.account, "nothing signed in means nothing to pick between").toBeNull();
    expect(shell.approveLabel).toBe("Sign in & approve");
  });

  it("says plain Approve once an account is signed in", () => {
    expect(renderShell(makeModel(), DETAIL).approveLabel).toBe("Approve");
  });

  it("offers the once-only answer where the model offers it, worded as Approve is", () => {
    const signedIn = makeModel();
    signedIn.isOnceOffered = () => true;
    const firstConnection = withChoices([NEW_ACCOUNT]);
    const signingIn = makeModel(firstConnection);
    signingIn.isOnceOffered = () => true;

    expect(renderShell(signedIn, DETAIL).onceLabel).toBe("Allow once");
    expect(renderShell(signingIn, firstConnection).onceLabel).toBe("Sign in & allow once");
    expect(renderShell(makeModel(), DETAIL).onceLabel).toBeUndefined();
  });

  it("says Approve will sign in once the picker is on 'Add account'", () => {
    // Staged, not signed in: the browser hop runs on Approve, so the button has
    // to say so even though the service already has accounts.
    const model = makeModel();
    model.selectedAccount = DETAIL.new_account_value;

    const shell = renderShell(model, DETAIL);
    expect(shell.approveLabel).toBe("Sign in & approve");
    expect(shell.account, "and the dropdown stays, so the choice is reversible").not.toBeNull();
  });

  it("says Approve will sign in for an account that has no usable credentials", () => {
    // An account the agent asked for that is not connected here (or a stored
    // one gone stale) runs the same browser hop as "Add account" does.
    const personal = { value: "personal", label: "personal", hint: "needs sign-in", is_credential_setup_needed: true, is_account_name_needed: false, is_stored: false };
    const detail = { ...withChoices([ALICE, personal, NEW_ACCOUNT]), selected_account_value: "personal" };
    const model = makeModel(detail);

    expect(renderShell(model, detail).approveLabel).toBe("Sign in & approve");

    model.selectedAccount = ALICE.value;
    expect(renderShell(model, detail).approveLabel).toBe("Approve");
  });

  it("never promises a sign-in for a service that has none", () => {
    // AWS and the like connect by the credentials this dialog asks for, which
    // is exactly when the server sends manual_credentials. Saying "Sign in"
    // would contradict the form under the button.
    const credentialsOnly: PredefinedPermissionDetail = {
      ...DETAIL,
      display_name: "AWS",
      service_name: "aws",
      is_browser_auth_supported: false,
      is_system_browser_login_supported: false,
      is_system_browser_add_account_supported: false,
      manual_credentials: { parameters: [{ name: "access-key-id", label: "Access key id" }], message: "" },
      account_choices: [
        ALICE,
        { ...NEW_ACCOUNT, is_account_name_needed: true },
      ],
    };

    expect(renderShell(makeModel(credentialsOnly), credentialsOnly).approveLabel).toBe("Approve");

    const staged = makeModel(credentialsOnly);
    staged.selectedAccount = credentialsOnly.new_account_value;
    expect(renderShell(staged, credentialsOnly).approveLabel).toBe("Approve");

    const firstConnection = { ...credentialsOnly, account_choices: [credentialsOnly.account_choices[1]] };
    expect(renderShell(makeModel(firstConnection), firstConnection).approveLabel).toBe("Approve");
  });
});

describe("PredefinedPermissionDetailView credential entry switch", () => {
  function offerLink(shell: ShellAttrs): AnyVnode | undefined {
    return findById(shell.footer, "permissions-credential-entry-offer-link");
  }

  /** The offer to type instead of signing in, or "" when the dialog makes none. */
  function offerText(shell: ShellAttrs): string {
    return collectText(findById(shell.footer, "permissions-credential-entry-offer") ?? null).join("");
  }

  function wayBackLink(shell: ShellAttrs): AnyVnode | undefined {
    return findById(shell.credentialEntrySwitch, "permissions-credential-entry-switch-link");
  }

  it("offers to paste a token in a footnote under the buttons, naming what the form asks for", () => {
    const shell = renderShell(makeModel(GITHUB), GITHUB);

    // Under the buttons, since it is about what Approve would do; nothing on
    // the form slot yet, since there is no form to leave.
    expect(offerText(shell)).toBe("Already have a token? Paste it instead of signing in");
    expect(shell.credentialEntrySwitch).toBeNull();
    // The sign-in is still what Approve does.
    expect(shell.approveLabel).toBe("Sign in & approve");
  });

  it("never says 'credentials', and lists several values as what they are", () => {
    const aws = {
      ...GITHUB,
      manual_credentials: {
        parameters: [
          { name: "access-key-id", label: "Access key id" },
          { name: "secret-access-key", label: "Secret access key" },
        ],
        message: "",
      },
    };
    const text = offerText(renderShell(makeModel(aws), aws));
    expect(text).toBe("Already have the access key id and secret access key? Enter them instead of signing in");
    expect(text).not.toContain("credentials");

    const apiKey = { ...GITHUB, manual_credentials: { parameters: [{ name: "api-key", label: "Api key" }], message: "" } };
    expect(offerText(renderShell(makeModel(apiKey), apiKey))).toContain("Already have an api key?");
  });

  it("offers nothing to switch when only one way is open, none is needed, or an approval runs", () => {
    // A browser service with no form to offer...
    expect(renderShell(makeModel(DETAIL), { ...DETAIL, selected_account_value: "bob@x" }).footer).toBeNull();
    // ...a service with no sign-in...
    const credentialsOnly = { ...GITHUB, is_browser_auth_supported: false };
    expect(renderShell(makeModel(credentialsOnly), credentialsOnly).footer).toBeNull();
    expect(renderShell(makeModel(credentialsOnly), credentialsOnly).credentialEntrySwitch).toBeNull();
    // ...a connected account, which needs neither...
    const connected = makeModel(GITHUB);
    connected.selectedAccount = "alice@x";
    expect(renderShell(connected, GITHUB).footer).toBeNull();
    // ...and a sign-in already under way, which is not to be switched out from under.
    const busy = makeModel(GITHUB);
    busy.isApproveBusy = true;
    expect(offerText(renderShell(busy, GITHUB))).toBe("");
  });

  it("swaps Approve's sign-in for the typed token, with the way back on the form", () => {
    const model = makeModel(GITHUB);
    (attrsOf(offerLink(renderShell(model, GITHUB)) as AnyVnode).onclick as () => void)();

    expect(model.isManualCredentialEntryChosen).toBe(true);
    const typing = renderShell(model, GITHUB);
    // The offer leaves the footer; the way back sits with the form it leaves.
    expect(typing.footer).toBeNull();
    expect(collectText(typing.credentialEntrySwitch).join("")).toBe("Sign in through the browser instead");
    // No browser is promised anywhere now: not on the button, not in the progress notice.
    expect(typing.approveLabel).toBe("Approve");
    expect(typing.progressLabel).toBe("Granting permission...");

    (attrsOf(wayBackLink(typing) as AnyVnode).onclick as () => void)();

    expect(model.isManualCredentialEntryChosen).toBe(false);
    const back = renderShell(model, GITHUB);
    expect(back.approveLabel).toBe("Sign in & approve");
    expect(back.credentialEntrySwitch).toBeNull();
    expect(offerLink(back)).toBeDefined();
  });
});

describe("PredefinedPermissionDetailView account picker", () => {
  it("is a dropdown listing every account, with 'Add account' last", () => {
    const account = renderShell(makeModel(), DETAIL).account;

    // A dropdown, not radios: a radio per account is what this replaced.
    const picker = collectVnodes(account).find((vnode) => vnode.tag === Select);
    expect(picker, "the account control is the shared Select primitive").toBeDefined();
    expect(collectVnodes(account).filter((vnode) => (vnode.attrs ?? {}).type === "radio")).toEqual([]);
    // ...and that primitive really does render a <select> around the options.
    const rendered = renderComponent(picker as m.Vnode);
    expect(collectVnodes(rendered).some((vnode) => vnode.tag === "select")).toBe(true);

    expect(collectText(account)).toContain("Account");
    expect(optionsOf(account)).toEqual([
      { value: "alice@x", label: "alice@x" },
      { value: "bob@x", label: "bob@x (needs sign-in)" },
      { value: ":new-account", label: "Add account" },
    ]);
  });

  it("writes the pick back to the model", () => {
    const model = makeModel();
    const select = collectVnodes(renderShell(model, DETAIL).account).find(
      (vnode) => vnode.tag === Select,
    );

    ((select?.attrs ?? {}).onchange as (event: Event) => void)({
      target: { value: "bob@x" },
    } as unknown as Event);

    expect(model.selectedAccount).toBe("bob@x");
  });

  it("stays out of the way only before the first sign-in", () => {
    // The server always appends the new-account sentinel, so "nothing signed
    // in" arrives as one choice that is not an account at all. That is the one
    // case with nothing to name; a lone real sign-in still gets the picker.
    const firstConnection: PredefinedPermissionDetail = {
      ...DETAIL,
      account_choices: [DETAIL.account_choices[2]],
      selected_account_value: ":new-account",
    };
    expect(renderShell(makeModel(firstConnection), firstConnection).account).toBeNull();
  });
});

describe("PredefinedPermissionDetailView editor", () => {
  function renderEditor(model: InboxModel): m.Children {
    model.showPermissionEditor();
    return renderBody(model, DETAIL);
  }

  it("never renders a detent schema name as visible text, in either view", () => {
    const model = makeModel();
    const summaryText = collectText(renderBody(model, DETAIL)).join(" ");
    const editorText = collectText(renderEditor(model)).join(" ");

    for (const schema of SCHEMA_NAMES) {
      expect(summaryText).not.toContain(schema);
      expect(editorText).not.toContain(schema);
    }
    // The wildcard reads as its label, and its schema name survives only as
    // the attribute that keys its switch.
    expect(editorText).toContain("Everything (unrestricted)");
    expect(
      editorSwitches(renderEditor(model)).map(
        (control) => attrsOf(control)["data-grant-permission"],
      ),
    ).toContain("any");
  });

  it("leads the editor with the wildcard row, in the warning tone", () => {
    const body = renderEditor(makeModel());
    const rows = collectVnodes(body).filter((vnode) =>
      classesOf(vnode).includes("perm-row"),
    );

    expect(rows).toHaveLength(SCHEMA_NAMES.length);
    expect(collectText(rows[0])).toEqual(["Everything (unrestricted)"]);
    const warningLabels = collectVnodes(body).filter((vnode) =>
      classesOf(vnode).includes("text-warning"),
    );
    expect(warningLabels.map((label) => collectText(label))).toEqual([["Everything (unrestricted)"]]);
  });

  /** Each of the editor's switches with whether it reads as on, in the order drawn. */
  function switchStates(model: InboxModel): [unknown, unknown][] {
    return editorSwitches(renderEditor(model)).map((control) => [
      attrsOf(control)["data-grant-permission"],
      attrsOf(control)["aria-checked"],
    ]);
  }

  function flip(model: InboxModel, permission: string): void {
    const control = editorSwitches(renderEditor(model)).find(
      (candidate) => attrsOf(candidate)["data-grant-permission"] === permission,
    );
    expect(attrsOf(control as AnyVnode).disabled).toBe(false);
    (attrsOf(control as AnyVnode).onclick as () => void)();
  }

  it("flips a permission through the model", () => {
    const model = makeModel();
    expect(switchStates(model)).toContainEqual(["slack-read-all", "false"]);

    flip(model, "slack-read-all");

    expect(model.checkedPermissions.has("slack-read-all")).toBe(true);
    expect(switchStates(model)).toContainEqual(["slack-read-all", "true"]);
  });

  it("reads every switch as on under the wildcard, and brings the earlier picks back once it is turned off", () => {
    const model = makeModel();

    flip(model, "any");

    expect(switchStates(model)).toEqual([
      ["any", "true"],
      ["slack-read-all", "true"],
      ["slack-chat-read", "true"],
      ["slack-chat-write", "true"],
    ]);

    flip(model, "any");

    expect(switchStates(model)).toEqual([
      ["any", "false"],
      ["slack-read-all", "false"],
      ["slack-chat-read", "false"],
      ["slack-chat-write", "true"],
    ]);
  });

  it("trades the wildcard for every other permission when one is turned off under it", () => {
    const model = makeModel();
    flip(model, "any");

    flip(model, "slack-chat-read");

    expect(switchStates(model)).toEqual([
      ["any", "false"],
      ["slack-read-all", "true"],
      ["slack-chat-read", "false"],
      ["slack-chat-write", "true"],
    ]);
    expect([...model.checkedPermissions]).toEqual(["slack-read-all", "slack-chat-write"]);
  });
});

describe("PredefinedPermissionDetailView account check", () => {
  const CHECK_ROUTE = machineRoute("agent-alpha", "credentials/check");
  const SPINNER_ID = "permissions-account-check";

  /** A Slack request opened on a machine that stores Slack's default account,
   * whose check of that account answers only when `answerCheck` is called. */
  async function openWithCheckHeld(): Promise<{
    model: InboxModel;
    answerCheck: (answer: CredentialsCheckAnswer) => void;
  }> {
    let answerCheck: (answer: CredentialsCheckAnswer) => void = () => undefined;
    const held = new Promise<Response>((resolve) => {
      answerCheck = (answer) => resolve(jsonResponse(answer));
    });
    const { platform } = inboxBackend({ requests: [slackRequest()] }, (request) =>
      request.path === CHECK_ROUTE ? held : null,
    );
    const model = new InboxModel({ platform });
    await model.loadList();
    await model.select("evt-a");
    return { model, answerCheck };
  }

  /** The whole dialog as a reader sees it, the shell's buttons included. */
  function renderDialog(model: InboxModel): unknown {
    return renderDeep(m(PredefinedPermissionDetailView, { model, detail: shownDetail(model) }));
  }

  function approveButton(dialog: unknown): AnyVnode {
    return required(byId(dialog, "permissions-approve-btn"));
  }

  it("spins beside the account picker while the accounts are checked, with Approve held until they are", async () => {
    const { model, answerCheck } = await openWithCheckHeld();

    const checking = renderDialog(model);
    const spinner = required(byId(byId(checking, "permissions-account"), SPINNER_ID));
    expect(attrsOf(spinner)["aria-label"]).toBe("Checking this account");
    // Nothing is known against the account yet, so it is offered as it is.
    expect(optionsOf(checking)).toEqual([
      { value: "", label: "Default account" },
      { value: ":new-account", label: "Add account" },
    ]);
    expect(attrsOf(approveButton(checking)).disabled).toBe(true);
    expect(collectText(approveButton(checking))).toEqual(["Approve"]);

    answerCheck({ accounts: [{ account: "", status: "INVALID" }] });
    await settle();

    const checked = renderDialog(model);
    expect(byId(checked, SPINNER_ID)).toBeUndefined();
    expect(optionsOf(checked)).toEqual([
      { value: "", label: "Default account (needs sign-in)" },
      { value: ":new-account", label: "Add account" },
    ]);
    expect(attrsOf(approveButton(checked)).disabled).toBe(false);
    expect(collectText(approveButton(checked))).toEqual(["Sign in & approve"]);
  });

  it("takes the spinner away, and keeps plain Approve, once the check says the account works", async () => {
    const { model, answerCheck } = await openWithCheckHeld();
    expect(byId(renderDialog(model), SPINNER_ID)).toBeDefined();

    answerCheck({ accounts: [{ account: "", status: "VALID" }] });
    await settle();

    const checked = renderDialog(model);
    expect(byId(checked, SPINNER_ID)).toBeUndefined();
    expect(optionsOf(checked)[0]).toEqual({ value: "", label: "Default account" });
    expect(collectText(approveButton(checked))).toEqual(["Approve"]);
  });

  it("checks nothing, and so spins nothing, before the first sign-in", async () => {
    const { platform, sent } = inboxBackend({ requests: [slackRequest()], snapshot: slackSnapshot({ accounts: [] }) });
    const model = new InboxModel({ platform });
    await model.loadList();
    await model.select("evt-a");
    await settle();

    expect(sent.filter((request) => request.path === CHECK_ROUTE)).toEqual([]);
    const dialog = renderDialog(model);
    expect(byId(dialog, SPINNER_ID)).toBeUndefined();
    expect(collectText(approveButton(dialog))).toEqual(["Sign in & approve"]);
  });
});

describe("PredefinedPermissionDetailView proxy", () => {
  const WORKSPACE_ID = "agent-alpha";
  const ROUTE_ROUTE = machineRoute(WORKSPACE_ID, "policy/route");
  // A route through a desktop can be set only for a machine of the
  // workspace's own, from a computer that knows its device id.
  const OWN_MACHINE = slackSnapshot({ is_store_shared: false });
  const ASKS_FOR_PROXY = slackRequest({
    payload: { scope: "slack-api", permissions: ["slack-chat-write"], proxy: true },
  });
  const NEXT_ASKS_FOR_PROXY = slackRequest({ ...ASKS_FOR_PROXY, request_id: "req-next" });

  /** A model that read `requests[0]` the way the popup does, so the switch
   * starts where the model seeded it, over a backend that records what an
   * approval sends. */
  async function openModel(
    requests: PermissionRequest[],
    snapshot: MachineSnapshot = OWN_MACHINE,
  ): Promise<{ model: InboxModel; sent: SentRequest[] }> {
    const { platform, sent } = inboxBackend({
      requests,
      snapshot,
      thisComputer: { device_id: "host-here" },
    });
    const model = new InboxModel({ platform });
    await model.loadList();
    await model.select(requests[0].request_id);
    await settle();
    return { model, sent };
  }

  function renderShown(model: InboxModel): m.Children {
    return renderBody(model, shownDetail(model));
  }

  /** The routes an approval set, as the bodies it sent. */
  function routesSet(sent: readonly SentRequest[]): unknown[] {
    return writesOf(sent)
      .filter((request) => request.path === ROUTE_ROUTE)
      .map((request) => request.body);
  }

  /** What the agent is told of the verdict on `requestId`. */
  function noticeFor(sent: readonly SentRequest[], requestId: string): string {
    const resolved = required(
      sent.find((request) => request.path === machineRoute(WORKSPACE_ID, `requests/${requestId}/resolve`)),
    );
    return (resolved.body as { notice: string }).notice;
  }

  function textOf(node: unknown): string {
    return collectText(node).join("");
  }

  function proxySwitch(node: unknown): AnyVnode {
    const switches = collectVnodes(node).filter((vnode) => vnode.attrs?.role === "switch");
    expect(switches).toHaveLength(1);
    return switches[0];
  }

  function flip(model: InboxModel): void {
    (proxySwitch(renderShown(model)).attrs?.onclick as () => void)();
  }

  it("draws nothing about proxying for a request without one, and sets no route", async () => {
    const { model, sent } = await openModel([slackRequest()]);
    const body = renderShown(model);
    expect(findById(body, "permissions-proxy")).toBeUndefined();
    expect(collectVnodes(body).filter((vnode) => vnode.attrs?.role === "switch")).toHaveLength(0);
    expect(textOf(body)).not.toContain("Proxy through my desktop");

    await model.approve();

    expect(writesOf(sent).map((request) => request.path)).toEqual([
      machineRoute(WORKSPACE_ID, "policy/grant"),
      machineRoute(WORKSPACE_ID, "requests/evt-a/resolve"),
    ]);
  });

  it("starts with the switch on and says in words where requests will leave from", async () => {
    const { model, sent } = await openModel([ASKS_FOR_PROXY]);
    const section = findById(renderShown(model), "permissions-proxy");
    expect(textOf(section)).toContain(
      "The agent asked for this workspace's requests to Slack to leave through this computer.",
    );
    const toggle = proxySwitch(section);
    expect(toggle.attrs?.["aria-label"]).toBe("Proxy through my desktop");
    expect(toggle.attrs?.["aria-checked"]).toBe("true");
    expect(toggle.attrs?.disabled).toBe(false);
    expect(toggle.attrs?.["aria-describedby"]).toBe("permissions-proxy-summary");
    expect(textOf(findById(section, "permissions-proxy-summary"))).toBe(
      "Requests will leave from this computer, then the workspace's own machine.",
    );

    await model.approve();

    expect(routesSet(sent)).toEqual([{ service: "slack", route: ["host-here", "self"] }]);
  });

  it("draws only the switch: no editor or badge", async () => {
    const { model } = await openModel([ASKS_FOR_PROXY]);
    const section = findById(renderShown(model), "permissions-proxy");
    expect(withAttr(section, "data-desktop-egress-adjust")).toHaveLength(0);
    expect(withAttr(section, "data-desktop-egress-editor")).toHaveLength(0);
    expect(withAttr(section, "data-desktop-egress-custom")).toHaveLength(0);
    expect(collectVnodes(section).filter((vnode) => vnode.tag === "button")).toHaveLength(1);
  });

  it("shows another computer on the resulting route by its device id, as an identifier", async () => {
    const { model } = await openModel(
      [ASKS_FOR_PROXY],
      slackSnapshot({ is_store_shared: false, routes: [{ service: "slack", route: ["host-office", "self"] }] }),
    );
    const summary = findById(renderShown(model), "permissions-proxy-summary");
    expect(textOf(summary)).toBe(
      "Requests will leave from this computer, then host-office, then the workspace's own machine.",
    );
    const identifiers = collectVnodes(summary).filter((vnode) => classesOf(vnode).includes("font-mono"));
    expect(identifiers.map(textOf)).toEqual(["host-office"]);
  });

  it("says the route stays as it is once switched off, and approves without setting one", async () => {
    const { model, sent } = await openModel([ASKS_FOR_PROXY]);
    flip(model);

    const section = findById(renderShown(model), "permissions-proxy");
    expect(proxySwitch(section).attrs?.["aria-checked"]).toBe("false");
    expect(textOf(findById(section, "permissions-proxy-summary"))).toBe(
      "Requests will keep leaving from where they do now.",
    );
    await model.approve();

    expect(routesSet(sent)).toEqual([]);
    // The agent asked, so it is told what became of the ask.
    expect(noticeFor(sent, "evt-a")).toContain("The proxy you asked for was not set up: the user turned it off.");
  });

  it("can be switched back on", async () => {
    const { model, sent } = await openModel([ASKS_FOR_PROXY]);
    flip(model);
    flip(model);

    const section = findById(renderShown(model), "permissions-proxy");
    expect(proxySwitch(section).attrs?.["aria-checked"]).toBe("true");
    expect(textOf(findById(section, "permissions-proxy-summary"))).toContain("Requests will leave from this computer");
    await model.approve();

    expect(routesSet(sent)).toEqual([{ service: "slack", route: ["host-here", "self"] }]);
  });

  it("starts the next request that asks with the switch on again", async () => {
    const { model, sent } = await openModel([ASKS_FOR_PROXY, NEXT_ASKS_FOR_PROXY]);
    flip(model);
    expect(proxySwitch(renderShown(model)).attrs?.["aria-checked"]).toBe("false");

    await model.select(NEXT_ASKS_FOR_PROXY.request_id);
    await settle();

    expect(shownDetail(model).request_id).toBe("req-next");
    expect(proxySwitch(renderShown(model)).attrs?.["aria-checked"]).toBe("true");
    await model.approve();
    expect(routesSet(sent)).toEqual([{ service: "slack", route: ["host-here", "self"] }]);
    expect(noticeFor(sent, "req-next")).toContain("Requests to Slack now leave from");
  });
});

describe("PredefinedPermissionDetailView implicit permissions", () => {
  const NOTE = "Granted along with anything below: Open and maintain an MCP session.";

  function hints(node: unknown): AnyVnode[] {
    return withAttr(node, IMPLICIT_PERMISSIONS_HINT_ATTR);
  }

  it("draws nothing for a scope whose grants carry no handshake", () => {
    const model = makeModel();
    expect(hints(renderBody(model, DETAIL))).toHaveLength(0);
    model.showPermissionEditor();
    expect(hints(renderBody(model, DETAIL))).toHaveLength(0);
  });

  it("puts the note behind an information icon in the summary and once in the editor", () => {
    const detail = { ...DETAIL, implicit_note: NOTE };
    const model = makeModel(detail);

    const summaryHints = hints(renderBody(model, detail));
    expect(summaryHints).toHaveLength(1);
    expect(attrsOf(summaryHints[0])["data-tooltip"]).toBe(NOTE);
    expect(attrsOf(summaryHints[0])["aria-label"]).toBe(NOTE);
    // The note is a tooltip, not body copy, and no row is drawn for it.
    expect(collectText(renderBody(model, detail))).not.toContain(NOTE);

    model.showPermissionEditor();
    const editorHints = hints(renderBody(model, detail));
    expect(editorHints).toHaveLength(1);
    expect(editorSwitches(renderBody(model, detail))).toHaveLength(SCHEMA_NAMES.length);
  });
});
