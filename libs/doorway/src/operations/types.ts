/**
 * The owner's operations as they travel: what a client sends and what the
 * doorway answers. The design is specs/web-desktop-consolidation/phase_8_owner_operations.md.
 *
 * The desktop's backend answers the same shapes for a machine that runs no
 * doorway, and the front end reads them with types of its own, so a change
 * here is a change to all three. The cases under tests/vectors/operations
 * hold the three together.
 */

/** The header that names which host's policy a request to the doorway of the user's computer is about. */
export const DOORWAY_HOST_HEADER = 'X-Doorway-Host';

/**
 * The largest body an operation takes, unless the operation names a limit of
 * its own. A request to a remote machine is one remote command, which
 * carries less.
 */
export const OPERATION_BODY_LIMIT_BYTES = 64 * 1024;

/** The largest encrypted browser state `browser-state.export` hands out: 2 MiB. A larger one is trimmed first. */
export const BROWSER_STATE_HAND_OUT_LIMIT_BYTES = 2_097_152;

/**
 * The largest encrypted browser state `browser-state.import` takes back: 4 MiB.
 * More than is handed out, so that a sign-in has room to add to the state.
 */
export const BROWSER_STATE_TAKE_BACK_LIMIT_BYTES = 4_194_304;

/** The largest body `browser-state.import` takes: 6 MiB, which holds a state of the size above as base64. */
export const BROWSER_STATE_IMPORT_BODY_LIMIT_BYTES = 6_291_456;

/** How long the online check of a service's accounts may take. */
export const CREDENTIAL_CHECK_TIMEOUT_MILLISECONDS = 15_000;

/**
 * The name of each operation, as the status lists it: its path after
 * `/doorway/v1/` with `/` written as `.`.
 */
export const OPERATION_NAMES = [
  'snapshot',
  'catalog',
  'credentials.add',
  'credentials.clear',
  'credentials.check',
  'services.register',
  'services.remove',
  'policy.grant',
  'policy.toggle',
  'policy.revoke',
  'policy.route',
  'requests',
  'requests.resolve',
  'requests.grant-limited',
  'browser-state.export',
  'browser-state.import',
  'devices.announce',
  'devices',
  'update',
  'machine.web-access',
  'machine.gateway-password',
] as const;

export type OperationName = (typeof OPERATION_NAMES)[number];

/** Why an operation was refused. A client acts on the code and words its own sentence from it. */
export type OperationErrorCode =
  | 'BAD_REQUEST'
  | 'NOT_FOUND'
  | 'UNKNOWN_SERVICE'
  | 'UNKNOWN_REQUEST'
  | 'REQUEST_RESOLVED'
  | 'ACCOUNT_NOT_STORED'
  | 'SERVICE_EXISTS'
  | 'SERVICE_IN_USE'
  | 'POLICY_FORMAT_OLD'
  | 'POLICY_FORMAT_NEWER'
  | 'NOT_THIS_MACHINE'
  | 'PASSWORD_ALREADY_SET'
  | 'CREDENTIALS_REFUSED'
  | 'CREDENTIALS_UNUSABLE'
  | 'LOGIN_MISMATCH'
  | 'INVALID_DOMAIN'
  | 'INVALID_ROUTE'
  | 'BUNDLE_UNREADABLE'
  | 'BROWSER_STATE_UNREADABLE'
  | 'INTERNAL_ERROR'
  | 'STORE_UNAVAILABLE';

export const OPERATION_ERROR_STATUS: Readonly<Record<OperationErrorCode, number>> = {
  BAD_REQUEST: 400,
  NOT_FOUND: 404,
  UNKNOWN_SERVICE: 404,
  UNKNOWN_REQUEST: 404,
  REQUEST_RESOLVED: 409,
  ACCOUNT_NOT_STORED: 409,
  SERVICE_EXISTS: 409,
  SERVICE_IN_USE: 409,
  POLICY_FORMAT_OLD: 409,
  POLICY_FORMAT_NEWER: 409,
  NOT_THIS_MACHINE: 409,
  PASSWORD_ALREADY_SET: 409,
  CREDENTIALS_REFUSED: 422,
  CREDENTIALS_UNUSABLE: 422,
  LOGIN_MISMATCH: 422,
  INVALID_DOMAIN: 422,
  INVALID_ROUTE: 422,
  BUNDLE_UNREADABLE: 422,
  BROWSER_STATE_UNREADABLE: 422,
  INTERNAL_ERROR: 500,
  STORE_UNAVAILABLE: 503,
};

