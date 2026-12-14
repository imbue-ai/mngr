// Model for a workspace's pages in Settings: the load of what they show (the
// platform's `workspace.settings.options`), the workspace's own settings
// actions (rename / color / account / lifecycle), and the Sharing pages'
// model, which this load constructs.

import m from "mithril";
import type { ErrorRemedy } from "../generated/ui";
import { askComputer } from "../platform/adapter";
import type { PlatformAdapter } from "../platform/adapter";
import {
  MANAGED_FROM_DESKTOP_CODE,
  NEWER_WORKSPACE_CODE,
} from "../platform/workspace/refusals";
import type { WorkspaceSettingsOptions } from "../platform/workspace/settingsOptions";
import { getPlatform } from "../platform/current";
import {
  NO_RESPONSE_SENTENCE,
  TextResponseBody,
  errorCodeFromBody,
  errorFromResponse,
  errorFromSentenceResponse,
  errorMessageFromBody,
  fallbackErrorSentence,
  isRequestFailureReportable,
  reasonFromBody,
  responseDetails,
  routeSentenceFromBody,
} from "./errors";
import { isReconnectNeeded, reconnectError } from "./reconnect";
import type {
  RequestOutcome,
  ResponseBody,
  UserFacingError,
} from "./errors";
import type {
  MachineSizeDimension,
  MachineSizeDraft,
  MachineSizeNumbers,
} from "./machineSize";
import { parseMachineSizeNumber } from "./machineSize";
import { SharePanelModel } from "./sharePanel";
import type { SharePanelModelOptions } from "./sharePanel";

/** What `lifecycle.workspaces.machineSize` answers: the local backend's
 * GET /ui/api/workspaces/<id>/machine-size (ui_api_options.py) for a machine
 * on the computer's own providers, and the connector's own account of an
 * Imbue Cloud machine (platform/lifecycle/machineSize.ts). */
export interface WorkspaceMachineSizeData extends MachineSizeNumbers {
  is_available: boolean;
  /** Whether an unavailable size is one the app failed to read (the connector
   * could not answer for the machine) rather than one the provider does not report. */
  is_read_failed?: boolean;
  /** CPUs; null when unknown, or not shown (Imbue Cloud, whose count does not follow a resize). */
  cpu_count: number | null;
  /** Whether this page can change the machine's size (local docker and lima
   * machines, and an Imbue Cloud machine on an account offered the resize). */
  is_resizable: boolean;
  /** Whether the data disk can be grown from this page (lima and Imbue Cloud). */
  is_disk_resizable: boolean;
  /** Whether this answer carries the size but not yet whether it can be changed:
   * a second read that asks for the resize offer says (Imbue Cloud, whose
   * offer is a further connector read). */
  is_resize_offer_pending?: boolean;
  /** Whether the app is restarting the machine right now (a host recovery is running). */
  is_restart_in_progress?: boolean;
  /** A size recorded for the machine's next restart (Imbue Cloud); absent
   * for a machine whose provider applies a resize at once. */
  target_memory_gb?: number | null;
  target_disk_gb?: number | null;
  is_restart_needed_to_apply?: boolean;
  /** Whether the machine is running, so a restart would apply a pending size now; absent when unknown. */
  is_running?: boolean | null;
  /** Whether the machine is mid stop or start, during which a resize is refused (Imbue Cloud). */
  is_transitioning?: boolean;
  /** The RAM sizes an Imbue Cloud machine may be set to within its plan, its
   * current size included; empty (or absent) for a machine sized by free numbers. */
  memory_choices_gb?: number[];
  /** Whether the plan's quota, not the fleet's largest size, bounds the choices. */
  is_memory_capped_by_plan?: boolean;
  plan_memory_limit_gb?: number | null;
  other_machines_memory_gb?: number | null;
  /** The largest data disk the machine may be grown to within its plan (Imbue Cloud). */
  max_disk_gb?: number | null;
  plan_disk_limit_gb?: number | null;
  other_machines_disk_gb?: number | null;
}

/** Whether the machine's RAM is picked from a list of sizes its plan allows (Imbue Cloud)
 * rather than typed as a free number (docker, lima). */
export function isMachineSizePickedFromChoices(
  size: WorkspaceMachineSizeData,
): boolean {
  return (size.memory_choices_gb?.length ?? 0) > 0;
}

/** The dimensions the settings page may change for the machine, in the order its fields are drawn. */
export function resizableMachineSizeDimensions(
  size: WorkspaceMachineSizeData,
): MachineSizeDimension[] {
  const withDisk = (
    dimensions: MachineSizeDimension[],
  ): MachineSizeDimension[] =>
    size.is_disk_resizable ? [...dimensions, "disk_gb"] : dimensions;
  return isMachineSizePickedFromChoices(size)
    ? withDisk(["memory_gb"])
    : withDisk(["cpu_count", "memory_gb"]);
}

/** The smallest data disk the machine may be given: its current size, since the disk only grows. */
export function minimumMachineDiskGb(size: WorkspaceMachineSizeData): number {
  return size.disk_gb === null ? 1 : Math.round(size.disk_gb);
}

