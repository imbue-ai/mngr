// Predefined (catalog-backed) permission dialog: the account dropdown, a
// plain-English summary of what approving grants, and -- behind "Adjust" --
// the full editor with one switch per offered permission, grouped by area
// (port of LatchkeyPredefinedPermission.jinja). A request for GitHub ends on
// an "Advanced" section, shut until it is opened, that offers the sign-in
// through the Imbue Studio GitHub app.
//
// Rows render the labels the server derived; a detent schema name is only ever
// a checkbox value, never visible text.

import m from "mithril";
import { describeCredentialInputs } from "../../../machine/credentialsForm";
import type {
  PermissionGrantGroup,
  PermissionGrantRow,
} from "../../../machine/views";
import type {
  InboxModel,
  PredefinedPermissionDetail as Detail,
} from "../../../models/inbox";
import {
  isOnlyNewAccountOffered,
  isPermissionRowDisabled,
  submittedPermissions,
} from "../../../models/inbox";
import { Collapsible } from "../../components/Collapsible";
import { renderExperimentalConnectorRisk } from "../../components/ConnectorRisk";
import { Select } from "../../components/FormControls";
import { renderGithubAppNote } from "../../components/GithubAppNote";
import { Spinner } from "../../components/Spinner";
import { Icon16 } from "../../components/Icon";
import { renderImplicitPermissionsHint } from "../../components/ImplicitPermissionsHint";
import { serviceMark } from "../../components/ServiceMark";
import { renderSwitch } from "../../components/Switch";
import { PermissionsShell } from "./PermissionsShell";
import { renderProxySection } from "./ProxySection";

export interface PredefinedPermissionDetailAttrs {
  model: InboxModel;
  detail: Detail;
}

/** A bare text link. Not a Button: the mockup's Adjust and Back sit in the
 * text column at helper size, which every Button size overrides. */
const TEXT_LINK_CLASS = "type-helper text-accent hover:underline cursor-pointer";

/** The rows the summary lists: exactly what Approve would submit right now,
 * so a wildcard selection never reads as "and these specific ones too". */
function summaryRows(
  detail: Detail,
  checked: ReadonlySet<string>,
): PermissionGrantRow[] {
  const submitted = new Set(
    submittedPermissions(checked, detail.wildcard_permission),
  );
  return detail.permission_groups.flatMap((group) =>
    group.rows.filter((row) => submitted.has(row.permission)),
  );
}

/** The account the grant rides on -- shown whenever there is one to name.
 * Gated on the payload, never on the selection: choosing "Add account" must
 * not take the dropdown away, or there would be no way back to a real one.
 *
 * The dialog has two shapes, not three. Nothing signed in yet: no picker at
 * all, and Approve says "Sign in & approve" so the browser hop is not a
 * surprise. Anything signed in: the picker, with the account the grant will
 * ride on already selected and "Add account" last -- including when there
 * is only one, where naming it is what stops a service the user holds several
 * accounts on from reading as ambiguous. One control that always says which
 * account beats several arrangements the user has to tell apart. */
function accountPicker(model: InboxModel, detail: Detail): m.Children {
  if (isOnlyNewAccountOffered(detail)) return null;
  return m("div", { id: "permissions-account", class: "flex flex-col gap-1.5" }, [
    m("h3", { class: "type-section text-tertiary" }, "Account"),
    m("div", { class: "flex items-center gap-2" }, [
      m(
        Select,
        {
          name: "account",
          "aria-label": "Account",
          width: "w-[280px] max-w-full",
          value: model.selectedAccount,
          onchange: (event: Event) => {
            model.selectedAccount = (event.target as HTMLSelectElement).value;
          },
        },
        // The dialog's order, so the new-account sentinel is naturally last. An
        // <option> carries one text style, so a hint rides in parentheses.
        detail.account_choices.map((choice) =>
          m(
            "option",
            { value: choice.value },
            choice.hint ? `${choice.label} (${choice.hint})` : choice.label,
          ),
        ),
      ),
      // The stored accounts are offered as they are while the machine is
      // asked whether each still works; Approve waits for the answer.
      model.isAccountCheckRunning
        ? m(
            "span",
            { id: "permissions-account-check", class: "inline-flex", "aria-label": "Checking this account" },
            m(Spinner, { size: "sm" }),
          )
        : null,
    ]),
  ]);
}

