// T1 models: create-area API types + the page state machines that used to
// live in creating.js / the Create form's inline script. Views stay thin;
// everything testable lives here.

import m from "mithril";
import type { AccountPanelState } from "../generated/ui";
import { getPlatform } from "../platform/current";
import { askComputer, computerFor } from "../platform/adapter";
import type { PlatformAdapter } from "../platform/adapter";
import type { CreateEnd, CreateStep } from "../platform/lifecycle/creation";
import { operationEnd } from "../platform/lifecycle/operation";
import type { Operation, OperationProgress, StartedOperation } from "../platform/lifecycle/operation";
import type { ClientResult } from "../platform/result";
import { TextResponseBody } from "./errors";
import type { RequestOutcome, RequestResult } from "./errors";
import type { MachineSizeNumbers } from "./machineSize";
import type { BackupsQuestionAnswer } from "./masterPassword";
import type { OnboardingProgress } from "./onboarding";
import { onboardingProgress } from "./onboarding";
import type { OperationProgress as WeightedProgress } from "./progress";

// /ui/api/create response shapes (hand-typed: the per-area /ui/api
// bodies are not part of the generated channel schema yet). Keep in sync
// with ui_api_create.py (and CloudAccountOption with workspace_create.py).

export interface CreateAccountOption {
  user_id: string;
  email: string;
  state: AccountPanelState;
  /** Whether a new synced connection can be added under this account here (unlocked, master password set). */
  is_connection_owner_eligible: boolean;
  /** Whether the account has a master password, and whether "Not now" is recorded for it on this computer: what
   * says whether a create under it raises the question of setting one. A platform that creates on Imbue Cloud
   * alone, where no create raises it, leaves both out. */
  is_master_password_set?: boolean;
  is_master_password_declined_for_local_backups?: boolean;
}

/** The compute, and the backup choice, of a create that asks nothing about a master password. */
const LAUNCH_MODE_ON_IMBUE_CLOUD = "IMBUE_CLOUD";
const BACKUP_PROVIDER_FOR_NO_BACKUPS = "CONFIGURE_LATER";

/** The code of the create front door's refusal of a create whose account has yet to answer the question. */
export const MASTER_PASSWORD_REQUIRED_CODE = "master_password_required";

/**
 * Whether a create raises the question of setting a master password: it is under an account that has none and
 * has not answered "Not now" here, it is not on Imbue Cloud, and it has backups on. Its backup credentials then
 * stay on this computer. The backend holds a create to the same rule, whoever asks for it.
 */
export function isMasterPasswordQuestionRaised(
  account: CreateAccountOption | null,
  launchMode: string,
  backupProvider: string,
): boolean {
  if (account === null || account.is_master_password_set !== false) return false;
  if (account.is_master_password_declined_for_local_backups === true) return false;
  return launchMode !== LAUNCH_MODE_ON_IMBUE_CLOUD && backupProvider !== BACKUP_PROVIDER_FOR_NO_BACKUPS;
}

/**
 * Whether a create may not send its backups to storage of the user's own: it is on Imbue Cloud under an account
 * that has no master password, whose record of the workspace would carry that storage's keys under a key Imbue
 * Cloud can derive. The backend holds a create to the same rule, whoever asks for it.
 */
export function isOwnStorageHeldForMasterPassword(account: CreateAccountOption | null, launchMode: string): boolean {
  return account !== null && account.is_master_password_set === false && launchMode === LAUNCH_MODE_ON_IMBUE_CLOUD;
}

/** The form's options once the account has answered the question, so that it is not asked again. */
export function withMasterPasswordAnswer(
  defaults: CreateFormDefaults,
  answer: BackupsQuestionAnswer,
): CreateFormDefaults {
  if (defaults.account === null) return defaults;
  return {
    ...defaults,
    account:
      answer === "SET"
        ? { ...defaults.account, is_master_password_set: true }
        : { ...defaults.account, is_master_password_declined_for_local_backups: true },
  };
}

