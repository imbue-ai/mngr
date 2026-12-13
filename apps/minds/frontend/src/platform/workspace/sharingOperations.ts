// Reading and saving who a workspace is shared with, composed from the two
// owners of that state and the same code on every platform.
//
// The workspace owns its grants and whether it holds share materials, and
// serves both through its routes (`GET /api/workspace/sharing`,
// `PUT /api/workspace/sharing/grants`). The connector owns the share that gives
// the workspace its address on the web, the invitations made from its copy of
// the grants, and every account's identity. Whether a workspace's share is
// brought up, and giving it web access or taking that away, need the user's
// computer and are no part of this.
//
// A read of a workspace that holds share materials ends in one connector call,
// the grants push: it tells the connector the grants as they stand and answers
// the share, each invitation's outcome and each granted account's record.
//
// A read and a save of one workspace run one after the other. The read made
// without the connector, and the read of a workspace that cannot be asked,
// wait on nothing.
//
// The grants have more than one writer: each of the owner's clients, and the
// workspace's share gateway, which turns an invited address into the account
// that arrived with it. A save is a whole document, so it says which grants
// it was built on, and is not written over grants that have changed since:
// it answers `GRANTS_MOVED`, and the caller reads the grants again, makes its
// change to them and saves once more.
//
// Every method answers the document the share panel draws from, or a sharing
// failure (`sharingFailures.ts`).

import type {
  IdentityRecord,
  MachineSharingResponse,
  ShareableApp,
  SharingGrantList,
  SharingGrantsDocument,
} from "../../models/workspaceOptions";
import { connectorFailureOf } from "../connector/failure";
import type {
  ConnectorShareGrants,
  ShareGrantsPush,
  ShareGrantsPushed,
} from "../connector/shareGrants";
import { isShareActive } from "../connector/shareStatus";
import type {
  ConnectorShareStatus,
  ShareStatus,
} from "../connector/shareStatus";
import type { ConnectorUsers, UserRecord } from "../connector/users";
import type { ClientResult, JsonObject, RequestOutcome } from "../result";
import { loginLapsedFailure } from "./refusals";
import { WORKSPACE_SHELL_SERVICE_NAME } from "./routes";
import type { WorkspaceRouteCall, WorkspaceRoutes } from "./routes";
import {
  normalizedGrantsDocument,
  validateGrantsDocument,
} from "./shareGrantRules";
import type { GrantRefusal } from "./shareGrantRules";
import {
  grantsRefusedFailure,
  newerWorkspaceSharingFailure,
  sharingFailure,
  sharingFailureOfConnector,
  sharingReasonOfConnectorFailure,
} from "./sharingFailures";
import type {
  SharingFailure,
  SharingFailureReason,
} from "./sharingFailures";

export const WORKSPACE_SHARING_PATH = "/api/workspace/sharing";
export const WORKSPACE_SHARING_GRANTS_PATH = "/api/workspace/sharing/grants";

/** Why no account can say whether a workspace is shared, where that leaves it
 * unknown and not plainly unshared. */
export type SharingOwnerAbsence = "OWNER_SIGNED_OUT" | "UNREADABLE";

/** Why no signed-in account can share a workspace, as its platform found it. */
export type SharingOwnerFailure = Extract<
  SharingFailureReason,
  | "NOT_SIGNED_IN"
  | "OWNER_SIGNED_OUT"
  | "NOT_LINKED"
  | "ACCOUNTS_UNREADABLE"
  | "UNAVAILABLE"
>;

/** What a caller knows of the workspace whose sharing it reads or saves. */
export interface SharingSubject {
  /** What the workspace's routes know it by. */
  readonly workspaceId: string;
  /** What the connector knows the workspace's share by; "" when the platform
   * does not know the workspace's machine. */
  readonly hostId: string;
  /** The account the workspace is shared from; null when none that is signed
   * in here shares it. */
  readonly ownerAccountId: string | null;
  /** With no such account, why that leaves the workspace's sharing unknown;
   * null when it leaves it plainly unshared. */
  readonly ownerAbsence: SharingOwnerAbsence | null;
  /** With no such account, why there is none, which what is refused for want
   * of one is answered with; null when the platform does not say. */
  readonly ownerFailure: SharingOwnerFailure | null;
  /** That account's own address, which may never be granted. */
  readonly granterEmail: string;
  /** The name its owner gave the workspace; null when it has none. */
  readonly workspaceName: string | null;
  /** The origin label of the workspace's shell, which the workspace's sharing
   * state does not name; "" when the platform does not know it. */
  readonly shellLabel: string;
  /** The mail providers anyone can sign up at, which no domain grant may name. */
  readonly publicEmailDomains: readonly string[];
}