/**
 * Why a typed size for a machine sized from choices could not be recorded:
 * a RAM size off the plan's list, or a disk outside its grow-only range.
 * Null when the draft is within bounds (or the machine is sized by free
 * numbers, whose provider is the judge).
 */
export function machineSizeDraftError(
  size: WorkspaceMachineSizeData,
  draft: MachineSizeDraft,
): string | null {
  if (!isMachineSizePickedFromChoices(size)) return null;
  const choices = size.memory_choices_gb ?? [];
  const memory = parseMachineSizeNumber(draft.memory_gb);
  if (
    draft.memory_gb.trim() !== "" &&
    (memory === null || !choices.includes(memory))
  ) {
    return `Pick one of the RAM sizes offered (up to ${choices[choices.length - 1]} GB).`;
  }
  if (size.is_disk_resizable && draft.disk_gb.trim() !== "") {
    const disk = parseMachineSizeNumber(draft.disk_gb);
    const current = minimumMachineDiskGb(size);
    const max = size.max_disk_gb ?? null;
    if (disk === null || disk < current) {
      return `The disk only grows: enter a whole number of at least ${current} GB.`;
    }
    if (max !== null && disk > max) {
      return `Your plan allows a disk of up to ${max} GB for this machine.`;
    }
  }
  return null;
}

/** Body of POST /api/v1/workspaces/<id>/machine-size. */
export interface MachineSizeChangeBody {
  cpu_count?: number;
  memory_gb?: number;
  disk_gb?: number;
}

/** Response shape of POST /api/v1/workspaces/<id>/machine-size. */
export interface MachineSizeChangeResponse {
  is_restart_dispatched: boolean;
  operation_id: string | null;
}

/** The pending size a restart would apply ("16 GB RAM · 56 GB disk"), falling
 * back to the current value for the factor that has no pending target; "" when
 * no restart is needed. */
export function formatPendingMachineSize(
  size: WorkspaceMachineSizeData,
): string {
  if (!size.is_restart_needed_to_apply) return "";
  const pendingMemory = size.target_memory_gb ?? size.memory_gb;
  const pendingDisk = size.target_disk_gb ?? size.disk_gb;
  const parts: string[] = [];
  if (pendingMemory !== null) parts.push(`${pendingMemory} GB RAM`);
  if (pendingDisk !== null) parts.push(`${pendingDisk} GB disk`);
  return parts.join(" · ");
}

/**
 * The resize request a draft asks for: only the dimensions the machine can
 * change, each a whole positive number; a dimension left empty keeps its
 * current value. Null when a filled field is not such a number, or when
 * nothing differs from the current size.
 */
export function machineSizeChangeBody(
  size: WorkspaceMachineSizeData,
  draft: MachineSizeDraft,
): MachineSizeChangeBody | null {
  const body: MachineSizeChangeBody = {};
  for (const dimension of resizableMachineSizeDimensions(size)) {
    if (draft[dimension].trim() === "") continue;
    const value = parseMachineSizeNumber(draft[dimension]);
    if (value === null) return null;
    const current = size[dimension];
    if (current !== null && Math.round(current) === value) continue;
    body[dimension] = value;
  }
  return Object.keys(body).length === 0 ? null : body;
}

/** Whether the draft fills at least one resizable field and every filled one
 * is a valid size equal to the current one, i.e. it asks for the size the
 * machine already has. */
function isMachineSizeDraftUnchanged(
  size: WorkspaceMachineSizeData,
  draft: MachineSizeDraft,
): boolean {
  const filled = resizableMachineSizeDimensions(size).filter(
    (dimension) => draft[dimension].trim() !== "",
  );
  return (
    filled.length > 0 &&
    filled.every((dimension) => {
      const value = parseMachineSizeNumber(draft[dimension]);
      const current = size[dimension];
      return (
        value !== null && current !== null && Math.round(current) === value
      );
    })
  );
}

/** One user's identity record as the connector serves it (email only when verified). */
export interface IdentityRecord {
  user_id: string;
  email: string | null;
  display_name: string | null;
  profile_picture_url: string | null;
}

export interface SharingGrantList {
  /** Grantee account ids (matched first by the gateway). Absent on documents
   * written before user-id grants existed. */
  users?: string[];
  /** Invites: an address the gateway upgrades to an account id on first visit. */
  emails: string[];
  email_domains: string[];
}

export interface SharingGrantsDocument {
  workspace: SharingGrantList;
  services: Record<string, SharingGrantList>;
}

/** One app of a workspace that can be shared by itself, as the workspace
 * names it. */
export interface ShareableApp {
  /** The app's registered name, which its grants are keyed by. */
  name: string;
  /** The app's origin label; "" for an app that has none yet. */
  label: string;
  /** What a person reads for the app; "" when it registered without one. */
  display_name: string;
  /** Whether the app is part of the workspace itself, which the panel lists
   * apart from the apps it offers up front. */
  is_system: boolean;
}

