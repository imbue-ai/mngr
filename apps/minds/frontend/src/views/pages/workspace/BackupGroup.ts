// The Backup group inside Workspace settings: the workspace's own account of
// its backups (where they go, how their setup stands, how its runs stand, and
// whether another backup task is running), that they can be restored from
// this computer only where that is so, "Back up now" and how often backups
// run, the five most recent (with Download, Restore where the platform
// restores, and a link to the full history at /workspace/<id>/backups), where
// the backups are stored, and, where this computer checks the backup service,
// the verification toggle and the one idempotent "Update backup software"
// converge every reported problem points at.
//
// Turning backups on for a workspace that is not on Imbue Cloud, under an
// account with no master password, first asks whether to set one: the
// question a create with backups raises (specs/master-password/spec.md,
// section 5.11), asked here of backups that are turned on later.
//
// The three actions run as tracked operations reported through the shared
// operation strip, which reattaches to one already running -- including one
// started from the backup-history page.

import m from "mithril";
import { getAppContext } from "../../../app-context";
import { getPlatform } from "../../../platform/current";
import { BackupsQuestionDialog } from "../../components/BackupsQuestionDialog";
import { Button } from "../../components/Button";
import { Card } from "../../components/Card";
import {
  ErrorNotice,
  restartAppActions,
  updateAppActions,
} from "../../components/ErrorDisplay";
import { FormLabel, Select, Textarea } from "../../components/FormControls";
import { SectionHeader } from "../../components/Layout";
import { Notice } from "../../components/Notice";
import { Spinner } from "../../components/Spinner";
import { routeLinkAttrs } from "../../components/route-link";
import {
  type ShownError,
  variantBesideErrors,
} from "../../components/variantBesideErrors";
import type { AskAgentModel } from "../../../models/assistChat";
import type { ErrorAction } from "../../../models/errors";
import { isRecreationRequired } from "../../../models/updates";
import {
  BACKUP_SETTINGS_RECENT_LIMIT,
  BackupOperationController,
  BackupSettingsModel,
  type BackupSnapshot,
  backupHistoryLoadError,
  browserLifecycleDeps,
  formatRelativeAgo,
} from "../../../models/backups";
import {
  backupDestinationSentence,
  backupRunsProblem,
  backupSetupProblem,
  backupTaskSentence,
  isBackedUpToImbueCloud,
  isBackupSetupUnderWay,
} from "../../../models/backupState";
import { BACKUP_WORKSPACE_UNREACHED_CODE } from "../../../platform/workspace/backups";
import { NEEDS_DESKTOP_UPDATE_CODE } from "../../../platform/workspace/refusals";
import {
  BackupsQuestionModel,
  OWN_STORAGE_MASTER_PASSWORD_LINK_LABEL,
  OWN_STORAGE_NEEDS_MASTER_PASSWORD_SENTENCE,
  RESTORABLE_ELSEWHERE_LINK_LABEL,
  RESTORABLE_HERE_ONLY_SENTENCE,
} from "../../../models/masterPassword";
import {
  OperationStrip,
  operationStripErrors,
  serviceConfigHelpModel,
} from "../lifecycle/OperationStrip";
import { RestoreDialog } from "../lifecycle/RestoreDialog";
import {
  RESTORE_ELSEWHERE_LINE,
  SnapshotTable,
} from "../lifecycle/SnapshotTable";
import { rememberSettingsPlace } from "../settings/settings-route";

/** The sentence the problems notice leads with. */
const PROBLEMS_FOUND_SENTENCE =
  "The backup check found problems with this workspace's backups.";

/** What a platform that reads a workspace's backups only from the workspace
 * says of one that did not answer, in place of everything it would draw. */
export const WORKSPACE_NOT_ANSWERING_LINE =
  "Start this workspace to see or change its backups.";

/** How often backups run, as the page offers it. */
const INTERVAL_CHOICES: ReadonlyArray<{ seconds: number; label: string }> = [
  { seconds: 3600, label: "Every hour" },
  { seconds: 21600, label: "Every 6 hours" },
  { seconds: 86400, label: "Every day" },
];

