// The share panel's model: publication, the grants per target, and the
// coalesced writes that save them. Every edit lands here at once and its write
// runs behind it; one write is in flight per workspace, and each answers with
// the status document, read back over the edits that have not landed yet.
//
// The status document is read through the shared query client, so a panel
// opened again draws what it drew last time at once and reads afresh behind
// it; the switch is a mutation in the client's ledger, so a toggle outlives
// the panel that threw it and cancels the read it would otherwise race.

import type {
  Mutation,
  MutationCacheNotifyEvent,
  MutationKey,
  QueryClient,
  QueryKey,
} from "@tanstack/query-core";
import {
  MutationObserver as QueryMutationObserver,
  QueryObserver,
  matchMutation,
} from "@tanstack/query-core";
import type { PlatformAdapter } from "../platform/adapter";
import type { ConnectorClient } from "../platform/connector/client";
import { connectorFailureOf } from "../platform/connector/failure";
import { inviteAfterSendingGrants } from "../platform/connector/shareInvitations";
import { getPlatform } from "../platform/current";
import type { WorkspaceClient } from "../platform/workspace/client";
import type { SavedShareLink } from "../platform/workspace/sharing";
import { sharingOutcomeOfConnector } from "../platform/workspace/sharingFailures";
import type { SharingFailureReason } from "../platform/workspace/sharingFailures";
import {
  RESERVED_TARGET_PREFIXES,
  noOwnerFailure,
  unknownWorkspaceFailure,
} from "../platform/workspace/sharingOperations";
import type {
  SharingOwnerAbsence,
  SharingOwnerFailure,
  SharingSubject,
} from "../platform/workspace/sharingOperations";
import {
  WORKSPACE_GRANT_SCOPE,
  emailDomainRefusalMessage,
  emailRefusalMessage,
  normalizeGrantAddress,
  normalizeGrantDomain,
} from "../platform/workspace/shareGrantRules";
import { REWRITE_LIMIT } from "../platform/rebuiltWrite";
import type { GrantRefusal } from "../platform/workspace/shareGrantRules";
import m from "mithril";
import { getAppQueryClient } from "./queryClient";
import type {
  IdentityRecord,
  InvitationOutcomeEntry,
  InvitationResultResponse,
  MachineSharingResponse,
  MobileAccessLinkResponse,
  ShareLoadStatus,
  ShareableApp,
  SharingGrantList,
  SharingGrantsDocument,
  SharingReadinessResponse,
  VisitingAgentEditResponse,
  VisitingAgentEntry,
  VisitingAgentInviteResponse,
  VisitingAgentPendingInvite,
  VisitingAgentPendingInvitesResponse,
  VisitingAgentsResponse,
} from "./workspaceOptions";
import {
  AGENT_OPERATION_APPS_WRITE,
  AGENT_OPERATION_INVITES_CANCEL,
  AGENT_OPERATION_INVITES_READ,
} from "../platform/workspace/visitingAgents";
import type { VisitingAgentAppsChange } from "../platform/workspace/visitingAgents";
import type { RequestOutcome, RequestResult, ResponseBody } from "./errors";
import { TextResponseBody, reasonFromBody, responseDetails } from "./errors";
import type { ShareFailure, SharingOperation } from "./shareFailures";
import {
  shareFailureFrom,
  unknownPublicationFailure,
  unreadableGrantListFailure,
} from "./shareFailures";

const READINESS_FAST_INTERVAL_MS = 2000;
const READINESS_SLOW_INTERVAL_MS = 5000;
const READINESS_FAST_PHASE_MS = 30_000;
const READINESS_DEADLINE_MS = 5 * 60_000;

const SHARING_QUERY_SCOPE = "workspace-sharing";

/** The cache entry holding a workspace's status document. */
function sharingQueryKey(coordinate: string): QueryKey {
  return [SHARING_QUERY_SCOPE, coordinate];
}

/** The ledger entry under which a workspace's switch is thrown. */
function publicationMutationKey(coordinate: string): MutationKey {
  return [SHARING_QUERY_SCOPE, coordinate, "publication"];
}

/** A sharing route that answered with a failure; the panel words its own
 * sentence from the outcome. */
export class SharingRequestError extends Error {
  readonly outcome: RequestOutcome;

  constructor(outcome: RequestOutcome) {
    super(responseDetails(outcome));
    this.outcome = outcome;
  }
}

/** One throw of the switch, as its mutation remembers it: the token by which
 * an answer is told to be the newest attempt's, and the place of the write
 * among the panel's status requests. */
interface PublicationAttempt {
  readonly owner: SharePanelModel;
  readonly sequence: StatusSequence;
}

function isPublicationAttempt(value: unknown): value is PublicationAttempt {
  return (
    typeof value === "object" &&
    value !== null &&
    "owner" in value &&
    "sequence" in value
  );
}

// A document that did not reach Imbue Cloud is sent again by the next load.
const GRANTS_SYNC_RETRY_MS = 15_000;
const GRANTS_MOVED_REASON: SharingFailureReason = "GRANTS_MOVED";

/** The entries the panel's own check holds a typed one against: it has
 * already looked for a second copy among its rows. */
const NO_ENTRIES: ReadonlySet<string> = new Set();

/** `names`, with the ones `kept` already lists first and in its order. */
function inKeptOrder(kept: readonly string[], names: readonly string[]): string[] {
  return [
    ...kept.filter((name) => names.includes(name)),
    ...names.filter((name) => !kept.includes(name)),
  ];
}

/** What the panel says for each refusal an invite can come back with. The
 * allowance and the cooldown are named only at the moment of refusal (spec
 * P5, O5); every other code is the connector's own. */
const INVITE_REFUSAL_MESSAGES: Record<string, string> = {
  over_allowance:
    "Access granted, but you've reached your invitation email limit for now.",
  too_soon: "You invited this person too recently.",
  grants_out_of_date:
    "The permissions have not reached Imbue Cloud yet. Try again in a moment.",
  not_invitable: "This person has already joined.",
  not_published: "Turn on sharing before inviting anyone.",
  no_workspace_link:
    "This workspace's link isn't ready yet. Invite again in a minute.",
};

/** What the panel says when the route refuses: the target has no address to
 * send yet, whether because sharing is off or because it is still coming up.
 * Which of the two it is names an internal state, so the panel says neither. */
function mobileLinkNoAccessPointMessage(isWhole: boolean): string {
  return (
    `This ${isWhole ? "workspace" : "app"}'s link isn't ready yet. If you've just turned on sharing, ` +
    "try again in a few minutes."
  );
}

/** What the panel's mobile-link control is doing, as a single typed value so
 * exactly one of "idle", "in flight", "sent" and "refused" is ever on screen. */
export type MobileLinkState =
  | { readonly state: "idle" }
  | { readonly state: "sending" }
  /** Shown until the panel is loaded again, so the confirmation outlives the
   * redraw that follows the send. */
  | { readonly state: "sent"; readonly recipientEmail: string }
  | { readonly state: "refused"; readonly failure: ShareFailure };
/** What the visiting-agents section is doing about an invite: exactly one of
 * nothing, minting, holding a minted code, and refused is ever on screen. A
 * code carries the scope of the pane it was minted on (`target`), so only
 * that pane shows it; the other panes describe a different scope. */
export type VisitingAgentInviteState =
  | { readonly state: "idle" }
  | { readonly state: "minting" }
  | {
      readonly state: "minted";
      readonly target: string;
      readonly invite: VisitingAgentInviteResponse;
    }
  | {
      readonly state: "refused";
      readonly target: string;
      readonly failure: ShareFailure;
    };

/** How far the visiting-agent list has got. */
export type VisitingAgentsLoadState = "idle" | "loading" | "ready" | "failed";

/** What a grant can be typed as, in the order the add row offers them. */
export const GRANT_ADD_KINDS = ["email", "email_domain"] as const;

export type GrantAddKind = (typeof GRANT_ADD_KINDS)[number];

export type GrantKind = GrantAddKind | "user";

/** The kind a control names, read as one of the panel's own. */
export function toGrantAddKind(raw: string): GrantAddKind {
  return GRANT_ADD_KINDS.find((kind) => kind === raw) ?? "email";
}

/** Who a grant admits, in a document entry and in a row alike. */
export type Grantee =
  | { readonly kind: "email"; readonly value: string }
  | { readonly kind: "email_domain"; readonly value: string }
  | {
      readonly kind: "user";
      readonly userId: string;
      readonly value: string | null;
    };

export type GrantOperation = "add" | "remove";

export type GrantStatus =
  | { readonly state: "settled" }
  | { readonly state: "saving" }
  | {
      readonly state: "failed";
      readonly failedOperation: GrantOperation;
      readonly failure: ShareFailure;
      /** Refused for the entry itself: sending it again is refused again, so
       * the row offers Remove rather than Retry. */
      readonly isRefused: boolean;
    };

/** A row's name for itself, minted from the grantee it was created for. */
export type GrantKey = string & { readonly __brand: "GrantKey" };

export type PublishWrite =
  | { readonly state: "idle" }
  | { readonly state: "publishing" }
  | { readonly state: "unpublishing" }
  | { readonly state: "failed"; readonly failure: ShareFailure };

/** The workspace gateway's own bring-up report while the link is not live. */
const GATEWAY_STATES = ["up", "retrying", "halted"] as const;

export type GatewayState = (typeof GATEWAY_STATES)[number];

export type TimerHandle = number;

/** The ticket a status request carries, so the answers can be ordered. */
type StatusSequence = number & { readonly __brand: "StatusSequence" };

type TunnelLoginSnapshot =
  | { readonly state: "unseen" }
  | { readonly state: "seen"; readonly stamp: string | null };

export interface ProvisioningStep {
  label: string;
  isDone: boolean;
}

export interface Grant {
  readonly key: GrantKey;
  grantee: Grantee;
  status: GrantStatus;
  /** When this panel added the row, by the panel's clock. */
  readonly addedAtMs: number | null;
}

export interface GrantAddRow {
  kind: GrantAddKind;
  value: string;
  refusalMessage: string | null;
}

/** What the granter may learn about a grant (spec O1): invited, could not
 * invite, or joined. Nothing else about a delivery ever reaches the panel. */
export type GrantOutcomeKind = "invited" | "could_not_invite" | "joined";

export interface GrantOutcome {
  readonly kind: GrantOutcomeKind;
  /** The last successful delivery, when invited. */
  readonly invitedAt: string | null;
  /** The first visit and the latest one, when joined. */
  readonly joinedAt: string | null;
  readonly lastVisitedAt: string | null;
}

/** Whether the person a row names has opened the workspace: what a granter
 * wants to know about someone they invited. */
export type WorkspaceAccess =
  | { readonly kind: "not_a_user" }
  | { readonly kind: "never" }
  /** `at` is the latest visit. */
  | { readonly kind: "accessed"; readonly at: string | null };

export type InviteState =
  | { readonly state: "idle" }
  | { readonly state: "inviting" }
  /** Said on the row at the moment of refusal, and never again after the
   * next invite or load (spec O5). */
  | { readonly state: "refused"; readonly failure: ShareFailure };

/** The one thing a grant's invitation status indicator shows, as a single typed value so exactly one
 * state is ever on screen (never a status and a stale button at once). The first invitation is
 * automatic -- granting a person requests one -- so the only button this ever carries is a
 * re-invite, offered when the invitation can be requested again. */
export type InvitationStatusIndicator =
  | { readonly kind: "none" }
  | { readonly kind: "inviting" }
  | {
      readonly kind: "invited";
      readonly at: string | null;
      readonly canReinvite: boolean;
    }
  | { readonly kind: "could_not_invite"; readonly canReinvite: boolean }
  | {
      readonly kind: "refused";
      readonly failure: ShareFailure;
      readonly canReinvite: boolean;
    }
  | {
      readonly kind: "joined";
      readonly firstAt: string | null;
      readonly lastAt: string | null;
    };

export interface SharePanelModelOptions {
  /** What Imbue Cloud knows the workspace's share by; "" for a workspace
   * whose machine is not known, which Imbue Cloud is then never asked about. */
  hostId: string;
  /** The workspace id keying the sharing API; hostId is the legacy fallback. */
  agentId?: string;
  /** The granter's own address, which may never be granted. */
  granterEmail: string;
  /** The account the workspace is shared from, as which Imbue Cloud is asked
   * about its share; null or absent when no signed-in account shares it. */
  ownerAccountId?: string | null;
  /** With no such account, why that leaves the workspace's sharing unknown;
   * null or absent when it leaves it plainly unshared. */
  ownerAbsence?: SharingOwnerAbsence | null;
  /** With no such account, why there is none; null or absent when the
   * platform does not say. */
  ownerFailure?: SharingOwnerFailure | null;
  /** The name its owner gave the workspace, which an invitation names it by. */
  workspaceName?: string | null;
  wholeService: string;
  appServices: string[];
  /** The workspace's liveness (RUNNING, STOPPED...) as the workspaces list
   * reports it, read when a failure is worded: a stopped workspace is offered
   * a start. */
  workspaceLiveness?: () => string;
  /** The apps the workspace calls system apps: targets like any other, but not
   * meant to be shared by default, so the nav keeps them under a closed group. */
  systemServices?: string[];
  serviceLabels: Record<string, string>;
  /** Registered SVG icon markup per app service. */
  serviceIcons?: Record<string, string>;
  /** What users read for each app service; one with none is called by its name. */
  serviceDisplayNames?: Record<string, string>;
  /** The mail providers a domain grant may never name. */
  publicEmailDomains: string[];
  /** The one domain the granter may grant as a whole: their own address's
   * (specs/shared-with-me, S6). "" when the granter has none (an address at a
   * public provider), in which case every domain grant is refused as the save
   * refuses it; absent from a payload that predates the rule, which refuses
   * nothing. */
  grantableEmailDomain?: string;
  platform?: PlatformAdapter;
  redraw?: () => void;
  /** Injected timer hooks so tests drive the readiness poll deterministically. */
  setTimer?: (callback: () => void, delayMs: number) => number;
  clearTimer?: (timerId: number) => void;
  monotonicNowMs?: () => number;
  /** The cache the status read is answered from and the ledger the switch is
   * thrown in, shared across panels; the app's unless a test brings its own. */
  queryClient?: QueryClient;
}