export interface MachineSharingResponse {
  /** What Imbue Cloud knows the workspace's share by. */
  host_id?: string;
  /** The apps that can be shared by themselves, as the workspace itself
   * lists them; absent from a document that was not read from the workspace's
   * own route. */
  shareable_apps?: ShareableApp[];
  enabled: boolean;
  /** The share's base URL (https://<workspace domain>/). The bare domain does
   * not route: a target's link is https://<label>.<workspace domain>/. */
  url: string | null;
  workspace_domain?: string | null;
  region?: string | null;
  last_tunnel_login_at?: string | null;
  cert_not_after?: string | null;
  /** Whether the share stands on an address its tier no longer serves, so
   * that it has to be moved before its links work again. */
  needs_reshare?: boolean;
  grants: SharingGrantsDocument | null;
  /** Public origin label per share target, as the backend currently knows
   * them; a target absent here has no link yet. */
  service_labels?: Record<string, string>;
  /** Registered SVG icon markup per app share target, from a platform whose
   * read of the workspace's options names none. */
  service_icons?: Record<string, string>;
  /** Identity record per granted account id the backend knows; an id absent
   * here renders as the bare id. */
  identities?: Record<string, IdentityRecord>;
  /** Set only on the read that moved the share off a content domain the tier
   * retired: the domain it lived at before. */
  migrated_domain_from?: string | null;
  /** Whether the document has reached Imbue Cloud's centralized grants table,
   * which invitations are made from: false when the push did not land (the
   * next save or load sends it again), null while the workspace is
   * unpublished, absent from desktops that predate invitations. */
  grants_synced?: boolean | null;
  /** True on the document the local read answers, built without asking Imbue
   * Cloud: `enabled` then says only that the workspace holds share materials,
   * `url` is present only when Imbue Cloud named the share's domain earlier,
   * and the outcomes and `grants_synced` are not known yet. */
  is_connector_pending?: boolean;
  /** Set when the share status could not be told apart from "not shared":
   * UNREADABLE (Imbue Cloud or the accounts could not be read) or
   * OWNER_SIGNED_OUT. `enabled` is then false but not known. */
  publication_unknown_reason?: string | null;
  /** What the granter may learn about each open user or email grant, as Imbue
   * Cloud answered it on this operation's push. Null or absent when nothing was
   * pushed (unpublished, a failed push, a desktop or connector that predates
   * it): the panel then reads GET .../invitation-outcomes itself. */
  invitation_outcomes?: InvitationOutcomeEntry[] | null;
}

/** One row of Imbue Cloud's GET /shares/{host_id}/invitation-outcomes: what the
 * granter may learn about an open user or email grant. */
export interface InvitationOutcomeEntry {
  kind: string;
  /** The account id of a user grant, the address of an email grant. */
  value: string;
  /** The share target, the whole workspace under its service name. */
  app: string;
  /** invited, could_not_invite, or joined; null when nothing is known. */
  outcome: string | null;
  invited_at?: string | null;
  joined_at?: string | null;
  last_visited_at?: string | null;
}

/** What Imbue Cloud answers POST /shares/{host_id}/invitations. */
export interface InvitationResultResponse {
  /** invited, could_not_invite, over_allowance, or too_soon. */
  outcome: string;
  invited_at?: string | null;
}

/** What Imbue Cloud answers POST /shares/{host_id}/mobile-access-link. */
export interface MobileAccessLinkResponse {
  /** sent or failed. */
  outcome: string;
  /** The signed-in account's own address the message went to. */
  recipient_email?: string;
  sent_at?: string | null;
}

/** One visiting agent's grant as the workspace reports it (never its key or token). */
export interface VisitingAgentEntry {
  agent_id: string;
  name: string;
  fingerprint: string;
  /** "workspace" (every origin, exec authority) or the app names the grant admits. */
  scope: string | string[];
  /** Who invited it: `user:<id>` or `agent:<id>`. */
  granter: string;
  created_at: string;
  expires_at: string | null;
  last_seen_at: string | null;
}

export interface VisitingAgentsResponse {
  agents: VisitingAgentEntry[];
  /** What the workspace's agent access can do beyond inviting, listing and
   * revoking, by the name its template gives each. A workspace whose
   * template is from before the list names none. */
  operations?: string[];
}

/** What changing an agent's apps came to: the grant as it now stands, or the
 * id of the grant that went with its last app. */
export interface VisitingAgentEditResponse {
  agent: VisitingAgentEntry | null;
  revoked: string | null;
}

/** One invite still waiting to be joined with (never its code). */
export interface VisitingAgentPendingInvite {
  invite_id: string;
  scope: string | string[];
  /** Who minted it: `user:<id>` or `agent:<id>`. */
  granter: string;
  name_hint: string;
  created_at: string;
  expires_at: string;
  grant_expires_at: string | null;
}

export interface VisitingAgentPendingInvitesResponse {
  invites: VisitingAgentPendingInvite[];
}

/** A minted one-time code and the instruction block to hand the agent. */
export interface VisitingAgentInviteResponse {
  /** The id the invite is listed and cancelled by; absent from a workspace
   * whose template gives invites none. */
  invite_id?: string;
  code: string;
  expires_at: string;
  scope: string | string[];
  auth_origin: string;
  instructions: string;
}

