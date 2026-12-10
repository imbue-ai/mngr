// The owner's operations as the front end sends and reads them: what a
// machine holds, what its latchkey supports, each operation's body and each
// answer. Written by hand, as `DoorwayStatus` is. The doorway's own are
// `libs/doorway/src/operations/types.ts`, and the cases under
// `libs/doorway/tests/vectors/operations` hold the two, and the backend's,
// together (`shapes.test.ts` reads every answer of them).
//
// The design is specs/web-desktop-consolidation/phase_8_owner_operations.md.

import type { JsonObject } from "../result";

/** The operations a doorway may name in its status that this build sends:
 * the path after `/doorway/v1/` with `/` written as `.`. */
export const OPERATION_NAMES = [
  "snapshot",
  "catalog",
  "credentials.add",
  "credentials.clear",
  "credentials.check",
  "services.register",
  "services.remove",
  "policy.grant",
  "policy.toggle",
  "policy.revoke",
  "policy.route",
  "requests",
  "requests.resolve",
  "requests.grant-limited",
  "browser-state.export",
  "browser-state.import",
  "update",
] as const;

export type OperationName = (typeof OPERATION_NAMES)[number];

/** The path of an operation after the prefix that carries it: its name with
 * `.` written as `/`. */
export function operationPath(operation: OperationName): string {
  return operation.replace(".", "/");
}

/** The codes an operation is refused with: the doorway's, and then the ones
 * only the backend refuses with. */
export const OPERATION_ERROR_CODES = [
  "BAD_REQUEST",
  "NOT_FOUND",
  "UNKNOWN_SERVICE",
  "UNKNOWN_REQUEST",
  "REQUEST_RESOLVED",
  "ACCOUNT_NOT_STORED",
  "SERVICE_EXISTS",
  "SERVICE_IN_USE",
  "POLICY_FORMAT_OLD",
  "POLICY_FORMAT_NEWER",
  "NOT_THIS_MACHINE",
  "PASSWORD_ALREADY_SET",
  "CREDENTIALS_REFUSED",
  "CREDENTIALS_UNUSABLE",
  "LOGIN_MISMATCH",
  "INVALID_DOMAIN",
  "INVALID_ROUTE",
  "BUNDLE_UNREADABLE",
  "BROWSER_STATE_UNREADABLE",
  "INTERNAL_ERROR",
  "STORE_UNAVAILABLE",
  "SIGN_IN_CANCELLED",
  "SIGN_IN_FAILED",
  "SIGN_IN_ACCOUNT_UNKNOWN",
  "OPERATION_OWNED_BY_MACHINE",
  "PERMISSION_SERVICE_NOT_RUNNING",
] as const;

/** Why an operation was refused. A page acts on the code and words its own
 * sentence from it (`src/machine/wording.ts`); a code this build does not
 * know is a failure it cannot explain. */
export type OperationErrorCode = (typeof OPERATION_ERROR_CODES)[number];

/** The body of every refusal of an operation. */
export interface OperationError {
  readonly code: string;
  /** A plain sentence for a log and for "See details". */
  readonly error: string;
  /** What latchkey itself said, when it said anything. */
  readonly detail: string | null;
}

/** One stored account. The unnamed default account is the empty string. */
export interface SnapshotAccount {
  readonly service: string;
  readonly account: string;
  readonly credential_type: string;
}

/** One grant for a third-party service: what one account may do within one scope. */
export interface SnapshotGrant {
  readonly scope: string;
  readonly account: string;
  /** Every permission the rule holds, implicit ones included. */
  readonly permissions: readonly string[];
}

/** One grant for a third-party service that holds for a number of requests,
 * which a machine keeps beside its policy and is no part of `grants`. */
export interface SnapshotLimitedGrant {
  readonly scope: string;
  readonly account: string;
  /** The permissions that were chosen, without the scope's implicit ones. */
  readonly permissions: readonly string[];
  /** How many more requests the grant lets through. */
  readonly remaining_uses: number;
}