/** A row taken out of the list whose removal has not been saved yet. */
interface PendingRemoval {
  grant: Grant;
  idx: number;
}

/** Why the panel's last load left something unknown. */
type LoadProblem =
  | { readonly kind: "request"; readonly outcome: RequestOutcome }
  | { readonly kind: "grants_unknown" };

/** The controls of the Sharing page a bubble can be asked to point at: the
 * embed contract's `coachMark` values this chrome draws. */
export const SHARE_COACH_MARKS = ["mobile-access"] as const;
export type ShareCoachMark = (typeof SHARE_COACH_MARKS)[number];

/** The mark a name spells, or null for a name this pane does not know. */
export function findShareCoachMark(raw: unknown): ShareCoachMark | null {
  return SHARE_COACH_MARKS.find((mark) => mark === raw) ?? null;
}

export class SharePanelModel {
  loadStatus: ShareLoadStatus = "idle";
  machineUrl: string | null = null;
  isLive = false;
  /** A link published before this session, which the load assumed live, is
   * down for a reason the workspace's gateway named (see
   * `checkPublishedLinkHealth`); the link stays shown beside the reason. */
  isPublishedLinkFailing = false;
  private publishedLinkCheckSequence = 0;
  /** The check runs when the panel opens on a live link, not on every reload. */
  private isPublishedLinkChecked = false;
  isCertIssued = false;
  isTunnelConnected = false;
  /** "halted" clears only by publishing again. */
  gatewayState: GatewayState | null = null;
  gatewayError: string | null = null;
  /** The gateway's failure is one only Imbue can clear, so the owner is asked
   * to report it rather than retry. */
  isGatewaySupportNeeded = false;
  gatewayFailedAttemptCount = 0;
  gatewayNextRetryAt: string | null = null;
  /** The domain the share lived at before this session's load moved it to the
   * tier's current address; null when the share did not move. */
  migratedDomainFrom: string | null = null;
  /** The link never answered within the readiness wait. */
  isLinkDeadlinePassed = false;
  currentTarget: string;
  /** The control a bubble points at, for the request that opened the panel
   * with one; null when none was asked for, and once it has been dismissed. */
  coachMark: ShareCoachMark | null = null;
  /** Merged from every sharing response and every resolved address. */
  identities: Record<string, IdentityRecord> = {};
  /** The rows of each target: the whole workspace under its service name,
   * every other target under its app name. */
  readonly grantsByTarget = new Map<string, Grant[]>();
  /** Whether the document has reached Imbue Cloud's grants table, which
   * invitations are made from: null while unpublished or not yet known. */
  grantsSynced: boolean | null = null;

  private readonly options: SharePanelModelOptions;
  private readonly platform: PlatformAdapter;
  private readonly workspace: WorkspaceClient;
  /** What the workspace client knows the workspace by: its id, or its host's
   * legacy one. */
  private readonly coordinate: string;
  // Seeded from the options snapshot, then merged from every response, since
  // the snapshot can predate the workspace's registrations.
  private serviceLabels: Record<string, string>;
  // Seeded from the options snapshot, and replaced by a read of the sharing
  // that answers icons.
  private serviceIcons: Record<string, string>;
  // The targets beside the whole workspace, and what each is called: seeded
  // from the options, and the workspace's own once a document lists its apps.
  private appServices: string[];
  private systemServices: string[];
  private serviceDisplayNames: Record<string, string>;
  private readonly publicEmailDomains: Set<string>;
  private readonly addRowByTarget = new Map<string, GrantAddRow>();
  private readonly removalsByTarget = new Map<string, PendingRemoval[]>();
  // Scopes of services this panel has no target for, carried verbatim through
  // every write so a whole-document replace never drops them.
  private extraServiceGrants: Record<string, SharingGrantList> = {};
  // A write built before the first read would revoke everything the workspace
  // admits on.
  private isGrantsListKnown = false;
  private isGrantsWriteInFlight = false;
  private isGrantsWriteDirty = false;
  // The grants the rows were last taken from. A save names them, and is not
  // written over grants another client or the workspace changed since.
  private grantsBuiltOn: SharingGrantsDocument | null = null;
  private movedGrantsSaveCount = 0;
  // A save waiting for the switch to answer. The backend gives a workspace
  // its address from the grants it read first, and a save that lands in
  // between is overwritten in the workspace or never reaches Imbue Cloud.
  private isGrantsWriteHeld = false;
  // When the saves being sent have all answered.
  private grantsWrites: Promise<void> = Promise.resolve();
  // The directions of the throws of the switch that are waiting for a save
  // already on its way to answer, oldest first.
  private readonly queuedPublications: boolean[] = [];
  // Status requests are numbered as sent, so an older one that answers later
  // cannot overwrite a newer document.
  private statusRequestCount = 0;
  private adoptedStatusSequence: StatusSequence | null = null;
  /** Whether the publication on screen is the local read's: what the
   * workspace holds, which Imbue Cloud has not confirmed yet. */
  private isPublicationUnconfirmed = false;
  /** The publication as the newest document has it; the switch reads this
   * only while no toggle is in flight. */
  private isPublishedByDocument = false;
  private readonly queryClient: QueryClient;
  private readonly queryKey: QueryKey;
  private readonly publicationMutationKey: MutationKey;
  private readonly statusQuery: QueryObserver<MachineSharingResponse, Error>;
  private readonly publicationWrite: QueryMutationObserver<
    MachineSharingResponse,
    Error,
    boolean,
    PublicationAttempt
  >;
  private readonly unsubscribeStatusQuery: () => void;
  private readonly unsubscribeMutations: () => void;
  private readinessTimerId: number | null = null;
  private pollingTarget: string | null = null;
  // Bumped whenever polling stops, so a probe whose round trip outlived its
  // poll schedules nothing.
  private pollGeneration = 0;
  private pollStartedAtMs = 0;
  // The tunnel-login stamp at the first poll of this wait: "connected to the
  // relay" means it changed since, because the stamp survives re-publishing.
  private tunnelLoginSnapshot: TunnelLoginSnapshot = { state: "unseen" };
  private isDisposed = false;
  // Keyed by target and grantee, as Imbue Cloud lists them.
  private outcomeByKey = new Map<string, GrantOutcome>();
  /** Whether the outcomes are known, from a document that carried them or
   * from the outcomes route: until they are, no row's missing outcome means
   * its person never visited. */
  private isOutcomesKnown = false;
  private readonly inviteStateByKey = new Map<GrantKey, InviteState>();
  // What each target's mobile-link control is doing: the message carries
  // that target's own link. A target with no entry is idle.
  private readonly mobileLinkByTarget = new Map<string, MobileLinkState>();
  // The visiting agents (outside coding agents invited into the workspace),
  // read on demand: listing them costs an exec into the workspace.
  private visitingAgents: VisitingAgentEntry[] = [];
  private visitingAgentsLoad: VisitingAgentsLoadState = "idle";
  private visitingAgentsFailure: ShareFailure | null = null;
  private visitingAgentInvite: VisitingAgentInviteState = { state: "idle" };
  private readonly revokingVisitingAgentIds = new Set<string>();
  private visitingAgentRevokeProblem: ShareFailure | null = null;
  // What the workspace's agent access can do beyond inviting, listing and
  // revoking, as its list of agents named it. Empty until that list is read,
  // and for a workspace whose template is from before the names.
  private visitingAgentOperations: ReadonlySet<string> = new Set();
  private readonly editingVisitingAgentIds = new Set<string>();
  private visitingAgentEditProblem: ShareFailure | null = null;
  private pendingAgentInvites: VisitingAgentPendingInvite[] = [];
  private pendingAgentInvitesProblem: ShareFailure | null = null;
  private readonly cancellingAgentInviteIds = new Set<string>();
  private agentInviteCancelProblem: ShareFailure | null = null;
  // A person is auto-invited once, when their grant first settles and the document has reached
  // Imbue Cloud; a later re-invite is the granter's own doing.
  private readonly autoInvitedKeys = new Set<GrantKey>();
  private loadProblem: LoadProblem | null = null;
  // Why the newest document could not say whether the workspace is shared;
  // null when it could.
  private publicationUnknownReason: string | null = null;
  // A load moved the share to a new address but the workspace did not get
  // it: the share is on, though no document could be read.
  private isAddressMoveBroken = false;
  // Outcome reads are numbered as sent, like status requests, so an older
  // answer cannot overwrite a newer one.
  private outcomesRequestCount = 0;
  private adoptedOutcomesSequence = 0;
  private grantsSyncRetryTimerId: TimerHandle | null = null;
  // The link kept from an earlier open, drawn while the read that says where
  // the share stands is still out; null when none is kept, and once a read
  // Imbue Cloud answered has said.
  private savedLink: SavedShareLink | null = null;
  private isSavedLinkAsked = false;
  // The kept copy, as linkSignature spells it, so a read that confirms the
  // link already kept writes nothing; undefined until it is known.
  private keptLinkSignature: string | null | undefined = undefined;

  constructor(options: SharePanelModelOptions) {
    this.options = options;
    this.serviceLabels = { ...options.serviceLabels };
    this.serviceIcons = { ...options.serviceIcons };
    this.appServices = [...options.appServices];
    this.systemServices = [...(options.systemServices ?? [])];
    this.serviceDisplayNames = { ...options.serviceDisplayNames };
    this.publicEmailDomains = new Set(
      options.publicEmailDomains.map(normalizeGrantDomain),
    );
    this.currentTarget = options.wholeService;
    this.queryClient = options.queryClient ?? getAppQueryClient();
    this.platform = options.platform ?? getPlatform();
    this.workspace = this.platform.workspace;
    this.coordinate = options.agentId ?? options.hostId;
    this.queryKey = sharingQueryKey(this.coordinate);
    this.publicationMutationKey = publicationMutationKey(this.coordinate);
    this.statusQuery = new QueryObserver<MachineSharingResponse, Error>(
      this.queryClient,
      {
        queryKey: this.queryKey,
        queryFn: () => this.readStatusDocument(),
        // Read only when the panel asks: a read costs the desktop client a
        // connector lookup and an exec into the workspace.
        enabled: false,
      },
    );
    this.unsubscribeStatusQuery = this.statusQuery.subscribe(() =>
      this.redraw(),
    );
    this.publicationWrite = new QueryMutationObserver(this.queryClient, {
      mutationKey: this.publicationMutationKey,
      mutationFn: (isPublishing) => this.writePublication(isPublishing),
      onMutate: (): PublicationAttempt => {
        // A read still out answers with the publication as it was before the
        // switch was thrown.
        void this.queryClient.cancelQueries({ queryKey: this.queryKey });
        return { owner: this, sequence: this.nextStatusSequence() };
      },
      onSuccess: (document, _isPublishing, attempt) => {
        // The newest attempt's answer is the one a panel opened later starts
        // from. This runs whether or not the panel that threw the switch is
        // still open.
        if (this.latestPublicationMutation()?.state.context === attempt)
          this.queryClient.setQueryData(this.queryKey, document);
      },
    });
    this.unsubscribeMutations = this.queryClient
      .getMutationCache()
      .subscribe((event) => this.onMutationEvent(event));
  }

  /** What the sharing operations are told of the workspace. */
  private get subject(): SharingSubject {
    return {
      workspaceId: this.coordinate,
      hostId: this.options.hostId,
      ownerAccountId: this.options.ownerAccountId ?? null,
      ownerAbsence: this.options.ownerAbsence ?? null,
      ownerFailure: this.options.ownerFailure ?? null,
      granterEmail: this.options.granterEmail,
      workspaceName: this.options.workspaceName ?? null,
      shellLabel: this.serviceLabels[this.options.wholeService] ?? "",
      publicEmailDomains: this.options.publicEmailDomains,
    };
  }

  /** The connector as the account the workspace is shared from, or null
   * when no signed-in account shares it. */
  private get ownerConnector(): ConnectorClient | null {
    const accountId = this.options.ownerAccountId ?? null;
    return accountId === null ? null : this.platform.connector(accountId);
  }

  /** Whether the workspace's machine, which Imbue Cloud knows its share by,
   * is not known: Imbue Cloud is then asked nothing about the share. */
  private get isMachineUnknown(): boolean {
    return this.options.hostId === "";
  }

  /** What an invitation or a link is answered when Imbue Cloud cannot be
   * asked about the workspace's share. */
  private unaskedShareFailure(): RequestResult & { ok: false } {
    return this.isMachineUnknown
      ? unknownWorkspaceFailure(this.subject)
      : noOwnerFailure(this.subject);
  }