/** Why a backup action is held while another backup task runs. */
const BACKUP_TASK_RUNNING =
  "Wait for the backup task on this workspace to finish.";

export interface BackupGroupAttrs {
  agentId: string;
}

interface BackupGroupState {
  model: BackupSettingsModel;
  controller: BackupOperationController;
  /** The question turning backups on raises of the workspace's account. */
  backupsQuestion: BackupsQuestionModel;
  serviceConfigHelp: AskAgentModel;
  /** The storage form, collapsed until asked for: moving where backups go is
   * the rare path, and an always-open destination picker invites a misclick. */
  isStorageFormOpen: boolean;
  storageProvider: string;
  /** Whether the user picked a destination in the form since it was opened. */
  isStorageProviderPicked: boolean;
  storageApiKeyEnv: string;
  pendingRestoreSnapshot: BackupSnapshot | null;
  /** Whether the group was taken off the page. */
  isRemoved: boolean;
}

/** Whether this machine is too old to be given the current backup service.
 * The server refuses the update for the same reason; offering a button that
 * can only be refused is worse than not offering it. */
function isTooOldForUpdate(agentId: string): boolean {
  return isRecreationRequired(getAppContext().stores.updates.forAgent(agentId));
}

function loadBackups(model: BackupSettingsModel): void {
  void model.load();
}

function buildState(agentId: string): BackupGroupState {
  const deps = browserLifecycleDeps(() => m.redraw());
  const model = new BackupSettingsModel(agentId, deps);
  const controller = new BackupOperationController(agentId, deps);
  controller.onSuccess = () => void model.load();
  return {
    model,
    controller,
    backupsQuestion: new BackupsQuestionModel(),
    serviceConfigHelp: serviceConfigHelpModel(),
    isStorageFormOpen: false,
    storageProvider: "IMBUE_CLOUD",
    isStorageProviderPicked: false,
    storageApiKeyEnv: "",
    pendingRestoreSnapshot: null,
    isRemoved: false,
  };
}

