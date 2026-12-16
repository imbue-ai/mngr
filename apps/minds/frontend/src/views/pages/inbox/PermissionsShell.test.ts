import m from "mithril";
import { describe, expect, it } from "vitest";
import { InboxModel } from "../../../models/inbox";
import type { ManualCredentialsPrompt, PredefinedPermissionDetail } from "../../../models/inbox";
import {
  inboxBackend,
  machineRoute,
  slackRequest,
  slackSnapshot,
  writesOf,
} from "../../../models/inbox.testing";
import type { SentRequest } from "../../../models/inbox.testing";
import type { ErrorAction, UserFacingError } from "../../../models/errors";
import { jsonResponse, settle } from "../../../testing";
import { ErrorNotice } from "../../components/ErrorDisplay";
import { PermissionsShell } from "./PermissionsShell";

const AWS_PROMPT: ManualCredentialsPrompt = {
  parameters: [
    { name: "access-key-id", label: "Access key id" },
    { name: "secret-access-key", label: "Secret access key" },
  ],
  message: "AWS does not support browser sign-in",
};

const MANUAL_DETAIL: PredefinedPermissionDetail = {
  kind: "predefined",
  request_id: "evt-a",
  agent_id: "agent-1",
  ws_name: "alpha",
  rationale: "list the buckets",
  scope: "aws-api",
  display_name: "AWS",
  service_name: "aws",
  is_experimental: false,
  permission_groups: [
    {
      heading: "Full access",
      is_extras: false,
      rows: [{ permission: "aws-read-all", label: "Read everything", description: "", is_wildcard: false }],
    },
    {
      heading: "Extras",
      is_extras: true,
      rows: [{ permission: "any", label: "Everything (unrestricted)", description: "", is_wildcard: true }],
    },
  ],
  checked_permissions: ["aws-read-all"],
  account_choices: [
    {
      value: ":new-account",
      label: "Connect",
      hint: "",
      is_credential_setup_needed: true,
      is_account_name_needed: false,
      is_stored: false,
    },
  ],
  selected_account_value: ":new-account",
  new_account_value: ":new-account",
  wildcard_permission: "any",
  implicit_note: "",
  proxy: null,
  is_browser_auth_supported: false,
  is_system_browser_login_supported: false,
  is_system_browser_add_account_supported: false,
  manual_credentials: AWS_PROMPT,
};

interface ElementVnode {
  tag: unknown;
  attrs: Record<string, unknown> | null;
  children?: unknown;
}

/** Flatten a rendered vnode tree into the element vnodes it contains. */
function flatten(node: unknown): ElementVnode[] {
  if (node === null || node === undefined || typeof node !== "object") return [];
  if (Array.isArray(node)) return node.flatMap(flatten);
  const vnode = node as ElementVnode;
  const children = "children" in vnode ? flatten(vnode.children) : [];
  return [vnode, ...children];
}

/** Build a model whose selected detail is `detail` (as `select()` would leave it). */
function modelWithDetail(detail: PredefinedPermissionDetail): InboxModel {
  const model = new InboxModel();
  model.detail = detail;
  model.selectedAccount = detail.selected_account_value;
  model.checkedPermissions = new Set(detail.checked_permissions);
  return model;
}

function renderShell(
  model: InboxModel,
  account: m.Children = null,
  headerTooltip?: string,
  credentialEntrySwitch: m.Children = null,
  footer: m.Children = null,
  headerNotice: m.Children = null,
  onceLabel?: string,
): ElementVnode[] {
  const instance = PermissionsShell() as unknown as m.Component;
  const attrs = {
    model,
    headerLabel: "AWS",
    headerTooltip,
    mark: m("span", { id: "permissions-mark-glyph" }),
    headerNotice,
    rationale: "list the buckets",
    account,
    credentialEntrySwitch,
    footer,
    progressLabel: "Granting permission...",
    body: m("div", { id: "permissions-body" }),
    ...(onceLabel === undefined ? {} : { onceLabel }),
  };
  const vnode = m(instance, attrs as unknown as m.Attributes) as m.Vnode;
  const root = (instance.view as unknown as (v: m.Vnode) => m.Vnode).call(instance, vnode);
  return flatten(root);
}