  get visitingAgentList(): readonly VisitingAgentEntry[] {
    return this.visitingAgents;
  }

  get visitingAgentsLoadState(): VisitingAgentsLoadState {
    return this.visitingAgentsLoad;
  }

  get visitingAgentsLoadFailure(): ShareFailure | null {
    return this.visitingAgentsFailure;
  }

  get visitingAgentInviteState(): VisitingAgentInviteState {
    return this.visitingAgentInvite;
  }

  get visitingAgentRevokeFailure(): ShareFailure | null {
    return this.visitingAgentRevokeProblem;
  }

  isRevokingVisitingAgent(agentId: string): boolean {
    return this.revokingVisitingAgentIds.has(agentId);
  }

  /** Whether the workspace can change an agent's apps in place. One that
   * cannot offers only removing an agent's access altogether. */
  get canEditVisitingAgentApps(): boolean {
    return this.visitingAgentOperations.has(AGENT_OPERATION_APPS_WRITE);
  }

  get isPendingVisitingAgentInvitesListed(): boolean {
    return this.visitingAgentOperations.has(AGENT_OPERATION_INVITES_READ);
  }

  get canCancelVisitingAgentInvites(): boolean {
    return this.visitingAgentOperations.has(AGENT_OPERATION_INVITES_CANCEL);
  }

  get visitingAgentEditFailure(): ShareFailure | null {
    return this.visitingAgentEditProblem;
  }

  isEditingVisitingAgent(agentId: string): boolean {
    return this.editingVisitingAgentIds.has(agentId);
  }

  /** Whether a write to the agent is under way. Its controls wait for it,
   * and a second write asked for meanwhile is not sent. */
  isVisitingAgentBusy(agentId: string): boolean {
    return (
      this.revokingVisitingAgentIds.has(agentId) ||
      this.editingVisitingAgentIds.has(agentId)
    );
  }

  get pendingVisitingAgentInvites(): readonly VisitingAgentPendingInvite[] {
    return this.pendingAgentInvites;
  }

  get pendingVisitingAgentInvitesFailure(): ShareFailure | null {
    return this.pendingAgentInvitesProblem;
  }

  get visitingAgentInviteCancelFailure(): ShareFailure | null {
    return this.agentInviteCancelProblem;
  }

  isCancellingVisitingAgentInvite(inviteId: string): boolean {
    return this.cancellingAgentInviteIds.has(inviteId);
  }

  /** The apps an agent that has named apps could be given as well. */
  appsAddableToVisitingAgent(agent: VisitingAgentEntry): string[] {
    if (!Array.isArray(agent.scope)) return [];
    const held = new Set(agent.scope);
    return this.perAppTargets.filter((target) => !held.has(target));
  }

  /** The scope an invite minted from `target` carries: the whole workspace, or that one app. */
  visitingAgentScopeFor(target: string): string | string[] {
    return target === this.options.wholeService ? "workspace" : [target];
  }

  /** Read the visiting agents once; later calls re-read only when asked to. */
  async ensureVisitingAgentsLoaded(): Promise<void> {
    if (this.visitingAgentsLoad !== "idle") return;
    await this.reloadVisitingAgents();
  }

  async reloadVisitingAgents(): Promise<void> {
    this.visitingAgentsLoad = "loading";
    this.visitingAgentsFailure = null;
    this.redraw();
    const result = await this.workspace.visitingAgents.list(this.coordinate);
    if (this.isDisposed) return;
    if (result.ok) {
      const listed = result.body as VisitingAgentsResponse;
      this.visitingAgents = listed.agents;
      this.visitingAgentOperations = new Set(listed.operations ?? []);
      this.visitingAgentsLoad = "ready";
      if (this.isPendingVisitingAgentInvitesListed)
        void this.reloadPendingVisitingAgentInvites();
    } else {
      this.visitingAgentsLoad = "failed";
      this.visitingAgentsFailure = shareFailureFrom(
        "agents_load",
        result,
        this.failureContext(),
      );
    }
    this.redraw();
  }

  /**
   * Mint a one-time code for an agent to join with the scope `target` names.
   * The answer carries the code and the instruction block to hand the agent.
   * A platform that can give a workspace web access gives it first where the
   * workspace has none.
   */
  async inviteVisitingAgent(target: string): Promise<void> {
    if (this.visitingAgentInvite.state === "minting") return;
    this.visitingAgentInvite = { state: "minting" };
    this.redraw();
    const result = await this.workspace.visitingAgents.invite(
      this.coordinate,
      this.visitingAgentScopeFor(target),
    );
    if (this.isDisposed) return;
    if (result.ok) {
      this.visitingAgentInvite = {
        state: "minted",
        target,
        invite: result.body as VisitingAgentInviteResponse,
      };
      // Publishing may have happened on the way; the switch should say so.
      void this.statusQuery.refetch();
      if (this.isPendingVisitingAgentInvitesListed)
        void this.reloadPendingVisitingAgentInvites();
    } else {
      this.visitingAgentInvite = {
        state: "refused",
        target,
        failure: shareFailureFrom(
          "agent_invite",
          result,
          this.failureContext(),
        ),
      };
    }
    this.redraw();
  }

  /** Put the minted code away and re-read the list: by now the agent has most likely joined. */
  dismissVisitingAgentInvite(): void {
    this.visitingAgentInvite = { state: "idle" };
    void this.reloadVisitingAgents();
  }

  async revokeVisitingAgent(agentId: string): Promise<void> {
    if (this.isVisitingAgentBusy(agentId)) return;
    this.revokingVisitingAgentIds.add(agentId);
    this.visitingAgentRevokeProblem = null;
    this.redraw();
    const result = await this.workspace.visitingAgents.revoke(
      this.coordinate,
      agentId,
    );
    if (this.isDisposed) return;
    this.revokingVisitingAgentIds.delete(agentId);
    // An agent the workspace no longer knows has no access left, which is
    // what the revoke asked for.
    if (result.ok || reasonFromBody(result.body) === "AGENT_GONE") {
      this.visitingAgents = this.visitingAgents.filter(
        (agent) => agent.agent_id !== agentId,
      );
    } else {
      this.visitingAgentRevokeProblem = shareFailureFrom(
        "agent_revoke",
        result,
        this.failureContext(),
      );
    }
    this.redraw();
  }

  async reloadPendingVisitingAgentInvites(): Promise<void> {
    const result = await this.workspace.visitingAgents.listInvites(
      this.coordinate,
    );
    if (this.isDisposed) return;
    if (result.ok) {
      this.pendingAgentInvites = (
        result.body as VisitingAgentPendingInvitesResponse
      ).invites;
      this.pendingAgentInvitesProblem = null;
    } else {
      this.pendingAgentInvitesProblem = shareFailureFrom(
        "agent_invites_load",
        result,
        this.failureContext(),
      );
    }
    this.redraw();
  }

  /** Cancel an invite that has not been used, so its code no longer joins. */
  async cancelVisitingAgentInvite(inviteId: string): Promise<void> {
    if (this.cancellingAgentInviteIds.has(inviteId)) return;
    this.cancellingAgentInviteIds.add(inviteId);
    this.agentInviteCancelProblem = null;
    this.redraw();
    const result = await this.workspace.visitingAgents.cancelInvite(
      this.coordinate,
      inviteId,
    );
    if (this.isDisposed) return;
    this.cancellingAgentInviteIds.delete(inviteId);
    // An invite the workspace no longer holds joins nobody, which is what the
    // cancel asked for.
    if (result.ok || reasonFromBody(result.body) === "AGENT_INVITE_GONE") {
      this.pendingAgentInvites = this.pendingAgentInvites.filter(
        (invite) => invite.invite_id !== inviteId,
      );
      // A minted code still on screen that was this invite's joins nobody now.
      if (
        this.visitingAgentInvite.state === "minted" &&
        this.visitingAgentInvite.invite.invite_id === inviteId
      )
        this.visitingAgentInvite = { state: "idle" };
    } else {
      this.agentInviteCancelProblem = shareFailureFrom(
        "agent_invite_cancel",
        result,
        this.failureContext(),
      );
    }
    this.redraw();
  }

  /**
   * Give apps to, and take apps from, an agent that has named apps. Its
   * access changes in place: the agent needs no new invite. Taking its last
   * app removes the agent.
   */
  async editVisitingAgentApps(
    agentId: string,
    change: VisitingAgentAppsChange,
  ): Promise<void> {
    if (this.isVisitingAgentBusy(agentId)) return;
    this.editingVisitingAgentIds.add(agentId);
    this.visitingAgentEditProblem = null;
    this.redraw();
    const result = await this.workspace.visitingAgents.editApps(
      this.coordinate,
      agentId,
      change,
    );
    if (this.isDisposed) return;
    this.editingVisitingAgentIds.delete(agentId);
    if (result.ok) {
      const edited = (result.body as VisitingAgentEditResponse).agent;
      this.visitingAgents =
        edited === null
          ? this.visitingAgents.filter((agent) => agent.agent_id !== agentId)
          : this.visitingAgents.map((agent) =>
              agent.agent_id === agentId ? edited : agent,
            );
    } else if (reasonFromBody(result.body) === "AGENT_GONE") {
      this.visitingAgents = this.visitingAgents.filter(
        (agent) => agent.agent_id !== agentId,
      );
    } else {
      this.visitingAgentEditProblem = shareFailureFrom(
        "agent_edit",
        result,
        this.failureContext(),
      );
      // What the page shows of the agent may be what the workspace refused.
      void this.reloadVisitingAgents();
    }
    this.redraw();
  }

  /** Flipped the moment the switch is thrown, before the route answers. */
  get isPublished(): boolean {
    const pending = this.pendingPublication;
    return pending === null ? this.isPublishedByDocument : pending;
  }

  get publishWrite(): PublishWrite {
    const queued = this.queuedPublications.at(-1);
    if (queued !== undefined)
      return { state: queued ? "publishing" : "unpublishing" };
    const latest = this.latestPublicationMutation();
    if (latest === undefined) return { state: "idle" };
    const { status, variables, error } = latest.state;
    if (status === "pending")
      return { state: variables === true ? "publishing" : "unpublishing" };
    if (status === "error") {
      const operation: SharingOperation =
        variables === true ? "publish" : "unpublish";
      const outcome =
        error instanceof SharingRequestError
          ? error.outcome
          : { status: 0, body: null };
      return {
        state: "failed",
        failure: shareFailureFrom(operation, outcome, this.failureContext()),
      };
    }
    return { state: "idle" };
  }

  /** What the panel says about its last load: the read that failed, the
   * grant list it could not read, or a publication it could not tell. */
  get loadFailure(): ShareFailure | null {
    const problem = this.loadProblem;
    if (problem?.kind === "request")
      return shareFailureFrom("load", problem.outcome, this.failureContext());
    if (this.publicationUnknownReason !== null && !this.isPublishWriteInFlight)
      return unknownPublicationFailure(this.publicationUnknownReason);
    if (problem?.kind === "grants_unknown")
      return unreadableGrantListFailure(
        this.isPublished,
        this.failureContext(),
      );
    return null;
  }

  /** Whether the workspace is stopped (or on its way there) by the workspaces
   * list's reading. */
  get isWorkspaceStopped(): boolean {
    const liveness = this.options.workspaceLiveness?.() ?? "";
    return liveness === "STOPPED" || liveness === "STOPPING";
  }

  /** Whether the grant list on screen is the workspace's own, so an empty one
   * means nobody. */
  get isGrantListKnown(): boolean {
    return this.isGrantsListKnown;
  }

  private failureContext(): { isWorkspaceStopped: boolean } {
    return { isWorkspaceStopped: this.isWorkspaceStopped };
  }

  /** Whether a link for the published workspace is being set up: not while
   * a failed address move waits on Restart sharing, which nothing else retries. */
  get isLinkBeingSetUp(): boolean {
    return this.isPublished && !this.isLive && !this.isAddressMoveBroken;
  }

  /** Whether there is anything to draw the switch from: a document read or
   * shown from the cache, or a toggle whose direction is known. */
  get isPublicationKnown(): boolean {
    if (this.isPublishWriteInFlight || this.isAddressMoveBroken) return true;
    return (
      this.adoptedStatusSequence !== null &&
      this.publicationUnknownReason === null &&
      !this.isPublicationUnconfirmed
    );
  }

  /** Whether a document has arrived to draw the target pane from.
   *
   * Until one has, every answer the pane would give is a default dressed as a
   * fact: no link section because publishing reads false, an empty grant list
   * that reads as "nobody", and a mobile-link control disabled for a reason
   * that may not be the real one. Unlike the switch's own
   * ``isPublicationKnown``, a toggle in flight does not count -- it settles
   * the publication, not the grants the pane lists. */
  get isSharingDocumentKnown(): boolean {
    return this.adoptedStatusSequence !== null;
  }

  /** Whether the pane has nothing real to draw and a read is still out.
   *
   * Only a read still in flight counts: a read that failed also leaves
   * nothing adopted, and standing in a placeholder for it would pulse
   * forever with no way out. The publish widget's own error notice carries
   * that case. */
  get isSharingDocumentLoading(): boolean {
    return !this.isSharingDocumentKnown && this.isStatusReadInFlight;
  }

  /** Nothing is known yet, and the read that will say is still out. */
  get isCheckingPublication(): boolean {
    return !this.isPublicationKnown && this.isStatusReadInFlight;
  }