function summaryView(model: InboxModel, detail: Detail): m.Children {
  const rows = summaryRows(detail, model.checkedPermissions);
  const adjustLink = m(
    "button",
    {
      type: "button",
      id: "permissions-adjust-link",
      // Indented to the text column: 14px check glyph + the 8px gap.
      class: "mt-2 ml-6 " + TEXT_LINK_CLASS,
      onclick: () => model.showPermissionEditor(),
    },
    "Adjust",
  );
  return m("div", { id: "permissions-simple-view" }, [
    m("div", { class: "flex items-center gap-1.5" }, [
      m(
        "h3",
        { class: "type-section text-tertiary" },
        "Approving will let the agent",
      ),
      renderImplicitPermissionsHint(detail.implicit_note),
    ]),
    rows.length === 0
      ? m("p", { id: "permissions-empty-summary", class: "mt-2 type-body text-secondary" }, [
          "Nothing yet — use ",
          m("span", { class: "font-semibold" }, "Adjust"),
          " to choose what to grant.",
        ])
      : m(
          "ul",
          { class: "mt-2 flex flex-col gap-2" },
          rows.map((row) =>
            m("li", { class: "flex items-start gap-2" }, [
              m(Icon16, {
                name: "check",
                size: "sm",
                extra: "shrink-0 text-success mt-0.5",
              }),
              m("span", { class: "min-w-0" }, [
                m(
                  "span",
                  { class: "block type-body text-primary font-semibold" },
                  row.label,
                ),
                row.description
                  ? m(
                      "span",
                      { class: "block type-helper text-secondary" },
                      row.description,
                    )
                  : null,
              ]),
            ]),
          ),
        ),
    adjustLink,
  ]);
}

function editorRow(
  model: InboxModel,
  detail: Detail,
  row: PermissionGrantRow,
): m.Children {
  const checked = model.checkedPermissions;
  const isDisabled = isPermissionRowDisabled(
    row.permission,
    detail.wildcard_permission,
    checked,
  );
  return m(
    "label",
    {
      class: `perm-row flex items-center justify-between gap-4 py-1.5 ${isDisabled ? "opacity-50" : "cursor-pointer"}`,
    },
    [
      m("span", { class: "min-w-0" }, [
        m(
          "span",
          {
            class: row.is_wildcard
              ? "type-body text-warning"
              : "type-body text-primary",
          },
          row.label,
        ),
        row.description
          ? m(
              "span",
              { class: "block type-helper text-secondary mt-0.5" },
              row.description,
            )
          : null,
      ]),
      renderSwitch({
        isOn: checked.has(row.permission),
        label: row.label,
        isDisabled,
        data: { "data-grant-permission": row.permission },
        onFlip: (isOn) => {
          if (isOn) checked.add(row.permission);
          else checked.delete(row.permission);
        },
      }),
    ],
  );
}

// The catch-all group sits behind a divider so it never reads as one more
// area of the service.
function editorGroup(
  model: InboxModel,
  detail: Detail,
  group: PermissionGrantGroup,
  // The scope's implicit-permissions hint, carried by the first group so it
  // leads the editor the way it leads the summary.
  hint: m.Children,
): m.Children {
  return m(
    "div",
    {
      class: group.is_extras
        ? "flex flex-col gap-1 border-t border-subtle pt-3"
        : "flex flex-col gap-1",
    },
    [
      m("div", { class: "flex items-center gap-1.5" }, [
        m("p", { class: "type-section text-tertiary" }, group.heading),
        hint,
      ]),
      m(
        "div",
        { class: "flex flex-col pr-2" },
        group.rows.map((row) => editorRow(model, detail, row)),
      ),
    ],
  );
}

function editorView(model: InboxModel, detail: Detail): m.Children {
  return m("div", { id: "permissions-editor-view", class: "flex flex-col gap-4" }, [
    m(
      "button",
      {
        type: "button",
        id: "permissions-adjust-back-link",
        class: "self-start inline-flex items-center gap-1 " + TEXT_LINK_CLASS,
        onclick: () => model.hidePermissionEditor(),
      },
      [
        m(Icon16, { name: "chevron-left", size: "sm", extra: "shrink-0" }),
        "Back to agent's picks",
      ],
    ),
    ...detail.permission_groups.map((group, index) =>
      editorGroup(
        model,
        detail,
        group,
        index === 0 ? renderImplicitPermissionsHint(detail.implicit_note) : null,
      ),
    ),
  ]);
}

/** The offer to type instead of signing in, for a service that takes both. A
 * footnote under the buttons: it is about what Approve would do, so it sits
 * with Approve. Only while the sign-in is what Approve does -- once the form is
 * up, the way back sits on the form -- and never while an approval runs. */
function credentialEntryOffer(model: InboxModel, detail: Detail): m.Children {
  if (!model.isManualCredentialEntryOffered() || model.manualCredentialsPrompt() !== null) return null;
  if (model.isApproveBusy || detail.manual_credentials === null) return null;
  const inputs = describeCredentialInputs(detail.manual_credentials.parameters);
  return m("p", { id: "permissions-credential-entry-offer", class: "type-helper text-secondary" }, [
    `Already have ${inputs.nounPhrase}? `,
    m(
      "button",
      {
        type: "button",
        id: "permissions-credential-entry-offer-link",
        class: TEXT_LINK_CLASS,
        onclick: () => model.chooseManualCredentialEntry(),
      },
      `${inputs.verb} ${inputs.pronoun} instead of signing in`,
    ),
  ]);
}

/** The way back to the sign-in once the form is up. Sits right under the form,
 * since the form is what the user is leaving behind. */