export function BackupGroup(): m.Component<BackupGroupAttrs, BackupGroupState> {
  return {
    oninit(vnode) {
      Object.assign(vnode.state, buildState(vnode.attrs.agentId));
      void vnode.state.controller.reattach();
      loadBackups(vnode.state.model);
    },
    onremove(vnode) {
      vnode.state.isRemoved = true;
      vnode.state.model.stop();
      vnode.state.controller.stop();
    },
    // A redraw follows every new reading of the workspace.
    onupdate(vnode) {
      vnode.state.model.followRuns();
      vnode.state.model.followSettings();
    },
    view(vnode) {
      const { agentId } = vnode.attrs;
      // A route change between machines preserves this component instance, so
      // the models are swapped by hand rather than trusting oninit.
      if (vnode.state.model.agentId !== agentId) {
        vnode.state.model.stop();
        vnode.state.controller.stop();
        Object.assign(vnode.state, buildState(agentId));
        void vnode.state.controller.reattach();
        loadBackups(vnode.state.model);
      }
      const capabilities = getPlatform().capabilities;
      const { model, controller, serviceConfigHelp } = vnode.state;
      const isBusy = controller.isRunning;
      const historyActions = historyErrorActions(model);
      const verificationActions = verificationErrorActions(model, isBusy);
      const problemsActions = problemsErrorActions(model, controller, isBusy);
      // Each error the panel shows, with the sentence it shows: the rule below
      // weighs a neighbour's lead button by what that sentence asks for.
      const shownErrors = [
        historyActions === null
          ? null
          : {
              message: backupHistoryLoadError(model.snapshotsErrorDetail)
                .message,
              actions: historyActions,
            },
        ...Object.values(operationStripErrors(controller, serviceConfigHelp)),
        model.verificationError === null || verificationActions === null
          ? null
          : {
              message: model.verificationError.message,
              actions: verificationActions,
            },
        problemsActions === null
          ? null
          : { message: PROBLEMS_FOUND_SENTENCE, actions: problemsActions },
      ].filter((error): error is ShownError => error !== null);
      // A platform with no restic of its own reads a workspace's backups
      // from the workspace alone. It has nothing to draw of one that did not
      // answer, and of one from before workspaces listed their backups it
      // draws what it could before: where they go, and the switch.
      const isReadFromWorkspaceAlone = !capabilities.hasBackupServiceCheck;
      const isTooOldToList =
        isReadFromWorkspaceAlone &&
        model.listingFailureCode === NEEDS_DESKTOP_UPDATE_CODE;
      const unreadLine =
        isReadFromWorkspaceAlone && !isTooOldToList
          ? unreadWorkspaceLine(model)
          : null;
      if (unreadLine !== null)
        return m("div", { id: "backup-section", class: "max-w-md" }, [
          m(SectionHeader, "Backups"),
          renderBackupState(model, false),
          m(
            "p",
            { id: "backup-unread", class: "type-body text-secondary mb-4" },
            unreadLine,
          ),
        ]);
      return m("div", { id: "backup-section", class: "max-w-md" }, [
        m(SectionHeader, "Backups"),
        renderBackupState(model, !isTooOldToList),
        isTooOldToList
          ? m(
              "p",
              { id: "backup-too-old", class: "type-body text-secondary mb-4" },
              model.listingFailure?.message,
            )
          : [
              renderStatus(
                model,
                shownErrors,
                capabilities.hasBackupServiceCheck,
              ),
              renderRestorableHereOnly(model),
              // Imbue Cloud's storage alone keeps and then deletes them.
              isBackedUpToImbueCloud(model.reading)
                ? m(
                    "p",
                    { id: "backup-retention", class: "type-helper text-tertiary mb-4" },
                    capabilities.hasBackupServiceCheck
                      ? "If this workspace is destroyed, its backups are kept for 30 days and can be downloaded from the " +
                          "Recently destroyed workspaces page, then deleted automatically."
                      : "If this workspace is destroyed, its backups are kept for 30 days, then deleted automatically.",
                  )
                : null,
              renderBackupRun(model, isBusy),
              renderRecentBackups(
                vnode,
                historyActions,
                capabilities.hasBackupRestore,
              ),
            ],
        m(OperationStrip, { controller, serviceConfigHelp }),

        m(SectionHeader, "Where your backups are stored"),
        renderStorageForm(vnode, isBusy, capabilities.hasBackupServiceCheck),

        // Both read the check of the workspace's backup service, which this
        // computer runs.
        capabilities.hasBackupServiceCheck
          ? [
              m(SectionHeader, "Backup service verification"),
              renderVerification(model, isBusy, verificationActions),

              m(SectionHeader, "Fix backup problems"),
              renderFixProblems(vnode, isBusy, problemsActions),
            ]
          : null,

        m(BackupsQuestionDialog, { model: vnode.state.backupsQuestion }),
        m(RestoreDialog, {
          snapshot: vnode.state.pendingRestoreSnapshot,
          onCancel: () => {
            vnode.state.pendingRestoreSnapshot = null;
          },
          onConfirm: (snapshot, choices) => {
            vnode.state.pendingRestoreSnapshot = null;
            controller.startRestore(
              snapshot,
              formatRelativeAgo(snapshot.time, Date.now()),
              {
                updateAfter: choices.updateAfter,
              },
            );
          },
        }),
      ]);
    },
  };
}

/** The workspace's own account of its backups, on every platform: where they
 * go, a setup that is under way or that left them not running, and another
 * backup task that is running. Nothing is drawn for a workspace that gives no
 * such account. `isStatusDrawn` is whether the listing's status is drawn
 * beneath, which says the same of backups that are off once this computer's
 * copy of the workspace's credentials has followed the workspace. */