  /** An earlier answer is on screen while a fresh read runs behind it. */
  get isRevalidating(): boolean {
    return this.adoptedStatusSequence !== null && this.isStatusReadInFlight;
  }

  get wholeService(): string {
    return this.options.wholeService;
  }

  /** The workspace this panel shares, by its stable id. */
  get workspaceAgentId(): string {
    return this.options.agentId ?? this.options.hostId;
  }

  /** The account the workspace is shared from; null when it has none. */
  get ownerAccountId(): string | null {
    return this.options.ownerAccountId ?? null;
  }

  get appTargets(): string[] {
    return this.appServices.filter(
      (target) => target !== this.options.wholeService,
    );
  }

  get systemTargets(): string[] {
    return this.systemServices.filter(
      (target) => target !== this.options.wholeService,
    );
  }

  get perAppTargets(): string[] {
    return [...this.appTargets, ...this.systemTargets];
  }

  /** The whole workspace first, then each app, then each system app. */
  get knownTargets(): string[] {
    return [this.options.wholeService, ...this.perAppTargets];
  }

  get granterEmail(): string {
    return this.options.granterEmail;
  }

  targetIcon(target: string): string | null {
    return this.serviceIcons[target] ?? null;
  }

  /** What to call a target: the name the workspace gives it, else its own. A
   * target's name is an identifier, free of hostname rules, and need not be a
   * thing anyone would want to read. */
  targetDisplayName(target: string): string {
    return this.serviceDisplayNames[target] || target;
  }

  /** Whether a target's own name has to be shown beside what it is called,
   * because another target is called the same: display names need not be
   * unique, and two rows reading alike would grant different things. */
  isDisplayNameAmbiguous(target: string): boolean {
    const shown = this.targetDisplayName(target);
    if (shown === target) return false;
    return this.perAppTargets.some(
      (other) => other !== target && this.targetDisplayName(other) === shown,
    );
  }

  /** Whether a grant can be made: the workspace has an address to admit anyone
   * to, and the list it is admitting on is known. */
  get canAdd(): boolean {
    return this.isPublished && this.isGrantsListKnown;
  }

  get isAwaitingLink(): boolean {
    return this.isPublished && !this.isLive && this.machineUrl !== null;
  }

  /** The document is saved on the workspace but has not reached Imbue Cloud,
   * so nobody can be invited until the next load sends it again (spec P7). */
  get isGrantsSyncPending(): boolean {
    return this.isPublished && this.grantsSynced === false;
  }

  /** The granter-visible outcome of a row, or null while nothing is known. */
  outcomeFor(target: string, grant: Grant): GrantOutcome | null {
    const key = outcomeKey(target, grant.grantee);
    return key === null ? null : (this.outcomeByKey.get(key) ?? null);
  }

  /** Whether the row's person has opened the workspace, or null when the row
   * can say nothing: a domain names no one, a row being saved has no settled
   * person yet, and an account's visits are unknown until the outcomes route
   * has answered. An address had no account when it was granted, and that
   * grant-time lookup is all the panel ever learns about accounts (spec O3). */
  workspaceAccessFor(target: string, grant: Grant): WorkspaceAccess | null {
    if (grant.grantee.kind === "email_domain") return null;
    if (grant.status.state !== "settled") return null;
    const outcome = this.outcomeFor(target, grant);
    if (outcome?.kind === "joined")
      return {
        kind: "accessed",
        at: outcome.lastVisitedAt ?? outcome.joinedAt,
      };
    if (grant.grantee.kind === "email") return { kind: "not_a_user" };
    return this.isOutcomesKnown ? { kind: "never" } : null;
  }

  inviteStateFor(key: GrantKey): InviteState {
    return this.inviteStateByKey.get(key) ?? { state: "idle" };
  }

  /** Whether the row can be invited now: a person rather than a domain, saved,
   * not yet joined, while the workspace is published and its document has
   * reached Imbue Cloud (spec P3, P4, P7). */
  canInvite(target: string, grant: Grant): boolean {
    if (grant.grantee.kind === "email_domain") return false;
    if (!this.isPublished || this.grantsSynced !== true) return false;
    if (grant.status.state !== "settled") return false;
    if (this.inviteStateFor(grant.key).state === "inviting") return false;
    return this.outcomeFor(target, grant)?.kind !== "joined";
  }

  /** The single value the row's invitation status indicator shows (spec P2, P5, P8), reduced from the
   * in-flight request, the last refusal, and the granter-visible outcome, in that order, so the
   * view only ever renders one of them. A domain row, and a row with nothing known yet, show
   * nothing. */
  invitationStatusIndicator(
    target: string,
    grant: Grant,
  ): InvitationStatusIndicator {
    if (grant.grantee.kind === "email_domain") return { kind: "none" };
    const invite = this.inviteStateFor(grant.key);
    if (invite.state === "inviting") return { kind: "inviting" };
    const canReinvite = this.canInvite(target, grant);
    if (invite.state === "refused")
      return { kind: "refused", failure: invite.failure, canReinvite };
    const outcome = this.outcomeFor(target, grant);
    if (outcome === null) return { kind: "none" };
    if (outcome.kind === "joined")
      return {
        kind: "joined",
        firstAt: outcome.joinedAt,
        lastAt: outcome.lastVisitedAt,
      };
    if (outcome.kind === "invited")
      return { kind: "invited", at: outcome.invitedAt, canReinvite };
    return { kind: "could_not_invite", canReinvite };
  }

  /** Request one invitation for every newly granted person whose grant has just settled and
   * reached Imbue Cloud -- granting a person is what asks, so the granter never presses a first
   * Invite. Fires once per grant (a re-invite is manual); a grant read back from the stored
   * document, a domain, or a person already invited or joined is left alone. The connector still
   * applies the cooldown, the allowance, and the suppression list, and its answer becomes the
   * row's status indicator. */
  private maybeAutoInviteGrantedPeople(): void {
    if (!this.isPublished || this.grantsSynced !== true) return;
    for (const target of this.knownTargets) {
      for (const grant of this.mutableGrants(target)) {
        if (grant.addedAtMs === null) continue;
        if (this.autoInvitedKeys.has(grant.key)) continue;
        if (this.outcomeFor(target, grant) !== null) continue;
        if (!this.canInvite(target, grant)) continue;
        this.autoInvitedKeys.add(grant.key);
        void this.invite(target, grant.key);
      }
    }
  }

  /** A target whose link cannot be shown yet because its label has not reached
   * the backend (typically right after app start). */
  isAwaitingLabel(target: string): boolean {
    return (
      this.isPublished && this.machineUrl !== null && !this.isLabelKnown(target)
    );
  }

  private get isPublishWriteInFlight(): boolean {
    return this.pendingPublication !== null;
  }

  /** The direction of the newest toggle while it has not answered; null once
   * it has, or when none was ever thrown. A throw that is waiting for a save
   * to answer is a toggle that has not answered. */
  private get pendingPublication(): boolean | null {
    const queued = this.queuedPublications.at(-1);
    if (queued !== undefined) return queued;
    const latest = this.latestPublicationMutation();
    if (latest === undefined || latest.state.status !== "pending") return null;
    return latest.state.variables === true;
  }

  get isProvisioningHalted(): boolean {
    return this.gatewayState === "halted";
  }

  /** The bring-up in order, each step named as the work it is doing. */
  get provisioningSteps(): ProvisioningStep[] {
    return [
      { label: "Creating link", isDone: this.machineUrl !== null },
      { label: "Setting up encryption", isDone: this.isCertIssued },
      { label: "Connecting this workspace", isDone: this.isTunnelConnected },
      { label: "Checking the link works", isDone: this.isLive },
    ];
  }

  /** The step under way: the first not yet done, or the last once all are, so
   * there is always one to name for as long as the bring-up is shown. */
  get activeProvisioningStep(): ProvisioningStep {
    const steps = this.provisioningSteps;
    return steps.find((step) => !step.isDone) ?? steps[steps.length - 1];
  }

  selectTarget(target: string): void {
    if (!this.knownTargets.includes(target)) target = this.options.wholeService;
    if (target === this.currentTarget) {
      if (this.loadStatus === "load_failed") void this.load();
      return;
    }
    this.currentTarget = target;
    if (this.loadStatus === "load_failed") void this.load();
    this.syncReadinessPolling();
  }

  showCoachMark(mark: ShareCoachMark): void {
    this.coachMark = mark;
  }

  dismissCoachMark(): void {
    if (this.coachMark === null) return;
    this.coachMark = null;
    this.redraw();
  }

  /** Give the workspace an address on the internet. Admits nobody by itself. */
  async publish(): Promise<void> {
    await this.platform.span("share_panel.publish", async () => {
      this.beginProvisioningWait();
      await this.throwSwitch(true);
    });
  }

  /** Take the workspace's address away, keeping every grant it was admitting on. */
  async unpublish(): Promise<void> {
    await this.platform.span("share_panel.unpublish", () => this.throwSwitch(false));
  }

  /** Turn sharing off and on again: what brings up a link that never came
   * up, or one a moved address left behind. Stops at a failed turn-off. */
  async republish(): Promise<void> {
    await this.unpublish();
    if (this.publishWrite.state === "failed") return;
    this.isAddressMoveBroken = false;
    await this.publish();
  }

  /** Throw the switch again the way the toggle that failed threw it. A read
   * that failed alongside (the view hides it behind an unreachable
   * workspace's toggle) is read again once the toggle goes through. */
  async retryPublication(): Promise<void> {
    const latest = this.latestPublicationMutation();
    if (latest?.state.status !== "error") return;
    if (latest.state.variables === true) await this.publish();
    else await this.unpublish();
    if (
      this.publishWrite.state !== "failed" &&
      this.loadStatus === "load_failed"
    )
      await this.load();
  }

  /** The toggle runs in the shared ledger, where every panel on this workspace
   * reads it (onMutationEvent); it resolves once the write has answered. */
  private async throwSwitch(isPublishing: boolean): Promise<void> {
    // A save already on its way lands first: the backend gives or takes the
    // address from the grants it reads then, and answers with them.
    const isQueued = this.isGrantsWriteInFlight;
    if (isQueued) {
      this.queuedPublications.push(isPublishing);
      this.redraw();
      await this.grantsWrites.catch(() => undefined);
    }
    const answer = this.publicationWrite.mutate(isPublishing);
    // Dropped only once the toggle is in the ledger as pending, so nothing
    // in between reads the switch as answered.
    if (isQueued) this.queuedPublications.shift();
    // A panel closed while it waited stops watching the toggle it throws.
    if (this.isDisposed) this.publicationWrite.reset();
    // A failure is reported through publishWrite, not thrown at the caller.
    await answer.catch(() => undefined);
  }

  /** The rows a target shows. The granter's own row is left out: Imbue Cloud
   * grants a new workspace to its owner's address, and a row for it would
   * describe the owner as someone invited. The document that is written
   * still names it (`grantListFor`). */
  grantsFor(target: string): readonly Grant[] {
    const own = normalizeGrantAddress(this.options.granterEmail);
    if (own === "") return this.mutableGrants(target);
    return this.mutableGrants(target).filter(
      ({ grantee }) =>
        grantee.kind === "email_domain" || normalizedValueOf(grantee) !== own,
    );
  }

  grantCount(target: string): number {
    return this.grantsFor(target).length;
  }

  /** What the whole workspace's grants admit on top of an app's own list. */
  inheritedGrants(): readonly Grant[] {
    return this.grantsFor(this.options.wholeService);
  }

  /** The add row of a target, created empty on first use. */
  addRow(target: string): GrantAddRow {
    let row = this.addRowByTarget.get(target);
    if (row === undefined) {
      row = { kind: "email", value: "", refusalMessage: null };
      this.addRowByTarget.set(target, row);
    }
    return row;
  }

  identityFor(userId: string): IdentityRecord | null {
    return this.identities[userId] ?? null;
  }

  /** The target's link, or null while the share has no address or the target
   * no label. */
  targetUrl(target: string): string | null {
    if (this.machineUrl === null) return null;
    return linkUnder(this.machineUrl, this.serviceLabels[target]);
  }

  /** The target's link as the copy kept from an earlier open has it, for the
   * pane to draw while the read that says where the share stands is still
   * out; null once that read has said, when nothing is kept, and when the
   * workspace itself already says it is not shared. The address the
   * workspace itself holds wins over the kept one. */
  savedTargetUrl(target: string): string | null {
    const saved = this.savedLink;
    if (saved === null || !this.isCheckingPublication) return null;
    if (this.isSharingDocumentKnown && !this.isPublished) return null;
    return linkUnder(
      this.machineUrl ?? saved.url,
      this.serviceLabels[target] || saved.service_labels[target],
    );
  }

  /** Whether a read of the share is out behind what the pane draws. */
  get isStatusReadInFlight(): boolean {
    return this.statusQuery.getCurrentResult().isFetching;
  }

  /** An app that has not registered an address yet has no link to show. */
  hasLink(target: string): boolean {
    return this.targetUrl(target) !== null;
  }

  isLabelKnown(target: string): boolean {
    return Boolean(this.serviceLabels[target]);
  }

  /**
   * On the panel's clock rather than the window's, so a view's waits are as
   * testable as the model's.
   */
  schedule(callback: () => void, delayMs: number): TimerHandle {
    return (this.options.setTimer ?? ((cb, ms) => window.setTimeout(cb, ms)))(
      callback,
      delayMs,
    );
  }