/** One grant for a computer's own feature or for the Studio API, by the name
 * the policy knows it by. `src/machine/ownPermissions.ts` reads what it means. */
export interface SnapshotOwnPermission {
  readonly name: string;
  readonly is_granted: boolean;
  /** Whether the policy still defines it, which is what lets one that was turned off be turned on again. */
  readonly is_defined: boolean;
}

/** Where one service's requests leave from. A service whose route is the
 * machine alone is not listed. */
export interface SnapshotRoute {
  readonly service: string;
  /** Device ids in order, with `self` last when the machine itself is on the route. */
  readonly route: readonly string[];
}

export type PolicyFormatState = "CURRENT" | "OLD" | "NEWER";

/** What a machine holds. It holds no credential. */
export interface MachineSnapshot {
  readonly catalog_version: string;
  /** Whether the credential store is one for several workspaces, as on the user's own computer. */
  readonly is_store_shared: boolean;
  /** A word this build does not know is kept as it came. */
  readonly policy_format: PolicyFormatState | string;
  readonly accounts: readonly SnapshotAccount[];
  readonly grants: readonly SnapshotGrant[];
  /** Absent from a doorway that keeps no such grant yet, which holds none. */
  readonly limited_grants?: readonly SnapshotLimitedGrant[];
  /** Empty on a machine whose computers each keep their own grants
   * (`computer.deviceGrants`). */
  readonly own_permissions: readonly SnapshotOwnPermission[];
  readonly routes: readonly SnapshotRoute[];
  /** What the machine's policy held for the user's computers before those
   * grants became each computer's own, which the backend takes this
   * computer's part of. No page reads it. */
  readonly grants_before_split?: JsonObject | null;
}

/** What every operation that changes state answers. */
export interface SnapshotAnswer {
  readonly snapshot: MachineSnapshot;
}

/** What a write that goes by the desktop's own path answers: the snapshot
 * where the backend has it, and null for a machine it has to be read from
 * again. */
export interface MaybeSnapshotAnswer {
  readonly snapshot: MachineSnapshot | null;
}

export type CatalogServiceKind = "BUILT_IN" | "PLUGIN" | "REGISTERED";

export interface CatalogPermission {
  readonly name: string;
  readonly description: string | null;
  /** A handshake every grant under the scope carries, which is never offered as a choice. */
  readonly is_implicit: boolean;
}

export interface CatalogScope {
  readonly scope: string;
  readonly display_name: string;
  readonly description: string | null;
  /** Without the permission that covers the whole scope, `any`, which a page offers itself. */
  readonly permissions: readonly CatalogPermission[];
}

export interface CatalogSignIn {
  readonly is_browser_supported: boolean;
  readonly is_system_browser_supported: boolean;
  /** The values to type, in order. */
  readonly credential_fields: readonly string[];
}

/** How a service the machine registered itself was described. */
export interface CatalogRegistration {
  /** The scheme and the domain, as in `https://api.example.com`. */
  readonly origin: string;
  /** The page a browser sign-in opens, the flow it runs and the flow's own
   * parameters, keyed as latchkey keys them and empty when it has none, or
   * null for a service with no sign-in. */
  readonly login: { readonly url: string; readonly flow: string; readonly flow_params: JsonObject } | null;
  /** The header a typed value is sent under, or null for the default. */
  readonly credential_header: string | null;
}

export interface CatalogService {
  readonly name: string;
  readonly display_name: string;
  /** A word this build does not know is kept as it came. */
  readonly kind: CatalogServiceKind | string;
  readonly scopes: readonly CatalogScope[];
  readonly sign_in: CatalogSignIn;
  readonly registration: CatalogRegistration | null;
}

/** What a machine's latchkey and plugins support. */
export interface MachineCatalog {
  readonly version: string;
  readonly services: readonly CatalogService[];
}