/** Response shape of GET /api/v1/workspace-sharing/<id>/readiness. */
export interface SharingReadinessResponse {
  ready?: boolean;
  cert_not_after?: string | null;
  last_tunnel_login_at?: string | null;
  service_labels?: Record<string, string>;
  /** The workspace gateway's own bring-up report while the link is not live. */
  gateway_state?: string | null;
  gateway_error?: string | null;
  gateway_is_support_needed?: boolean | null;
  gateway_failed_attempt_count?: number | null;
  gateway_next_retry_at?: string | null;
}

export type ShareLoadStatus = "idle" | "loading" | "load_failed" | "ready";
/** Schedules `refresh` for later and returns how to cancel it. */
export type ScheduleRefresh = (refresh: () => void) => () => void;

/** How long the page waits between re-reads of a restarting machine's size. */
const MACHINE_SIZE_REFRESH_MS = 10_000;

function defaultScheduleRefresh(refresh: () => void): () => void {
  const timer = setTimeout(refresh, MACHINE_SIZE_REFRESH_MS);
  return () => clearTimeout(timer);
}

/** Our sentence for a resize refusal whose reason the route names; null
 * for the fallback sentence. */
function resizeRefusalSentence(reason: string | null): string | null {
  switch (reason) {
    case "SIZE_REFUSED":
      return "This machine couldn't be resized to that size.";
    case "PLAN_LIMIT":
      return "Your plan doesn't have room for this size right now. Pick a smaller size.";
    case "NOT_LINKED":
      return "Link this workspace to your Imbue Cloud account before resizing its machine.";
    default:
      return null;
  }
}

/** What a refused Remove workspace leaves the user to do: press it again, go
 * back to the list, or the app's shared remedy its sentence names. */
export type DestroyRefusalRemedy =
  | Extract<ErrorRemedy, "RESTART_APP" | "UPDATE_APP">
  | "retry"
  | "back-to-workspaces";

export interface DestroyRefusal {
  error: UserFacingError;
  isBugReportOffered: boolean;
  remedy: DestroyRefusalRemedy;
}

/** How a refused Remove workspace is told: our sentence for the route's reason. */
export function destroyDispatchFailureFor(
  outcome: RequestOutcome,
): DestroyRefusal {
  const details = responseDetails(outcome);
  const told = (
    message: string,
    isBugReportOffered: boolean,
    remedy: DestroyRefusalRemedy,
  ): DestroyRefusal => ({
    error: { message, details },
    isBugReportOffered,
    remedy,
  });
  if (outcome.status === 0) return told(NO_RESPONSE_SENTENCE, false, "retry");
  if (isReconnectNeeded(outcome))
    return {
      error: reconnectError(outcome),
      isBugReportOffered: false,
      remedy: "RESTART_APP",
    };
  switch (errorCodeFromBody(outcome.body)) {
    case "WORKSPACE_MANAGEMENT_UNCONFIGURED":
      return told(
        "Imbue Studio couldn't remove this workspace. Restart Imbue Studio and try again. " +
          "If this persists, report a bug.",
        true,
        "RESTART_APP",
      );
    case "WORKSPACE_UNKNOWN":
      return told(
        "Imbue Studio can't find this workspace any more. It may already have been removed -- " +
          "go back to your workspaces to check.",
        false,
        "back-to-workspaces",
      );
    case "WORKSPACE_MACHINE_UNRESOLVED":
      return told(
        "Imbue Studio can't tell which machine this workspace is running on, so it can't remove it yet. " +
          "Try again in a minute. If this persists, report a bug.",
        true,
        "retry",
      );
    case "RECORD_TOO_NEW":
      return told(
        "This workspace was set up by a newer version of Imbue Studio. *Update Imbue Studio to remove it.*",
        false,
        "UPDATE_APP",
      );
    case MANAGED_FROM_DESKTOP_CODE:
      return told(
        routeSentenceFromBody(
          outcome.body,
          "This workspace is removed from the Imbue Studio desktop app.",
        ),
        false,
        "back-to-workspaces",
      );
    default:
      return told(
        fallbackErrorSentence("Couldn't start removing this workspace"),
        true,
        "retry",
      );
  }
}