  cancel(handle: TimerHandle): void {
    (this.options.clearTimer ?? ((id) => window.clearTimeout(id)))(handle);
  }

  /** The panel's monotonic clock, which everything timing a wait must read. */
  nowMs(): number {
    return (this.options.monotonicNowMs ?? (() => performance.now()))();
  }

  /**
   * Draw the document the cache holds for this workspace, if any, and read a
   * fresh one behind it. With nothing cached, the local read is asked for
   * beside the fresh one: it answers without waiting on Imbue Cloud, and the
   * pane draws the link and the list from it while the switch stays undrawn
   * (isCheckingPublication) until the fresh read answers. The panel's first
   * load also asks for the link kept from an earlier open, which stands in for
   * the link until a read says where the share stands.
   */
  async load(): Promise<void> {
    await this.platform.span("share_panel.load", async () => {
      this.loadProblem = null;
      // A refusal is said once, at the moment it happened (spec O5).
      for (const [key, state] of this.inviteStateByKey)
        if (state.state === "refused") this.inviteStateByKey.delete(key);
      // The mobile link's confirmation and refusal are about the moment they
      // happened too, so a fresh look at the panel starts over.
      for (const [target, state] of this.mobileLinkByTarget)
        if (state.state !== "sending") this.mobileLinkByTarget.delete(target);
      if (!this.isSavedLinkAsked) void this.readSavedLink();
      const cached = this.statusQuery.getCurrentResult().data;
      if (cached !== undefined && this.adoptedStatusSequence === null)
        this.adoptLoadedDocument(cached, this.nextStatusSequence());
      if (this.adoptedStatusSequence === null) {
        this.loadStatus = "loading";
        // Numbered before the fresh read, so whichever answers second is
        // adopted only if it is the fresh one.
        void this.readLocalDocument(this.nextStatusSequence());
      }
      this.redraw();
      const sequence = this.nextStatusSequence();
      const query = this.statusQuery.getCurrentQuery();
      const documentsBefore = query.state.dataUpdateCount;
      const staleFailures = this.failedPublicationsFromEarlierPanels();
      const result = await this.statusQuery.refetch({ cancelRefetch: false });
      if (this.isDisposed) return;
      if (result.isError) {
        this.loadStatus = "load_failed";
        const outcome =
          result.error instanceof SharingRequestError
            ? result.error.outcome
            : { status: 0, body: null };
        this.loadProblem = { kind: "request", outcome };
        // The move created the new share before the write into the workspace
        // failed, so the share is on even though nothing could be read.
        if (reasonFromBody(outcome.body) === "ADDRESS_MOVE_FAILED") {
          this.isAddressMoveBroken = true;
          this.isPublishedByDocument = true;
        }
        this.redraw();
        return;
      }
      // A read the switch cancelled leaves the document as it was; the toggle
      // that cancelled it owns the switch now.
      if (
        result.data === undefined ||
        query.state.dataUpdateCount === documentsBefore
      )
        return;
      // A toggle that failed in a panel since closed no longer describes the
      // workspace once a fresh read says where the switch stands. This panel's
      // own failure stays, through the reads it runs in the background, until
      // the user acts on it.
      const mutationCache = this.queryClient.getMutationCache();
      for (const mutation of staleFailures) mutationCache.remove(mutation);
      this.adoptLoadedDocument(result.data, sequence);
    });
  }

  /** Draw from what this computer and the workspace can say of the share
   * without Imbue Cloud. A failure says nothing: the fresh read reports its own. */
  private async readLocalDocument(sequence: StatusSequence): Promise<void> {
    const result = await this.workspace.sharing.local(this.subject);
    if (this.isDisposed || !result.ok) return;
    // A workspace that could not be read has nothing to draw from: the pane
    // keeps its placeholders rather than trading them for blanks.
    if ((result.body as MachineSharingResponse).grants === null) return;
    const isProvisioningElsewhere = this.isProvisioningInProgress;
    if (!this.adoptStatusDocument(result.body, sequence)) return;
    // A link the local read can build was published before this panel opened.
    if (!isProvisioningElsewhere) this.isLive = this.isPublished;
    this.redraw();
  }

  private async readSavedLink(): Promise<void> {
    this.isSavedLinkAsked = true;
    const link = await this.workspace.sharing.savedLink(this.coordinate);
    // A copy that could not be read leaves the kept one unknown, so the next
    // confirmed document is written whatever it says. A confirmed document
    // that came first has already replaced the kept copy.
    if (
      this.isDisposed ||
      link === undefined ||
      this.keptLinkSignature !== undefined
    )
      return;
    this.keptLinkSignature = linkSignature(link);
    // A switch already thrown decides; the kept link is only for the wait
    // before something has said where the share stands.
    if (!this.isPublicationKnown) {
      this.savedLink = link;
      this.redraw();
    }
  }

  /** Keep the link a document Imbue Cloud answered says the share has, or
   * forget the kept one for a share it says is off, so the next open, after a
   * restart too, draws it at once. A document only the workspace answered, or
   * one that could not tell, says neither. */
  private keepConfirmedLink(data: MachineSharingResponse): void {
    if (
      data.is_connector_pending === true ||
      (data.publication_unknown_reason ?? null) !== null
    )
      return;
    this.savedLink = null;
    const link: SavedShareLink | null =
      data.enabled && data.url
        ? {
            url: data.url,
            service_labels: {
              ...this.serviceLabels,
              ...nonEmptyLabels(data.service_labels),
            },
          }
        : null;
    const signature = linkSignature(link);
    if (signature === this.keptLinkSignature) return;
    this.keptLinkSignature = signature;
    void this.workspace.sharing.saveLink(this.coordinate, link);
  }

  private failedPublicationsFromEarlierPanels(): Mutation[] {
    return this.queryClient.getMutationCache().findAll({
      mutationKey: this.publicationMutationKey,
      exact: true,
      status: "error",
      predicate: (mutation) => {
        const attempt = mutation.state.context;
        return !isPublicationAttempt(attempt) || attempt.owner !== this;
      },
    });
  }

  /** Take in a document a read answered with, or the cache held. */
  private adoptLoadedDocument(
    data: MachineSharingResponse,
    sequence: StatusSequence,
  ): void {
    const isProvisioningElsewhere = this.isProvisioningInProgress;
    if (!this.adoptStatusDocument(data, sequence)) {
      this.redraw();
      return;
    }
    // A null list is a failed read of the workspace, not an empty policy. A
    // cached document drawn first may say otherwise; the fresh one decides.
    if (data.grants === null) {
      this.loadStatus = "load_failed";
      this.loadProblem = { kind: "grants_unknown" };
      this.isGrantsListKnown = false;
    } else {
      this.loadStatus = "ready";
      this.loadProblem = null;
    }
    this.adoptOrReadOutcomes(data);
    this.maybeAutoInviteGrantedPeople();
    const migratedDomainFrom = data.migrated_domain_from ?? null;
    if (migratedDomainFrom !== null) {
      // The read itself moved the share to a new address: the new link is not
      // live until the workspace's share stack restarts on it, so it gets the
      // same provisioning wait as a fresh publish.
      this.beginProvisioningWait();
      this.migratedDomainFrom = migratedDomainFrom;
    } else if (!isProvisioningElsewhere) {
      // A link published before this session is assumed live. A publish or a
      // wait already running owns that question, and its answer is the one
      // that ends the checklist.
      this.isLive = this.isPublished;
      if (!this.isLive) {
        // A link published again later, from anywhere, is a new link to check.
        this.isPublishedLinkFailing = false;
        this.isPublishedLinkChecked = false;
        this.publishedLinkCheckSequence += 1;
      } else if (!this.isPublishedLinkChecked) {
        this.isPublishedLinkChecked = true;
        void this.checkPublishedLinkHealth();
      }
    }
    this.syncReadinessPolling();
    this.redraw();
  }

  /**
   * The row appears now; the write and the account lookup follow it. A refused
   * entry never becomes a row.
   */
  addGrant(target: string, kind: GrantAddKind, rawValue: string): void {
    this.platform.span(
      "share_panel.add_grant",
      () => {
        if (!this.canAdd) return;
        const value = normalizeGrantValue(kind, rawValue);
        if (!value) return;
        const row = this.addRow(target);
        const refusalMessage = this.refusalFor(target, kind, value);
        if (refusalMessage !== null) {
          row.refusalMessage = refusalMessage;
          this.redraw();
          return;
        }
        row.refusalMessage = null;
        row.value = "";
        const grantee: Grantee = { kind, value };
        const grant: Grant = {
          key: grantKey(grantee),
          grantee,
          status: { state: "saving" },
          addedAtMs: this.nowMs(),
        };
        this.discardPendingRemoval(target, grantee);
        const grants = this.mutableGrants(target);
        grants.push(grant);
        this.grantsByTarget.set(target, orderGrants(grants, this.identities));
        this.enqueueGrantsWrite();
        if (kind === "email")
          void this.upgradeGrantToAccount(target, grant.key, value);
        this.redraw();
      },
      { target, kind },
    );
  }

  /** Take a row out now; a failed write puts it back where it was, marked. */
  removeGrant(target: string, key: GrantKey): void {
    const grants = this.mutableGrants(target);
    const idx = grants.findIndex((grant) => grant.key === key);
    if (idx < 0) return;
    const [removed] = grants.splice(idx, 1);
    this.grantsByTarget.set(target, grants);
    this.inviteStateByKey.delete(key);
    this.autoInvitedKeys.delete(key);
    const removals = this.removalsByTarget.get(target) ?? [];
    removals.push({ grant: removed, idx });
    this.removalsByTarget.set(target, removals);
    this.enqueueGrantsWrite();
    this.redraw();
  }

  /**
   * Removal is allowed while publishing is off, so only a failed add waits on
   * canAdd.
   */
  retryGrant(target: string, key: GrantKey): void {
    const grant = this.mutableGrants(target).find(
      (candidate) => candidate.key === key,
    );
    if (grant === undefined) return;
    if (
      grant.status.state === "failed" &&
      grant.status.failedOperation === "remove"
    ) {
      if (this.isGrantsListKnown) this.removeGrant(target, key);
      return;
    }
    if (!this.canAdd) return;
    grant.status = { state: "saving" };
    this.enqueueGrantsWrite();
    this.redraw();
  }

  /**
   * Invite the person on a row. The row shows its pending state and nothing
   * else waits (spec P10); the answer replaces it and carries the row's own
   * outcome (spec P3).
   */
  async invite(target: string, key: GrantKey): Promise<void> {
    await this.platform.span(
      "share_panel.invite",
      async () => {
        const grant = this.mutableGrants(target).find(
          (candidate) => candidate.key === key,
        );
        if (grant === undefined || !this.canInvite(target, grant)) return;
        const grantee = grant.grantee;
        const isWhole = target === this.options.wholeService;
        const invitation = {
          ...(grantee.kind === "user"
            ? { user_id: grantee.userId }
            : { email: grantee.value }),
          app: isWhole ? null : target,
          link: this.targetUrl(target),
          workspace_name: this.options.workspaceName ?? null,
          app_display_name: isWhole
            ? null
            : (this.serviceDisplayNames[target] ?? null),
        };
        this.inviteStateByKey.set(key, { state: "inviting" });
        this.redraw();
        const connector = this.ownerConnector;
        const result =
          connector === null || this.isMachineUnknown
            ? this.unaskedShareFailure()
            : await inviteAfterSendingGrants(
                () =>
                  connector.shareInvitations.invite(
                    this.options.hostId,
                    invitation,
                  ),
                // A read tells Imbue Cloud the grants as the workspace holds them.
                () => this.workspace.sharing.get(this.subject),
              );
        if (this.isDisposed) return;
        this.inviteStateByKey.set(
          key,
          this.adoptInviteAnswer(target, grantee, result),
        );
        this.redraw();
      },
      { target },
    );
  }

  /** The row's state after an invite answered, with the outcome the answer
   * itself carries applied to the row. */
  private adoptInviteAnswer(
    target: string,
    grantee: Grantee,
    result: RequestResult,
  ): InviteState {
    const key = outcomeKey(target, grantee);
    if (result.ok) {
      const body = result.body as InvitationResultResponse;
      if (body.outcome === "invited" || body.outcome === "could_not_invite") {
        if (key !== null)
          this.outcomeByKey.set(key, {
            kind: body.outcome,
            invitedAt: body.invited_at ?? null,
            joinedAt: null,
            lastVisitedAt: null,
          });
        return { state: "idle" };
      }
      const sentence = INVITE_REFUSAL_MESSAGES[body.outcome];
      return {
        state: "refused",
        failure:
          sentence === undefined
            ? shareFailureFrom(
                "invite",
                { status: result.status, body: { ...body } },
                this.failureContext(),
              )
            : plainShareFailure(sentence),
      };
    }
    const code = inviteRefusalCodeOf(result);
    return {
      state: "refused",
      failure:
        code !== null
          ? plainShareFailure(INVITE_REFUSAL_MESSAGES[code], result)
          : shareFailureFrom(
              "invite",
              sharingOutcomeOfConnector("Could not invite", result),
              this.failureContext(),
            ),
    };
  }

  /** What the current target's mobile-link control is doing. */
  get mobileLinkState(): MobileLinkState {
    return this.mobileLinkByTarget.get(this.currentTarget) ?? { state: "idle" };
  }