function renderBackupState(
  model: BackupSettingsModel,
  isStatusDrawn: boolean,
): m.Children {
  const reading = model.reading;
  if (reading === null) return null;
  const problem = backupSetupProblem(reading) ?? backupRunsProblem(reading);
  const task = backupTaskSentence(reading);
  const destination = backupDestinationSentence(reading.state);
  const isSaidBelow = isStatusDrawn && model.statusLine === destination;
  return m("div", { id: "backup-state", class: "mb-2" }, [
    isSaidBelow
      ? null
      : m(
          "p",
          { id: "backup-destination", class: "type-body text-secondary mb-1" },
          destination,
        ),
    isBackupSetupUnderWay(reading)
      ? m(
          "p",
          {
            id: "backup-setup-progress",
            class:
              "type-body text-secondary mb-1 inline-flex items-center gap-2",
          },
          [
            m(Spinner, { size: "sm" }),
            m("span", "This workspace is setting up its backups..."),
          ],
        )
      : null,
    task !== null
      ? m(
          "p",
          { id: "backup-task-running", class: "type-body text-secondary mb-1" },
          task,
        )
      : null,
    problem !== null
      ? m(ErrorNotice, {
          id: "backup-setup-problem",
          error: problem.error,
          isBugReportOffered: problem.isBugReportOffered,
          actions: [],
          workspaceAgentId: model.agentId,
        })
      : null,
  ]);
}

/** What the backups are doing and what the service check concluded; a listing
 * or a check that could not be read says so, with one way to read it again.
 * A listing that could not establish the status at all re-reads the check
 * with it; otherwise a missing check verdict has its own Check again, the main
 * button unless another error on the panel leads with one. */
function renderStatus(
  model: BackupSettingsModel,
  shownErrors: readonly ShownError[],
  isCheckDrawn: boolean,
): m.Children {
  const statusError = model.statusError;
  const statusText = [model.statusLine, " ", model.checkLine].join("").trim();
  return [
    statusError !== null
      ? m(ErrorNotice, {
          id: "backup-status-error",
          error: statusError,
          actions: [
            {
              label: "Check again",
              onclick: () => void model.reloadFailedReads(),
            },
          ],
          workspaceAgentId: model.agentId,
        })
      : null,
    statusText
      ? m("p", { class: "type-body text-secondary mb-1" }, statusText)
      : null,
    isCheckDrawn && model.isCheckVerdictMissing && statusError === null
      ? m(
          "div",
          {
            id: "backup-check-missing",
            class: "flex flex-wrap items-center gap-2 mb-1",
          },
          [
            m(
              "span",
              { class: "type-body text-secondary" },
              "Imbue Studio couldn't check this workspace's backups this time.",
            ),
            m(
              Button,
              {
                variant: variantBesideErrors("primary", shownErrors),
                onclick: () => void model.loadCheck(),
              },
              "Check again",
            ),
          ],
        )
      : null,
  ];
}

/** The account the workspace is under; "" for a workspace under none. */
function accountIdOf(agentId: string): string {
  return (
    getAppContext().stores.workspaces.entryByAnyId(agentId)?.account_user_id ??
    ""
  );
}

/** That the workspace's backups can be restored from this computer only, with the way to change that: the
 * card of the workspace's account in Settings, where a master password is set. Nothing for any other workspace. */
function renderRestorableHereOnly(model: BackupSettingsModel): m.Children {
  if (!model.isRestorableFromThisDeviceOnly) return null;
  return m(
    Notice,
    { id: "backup-restorable-here-only", variant: "info", extra: "mb-2" },
    [
      RESTORABLE_HERE_ONLY_SENTENCE,
      " ",
      accountCardLink(
        "backup-set-master-password-link",
        RESTORABLE_ELSEWHERE_LINK_LABEL,
      ),
    ],
  );
}

/** A link to the window's account in Settings, where a master password is
 * set: a workspace's settings are shown in a window of its own account. */
function accountCardLink(id: string, label: string): m.Children {
  return m(
    "a",
    {
      id,
      href: "#",
      class: "underline",
      onclick: (event: MouseEvent) => {
        event.preventDefault();
        rememberSettingsPlace({ tab: "account" });
      },
    },
    label,
  );
}