/** Load + action state for the Workspace settings panes. */
export class WorkspaceOptionsModel {
  readonly agentId: string;
  status: "loading" | "load_failed" | "ready" = "loading";
  data: WorkspaceSettingsOptions | null = null;
  share: SharePanelModel | null = null;
  /** The machine's size as last read; null until (and unless) it loads. */
  machineSize: WorkspaceMachineSizeData | null = null;
  /** Where the size stands before it is held in `machineSize`: still being read,
   * not reported for this machine (the server's answer), or not readable at all
   * (the read itself failed); "ready" once held. */
  machineSizeState: "loading" | "unavailable" | "load_failed" | "ready" =
    "loading";
  /** Whether the read that says if the size can be changed is still in flight (Imbue Cloud). */
  isResizeOfferLoading = false;
  loadError: UserFacingError | null = null;
  /** The load was refused because this window's login lapsed. */
  isLoadReconnectNeeded = false;
  /** Whether `loadError` asks for a bug report: not for a lapsed login or
   * a load that got no answer. */
  isLoadErrorReportable = true;
  /** A resize refused for a reason the user can act on (the draft, another
   * operation); drawn as plain helper text. */
  resizeRefusal = "";
  resizeError: UserFacingError | null = null;
  /** Whether `resizeError` asks for a bug report: not for a refusal that
   * says what to do (the plan's limit, a workspace with no account) or a
   * request that got no answer. */
  isResizeErrorReportable = true;
  /** Whether the resize was refused because the workspace has no Imbue Cloud
   * account linked, which the Account settings fix. */
  isResizeAccountLinkNeeded = false;
  /** What the last resize did when nothing else on the page says it: a size recorded for a stopped machine's next start; "" when none. */
  resizeNotice = "";
  isResizeBusy = false;
  /** Whether the restart that applies a recorded size is being dispatched. */
  isRestartBusy = false;
  /** Whether this page dispatched a restart the app has not yet reported finished. */
  isRestartDispatched = false;
  private machineSizeReadCount = 0;
  private cancelMachineSizeRefresh: (() => void) | null = null;
  private isDisposed = false;

  /** A name refused for a reason the user can fix (empty, taken, invalid). */
  renameRefusal = "";
  renameError: UserFacingError | null = null;
  /** The rename was refused because this window's login lapsed. */
  isRenameReconnectNeeded = false;
  /** Whether `renameError` asks for a bug report: not for a lapsed login or
   * a request that got no answer. */
  isRenameErrorReportable = true;
  isRenameSaving = false;
  /** A color the route refused for a reason it names (a bad hex, a
   * workspace it can't reach). */
  colorRefusal = "";
  colorError: UserFacingError | null = null;
  /** Whether `colorError` asks for a bug report: not when no answer came. */
  isColorErrorReportable = true;
  /** The latest color pick not yet confirmed saved, shown in place of the saved one; null when none. */
  pendingColor: string | null = null;
  lastSavedColor = "";
  private colorPickCount = 0;
  accountError: UserFacingError | null = null;
  /** The link change was refused because this window's login lapsed. */
  isAccountReconnectNeeded = false;
  /** Whether `accountError` asks for a bug report: not for a lapsed login or
   * a request that got no answer. */
  isAccountErrorReportable = true;
  isAccountBusy = false;
  destroyFailure: DestroyRefusal | null = null;
  isDestroyPending = false;

  private readonly platform: PlatformAdapter;
  private readonly redrawImpl: () => void;
  private readonly shareOverrides: Partial<SharePanelModelOptions>;
  private readonly scheduleRefreshImpl: ScheduleRefresh;

  constructor(
    agentId: string,
    dependencies: {
      platform?: PlatformAdapter;
      redraw?: () => void;
      shareOverrides?: Partial<SharePanelModelOptions>;
      /** How a later re-read of the size is scheduled while the machine restarts (a timer by default). */
      scheduleRefresh?: ScheduleRefresh;
    } = {},
  ) {
    this.agentId = agentId;
    this.platform = dependencies.platform ?? getPlatform();
    this.redrawImpl = dependencies.redraw ?? m.redraw;
    this.shareOverrides = dependencies.shareOverrides ?? {};
    this.scheduleRefreshImpl =
      dependencies.scheduleRefresh ?? defaultScheduleRefresh;
  }

  /** Whether the machine is restarting: dispatched from this page, or reported running by the app. */
  get isRestartInProgress(): boolean {
    return (
      this.isRestartDispatched ||
      this.machineSize?.is_restart_in_progress === true
    );
  }

  async load(): Promise<void> {
    this.status = "loading";
    this.redrawImpl();
    const result = await this.platform.workspace.settings.options(this.agentId);
    if (!result.ok) {
      this.status = "load_failed";
      this.isLoadReconnectNeeded = isReconnectNeeded(result);
      this.isLoadErrorReportable =
        !this.isLoadReconnectNeeded && isRequestFailureReportable(result);
      this.loadError = this.isLoadReconnectNeeded
        ? reconnectError(result)
        : errorFromResponse("Couldn't load this workspace's settings", result);
      this.redrawImpl();
      return;
    }
    const data = result.body;
    this.data = data;
    this.lastSavedColor = data.color;
    this.share?.dispose();
    this.share = new SharePanelModel({
      hostId: data.host_id,
      agentId: data.agent_id || this.agentId,
      granterEmail: data.account_email,
      ownerAccountId: data.current_account?.user_id ?? null,
      ownerAbsence: data.sharing_owner_absence ?? null,
      ownerFailure: data.sharing_owner_failure ?? null,
      workspaceName: data.workspace_name ?? null,
      publicEmailDomains: data.public_email_domains,
      grantableEmailDomain: data.grantable_email_domain,
      wholeService: data.whole_service,
      appServices: data.app_services,
      systemServices: data.system_services,
      serviceLabels: data.service_labels,
      serviceIcons: data.service_icons,
      serviceDisplayNames: data.service_display_names,
      platform: this.platform,
      redraw: this.redrawImpl,
      ...this.shareOverrides,
    });
    this.status = "ready";
    this.redrawImpl();
    void this.share.load();
    void this.loadMachineSize();
  }