/** The form's options once the backend has said that the account has yet to answer the question. */
export function withMasterPasswordUnanswered(defaults: CreateFormDefaults): CreateFormDefaults {
  if (defaults.account === null) return defaults;
  return {
    ...defaults,
    account: {
      ...defaults.account,
      is_master_password_set: false,
      is_master_password_declined_for_local_backups: false,
    },
  };
}

/** One cloud backend a connection can be added for, with its label and region rule, as the server tables them. */
export interface ConnectionBackendOption {
  name: string;
  label: string;
  is_region_pinned: boolean;
  /** Whether a connection may name a login on this device (an AWS profile, an az login, a Modal profile) instead of pasting keys. */
  is_local_profile_supported: boolean;
}

/** The backend option named `backendName`, or null for one this app's server does not table. */
export function connectionBackendOptionFor(
  backends: readonly ConnectionBackendOption[],
  backendName: string,
): ConnectionBackendOption | null {
  return backends.find((backend) => backend.name === backendName) ?? null;
}

/** A backend's display label, falling back to its raw name for one the server does not table. */
export function connectionBackendLabelFor(
  backends: readonly ConnectionBackendOption[],
  backendName: string,
): string {
  return (
    connectionBackendOptionFor(backends, backendName)?.label ?? backendName
  );
}

export interface CloudAccountOption {
  name: string;
  alias: string;
  backend: string;
  region: string;
  owner_user_id: string;
  is_region_pinned: boolean;
}

export interface CreateRetryPrefill {
  git_url: string;
  branch: string;
  host_name: string;
  launch_mode: string;
  docker_runtime: string;
  backup_provider: string;
  backup_api_key_env: string;
  region: string;
  cloud_account: string;
  instance_type: string;
  cpu_count: number | null;
  memory_gb: number | null;
  disk_gb: number | null;
  color: string;
  /** The app the attempt installs into its workspace, which a retry installs again; empty or absent for none. */
  app_git_url?: string;
  app_branch?: string;
  /** Why the attempt cannot be retried as recorded (its connection was removed); empty when it can. */
  unavailable_reason: string;
}

/** One local backend's availability on this machine (see local_prerequisites.py). */
export interface LocalBackendPrerequisite {
  key: "DOCKER" | "RUNSC" | "LIMA";
  is_available: boolean;
  summary: string;
  /** A pasteable install command, or "" when only the docs can help. */
  install_command: string;
  docs_url: string;
}

export interface CreateFormDefaults {
  /** The window's account, when it is signed in here; null on the device or a signed-out account. */
  account: CreateAccountOption | null;
  launch_modes: string[];
  selected_launch_mode: string;
  docker_runtimes: string[];
  selected_docker_runtime: string;
  backup_providers: string[];
  selected_backup_provider: string;
  region_options_by_launch_mode: Record<string, string[]>;
  region_selected_by_launch_mode: Record<string, string>;
  instance_types_by_backend: Record<string, [string, string][]>;
  default_instance_type_by_backend: Record<string, string>;
  /** The size offered per compute mode sized by numbers; a null dimension is one the mode does not take. */
  machine_size_defaults_by_launch_mode: Record<string, MachineSizeNumbers>;
  cloud_accounts: CloudAccountOption[];
  /** The backends a connection can be added for, with their labels and region rule. */
  connection_backends: ConnectionBackendOption[];
  git_url: string;
  branch: string;
  color: string;
  prefill: CreateRetryPrefill | null;
  local_prerequisites: LocalBackendPrerequisite[];
  /** The compute mode the local preset selects: the first local backend that is ready here. */
  local_launch_mode: string;
  /** Whether the first run's own create runs on this computer: an operator launch on a local template worktree. */
  is_first_run_local?: boolean;
}

export interface OrphanedFailedDestroy {
  agent_id: string;
  name: string;
  accent: string;
}