function inputNames(nodes: ElementVnode[]): unknown[] {
  return nodes.filter((node) => node.tag === "input").map((node) => node.attrs?.name);
}

function hasApproveButton(nodes: ElementVnode[]): boolean {
  return nodes.some((node) => node.attrs?.id === "permissions-approve-btn");
}

function indexOfId(nodes: ElementVnode[], id: string): number {
  return nodes.findIndex((node) => node.attrs?.id === id);
}

function findById(nodes: ElementVnode[], id: string): ElementVnode | undefined {
  return nodes.find((node) => node.attrs?.id === id);
}

/** Mithril rewrites a `class` attr to `className`; read whichever landed. */
function classesOf(node: ElementVnode | undefined): string {
  const attrs = node?.attrs ?? {};
  return String(attrs.className ?? attrs.class ?? "");
}

function isErrorNotice(node: ElementVnode | undefined): boolean {
  return node?.tag === ErrorNotice;
}

/** Whether anything in the credential form asks to be scrolled into view. */
function hasScrollHooks(nodes: ElementVnode[]): boolean {
  const form = findById(nodes, "permissions-manual-credentials");
  return flatten(form).some((node) => typeof node.attrs?.oncreate === "function");
}

describe("PermissionsShell layout", () => {
  it("leads with the marked title, then Account, then Reason, then the body", () => {
    const nodes = renderShell(
      modelWithDetail({ ...MANUAL_DETAIL, manual_credentials: null }),
      m("div", { id: "permissions-account" }),
    );

    // The mark sits in its own square ahead of the title.
    const markBox = findById(nodes, "permissions-header-mark");
    expect(classesOf(markBox)).toContain("bg-fill-subtle");
    expect(flatten(markBox?.children).some((node) => node.attrs?.id === "permissions-mark-glyph")).toBe(true);
    expect(JSON.stringify(nodes)).toContain("AWS");
    // The agent's reason is a titled section, not an unlabeled grey box.
    expect(JSON.stringify(findById(nodes, "permissions-reason"))).toContain("Reason");

    const order = ["permissions-header-mark", "permissions-account", "permissions-reason", "permissions-body"];
    const positions = order.map((id) => indexOfId(nodes, id));
    expect(positions.every((position) => position > -1)).toBe(true);
    expect([...positions].sort((a, b) => a - b)).toEqual(positions);
  });

  it("puts the full label in a hover tooltip on the header only when a kind hands one over", () => {
    const model = modelWithDetail({ ...MANUAL_DETAIL, manual_credentials: null });
    const header = (nodes: ElementVnode[]) => flatten(nodes).find((node) => node.tag === "h2");
    expect(header(renderShell(model))?.attrs?.["data-tooltip"]).toBeUndefined();

    const withTooltip = renderShell(model, null, "/home/user/a/very/long/path");
    expect(header(withTooltip)?.attrs?.["data-tooltip"]).toBe("/home/user/a/very/long/path");
  });

  it("puts a kind's header notice right under the header, ahead of Account", () => {
    const nodes = renderShell(
      modelWithDetail({ ...MANUAL_DETAIL, manual_credentials: null }),
      m("div", { id: "permissions-account" }),
      undefined,
      null,
      null,
      m("p", { id: "permissions-header-notice" }),
    );

    const order = ["permissions-header-mark", "permissions-header-notice", "permissions-account"];
    const positions = order.map((id) => indexOfId(nodes, id));
    expect(positions.every((position) => position > -1)).toBe(true);
    expect([...positions].sort((a, b) => a - b)).toEqual(positions);
  });

  it("closes with Deny then Approve, right-aligned and in their answer colors", () => {
    const nodes = renderShell(modelWithDetail({ ...MANUAL_DETAIL, manual_credentials: null }));

    const row = nodes.find((node) => classesOf(node).includes("justify-end"));
    expect(row, "the action row is right-aligned").toBeDefined();
    const buttons = flatten(row?.children).filter((node) =>
      ["permissions-deny-btn", "permissions-approve-btn"].includes(String(node.attrs?.id)),
    );
    expect(buttons.map((node) => [node.attrs?.id, node.attrs?.variant])).toEqual([
      ["permissions-deny-btn", "danger"],
      ["permissions-approve-btn", "success"],
    ]);
  });
});