/** The connector's part in a workspace's sharing, as the account that shares
 * the workspace. */
export interface SharingConnector {
  readonly shareGrants: ConnectorShareGrants;
  readonly shareStatus: ConnectorShareStatus;
  readonly users: ConnectorUsers;
}

export type SharingResult = ClientResult<MachineSharingResponse>;

export interface SharingOperations {
  /** The share as the connector and the workspace have it. */
  read(subject: SharingSubject): Promise<SharingResult>;
  /** What `read` answers of a workspace that cannot be asked: the share as
   * the connector has it, and grants that are not known. */
  readUnreached(subject: SharingSubject): Promise<SharingResult>;
  /** The share as the workspace alone can tell it, with no call to the
   * connector. */
  readLocal(subject: SharingSubject): Promise<SharingResult>;
  /** What `readLocal` answers of a workspace that cannot be asked: grants
   * that are not known, and a share only the connector can tell. */
  readLocalUnreached(subject: SharingSubject): SharingResult;
  /** Replace whom the workspace and each of its apps admit, and tell the
   * connector when the workspace has an address on the web.
   *
   * `builtOn` is the grants the document was made from, as an earlier read or
   * save answered them; null where the caller holds none. The document is
   * written only while the workspace still holds those grants, and the save
   * answers `GRANTS_MOVED` otherwise, having written nothing.
   *
   * The connector refuses entries only once the workspace has stored the
   * document. That refusal carries the stored document as `grants`, which a
   * save that takes the refused entries back out names as `builtOn`. */
  saveGrants(
    subject: SharingSubject,
    grants: SharingGrantsDocument,
    builtOn: SharingGrantsDocument | null,
  ): Promise<SharingResult>;
}

interface RouteGrantList {
  readonly users?: readonly string[];
  readonly emails?: readonly string[];
  readonly email_domains?: readonly string[];
}

interface RouteGrants {
  readonly workspace?: RouteGrantList;
  readonly services?: Readonly<Record<string, RouteGrantList>>;
}

/** What `GET /api/workspace/sharing` answers. */
interface SharingStateAnswer {
  readonly is_shared: boolean;
  readonly grants: RouteGrants | null;
  readonly grants_error: string;
  /** Absent from a template that serves the route and predates the list. */
  readonly shareable_apps?: readonly ShareableApp[];
  /** Absent from a template that predates it. */
  readonly grants_revision?: string;
}

/** What `PUT /api/workspace/sharing/grants` answers. */
interface GrantsStoredAnswer {
  readonly grants: RouteGrants;
}

/** A workspace's sharing state as it was read, or why it was not. */
type SharingStateRead =
  | {
      readonly kind: "READ";
      readonly isShared: boolean;
      /** Empty for a workspace that holds no grants document. */
      readonly grants: SharingGrantsDocument;
      /** Null for an answer with no list, which is not a workspace with no apps. */
      readonly apps: readonly ShareableApp[] | null;
      /** What a save names so that the workspace refuses it once the grants
       * have changed; null for a template that names none. */
      readonly revision: string | null;
    }
  | { readonly kind: "UNREADABLE_GRANTS" }
  | { readonly kind: "UNREACHED"; readonly detail: string }
  /** The workspace was not asked, for the reason
   * `WorkspaceRouteCall.isLoginLapsed` names. */
  | { readonly kind: "LOGIN_LAPSED" }
  | { readonly kind: "OLDER_TEMPLATE" }
  | { readonly kind: "NEWER_WORKSPACE" };

/** What telling the connector the grants came to. */
type GrantsSync =
  | { readonly kind: "NOT_PUSHED" }
  | { readonly kind: "PUSHED"; readonly pushed: ShareGrantsPushed }
  /** The connector says the workspace has no address on the web. */
  | { readonly kind: "UNPUBLISHED" }
  | { readonly kind: "REFUSED"; readonly refusals: readonly GrantRefusal[] }
  | { readonly kind: "FAILED"; readonly outcome: RequestOutcome };

interface Publication {
  /** The active share; null when there is none, or it is not known. */
  readonly share: ShareStatus | null;
  /** Why the share is not known; null when it, or its absence, was read. */
  readonly unknownReason: SharingOwnerAbsence | null;
  /** The read that failed, when one did. */
  readonly failure: RequestOutcome | null;
}

const NO_SHARE: Publication = {
  share: null,
  unknownReason: null,
  failure: null,
};