function credentialEntrySwitch(model: InboxModel): m.Children {
  if (!model.isManualCredentialEntryOffered() || model.manualCredentialsPrompt() === null) return null;
  return m(
    "p",
    { id: "permissions-credential-entry-switch", class: "type-helper text-secondary" },
    m(
      "button",
      {
        type: "button",
        id: "permissions-credential-entry-switch-link",
        class: TEXT_LINK_CLASS,
        onclick: () => model.chooseBrowserSignIn(),
      },
      "Sign in through the browser instead",
    ),
  );
}

const GITHUB_APP_SWITCH_LABEL = "Sign in with the Imbue Studio GitHub app";
const GITHUB_APP_NOTE_ID = "permissions-github-app-note";

/** The other way to sign in to GitHub, at the foot of the dialog and shut
 * until it is opened: creating a token is what most people want, and the app
 * is for someone who wants to choose what the connection reaches. Only while
 * a sign-in is what Approve does. A choice of the app is never out of sight,
 * so the section stays open while the switch is on; and a flip of the switch
 * records the section as open, so turning the app off does not take the
 * switch away from under the hand that turned it. */
function githubAppSection(model: InboxModel, isOpen: boolean, setOpen: (isOpen: boolean) => void): m.Children {
  if (!model.isGithubAppOffered()) return null;
  const isChosen = model.isGithubAppSignInPending();
  const isShownOpen = isOpen || isChosen;
  return m(
    Collapsible,
    {
      id: "permissions-advanced",
      isOpen: isShownOpen,
      onToggle: () => setOpen(!isShownOpen),
      extra: "flex flex-col text-left",
      triggerExtra:
        "self-start inline-flex items-center gap-1 border-0 bg-transparent p-0 " +
        "type-helper text-secondary hover:text-primary",
      panelExtra: "mt-2 flex items-start justify-between gap-4",
      summary: "Advanced",
    },
    [
      m("div", { class: "min-w-0" }, [
        m("p", { class: "type-body text-primary" }, GITHUB_APP_SWITCH_LABEL),
        renderGithubAppNote({ id: GITHUB_APP_NOTE_ID, extra: "mt-0.5" }),
      ]),
      renderSwitch({
        id: "permissions-github-app-switch",
        isOn: isChosen,
        label: GITHUB_APP_SWITCH_LABEL,
        describedBy: GITHUB_APP_NOTE_ID,
        isDisabled: model.isApproveBusy,
        onFlip: (isOn) => {
          setOpen(true);
          model.chooseGithubApp(isOn);
        },
      }),
    ],
  );
}

/** What sits under the buttons: the offer to type a token in, then the
 * Advanced section. Null when the dialog has neither. */
function footer(model: InboxModel, detail: Detail, advanced: m.Children): m.Children {
  const parts = [credentialEntryOffer(model, detail), advanced].filter((part) => part !== null);
  return parts.length === 0 ? null : parts;
}

export function PredefinedPermissionDetailView(): m.Component<PredefinedPermissionDetailAttrs> {
  // The request the experimental connector warning, and the Advanced
  // section, were opened on. RequestDetail mounts this view unkeyed, so one
  // instance serves every predefined request the user moves between; what was
  // opened on one must not render open on the next.
  let openRiskRequestId: string | null = null;
  let openAdvancedRequestId: string | null = null;
  return {
    view(vnode) {
      const { model, detail } = vnode.attrs;
      const isRiskOpen = openRiskRequestId === detail.request_id;
      const isAdvancedOpen = openAdvancedRequestId === detail.request_id;
      return m(PermissionsShell, {
        model,
        headerLabel: detail.display_name,
        mark: serviceMark(
          detail.service_name,
          "w-[18px] h-[18px]",
          "brand",
          m(Icon16, { name: "key", extra: "text-primary" }),
        ),
        headerNotice: detail.is_experimental
          ? renderExperimentalConnectorRisk({
              id: "permissions-experimental-risk",
              sentence: "This is an experimental connector. Use at your own risk.",
              isOpen: isRiskOpen,
              onToggle: () => {
                openRiskRequestId = isRiskOpen ? null : detail.request_id;
              },
            })
          : null,
        rationale: detail.rationale,
        account: accountPicker(model, detail),
        credentialEntrySwitch: credentialEntrySwitch(model),
        // Says what approving will do, so the browser hop is not a surprise
        // (and for AWS and the like never contradicts the credential form
        // right below the button).
        approveLabel: model.isBrowserSignInPending() ? "Sign in & approve" : "Approve",
        ...(model.isOnceOffered()
          ? { onceLabel: model.isBrowserSignInPending() ? "Sign in & allow once" : "Allow once" }
          : {}),
        // Read off the live selection, like the label, so credentials typed
        // in instead of a sign-in never get a browser promised.
        progressLabel: model.isBrowserSignInPending()
          ? `Opening a browser window for you to sign in to ${detail.display_name}…`
          : "Granting permission...",
        body: [
          model.isPermissionEditorShown ? editorView(model, detail) : summaryView(model, detail),
          renderProxySection(model, detail.proxy, detail.display_name),
        ],
        footer: footer(
          model,
          detail,
          githubAppSection(model, isAdvancedOpen, (isOpen) => {
            openAdvancedRequestId = isOpen ? detail.request_id : null;
          }),
        ),
      });
    },
  };
}