  /**
   * Fetch the machine's size lazily, in two reads when the second is slow:
   * the size itself first, then (for an Imbue Cloud machine) what it may be
   * resized to, which is a further read of the connector.
   * The section shows the size as soon as the first read lands and a
   * loading state in place of the controls until the second does. A failed
   * read leaves whatever was last known; before anything is known it says
   * whether the size is not reported or could not be read, rather than
   * hiding the section.
   */
  async loadMachineSize(): Promise<void> {
    const readId = ++this.machineSizeReadCount;
    // A new read abandons the previous read's offer fetch, if one is in flight.
    this.isResizeOfferLoading = false;
    const isCurrent = await this.readMachineSize(readId);
    if (!isCurrent) return;
    // The re-read that follows a restart is armed once the whole read has
    // settled, whatever its outcome: a read that fails mid-restart must not
    // strand the page, and a re-read must not overlap the slow offer read
    // (it would supersede it, and the offer would never land).
    if (this.isRestartInProgress && this.cancelMachineSizeRefresh === null) {
      this.cancelMachineSizeRefresh = this.scheduleRefreshImpl(() => {
        this.cancelMachineSizeRefresh = null;
        void this.loadMachineSize();
      });
    }
    this.redrawImpl();
  }

  /** The one or two fetches of a read; resolves to whether `readId` is still the current read. */
  private async readMachineSize(readId: number): Promise<boolean> {
    const result = await this.platform.lifecycle.workspaces.machineSize(this.agentId, false);
    if (!this.isCurrentMachineSizeRead(readId)) return false;
    const size = result.ok ? (result.body as WorkspaceMachineSizeData) : null;
    if (size === null || !size.is_available) {
      if (this.machineSize === null) {
        this.machineSizeState =
          size === null || size.is_read_failed === true
            ? "load_failed"
            : "unavailable";
      } else if (this.machineSize.is_resize_offer_pending === true) {
        // The held size's offer fetch was abandoned when this read started,
        // and this read did not answer: nothing is checking the offer any
        // more, so the size stays read-only rather than "being checked".
        this.machineSize = {
          ...this.machineSize,
          is_resize_offer_pending: false,
        };
      }
      // A size the server cannot show still says whether the app is restarting the machine.
      if (size !== null) this.followRestartReport(size);
      return true;
    }
    this.takeMachineSize(size);
    if (size.is_resize_offer_pending !== true) return true;
    this.isResizeOfferLoading = true;
    this.redrawImpl();
    const offer = await this.platform.lifecycle.workspaces.machineSize(this.agentId, true);
    if (!this.isCurrentMachineSizeRead(readId)) return false;
    this.isResizeOfferLoading = false;
    const offered = offer.ok ? (offer.body as WorkspaceMachineSizeData) : null;
    if (offered !== null && offered.is_available) {
      this.takeMachineSize(offered);
      return true;
    }
    // An offer that cannot be read leaves the size read-only, as the
    // platform's read itself answers when the connector does not say what
    // the machine may be resized to; a size that cannot be shown still says
    // whether the app is restarting the machine.
    this.takeMachineSize({ ...size, is_resize_offer_pending: false });
    if (offered !== null) this.followRestartReport(offered);
    return true;
  }

  /** Whether a read is still the one whose answer the page shows: not superseded, and the page not left. */
  private isCurrentMachineSizeRead(readId: number): boolean {
    return readId === this.machineSizeReadCount && !this.isDisposed;
  }

  private takeMachineSize(size: WorkspaceMachineSizeData): void {
    this.machineSize = size;
    this.machineSizeState = "ready";
    this.followRestartReport(size);
  }

  /** Let go of the restart once the app reports none running: it registers a
   * restart before it answers the dispatch, so a read that reports none means
   * the one this page dispatched, or the one a held size reported, is over. */
  private followRestartReport(size: WorkspaceMachineSizeData): void {
    if (size.is_restart_in_progress !== false) return;
    this.isRestartDispatched = false;
    if (this.machineSize?.is_restart_in_progress === true) {
      this.machineSize = { ...this.machineSize, is_restart_in_progress: false };
    }
  }

  private clearResizeError(): void {
    this.resizeError = null;
    this.isResizeErrorReportable = true;
    this.isResizeAccountLinkNeeded = false;
  }