const GRANTS_ERROR_UNREADABLE = "UNREADABLE";
const INVALID_GRANTS_CODE = "INVALID_GRANTS";
const GRANTS_MOVED_CODE = "GRANTS_MOVED";
const NOT_PUBLISHED_CODE = "not_published";
const GRANTS_REFUSED_CODE = "grants_refused";

/** How long an account's record is kept: a name or a picture changes rarely,
 * and a read of an unshared workspace would otherwise ask for every one. */
export const IDENTITY_KEPT_MS = 24 * 60 * 60 * 1000;

function isObject(value: unknown): value is JsonObject {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function stringsOf(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((entry): entry is string => typeof entry === "string")
    : [];
}

function grantListOf(value: unknown): SharingGrantList {
  const list = isObject(value) ? value : {};
  return {
    users: stringsOf(list.users),
    emails: stringsOf(list.emails),
    email_domains: stringsOf(list.email_domains),
  };
}

function grantsDocumentOf(value: unknown): SharingGrantsDocument {
  const document = isObject(value) ? value : {};
  const services = isObject(document.services) ? document.services : {};
  return {
    workspace: grantListOf(document.workspace),
    services: Object.fromEntries(
      Object.entries(services).map(([name, entry]) => [
        name,
        grantListOf(entry),
      ]),
    ),
  };
}

/** How a name begins when it is a workspace's own coordinate and no app of
 * it, so it is no target by itself. */
export const RESERVED_TARGET_PREFIXES = ["host-", "agent-"] as const;

/** Whether a listed name is an app's. The shell is the whole workspace and
 * never an app of its own, and neither is a name kept for the workspace's
 * coordinates. */
function isAppName(name: unknown): name is string {
  return (
    typeof name === "string" &&
    name !== WORKSPACE_SHELL_SERVICE_NAME &&
    !RESERVED_TARGET_PREFIXES.some((prefix) => name.startsWith(prefix))
  );
}

/** The apps a workspace lists as shareable by themselves, whatever else the
 * list holds; null when it lists none at all. */
function shareableAppsOf(value: unknown): ShareableApp[] | null {
  if (!Array.isArray(value)) return null;
  return value.flatMap((entry) =>
    isObject(entry) && isAppName(entry.name)
      ? [
          {
            name: entry.name,
            label: typeof entry.label === "string" ? entry.label : "",
            display_name:
              typeof entry.display_name === "string" ? entry.display_name : "",
            is_system: entry.is_system === true,
          },
        ]
      : [],
  );
}

function stateReadOf(
  call: WorkspaceRouteCall<SharingStateAnswer>,
): SharingStateRead {
  if (call.reach === "NEWER_WORKSPACE") return { kind: "NEWER_WORKSPACE" };
  if (call.reach === "NOT_SERVED") return { kind: "OLDER_TEMPLATE" };
  if (call.isLoginLapsed) return { kind: "LOGIN_LAPSED" };
  const answer = call.answer;
  if (call.reach !== "SERVED" || answer === null)
    return {
      kind: "UNREACHED",
      detail: call.failureDetail || call.refusal?.detail || "",
    };
  if (typeof answer.is_shared !== "boolean")
    return {
      kind: "UNREACHED",
      detail: "the workspace answered something this app cannot read",
    };
  if (answer.grants_error === GRANTS_ERROR_UNREADABLE)
    return { kind: "UNREADABLE_GRANTS" };
  return {
    kind: "READ",
    isShared: answer.is_shared,
    grants: grantsDocumentOf(answer.grants),
    apps: shareableAppsOf(answer.shareable_apps),
    revision:
      typeof answer.grants_revision === "string"
        ? answer.grants_revision
        : null,
  };
}

function isSameEntries(
  one: readonly string[] | undefined,
  other: readonly string[] | undefined,
): boolean {
  const entries = new Set(one ?? []);
  const others = new Set(other ?? []);
  return (
    entries.size === others.size &&
    [...entries].every((entry) => others.has(entry))
  );
}

function isSameGrantList(
  one: SharingGrantList | undefined,
  other: SharingGrantList | undefined,
): boolean {
  return (
    isSameEntries(one?.users, other?.users) &&
    isSameEntries(one?.emails, other?.emails) &&
    isSameEntries(one?.email_domains, other?.email_domains)
  );
}

/** Whether two grants documents admit the same people to the same things,
 * whatever order they list them in. An app with nobody granted is the same
 * as an app the document does not name. */
export function isSameGrantsDocument(
  one: SharingGrantsDocument,
  other: SharingGrantsDocument,
): boolean {
  const appNames = new Set([
    ...Object.keys(one.services ?? {}),
    ...Object.keys(other.services ?? {}),
  ]);
  return (
    isSameGrantList(one.workspace, other.workspace) &&
    [...appNames].every((name) =>
      isSameGrantList(one.services?.[name], other.services?.[name]),
    )
  );
}

const GRANTS_MOVED_STATUS = 409;

function grantsMovedFailure(): SharingFailure {
  return sharingFailure(
    "GRANTS_MOVED",
    "Who this workspace is shared with changed somewhere else, so this change was not saved over it.",
    GRANTS_MOVED_STATUS,
  );
}

/** Whether an account id can be one segment of a connector path. The ids of
 * a grants document are the workspace's own to write, and a platform may
 * carry a connector request by a path that is decoded and normalised on the
 * way: an id that holds a slash, or is a dot segment, would then name
 * another of the connector's paths. */
function isOnePathSegment(userId: string): boolean {
  return (
    userId !== "" && userId !== "." && userId !== ".." && !userId.includes("/")
  );
}

/** Every account id the grants name, each once, in the order first met. */
function grantedUserIds(grants: SharingGrantsDocument): string[] {
  const ids = new Set<string>();
  for (const scope of [grants.workspace, ...Object.values(grants.services)])
    for (const userId of scope.users ?? []) ids.add(userId);
  return [...ids];
}

/** The origin label of each target that has one: every app the workspace
 * names, and its shell as the share or the platform knows it. */
function targetLabels(
  apps: readonly ShareableApp[],
  shellLabel: string,
): Record<string, string> {
  const labels = new Map<string, string>();
  for (const app of apps) if (app.label !== "") labels.set(app.name, app.label);
  if (shellLabel !== "") labels.set(WORKSPACE_SHELL_SERVICE_NAME, shellLabel);
  return Object.fromEntries(labels);
}

type PushTarget = NonNullable<ShareGrantsPush["targets"]>[string];

/** What a push says of the share's targets, from which a grantee's list
 * draws links and names. The connector replaces what it holds with the set it
 * is sent, so a set with a target still missing its label, or one made
 * without the workspace's list of apps, would take a target's link from every
 * grantee: such a push names no targets at all. */
function pushTargets(
  apps: readonly ShareableApp[] | null,
  subject: SharingSubject,
): ShareGrantsPush["targets"] {
  if (
    apps === null ||
    subject.shellLabel === "" ||
    apps.some((app) => app.label === "")
  )
    return undefined;
  const targets: [string, PushTarget][] = [
    [
      WORKSPACE_SHELL_SERVICE_NAME,
      {
        label: subject.shellLabel,
        display_name: subject.workspaceName || WORKSPACE_SHELL_SERVICE_NAME,
      },
    ],
    ...apps.map((app): [string, PushTarget] => [
      app.name,
      { label: app.label, display_name: app.display_name || app.name },
    ]),
  ];
  return Object.fromEntries(targets);
}

function identityOf(record: UserRecord): IdentityRecord {
  return {
    user_id: record.user_id,
    email: record.email,
    display_name: record.display_name,
    profile_picture_url: record.profile_picture_url,
  };
}

function sharingDocument(
  subject: SharingSubject,
  share: ShareStatus | null,
  // Null for grants that were not read, which is not a workspace that grants nobody.
  grants: SharingGrantsDocument | null,
  // Null when nothing says which apps the workspace has: it was not read, or
  // its answer lists none.
  apps: readonly ShareableApp[] | null,
  identities: Record<string, IdentityRecord>,
  // Whether the grants reached the connector; null when nothing was sent.
  isGrantsSynced: boolean | null,
  pushed: ShareGrantsPushed | null,
): MachineSharingResponse {
  const workspaceDomain = share?.workspace_domain ?? null;
  return {
    host_id: subject.hostId,
    enabled: share !== null && isShareActive(share),
    workspace_domain: workspaceDomain,
    // The bare domain does not route: a target's link is under its own label.
    url: workspaceDomain ? `https://${workspaceDomain}/` : null,
    region: share?.region ?? null,
    last_tunnel_login_at: share?.last_tunnel_login_at ?? null,
    cert_not_after: share?.cert_not_after ?? null,
    // The share names the label its shell is entered at, for a platform that
    // does not know it.
    service_labels: targetLabels(
      apps ?? [],
      subject.shellLabel || (share?.entry_label ?? ""),
    ),
    ...(apps === null ? {} : { shareable_apps: [...apps] }),
    grants,
    identities,
    grants_synced: isGrantsSynced,
    invitation_outcomes: pushed?.outcomes ?? null,
    publication_unknown_reason: null,
  };
}

function answered(document: MachineSharingResponse): SharingResult {
  return { ok: true, status: 200, body: document };
}

const HTTP_NOT_FOUND = 404;

/** The connector knows a share by its workspace's machine, and is never
 * asked under any other name. */
export function unknownWorkspaceFailure(
  subject: SharingSubject,
): SharingFailure {
  return sharingFailure(
    "WORKSPACE_UNKNOWN",
    `Unknown workspace ${subject.workspaceId}`,
    HTTP_NOT_FOUND,
  );
}

function isMachineUnknown(subject: SharingSubject): boolean {
  return subject.hostId === "";
}

const NO_OWNER_SENTENCES: Record<SharingOwnerFailure, string> = {
  NOT_SIGNED_IN: "Nobody is signed in to Imbue Cloud.",
  OWNER_SIGNED_OUT:
    "This workspace belongs to an account that is not signed in here.",
  NOT_LINKED: "This workspace is not associated with any signed-in account.",
  ACCOUNTS_UNREADABLE:
    "Could not read the signed-in accounts to find this workspace's owner.",
  UNAVAILABLE: "This app keeps no accounts to share this workspace as.",
};

/** Why a platform that names no reason has no account to share a workspace
 * as: what its absence alone tells. */
const OWNER_FAILURE_BY_ABSENCE: Record<
  SharingOwnerAbsence,
  SharingOwnerFailure
> = {
  OWNER_SIGNED_OUT: "OWNER_SIGNED_OUT",
  UNREADABLE: "ACCOUNTS_UNREADABLE",
};

/** Why nothing can be saved, and nobody invited, for a workspace no
 * signed-in account shares. */
export function noOwnerFailure(subject: SharingSubject): SharingFailure {
  const reason =
    subject.ownerFailure ??
    (subject.ownerAbsence === null
      ? "NOT_LINKED"
      : OWNER_FAILURE_BY_ABSENCE[subject.ownerAbsence]);
  return sharingFailure(reason, NO_OWNER_SENTENCES[reason]);
}

function olderTemplateFailure(): SharingFailure {
  return sharingFailure(
    "WORKSPACE_TOO_OLD",
    "This workspace's template is from before its sharing could be read and changed this way.",
  );
}

/** `connectorFor` answers the connector as an account, or null for an account
 * that has none. `now` is the clock the kept records age by. */
export function createSharingOperations(
  routes: WorkspaceRoutes,
  connectorFor: (accountId: string) => SharingConnector | null,
  now: () => number = Date.now,
): SharingOperations {
  // account id -> its record and when it was read.
  const keptIdentities = new Map<
    string,
    { readonly at: number; readonly record: IdentityRecord }
  >();
  // host id -> the domain of its active share as the connector last said it.
  // A link is built from the connector's word alone: the copy inside the
  // workspace is the workspace's to rewrite.
  const knownDomains = new Map<string, string>();
  // host id -> when every read and save started for its workspace so far has
  // ended. Each reads the workspace's grants and then tells the connector
  // what it read, so two at once could leave the connector holding the
  // earlier grants as the ones that stand.
  const turns = new Map<string, Promise<void>>();

  /** Run `act` once every read and save started before it for the same
   * machine has ended. */
  const inTurn = <T>(
    subject: SharingSubject,
    act: () => Promise<T>,
  ): Promise<T> => {
    if (isMachineUnknown(subject)) return act();
    const before = turns.get(subject.hostId);
    const result = before === undefined ? act() : before.then(act);
    const ended = result.then(
      () => undefined,
      () => undefined,
    );
    turns.set(subject.hostId, ended);
    void ended.then(() => {
      if (turns.get(subject.hostId) === ended) turns.delete(subject.hostId);
    });
    return result;
  };

  const ownerConnector = (subject: SharingSubject): SharingConnector | null =>
    subject.ownerAccountId === null
      ? null
      : connectorFor(subject.ownerAccountId);

  const readState = async (
    subject: SharingSubject,
  ): Promise<SharingStateRead> =>
    stateReadOf(
      await routes.call<SharingStateAnswer>(subject.workspaceId, {
        operation: "sharing.read",
        method: "GET",
        path: WORKSPACE_SHARING_PATH,
      }),
    );

  const rememberShare = (hostId: string, share: ShareStatus | null): void => {
    if (share !== null && isShareActive(share))
      knownDomains.set(hostId, share.workspace_domain);
    else knownDomains.delete(hostId);
  };

  const keepIdentity = (record: IdentityRecord): void => {
    keptIdentities.set(record.user_id, { at: now(), record });
  };

  const keptIdentity = (userId: string): IdentityRecord | null => {
    const kept = keptIdentities.get(userId);
    return kept !== undefined && now() - kept.at < IDENTITY_KEPT_MS
      ? kept.record
      : null;
  };

  const readPublication = async (
    connector: SharingConnector,
    hostId: string,
  ): Promise<Publication> => {
    const result = await connector.shareStatus.get(hostId);
    if (result.ok) {
      rememberShare(hostId, result.body);
      return {
        ...NO_SHARE,
        share: isShareActive(result.body) ? result.body : null,
      };
    }
    // The connector's own 404 is a workspace that was never shared.
    if (result.answeredBy === "upstream" && result.status === 404) {
      rememberShare(hostId, null);
      return NO_SHARE;
    }
    return {
      share: null,
      unknownReason:
        sharingReasonOfConnectorFailure(result) === "OWNER_SIGNED_OUT"
          ? "OWNER_SIGNED_OUT"
          : "UNREADABLE",
      failure: result,
    };
  };

  const pushGrants = async (
    connector: SharingConnector,
    subject: SharingSubject,
    grants: SharingGrantsDocument,
    apps: readonly ShareableApp[] | null,
  ): Promise<GrantsSync> => {
    const targets = pushTargets(apps, subject);
    const result = await connector.shareGrants.push(subject.hostId, {
      workspace: grants.workspace,
      services: grants.services,
      ...(targets === undefined ? {} : { targets }),
      ...(subject.workspaceName === null
        ? {}
        : { workspace_name: subject.workspaceName }),
    });
    if (result.ok) {
      rememberShare(subject.hostId, result.body.share);
      for (const record of result.body.identities)
        keepIdentity(identityOf(record));
      return { kind: "PUSHED", pushed: result.body };
    }
    const { code, fields } = connectorFailureOf(result);
    if (code === NOT_PUBLISHED_CODE) {
      rememberShare(subject.hostId, null);
      return { kind: "UNPUBLISHED" };
    }
    if (code === GRANTS_REFUSED_CODE && Array.isArray(fields.refusals))
      return { kind: "REFUSED", refusals: fields.refusals as GrantRefusal[] };
    return { kind: "FAILED", outcome: result };
  };

  /** The record of each account, from what is kept or one lookup each. An
   * account whose lookup was not answered with a record keeps the one last
   * read of it, however old: a save writes the workspace every identity it
   * knows, and the workspace keeps none it is not written. One never read is
   * left out, and the panel then shows the id itself. An id that is no path
   * segment is never asked for. */
  const resolveIdentities = async (
    connector: SharingConnector,
    userIds: readonly string[],
  ): Promise<Record<string, IdentityRecord>> => {
    const identities = new Map<string, IdentityRecord>();
    await Promise.all(
      userIds.map(async (userId) => {
        const kept = keptIdentity(userId);
        if (kept !== null) {
          identities.set(userId, kept);
          return;
        }
        if (!isOnePathSegment(userId)) return;
        const result = await connector.users.get(userId);
        if (!result.ok) {
          const lastRead = keptIdentities.get(userId)?.record;
          if (lastRead !== undefined) identities.set(userId, lastRead);
          return;
        }
        const record = identityOf(result.body);
        keepIdentity(record);
        identities.set(userId, record);
      }),
    );
    // In the order the grants name them, whichever lookup answered first.
    return Object.fromEntries(
      userIds.flatMap((userId) => {
        const record = identities.get(userId);
        return record === undefined ? [] : [[userId, record]];
      }),
    );
  };

  const identitiesAfter = async (
    sync: GrantsSync,
    connector: SharingConnector,
    grants: SharingGrantsDocument,
  ): Promise<Record<string, IdentityRecord>> =>
    sync.kind === "PUSHED"
      ? Object.fromEntries(
          sync.pushed.identities.map((record) => [
            record.user_id,
            identityOf(record),
          ]),
        )
      : resolveIdentities(connector, grantedUserIds(grants));

  const readUnreached: SharingOperations["readUnreached"] = async (subject) => {
    if (isMachineUnknown(subject)) return unknownWorkspaceFailure(subject);
    const connector = ownerConnector(subject);
    const publication =
      connector === null
        ? { ...NO_SHARE, unknownReason: subject.ownerAbsence }
        : await readPublication(connector, subject.hostId);
    return answered({
      ...sharingDocument(
        subject,
        publication.share,
        null,
        null,
        {},
        null,
        null,
      ),
      publication_unknown_reason: publication.unknownReason,
    });
  };

  const read: SharingOperations["read"] = async (subject) => {
    if (isMachineUnknown(subject)) return unknownWorkspaceFailure(subject);
    const state = await readState(subject);
    if (state.kind === "NEWER_WORKSPACE")
      return newerWorkspaceSharingFailure(routes.gettingCurrent);
    if (state.kind === "OLDER_TEMPLATE") return olderTemplateFailure();
    if (state.kind === "LOGIN_LAPSED") return loginLapsedFailure();
    if (state.kind !== "READ") return readUnreached(subject);
    const connector = ownerConnector(subject);
    if (connector === null)
      return answered({
        ...sharingDocument(
          subject,
          null,
          state.grants,
          state.apps,
          {},
          null,
          null,
        ),
        publication_unknown_reason: subject.ownerAbsence,
      });
    // A workspace that holds share materials believes it has an address, so
    // the push says what the share is. Without them the status read does: a
    // share can stand at the connector with its materials gone, and such a
    // share is still told the grants.
    let publication: Publication;
    let sync: GrantsSync;
    if (state.isShared) {
      sync = await pushGrants(connector, subject, state.grants, state.apps);
      publication =
        sync.kind === "PUSHED"
          ? { ...NO_SHARE, share: sync.pushed.share }
          : sync.kind === "UNPUBLISHED"
            ? NO_SHARE
            : await readPublication(connector, subject.hostId);
    } else {
      publication = await readPublication(connector, subject.hostId);
      sync =
        publication.share === null
          ? { kind: "NOT_PUSHED" }
          : await pushGrants(connector, subject, state.grants, state.apps);
    }
    if (sync.kind === "REFUSED")
      return sharingFailure(
        "GRANTS_REFUSED",
        sync.refusals.map((refusal) => refusal.message).join(" "),
      );
    const share = publication.share;
    const document = sharingDocument(
      subject,
      share,
      state.grants,
      state.apps,
      await identitiesAfter(sync, connector, state.grants),
      sync.kind === "PUSHED" ? true : sync.kind === "FAILED" ? false : null,
      sync.kind === "PUSHED" ? sync.pushed : null,
    );
    return answered({
      ...document,
      publication_unknown_reason: publication.unknownReason,
      // The share stands on an address its tier no longer serves. Moving it
      // writes the workspace's share materials, which only some platforms can.
      ...(share?.needs_reshare === true ? { needs_reshare: true } : {}),
    });
  };

  const readLocalUnreached: SharingOperations["readLocalUnreached"] = (
    subject,
  ) =>
    isMachineUnknown(subject)
      ? unknownWorkspaceFailure(subject)
      : answered({
          ...sharingDocument(subject, null, null, null, {}, null, null),
          is_connector_pending: true,
        });

  const readLocal: SharingOperations["readLocal"] = async (subject) => {
    if (isMachineUnknown(subject)) return unknownWorkspaceFailure(subject);
    const state = await readState(subject);
    if (state.kind === "NEWER_WORKSPACE")
      return newerWorkspaceSharingFailure(routes.gettingCurrent);
    if (state.kind === "OLDER_TEMPLATE") return olderTemplateFailure();
    if (state.kind === "LOGIN_LAPSED") return loginLapsedFailure();
    if (state.kind !== "READ") return readLocalUnreached(subject);
    const identities: Record<string, IdentityRecord> = {};
    for (const userId of grantedUserIds(state.grants)) {
      const kept = keptIdentity(userId);
      if (kept !== null) identities[userId] = kept;
    }
    const knownDomain = state.isShared
      ? (knownDomains.get(subject.hostId) ?? null)
      : null;
    return answered({
      ...sharingDocument(
        subject,
        null,
        state.grants,
        state.apps,
        identities,
        null,
        null,
      ),
      // The workspace believes it has an address; the connector is still what
      // says so.
      enabled: state.isShared,
      ...(knownDomain === null
        ? {}
        : { workspace_domain: knownDomain, url: `https://${knownDomain}/` }),
      is_connector_pending: true,
    });
  };

  const saveGrants: SharingOperations["saveGrants"] = async (
    subject,
    grants,
    builtOn,
  ) => {
    if (isMachineUnknown(subject)) return unknownWorkspaceFailure(subject);
    const connector = ownerConnector(subject);
    if (connector === null) return noOwnerFailure(subject);
    // The stored grants say which of the entries being saved are new: only
    // those face the rules. A workspace that cannot be asked is written
    // nothing.
    const state = await readState(subject);
    if (state.kind === "NEWER_WORKSPACE")
      return newerWorkspaceSharingFailure(routes.gettingCurrent);
    if (state.kind === "OLDER_TEMPLATE") return olderTemplateFailure();
    if (state.kind === "LOGIN_LAPSED") return loginLapsedFailure();
    if (state.kind === "UNREACHED")
      return sharingFailure(
        "WORKSPACE_UNREACHABLE",
        `Could not read this workspace's sharing state: ${state.detail || "no answer came"}`,
      );
    if (state.kind === "UNREADABLE_GRANTS")
      return sharingFailure(
        "GRANTS_UNREADABLE",
        "This workspace's grants document exists but could not be read.",
      );
    // A document made from grants the workspace no longer holds would take
    // back whatever changed them, so it is not sent.
    if (builtOn !== null && !isSameGrantsDocument(builtOn, state.grants))
      return grantsMovedFailure();
    const refusals = validateGrantsDocument(grants, state.grants, {
      granterEmail: subject.granterEmail,
      publicEmailDomains: new Set(subject.publicEmailDomains),
    });
    if (refusals.length > 0) return grantsRefusedFailure(refusals, null);
    const normalized = normalizedGrantsDocument(grants);
    const identities = await resolveIdentities(
      connector,
      grantedUserIds(normalized),
    );
    const write = await routes.call<GrantsStoredAnswer>(subject.workspaceId, {
      operation: "sharing.grants.write",
      method: "PUT",
      path: WORKSPACE_SHARING_GRANTS_PATH,
      body: {
        grants: normalized,
        identities: Object.fromEntries(
          Object.entries(identities).map(([userId, record]) => [
            userId,
            { email: record.email, display_name: record.display_name },
          ]),
        ),
        // The read above is of the grants this document was made from, so
        // naming its revision has the workspace refuse the write when they
        // change between that read and this write. A template from before
        // the revision refuses a request that names one.
        ...(builtOn !== null && state.revision !== null
          ? { expected_revision: state.revision }
          : {}),
      },
    });
    if (write.reach === "NEWER_WORKSPACE")
      return newerWorkspaceSharingFailure(routes.gettingCurrent);
    if (write.isLoginLapsed) return loginLapsedFailure();
    if (write.reach !== "SERVED" || write.answer === null) {
      const refused = write.refusal;
      if (
        refused !== null &&
        refused.code === INVALID_GRANTS_CODE &&
        Array.isArray(refused.body.refusals)
      )
        return grantsRefusedFailure(
          refused.body.refusals as GrantRefusal[],
          null,
        );
      if (refused !== null && refused.code === GRANTS_MOVED_CODE)
        return grantsMovedFailure();
      return sharingFailure(
        "WRITE_FAILED",
        `Could not write this workspace's grants: ${refused?.detail || write.failureDetail || "the workspace has no route for it"}`,
      );
    }
    const stored = grantsDocumentOf(write.answer.grants);
    // A workspace with no address on the web is not the connector's to hear
    // of: giving it one sends whatever its grants are by then.
    if (!state.isShared)
      return answered(
        sharingDocument(
          subject,
          null,
          stored,
          state.apps,
          identities,
          null,
          null,
        ),
      );
    const sync = await pushGrants(connector, subject, stored, state.apps);
    // The workspace holds the document by now, so the refusal says so: the
    // save that takes the refused entries back out is built on it.
    if (sync.kind === "REFUSED")
      return grantsRefusedFailure(sync.refusals, stored);
    let share: ShareStatus | null = null;
    if (sync.kind === "PUSHED") share = sync.pushed.share;
    else if (sync.kind === "FAILED") {
      const publication = await readPublication(connector, subject.hostId);
      if (publication.failure !== null)
        return sharingFailureOfConnector(
          "Could not read the workspace's sharing status",
          publication.failure,
        );
      share = publication.share;
    }
    return answered(
      sharingDocument(
        subject,
        share,
        stored,
        state.apps,
        sync.kind === "PUSHED"
          ? await identitiesAfter(sync, connector, stored)
          : identities,
        sync.kind === "PUSHED" ? true : sync.kind === "FAILED" ? false : null,
        sync.kind === "PUSHED" ? sync.pushed : null,
      ),
    );
  };

  return {
    read: (subject) => inTurn(subject, () => read(subject)),
    readUnreached,
    readLocal,
    readLocalUnreached,
    saveGrants: (subject, grants, builtOn) =>
      inTurn(subject, () => saveGrants(subject, grants, builtOn)),
  };
}