  /** Whether the current target is an app that has registered no address
   * yet, so there is no link of its own to email. */
  get isMobileLinkAwaitingAppLink(): boolean {
    return (
      this.currentTarget !== this.options.wholeService &&
      this.isAwaitingLabel(this.currentTarget)
    );
  }

  /** Whether the current target's link can be emailed now: sharing is on, no
   * request for it is already in flight, and an app has a link of its own. A
   * workspace whose address has not arrived yet is still askable -- the route
   * answers with the wait. */
  get canSendMobileAccessLink(): boolean {
    return (
      this.isPublished &&
      this.mobileLinkState.state !== "sending" &&
      !this.isMobileLinkAwaitingAppLink
    );
  }

  /**
   * Ask Imbue Cloud to email the signed-in account the link to the current
   * target: the whole workspace, or the one app the page is on.
   *
   * Where it goes is not the panel's to choose: the connector reads the
   * address off the session, so the control cannot be aimed at anyone else.
   */
  async sendMobileAccessLink(): Promise<void> {
    if (!this.canSendMobileAccessLink) return;
    const target = this.currentTarget;
    const isWhole = target === this.options.wholeService;
    this.mobileLinkByTarget.set(target, { state: "sending" });
    this.redraw();
    const connector = this.ownerConnector;
    const result =
      connector === null || this.isMachineUnknown
        ? this.unaskedShareFailure()
        : await connector.shareInvitations.sendMobileAccessLink(
            this.options.hostId,
            {
              link: this.targetUrl(target),
              workspace_name: this.options.workspaceName ?? null,
              app_name: isWhole ? null : this.targetDisplayName(target),
            },
          );
    if (this.isDisposed) return;
    this.mobileLinkByTarget.set(
      target,
      adoptMobileLinkAnswer(
        result,
        this.granterEmail,
        this.failureContext(),
        isWhole,
      ),
    );
    this.redraw();
  }

  /** Learn what the granter may learn about every row from a document that
   * carries it (the push behind every save and load answers it); a document
   * that does not is from a desktop or a connector that predates that, and
   * the outcomes route is read instead. */
  private adoptOrReadOutcomes(data: MachineSharingResponse): void {
    const carried = data.invitation_outcomes;
    if (Array.isArray(carried)) this.adoptOutcomes(carried);
    else void this.refreshOutcomes();
  }

  /** A document's outcomes are as fresh as the document, so a read still out
   * answers older ones and is ignored when it lands. */
  private adoptOutcomes(entries: InvitationOutcomeEntry[]): void {
    this.adoptedOutcomesSequence = ++this.outcomesRequestCount;
    this.outcomeByKey = outcomesByKey(entries);
    this.isOutcomesKnown = true;
  }

  /** Read what the granter may learn about every row. Nothing is readable
   * while unpublished: no invitation can be made until publishing again. */
  private async refreshOutcomes(): Promise<void> {
    await this.platform.span("share_panel.refresh_outcomes", async () => {
      if (!this.isPublished) return;
      const connector = this.ownerConnector;
      if (connector === null || this.isMachineUnknown) return;
      const sequence = ++this.outcomesRequestCount;
      const result = await connector.shareInvitations.outcomes(
        this.options.hostId,
      );
      if (this.isDisposed || sequence <= this.adoptedOutcomesSequence) return;
      if (!result.ok) return;
      this.adoptedOutcomesSequence = sequence;
      const entries = result.body.outcomes ?? [];
      this.outcomeByKey = outcomesByKey(entries);
      this.isOutcomesKnown = true;
      this.redraw();
    });
  }

  private buildGrantsDocument(): SharingGrantsDocument {
    const document: SharingGrantsDocument = {
      workspace: this.grantListFor(this.options.wholeService),
      services: {},
    };
    for (const target of this.perAppTargets) {
      const grants = this.grantListFor(target);
      if (isGrantListEmpty(grants)) continue;
      document.services[target] = grants;
    }
    for (const [name, scope] of Object.entries(this.extraServiceGrants))
      document.services[name] = scope;
    return document;
  }

  dispose(): void {
    this.isDisposed = true;
    this.stopReadinessPolling();
    // A read still out finishes into the cache for the next panel; a toggle
    // still out keeps running in the ledger. This panel just stops watching.
    this.unsubscribeStatusQuery();
    this.unsubscribeMutations();
    this.publicationWrite.reset();
    // A save that is waiting for the switch still waits, or it could land
    // between the backend's read of the grants and its write of them. Nothing
    // else tells a closed panel that the switch answered, so it watches the
    // ledger for that alone, and no longer than the save waits.
    this.releaseHeldGrantsWrite();
    if (this.isGrantsWriteHeld) {
      const unsubscribe = this.queryClient.getMutationCache().subscribe(() => {
        this.releaseHeldGrantsWrite();
        if (!this.isGrantsWriteHeld) unsubscribe();
      });
    }
    if (this.grantsSyncRetryTimerId !== null) {
      this.cancel(this.grantsSyncRetryTimerId);
      this.grantsSyncRetryTimerId = null;
    }
  }

  /** One load, a moment from now, while the document has not reached Imbue
   * Cloud: the load sends it again (spec P7). */
  private scheduleGrantsSyncRetry(): void {
    if (this.grantsSyncRetryTimerId !== null || this.isDisposed) return;
    this.grantsSyncRetryTimerId = this.schedule(() => {
      this.grantsSyncRetryTimerId = null;
      if (this.isGrantsSyncPending && !this.isDisposed) void this.load();
    }, GRANTS_SYNC_RETRY_MS);
  }

  /**
   * The step flags and the tunnel-stamp snapshot belong to the workspace's one
   * share, so they reset only here, never on a poll restart.
   */
  private beginProvisioningWait(): void {
    this.isLive = false;
    this.isPublishedLinkFailing = false;
    this.isPublishedLinkChecked = false;
    this.publishedLinkCheckSequence += 1;
    this.isLinkDeadlinePassed = false;
    this.migratedDomainFrom = null;
    this.isCertIssued = false;
    this.isTunnelConnected = false;
    this.tunnelLoginSnapshot = { state: "unseen" };
    this.gatewayState = null;
    this.gatewayError = null;
    this.isGatewaySupportNeeded = false;
    this.gatewayFailedAttemptCount = 0;
    this.gatewayNextRetryAt = null;
  }

  private get isProvisioningInProgress(): boolean {
    return this.isPublishWriteInFlight || this.pollingTarget !== null;
  }

  private stopReadinessPolling(): void {
    this.pollGeneration += 1;
    if (this.readinessTimerId !== null) {
      this.cancel(this.readinessTimerId);
      this.readinessTimerId = null;
    }
    this.pollingTarget = null;
  }

  /**
   * One poll while the on-screen target awaits its link or its label; the
   * responses carry the labels, so a late label lands through it too.
   */
  private syncReadinessPolling(): void {
    // An address is followed as it comes up only by a platform that can
    // bring one up.
    if (
      !this.platform.capabilities.hasPublishing ||
      (!this.isAwaitingLink && !this.isAwaitingLabel(this.currentTarget))
    ) {
      this.stopReadinessPolling();
      return;
    }
    if (this.pollingTarget === this.currentTarget) return;
    this.stopReadinessPolling();
    if (this.isDisposed) return;
    this.pollingTarget = this.currentTarget;
    this.pollStartedAtMs = this.nowMs();
    this.scheduleReadinessProbe(this.currentTarget, this.pollGeneration, 0);
  }

  private scheduleReadinessProbe(
    target: string,
    generation: number,
    elapsedMs: number,
  ): void {
    if (this.isDisposed || generation !== this.pollGeneration) return;
    const interval =
      elapsedMs < READINESS_FAST_PHASE_MS
        ? READINESS_FAST_INTERVAL_MS
        : READINESS_SLOW_INTERVAL_MS;
    this.readinessTimerId = this.schedule(() => {
      void this.probeReadiness(target, generation);
    }, interval);
  }

  private async probeReadiness(
    target: string,
    generation: number,
  ): Promise<void> {
    await this.platform.span(
      "share_panel.probe_readiness",
      async () => {
        if (this.isDisposed || generation !== this.pollGeneration) return;
        this.readinessTimerId = null;
        const elapsed = this.nowMs() - this.pollStartedAtMs;
        if (elapsed > READINESS_DEADLINE_MS) {
          // A link that never answered is said to be not answering, never shown
          // as ready; a wait for an app's label just stops.
          if (this.isAwaitingLink) this.isLinkDeadlinePassed = true;
          this.stopReadinessPolling();
          this.redraw();
          return;
        }
        const result = await this.workspace.sharing.readiness(this.coordinate);
        if (this.isDisposed || generation !== this.pollGeneration) return;
        const body = result.ok
          ? (result.body as SharingReadinessResponse | null)
          : null;
        if (body) {
          this.mergeServiceLabels(body.service_labels);
          if (body.cert_not_after != null) this.isCertIssued = true;
          this.adoptGatewayStatus(body);
          const tunnelStamp = body.last_tunnel_login_at ?? null;
          if (this.tunnelLoginSnapshot.state === "unseen") {
            this.tunnelLoginSnapshot = { state: "seen", stamp: tunnelStamp };
          } else if (
            tunnelStamp !== null &&
            tunnelStamp !== this.tunnelLoginSnapshot.stamp
          ) {
            this.isTunnelConnected = true;
          }
        }
        // Ready means the shell's label origin answers; the on-screen target may
        // still lack its own label (a per-app target registered later), so keep
        // polling until this target's link can actually be shown.
        if (body?.ready === true && this.isLabelKnown(target)) {
          this.markLive();
          return;
        }
        if (body?.ready === true) this.isLive = true;
        if (this.isProvisioningHalted) {
          // The gateway will not try again until the workspace is published again,
          // so polling would only repeat the same answer.
          this.stopReadinessPolling();
          this.redraw();
          return;
        }
        this.redraw();
        this.scheduleReadinessProbe(
          target,
          generation,
          this.nowMs() - this.pollStartedAtMs,
        );
      },
      { target },
    );
  }

  /**
   * Ask once whether a link assumed live really answers. Only a failure the
   * workspace's gateway named is shown: a bare not-ready can be a blip between
   * this machine and the relay, and the link stays usable for anyone it
   * reaches.
   */
  private async checkPublishedLinkHealth(): Promise<void> {
    const sequence = ++this.publishedLinkCheckSequence;
    const result = await this.workspace.sharing.readiness(this.coordinate);
    if (
      this.isDisposed ||
      sequence !== this.publishedLinkCheckSequence ||
      !this.isLive
    )
      return;
    const body = result.ok
      ? (result.body as SharingReadinessResponse | null)
      : null;
    if (body === null) return;
    this.mergeServiceLabels(body.service_labels);
    this.adoptGatewayStatus(body);
    this.isPublishedLinkFailing =
      body.ready !== true &&
      (this.isGatewaySupportNeeded ||
        this.gatewayState === "halted" ||
        this.gatewayState === "retrying");
    this.redraw();
  }

  private adoptGatewayStatus(body: SharingReadinessResponse): void {
    const reported = body.gateway_state ?? null;
    this.gatewayState =
      GATEWAY_STATES.find((state) => state === reported) ?? null;
    this.gatewayError = body.gateway_error ?? null;
    this.isGatewaySupportNeeded = body.gateway_is_support_needed === true;
    this.gatewayFailedAttemptCount = body.gateway_failed_attempt_count ?? 0;
    this.gatewayNextRetryAt = body.gateway_next_retry_at ?? null;
  }

  private markLive(): void {
    this.isLive = true;
    this.isPublishedLinkChecked = true;
    this.isCertIssued = true;
    this.isTunnelConnected = true;
    this.stopReadinessPolling();
    this.redraw();
  }

  private refusalFor(
    target: string,
    kind: GrantAddKind,
    normalized: string,
  ): string | null {
    if (this.isAlreadyGranted(target, kind, normalized))
      return `${normalized} is already granted here.`;
    if (kind === "email")
      return emailRefusalMessage(
        normalized,
        this.options.granterEmail,
        NO_ENTRIES,
        NO_ENTRIES,
      );
    // A panel told no domain of the granter's own holds a domain to the other
    // rules alone.
    const ownDomain =
      this.options.grantableEmailDomain === undefined
        ? normalized
        : normalizeGrantDomain(this.options.grantableEmailDomain);
    return emailDomainRefusalMessage(
      normalized,
      ownDomain,
      this.publicEmailDomains,
      NO_ENTRIES,
      NO_ENTRIES,
    );
  }

  /** An address already listed here counts however it was granted: the account
   * rows carry the address their grant was made with. Only the rows the target
   * shows count, so the granter's own address is refused as their own and not
   * as one listed here. */
  private isAlreadyGranted(
    target: string,
    kind: GrantAddKind,
    normalized: string,
  ): boolean {
    return this.grantsFor(target).some(
      (grant) =>
        isDomainGrant(grant) === (kind === "email_domain") &&
        normalizedValueOf(grant.grantee) === normalized,
    );
  }