describe("PermissionsShell once-only answer", () => {
  const BROWSER_DETAIL = { ...MANUAL_DETAIL, manual_credentials: null };

  function renderWithOnce(model: InboxModel, onceLabel?: string): ElementVnode[] {
    return renderShell(model, null, undefined, null, null, null, onceLabel);
  }

  it("draws it before Deny and Approve, filled in neither answer's color, for a kind that names it", () => {
    const nodes = renderWithOnce(modelWithDetail(BROWSER_DETAIL), "Allow once");

    const once = findById(nodes, "permissions-approve-once-btn");
    expect(once?.attrs?.variant).toBe("soft");
    expect(JSON.stringify(once?.children)).toContain("Allow once");
    const positions = ["permissions-approve-once-btn", "permissions-deny-btn", "permissions-approve-btn"].map((id) =>
      indexOfId(nodes, id),
    );
    expect(positions.every((position) => position > -1)).toBe(true);
    expect([...positions].sort((a, b) => a - b)).toEqual(positions);
  });

  it("draws none for a kind that names none", () => {
    expect(indexOfId(renderWithOnce(modelWithDetail(BROWSER_DETAIL)), "permissions-approve-once-btn")).toBe(-1);
  });

  it("goes away with Approve when the credential form has nothing to ask for", () => {
    const deadEnd = { ...MANUAL_DETAIL, manual_credentials: { parameters: [], message: "Nothing to ask for." } };

    expect(indexOfId(renderWithOnce(modelWithDetail(deadEnd), "Allow once"), "permissions-approve-once-btn")).toBe(-1);
  });

  it("is disabled whenever Approve is, and starts the once-only approval when pressed", () => {
    const model = modelWithDetail(BROWSER_DETAIL);
    let onceCount = 0;
    model.approveOnce = () => {
      onceCount += 1;
      return Promise.resolve();
    };
    const allowed = findById(renderWithOnce(model, "Allow once"), "permissions-approve-once-btn");
    (allowed?.attrs?.onclick as () => void)();
    model.checkedPermissions = new Set();
    const nothingChosen = findById(renderWithOnce(model, "Allow once"), "permissions-approve-once-btn");

    expect(allowed?.attrs?.disabled).toBe(false);
    expect(onceCount).toBe(1);
    expect(nothingChosen?.attrs?.disabled).toBe(true);
  });

  it.each([
    { name: "the once-only approval", isOnceRunning: true, once: "Allowing…", approve: "Approve" },
    { name: "the standing approval", isOnceRunning: false, once: "Allow once", approve: "Approving…" },
  ])("says $name is running on its own button alone", ({ isOnceRunning, once, approve }) => {
    const model = modelWithDetail(BROWSER_DETAIL);
    model.isApproveBusy = true;
    model.isOnceApprovalRunning = () => isOnceRunning;

    const nodes = renderWithOnce(model, "Allow once");

    expect(JSON.stringify(findById(nodes, "permissions-approve-once-btn")?.children)).toContain(`"${once}"`);
    expect(JSON.stringify(findById(nodes, "permissions-approve-btn")?.children)).toContain(`"${approve}"`);
  });
});

