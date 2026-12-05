// The providers in Settings (specs/account-settings-and-providers): where
// workspaces can run. An account's Imbue Cloud and the connections it owns are
// on the Account tab; this computer's own providers, and the connections kept
// on this computer alone, are under Studio > This computer, the same in every
// window.

import m from "mithril";
import { getAppContext } from "../../../app-context";
import type { UiConnectionEntry, UiProviderEntry } from "../../../generated/ui";
import type { CreateFormDefaults } from "../../../models/create";
import { connectionBackendOptionFor, fetchCreateFormDefaults } from "../../../models/create";
import { showErrorDialog, titledError } from "../../../models/errorDialog";
import type { ErrorAction } from "../../../models/errors";
import { errorFromException, errorFromResponse, fallbackErrorSentence } from "../../../models/errors";
import { ConnectionPasswordModel } from "../../../models/masterPassword";
import type { ConnectionOwnerOption, RowProblem, StatusChip } from "../../../models/providers";
import {
  LOCAL_ACCOUNT_LABEL,
  LOCAL_PROFILE_USER_ID,
  connectionOwnerNeedFor,
  connectionRemovalDialog,
  connectionRowProblemFor,
  connectionStatusChipFor,
  editControlFor,
  providerRowProblemFor,
  providerStatusChipFor,
  removeControlFor,
} from "../../../models/providers";
import { askComputer } from "../../../platform/adapter";
import { getPlatform } from "../../../platform/current";
import { Button } from "../../components/Button";
import { Card } from "../../components/Card";
import { ErrorNotice, updateAppActions } from "../../components/ErrorDisplay";
import {
  CloudAccountsModal,
  CloudAccountsModalState,
  fetchLocalProfiles,
  redrawingLocalProfilesLoader,
} from "../create/CloudAccountsModal";
import { ConnectionPasswordDialog } from "./ConnectionPasswordDialog";

const BADGE_CLASS = "inline-flex items-center px-1.5 py-0.5 rounded-md type-helper font-semibold";

function badgeClassForTone(tone: StatusChip["tone"]): string {
  switch (tone) {
    case "ok":
      return "bg-success/15 text-success";
    case "error":
      return "bg-important/15 text-important";
    case "warn":
      return "bg-warning/15 text-warning";
    case "muted":
      return "bg-fill-subtle text-secondary";
  }
}

function statusChipBadge(chip: StatusChip): m.Children {
  return m("span", { class: `${BADGE_CLASS} ${badgeClassForTone(chip.tone)}` }, chip.label);
}

/** A row: its one-line header (name, chip, controls), and under it, across the
 * card's width, what the row's problem is with the raw error behind See
 * details. A failed check offers a report; a login to set up is the user's
 * step, confirmed by the notice's own Check again. */
function providersRow(
  rowAttrs: Record<string, string>,
  header: m.Children[],
  problem: RowProblem | null,
  problemId: string,
  problemActions: ErrorAction[] = [],
): m.Children {
  return m(Card, { padding: "tight", ...rowAttrs }, [
    m("div", { class: "flex items-center gap-1.5" }, header),
    problem === null
      ? null
      : m(ErrorNotice, {
          id: problemId,
          error: problem,
          tone: problem.isFailedCheck ? "error" : "warn",
          isBugReportOffered: problem.isFailedCheck,
          actions: problemActions,
          extra: "mt-1",
        }),
  ]);
}

function providerRow(entry: UiProviderEntry, subject: "account" | "provider"): m.Children {
  return providersRow(
    { "data-provider-name": entry.name },
    [
      m("span", { class: "font-semibold text-primary" }, entry.name),
      entry.backend ? m("span", { class: "type-helper text-secondary" }, entry.backend) : null,
      statusChipBadge(providerStatusChipFor(entry.status)),
    ],
    providerRowProblemFor(entry, subject),
    `provider-problem-${entry.name}`,
  );
}

function sectionHeading(title: string, helper: string, control: m.Children): m.Children {
  return m("div", { class: "flex items-start justify-between gap-3 mb-3" }, [
    m("div", [
      m("h2", { class: "type-heading text-primary mb-1" }, title),
      m("p", { class: "type-helper text-tertiary" }, helper),
    ]),
    control,
  ]);
}