  /**
   * Resize the machine to the draft. Resolves to whether the size was
   * recorded. A local machine that was running is restarted by the app and
   * the section says so; an Imbue Cloud size waits for a restart the section
   * offers; only a stopped local machine's recorded size gets a notice here.
   */
  async resizeMachine(draft: MachineSizeDraft): Promise<boolean> {
    const size = this.machineSize;
    if (size === null) return false;
    this.resizeRefusal = "";
    this.clearResizeError();
    this.resizeNotice = "";
    const draftError = machineSizeDraftError(size, draft);
    const body =
      draftError === null ? machineSizeChangeBody(size, draft) : null;
    if (body === null) {
      this.resizeRefusal =
        draftError ??
        (isMachineSizeDraftUnchanged(size, draft)
          ? "That's already this machine's size."
          : "Enter a new size as whole numbers of at least 1.");
      this.redrawImpl();
      return false;
    }
    this.isResizeBusy = true;
    this.redrawImpl();
    const result = await this.platform.lifecycle.workspaces.resize(this.agentId, body);
    this.isResizeBusy = false;
    if (!result.ok) {
      const reason = reasonFromBody(result.body);
      if (reason === "OPERATION_IN_PROGRESS") {
        this.resizeRefusal = errorMessageFromBody(result.body, "");
      } else {
        this.resizeError = errorFromResponse(
          "Couldn't resize this machine",
          result,
          { plainReason: resizeRefusalSentence(reason) },
        );
        this.isResizeErrorReportable =
          reason !== "PLAN_LIMIT" &&
          reason !== "NOT_LINKED" &&
          isRequestFailureReportable(result);
        this.isResizeAccountLinkNeeded = reason === "NOT_LINKED";
      }
      this.redrawImpl();
      return false;
    }
    const outcome = result.body as MachineSizeChangeResponse;
    // A restart under way, or an Imbue Cloud size waiting for one, is said by
    // the section's own status once the size is re-read; only a size recorded
    // for a stopped local machine has nothing else to announce it.
    if (outcome.is_restart_dispatched) this.isRestartDispatched = true;
    this.resizeNotice =
      outcome.is_restart_dispatched || isMachineSizePickedFromChoices(size)
        ? ""
        : "The new size is recorded. It applies when the machine next starts.";
    // What the page shows is what discovery reports, which follows the record
    // on its next pass; re-read rather than trusting the draft.
    await this.loadMachineSize();
    this.redrawImpl();
    return true;
  }

  /**
   * Restart the machine now so its recorded size takes effect: the same host
   * restart the recovery card dispatches (an Imbue Cloud restart backs the
   * machine's disks up before it comes back). Resolves to whether the restart
   * was accepted; the shell's own surfaces follow it from there.
   */
  async restartMachineToApplySize(): Promise<boolean> {
    this.isRestartBusy = true;
    this.resizeRefusal = "";
    this.clearResizeError();
    this.resizeNotice = "";
    this.redrawImpl();
    const result = await this.platform.lifecycle.workspaces.restart(this.agentId);
    this.isRestartBusy = false;
    if (!result.ok) {
      // A 409 is another operation on this workspace, which the route names.
      const refusal =
        result.status === 409 && !(result.body instanceof TextResponseBody)
          ? errorMessageFromBody(result.body, "")
          : "";
      if (refusal !== "") {
        this.resizeRefusal = refusal;
      } else {
        this.resizeError = errorFromResponse(
          "Couldn't restart this machine",
          result,
        );
        this.isResizeErrorReportable = isRequestFailureReportable(result);
      }
      this.redrawImpl();
      return false;
    }
    // The restart was only dispatched (the 202 comes before the stop reaches
    // the connector), and the connector keeps reporting the machine running
    // with its size pending until the stop lands, which is exactly what would
    // offer the restart again. The page remembers the dispatch itself, and
    // re-reads until the app reports the restart over.
    this.isRestartDispatched = true;
    await this.loadMachineSize();
    this.redrawImpl();
    return true;
  }

  dispose(): void {
    this.isDisposed = true;
    this.share?.dispose();
    this.cancelMachineSizeRefresh?.();
    this.cancelMachineSizeRefresh = null;
  }

  async rename(newName: string): Promise<boolean> {
    const trimmed = newName.trim();
    this.renameError = null;
    if (!trimmed) {
      this.renameRefusal = "A workspace name is required.";
      this.redrawImpl();
      return false;
    }
    this.renameRefusal = "";
    this.isRenameSaving = true;
    this.redrawImpl();
    const result = await this.platform.lifecycle.workspaces.rename(this.agentId, trimmed);
    this.isRenameSaving = false;
    if (!result.ok) {
      const refusal = renameRefusalFor(result.status, result.body);
      if (refusal !== null) {
        this.renameRefusal = refusal;
      } else {
        this.isRenameReconnectNeeded = isReconnectNeeded(result);
        this.renameError = this.isRenameReconnectNeeded
          ? reconnectError(result)
          : errorFromResponse("Couldn't rename this workspace", result);
        this.isRenameErrorReportable =
          !this.isRenameReconnectNeeded && isRequestFailureReportable(result);
      }
      this.redrawImpl();
      return false;
    }
    if (this.data) this.data = { ...this.data, name: trimmed };
    this.redrawImpl();
    return true;
  }