describe("PermissionsShell manual credentials", () => {
  it("renders no credential form for a service that signs in through a browser", () => {
    const nodes = renderShell(modelWithDetail({ ...MANUAL_DETAIL, manual_credentials: null }));

    expect(indexOfId(nodes, "permissions-manual-credentials")).toBe(-1);
    expect(hasApproveButton(nodes)).toBe(true);
  });

  it("renders one labeled input per credential parameter, above the permissions body", () => {
    const nodes = renderShell(modelWithDetail(MANUAL_DETAIL));

    expect(inputNames(nodes)).toEqual(["credential-access-key-id", "credential-secret-access-key"]);
    const labels = nodes.filter((node) => node.tag === "span").flatMap((node) => flatten(node.children));
    expect(JSON.stringify(labels)).toContain("Access key id");
    // The form is the first thing the user sees under the rationale...
    const formIndex = indexOfId(nodes, "permissions-manual-credentials");
    expect(formIndex).toBeGreaterThan(-1);
    expect(formIndex).toBeLessThan(indexOfId(nodes, "permissions-body"));
    // ...and the latchkey command behind it is never shown.
    expect(JSON.stringify(nodes)).not.toContain("latchkey");
    expect(hasApproveButton(nodes)).toBe(true);
  });

  it("puts a kind's credential entry switch right under the form, above the body", () => {
    const nodes = renderShell(
      modelWithDetail(MANUAL_DETAIL),
      null,
      undefined,
      m("p", { id: "permissions-credential-entry-switch" }),
    );

    const switchIndex = indexOfId(nodes, "permissions-credential-entry-switch");
    expect(switchIndex).toBeGreaterThan(indexOfId(nodes, "permissions-manual-credentials"));
    expect(switchIndex).toBeLessThan(indexOfId(nodes, "permissions-body"));
  });

  it("puts a kind's footer last, under the buttons and behind a hairline", () => {
    const nodes = renderShell(
      modelWithDetail({ ...MANUAL_DETAIL, manual_credentials: null }),
      null,
      undefined,
      null,
      m("p", { id: "permissions-credential-entry-offer" }),
    );

    const footerIndex = indexOfId(nodes, "permissions-footer");
    expect(footerIndex).toBeGreaterThan(indexOfId(nodes, "permissions-approve-btn"));
    expect(indexOfId(nodes, "permissions-credential-entry-offer")).toBeGreaterThan(footerIndex);
    const footerClasses = classesOf(findById(nodes, "permissions-footer"));
    expect(footerClasses).toContain("border-t");
    // Aligned with the buttons it sits under.
    expect(footerClasses).toContain("text-right");
  });

  it("draws no footer for a kind that hands none over", () => {
    expect(indexOfId(renderShell(modelWithDetail(MANUAL_DETAIL)), "permissions-footer")).toBe(-1);
  });

  it("also asks for an account name when the selected account needs one", () => {
    const detail: PredefinedPermissionDetail = {
      ...MANUAL_DETAIL,
      account_choices: [{ ...MANUAL_DETAIL.account_choices[0], is_account_name_needed: true }],
    };

    expect(inputNames(renderShell(modelWithDetail(detail)))).toContain("account_name");
  });

  it("shows an error with no Approve button when there is nothing to ask for", () => {
    const nodes = renderShell(
      modelWithDetail({
        ...MANUAL_DETAIL,
        manual_credentials: { parameters: [], message: "Imbue Studio cannot work out which credentials to ask for" },
      }),
    );

    expect(inputNames(nodes)).toEqual([]);
    expect(hasApproveButton(nodes)).toBe(false);
    expect(isErrorNotice(findById(nodes, "permissions-manual-credentials-message"))).toBe(true);
  });

  it("states the opening instruction as plain text, not as an error", () => {
    const nodes = renderShell(modelWithDetail(MANUAL_DETAIL));

    const message = findById(nodes, "permissions-manual-credentials-message");
    expect(isErrorNotice(message)).toBe(false);
    expect(String(message?.attrs?.className)).toContain("text-secondary");
  });

  it("turns the form's message into an error notice once an attempt has failed", () => {
    const model = modelWithDetail(MANUAL_DETAIL);
    model.manualCredentialsFeedback = {
      prompt: { ...AWS_PROMPT, message: "AWS did not accept those credentials." },
      isRejection: true,
      details: "",
    };

    const nodes = renderShell(model);

    const message = findById(nodes, "permissions-manual-credentials-message");
    expect(isErrorNotice(message)).toBe(true);
    // The inputs stay, so the rejected values can be corrected in place.
    expect(inputNames(nodes)).toEqual(["credential-access-key-id", "credential-secret-access-key"]);
    expect(hasApproveButton(nodes)).toBe(true);
  });

  it("shows the agent's instructions as its own words, as plain text, between the message and the inputs", () => {
    const instructions = "Open <b>Settings</b> -> [Apps](https://evil.example) and copy the API token.";
    const nodes = renderShell(
      modelWithDetail({ ...MANUAL_DETAIL, manual_credentials: { ...AWS_PROMPT, instructions } }),
    );

    const block = findById(nodes, "permissions-manual-credentials-instructions");
    expect(JSON.stringify(block)).toContain("From the agent");
    // Rendered as text: markup and links stay inert, never trusted HTML.
    expect(JSON.stringify(block)).toContain(JSON.stringify(instructions).slice(1, -1));
    expect(flatten(block).some((node) => node.tag === "<" || node.tag === "a")).toBe(false);
    const position = indexOfId(nodes, "permissions-manual-credentials-instructions");
    expect(position).toBeGreaterThan(indexOfId(nodes, "permissions-manual-credentials-message"));
    expect(position).toBeLessThan(nodes.findIndex((node) => node.tag === "input"));
  });

  it("keeps the agent's instructions up after a rejected attempt", () => {
    const model = modelWithDetail(MANUAL_DETAIL);
    model.manualCredentialsFeedback = {
      prompt: { ...AWS_PROMPT, message: "AWS did not accept those credentials.", instructions: "IAM -> Users" },
      isRejection: true,
      details: "",
    };

    expect(JSON.stringify(findById(renderShell(model), "permissions-manual-credentials-instructions"))).toContain(
      "IAM -> Users",
    );
  });

  it("shows no instructions block when the agent gave none", () => {
    expect(indexOfId(renderShell(modelWithDetail(MANUAL_DETAIL)), "permissions-manual-credentials-instructions")).toBe(
      -1,
    );
  });

  it("offers Close instead of Deny and Approve once a failed approval's request has a verdict", () => {
    let closed = false;
    const model = new InboxModel({ onClose: () => (closed = true) });
    model.detail = MANUAL_DETAIL;
    model.approvalError = { message: "This request was already answered.", details: "HTTP 409" };
    model.isApprovalErrorReportable = false;
    model.isRequestGone = true;

    const nodes = renderShell(model);

    expect(findById(nodes, "permissions-deny-btn")).toBeUndefined();
    expect(hasApproveButton(nodes)).toBe(false);
    const notice = nodes.find((node) => node.tag === ErrorNotice);
    const actions = (notice?.attrs?.actions ?? []) as ErrorAction[];
    expect(actions.map((action) => action.label)).toEqual(["Close"]);
    expect(notice?.attrs?.isBugReportOffered).toBe(false);

    actions[0]?.onclick();
    expect(closed).toBe(true);
  });

  it("addresses a failed approval's bug report to the workspace the request came from", () => {
    const model = modelWithDetail(MANUAL_DETAIL);
    model.cards = [
      {
        id: "evt-a",
        ws_name: "alpha",
        accent: "",
        workspace_agent_id: "agent-alpha",
        refusal_notice: null,
      },
    ];
    model.selectedId = "evt-a";
    model.approvalError = { message: "Could not sign in to AWS.", details: "HTTP 502" };

    const notice = renderShell(model).find((node) => node.tag === ErrorNotice);

    expect(notice?.attrs?.workspaceAgentId).toBe("agent-alpha");
  });

  it("puts what latchkey said about refused credentials behind See details", () => {
    const model = modelWithDetail(MANUAL_DETAIL);
    model.manualCredentialsFeedback = {
      prompt: { ...AWS_PROMPT, message: "Imbue Studio couldn't store those AWS credentials. Check them and approve again." },
      isRejection: true,
      details: "doesn't look like an AWS access key ID",
    };

    const nodes = renderShell(model);

    const notice = findById(nodes, "permissions-manual-credentials-message");
    expect((notice?.attrs?.error as UserFacingError).details).toBe("doesn't look like an AWS access key ID");
  });

  it("scrolls a failure into view, and only a failure", () => {
    // The opening instruction is where the user already is: nothing to scroll.
    expect(hasScrollHooks(renderShell(modelWithDetail(MANUAL_DETAIL)))).toBe(false);

    const rejectedModel = modelWithDetail(MANUAL_DETAIL);
    rejectedModel.manualCredentialsFeedback = {
      prompt: { ...AWS_PROMPT, message: "AWS did not accept those credentials." },
      isRejection: true,
      details: "",
    };
    expect(hasScrollHooks(renderShell(rejectedModel))).toBe(true);

    // An outright failure has its own notice, below the buttons.
    const failedModel = modelWithDetail({ ...MANUAL_DETAIL, manual_credentials: null });
    failedModel.approvalError = { message: "Sign-in did not complete", details: "" };
    const nodes = renderShell(failedModel);
    const errorBox = findById(nodes, "permissions-error");
    expect(typeof errorBox?.attrs?.oncreate).toBe("function");
    expect(flatten(errorBox?.children)[0]?.tag).toBe(ErrorNotice);
  });
});