export interface LandingExtras {
  destroying_status_by_agent_id: Record<string, string>;
  orphaned_failed_destroys: OrphanedFailedDestroy[];
  locked_account_emails: string[];
  /** The window's account when its master password was removed elsewhere and
   * that has yet to be confirmed on this device; else empty. */
  master_password_removed_account_emails: string[];
  is_discovery_complete: boolean;
  has_restorable_workspaces: boolean;
}

/** The settings a create attempt was submitted with, as its detail carries them; the creation page words a failure from them. */
export interface CreateAttemptRequestSummary {
  display_name: string;
  launch_mode: string;
  cloud_account: string;
  /** The connection's alias and backend label; both "" for a plain mode or when the connection is gone. */
  cloud_account_alias: string;
  cloud_account_backend_label: string;
  backup_provider: string;
  region: string;
  instance_type: string;
  cpu_count: number | null;
  memory_gb: number | null;
  disk_gb: number | null;
  repository: string;
  branch: string;
  /** The app installed into the workspace once it is ready, and the version asked for; empty or absent for none. */
  app_repository?: string;
  app_branch?: string;
}

/** What the creation page's heading turns on, the same on a live attempt and on one read back from its record. */
export interface CreateAttemptOwner {
  /** Whether no other active workspace is associated with the attempt's owner on this install. */
  is_first_workspace: boolean;
  /** The account the attempt creates under; "" for a create under no account. */
  account_id: string;
}

export interface LiveCreateAttemptDetail extends CreateAttemptOwner {
  workspace_name: string;
  provider_label: string;
  is_remote: boolean;
  /** Null where nothing recorded what the attempt was asked for. */
  request: CreateAttemptRequestSummary | null;
}

/** Which Imbue Cloud plan limit refused a create. */
export interface CreateAttemptQuotaRefusal {
  entitlement: string;
  limit: number;
}

/** Why a create attempt failed: the raw error, and what the server recognised in it. */
export interface CreateAttemptFailure {
  /** The raw error text, for See details and a bug report; never the visible sentence. */
  error: string;
  /** The server's classification (a CreateAttemptErrorKind value), "" when unrecognised. */
  errorKind: string;
  quotaRefusal: CreateAttemptQuotaRefusal | null;
  /** The next step the provider named when it could not be reached ("start Docker"), "" when it named none. */
  providerRemediation: string;
  /** The region the create asked for a machine in, "" when it asked for none; from a create that keeps no record of
   * its request. */
  requestedRegion?: string;
}

export interface CreateAttemptDetail {
  kind: "live" | "record" | "gone";
  live: LiveCreateAttemptDetail | null;
  record: (CreateAttemptOwner & {
    state: "interrupted" | "failed";
    workspace_name: string;
    error: string | null;
    error_kind: string | null;
    quota_refusal?: CreateAttemptQuotaRefusal | null;
    provider_remediation?: string | null;
    log_tail: string[];
    provider_label: string;
    request: CreateAttemptRequestSummary;
    /** Why the attempt cannot be retried as recorded (its connection was removed); empty when it can. */
    retry_unavailable_reason: string;
  }) | null;
}

/** A read's JSON answer. Throws for a read that failed or answered no JSON, which the pages catch. */
function readAnswer<T>(whatWasRead: string, result: RequestResult): T {
  if (!result.ok) throw new Error(`Reading ${whatWasRead} failed (${result.status})`);
  if (result.body === null || result.body instanceof TextResponseBody)
    throw new Error(`Reading ${whatWasRead} answered no JSON`);
  return result.body as T;
}

/**
 * The create form's options under `accountId` (the window's account), with a retry's prefill when one is named.
 * `isLocalProbeSkipped` is for a caller that only ever builds an Imbue Cloud create: the local-backend probes
 * are left out, so `local_prerequisites` is empty and the local fields must not be used.
 */
export async function fetchCreateFormDefaults(
  retryId: string | null,
  accountId: string,
  isLocalProbeSkipped = false,
): Promise<CreateFormDefaults> {
  const platform = getPlatform();
  // A retry's prefill is read from the attempt's record, which only the user's computer keeps.
  const recordKeeper = retryId ? computerFor(platform, "hasComputer") : null;
  return readAnswer(
    "the create form's defaults",
    await (retryId && recordKeeper !== null
      ? recordKeeper.createAttempts.retryFormOptions(accountId, retryId)
      : platform.lifecycle.creation.formOptions(accountId, isLocalProbeSkipped)),
  );
}