/** The history error's retry; null when the error isn't on show. */
function historyErrorActions(model: BackupSettingsModel): ErrorAction[] | null {
  if (model.statusError !== null) return null;
  if (model.emptyHistoryMessage === null || !model.isSnapshotsErrored)
    return null;
  return [{ label: "Try again", onclick: () => void model.loadSnapshots() }];
}

/** The codes of a listing a workspace did not answer because it could not
 * be reached. */
const UNREACHED_CODES: ReadonlySet<string> = new Set([
  "WORKSPACE_UNREACHABLE",
  BACKUP_WORKSPACE_UNREACHED_CODE,
]);

/** What a platform that reads backups from the workspace alone says in the
 * page's place: nothing while the listing is awaited or once it was answered;
 * that the workspace must be started, for one that could not be reached; and
 * the refusal's own sentence for any other, which says what to do. */
function unreadWorkspaceLine(model: BackupSettingsModel): string | null {
  if (!model.isSnapshotsLoaded || model.listingFailure === null) return null;
  const code = model.listingFailureCode;
  return code === null || UNREACHED_CODES.has(code)
    ? WORKSPACE_NOT_ANSWERING_LINE
    : model.listingFailure.message;
}

/** "Back up now" and how often backups run, for a workspace that says how
 * its runs stand, which is one that takes both requests. */
function renderBackupRun(
  model: BackupSettingsModel,
  isBusy: boolean,
): m.Children {
  if (!model.isBackupRunOffered) return null;
  const interval = model.intervalSeconds;
  const isChoiceOffered = INTERVAL_CHOICES.some(
    (choice) => choice.seconds === interval,
  );
  return m("div", { id: "backup-run", class: "mb-4" }, [
    m("div", { class: "flex flex-wrap items-center gap-3" }, [
      m(
        Button,
        {
          variant: "secondary",
          id: "backup-now-btn",
          disabled: isBusy || model.isBackupRunning,
          onclick: () => void model.backUpNow(),
        },
        model.isBackupRunning ? "Backing up..." : "Back up now",
      ),
      interval === null
        ? null
        : [
            m(
              FormLabel,
              { target: "backup-interval-select", inline: true },
              "Back up",
            ),
            m(
              Select,
              {
                id: "backup-interval-select",
                name: "backup_interval",
                width: "w-48",
                value: String(interval),
                disabled: model.isIntervalPending,
                onchange: (event: Event) =>
                  void model.changeInterval(
                    Number((event.target as HTMLSelectElement).value),
                  ),
              },
              [
                ...INTERVAL_CHOICES.map((choice) =>
                  m(
                    "option",
                    {
                      value: String(choice.seconds),
                      selected: choice.seconds === interval,
                    },
                    choice.label,
                  ),
                ),
                isChoiceOffered
                  ? null
                  : m(
                      "option",
                      { value: String(interval), selected: true },
                      `Every ${Math.round(interval / 60)} minutes`,
                    ),
              ],
            ),
          ],
    ]),
    model.backupRunError !== null
      ? m(ErrorNotice, {
          id: "backup-run-error",
          error: model.backupRunError,
          actions: [
            { label: "Try again", onclick: () => void model.backUpNow() },
          ],
          workspaceAgentId: model.agentId,
        })
      : null,
    model.intervalError !== null
      ? m(ErrorNotice, {
          id: "backup-interval-error",
          error: model.intervalError,
          actions: [],
          workspaceAgentId: model.agentId,
        })
      : null,
  ]);
}