function noConnectionsLine(): m.Children {
  return m("p", { class: "type-helper text-tertiary", "data-no-connections": "true" }, "No connections yet.");
}

/** What the connections of one owner are drawn and changed with: the rows, and
 * the dialog that adds one or replaces one's credentials. */
interface ConnectionControls {
  row(entry: UiConnectionEntry, onEdit: () => void): m.Children;
  openAdd(owner: ConnectionOwnerOption): void;
  openEdit(entry: UiConnectionEntry, owner: ConnectionOwnerOption): void;
  /** The dialog, which offers `owner` alone. */
  dialog(owner: ConnectionOwnerOption): m.Children;
}

/** `isKeptOnThisComputer`: the owner is the local account, whose connections sync nowhere. */
function createConnectionControls(isKeptOnThisComputer: boolean): ConnectionControls {
  const removingInstances = new Set<string>();
  const recheckingInstances = new Set<string>();
  const modal = new CloudAccountsModalState();
  let formDefaults: CreateFormDefaults | null = null;

  /** Run `open` with the create-form defaults the dialog reads its backend and region tables from (fetched on first use). */
  function withFormDefaults(open: (defaults: CreateFormDefaults) => void): void {
    if (formDefaults !== null) {
      open(formDefaults);
      return;
    }
    fetchCreateFormDefaults(null, getAppContext().shell.accountId)
      .then((defaults) => {
        formDefaults = defaults;
        open(defaults);
      })
      .catch((error: unknown) => {
        console.error("Failed to load the connection form defaults", error);
        showErrorDialog(
          titledError(
            "Couldn't open the connection form",
            errorFromException("Couldn't open the connection form", error),
          ),
        );
      });
  }

  /** Re-check a connection after the user fixed it outside the app: bounce discovery and wait for the next frame. */
  function recheck(entry: UiConnectionEntry): void {
    if (recheckingInstances.has(entry.instance)) return;
    recheckingInstances.add(entry.instance);
    void askComputer(getPlatform(), "hasLocalProviders", (computer) =>
      computer.cloudAccounts.recheck(entry.instance),
    ).then((outcome) => {
      recheckingInstances.delete(entry.instance);
      if (!outcome.ok) {
        console.error("Failed to re-check connection", entry.instance, outcome.status, outcome.body);
        showErrorDialog(
          titledError(
            `Couldn't check ${entry.alias} again`,
            errorFromResponse(`Couldn't check ${entry.alias} again`, outcome),
          ),
        );
      }
      m.redraw();
    });
  }

  function remove(entry: UiConnectionEntry): void {
    const isLogin = entry.credential_source === "local_profile";
    const whatIsForgotten = isKeptOnThisComputer
      ? isLogin
        ? "The connection is removed from this computer; the login it uses is untouched."
        : "The stored keys are forgotten on this computer."
      : isLogin
        ? "The connection is removed from every device that syncs this account; the login it uses on each " +
          "device is untouched."
        : "The stored keys are forgotten on every device that syncs this account.";
    const isConfirmed = window.confirm(
      `Remove "${entry.alias}" (${entry.backend_label}) from Imbue Studio? ${whatIsForgotten} ` +
        "Your cloud resources (and anything created outside Imbue Studio) are " +
        "untouched; a workspace created on this connection by an older version of the app, or never linked to " +
        "the account, would disappear from the list for good (adding the connection again makes a new one, " +
        "which does not bring such a workspace back).",
    );
    if (!isConfirmed || removingInstances.has(entry.instance)) return;
    removingInstances.add(entry.instance);
    void askComputer(getPlatform(), "hasLocalProviders", (computer) =>
      computer.cloudAccounts.remove(entry.instance),
    ).then((outcome) => {
      if (!outcome.ok) {
        removingInstances.delete(entry.instance);
        console.error("Failed to remove connection", entry.instance, outcome.status, outcome.body);
        showErrorDialog(connectionRemovalDialog(entry.alias, outcome, updateAppActions()));
      }
      m.redraw();
    });
  }

  return {
    row(entry, onEdit) {
      const removeControl = removeControlFor(entry);
      const editControl = editControlFor(entry);
      const isRemoving = removingInstances.has(entry.instance);
      const isRechecking = recheckingInstances.has(entry.instance);
      const placement = entry.placement.default_region ?? entry.placement.default_zone ?? "";
      return providersRow(
        { "data-connection-instance": entry.instance },
        [
          m("span", { class: "font-semibold text-primary" }, entry.alias),
          m("span", { class: "type-helper text-secondary" }, entry.backend_label),
          placement ? m("span", { class: "type-helper text-tertiary" }, placement) : null,
          m("span", { class: "type-helper text-tertiary", title: entry.instance }, entry.identifier),
          statusChipBadge(connectionStatusChipFor(entry.status)),
          m("span", { class: "flex-1" }),
          m(
            Button,
            {
              variant: "secondary",
              disabled: !editControl.isEnabled || isRemoving,
              title: isRemoving ? "Removing this connection" : editControl.tooltip,
              "data-connection-edit": entry.instance,
              onclick: onEdit,
            },
            "Edit",
          ),
          m(
            Button,
            {
              variant: "secondary",
              disabled: !removeControl.isEnabled || isRemoving,
              title: isRemoving ? "Removing this connection" : removeControl.tooltip,
              "data-connection-remove": entry.instance,
              onclick: () => remove(entry),
            },
            "Remove",
          ),
        ],
        connectionRowProblemFor(entry),
        `connection-problem-${entry.instance}`,
        entry.status === "PROFILE_MISSING" || entry.status === "ERROR"
          ? [
              {
                id: `connection-recheck-${entry.instance}`,
                label: "Check again",
                isBusy: isRechecking,
                isDisabled: isRemoving,
                tooltip: isRemoving
                  ? "Removing this connection"
                  : entry.status === "PROFILE_MISSING"
                    ? "Check again whether the login is set up on this computer"
                    : "Check this connection again",
                onclick: () => recheck(entry),
              },
            ]
          : [],
      );
    },
    openAdd(owner) {
      withFormDefaults((defaults) => {
        // The server lists the backends in its own order; the first is the dialog's opening pick.
        const backend = defaults.connection_backends[0];
        if (backend === undefined) {
          showErrorDialog({
            title: "Couldn't add a connection",
            error: {
              // The form defaults are kept once fetched, so opening the form again finds the same empty list.
              message: fallbackErrorSentence("Imbue Studio couldn't find a cloud provider to add one for", {
                isRetryable: false,
              }),
              details: "The create form's defaults list no connection backends.",
            },
          });
          return;
        }
        modal.openForBackend(backend, owner, defaults.region_selected_by_launch_mode, [owner]);
        m.redraw();
      });
    },
    openEdit(entry, owner) {
      withFormDefaults((defaults) => {
        const backend = connectionBackendOptionFor(defaults.connection_backends, entry.backend);
        if (backend === null) {
          showErrorDialog({
            title: `Couldn't edit ${entry.alias}`,
            error: {
              message:
                `This version of Imbue Studio can't edit ${entry.backend_label} connections. ` +
                "*Update Imbue Studio, then try again.*",
              details: `Unknown connection backend: ${entry.backend}`,
            },
            actions: updateAppActions(),
            isBugReportOffered: false,
          });
          return;
        }
        modal.openForEdit(entry, backend, owner, redrawingLocalProfilesLoader(fetchLocalProfiles));
        m.redraw();
      });
    },
    dialog(owner) {
      return m(CloudAccountsModal, {
        state: modal,
        regionOptionsByBackend: formDefaults?.region_options_by_launch_mode ?? {},
        backends: formDefaults?.connection_backends ?? [],
        ownerOptions: [owner],
        isOwnerFixed: true,
        // The rows are drawn again from the next providers frame (the materializer bounces discovery).
        onAccountAdded: () => m.redraw(),
      });
    },
  };
}