/** What the user's computer keeps for the home page beside the workspace list. */
export async function fetchLandingExtras(accountId: string): Promise<LandingExtras> {
  return readAnswer(
    "the home page's extras",
    await askComputer(getPlatform(), "hasComputer", (computer) => computer.landing.extras(accountId)),
  );
}

/**
 * A create attempt as the creation page shows it. Where the user's computer
 * keeps a record of the attempt, the record says whether it is live, failed,
 * interrupted or gone, and what it was asked for. Where there is no such
 * record the create itself is all there is to follow, so the attempt reads as
 * live with nothing known about it.
 */
export async function fetchCreateAttemptDetail(
  createAttemptId: string,
): Promise<CreateAttemptDetail> {
  const recordKeeper = computerFor(getPlatform(), "hasComputer");
  if (recordKeeper === null) {
    return {
      kind: "live",
      live: {
        is_first_workspace: false,
        account_id: "",
        workspace_name: "",
        provider_label: "",
        is_remote: false,
        request: null,
      },
      record: null,
    };
  }
  return readAnswer("the create attempt", await recordKeeper.createAttempts.detail(createAttemptId));
}

/** What the create front door answered: the HTTP status and its JSON body (or {} when it sent none). */
export interface CreateSubmitResult {
  status: number;
  data: Record<string, unknown>;
}

/**
 * Send a create request to the single create front door.
 * Shared by the create form and the start flow's form-less cloud submit, so
 * the two can never drift on how a create is asked for. Resolves with status 0
 * when the server could not be reached at all.
 *
 * An accepted create completes onboarding (the server records the same fact
 * for every surface), so this window's copy flips here too, and the home page
 * never bounces a window that just created something back to the start flow.
 */
export async function submitCreateRequest(
  body: Record<string, unknown>,
  platform: PlatformAdapter = getPlatform(),
  progress: OnboardingProgress = onboardingProgress,
): Promise<CreateSubmitResult> {
  const started = await platform.lifecycle.creation.create(body);
  if (started.status === 202) progress.markComplete();
  if (started.ok) return { status: started.status, data: { operation_id: started.body.id } };
  const data =
    started.body === null || started.body instanceof TextResponseBody ? {} : (started.body as Record<string, unknown>);
  return { status: started.status, data };
}

// How the compute and backup enums are said. One home for both, so the
// create form's options and the creation page's summary of what was chosen
// cannot name the same value differently.

/** A launch mode as the create form offers it. */
export function launchModeLabel(launchMode: string): string {
  return launchMode.toLowerCase();
}

/** A backup provider as the create form offers it. */
export function backupProviderLabel(backupProvider: string): string {
  return backupProvider === "API_KEY" ? "manual" : backupProvider.toLowerCase();
}

// Name validation (port of the Create form's live host-name rules).

export function hostNameFormatError(value: string): string {
  if (value === "") return "";
  const invalidChar = value.match(/[^a-zA-Z0-9_-]/);
  if (invalidChar) {
    if (invalidChar[0] === ".") return "Dots aren't allowed in a name.";
    if (invalidChar[0] === " ") return "Spaces aren't allowed in a name.";
    return "Use only letters, numbers, dashes, and underscores.";
  }
  if (/^[-_]/.test(value)) return "Can't start with a dash or underscore.";
  if (/[-_]$/.test(value)) return "Can't end with a dash or underscore.";
  return "";
}

/** What the Recovery deep-link should dispatch on arrival, if anything.
 *
 * "start" opens a stopped machine: an idempotent ``mngr start``, which has
 * nothing to bounce. "restart" is the user asking for the full stop+start.
 * Only the first is safe to probe alongside, since a bounce would tear the
 * container down under the probe. */
export type RecoveryIntent = "start" | "restart" | null;