describe("PermissionsShell sign-in cancel", () => {
  const CANCEL_ID = "permissions-cancel-sign-in-btn";
  const SIGN_IN_ROUTE = machineRoute("agent-alpha", "credentials/sign-in");
  const CANCEL_ROUTE = machineRoute("agent-alpha", "credentials/sign-in/cancel");

  /** The ids of the action row's buttons, left to right. */
  function actionRowButtonIds(nodes: ElementVnode[]): unknown[] {
    const row = nodes.find((node) => classesOf(node).includes("justify-end"));
    return flatten(row?.children)
      .map((node) => node.attrs?.id)
      .filter((id) => typeof id === "string");
  }

  it("offers no Cancel while no sign-in runs, an approval under way included", () => {
    const model = modelWithDetail({ ...MANUAL_DETAIL, manual_credentials: null });
    expect(actionRowButtonIds(renderShell(model))).toEqual(["permissions-deny-btn", "permissions-approve-btn"]);

    model.isApproveBusy = true;
    expect(findById(renderShell(model), CANCEL_ID)).toBeUndefined();
  });

  it("offers Cancel left of Deny, as the quiet button, while a sign-in runs", () => {
    const model = modelWithDetail({ ...MANUAL_DETAIL, manual_credentials: null });
    model.isSignInRunning = true;

    const nodes = renderShell(model);

    expect(actionRowButtonIds(nodes)).toEqual([CANCEL_ID, "permissions-deny-btn", "permissions-approve-btn"]);
    const cancel = findById(nodes, CANCEL_ID);
    expect(cancel?.attrs?.variant).toBe("ghost");
    expect(cancel?.children).toEqual(["Cancel"]);
  });

  /** A first connection to Slack whose Approve has opened the browser: the
   * sign-in answers only once it is cancelled, as the backend's does. */
  async function approveUntilSignIn(): Promise<{
    model: InboxModel;
    sent: SentRequest[];
    approval: Promise<void>;
  }> {
    let endSignIn: (response: Response) => void = () => undefined;
    const signIn = new Promise<Response>((resolve) => {
      endSignIn = resolve;
    });
    const { platform, sent } = inboxBackend(
      { requests: [slackRequest()], snapshot: slackSnapshot({ accounts: [] }) },
      (request) => {
        if (request.path === SIGN_IN_ROUTE) return signIn;
        if (request.path === CANCEL_ROUTE)
          endSignIn(jsonResponse({ code: "SIGN_IN_CANCELLED", error: "The sign-in was cancelled.", detail: null }, 409));
        return null;
      },
    );
    const model = new InboxModel({ platform });
    await model.loadList();
    await model.select("evt-a");
    await settle();
    const approval = model.approve();
    await settle();
    return { model, sent, approval };
  }

  it("shows Cancel once Approve has opened the sign-in, and pressing it sends the cancel", async () => {
    const { model, sent, approval } = await approveUntilSignIn();
    expect(model.isSignInRunning).toBe(true);
    const cancel = findById(renderShell(model), CANCEL_ID);
    expect(cancel, "Cancel is offered while the browser sign-in is awaited").toBeDefined();

    (cancel?.attrs?.onclick as () => void)();
    await approval;

    expect(sent.filter((request) => request.path === CANCEL_ROUTE)).toEqual([
      { path: CANCEL_ROUTE, method: "POST", body: {}, isKeptAlive: false },
    ]);
    // The sign-in was all the approval had sent: nothing was granted, and the
    // request has no verdict.
    expect(writesOf(sent).map((request) => request.path)).toEqual([SIGN_IN_ROUTE, CANCEL_ROUTE]);
    // A sign-in the user ended is no failure: the dialog is back as it was.
    const nodes = renderShell(model);
    expect(findById(nodes, CANCEL_ID)).toBeUndefined();
    expect(findById(nodes, "permissions-error")).toBeUndefined();
    expect(findById(nodes, "permissions-progress")).toBeUndefined();
    expect(findById(nodes, "permissions-approve-btn")?.attrs?.disabled).toBe(false);
  });
});
