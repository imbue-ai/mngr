// T1 models: create-area API types + the page state machines that used to
// live in creating.js / the Create form's inline script. Views stay thin;
// everything testable lives here.

import m from "mithril";
import type { AccountPanelState } from "../generated/ui";
import type { RequestOutcome } from "./errors";
import type { MachineSizeNumbers } from "./machineSize";
import type { OnboardingProgress } from "./onboarding";
import { onboardingProgress } from "./onboarding";
import type { OperationProgress } from "./progress";
import { progressOf } from "./progress";
import { defaultFetchJson } from "./workspaceOptions";

// /ui/api/create response shapes (hand-typed: the per-area /ui/api
// bodies are not part of the generated channel schema yet). Keep in sync
// with ui_api_create.py (and CloudAccountOption with workspace_create.py).

export interface CreateAccountOption {
  user_id: string;
  email: string;
  state: AccountPanelState;
  /** Whether a new synced connection can be added under this account here (unlocked, master password set). */
  is_connection_owner_eligible: boolean;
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
  request: CreateAttemptRequestSummary;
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

export async function fetchJson<T>(url: string): Promise<T> {
  const response = await fetch(url, { credentials: "same-origin" });
  if (!response.ok) throw new Error(`GET ${url} failed (${response.status})`);
  return (await response.json()) as T;
}

/**
 * The create form's options under `accountId` (the window's account), with a retry's prefill when one is named.
 * `isLocalProbeSkipped` is for a caller that only ever builds an Imbue Cloud create: the local-backend probes
 * are left out, so `local_prerequisites` is empty and the local fields must not be used.
 */
export function fetchCreateFormDefaults(
  retryId: string | null,
  accountId: string,
  isLocalProbeSkipped = false,
): Promise<CreateFormDefaults> {
  const params = new URLSearchParams({ account: accountId });
  if (retryId) params.set("retry", retryId);
  if (isLocalProbeSkipped) params.set("skip_local_probes", "1");
  return fetchJson<CreateFormDefaults>(
    `/ui/api/create/form-defaults?${params.toString()}`,
  );
}

export function fetchLandingExtras(accountId: string): Promise<LandingExtras> {
  const params = new URLSearchParams({ account: accountId });
  return fetchJson<LandingExtras>(
    `/ui/api/create/landing-extras?${params.toString()}`,
  );
}

export function fetchCreateAttemptDetail(
  createAttemptId: string,
): Promise<CreateAttemptDetail> {
  return fetchJson<CreateAttemptDetail>(
    `/ui/api/create/attempts/${encodeURIComponent(createAttemptId)}`,
  );
}

/** What the create front door answered: the HTTP status and its JSON body (or {} when it sent none). */
export interface CreateSubmitResult {
  status: number;
  data: Record<string, unknown>;
}

/**
 * POST a create request to the single create front door (``/api/v1/workspaces``).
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
  fetcher: (url: string, init?: RequestInit) => Promise<Response> = (
    url,
    init,
  ) => fetch(url, init),
  progress: OnboardingProgress = onboardingProgress,
): Promise<CreateSubmitResult> {
  try {
    const response = await fetcher("/api/v1/workspaces", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = (await response.json().catch(() => ({}))) as Record<
      string,
      unknown
    >;
    if (response.status === 202) progress.markComplete();
    return { status: response.status, data };
  } catch {
    return { status: 0, data: {} };
  }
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
    return await this.runAction(
      agentId,
      "RUNNING",
      `/api/v1/workspaces/${encodeURIComponent(agentId)}/start`,
    );
  }

  async stop(agentId: string): Promise<LifecycleActionResult> {
    return await this.runAction(
      agentId,
      "STOPPED",
      `/api/v1/workspaces/${encodeURIComponent(agentId)}/stop`,
    );
  }

  private async runAction(
    agentId: string,
    target: "RUNNING" | "STOPPED",
    url: string,
  ): Promise<LifecycleActionResult> {
    this.pendingTargetByAgentId.set(agentId, target);
    this.redraw();
    const result = await defaultFetchJson(url, { method: "POST" });
    if (!result.ok) this.pendingTargetByAgentId.delete(agentId);
    this.redraw();
    return result.ok ? { isOk: true } : { isOk: false, outcome: { status: result.status, body: result.body } };
  }
}

/** How a Start or Stop ended: the response is kept for a failure's details. */
export type LifecycleActionResult = { isOk: true } | { isOk: false; outcome: RequestOutcome };

// Creating-page watcher: status polling (authoritative) + the op-log
// SSE (live log lines only), port of creating.js. The op-log streams stay
// SSE by decision; only the chrome events moved to the channel.

/** What installing a create's app into its new workspace came to (AppInstallStatus in api_models.py). */
export interface AppInstallStatus {
  /** INSTALLED, or why not (an AppInstallResult value). */
  result: string;
  /** The server's sentence for the result. */
  message: string;
  /** The installer's own words on anything short of an install; "" when it gave none. */
  detail: string;
}

export interface CreateOperationStatus {
  status?: string;
  redirect_url?: string;
  error?: string;
  error_kind?: string;
  quota_refusal?: CreateAttemptQuotaRefusal | null;
  provider_remediation?: string | null;
  progress?: OperationProgress | null;
  app_install?: AppInstallStatus | null;
}

export interface CreateAttemptWatcherHooks {
  /** What installing the attempt's app came to, every poll that carries it, and ahead of that poll's onDone. */
  onAppInstall?(appInstall: AppInstallStatus): void;
  onDone(redirectUrl: string): void;
  onFailed(failure: CreateAttemptFailure): void;
  onLogLines(lines: string[]): void;
  /** The attempt's progress as the poll carried it, every poll that carries one. */
  onProgress(progress: OperationProgress): void;
}

/** How often an attempt's status is polled while it is being built. */
export const STATUS_POLL_INTERVAL_MS = 2000;
/**
 * How often it is polled while the new workspace boots or its app is installed: DONE comes the moment
 * that ends, and the way into the workspace starts on the poll that sees it.
 */
export const READY_WAIT_STATUS_POLL_INTERVAL_MS = 250;
/** A status read that has not answered by now is dropped, so one hung request cannot end the polling. */
export const STATUS_POLL_TIMEOUT_MS = 10_000;

/** How often the status is polled after a poll that answered `status`. */
export function statusPollIntervalMs(status: string | undefined): number {
  return status === "WAITING_FOR_READY" || status === "INSTALLING_APP"
    ? READY_WAIT_STATUS_POLL_INTERVAL_MS
    : STATUS_POLL_INTERVAL_MS;
}

export class CreateAttemptWatcher {
  readonly createAttemptId: string;
  private readonly hooks: CreateAttemptWatcherHooks;
  private pollTimer: ReturnType<typeof setInterval> | null = null;
  private pollIntervalMs = STATUS_POLL_INTERVAL_MS;
  /** One status read at a time, so answers apply in order and none lands after the terminal one. */
  private isPollInFlight = false;
  private source: EventSource | null = null;
  private isStopped = false;