/** The Recovery deep-link for a workspace.
 *
 * `returnTo` is encoded twice: Mithril decodes the whole route once before it
 * splits off the query, so a return path carrying its own query (Settings'
 * ?tab=workspace&group=sharing) would otherwise end the outer query early and
 * arrive empty. The second decode is the query parser's own. */
export function recoveryRoute(
  agentId: string,
  returnTo: string,
  intent: RecoveryIntent,
): string {
  const intentParam = intent === null ? "" : `&intent=${intent}`;
  return `/agents/${encodeURIComponent(agentId)}/recovery?return_to=${encodeURIComponent(encodeURIComponent(returnTo))}${intentParam}`;
}

// Optimistic machine Start/Stop tracking (port of the Landing page's
// pendingMindActionByAgent machinery). The channel's workspaces message
// carries the authoritative liveness -- including backend-observed
// STARTING/STOPPING transitions (e.g. a stop issued from another device),
// which pass straight through; while a local action is in flight the same
// transient labels win until the target state arrives.

export type MindLiveness =
  "RUNNING" | "STOPPED" | "UNKNOWN" | "STARTING" | "STOPPING";

// Human labels for the non-RUNNING liveness states, shared by every surface
// that renders a liveness badge or title (RUNNING deliberately has none:
// those surfaces show no badge for a running machine).
export const MIND_LIVENESS_LABELS: Record<string, string> = {
  STOPPED: "Stopped",
  STOPPING: "Stopping…",
  STARTING: "Starting…",
  UNKNOWN: "Status unknown",
};

export class MindLivenessTracker {
  private pendingTargetByAgentId = new Map<string, "RUNNING" | "STOPPED">();
  // Injected in tests; defaults to m.redraw (which needs a mounted root).
  private readonly redraw: () => void;

  constructor(redraw?: () => void) {
    this.redraw = redraw ?? (() => m.redraw());
  }

  displayedLiveness(agentId: string, authoritative: string): MindLiveness {
    const pending = this.pendingTargetByAgentId.get(agentId);
    if (pending !== undefined) {
      if (authoritative === pending) {
        this.pendingTargetByAgentId.delete(agentId);
        return pending;
      }
      return pending === "RUNNING" ? "STARTING" : "STOPPING";
    }
    if (
      authoritative === "RUNNING" ||
      authoritative === "STOPPED" ||
      authoritative === "STOPPING" ||
      authoritative === "STARTING"
    ) {
      return authoritative;
    }
    return "UNKNOWN";
  }

  async start(agentId: string): Promise<LifecycleActionResult> {
    return await this.runAction(agentId, "RUNNING", () => getPlatform().lifecycle.workspaces.start(agentId));
  }

  async stop(agentId: string): Promise<LifecycleActionResult> {
    return await this.runAction(agentId, "STOPPED", () => getPlatform().lifecycle.workspaces.stop(agentId));
  }

  private async runAction<Step extends string>(
    agentId: string,
    target: "RUNNING" | "STOPPED",
    send: () => StartedOperation<Step, null>,
  ): Promise<LifecycleActionResult> {
    this.pendingTargetByAgentId.set(agentId, target);
    this.redraw();
    const started = await send();
    // The action failed when it was refused, and when it began and did not finish.
    const result: ClientResult<unknown> = started.ok ? await operationEnd(started.body) : started;
    if (!result.ok) this.pendingTargetByAgentId.delete(agentId);
    this.redraw();
    return result.ok ? { isOk: true } : { isOk: false, outcome: { status: result.status, body: result.body } };
  }
}

/** How a Start or Stop ended: the response is kept for a failure's details. */
export type LifecycleActionResult = { isOk: true } | { isOk: false; outcome: RequestOutcome };

// Creating-page watcher: follows a create that is under way, and hands the
// page what the create reports as it goes.

