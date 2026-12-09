// Shared chrome for every request-detail dialog: the marked header, the
// Account section, Reason, the credential form (the only way in for a service
// with no browser sign-in, the alternative the user can switch to for one that
// has it), the Deny/Approve row, and the progress / error notices (the SPA
// twin of the Permissions* JinjaX components + the shell's submission states).

import m from "mithril";
import type { InboxModel } from "../../../models/inbox";
import type { ErrorAction } from "../../../models/errors";
import { remedyActions } from "../../components/errorRemedies";
import { Button } from "../../components/Button";
import { ErrorNotice } from "../../components/ErrorDisplay";
import { Spinner } from "../../components/Spinner";

const TEXT_INPUT_CLASS =
  "w-full rounded-md border border-default bg-surface-primary px-2 py-1 type-body text-primary";

/** Bring a just-rendered failure message into view.
 *
 * The dialog scrolls, and the credential form sits above a permission list that
 * can be long, so after clicking Approve the user is often left looking at the
 * buttons with the reason off-screen. Scrolls the message itself, by the least
 * amount that shows it, so the buttons stay as close as they can. Runs at most
 * once per failed approval (the model hands the scroll out a single time), so
 * it never fights the user's own scrolling on later redraws. */
function scrollFailureIntoView(model: InboxModel, vnode: m.VnodeDOM): void {
  if (!model.takePendingFailureScroll()) return;
  (vnode.dom as HTMLElement).scrollIntoView({ behavior: "smooth", block: "nearest" });
}

/** The credential form's heading: the opening instruction, or -- once an
 * attempt has failed -- that attempt's reason, as an error notice with what
 * latchkey said about it behind See details. No Report a bug: fixing the
 * values is the remedy.
 *
 * A failure also carries the scroll-into-view hooks, on a plain wrapper because
 * that is what mithril's typings accept lifecycle hooks on. */
function manualCredentialsMessage(model: InboxModel, message: string): m.Children {
  const id = "permissions-manual-credentials-message";
  if (!model.isManualCredentialsFailureShown()) {
    return m("p", { id, role: "alert", class: "type-body text-secondary" }, message);
  }
  return m(
    "div",
    {
      oncreate: (vnode: m.VnodeDOM) => scrollFailureIntoView(model, vnode),
      onupdate: (vnode: m.VnodeDOM) => scrollFailureIntoView(model, vnode),
    },
    m(ErrorNotice, {
      id,
      error: { message, details: model.manualCredentialsFeedback?.details ?? "" },
      isBugReportOffered: false,
    }),
  );
}

/** The buttons under a failed approval: Close first once the request has a
 * verdict (nothing can answer it any more), then the remedy its refusal names. */
function approvalErrorActions(model: InboxModel): ErrorAction[] {
  const remedies = remedyActions(model.approvalRemedy);
  if (!model.isRequestGone) return remedies;
  return [{ label: "Close", onclick: () => model.close() }, ...remedies];
}

/** One labeled input per value the service's credential command needs, plus the
 * account name when a new account has to be named. The command itself is never
 * shown: Imbue Studio runs it, so it is not something the user has to know about. */
function manualCredentialsForm(model: InboxModel): m.Children {
  const prompt = model.manualCredentialsPrompt();
  if (prompt === null) return null;
  // Nothing to fill in: the message is the whole thing.
  if (prompt.parameters.length === 0) {
    return m("div", { id: "permissions-manual-credentials" }, manualCredentialsMessage(model, prompt.message));
  }
  return m(
    "div",
    {
      id: "permissions-manual-credentials",
      class: "rounded-md border border-default bg-fill-subtle p-3 flex flex-col gap-2",
    },
    [
      manualCredentialsMessage(model, prompt.message),
      prompt.instructions
        ? m("div", { id: "permissions-manual-credentials-instructions" }, [
            m("h3", { class: "type-section text-tertiary" }, "From the agent"),
            m("p", { class: "mt-1 type-body text-primary whitespace-pre-line" }, prompt.instructions),
          ])
        : null,
      ...prompt.parameters.map((parameter) =>
        m("label", { class: "flex flex-col gap-1" }, [
          m("span", { class: "type-label text-secondary" }, parameter.label),
          m("input", {
            type: "text",
            name: `credential-${parameter.name}`,
            class: TEXT_INPUT_CLASS,
            autocomplete: "off",
            spellcheck: false,
            value: model.manualCredentialValues[parameter.name] ?? "",
            oninput: (event: Event) => {
              model.manualCredentialValues[parameter.name] = (event.target as HTMLInputElement).value;
            },
          }),
        ]),
      ),
      model.isManualAccountNameNeeded()
        ? m("label", { class: "flex flex-col gap-1" }, [
            m("span", { class: "type-label text-secondary" }, "Account name"),
            m("input", {
              type: "text",
              name: "account_name",
              class: TEXT_INPUT_CLASS,
              autocomplete: "off",
              spellcheck: false,
              value: model.manualAccountName,
              oninput: (event: Event) => {
                model.manualAccountName = (event.target as HTMLInputElement).value;
              },
            }),
            m("span", { class: "type-helper text-tertiary" }, "How this account is labelled in Imbue Studio."),
          ])
        : null,
    ],
  );
}