  /**
   * Show a color pick at once and save it; resolves once this pick's save has answered.
   *
   * Every pick is sent the moment it is made: the server shows it in every
   * window as soon as it arrives, and writes the picks to the machine one at a
   * time, dropping any a newer pick replaced. Only the latest pick's answer
   * counts here: its failure is reported, and the shown color reverts to the
   * saved one.
   */
  async pickColor(normalizedHex: string): Promise<void> {
    this.colorRefusal = "";
    this.colorError = null;
    if (this.pendingColor === null && normalizedHex === this.lastSavedColor) {
      this.redrawImpl();
      return;
    }
    const pick = ++this.colorPickCount;
    this.pendingColor = normalizedHex;
    this.redrawImpl();
    const result = await this.platform.lifecycle.workspaces.recolour(this.agentId, normalizedHex);
    if (pick !== this.colorPickCount) return;
    if (result.ok) {
      this.lastSavedColor = normalizedHex;
      if (this.data) this.data = { ...this.data, color: normalizedHex };
    } else {
      const refusal = colorRefusalFor(result.body);
      if (refusal !== null) {
        this.colorRefusal = refusal;
      } else {
        this.colorError = errorFromResponse(
          "Couldn't save this workspace's color",
          result,
        );
        this.isColorErrorReportable = isRequestFailureReportable(result);
      }
    }
    this.pendingColor = null;
    this.redrawImpl();
  }

  async setAccount(accountId: string | null): Promise<boolean> {
    this.isAccountBusy = true;
    this.accountError = null;
    this.redrawImpl();
    const result = await askComputer(this.platform, "hasComputer", (computer) =>
      computer.workspaceSettings.linkAccount(this.agentId, accountId),
    );
    this.isAccountBusy = false;
    if (!result.ok) {
      this.isAccountReconnectNeeded = isReconnectNeeded(result);
      this.accountError = this.isAccountReconnectNeeded
        ? reconnectError(result)
        : errorFromSentenceResponse(
            accountId === null
              ? "Couldn't unlink this workspace from its account"
              : "Couldn't link this workspace to the account",
            result,
          );
      this.isAccountErrorReportable =
        !this.isAccountReconnectNeeded && isRequestFailureReportable(result);
      this.redrawImpl();
      return false;
    }
    // The association changes the options payload wholesale (owner email
    // drives the share pane); reload rather than patching locally.
    await this.load();
    return true;
  }

  async destroy(): Promise<boolean> {
    this.isDestroyPending = true;
    this.destroyFailure = null;
    this.redrawImpl();
    const result = await this.platform.lifecycle.workspaces.destroy(this.agentId);
    this.isDestroyPending = false;
    if (!result.ok) {
      this.destroyFailure = destroyDispatchFailureFor(result);
      this.redrawImpl();
      return false;
    }
    return true;
  }
}

/** The sentence for a rename the route refused in words of its own: another
 * workspace has the name (the route names it as stored), a newer version of
 * the app wrote the workspace's record, or the route refused the name field
 * itself. Each sentence is already plain. */
function renameRefusalFor(status: number, body: ResponseBody): string | null {
  if (status === 409)
    return (
      errorMessageFromBody(body, "") ||
      "Another workspace already has this name. *Pick a different name.*"
    );
  const isNameField =
    status === 400 &&
    body !== null &&
    !(body instanceof TextResponseBody) &&
    body.field === "name";
  return isNameField ? errorMessageFromBody(body, "") || null : null;
}

/** The sentence for a color the route refused with a code it names; null
 * for any other failure. */
function colorRefusalFor(body: ResponseBody): string | null {
  // The refusal of a workspace this build is too old for says what to do.
  if (errorCodeFromBody(body) === NEWER_WORKSPACE_CODE)
    return errorMessageFromBody(body, "") || null;
  switch (errorMessageFromBody(body, "")) {
    case "invalid_hex":
      return INVALID_HEX_SENTENCE;
    case "not_primary":
      return "This agent isn't a workspace's primary agent; color can't be set.";
    case "stale_provider":
      return "This workspace is currently unreachable; try again later.";
    case "host_unreachable":
      return "Could not reach the machine host. Try again in a moment.";
    case "record_too_new":
      return "This workspace was set up by a newer version of Imbue Studio. *Update Imbue Studio to change its color.*";
    default:
      return null;
  }
}

export const INVALID_HEX_SENTENCE =
  "That hex value is not valid. Use #rrggbb or #rgb.";

/** Lenient hex normalizer, mirroring workspace_color.normalize_workspace_color. */
export function normalizeWorkspaceColorHex(raw: string): string | null {
  const trimmed = raw.trim().toLowerCase();
  const withHash = trimmed.startsWith("#") ? trimmed : `#${trimmed}`;
  const shortMatch = /^#([0-9a-f])([0-9a-f])([0-9a-f])$/.exec(withHash);
  if (shortMatch) {
    return `#${shortMatch[1]}${shortMatch[1]}${shortMatch[2]}${shortMatch[2]}${shortMatch[3]}${shortMatch[3]}`;
  }
  return /^#[0-9a-f]{6}$/.test(withHash) ? withHash : null;
}