/** One account's credentials, encrypted under a key made for this one delivery. */
export interface CredentialBundle {
  /** The bytes of a `credentials.json.enc` that holds the one account, base64. */
  readonly store: string;
  /** The bytes of the `data-format-version` file that goes with it, base64. */
  readonly data_format_version: string;
  /** The latchkey encryption key the store is under. */
  readonly key: string;
}

/** One account's typed credentials: a value for each of the catalog's
 * `credential_fields` of the service. */
export interface CredentialsAddValuesBody {
  readonly service: string;
  readonly account: string;
  readonly values: Readonly<Record<string, string>>;
}

/** One account a browser sign-in stored somewhere else, as that store holds it. */
export interface CredentialsAddBundleBody {
  readonly service: string;
  readonly account: string;
  readonly bundle: CredentialBundle;
}

export type CredentialsAddBody = CredentialsAddValuesBody | CredentialsAddBundleBody;

export interface CredentialsClearBody {
  readonly service: string;
  readonly account: string;
}

export interface CredentialsCheckBody {
  readonly service: string;
}

export type CredentialCheckStatus = "VALID" | "INVALID" | "UNKNOWN";

export interface CredentialsCheckAnswer {
  readonly accounts: readonly {
    readonly account: string;
    /** A word this build does not know reads as `UNKNOWN`. */
    readonly status: CredentialCheckStatus | string;
  }[];
}

/** A browser sign-in on the user's computer. `account` is null for a sign-in
 * whose account the browser names, and the account to sign in again
 * otherwise. `is_new_account` says the service already has an account and
 * another is being added. `method` names a way to sign in that the service
 * has beside its own, and is null for its own. */
export interface CredentialsSignInBody {
  readonly service: string;
  readonly account: string | null;
  readonly is_new_account: boolean;
  readonly method: SignInMethod | null;
}

/** A way to sign in to a service through a browser, beside the service's own
 * sign-in. `APP` authorizes the app Imbue Studio provides for the service,
 * which GitHub has (`src/machine/githubApp.ts`). */
export type SignInMethod = "APP";

/** The machine as the sign-in left it, and the account it stored. */
export interface CredentialsSignInAnswer extends MaybeSnapshotAnswer {
  readonly account: string;
}

/** A browser sign-in, as a `custom-service` permission request names one. */
export interface ServiceLogin {
  readonly url: string;
  readonly flow: string;
  readonly flow_params: JsonObject;
}

/** At most one of `login` and `header` is given. */
export interface ServicesRegisterBody {
  readonly domain: string;
  readonly scheme: string;
  readonly login?: ServiceLogin;
  /** A header line with `{token}` where the typed value goes. */
  readonly header?: string;
}

/** The snapshot, and the name the service was registered under. */
export interface ServicesRegisterAnswer extends SnapshotAnswer {
  readonly service: string;
}

export interface ServicesRemoveBody {
  readonly service: string;
}

/** The endpoints one authorization server publishes, as a `LOGIN_MISMATCH`
 * refusal names them. */
export interface PublishedAuthorizationServer {
  /** The authorization server, as the MCP server names it. */
  readonly issuer: string;
  readonly authorization_endpoint: string;
  readonly token_endpoint: string;
  readonly registration_endpoint: string | null;
}

export interface PolicyGrantBody {
  readonly scope: string;
  readonly account: string;
  /** The permissions the account holds for the scope from now on. Never empty. */
  readonly permissions: readonly string[];
  /** A computer to put first on the route of the scope's service, in the
   * same change as the grant. One already on the route stays where it is. */
  readonly proxy_device_id?: string;
}

export interface PolicyToggleBody {
  readonly scope: string;
  readonly account: string;
  readonly permission: string;
  readonly is_enabled: boolean;
}

export interface PolicyRevokeBody {
  readonly service: string;
  readonly account: string;
}

export interface PolicyRouteBody {
  readonly service: string;
  readonly route: readonly string[];
}

export type SharedPathAccess = "READ" | "WRITE";

export interface SharePathBody {
  readonly path: string;
  readonly access: SharedPathAccess;
}