/** What installing a create's app into its new workspace came to (AppInstallStatus in api_models.py). */
export interface AppInstallStatus {
  /** INSTALLED, or why not (an AppInstallResult value). */
  result: string;
  /** The server's sentence for the result. */
  message: string;
  /** The installer's own words on anything short of an install; "" when it gave none. */
  detail: string;
}

export interface CreateAttemptWatcherHooks {
  /** What installing the create's app came to, for a create that had one, ahead of its onDone. */
  onAppInstall?(appInstall: AppInstallStatus): void;
  onDone(redirectUrl: string): void;
  onFailed(failure: CreateAttemptFailure): void;
  onLogLines(lines: string[]): void;
  /** The create's measured progress and when it was read, each time the create reports. */
  onProgress(progress: WeightedProgress, readAtMs: number): void;
  /** The step the create is on, each time it reports. */
  onStep?(step: CreateStep): void;
  /** The create's workspace can be loaded while the create goes on (its step `opening-workspace`): where the page
   * goes to load it, and whether the create then ends as done, which is still to come. Called once. */
  onEntryOpen?(redirectUrl: string, isCreateDone: Promise<boolean>): void;
  /** The create is one this page cannot follow: a request it needed was
   * refused or went unanswered, which says nothing of how the create ended. */
  onLost?(): void;
}

export class CreateAttemptWatcher {
  readonly createAttemptId: string;
  private readonly hooks: CreateAttemptWatcherHooks;
  private readonly platform: PlatformAdapter;
  private unsubscribe: (() => void) | null = null;
  private deliveredLogLineCount = 0;
  private isStopped = false;
  private isEntryOpened = false;

  constructor(createAttemptId: string, hooks: CreateAttemptWatcherHooks, platform: PlatformAdapter = getPlatform()) {
    this.createAttemptId = createAttemptId;
    this.hooks = hooks;
    this.platform = platform;
  }

  /** Follow the create. `isTryAgain` is the user asking for a create that ended as failed to be tried again. */
  start(isTryAgain = false): void {
    const operation = this.platform.lifecycle.creation.resume(this.createAttemptId, { isTryAgain });
    this.unsubscribe = operation.subscribe((progress) => {
      this.applyProgress(progress);
      this.openEntry(operation);
    });
    void operation.result.then((result) => this.applyEnd(result));
  }

  /** Hand the page the address of a workspace that can be loaded while its create goes on, once. How the create
   * ends is read from the operation itself: the page leaves for the workspace, and stops this watcher as it does. */
  private openEntry(operation: Operation<CreateStep, CreateEnd>): void {
    if (this.isStopped || this.isEntryOpened || this.hooks.onEntryOpen === undefined) return;
    const redirectUrl = this.platform.lifecycle.creation.entryWhileCreating(this.createAttemptId);
    if (redirectUrl === null) return;
    this.isEntryOpened = true;
    this.hooks.onEntryOpen(
      redirectUrl,
      operationEnd(operation).then((result) => result.ok && result.body.outcome === "done"),
    );
  }

  stop(): void {
    this.isStopped = true;
    this.unsubscribe?.();
    this.unsubscribe = null;
  }

  private applyProgress(progress: OperationProgress<CreateStep>): void {
    if (this.isStopped) return;
    const lines = progress.logLines.slice(this.deliveredLogLineCount);
    if (lines.length > 0) {
      this.deliveredLogLineCount = progress.logLines.length;
      this.hooks.onLogLines(lines);
    }
    if (progress.weighted !== null) this.hooks.onProgress(progress.weighted.progress, progress.weighted.readAtMs);
    this.hooks.onStep?.(progress.step);
    m.redraw();
  }

  private applyEnd(result: ClientResult<CreateEnd>): void {
    if (this.isStopped) return;
    // A create this page lost track of says nothing about how it ended.
    if (!result.ok) {
      this.hooks.onLost?.();
      return;
    }
    if (result.body.outcome === "done") {
      if (result.body.appInstall) this.hooks.onAppInstall?.(result.body.appInstall);
      this.hooks.onDone(result.body.redirectUrl);
    } else this.hooks.onFailed(result.body.failure);
    m.redraw();
  }
}