function addConnectionButton(id: string, onclick: () => void): m.Children {
  return m(Button, { id, variant: "secondary", extra: "shrink-0", onclick }, "Add connection");
}

export interface AccountProvidersAttrs {
  /** The signed-in account whose providers these are. */
  accountId: string;
  /** Show Studio > This computer. */
  onShowComputer: () => void;
  /** The account's master password was set or entered from here, or found here to stand otherwise than the
   * providers frame said, which whatever else shows where it stands has yet to hear of. */
  onMasterPasswordChanged: () => void;
}

/** A signed-in account's providers: its Imbue Cloud, and the connections it owns. */
export function AccountProviders(): m.Component<AccountProvidersAttrs> {
  const controls = createConnectionControls(false);
  const password = new ConnectionPasswordModel();

  return {
    view(vnode) {
      const { accountId, onShowComputer, onMasterPasswordChanged } = vnode.attrs;
      const entry = getAppContext().stores.providers.accounts.find((section) => section.user_id === accountId);
      if (entry === undefined) return null;
      const owner: ConnectionOwnerOption = { userId: entry.user_id, label: entry.email || entry.user_id };
      /** Go on with `proceed` once the account can own a connection here: at once
       * when it can, else after its master password was set or entered. */
      const whenOwnerReady = (proceed: () => void): void => {
        const need = connectionOwnerNeedFor(entry);
        if (need === "NONE") {
          proceed();
          return;
        }
        password.ask(
          entry.user_id,
          need,
          () => {
            onMasterPasswordChanged();
            proceed();
          },
          onMasterPasswordChanged,
        );
      };
      return m("section", { id: "account-providers", class: "mt-8", "data-account-section": entry.user_id }, [
        sectionHeading(
          "Providers",
          "Where this account's workspaces can run.",
          addConnectionButton("account-add-connection", () => whenOwnerReady(() => controls.openAdd(owner))),
        ),
        m("div", { class: "flex flex-col gap-1.5" }, [
          entry.imbue_cloud !== null ? providerRow(entry.imbue_cloud, "account") : null,
          entry.connections.map((connection) =>
            // An edit is saved only for an account that can own a connection here, whatever the row's own status:
            // a login-backed row is never locked itself.
            controls.row(connection, () => whenOwnerReady(() => controls.openEdit(connection, owner))),
          ),
        ]),
        entry.connections.length === 0 ? m("div", { class: "mt-1.5" }, noConnectionsLine()) : null,
        m("p", { class: "mt-3 type-helper text-tertiary" }, [
          "This computer's own providers, and connections kept on this computer alone, are in ",
          m(
            "button",
            {
              type: "button",
              id: "account-show-computer",
              class: "underline hover:text-primary cursor-pointer bg-transparent border-0 p-0 text-inherit",
              onclick: onShowComputer,
            },
            "Studio › This computer",
          ),
          ".",
        ]),
        m(ConnectionPasswordDialog, { model: password }),
        controls.dialog(owner),
      ]);
    },
  };
}