/** The body of every answer of 400 or above. */
export interface OperationError {
  readonly code: OperationErrorCode;
  /** A plain sentence for a log and for "See details". */
  readonly error: string;
  /** What latchkey itself said, when it said anything. */
  readonly detail: string | null;
}

/** One stored account. The unnamed default account is the empty string. */
export interface SnapshotAccount {
  readonly service: string;
  readonly account: string;
  /** The kind of credential latchkey holds for it, as `auth list --offline` names it. */
  readonly credential_type: string;
}

/** One grant for a third-party service: what one account may do within one scope. */
export interface SnapshotGrant {
  /** The scope the grant is for: the name the catalog knows it by, never the rule's own key. */
  readonly scope: string;
  readonly account: string;
  /** Every permission the rule holds, implicit ones included, in the order the policy lists them. */
  readonly permissions: readonly string[];
}

/**
 * One grant for a third-party service that holds for a number of requests,
 * which is kept beside the policy and is no part of `grants`.
 */
export interface SnapshotLimitedGrant {
  readonly scope: string;
  readonly account: string;
  /** The permissions that were chosen, without the scope's implicit ones. */
  readonly permissions: readonly string[];
  /** How many more requests the grant lets through. */
  readonly remaining_uses: number;
}

/**
 * One permission of the rule for the gateway's own routes that is not part of
 * the baseline: a grant for a computer's own feature or for the Studio API.
 */
export interface SnapshotOwnPermission {
  readonly name: string;
  readonly is_granted: boolean;
  /** Whether the policy still defines it, which is what lets one that was turned off be turned on again. */
  readonly is_defined: boolean;
}

/** Where one service's requests leave from. Only a service whose route is not the machine alone is listed. */
export interface SnapshotRoute {
  readonly service: string;
  /** Device ids in order, with `self` last when the machine itself is on the route. */
  readonly route: readonly string[];
}

export type PolicyFormatState = 'CURRENT' | 'OLD' | 'NEWER';

/** What a machine holds, as a client needs it. It holds no credential. */
export interface MachineSnapshot {
  readonly catalog_version: string;
  /** Whether the credential store is one for several policies, as on the user's own computer. */
  readonly is_store_shared: boolean;
  readonly policy_format: PolicyFormatState;
  /** Sorted by service, then account. */
  readonly accounts: readonly SnapshotAccount[];
  /** In the order the policy lists the rules. */
  readonly grants: readonly SnapshotGrant[];
  /** In the order they were granted. */
  readonly limited_grants: readonly SnapshotLimitedGrant[];
  /** The granted ones in the order the rule lists them, then the ones only defined, sorted by name. */
  readonly own_permissions: readonly SnapshotOwnPermission[];
  /** Sorted by service. */
  readonly routes: readonly SnapshotRoute[];
  /**
   * What a machine's policy held for the user's computers before those grants
   * became each computer's own: a fragment of a policy, which a computer takes
   * its own part of once. Null on a machine that never held any, and on the
   * user's own computer.
   */
  readonly grants_before_split: PolicyFragment | null;
}

/** Rules and the schemas they name, as a policy file holds them. */
export interface PolicyFragment {
  readonly rules: readonly Readonly<Record<string, readonly string[]>>[];
  readonly schemas: Readonly<Record<string, unknown>>;
}

/** What every operation that changes state answers. */
export interface SnapshotAnswer {
  readonly snapshot: MachineSnapshot;
}

export type CatalogServiceKind = 'BUILT_IN' | 'PLUGIN' | 'REGISTERED';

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
  /** Without the permission that covers the whole scope, `any`, which a client offers itself. */
  readonly permissions: readonly CatalogPermission[];
}

export interface CatalogSignIn {
  /** True when latchkey names `browser`, and when it names no way to sign in at all. */
  readonly is_browser_supported: boolean;
  readonly is_system_browser_supported: boolean;
  /** The values to type, as the placeholders of latchkey's example command name them, in order. */
  readonly credential_fields: readonly string[];
}