  /** The row keeps its key and its place; only what it saves changes. */
  private async upgradeGrantToAccount(
    target: string,
    key: GrantKey,
    email: string,
  ): Promise<void> {
    const connector = this.ownerConnector;
    if (connector === null) return;
    const result = await connector.users.resolve(email);
    if (this.isDisposed) return;
    const record: Partial<IdentityRecord> | null = result.ok
      ? result.body
      : null;
    if (!record || typeof record.user_id !== "string" || !record.user_id)
      return;
    this.identities[record.user_id] = {
      user_id: record.user_id,
      email: typeof record.email === "string" ? record.email : null,
      display_name:
        typeof record.display_name === "string" ? record.display_name : null,
      profile_picture_url:
        typeof record.profile_picture_url === "string"
          ? record.profile_picture_url
          : null,
    };
    const grant = this.mutableGrants(target).find(
      (candidate) => candidate.key === key,
    );
    if (grant === undefined) return;
    grant.grantee = {
      kind: "user",
      userId: record.user_id,
      value: grant.grantee.value,
    };
    grant.status = { state: "saving" };
    this.enqueueGrantsWrite();
    this.redraw();
  }

  private mutableGrants(target: string): Grant[] {
    let grants = this.grantsByTarget.get(target);
    if (grants === undefined) {
      grants = [];
      this.grantsByTarget.set(target, grants);
    }
    return grants;
  }

  /** What a target grants as the document carries it. A row whose add failed is
   * left out until Retry sends it again; a row whose removal failed is still
   * granted, so it stays in until Retry takes it out. */
  private grantListFor(target: string): SharingGrantList {
    const users: string[] = [];
    const emails: string[] = [];
    const emailDomains: string[] = [];
    for (const { grantee, status } of this.mutableGrants(target)) {
      if (status.state === "failed" && status.failedOperation === "add")
        continue;
      if (grantee.kind === "user") pushUnique(users, grantee.userId);
      else if (grantee.kind === "email_domain")
        pushUnique(emailDomains, grantee.value);
      else pushUnique(emails, grantee.value);
    }
    return { users, emails, email_domains: emailDomains };
  }

  /**
   * A re-added address keys as an address while the document may still name
   * that person by account id, so the grantee decides, not the key.
   */
  private discardPendingRemoval(target: string, grantee: Grantee): void {
    const removals = this.removalsByTarget.get(target);
    if (removals === undefined) return;
    const kept = removals.filter(
      (removal) => !isSameGrantee(removal.grant.grantee, grantee),
    );
    if (kept.length === 0) this.removalsByTarget.delete(target);
    else this.removalsByTarget.set(target, kept);
  }

  private enqueueGrantsWrite(): void {
    if (this.isPublishWriteInFlight) {
      this.isGrantsWriteHeld = true;
      return;
    }
    if (this.isGrantsWriteInFlight) {
      this.isGrantsWriteDirty = true;
      return;
    }
    this.grantsWrites = this.runGrantsWrites();
  }

  /** Send the save that waited for the switch, once the switch has answered. */
  private releaseHeldGrantsWrite(): void {
    if (!this.isGrantsWriteHeld || this.isPublishWriteInFlight) return;
    this.isGrantsWriteHeld = false;
    this.enqueueGrantsWrite();
  }

  /** One write at a time, each built from the state as it then stands, so the
   * edits made during one all ride the single write that follows it. */
  private async runGrantsWrites(): Promise<void> {
    this.isGrantsWriteInFlight = true;
    try {
      await this.writeGrantsOnce();
      // A closed panel still sends what it owes, and holds nothing more for
      // a switch: the only save it watches the switch for is one that was
      // waiting when it closed.
      while (this.isGrantsWriteDirty) {
        this.isGrantsWriteDirty = false;
        if (this.isPublishWriteInFlight && !this.isDisposed) {
          this.isGrantsWriteHeld = true;
          break;
        }
        await this.writeGrantsOnce();
      }
    } finally {
      this.isGrantsWriteInFlight = false;
    }
  }

  private async writeGrantsOnce(): Promise<void> {
    await this.platform.span("share_panel.write_grants", async () => {
      const document = this.buildGrantsDocument();
      const carriedRows = this.carriedRowSignatures();
      const carriedRemovals = this.carriedRemovals();
      const sequence = this.nextStatusSequence();
      const result = await this.workspace.sharing.putGrants(
        this.subject,
        document,
        this.grantsBuiltOn,
      );
      if (this.isDisposed) return;
      if (
        !result.ok &&
        reasonFromBody(result.body) === GRANTS_MOVED_REASON &&
        this.movedGrantsSaveCount < REWRITE_LIMIT
      ) {
        // Nothing was written. The rows still saving and the removals still
        // pending are this panel's change, and are sent again on top of the
        // grants as they now stand.
        this.movedGrantsSaveCount += 1;
        const isReadAgain = await this.readGrantsAgain();
        if (this.isDisposed) return;
        if (isReadAgain) {
          this.enqueueGrantsWrite();
          this.redraw();
          return;
        }
      }
      this.movedGrantsSaveCount = 0;
      if (result.ok) {
        // Read back before settling: the merge keeps every row still saving, and
        // this write's rows are settled on top of what came back.
        const document = result.body as MachineSharingResponse;
        if (this.adoptStatusDocument(document, sequence)) {
          this.queryClient.setQueryData(this.queryKey, document);
          this.adoptOrReadOutcomes(document);
        } else {
          // An older answer says nothing about the rows as they stand now.
          void this.refreshOutcomes();
        }
        this.markCarriedRows(carriedRows, { state: "settled" });
        this.maybeAutoInviteGrantedPeople();
        this.redraw();
        return;
      }
      // A refusal saves nothing, so the rest of the document is sent again
      // without the rows it named. A refusal naming nothing this panel can drop
      // would send the same document forever, so it is reported as a failure.
      const refusals = grantRefusalsFrom(result.status, result.body);
      // Imbue Cloud refuses an entry after the workspace has stored the
      // document that named it, so the save that takes the entry back out is
      // built on what the workspace then holds.
      const written = grantsWrittenBeforeRefusal(result.body);
      if (refusals !== null && written !== null) this.grantsBuiltOn = written;
      if (refusals !== null && this.applyRefusals(refusals) > 0) {
        this.enqueueGrantsWrite();
      } else {
        // A refusal naming no row this panel can mark is not the entry's own
        // fault, so the rows it carried can be tried again.
        const failure =
          refusals === null
            ? shareFailureFrom("save", result, this.failureContext())
            : plainShareFailure("Couldn't save this change.", result);
        this.markCarriedRows(carriedRows, {
          state: "failed",
          failedOperation: "add",
          failure,
          isRefused: false,
        });
        this.restoreRemovals(carriedRemovals, failure);
      }
      this.redraw();
    });
  }

  /** What each in-flight row looked like when the write was built, so an edit
   * that lands during the write is not reported as that write's outcome. */
  private carriedRowSignatures(): Map<string, Map<GrantKey, GrantKey>> {
    const carried = new Map<string, Map<GrantKey, GrantKey>>();
    for (const [target, grants] of this.grantsByTarget) {
      const signatures = new Map<GrantKey, GrantKey>();
      for (const grant of grants) {
        if (grant.status.state === "saving")
          signatures.set(grant.key, grantSignature(grant));
      }
      if (signatures.size > 0) carried.set(target, signatures);
    }
    return carried;
  }

  private carriedRemovals(): Map<string, PendingRemoval[]> {
    const carried = new Map<string, PendingRemoval[]>();
    for (const [target, removals] of this.removalsByTarget)
      carried.set(target, [...removals]);
    return carried;
  }

  private markCarriedRows(
    carried: Map<string, Map<GrantKey, GrantKey>>,
    status: GrantStatus,
  ): void {
    for (const [target, signatures] of carried) {
      for (const grant of this.mutableGrants(target)) {
        const signature = signatures.get(grant.key);
        if (
          signature === undefined ||
          grant.status.state !== "saving" ||
          grantSignature(grant) !== signature
        )
          continue;
        grant.status = status;
      }
    }
  }

  private restoreRemovals(
    carried: Map<string, PendingRemoval[]>,
    failure: ShareFailure,
  ): void {
    for (const [target, removals] of carried) {
      const grants = this.mutableGrants(target);
      for (const removal of removals) {
        if (!this.forgetRemoval(target, removal)) continue;
        removal.grant.status = {
          state: "failed",
          failedOperation: "remove",
          failure,
          isRefused: false,
        };
        grants.splice(Math.min(removal.idx, grants.length), 0, removal.grant);
      }
      this.grantsByTarget.set(target, orderGrants(grants, this.identities));
    }
  }

  private forgetRemoval(target: string, removal: PendingRemoval): boolean {
    const removals = this.removalsByTarget.get(target);
    if (removals === undefined) return false;
    const kept = removals.filter((pending) => pending !== removal);
    if (kept.length === removals.length) return false;
    if (kept.length === 0) this.removalsByTarget.delete(target);
    else this.removalsByTarget.set(target, kept);
    return true;
  }

  private applyRefusals(refusals: GrantRefusal[]): number {
    let markedCount = 0;
    for (const refusal of refusals) {
      const target =
        refusal.scope === WORKSPACE_GRANT_SCOPE
          ? this.options.wholeService
          : refusal.scope;
      const isDomainRefusal = refusal.kind === "email_domain";
      const normalized = normalizeGrantValue(
        isDomainRefusal ? "email_domain" : "email",
        refusal.value,
      );
      const grant = this.mutableGrants(target).find(
        (candidate) =>
          normalizedValueOf(candidate.grantee) === normalized &&
          isDomainGrant(candidate) === isDomainRefusal,
      );
      if (grant === undefined || grant.status.state === "failed") continue;
      grant.status = {
        state: "failed",
        failedOperation: "add",
        failure: plainShareFailure(refusal.message),
        isRefused: true,
      };
      markedCount += 1;
    }
    return markedCount;
  }

  private nextStatusSequence(): StatusSequence {
    this.statusRequestCount += 1;
    return this.statusRequestCount as StatusSequence;
  }

  private adoptStatusDocument(
    body: unknown,
    sequence: StatusSequence,
  ): boolean {
    if (
      this.adoptedStatusSequence !== null &&
      sequence < this.adoptedStatusSequence
    )
      return false;
    this.adoptedStatusSequence = sequence;
    const data = body as MachineSharingResponse;
    // A write sent before the switch was thrown answers with the publication
    // as it was then, which must not move the switch back under the publish.
    if (!this.isPublishWriteInFlight) this.adoptPublication(data);
    this.adoptShareableApps(data.shareable_apps);
    this.mergeServiceLabels(data.service_labels);
    if (data.service_icons) this.serviceIcons = { ...data.service_icons };
    for (const [userId, record] of Object.entries(data.identities ?? {}))
      this.identities[userId] = record;
    if (data.grants) {
      this.isGrantsListKnown = true;
      this.grantsBuiltOn = data.grants;
      this.adoptGrants(data.grants);
    }
    if ("grants_synced" in data) {
      this.grantsSynced = data.grants_synced ?? null;
      if (this.isGrantsSyncPending) this.scheduleGrantsSyncRetry();
    }
    return true;
  }

  private adoptPublication(data: MachineSharingResponse): void {
    this.isPublishedByDocument = Boolean(data.enabled);
    this.machineUrl = data.url ?? null;
    this.publicationUnknownReason = data.publication_unknown_reason ?? null;
    this.isPublicationUnconfirmed = data.is_connector_pending === true;
    this.isAddressMoveBroken = false;
    this.keepConfirmedLink(data);
  }

  /** The newest throw of this workspace's switch, from any panel, answered or
   * not; undefined when none is remembered. */
  private latestPublicationMutation(): Mutation | undefined {
    return this.queryClient
      .getMutationCache()
      .findAll({ mutationKey: this.publicationMutationKey, exact: true })
      .at(-1);
  }

  /** A throw of this workspace's switch moved on, in this panel or another. */
  private onMutationEvent(event: MutationCacheNotifyEvent): void {
    const mutation = event.mutation;
    if (
      mutation === undefined ||
      !matchMutation(
        { mutationKey: this.publicationMutationKey, exact: true },
        mutation,
      )
    )
      return;
    if (
      event.type === "updated" &&
      event.action.type === "success" &&
      mutation === this.latestPublicationMutation()
    ) {
      const document = event.action.data as MachineSharingResponse;
      const attempt = mutation.state.context;
      // A toggle thrown from an earlier panel predates everything this one has
      // read, so only this panel's own write takes a place among its status
      // requests; the grants arrive with the read this panel has out.
      if (isPublicationAttempt(attempt) && attempt.owner === this)
        this.adoptStatusDocument(document, attempt.sequence);
      // The route that created the link is the authority on it, even when a
      // write served after it has already brought the grants forward.
      this.adoptPublication(document);
      // Only a workspace that now has a link can be invited to; taking the
      // address away leaves the outcomes alone (spec O5).
      if (this.isPublished) {
        this.adoptOrReadOutcomes(document);
        this.maybeAutoInviteGrantedPeople();
      }
      this.syncReadinessPolling();
    }
    this.releaseHeldGrantsWrite();
    this.redraw();
  }

  /** Read the grants again after a save found them changed elsewhere, and
   * take them into the rows: a settled row follows the document, and a row
   * still saving or still being taken out stays as it is. False when they
   * could not be read. */
  private async readGrantsAgain(): Promise<boolean> {
    const sequence = this.nextStatusSequence();
    const result = await this.workspace.sharing.get(this.subject);
    if (this.isDisposed || !result.ok) return false;
    const document = result.body as MachineSharingResponse;
    if (!document.grants) return false;
    if (this.adoptStatusDocument(document, sequence)) {
      this.queryClient.setQueryData(this.queryKey, document);
      this.adoptOrReadOutcomes(document);
    }
    return true;
  }