function renderRecentBackups(
  vnode: m.Vnode<BackupGroupAttrs, BackupGroupState>,
  historyActions: ErrorAction[] | null,
  isRestoreOffered: boolean,
): m.Children {
  const { model, controller } = vnode.state;
  // The status error above already says the listing failed, and reads it again.
  if (model.statusError !== null) return null;
  const emptyMessage = model.emptyHistoryMessage;
  return m("div", { class: "mb-6" }, [
    m("h3", { class: "type-label text-secondary mb-2" }, "Recent backups"),
    historyActions !== null
      ? m(ErrorNotice, {
          id: "backup-history-error",
          error: backupHistoryLoadError(model.snapshotsErrorDetail),
          actions: historyActions,
          workspaceAgentId: model.agentId,
        })
      : emptyMessage !== null
        ? m("p", { class: "type-body text-secondary" }, emptyMessage)
        : m(Card, { padding: "tight" }, [
            m(SnapshotTable, {
              agentId: model.agentId,
              snapshots: model.snapshots.slice(0, BACKUP_SETTINGS_RECENT_LIMIT),
              controller,
              isRestoreOffered,
              restoreDisabledReason: model.isRestoreDisabledByCheck
                ? "This workspace is offline; start it to restore a backup."
                : null,
              repositoryId: null,
              onRestoreRequested: (snapshot) => {
                vnode.state.pendingRestoreSnapshot = snapshot;
              },
            }),
          ]),
    !isRestoreOffered && model.snapshots.length > 0
      ? m(
          "p",
          {
            id: "backup-restore-elsewhere",
            class: "type-helper text-tertiary mt-2",
          },
          RESTORE_ELSEWHERE_LINE,
        )
      : null,
    model.isViewAllShown
      ? m(
          "p",
          { class: "type-body mt-2" },
          m(
            "a",
            {
              id: "backup-view-all",
              class: "text-accent hover:underline",
              ...routeLinkAttrs(`/workspace/${model.agentId}/backups`),
            },
            `View all ${model.snapshotsTotal} backups`,
          ),
        )
      : null,
  ]);
}

/** The destination the storage form shows as chosen: the user's pick, and
 * until they make one, storage of the user's own for a workspace that backs
 * up there, whenever the workspace says so. A form saved as it opened then
 * does not move such a workspace to Imbue Studio's storage. */
function shownStorageProvider(state: BackupGroupState): string {
  return !state.isStorageProviderPicked &&
    state.model.reading?.state.destination === "OWN_STORAGE"
    ? "API_KEY"
    : state.storageProvider;
}

/** Save where the storage form says the backups go. Turning backups on for
 * a workspace whose account has yet to answer the master password question
 * asks it first: either answer goes on to save, and putting the question
 * away saves nothing. Neither does an answer that takes effect after the
 * group was taken off the page, or moved on to another workspace. */
function saveStorage(vnode: m.Vnode<BackupGroupAttrs, BackupGroupState>): void {
  const { controller, model, backupsQuestion } = vnode.state;
  const storageProvider = shownStorageProvider(vnode.state);
  const { storageApiKeyEnv } = vnode.state;
  const save = (): void =>
    controller.startStorageChange(storageProvider, storageApiKeyEnv);
  const accountId = accountIdOf(model.agentId);
  if (
    accountId === "" ||
    !model.isMasterPasswordQuestionRaisedBySaving(storageProvider)
  ) {
    save();
    return;
  }
  // A move to another workspace gives the group another controller.
  const isStillShown = (): boolean =>
    !vnode.state.isRemoved && vnode.state.controller === controller;
  backupsQuestion.ask(
    accountId,
    () => {
      model.noteMasterPasswordQuestionAnswered();
      if (isStillShown()) save();
    },
    () => model.noteMasterPasswordQuestionAnswered(),
  );
}

/** Where the workspace's backups go, and the one switch that turns them on
 * or off. Storage of the user's own is offered once the workspace's account
 * is known not to need a master password for it. */