export interface StopSharingPathBody {
  readonly path: string;
}

export interface SetOwnPermissionBody {
  readonly permission: string;
  readonly is_enabled: boolean;
}

/** Whether this computer agrees to send one service's requests out. */
export interface RouteAgreementBody {
  readonly service: string;
  readonly is_agreed: boolean;
}

/** The grants this computer keeps for one workspace, in the snapshot's shape;
 * null for a machine whose own policy still holds them. */
export interface DeviceGrantsAnswer {
  readonly own_permissions: readonly SnapshotOwnPermission[] | null;
}

/** What a write of this computer's grants answers. A machine whose policy
 * holds them answers its snapshot where the backend has it, and a computer
 * that keeps them itself answers its own list. */
export interface DeviceGrantsWriteAnswer extends MaybeSnapshotAnswer, DeviceGrantsAnswer {}

/** Why this computer cannot answer a request, when it cannot. */
export interface RequestRefusalNotice {
  readonly message: string;
  readonly detail: string;
  readonly remedy: string | null;
}

export const THIRD_PARTY_REQUEST_KINDS = ["predefined", "custom-service"] as const;

/** A pending permission request, whatever its kind. */
export interface PermissionRequest {
  readonly request_id: string;
  /** The workspace the request belongs to, by the id every machine method takes. */
  readonly workspace_id: string;
  readonly workspace_name: string;
  readonly workspace_accent: string;
  /** The agent that filed it, which need not be the workspace's own. */
  readonly agent_id: string;
  /** The kind the agent named: `predefined`, `custom-service`, `file-sharing`,
   * `remote-execution`, `workspace` or `accounts`. */
  readonly kind: string;
  /** What the agent sent, as the kind shapes it. */
  readonly payload: JsonObject;
  readonly rationale: string;
  readonly created_at: string | null;
  readonly refusal_notice: RequestRefusalNotice | null;
  /** Whether the workspace's machine keeps the request, and so records its
   * verdict itself. The backend says it, because it holds what the machine
   * last listed: a machine that cannot be reached just now cannot be asked. */
  readonly is_kept_on_machine: boolean;
  /** The computers a request for a computer's own feature was addressed to,
   * on a machine that keeps its requests: `*` for every one, or their device
   * ids. Null or absent for a request any client may answer. */
  readonly devices?: "*" | readonly string[] | null;
}

export interface RequestsListAnswer {
  readonly requests: readonly PermissionRequest[];
}

/** One request, and for the kinds that concern a computer the content of its
 * dialog as the backend computes it. `detail` is null for the third-party
 * kinds, whose dialog the front end builds. */
export interface RequestGetAnswer {
  readonly request: PermissionRequest;
  readonly detail: JsonObject | null;
}

export type RequestVerdictWord = "GRANTED" | "DENIED";

export interface RequestResolveBody {
  readonly verdict: RequestVerdictWord;
  /** The sentence the agent is sent, ending with the tag its chat reads. */
  readonly notice: string;
}

/** One pending request as a machine keeps it. */
export interface MachineRequest {
  readonly request_id: string;
  readonly agent_id: string;
  readonly kind: string;
  readonly payload: JsonObject;
  readonly rationale: string;
  readonly created_at: string;
  readonly devices: "*" | readonly string[] | null;
}

export interface RecordedVerdict {
  readonly request_id: string;
  readonly agent_id: string;
  readonly kind: string;
  /** A word this build does not know is kept as it came. */
  readonly verdict: RequestVerdictWord | string;
  readonly resolved_at: string;
}

/** The requests one machine keeps: the pending ones, oldest first, and the
 * verdicts of the last day. */
export interface MachineRequestsAnswer {
  readonly pending: readonly MachineRequest[];
  readonly resolved: readonly RecordedVerdict[];
}

/** A verdict for a request a machine keeps. `grant` is what granting a
 * request for a third-party service writes, in the same change as the
 * verdict: it is given for those kinds when the verdict is `GRANTED`, and
 * never otherwise. */