/** This computer's providers, the same in every window: the ones that belong
 * to no owner, and the connections of the local account. */
export function ComputerProviders(): m.Component {
  const controls = createConnectionControls(true);
  const owner: ConnectionOwnerOption = { userId: LOCAL_PROFILE_USER_ID, label: LOCAL_ACCOUNT_LABEL };
  return {
    view() {
      const store = getAppContext().stores.providers;
      const local = store.accounts.find((section) => section.user_id === LOCAL_PROFILE_USER_ID);
      if (store.deviceProviders.length === 0 && local === undefined) return null;
      return m("section", { id: "computer-providers", class: "mt-8" }, [
        m("h3", { class: "type-heading text-primary mb-1" }, "Providers"),
        m(
          "p",
          { class: "type-helper text-tertiary mb-3" },
          "Where workspaces can run from this computer, whichever account a window shows.",
        ),
        store.deviceProviders.length > 0
          ? m(
              "div",
              { class: "flex flex-col gap-1.5", "data-account-section": "device" },
              store.deviceProviders.map((entry) => providerRow(entry, "provider")),
            )
          : null,
        local === undefined
          ? null
          : m("div", { class: "mt-6", "data-account-section": LOCAL_PROFILE_USER_ID }, [
              m("div", { class: "flex items-start justify-between gap-3 mb-3" }, [
                m("div", [
                  m("h4", { class: "type-label text-primary mb-1" }, "Connections on this computer only"),
                  m(
                    "p",
                    { class: "type-helper text-tertiary" },
                    "Offered when you create a workspace from any account's window. Their keys never leave this computer.",
                  ),
                ]),
                addConnectionButton("computer-add-connection", () => controls.openAdd(owner)),
              ]),
              local.connections.length > 0
                ? m(
                    "div",
                    { class: "flex flex-col gap-1.5" },
                    local.connections.map((connection) =>
                      controls.row(connection, () => controls.openEdit(connection, owner)),
                    ),
                  )
                : noConnectionsLine(),
            ]),
        controls.dialog(owner),
      ]);
    },
  };
}