function renderStorageForm(
  vnode: m.Vnode<BackupGroupAttrs, BackupGroupState>,
  isBusy: boolean,
  isOnThisComputer: boolean,
): m.Children {
  const { model } = vnode.state;
  const isOwnStorageOffered =
    model.isMasterPasswordNeededForOwnStorage === false;
  const storageProvider = shownStorageProvider(vnode.state);
  return m("div", { id: "backup-configure", class: "mb-6" }, [
    m(
      "p",
      { class: "type-body text-secondary mb-2" },
      isOnThisComputer
        ? "Backups are encrypted on your computer, so only you can read them."
        : "Backups are encrypted with a key only your account holds, so only you can read them.",
    ),
    m(
      Button,
      {
        variant: "secondary",
        id: "backup-configure-toggle-btn",
        onclick: () => {
          vnode.state.isStorageFormOpen = !vnode.state.isStorageFormOpen;
          vnode.state.isStorageProviderPicked = false;
        },
      },
      "Change storage location",
    ),
    vnode.state.isStorageFormOpen
      ? m(
          "div",
          { id: "backup-configure-form", class: "flex flex-col gap-2 mt-3" },
          [
            m("div", [
              m(
                FormLabel,
                { target: "backup-provider-select" },
                "Keep my backups in",
              ),
              m(
                Select,
                {
                  id: "backup-provider-select",
                  name: "backup_provider",
                  width: "w-64",
                  value: storageProvider,
                  onchange: (event: Event) => {
                    vnode.state.storageProvider = (
                      event.target as HTMLSelectElement
                    ).value;
                    vnode.state.isStorageProviderPicked = true;
                  },
                },
                [
                  m(
                    "option",
                    {
                      value: "IMBUE_CLOUD",
                      selected: storageProvider === "IMBUE_CLOUD",
                    },
                    "Imbue Studio",
                  ),
                  m(
                    "option",
                    {
                      value: "API_KEY",
                      selected: storageProvider === "API_KEY",
                      disabled: !isOwnStorageOffered,
                    },
                    "My own storage",
                  ),
                  m(
                    "option",
                    {
                      value: "NONE",
                      selected: storageProvider === "NONE",
                    },
                    "Nowhere -- turn backups off",
                  ),
                ],
              ),
            ]),
            model.isMasterPasswordNeededForOwnStorage === true
              ? m(
                  "p",
                  {
                    id: "backup-own-storage-needs-master-password",
                    class: "type-helper text-tertiary",
                  },
                  [
                    OWN_STORAGE_NEEDS_MASTER_PASSWORD_SENTENCE,
                    " ",
                    accountCardLink(
                      "backup-own-storage-master-password-link",
                      OWN_STORAGE_MASTER_PASSWORD_LINK_LABEL,
                    ),
                  ],
                )
              : null,
            storageProvider === "API_KEY"
              ? m("div", { id: "backup-api-key-row" }, [
                  m(
                    FormLabel,
                    { target: "backup-api-key-env-input" },
                    "Connection details for your storage",
                  ),
                  m(Textarea, {
                    id: "backup-api-key-env-input",
                    name: "api_key_env",
                    rows: 4,
                    spellcheck: false,
                    extra: "font-mono",
                    value: vnode.state.storageApiKeyEnv,
                    oninput: (event: InputEvent) => {
                      vnode.state.storageApiKeyEnv = (
                        event.target as HTMLTextAreaElement
                      ).value;
                    },
                  }),
                ])
              : null,
            m(
              "div",
              m(
                Button,
                {
                  variant: "secondary",
                  id: "backup-configure-submit-btn",
                  disabled:
                    isBusy ||
                    (storageProvider === "API_KEY" && !isOwnStorageOffered),
                  onclick: () => saveStorage(vnode),
                },
                "Save",
              ),
            ),
          ],
        )
      : null,
  ]);
}

/** The verification error's retry; null when the error isn't on show. */
function verificationErrorActions(
  model: BackupSettingsModel,
  isBusy: boolean,
): ErrorAction[] | null {
  if (model.verificationError === null) return null;
  if (model.isVerificationReconnectNeeded) return restartAppActions();
  if (!model.isVerificationRetryOffered) return updateAppActions();
  return [
    {
      label: "Try again",
      isDisabled: isBusy,
      tooltip: isBusy ? BACKUP_TASK_RUNNING : undefined,
      onclick: () => void model.retryVerificationChange(),
    },
  ];
}