  constructor(createAttemptId: string, hooks: CreateAttemptWatcherHooks) {
    this.createAttemptId = createAttemptId;
    this.hooks = hooks;
  }

  start(): void {
    this.pollOnce();
    this.pollEvery(STATUS_POLL_INTERVAL_MS);
    this.source = new EventSource(
      `/api/v1/workspaces/operations/create/${encodeURIComponent(this.createAttemptId)}/logs`,
    );
    this.source.onmessage = (event) => {
      let data: { done?: boolean; log?: string };
      try {
        data = JSON.parse(event.data as string) as {
          done?: boolean;
          log?: string;
        };
      } catch {
        return;
      }
      if (data.done) {
        this.source?.close();
        this.source = null;
      } else if (typeof data.log === "string") {
        this.hooks.onLogLines([data.log]);
      }
    };
    this.source.onerror = () => {
      this.source?.close();
      this.source = null;
    };
  }

  stop(): void {
    this.isStopped = true;
    this.stopPolling();
    this.source?.close();
    this.source = null;
  }

  applyStatus(data: CreateOperationStatus | null): void {
    if (this.isStopped || data === null) return;
    const progress = progressOf(data);
    if (progress !== null) this.hooks.onProgress(progress);
    if (data.app_install) this.hooks.onAppInstall?.(data.app_install);
    if (data.status === "DONE" && data.redirect_url) {
      this.stopPolling();
      this.hooks.onDone(data.redirect_url);
      return;
    }
    if (data.status === "FAILED") {
      this.stopPolling();
      this.hooks.onFailed({
        error: data.error ?? "",
        errorKind: data.error_kind ?? "",
        quotaRefusal: data.quota_refusal ?? null,
        providerRemediation: data.provider_remediation ?? "",
      });
      return;
    }
    const intervalMs = statusPollIntervalMs(data.status);
    if (this.pollTimer !== null && intervalMs !== this.pollIntervalMs) this.pollEvery(intervalMs);
  }

  private pollEvery(intervalMs: number): void {
    this.stopPolling();
    this.pollIntervalMs = intervalMs;
    this.pollTimer = setInterval(() => this.pollOnce(), intervalMs);
  }

  private stopPolling(): void {
    if (this.pollTimer !== null) clearInterval(this.pollTimer);
    this.pollTimer = null;
  }

  private pollOnce(): void {
    if (this.isPollInFlight) return;
    this.isPollInFlight = true;
    const abort = new AbortController();
    const abortTimer = setTimeout(() => abort.abort(), STATUS_POLL_TIMEOUT_MS);
    fetch(
      `/api/v1/workspaces/operations/create/${encodeURIComponent(this.createAttemptId)}`,
      {
        credentials: "same-origin",
        signal: abort.signal,
      },
    )
      .then((response) =>
        response.ok
          ? (response.json() as Promise<CreateOperationStatus>)
          : null,
      )
      .then((data) => {
        this.applyStatus(data);
        m.redraw();
      })
      .catch(() => undefined)
      .finally(() => {
        clearTimeout(abortTimer);
        this.isPollInFlight = false;
      });
  }
}