  private async readStatusDocument(): Promise<MachineSharingResponse> {
    const result = await this.workspace.sharing.get(this.subject);
    if (!result.ok) throw new SharingRequestError(result);
    return result.body as MachineSharingResponse;
  }

  private async writePublication(
    isPublishing: boolean,
  ): Promise<MachineSharingResponse> {
    const result = await (isPublishing
      ? this.workspace.sharing.publish(this.coordinate)
      : this.workspace.sharing.unpublish(this.coordinate));
    if (!result.ok) throw new SharingRequestError(result);
    return result.body as MachineSharingResponse;
  }

  /** Take the workspace's own list of the apps that can be shared, where a
   * document carries one. A target the panel already lists keeps its place,
   * so the nav does not reorder under the reader when the list arrives. */
  private adoptShareableApps(apps: ShareableApp[] | undefined): void {
    if (!Array.isArray(apps)) return;
    const targets = apps.filter(
      (app) =>
        app.name !== this.options.wholeService &&
        !RESERVED_TARGET_PREFIXES.some((prefix) => app.name.startsWith(prefix)),
    );
    const namesOf = (isSystem: boolean): string[] =>
      targets.filter((app) => app.is_system === isSystem).map((app) => app.name);
    this.appServices = inKeptOrder(this.appServices, namesOf(false));
    this.systemServices = inKeptOrder(this.systemServices, namesOf(true));
    for (const app of targets)
      if (app.display_name) this.serviceDisplayNames[app.name] = app.display_name;
    if (!this.knownTargets.includes(this.currentTarget))
      this.currentTarget = this.options.wholeService;
  }

  private mergeServiceLabels(labels: Record<string, string> | undefined): void {
    Object.assign(this.serviceLabels, nonEmptyLabels(labels));
  }

  /** Replace the settled rows from the document, keeping the edits that have
   * not landed yet: rows still saving or failed stay, and a row removed here
   * stays gone until a readback no longer carries it. */
  private adoptGrants(document: SharingGrantsDocument): void {
    const services = document.services ?? {};
    for (const target of this.knownTargets) {
      const scope =
        target === this.options.wholeService
          ? document.workspace
          : services[target];
      this.adoptScope(target, scope);
    }
    this.extraServiceGrants = {};
    for (const [name, scope] of Object.entries(services)) {
      if (this.knownTargets.includes(name)) continue;
      this.extraServiceGrants[name] = scope;
    }
  }

  private adoptScope(
    target: string,
    scope: SharingGrantList | undefined,
  ): void {
    const entries = scopeEntries(scope, this.identities);
    this.clearLandedRemovals(target, entries);
    const removals = this.removalsByTarget.get(target) ?? [];
    const live = entries.filter(
      (entry) =>
        !removals.some((removal) =>
          isSameGrantee(removal.grant.grantee, entry),
        ),
    );
    const matchedIdxes = new Set<number>();
    const kept: Grant[] = [];
    for (const grant of this.mutableGrants(target)) {
      const idx = live.findIndex(
        (entry, entryIdx) =>
          !matchedIdxes.has(entryIdx) && isSameGrantee(grant.grantee, entry),
      );
      if (idx >= 0) {
        matchedIdxes.add(idx);
        if (grant.status.state === "settled") adoptIntoGrant(grant, live[idx]);
        kept.push(grant);
      } else if (grant.status.state !== "settled") {
        kept.push(grant);
      }
    }
    const added = live
      .filter((_entry, idx) => !matchedIdxes.has(idx))
      .map(grantFromEntry);
    this.grantsByTarget.set(
      target,
      orderGrants([...kept, ...added], this.identities),
    );
  }

  /** Forget the removals this document no longer carries: they have landed. */
  private clearLandedRemovals(target: string, entries: Grantee[]): void {
    const removals = this.removalsByTarget.get(target);
    if (removals === undefined) return;
    const pending = removals.filter((removal) =>
      entries.some((entry) => isSameGrantee(removal.grant.grantee, entry)),
    );
    if (pending.length === 0) this.removalsByTarget.delete(target);
    else this.removalsByTarget.set(target, pending);
  }

  private redraw(): void {
    (this.options.redraw ?? m.redraw)();
  }
}

/** A target's link under a share's base URL, or null while the target has no
 * label: only `<label>.<domain>` origins route, so there is no fallback to the
 * bare domain. */
function linkUnder(baseUrl: string, label: string | undefined): string | null {
  if (!label) return null;
  let host: string;
  try {
    host = new URL(baseUrl).host;
  } catch {
    return null;
  }
  return `https://${label}.${host}/`;
}

function nonEmptyLabels(
  labels: Record<string, string> | undefined,
): Record<string, string> {
  return Object.fromEntries(
    Object.entries(labels ?? {}).filter(([, label]) => Boolean(label)),
  );
}

/** A kept link as one comparable value; null for none. Labels are sorted, so
 * the same link in another order reads as the same. */
function linkSignature(link: SavedShareLink | null): string | null {
  if (link === null) return null;
  const labels = Object.entries(link.service_labels).sort(([one], [other]) =>
    one.localeCompare(other),
  );
  return JSON.stringify([link.url, labels]);
}

function normalizeGrantValue(kind: GrantKind, value: string): string {
  return kind === "email_domain"
    ? normalizeGrantDomain(value)
    : normalizeGrantAddress(value);
}

function normalizedValueOf(grantee: Grantee): string | null {
  return grantee.value === null
    ? null
    : normalizeGrantValue(grantee.kind, grantee.value);
}

function isDomainGrant(grant: Grant): boolean {
  return grant.grantee.kind === "email_domain";
}

/** Domain grants first, then individuals, each keeping the order it arrived in. */
/**
 * The one order every grant list in the panel is drawn in: domains first,
 * then people, each group alphabetical by what its row reads as.
 *
 * Domains lead because one of them admits more people than any row below it,
 * and a reader scanning for who can get in should meet the widest grants
 * first. Sorting on the rendered text rather than the stored value is what
 * makes the list scannable: a row showing an account's display name sorts
 * under that name, not under the address or the id behind it.
 */
function orderGrants(
  grants: Grant[],
  identities: Record<string, IdentityRecord>,
): Grant[] {
  const byRenderedName = (one: Grant, other: Grant): number =>
    grantSortKey(one, identities).localeCompare(
      grantSortKey(other, identities),
    );
  return [
    ...grants.filter(isDomainGrant).sort(byRenderedName),
    ...grants.filter((grant) => !isDomainGrant(grant)).sort(byRenderedName),
  ];
}

/** What a row reads as, folded for comparison; mirrors the view's grantText. */
function grantSortKey(
  grant: Grant,
  identities: Record<string, IdentityRecord>,
): string {
  const grantee = grant.grantee;
  if (grantee.kind !== "user") return (grantee.value ?? "").toLowerCase();
  const record = identities[grantee.userId];
  const shown =
    record?.display_name || record?.email || grantee.value || grantee.userId;
  return shown.toLowerCase();
}

function grantKey(grantee: Grantee): GrantKey {
  const name =
    grantee.kind === "user"
      ? grantee.userId
      : normalizeGrantValue(grantee.kind, grantee.value);
  return `${grantee.kind}:${name}` as GrantKey;
}

/** What a row would put in the document, so a row edited during a write is
 * told apart from the one that write carried: the key its grantee mints now,
 * which the row's own fixed key stops matching once the grantee changes. */
function grantSignature(grant: Grant): GrantKey {
  return grantKey(grant.grantee);
}

/** Every name one grantee answers to across a document and the panel's rows. */
function granteeIdentities(grantee: Grantee): string[] {
  const identities: string[] = [];
  if (grantee.kind === "user") identities.push(`user:${grantee.userId}`);
  const normalized = normalizedValueOf(grantee);
  if (normalized !== null)
    identities.push(
      `${grantee.kind === "email_domain" ? "domain" : "individual"}:${normalized}`,
    );
  return identities;
}

function isSameGrantee(one: Grantee, other: Grantee): boolean {
  const otherIdentities = granteeIdentities(other);
  return granteeIdentities(one).some((identity) =>
    otherIdentities.includes(identity),
  );
}

/** A scope's entries in the order the document lists them. */
function scopeEntries(
  scope: SharingGrantList | undefined,
  identities: Record<string, IdentityRecord>,
): Grantee[] {
  if (!scope) return [];
  return [
    ...(scope.users ?? []).map((userId) => ({
      kind: "user" as const,
      userId,
      value: identities[userId]?.email ?? null,
    })),
    ...scope.emails.map((email) => ({
      kind: "email" as const,
      value: email,
    })),
    ...scope.email_domains.map((domain) => ({
      kind: "email_domain" as const,
      value: domain,
    })),
  ];
}

function grantFromEntry(grantee: Grantee): Grant {
  return {
    key: grantKey(grantee),
    grantee,
    status: { state: "settled" },
    addedAtMs: null,
  };
}

/** Take the document's account of a row, keeping the address it was typed with
 * when the document knows no better one. */
function adoptIntoGrant(grant: Grant, entry: Grantee): void {
  grant.grantee =
    entry.kind === "user" && entry.value === null
      ? { ...entry, value: grant.grantee.value }
      : entry;
}

function isGrantListEmpty(grants: SharingGrantList): boolean {
  return (
    (grants.users?.length ?? 0) === 0 &&
    grants.emails.length === 0 &&
    grants.email_domains.length === 0
  );
}

function pushUnique(values: string[], value: string): void {
  if (!values.includes(value)) values.push(value);
}

/** The name the outcomes route lists a row under, or null for a domain row,
 * which is never invited. */
function outcomeKey(target: string, grantee: Grantee): string | null {
  if (grantee.kind === "user") return `${target}|user:${grantee.userId}`;
  if (grantee.kind === "email")
    return `${target}|email:${normalizeGrantAddress(grantee.value)}`;
  return null;
}

function outcomesByKey(
  entries: InvitationOutcomeEntry[],
): Map<string, GrantOutcome> {
  const outcomes = new Map<string, GrantOutcome>();
  for (const entry of entries) {
    const kind = entry.outcome;
    if (kind !== "invited" && kind !== "could_not_invite" && kind !== "joined")
      continue;
    const grantee: Grantee =
      entry.kind === "user"
        ? { kind: "user", userId: entry.value, value: null }
        : { kind: "email", value: entry.value };
    const key = outcomeKey(entry.app, grantee);
    if (key === null) continue;
    outcomes.set(key, {
      kind,
      invitedAt: entry.invited_at ?? null,
      joinedAt: entry.joined_at ?? null,
      lastVisitedAt: entry.last_visited_at ?? null,
    });
  }
  return outcomes;
}

/** The panel's reading of what the mobile-link route answered. */
function adoptMobileLinkAnswer(
  result: RequestResult,
  granterEmail: string,
  context: { isWorkspaceStopped: boolean },
  isWhole: boolean,
): MobileLinkState {
  if (result.ok) {
    const body = result.body as MobileAccessLinkResponse;
    if (body.outcome === "sent")
      return {
        state: "sent",
        recipientEmail: body.recipient_email || granterEmail,
      };
    return {
      state: "refused",
      failure: shareFailureFrom(
        "mobile_link",
        { status: result.status, body: { ...body } },
        context,
      ),
    };
  }
  // Every 409 of Imbue Cloud's means the same thing to a reader: there is no
  // address to send yet.
  if (result.answeredBy === "upstream" && result.status === 409)
    return {
      state: "refused",
      failure: plainShareFailure(mobileLinkNoAccessPointMessage(isWhole), result),
    };
  return {
    state: "refused",
    failure: shareFailureFrom(
      "mobile_link",
      sharingOutcomeOfConnector("Could not email the link", result),
      context,
    ),
  };
}

/** A failure whose sentence explains itself, with whatever the route said
 * behind "See details". */
function plainShareFailure(
  message: string,
  outcome: RequestOutcome | null = null,
): ShareFailure {
  return {
    error: {
      message,
      details: outcome === null ? "" : responseDetails(outcome),
    },
    remedies: [],
    isBugReportOffered: false,
  };
}

/** The code of an invitation Imbue Cloud refused for a reason the panel has a
 * sentence for, or null. */
function inviteRefusalCodeOf(outcome: RequestOutcome): string | null {
  if (outcome.answeredBy !== "upstream") return null;
  const code = connectorFailureOf(outcome).code;
  return code !== null && code in INVITE_REFUSAL_MESSAGES ? code : null;
}

function grantRefusalsFrom(
  status: number,
  body: ResponseBody,
): GrantRefusal[] | null {
  if (status !== 400 || body === null || body instanceof TextResponseBody)
    return null;
  const refusals = body["refusals"];
  if (body["error"] !== "grant_refused" || !Array.isArray(refusals))
    return null;
  return refusals as GrantRefusal[];
}

/** The grants a refused save left in the workspace, where the refusal says
 * so; null for a refusal that came before anything was written. */
function grantsWrittenBeforeRefusal(
  body: ResponseBody,
): SharingGrantsDocument | null {
  if (body === null || body instanceof TextResponseBody) return null;
  const grants = body["grants"];
  return typeof grants === "object" && grants !== null && !Array.isArray(grants)
    ? (grants as unknown as SharingGrantsDocument)
    : null;
}