/** How a service the machine registered itself was described. */
export interface CatalogRegistration {
  /** The scheme and the domain, as in `https://api.example.com`. */
  readonly origin: string;
  /**
   * The page a browser sign-in opens, the flow it runs and the flow's own parameters, keyed as latchkey
   * keys them and empty when it has none, or null for a service with no sign-in.
   */
  readonly login: {
    readonly url: string;
    readonly flow: string;
    readonly flow_params: Readonly<Record<string, unknown>>;
  } | null;
  /** The header a typed value is sent under, with `{token}` where the value goes, or null for the default. */
  readonly credential_header: string | null;
}

export interface CatalogService {
  readonly name: string;
  readonly display_name: string;
  readonly kind: CatalogServiceKind;
  readonly scopes: readonly CatalogScope[];
  readonly sign_in: CatalogSignIn;
  readonly registration: CatalogRegistration | null;
}

/** What a machine's latchkey and plugins support. */
export interface MachineCatalog {
  /** A SHA-256 over `services`, as lowercase hex. */
  readonly version: string;
  /** In the order the bundled catalog lists them, then plugins' and registered services, each sorted by name. */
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

/** Exactly one of `values` and `bundle` is given. */
export interface CredentialsAddBody {
  readonly service: string;
  readonly account: string;
  /** One value for each of the catalog's `credential_fields` of the service. */
  readonly values?: Readonly<Record<string, string>>;
  readonly bundle?: CredentialBundle;
}

export interface CredentialsClearBody {
  readonly service: string;
  readonly account: string;
}

export interface CredentialsCheckBody {
  readonly service: string;
}

export type CredentialCheckStatus = 'VALID' | 'INVALID' | 'UNKNOWN';

export interface CredentialsCheckAnswer {
  readonly accounts: readonly { readonly account: string; readonly status: CredentialCheckStatus }[];
}

/** A browser sign-in, as a `custom-service` permission request names one. */
export interface ServiceLogin {
  readonly url: string;
  readonly flow: 'cookie-capture' | 'token-capture' | 'mcp';
  /** The flow's own parameters, keyed as latchkey keys them. */
  readonly flow_params: Readonly<Record<string, unknown>>;
}

/** At most one of `login` and `header` is given. */
export interface ServicesRegisterBody {
  readonly domain: string;
  readonly scheme: 'https' | 'http';
  readonly login?: ServiceLogin;
  /** A header line with `{token}` where the typed value goes. */
  readonly header?: string;
}

export interface ServicesRegisterAnswer extends SnapshotAnswer {
  readonly service: string;
}

/** What a `SERVICE_EXISTS` refusal carries beside its error: the registration the machine has. */
export interface ServiceExistsError extends OperationError {
  readonly service: string;
  readonly registration: CatalogRegistration;
}

/** What a `LOGIN_MISMATCH` refusal carries beside its error: the endpoints the server publishes. */
export interface LoginMismatchError extends OperationError {
  readonly published: readonly {
    readonly issuer: string;
    readonly authorization_endpoint: string;
    readonly token_endpoint: string;
    readonly registration_endpoint: string | null;
  }[];
}

export interface ServicesRemoveBody {
  readonly service: string;
}

export interface PolicyGrantBody {
  readonly scope: string;
  readonly account: string;
  /** The permissions the account holds for the scope from now on. Never empty: revoking is its own operation. */
  readonly permissions: readonly string[];
  /**
   * A computer to put first on the route of the scope's service, in the same
   * change as the grant. A computer already on the route stays where it is.
   */
  readonly proxy_device_id?: string;
}

/** Where one service's requests leave from: device ids in order, with `self` only last. */
export interface PolicyRouteBody {
  readonly service: string;
  readonly route: readonly string[];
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

/** The record a desktop announces itself with, as the `announce-device` document carries it. */
export interface DevicesAnnounceBody {
  readonly device_id: string;
  readonly hostname: string;
  readonly port: number;
  readonly gateway_password: string;
  readonly permissions_override: string;
}

/**
 * What announcing a desktop answers. The snapshot is null when the machine's
 * store cannot be read, which does not keep a desktop from announcing itself:
 * what it announces is its own, and no part of the store.
 */
export interface DevicesAnnounceAnswer {
  readonly snapshot: MachineSnapshot | null;
}

export interface DevicesAnswer {
  /** Most recently heard from first. No secret of a record is answered. */
  readonly devices: readonly {
    readonly device_id: string;
    readonly hostname: string;
    readonly last_seen_at: string;
  }[];
}

export type RequestKind =
  | 'predefined'
  | 'custom-service'
  | 'file-sharing'
  | 'remote-execution'
  | 'workspace'
  | 'accounts';

export interface MachineRequest {
  readonly request_id: string;
  readonly agent_id: string;
  readonly kind: RequestKind;
  /** What the agent asked for, as it sent it, once checked. */
  readonly payload: Readonly<Record<string, unknown>>;
  readonly rationale: string;
  /** When it was filed, as an ISO 8601 time in UTC. */
  readonly created_at: string;
  /**
   * The computers a request for a computer's own feature was addressed to:
   * `*` for every one, or their device ids. Null for a third-party kind,
   * which any client may answer.
   */
  readonly devices: '*' | readonly string[] | null;
}

export type RequestVerdictValue = 'GRANTED' | 'DENIED';

export interface RequestVerdict {
  readonly request_id: string;
  readonly agent_id: string;
  readonly kind: RequestKind;
  readonly verdict: RequestVerdictValue;
  /** When it was given, as an ISO 8601 time in UTC. */
  readonly resolved_at: string;
}

export interface RequestsAnswer {
  /** Oldest first. */
  readonly pending: readonly MachineRequest[];
  /** The verdicts of the last day, oldest first. */
  readonly resolved: readonly RequestVerdict[];
}

export interface RequestsResolveBody {
  readonly request_id: string;
  readonly verdict: RequestVerdictValue;
  /**
   * What granting a `predefined` or `custom-service` request writes, in the
   * same change as the verdict. Required for those two kinds when the verdict
   * is `GRANTED`, and refused otherwise.
   */
  readonly grant?: PolicyGrantBody;
}

export interface RequestsResolveAnswer extends SnapshotAnswer {
  readonly verdict: RequestVerdictValue;
}

/**
 * Grants a `predefined` or `custom-service` request for a number of requests:
 * the verdict is `GRANTED`, and the grant is kept beside the policy and never
 * written into it.
 */
export interface RequestsGrantLimitedBody {
  readonly request_id: string;
  readonly grant: PolicyGrantBody;
  /** How many requests the grant lets through. */
  readonly use_limit: number;
}

/** A `REQUEST_RESOLVED` refusal carries the verdict the request already has. */
export interface RequestResolvedError extends OperationError {
  readonly verdict: RequestVerdictValue;
}

/**
 * How a pending request is kept on disk, one file for each, in
 * `permission_requests/v3/<request id>.json`. It is the record the gateway's
 * extension keeps, so a directory can be served by either in turn.
 */
export interface StoredRequestRecord {
  readonly request_id: string;
  readonly agent_id: string;
  readonly rationale: string;
  readonly request_type: RequestKind;
  readonly payload: Readonly<Record<string, unknown>>;
  /** The policy file a grant of the request is written into. */
  readonly target: string;
  /** What approving the request as it was filed writes into `target`. */
  readonly effect: Readonly<Record<string, unknown>>;
  readonly created_at: string;
  /** Kept only for a request for a computer's own feature filed with a machine. */
  readonly devices?: '*' | readonly string[];
}

/** How a verdict is kept on disk, in `permission_requests/resolved/v1/<request id>.json`. */
export interface StoredVerdictRecord extends RequestVerdict {
  /**
   * The policy file the request was for, which is what tells the verdicts of
   * one workspace from another's on the user's own computer. It is kept on
   * disk alone, and no answer holds it.
   */
  readonly target?: string;
}

/**
 * Whether a machine's owner wants a browser kept on it between sign-ins.
 * `UNSET` is a machine whose owner was never asked.
 */
export type BrowserStateChoice = 'UNSET' | 'KEEP' | 'DISCARD';

export interface BrowserStateExportBody {
  /** The latchkey encryption key the state is handed out under: 32 bytes, base64. */
  readonly key: string;
}

export interface BrowserStateExportAnswer {
  readonly choice: BrowserStateChoice;
  /**
   * The bytes of a `browser_state.json.enc` under the body's key, base64.
   * Null unless the choice is `KEEP` and the machine holds a state, and
   * null for a state that does not fit however it is trimmed.
   */
  readonly browser_state: string | null;
  /** Whether part of the machine's state was left out so that the rest fits, or all of it. */
  readonly is_trimmed: boolean;
}

export interface BrowserStateImportBody {
  /** The latchkey encryption key the state arrives under: 32 bytes, base64. */
  readonly key: string;
  /**
   * The bytes of a `browser_state.json.enc` under that key, base64, which the
   * machine keeps in place of the state it had. Null for a machine that is
   * to keep none.
   */
  readonly browser_state: string | null;
}

export interface BrowserStateImportAnswer extends SnapshotAnswer {
  /** The choice the machine recorded: `KEEP` with a state, and `DISCARD` with none. */
  readonly choice: Exclude<BrowserStateChoice, 'UNSET'>;
}

/** How long a verdict is kept, and how far back the list of requests answers verdicts. */
export const VERDICT_RETENTION_DAYS = 30;
export const VERDICT_LISTING_HOURS = 24;

/** The path, on the agent side of the doorway of the user's computer, a machine tells that its requests changed. */
export const REQUESTS_CHANGED_PATH = '/permission-requests/changed';

/** The path, on the owner side of the doorway of the user's computer, of the stream that says requests changed somewhere. */
export const REQUESTS_FOLLOW_PATH = '/doorway/v1/requests/follow';

/** The path, on the agent side of a machine's doorway, an agent reads the machine's update at and starts one at. */
export const MACHINE_UPDATE_PATH = '/machine/update';

/** The release channels an update may name, each a suite of the doorway's package repository. */
export const UPDATE_CHANNELS = ['stable', 'beta', 'alpha'] as const;
export type UpdateChannel = (typeof UPDATE_CHANNELS)[number];

/**
 * What a version of the doorway's package is held to before it is written
 * where the updater reads it: a digit, then at most 63 letters, digits, `.`,
 * `+`, `~` and `-`.
 */
export const UPDATE_VERSION_PATTERN = /^[0-9][A-Za-z0-9.+~-]{0,63}$/;

/**
 * The words of an update's state that this build knows. The updater writes
 * them, and a later one may write a word that is not here, which a doorway
 * answers as it is and a reader shows and does not act on. So each member
 * that holds one of these is a string.
 */
export type UpdateActivity = 'IDLE' | 'DOWNLOADING' | 'INSTALLING' | 'VERIFYING' | 'ROLLING_BACK' | 'STALLED';
export type UpdateRunOutcome = 'UPDATED' | 'ROLLED_BACK' | 'FAILED';
export type UpdateRunReason =
  | 'REPOSITORY_NOT_REACHED'
  | 'REPOSITORY_REFUSED'
  | 'VERSION_NOT_FOUND'
  | 'NOT_NEWER'
  | 'INSTALL_FAILED'
  | 'NOT_SERVING_AFTER_INSTALL'
  | 'NO_WAY_BACK';

/** The last update a machine ran, or the one it is running. */
export interface MachineUpdateRun {
  readonly target_version: string;
  /** The version that was installed when the run started. */
  readonly from_version: string;
  readonly channel: string;
  /** As an ISO 8601 time in UTC. */
  readonly started_at: string;
  /** Null while the run is under way. */
  readonly finished_at: string | null;
  /** An `UpdateRunOutcome`, and null while the run is under way. */
  readonly outcome: string | null;
  /** An `UpdateRunReason`, or null for a run that has none. */
  readonly reason: string | null;
  /** Whether the run kept the package that was installed before it, which is what it goes back to. */
  readonly is_way_back_kept: boolean;
  /** The end of what the run printed, at most 8 KB of it. */
  readonly log_tail: string;
}

/**
 * What a machine holds of its doorway's own update, as the owner's `update`
 * and both of the agent side's requests answer it. It is read from files, and
 * reaches no network.
 */
export interface MachineUpdate {
  /** The version of the package the running doorway was started from, which the status answers as `package_version`. */
  readonly installed_version: string;
  /** An `UpdateActivity`. */
  readonly activity: string;
  /** Null on a machine that never ran an update. */
  readonly last_run: MachineUpdateRun | null;
}

/** What an agent sends to start an update. */
export interface UpdateStartBody {
  readonly channel: UpdateChannel;
  /** The version to install, whatever the channel moved to since it was chosen. */
  readonly version: string;
}