export interface PermissionsShellAttrs {
  model: InboxModel;
  headerLabel: string;
  /** Shown on hover over the header. The header is one line and gets cut
   * short, so a kind whose label can run long (a file path) hands over the
   * whole thing here. */
  headerTooltip?: string;
  /** Glyph for the header's 32px square: the service's brand mark, or the
   * category fallback for the kinds that name no service. */
  mark: m.Children;
  /** A caution about the thing being asked for as a whole, right under the
   * header that names it. */
  headerNotice?: m.Children;
  rationale: string;
  /** The account the grant rides on; null when nothing is signed in yet. */
  account?: m.Children;
  /** The way to the other way of connecting, for a kind whose service can
   * both sign in through a browser and take typed credentials. Sits right
   * under the credential form, where the choice it changes is. */
  credentialEntrySwitch?: m.Children;
  /** What sits under the buttons, behind a hairline and aligned with them:
   * what Approve could do instead (a service that would also take a pasted
   * token, or sign in another way). */
  footer?: m.Children;
  /** Approve's wording, when the kind wants to say what approving will do
   * (a first connection signs in before it grants). Defaults to "Approve". */
  approveLabel?: string;
  /** The wording of the quieter answer beside Approve, which grants for one
   * request and leaves the standing permissions as they are. Absent for a
   * dialog that does not offer it. */
  onceLabel?: string;
  /** Notice shown while an approval is running (kind-specific copy). */
  progressLabel: string;
  body: m.Children;
}

export function PermissionsShell(): m.Component<PermissionsShellAttrs> {
  return {
    view(vnode) {
      const {
        model,
        headerLabel,
        headerTooltip,
        mark,
        headerNotice,
        rationale,
        account,
        credentialEntrySwitch,
        progressLabel,
        body,
        footer,
        onceLabel,
      } = vnode.attrs;
      const approveLabel = vnode.attrs.approveLabel ?? "Approve";
      // A credential form with no inputs is a dead end (Imbue Studio cannot work out
      // what to ask for), so Approve goes away entirely.
      const manualPrompt = model.manualCredentialsPrompt();
      const isApproveHidden = manualPrompt !== null && manualPrompt.parameters.length === 0;
      // The busy wording goes on the answer that is running, so an approval
      // for one request never reads as the standing one.
      const isOnceRunning = model.isOnceApprovalRunning();
      return m("div", { class: "flex flex-col gap-4" }, [
        // The asking machine is named in the popup's eyebrow, so the header is
        // just the marked square and what is being asked for.
        m("div", { class: "flex items-center gap-2" }, [
          m(
            "span",
            {
              id: "permissions-header-mark",
              class: "flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-fill-subtle",
            },
            mark,
          ),
          m(
            "h2",
            {
              class: "min-w-0 flex-1 truncate type-heading-lg text-primary",
              ...(headerTooltip === undefined ? {} : { "data-tooltip": headerTooltip }),
            },
            headerLabel,
          ),
        ]),
        headerNotice ?? null,
        account ?? null,
        rationale
          ? m("div", { id: "permissions-reason" }, [
              m("h3", { class: "type-section text-tertiary" }, "Reason"),
              m("p", { class: "mt-1 type-body text-primary" }, rationale),
            ])
          : null,
        // The credential form comes next: it is what the user has to act on.
        manualCredentialsForm(model),
        credentialEntrySwitch ?? null,
        body,
        // Right-aligned, Deny then Approve, each in its answer's color, with
        // the once-only answer before them in a neutral fill. Gone with the
        // request: once it has left the pending set nothing answers it.
        model.isRequestGone ? null : m("div", { class: "flex items-center justify-end gap-2" }, [
          // A sign-in the user gave up on is ended from here: the browser it
          // waits on may be long gone, and the approval waits for as long as
          // the sign-in does.
          model.isSignInRunning
            ? m(
                Button,
                { variant: "ghost", id: "permissions-cancel-sign-in-btn", onclick: () => void model.cancelSignIn() },
                "Cancel",
              )
            : null,
          isApproveHidden || onceLabel === undefined
            ? null
            : m(
                Button,
                {
                  variant: "soft",
                  id: "permissions-approve-once-btn",
                  disabled: !model.isApproveAllowed(),
                  onclick: () => void model.approveOnce(),
                },
                isOnceRunning ? [m(Spinner, { size: "sm", extra: "mr-1.5" }), "Allowing…"] : onceLabel,
              ),
          m(
            Button,
            {
              variant: "danger",
              id: "permissions-deny-btn",
              disabled: model.isApproveBusy,
              onclick: () => model.deny(),
            },
            "Deny",
          ),
          isApproveHidden
            ? null
            : m(
                Button,
                {
                  variant: "success",
                  id: "permissions-approve-btn",
                  disabled: !model.isApproveAllowed(),
                  onclick: () => void model.approve(),
                },
                model.isApproveBusy && !isOnceRunning
                  ? [m(Spinner, { size: "sm", tone: "inverse", extra: "mr-1.5" }), "Approving…"]
                  : approveLabel,
              ),
        ]),
        model.isProgressShown
          ? m(
              "div",
              { id: "permissions-progress", class: "rounded-md border border-default bg-fill-subtle p-3 type-body text-secondary" },
              progressLabel,
            )
          : null,
        model.approvalError !== null
          ? m(
              "div",
              {
                id: "permissions-error",
                oncreate: (errorVnode: m.VnodeDOM) => scrollFailureIntoView(model, errorVnode),
                onupdate: (errorVnode: m.VnodeDOM) => scrollFailureIntoView(model, errorVnode),
              },
              m(ErrorNotice, {
                id: "permissions-error-notice",
                error: model.approvalError,
                actions: approvalErrorActions(model),
                isBugReportOffered: model.isApprovalErrorReportable,
                // The popup can show a request from a workspace other than the
                // one it floats over; the report is about the request's.
                workspaceAgentId: model.workspaceAgentIdOf(model.selectedId),
              }),
            )
          : null,
        footer === null || footer === undefined
          ? null
          : m(
              "div",
              { id: "permissions-footer", class: "border-t border-subtle pt-3 flex flex-col gap-2 text-right" },
              footer,
            ),
      ]);
    },
  };
}