function renderVerification(
  model: BackupSettingsModel,
  isBusy: boolean,
  verificationActions: ErrorAction[] | null,
): m.Children {
  return m("div", { class: "mb-6" }, [
    m(
      "p",
      { class: "type-body text-secondary mb-2" },
      "Imbue Studio checks your backups regularly and warns you below if anything looks wrong.",
    ),
    model.verificationError !== null && verificationActions !== null
      ? m(ErrorNotice, {
          id: "backup-verification-error",
          error: model.verificationError,
          actions: verificationActions,
          workspaceAgentId: model.agentId,
        })
      : null,
    m(
      Button,
      {
        variant: "secondary",
        id: "backup-verification-btn",
        // The toggle only writes a local setting, but its re-check execs into
        // the machine; mid-operation that would report a transient result.
        disabled: isBusy || model.isVerificationPending,
        onclick: () => void model.toggleVerification(),
      },
      model.isVerificationPending
        ? m(Spinner, { size: "sm" })
        : model.isVerificationEnabled
          ? "Disable"
          : "Enable",
    ),
  ]);
}

const UPDATE_LABEL = "Update backup software";

/** The problems notice's buttons; null when the check found none. The update
 * is the remedy the problems name, so it is their error's main action;
 * otherwise it stays on offer below as the idempotent reset it is. */
function problemsErrorActions(
  model: BackupSettingsModel,
  controller: BackupOperationController,
  isBusy: boolean,
): ErrorAction[] | null {
  if (model.problemLines.length === 0) return null;
  const isUpdateInProblems =
    model.isUpdateOffered(isTooOldForUpdate(model.agentId)) &&
    model.isProblemFixedByUpdate;
  return isUpdateInProblems
    ? [
        {
          id: "backup-update-btn",
          label: UPDATE_LABEL,
          isDisabled: isBusy,
          tooltip: isBusy ? BACKUP_TASK_RUNNING : undefined,
          onclick: () => controller.startUpdate(),
        },
      ]
    : [];
}

function renderFixProblems(
  vnode: m.Vnode<BackupGroupAttrs, BackupGroupState>,
  isBusy: boolean,
  problemsActions: ErrorAction[] | null,
): m.Children {
  const { model, controller } = vnode.state;
  const isTooOld = isTooOldForUpdate(model.agentId);
  const problems = model.problemLines;
  const versionLine = model.versionLine;
  const isUpdateOffered = model.isUpdateOffered(isTooOld);
  const isUpdateInProblems =
    problemsActions !== null && problemsActions.length > 0;
  return m("div", { class: "mb-2" }, [
    m(
      "p",
      { class: "type-body text-secondary mb-2" },
      "If backups stop working, this reinstalls and restarts the backup software. It's safe to run any time " +
        "and never touches your files or existing backups.",
    ),
    model.isCheckLoading
      ? m(
          "p",
          {
            class:
              "type-body text-secondary mb-2 inline-flex items-center gap-2",
          },
          [
            m(Spinner, { size: "sm" }),
            m("span", "Checking the backup service..."),
          ],
        )
      : null,
    versionLine
      ? m(
          "p",
          { id: "backup-versions", class: "type-helper text-tertiary mb-2" },
          versionLine,
        )
      : null,
    problemsActions !== null
      ? m(ErrorNotice, {
          id: "backup-problems",
          error: {
            message: PROBLEMS_FOUND_SENTENCE,
            details: model.problemDetail,
          },
          content: m(
            "ul",
            { class: "m-0 list-disc pl-4" },
            problems.map((problem) => m("li", { key: problem }, problem)),
          ),
          isBugReportOffered: false,
          actions: problemsActions,
        })
      : null,
    isUpdateInProblems
      ? null
      : isUpdateOffered
        ? m(
            Button,
            {
              variant: "secondary",
              id: "backup-update-btn",
              disabled: isBusy,
              onclick: () => controller.startUpdate(),
            },
            UPDATE_LABEL,
          )
        : m(
            "p",
            { class: "type-helper text-tertiary" },
            isTooOld
              ? "This workspace is too old to run today's backup software. Create a new workspace and ask its agent to " +
                  "migrate your work across."
              : "This workspace is offline; start it to update its backup software.",
          ),
  ]);
}