export interface MachineRequestResolveBody {
  readonly request_id: string;
  readonly verdict: RequestVerdictWord;
  readonly grant?: PolicyGrantBody;
}

/** The machine as the verdict left it. The answer names the verdict the
 * request has beside it, which is the one that was sent. */
export type MachineRequestResolveAnswer = SnapshotAnswer;

/** What a machine that keeps its requests takes to grant one for a number of
 * requests: the verdict is `GRANTED`, and the grant lets `use_limit` requests
 * through and is never written into the machine's policy. */
export interface MachineRequestGrantLimitedBody {
  readonly request_id: string;
  readonly grant: PolicyGrantBody;
  readonly use_limit: number;
}

/** Whether a machine's owner wants a browser kept on it between sign-ins.
 * `UNSET` is a machine whose owner was never asked. */
export type BrowserStateChoice = "UNSET" | "KEEP" | "DISCARD";

/** The largest encrypted browser state a machine takes back, in bytes. A
 * larger one is not sent. */
export const BROWSER_STATE_TAKE_BACK_LIMIT_BYTES = 4_194_304;

export interface BrowserStateExportBody {
  /** The latchkey encryption key the state is handed out under: 32 bytes, base64. */
  readonly key: string;
}

export interface BrowserStateExportAnswer {
  /** A word this build does not know is kept as it came. */
  readonly choice: BrowserStateChoice | string;
  /** The bytes of a `browser_state.json.enc` under the body's key, base64.
   * Null unless the choice is `KEEP` and the machine holds a state that fits. */
  readonly browser_state: string | null;
  /** Whether part of the machine's state was left out so that the rest fits, or all of it. */
  readonly is_trimmed: boolean;
}

export interface BrowserStateImportBody {
  /** The latchkey encryption key the state arrives under: 32 bytes, base64. */
  readonly key: string;
  /** The bytes of a `browser_state.json.enc` under that key, base64, which
   * the machine keeps in place of the state it had. Null for a machine that
   * is to keep none. */
  readonly browser_state: string | null;
}

/** The machine as it stands, and the choice it recorded: `KEEP` with a state,
 * and `DISCARD` with none. */
export interface BrowserStateImportAnswer extends SnapshotAnswer {
  readonly choice: BrowserStateChoice | string;
}

/** The last update a machine ran of its own software, or the one it is
 * running. A word this build does not know, in `outcome` or in `reason`, is
 * kept as it came, and is never taken for one it knows. */
export interface MachineUpdateRun {
  readonly target_version: string;
  /** The version that was installed when the run started. */
  readonly from_version: string;
  readonly channel: string;
  /** As an ISO 8601 time in UTC. */
  readonly started_at: string;
  /** Null while the run is under way. */
  readonly finished_at: string | null;
  /** `UPDATED`, `ROLLED_BACK` or `FAILED`, and null while the run is under way. */
  readonly outcome: string | null;
  /** `REPOSITORY_NOT_REACHED`, `REPOSITORY_REFUSED`, `VERSION_NOT_FOUND`,
   * `NOT_NEWER`, `INSTALL_FAILED`, `NOT_SERVING_AFTER_INSTALL` or
   * `NO_WAY_BACK`, or null for a run that has none. */
  readonly reason: string | null;
  /** Whether the run kept what was installed before it, which is what it goes back to. */
  readonly is_way_back_kept: boolean;
  /** The end of what the run printed. */
  readonly log_tail: string;
}

/** What a machine holds of the update of its own software, which its
 * workspace's update asks it for. The machine reads it from its own files,
 * and reaches no network to answer it. */
export interface MachineUpdate {
  readonly installed_version: string;
  /** `IDLE`, `DOWNLOADING`, `INSTALLING`, `VERIFYING`, `ROLLING_BACK` or
   * `STALLED`. */
  readonly activity: string;
  /** Null on a machine that never ran an update. */
  readonly last_run: MachineUpdateRun | null;
}
