/**
 * Latchkey gateway extension: HTTP endpoints for managing pending
 * permission requests.
 *
 * Endpoints:
 *   POST   /permission-requests
 *       Create a new pending permission request. Body is a JSON object
 *       with the fields:
 *         - ``agent_id``   (string, required)
 *         - ``rationale``  (string, required)
 *         - ``type``       (one of "predefined" | "file-sharing" | "workspace" |
 *                           "accounts" | "custom-service" | "remote-execution")
 *         - ``payload``    (object whose shape depends on ``type``)
 *       For ``type=="predefined"`` the payload is
 *         ``{scope: <string>, permissions: [<string>, ...],
 *           account: <string>|null, proxy?: <boolean>}``,
 *       a detent-flavored scope/permission grant for one signed-in
 *       account of the service. The scope must be one of the Detent
 *       scopes named in the bundled ``services.json`` catalog, and
 *       every entry in ``permissions`` must be one of the
 *       permission-schema names the catalog lists under that scope;
 *       otherwise the request is rejected with HTTP 400.
 *       ``account`` names the latchkey account the grant applies to
 *       (the unnamed default account is the empty string). It is
 *       optional -- an agent that does not know which account (or
 *       whether any account exists at all) omits it and the user picks
 *       one when approving. A request with no account has an *empty*
 *       ``effect``: it can only be resolved by a client that supplies
 *       the chosen account in the approve override body, never by a
 *       bare ``/approve`` call.
 *       ``proxy: true`` asks Imbue Studio to also send the service's requests
 *       out through the desktop that approves the request, once the grant
 *       is approved: that desktop puts itself first on the service's
 *       desktop egress route. Like a file-sharing ``sync`` it is not a
 *       permission: it is carried on the request for the desktop to act
 *       on, and never enters the ``effect``.
 *       For ``type=="file-sharing"`` the payload is
 *         ``{path: <absolute_or_tilde_path>, access: "READ"|"WRITE",
 *           sync?: {conflict?: "NEWER"|"THIS_COMPUTER"|"WORKSPACE"}}``;
 *       the path must be absolute (start with ``/``) or use ``~`` /
 *       ``~/...`` to denote the current user's home directory (which is
 *       expanded to an absolute path before storage), and must not
 *       contain any ``..`` segments (rejected as a path-traversal
 *       attempt). ``~user`` notation for another user's home is
 *       rejected. ``sync`` asks Imbue Studio to also keep a synchronized copy
 *       of the folder on the workspace's machine once the grant is
 *       approved; ``conflict`` (default ``NEWER``) says which side wins
 *       when a two-way sync finds the same file changed on both. The
 *       sync is not a permission: it is carried on the request for the
 *       desktop to act on, and never enters the ``effect``.
 *       The path is always one on the desktop this gateway runs on: the
 *       grant is minted for that desktop's device id
 *       (``LATCHKEY_EXTENSION_LOCAL_DEVICE_ID``), so a desktop can only
 *       ever share its own files. A workspace addresses another desktop by
 *       sending the request there (a remote machine routes it by the
 *       ``X-Latchkey-Device`` header). Without a device id the gateway
 *       refuses file-sharing requests with HTTP 503.
 *       For ``type=="custom-service"`` the payload is
 *         ``{domain: <hostname>, scheme: "https"|"http", login: {url, flow, flow_params}|null,
 *           header: <header line with {token}>|null, credential_instructions: <text>|null,
 *           proxy?: <boolean>}``,
 *       a request to reach an origin the asking workspace's latchkey has no
 *       service for: the desktop creates the service unless it already has
 *       it, and grants this workspace access to it, in one decision.
 *       ``domain`` must be a bare ASCII hostname -- dot-separated labels of
 *       letters, digits and hyphens; no scheme, port, path, underscore or
 *       wildcard -- and not the gateway's own address. ``scheme`` is
 *       required; the grant pins it along with the domain. ``login`` is
 *       optional: present, its ``url``, ``flow`` (``cookie-capture``,
 *       ``token-capture`` or ``mcp``) and ``flow_params`` are ``latchkey services
 *       register``'s ``--login-url``, ``--login-flow`` and
 *       ``--login-flow-params`` (that flow's parameters, keyed as latchkey
 *       keys them; unknown keys are refused, and for the capture flows every
 *       URL among them must be on the domain, a subdomain or a parent of it,
 *       either scheme. For ``mcp`` the ``mcpEndpoint``, where the tokens are
 *       used, must be on the ``scheme://domain`` origin itself, and the OAuth
 *       endpoints are only checked to be URLs here: the desktop verifies them
 *       against the metadata that origin publishes when the user approves);
 *       absent, the
 *       service is registered with a base URL alone and the user supplies a
 *       token through the dialog's credential form. ``header`` is optional and
 *       only meaningful without ``login`` (a login flow supplies its own
 *       credential shape): the header line the pasted token is sent as, with
 *       ``{token}`` where the value goes (default ``Authorization: Bearer
 *       {token}``). Its name must be an RFC 7230 token and may not be ``Host``
 *       or an ``X-Latchkey-*`` header. A service the desktop already
 *       has keeps its own registration, login and header included.
 *       ``credential_instructions`` is optional plain text, at most 500
 *       characters and likewise only without ``login``: the agent's note on where
 *       the user finds the credential, shown beside the input they paste it into.
 *       ``proxy: true`` asks for the same thing it does on a ``predefined``
 *       request, for the service being connected.
 *       There is deliberately **no** display-name field -- a custom service is
 *       labelled by its origin, which is the one string that cannot
 *       misdescribe what it reaches. The effect is always empty: the desktop
 *       writes the grant through ``/permissions/rules`` once the sign-in has
 *       produced an account, and ``/approve`` only drops the record.
 *       For ``type=="workspace"`` the payload is
 *         ``{permissions: [<verb>, ...], target_workspace_id: <id>|null}``;
 *       each verb must be one of the ``minds-workspaces`` verb schema
 *       names the catalog (``workspace_permissions.json``) lists, and
 *       ``target_workspace_id`` (the workspace the targeted verbs act
 *       on) is optional and, when present, must be a valid agent id.
 *       The effect is a self-contained patch (scope + verb
 *       schemas + rule) applied via ``/approve`` like file-sharing;
 *       each selected target becomes a uniquely-named verb schema, so
 *       repeated grants accumulate targets through the schema-by-name
 *       merge (no ``anyOf``). The approve override body
 *       (``{permissions, target_workspace_id}``) recomputes the effect
 *       from the user's dialog choices (verb subset + all-vs-selected).
 *       For ``type=="remote-execution"`` the payload is ``{}`` or
 *       ``{program}``: the grant lets every agent of the asking host run
 *       commands on the desktop this gateway runs on, as the user, through
 *       the desktop's ``POST /api/v1/remote-execution/<device id>?program=<program>``
 *       route. With ``program`` (a bare name such as ``rsync``, or a
 *       ``~``-rooted or absolute path) only calls whose ``program`` query
 *       parameter is exactly that string are admitted; the grant pins the
 *       URL's query parameter, which the gateway sees (it checks extension
 *       routes without their body). Like file-sharing it is minted for this
 *       desktop's own device id, so a desktop can never grant commands on
 *       another; a workspace addresses the desktop it wants with
 *       ``X-Latchkey-Device``. The effect is one fixed permission under
 *       ``latchkey-self`` whose path is a ``const``, so it matches that one
 *       route and nothing under a wider prefix. It takes no approve
 *       override: there is nothing to narrow. Without a
 *       device id the gateway refuses the request with HTTP 503.
 *
 *       The body may also carry a ``request_id`` of the caller's choosing
 *       (filename-safe, see ``validateRequestId``), which is how one
 *       request keeps a single identity across the user's desktops: a
 *       machine's gateway assigns it before forwarding an agent's
 *       request to each of them, and a desktop that was offline files
 *       the request under the same id when it later syncs with the
 *       machine. An id already pending here is an HTTP 409.
 *
 *       The extension also stores, alongside the user-supplied fields:
 *         - ``request_id`` (as supplied, else server-generated UUIDv4 hex)
 *         - ``target``     (extension-context permissionsConfigPath: the
 *                          permissions.json file an approval would modify)
 *         - ``effect``     (precomputed ``{rules?, schemas?}`` object that
 *                          POST ``/permission-requests/approve/<id>``
 *                          will splice into the target permissions.json)
 *         - ``created_at`` (ISO-8601 UTC time the request was filed; absent
 *                          on records written before it was introduced)
 *
 *   GET    /permission-requests
 *       List all pending permission requests as newline-delimited JSON
 *       (one object per line, ``application/x-ndjson``). Each line has
 *       the full persisted shape described above.
 *       With ``?follow=true`` the connection is kept open and every
 *       request newly created via this extension's POST endpoint is
 *       streamed as an additional JSONL line until the client
 *       disconnects, and so is every request that stops being pending
 *       through this extension (approved, or deleted), as a line of the
 *       shape ``{"event": "deleted", "request_id": "..."}``. Filesystem
 *       changes made by anything other than this extension's handlers
 *       are not observed.
 *
 *   POST   /permission-requests/approve/<request_id>
 *       Approve the named request by splicing its ``effect`` into the
 *       stored ``target`` permissions.json (creating the file if it
 *       does not yet exist). Schemas are merged into the
 *       ``schemas`` object by name (overwriting on collision); rules
 *       are merged into the ``rules`` array by scope key (union of the
 *       permission list when the scope already had a rule, otherwise
 *       appended). After a successful write, the pending request file
 *       is deleted. Returns ``200`` with the freshly-applied
 *       permissions config in the body.
 *
 *   DELETE /permission-requests/<request_id>
 *       Remove the named pending request (used by the desktop client
 *       for the deny flow, by a remote host's machine to withdraw a
 *       request another of the user's desktops has answered, and as a
 *       forget-without-grant escape hatch).
 *
 * Each pending request is stored as a single JSON file at
 * ``<latchkey-directory>/permission_requests/v3/<request_id>.json``,
 * where ``<latchkey-directory>`` is ``LATCHKEY_DIRECTORY`` if set,
 * otherwise ``~/.latchkey``. The ``v3`` segment is the on-disk schema
 * version; future shape changes get a new directory rather than
 * trying to migrate files in place. (``v3`` introduced the per-account
 * ``predefined`` payload and its account-scoped effect.)
 *
 * NOTE: extension requests still go through the gateway's permission
 * check, so callers must have a rule that allows them to talk to
 * ``latchkey-self.invalid`` on the relevant method/path. The agent
 * baseline grants ``POST /permission-requests`` and ``DELETE
 * /permission-requests/<request_id>`` only; the ``/approve`` endpoint
 * is meant to be reached from the desktop client with admin-override
 * credentials.
 *
 * There are potential race conditions but we ignore them for now.
 */

import { randomBytes, randomUUID } from 'node:crypto';
import {
  existsSync,
  lstatSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  realpathSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { dirname, join, posix, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

// Bundled services catalog. The file is shipped alongside this
// extension and read fresh on every catalog-validating request so a
// catalog update lands without a gateway restart. The shape is the
// same one served by the ``permissions`` extension's
// ``/permissions/available`` endpoint: a JSON object keyed by raw
// service name, with each value an array of scope entries (a service
// may expose more than one Detent scope). Each entry carries a Detent
// ``scope`` schema name and a ``permissions`` array of
// ``{name, description}`` objects naming the permission schemas that
// may be granted under that scope.
const SERVICES_CATALOG_FILE = 'services.json';
// The two data files sit beside this module in a gateway's extensions
// directory. A host that keeps this module among its own read-only files
// names the directory it has them written to instead.
const EXTENSION_DATA_DIRECTORY =
  process.env.DOORWAY_EXTENSION_DATA_DIRECTORY || dirname(fileURLToPath(import.meta.url));
const SERVICES_CATALOG_PATH = resolve(EXTENSION_DATA_DIRECTORY, SERVICES_CATALOG_FILE);

const COLLECTION_PATH = '/permission-requests';
const APPROVE_PATH_PREFIX = '/permission-requests/approve/';
const ITEM_PATH_PREFIX = '/permission-requests/';
const REQUEST_FILE_SUFFIX = '.json';
const VALID_REQUEST_ID_PATTERN = /^[A-Za-z0-9._-]+$/;
// The one line of the follow stream that is not a pending request: a request
// that stopped being pending, named by its id.
const STREAM_EVENT_DELETED = 'deleted';
// The canonical agent-id definition lives in Python:
// ``imbue.imbue_common.ids.RandomId._validate``, specialized by ``AgentId``
// (prefix ``agent``). The gateway is pure Node with no Python in the request
// path, so we mirror that rule here and MUST keep it in sync: an ``agent-``
// prefix followed by exactly 32 hex characters. Case-insensitive to match
// ``_validate``'s ``int(hex_part, 16)`` acceptance (real ids from
// ``uuid4().hex`` are lowercase). The cross-language drift guard lives in
// permission_requests_test.py, which posts a freshly generated ``AgentId``.
const VALID_AGENT_ID_PATTERN = /^agent-[0-9a-fA-F]{32}$/;

// Permission request types accepted by POST /permission-requests.
// ``predefined`` mirrors the original detent-flavored scope/permission
// grant (used for service catalog entries like ``slack-api``);
// ``file-sharing`` grants the agent access to a single absolute file
// path via the Minds API proxy.
const REQUEST_TYPE_PREDEFINED = 'predefined';
const REQUEST_TYPE_FILE_SHARING = 'file-sharing';
// ``workspace`` grants access to the minds cross-workspace management API
// (``/api/v1/workspaces/...``) by unioning per-verb permissions onto the
// pre-existing ``latchkey-self`` scope (like file-sharing and accounts; no
// dedicated scope is minted). The payload names the verbs the agent wants and,
// for verbs that act on a specific workspace, the target workspace id. The grant
// effect is computed here and applied via ``/approve`` like file-sharing.
const REQUEST_TYPE_WORKSPACE = 'workspace';
// ``accounts`` grants the agent read access to ``GET /api/v1/accounts`` (the list
// of signed-in accounts, so it can discover an account id/email to associate a
// workspace with). It is all-or-nothing with no parameters; like file-sharing it
// mints a single fixed permission under the pre-existing ``latchkey-self`` scope
// (no new detent scope), but unlike file-sharing the permission's path is fixed
// rather than per-file. It is deliberately NOT in the agent baseline, so it must
// be granted on request.
const REQUEST_TYPE_ACCOUNTS = 'accounts';
// ``custom-service`` asks for a third-party service the asking workspace's
// latchkey has no entry for: the agent names an origin, and approving registers
// the service on the desktop (unless it already has it) and grants this
// workspace access to it. This extension only carries the request: the grant
// is written by the desktop once the sign-in has produced an account, so the
// effect is always empty.
const REQUEST_TYPE_CUSTOM_SERVICE = 'custom-service';
// ``remote-execution`` lets every agent of the asking host run commands on the
// desktop this gateway runs on, as the user, through the desktop's
// ``POST /api/v1/remote-execution/<device id>?program=<program>`` route, either
// any program or (with ``payload.program``) one. Like file-sharing it is pinned to this
// desktop's own device id; like accounts it takes no approve override. It is a
// request type of its own, rather than one more ``minds-workspaces`` verb, so
// that no other dialog's "all" switch can ever carry it: the only way to grant
// it is the one dialog built to warn about it.
const REQUEST_TYPE_REMOTE_EXECUTION = 'remote-execution';
const VALID_REQUEST_TYPES = new Set([
  REQUEST_TYPE_PREDEFINED,
  REQUEST_TYPE_FILE_SHARING,
  REQUEST_TYPE_WORKSPACE,
  REQUEST_TYPE_ACCOUNTS,
  REQUEST_TYPE_CUSTOM_SERVICE,
  REQUEST_TYPE_REMOTE_EXECUTION,
]);

// The validation rules below mirror ``imbue/mngr_latchkey/custom_services.py``,
// which owns them on the Python side. The gateway loads extensions with no
// Python in the request path, so they are duplicated here and pinned against
// drift by ``account_scopes_test.py``.
// The schemes a custom service may be reached over; the request has to name
// one, and the desktop makes an http and an https service on one domain two
// services. Mirrors ``SCHEMES`` in custom_services.py.
const CUSTOM_SERVICE_SCHEMES = new Set(['https', 'http']);
// What a domain may look like: dot-separated labels of ASCII letters, digits
// and hyphens -- the alphabet a service name can carry once ``.`` becomes
// ``_``, which is one-to-one only because ``_`` is excluded. Nothing about
// public DNS is assumed beyond that. Mirrors DOMAIN_PATTERN in
// custom_services.py.
const CUSTOM_SERVICE_DOMAIN_PATTERN = /^[a-z0-9-]+(?:\.[a-z0-9-]+)*$/;
const CUSTOM_SERVICE_MAX_DOMAIN_LENGTH = 253;
// An http(s) URL's authority as it is written. The parser also takes
// ``https:example.com`` for a URL with a host, which it reads out of what
// the text gives as a path.
const CUSTOM_SERVICE_URL_AUTHORITY_PATTERN = /^https?:\/\/([^/?#]*)/i;
// What the URL parser drops or rewrites as it reads: a backslash becomes a
// slash, and white space and control characters go. U+0085 is white space to
// Python's ``\s`` and not to JavaScript's. Mirrors
// ``_URL_REWRITTEN_CHARACTER_PATTERN`` in custom_services.py.
const CUSTOM_SERVICE_URL_REWRITTEN_CHARACTER_PATTERN = /[\\\s\x00-\x1f\x7f\u0085]/;
// A path segment that a URL parser or a server resolves away: ``.`` or ``..``,
// with a dot written ``%2e`` and a separator written ``%2f`` or ``%5c``
// counted too. Mirrors ``_RESOLVED_PATH_SEGMENT_PATTERN`` in custom_services.py.
const CUSTOM_SERVICE_RESOLVED_PATH_SEGMENT_PATTERN = /(?:^|\/|%2f|%5c)(?:\.|%2e){1,2}(?:\/|%2f|%5c|$)/i;
// The gateway's own address, which a custom service must never be: it would
// have credentials injected into requests to this extension itself.
const GATEWAY_SELF_HOST = 'latchkey-self.invalid';

// The ``minds-workspaces`` verb catalog is a *shared* definition file read by
// both this gateway extension and the Python desktop side
// (``imbue.mngr_latchkey.workspace_permissions``), so the two cannot drift. It
// is shipped next to this extension and copied into the gateway's extension
// directory at spawn time (alongside ``services.json``), so ``import.meta.url``
// resolves it. We read it once at module load -- it is static package data, and
// a package upgrade rematerializes it and restarts the gateway.
const WORKSPACE_PERMISSIONS_FILE = 'workspace_permissions.json';
const WORKSPACE_PERMISSIONS_PATH = resolve(EXTENSION_DATA_DIRECTORY, WORKSPACE_PERMISSIONS_FILE);

// The "any workspace" id wildcard used when a targeted verb is granted broadly.
const MINDS_WORKSPACES_ANY_SEGMENT = '[^/]+';

/**
 * Load + validate the shared ``minds-workspaces`` verb catalog. Returns the
 * derived constants the rest of the module needs. A structural problem is a
 * deployment bug and throws at module load (the extension fails to load loudly).
 */
function loadWorkspacePermissions() {
  const raw = readFileSync(WORKSPACE_PERMISSIONS_PATH, 'utf-8');
  const parsed = JSON.parse(raw);
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new Error(`${WORKSPACE_PERMISSIONS_FILE} top-level value must be a JSON object.`);
  }
  const { path_prefix: pathPrefix, verbs } = parsed;
  if (typeof pathPrefix !== 'string' || pathPrefix.length === 0) {
    throw new Error(`${WORKSPACE_PERMISSIONS_FILE}: 'path_prefix' must be a non-empty string.`);
  }
  if (!Array.isArray(verbs) || verbs.length === 0) {
    throw new Error(`${WORKSPACE_PERMISSIONS_FILE}: 'verbs' must be a non-empty array.`);
  }
  const verbDefs = {};
  for (const verb of verbs) {
    if (typeof verb !== 'object' || verb === null || typeof verb.permission !== 'string') {
      throw new Error(`${WORKSPACE_PERMISSIONS_FILE}: each verb must be an object with a string 'permission'.`);
    }
    const path = verb.path;
    if (typeof path !== 'object' || path === null || typeof path.kind !== 'string') {
      throw new Error(`${WORKSPACE_PERMISSIONS_FILE}: verb '${verb.permission}' needs a 'path.kind'.`);
    }
    if (path.kind === 'targeted' && typeof path.suffix !== 'string') {
      throw new Error(`${WORKSPACE_PERMISSIONS_FILE}: targeted verb '${verb.permission}' needs a 'path.suffix'.`);
    }
    // ``method`` may be a single HTTP method string or a non-empty array of
    // method strings (a verb that matches more than one method).
    const isStringMethod = typeof verb.method === 'string' && verb.method.length > 0;
    const isArrayMethod =
      Array.isArray(verb.method) &&
      verb.method.length > 0 &&
      verb.method.every((m) => typeof m === 'string' && m.length > 0);
    if (!isStringMethod && !isArrayMethod) {
      throw new Error(
        `${WORKSPACE_PERMISSIONS_FILE}: verb '${verb.permission}' needs a 'method' that is a `
        + `non-empty string or a non-empty array of strings.`,
      );
    }
    verbDefs[verb.permission] = {
      method: verb.method,
      kind: path.kind,
      suffix: path.suffix,
      isTargeted: path.kind === 'targeted',
    };
  }
  return {
    pathPrefix,
    scopePattern: `^${pathPrefix}(/|$)`,
    verbDefs,
  };
}

const WORKSPACE_PERMISSIONS = loadWorkspacePermissions();
const MINDS_WORKSPACES_PATH_PREFIX = WORKSPACE_PERMISSIONS.pathPrefix;
const MINDS_WORKSPACES_SCOPE_PATTERN = WORKSPACE_PERMISSIONS.scopePattern;
const WORKSPACE_VERB_DEFS = WORKSPACE_PERMISSIONS.verbDefs;
const VALID_WORKSPACE_VERBS = new Set(Object.keys(WORKSPACE_VERB_DEFS));

// The cross-workspace verbs attach as permissions on the pre-existing domain-only
// ``latchkey-self`` scope from the agent baseline -- exactly like file-sharing and
// accounts -- rather than minting a second same-domain scope. Each verb permission
// schema pins the full ``/minds-api-proxy/api/v1/workspaces...`` path, so the scope
// only needs to gate the gateway-self domain (which ``latchkey-self`` already does).
// Keeping a single gateway-self scope means rule order is irrelevant: detent takes
// the first rule whose scope matches as authoritative, and there is only ever one.
const WORKSPACE_GRANT_SCOPE_NAME = 'latchkey-self';

// Detent's catch-all permission schema. The ``services.json``
// catalog never lists it explicitly (every scope implicitly
// admits it), so it is always a valid permission under any
// known scope.
const ALWAYS_AVAILABLE_PERMISSION = 'any';

// Separator used when naming a per-account rule key
// (``slack-api:hynek@imbue-ai``). Mirrors ``ACCOUNT_SCOPE_SEPARATOR`` in
// ``imbue/mngr_latchkey/account_scopes.py``, which owns the format on the
// Python side; the cross-language drift guard lives in
// ``account_scopes_test.py``. Duplicated here (rather than imported) because
// the gateway loads each extension independently. The key is an opaque
// identifier -- nothing ever splits it back apart.
const ACCOUNT_SCOPE_SEPARATOR = ':';

// Percent-escapes applied to the *scope* half of a key so distinct
// (scope, account) pairs can never produce the same key. Ordered: the escape
// character itself is escaped first, otherwise the second pass would escape the
// ``%`` the first pass just introduced. Mirrors ``_SCOPE_ESCAPES`` in
// ``account_scopes.py``.
const SCOPE_ESCAPES = [
  ['%', '%25'],
  [ACCOUNT_SCOPE_SEPARATOR, '%3A'],
];

/**
 * Build the rule key (and generated schema name) granting ``scope`` for
 * ``account``. The unnamed default account (the empty string) yields a trailing
 * separator (``slack-api:``), which is still account-gated: its schema pins the
 * injected account to ``""``, which is what latchkey reports for it.
 *
 * The scope half is percent-escaped so the (scope, account) -> key mapping is
 * injective; the account is the last field and needs no escaping. Keep in sync
 * with ``account_scope_key`` in ``account_scopes.py``.
 */
function accountScopeKey(scope, account) {
  let encodedScope = scope;
  for (const [character, escape] of SCOPE_ESCAPES) {
    encodedScope = encodedScope.split(character).join(escape);
  }
  return `${encodedScope}${ACCOUNT_SCOPE_SEPARATOR}${account}`;
}

/**
 * Build the generated schema backing an account-scoped rule key: the base
 * scope (referenced through detent's ``#/$defs/`` mechanism, which resolves
 * built-in schemas too) intersected with an exact match on the account
 * latchkey injected. Keep in sync with ``build_account_scope_schema`` in
 * ``imbue/mngr_latchkey/account_scopes.py``.
 */
function buildAccountScopeSchema(scope, account) {
  return {
    allOf: [
      { $ref: `#/$defs/${scope}` },
      {
        properties: {
          customMetadata: {
            type: 'object',
            properties: { account: { const: account } },
            required: ['account'],
          },
        },
        required: ['customMetadata'],
      },
    ],
  };
}

// Names and constants used when generating the ``effect`` for a
// ``file-sharing`` request. The agent reaches the Minds API through
// the gateway's ``minds-api-proxy`` extension, which mounts under
// ``/minds-api-proxy/...``. ``/api/v1/files`` is the
// Imbue Studio WebDAV mount that actually serves files, each desktop under
// its own device id: the file ``/abs/path`` on desktop ``host-abc`` lands
// at the URL path ``/api/v1/files/host-abc/abs/path`` (the WebDAV share
// roots are mounted at their on-disk path, so the rest of the URL mirrors
// the absolute path one-to-one). Granting access to a specific file
// therefore means matching the URL path exactly via a per-file
// permission schema.
//
// We do *not* mint a scope schema here: the file-sharing rule reuses
// the agent baseline's ``latchkey-self`` scope (defined in
// ``agent_setup.py``), which already matches any request whose
// ``domain`` is ``latchkey-self.invalid``. The per-file permission
// schema is what restricts the grant to a single WebDAV URL + verb
// set; the scope just identifies which rule list the permission
// belongs to.
const FILE_SHARING_PROXY_PATH_PREFIX = '/minds-api-proxy/api/v1/files';

// The desktop client's own permissions file, inside the latchkey directory.
// Kept in step with ``store.py``'s ``_ADMIN_PERMISSIONS_FILENAME``.
const ADMIN_PERMISSIONS_FILE = 'latchkey_admin_permissions.json';
const FILE_SHARING_SCOPE_NAME = 'latchkey-self';
const FILE_SHARING_PERMISSION_PREFIX = 'minds-file-server-';

// The desktop this gateway runs on, set by the forward supervisor from its
// ``--device-id`` (the same variable ``device_list.mjs`` reports on
// ``/devices``). A file-sharing grant is always for this desktop's files.
// Mirrors ``DesktopDeviceId`` in ``imbue/mngr_latchkey/devices.py``.
const LOCAL_DEVICE_ID_ENV_VAR = 'LATCHKEY_EXTENSION_LOCAL_DEVICE_ID';
const VALID_DEVICE_ID_PATTERN = /^[A-Za-z0-9_-][A-Za-z0-9_.-]*$/;

// The accounts read grant. Like file-sharing it activates a fixed permission
// under the pre-existing ``latchkey-self`` scope (so no scope schema is minted),
// but the permission's path is fixed (the accounts list endpoint) and there is a
// single permission name (no per-resource suffix, no access mode).
const ACCOUNTS_PROXY_PATH_PREFIX = '/minds-api-proxy/api/v1/accounts';
const ACCOUNTS_SCOPE_NAME = 'latchkey-self';
const ACCOUNTS_PERMISSION_NAME = 'minds-accounts-read';

// The remote-execution grant: one fixed permission per desktop (or per desktop
// and program) under the pre-existing ``latchkey-self`` scope, whose path is the
// exact route of that desktop (a ``const``, never a prefix pattern) and whose
// program, for a program grant, is the exact value of the route's ``program``
// query parameter. The program rides the URL rather than the body because the
// gateway checks an extension route's permissions on its URL, method, and
// headers alone (latchkey's ``buildExtensionPermissionCheckRequest`` omits the
// body), so a body-pinned schema could never match. The name, the query
// parameter, and the program grammar mirror
// ``imbue/mngr_latchkey/remote_execution.py``, which reads these names back:
// ``remote-execution-<device id>`` for any program,
// ``remote-execution-<device id>:<program>`` for one program.
const REMOTE_EXECUTION_PROXY_PATH_PREFIX = '/minds-api-proxy/api/v1/remote-execution';
const REMOTE_EXECUTION_PROGRAM_QUERY_PARAMETER = 'program';
const REMOTE_EXECUTION_SCOPE_NAME = 'latchkey-self';
const REMOTE_EXECUTION_PERMISSION_PREFIX = 'remote-execution-';
const REMOTE_EXECUTION_PROGRAM_SEPARATOR = ':';
const REMOTE_EXECUTION_PROGRAM_MAX_LENGTH = 512;
// A bare name (no slash, not starting with ``~`` or ``-``) or a path rooted at
// ``/`` or ``~/``; no surrounding whitespace and no control characters anywhere.
const REMOTE_EXECUTION_PROGRAM_PATTERN = /^(?:\/|~\/)?[^\x00-\x20\x7f/~-][^\x00-\x1f\x7f]*$/;

// Access modes the agent can request for a file. ``READ`` grants the
// non-mutating WebDAV verbs only; ``WRITE`` is a superset that also
// grants the verbs that change the file or its properties. Read-only
// and read-write grants live as distinct schemas in the user's
// permissions.json (the per-file schema name is prefixed with the
// access mode), so a user can independently hold either grant or both
// for the same path.
const FILE_SHARING_ACCESS_READ = 'READ';
const FILE_SHARING_ACCESS_WRITE = 'WRITE';
const VALID_FILE_SHARING_ACCESS_MODES = new Set([
  FILE_SHARING_ACCESS_READ,
  FILE_SHARING_ACCESS_WRITE,
]);

// The clash rules a ``file-sharing`` request's optional ``sync`` may name.
// They mirror minds' ``FolderSyncConflict``; the gateway only carries the
// choice, it never acts on it.
const FILE_SHARING_SYNC_CONFLICT_DEFAULT = 'NEWER';
const VALID_FILE_SHARING_SYNC_CONFLICTS = new Set([
  FILE_SHARING_SYNC_CONFLICT_DEFAULT,
  'THIS_COMPUTER',
  'WORKSPACE',
]);

// WebDAV verbs that do not mutate the resource. ``GET``/``HEAD`` read
// the body / metadata; ``OPTIONS`` is the capability probe a client
// typically issues before anything else; ``PROPFIND`` reads
// properties (incl. listing a collection at the path).
const FILE_SHARING_READ_METHODS = ['GET', 'HEAD', 'OPTIONS', 'PROPFIND'];

// WebDAV verbs that mutate the resource (or, in the case of
// ``LOCK``/``UNLOCK``, server-side advisory state for it). Added on
// top of the read methods for ``WRITE`` grants. ``MKCOL`` is
// included for symmetry (the granted URL targets a single resource;
// if the user is sharing a path that doesn't yet exist, ``MKCOL``
// lets the agent create a collection there).
//
// ``COPY`` and ``MOVE`` are intentionally *not* in this list. Both
// carry a second path in the ``Destination`` HTTP header, and the
// per-file permission schema we emit only constrains the request URL.
// Granting ``COPY``/``MOVE`` on the source would therefore let the
// agent write to any path inside the WebDAV mount's share roots
// (``~/`` or ``/tmp/``) via the ``Destination`` header, regardless of
// what was actually shared. A single-file ``WRITE`` grant means "change
// this one file"; cross-path copy/move requires an explicit grant on
// the destination too. Agents that need copy semantics can ``GET``
// the source and ``PUT`` to a destination they have a separate grant
// for; likewise for move (``GET`` + ``PUT`` + ``DELETE``).
const FILE_SHARING_WRITE_ONLY_METHODS = [
  'PUT',
  'DELETE',
  'PROPPATCH',
  'MKCOL',
  'LOCK',
  'UNLOCK',
];

function allowedMethodsForAccess(access) {
  if (access === FILE_SHARING_ACCESS_READ) {
    return [...FILE_SHARING_READ_METHODS];
  }
  if (access === FILE_SHARING_ACCESS_WRITE) {
    return [...FILE_SHARING_READ_METHODS, ...FILE_SHARING_WRITE_ONLY_METHODS];
  }
  // Caller is responsible for having validated the access mode
  // earlier; this branch exists so the function is total.
  throw new InvalidRequestBodyError(`unhandled file-sharing access mode '${access}'.`);
}

class PermissionRequestsExtensionError extends Error {
  constructor(statusCode, message) {
    super(message);
    this.name = 'PermissionRequestsExtensionError';
    this.statusCode = statusCode;
  }
}

class InvalidRequestBodyError extends PermissionRequestsExtensionError {
  constructor(detail) {
    super(400, `Invalid request body: ${detail}`);
    this.name = 'InvalidRequestBodyError';
  }
}

class InvalidRequestIdError extends PermissionRequestsExtensionError {
  constructor(detail) {
    super(400, `Invalid request_id: ${detail}`);
    this.name = 'InvalidRequestIdError';
  }
}

class RequestNotFoundError extends PermissionRequestsExtensionError {
  constructor(requestId) {
    super(404, `Permission request '${requestId}' not found.`);
    this.name = 'RequestNotFoundError';
  }
}

class RequestAlreadyPendingError extends PermissionRequestsExtensionError {
  constructor(requestId) {
    super(409, `Permission request '${requestId}' is already pending.`);
    this.name = 'RequestAlreadyPendingError';
  }
}

class ServicesCatalogUnavailableError extends PermissionRequestsExtensionError {
  constructor(detail) {
    super(500, `Could not load ${SERVICES_CATALOG_FILE}: ${detail}`);
    this.name = 'ServicesCatalogUnavailableError';
  }
}

class LocalDeviceNotConfiguredError extends PermissionRequestsExtensionError {
  constructor(detail) {
    super(503, `File sharing is not configured on this gateway: ${detail}.`);
    this.name = 'LocalDeviceNotConfiguredError';
  }
}

class TargetNotConfiguredError extends PermissionRequestsExtensionError {
  constructor() {
    super(
      500,
      'Extension context did not provide permissionsConfigPath; cannot determine the target permissions.json.',
    );
    this.name = 'TargetNotConfiguredError';
  }
}

/**
 * The device id of the desktop this gateway runs on: the desktop whose files a
 * file-sharing grant made here reaches.
 */
function requireLocalDeviceId() {
  const deviceId = process.env[LOCAL_DEVICE_ID_ENV_VAR];
  if (deviceId === undefined || deviceId.length === 0) {
    throw new LocalDeviceNotConfiguredError(`${LOCAL_DEVICE_ID_ENV_VAR} is not set`);
  }
  if (!VALID_DEVICE_ID_PATTERN.test(deviceId)) {
    throw new LocalDeviceNotConfiguredError(`${LOCAL_DEVICE_ID_ENV_VAR}=${deviceId} is not a valid device id`);
  }
  return deviceId;
}

function resolveLatchkeyDirectory() {
  const directoryOverride = process.env.LATCHKEY_DIRECTORY;
  if (directoryOverride && directoryOverride.length > 0) {
    return directoryOverride;
  }
  return join(homedir(), '.latchkey');
}

function resolvePermissionRequestsDirectory() {
  // Bump the version when doing backwards incompatible changes to the data model so that we don't need to deal with old permission requests.
  return join(resolveLatchkeyDirectory(), 'permission_requests', 'v3');
}

function validateRequestId(rawValue) {
  if (typeof rawValue !== 'string' || rawValue.length === 0) {
    throw new InvalidRequestIdError('must be a non-empty string.');
  }
  if (!VALID_REQUEST_ID_PATTERN.test(rawValue)) {
    throw new InvalidRequestIdError(
      "must match /^[A-Za-z0-9._-]+$/ to be safe to use as a filename.",
    );
  }
  if (rawValue === '.' || rawValue === '..') {
    throw new InvalidRequestIdError("must not be '.' or '..'.");
  }
  return rawValue;
}

function requestFilePath(requestId) {
  return join(resolvePermissionRequestsDirectory(), `${requestId}${REQUEST_FILE_SUFFIX}`);
}

async function readRequestBody(request) {
  const chunks = [];
  for await (const chunk of request) {
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString('utf-8');
}

function ensureNonEmptyString(parent, field, value) {
  if (typeof value !== 'string' || value.length === 0) {
    throw new InvalidRequestBodyError(`${parent}'${field}' is required and must be a non-empty string.`);
  }
}

function ensureStringArray(parent, field, value) {
  if (!Array.isArray(value) || !value.every((item) => typeof item === 'string')) {
    throw new InvalidRequestBodyError(`${parent}'${field}' is required and must be an array of strings.`);
  }
}

function ensureNoExtraneousFields(parent, allowed, parsed) {
  const allowedSet = new Set(allowed);
  const extraneous = Object.keys(parsed).filter((name) => !allowedSet.has(name));
  if (extraneous.length > 0) {
    throw new InvalidRequestBodyError(
      `unknown ${parent}field(s): ${extraneous.map((name) => `'${name}'`).join(', ')}.`,
    );
  }
}

/**
 * The on-disk roots the Imbue Studio WebDAV server mounts: the current user's
 * home directory and the system temp directory. Computed from Node's
 * ``homedir()`` / ``tmpdir()`` which -- on the desktop host, where the
 * gateway and the Imbue Studio WebDAV server run as the same user in the same
 * environment -- match the ``Path.home()`` / ``tempfile.gettempdir()``
 * roots that ``webdav.py`` actually serves.
 *
 * Trailing slashes are stripped so the prefix test in
 * ``isPathWithinFileSharingRoot`` is uniform. A falsy root (which
 * ``homedir()`` / ``tmpdir()`` should never return on a real host) is
 * dropped rather than collapsed to ``/`` (which would match every
 * path).
 */
function fileSharingMountRoots() {
  const roots = [];
  for (const root of [homedir(), tmpdir()]) {
    if (typeof root !== 'string' || root.length === 0) {
      continue;
    }
    const trimmed = root.replace(/\/+$/, '');
    roots.push(trimmed.length > 0 ? trimmed : '/');
  }
  return roots;
}

/**
 * Whether ``filePath`` is at or beneath ``root``. The comparison is
 * case-insensitive to mirror WsgiDAV's share-prefix matching (it
 * lowercases both the share keys and the request path), and purely
 * lexical -- we do not resolve symlinks or require the path to exist,
 * matching how the WebDAV server mounts by string prefix.
 */
function isPathWithinFileSharingRoot(filePath, root) {
  const lowerPath = filePath.toLowerCase();
  const lowerRoot = root.toLowerCase();
  return lowerPath === lowerRoot || lowerPath.startsWith(`${lowerRoot}/`);
}

/**
 * Expand a leading ``~`` in a file-sharing path to the current user's
 * home directory, returning the path unchanged when it has no ``~``
 * prefix.
 *
 * Only the current user's home is supported: a bare ``~`` and a
 * ``~/...`` prefix both expand against Node's ``homedir()`` -- the same
 * root ``fileSharingMountRoots`` derives the home WebDAV mount from, so
 * an expanded path lands inside that mount and the root check below
 * accepts it. The ``~user`` form (some other user's home) cannot be
 * resolved here, so it is rejected with a clear error rather than
 * silently treated as a relative path.
 *
 * The expansion is a pure string splice -- we prepend the home
 * directory to the remainder verbatim rather than going through
 * ``path.join`` -- so any ``..`` segment in the remainder survives into
 * the expanded path and is still caught by the traversal checks in
 * ``validateAbsoluteFileSharingPath``. Joining would silently normalize
 * ``~/../foo`` into an escape past the home directory.
 */
function expandFileSharingHomePrefix(rawPath) {
  if (rawPath === '~' || rawPath.startsWith('~/')) {
    // ``slice(1)`` drops the leading ``~`` only: ``~`` -> ``<home>`` and
    // ``~/foo`` -> ``<home>/foo``.
    return `${homedir()}${rawPath.slice(1)}`;
  }
  if (rawPath.startsWith('~')) {
    throw new InvalidRequestBodyError(
      `payload.'path' uses unsupported '~user' notation; only '~' or '~/...' `
      + `(the current user's home) is accepted. Got ${rawPath}.`,
    );
  }
  return rawPath;
}

/**
 * Validate a filesystem path for the ``file-sharing`` payload and
 * return its canonical absolute form.
 *
 * A leading ``~`` / ``~/`` is first expanded to the current user's home
 * directory. The resulting path must start with ``/``, must not contain
 * any ``..`` segments (under either POSIX or Windows separators), and
 * must lie within one of the WebDAV mount roots (the user's home
 * directory or the system temp directory). We deliberately do not
 * resolve symlinks or check that the file exists here; that is a job
 * for the Minds API endpoint that ends up serving the file when the
 * request is approved. The goals are to reject obvious traversal
 * patterns (e.g. ``/etc/passwd/../shadow``) and to reject paths the
 * WebDAV server could never serve (anything outside the two mounts), so
 * the agent gets a clear error at request time -- or at approve time,
 * when this also guards a user-edited path override -- rather than an
 * approve-then-404 dead end.
 *
 * The returned value is the expanded path; callers persist it so the
 * stored payload, the per-file schema name, and the WebDAV pattern all
 * use a canonical absolute path rather than the ``~`` shorthand.
 */
function validateAbsoluteFileSharingPath(rawPath) {
  if (typeof rawPath !== 'string' || rawPath.length === 0) {
    throw new InvalidRequestBodyError("payload.'path' is required and must be a non-empty string.");
  }
  // Expand a leading ``~`` / ``~/`` to the current user's home before
  // any structural validation, so the checks below -- and the schema
  // name / WebDAV pattern derived downstream -- all operate on a
  // canonical absolute path.
  const expandedPath = expandFileSharingHomePrefix(rawPath);
  // POSIX rule -- absolute paths must start with '/'. The Imbue Studio host
  // is always POSIX (macOS or Linux), so we do not accept
  // Windows-style ``C:\\...`` paths.
  if (!expandedPath.startsWith('/')) {
    throw new InvalidRequestBodyError(
      `payload.'path' must be absolute (start with '/') or use '~' / '~/...': got ${rawPath}.`,
    );
  }
  // Reject any ``..`` segment regardless of where in the path it
  // appears (start, middle, end, or as the entire suffix). We split on
  // both POSIX and Windows separators so a payload smuggling
  // ``..\\foo`` past the unix check still gets refused.
  const segments = expandedPath.split(/[\\/]+/);
  for (const segment of segments) {
    if (segment === '..') {
      throw new InvalidRequestBodyError(`payload.'path' contains a '..' segment, refusing as a path-traversal attempt: ${rawPath}.`);
    }
  }
  // Normalising the path with posix.normalize collapses ``./`` and
  // multiple slashes. If the result still does not start with ``/`` or
  // changes the meaning (e.g. a hidden ``..`` snuck past the segment
  // scan), refuse.
  const normalized = posix.normalize(expandedPath);
  if (!normalized.startsWith('/') || normalized.includes('/../') || normalized.endsWith('/..')) {
    throw new InvalidRequestBodyError(`payload.'path' normalizes to a traversed path: ${rawPath} -> ${normalized}.`);
  }
  // Reject anything the Imbue Studio WebDAV server could never serve: it mounts
  // only the home and temp roots, so a grant elsewhere is inert (404).
  const roots = fileSharingMountRoots();
  if (!roots.some((root) => isPathWithinFileSharingRoot(normalized, root))) {
    throw new InvalidRequestBodyError(
      `payload.'path' must be within a shared root (${roots.join(', ')}); got ${rawPath}.`,
    );
  }
  return expandedPath;
}

/**
 * Read and parse the bundled services catalog, returning the raw object keyed by
 * service name, shape-checked as far as the top level.
 */
function readServicesCatalog() {
  let raw;
  try {
    raw = readFileSync(SERVICES_CATALOG_PATH, 'utf-8');
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new ServicesCatalogUnavailableError(`cannot read file: ${message}`);
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new ServicesCatalogUnavailableError(`not valid JSON: ${message}`);
  }
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new ServicesCatalogUnavailableError(
      'top-level value is not a JSON object keyed by service name.',
    );
  }
  return parsed;
}

/**
 * Read and validate the bundled ``services.json`` catalog, returning a
 * map from Detent scope schema name to the set of permission-schema
 * names that may be granted under that scope.
 *
 * Mirrors ``permissions.mjs``'s ``readAvailableServices`` -- duplicated
 * here rather than imported because the gateway loads extensions
 * independently and we cannot rely on cross-extension imports. The
 * file is trusted package data, so any structural problem is a
 * deployment bug and surfaces as HTTP 500.
 *
 * Each scope's set is seeded with the catch-all ``any`` permission,
 * which every scope implicitly admits.
 *
 * A service value is an array of scope entries, and each entry's
 * ``permissions`` are ``{name, description}`` objects; only the
 * ``name`` is collected here. Multiple entries that share a Detent
 * scope (across or within services) have their permission names
 * unioned so a shared-scope entry does not silently narrow the valid
 * permissions for one of the contributing entries.
 */
function loadValidPermissionsByScope() {
  const parsed = readServicesCatalog();
  const permissionsByScope = new Map();
  for (const [serviceName, entries] of Object.entries(parsed)) {
    if (!Array.isArray(entries)) {
      throw new ServicesCatalogUnavailableError(
        `value for '${serviceName}' must be a JSON array of scope entries.`,
      );
    }
    entries.forEach((entry, index) => {
      if (typeof entry !== 'object' || entry === null || Array.isArray(entry)) {
        throw new ServicesCatalogUnavailableError(
          `entry ${index} for '${serviceName}' must be a JSON object.`,
        );
      }
      if (typeof entry.scope !== 'string' || entry.scope.length === 0) {
        throw new ServicesCatalogUnavailableError(
          `entry ${index} for '${serviceName}': 'scope' must be a non-empty string.`,
        );
      }
      const permissions = entry.permissions;
      if (!Array.isArray(permissions)) {
        throw new ServicesCatalogUnavailableError(
          `entry ${index} for '${serviceName}': 'permissions' must be an array.`,
        );
      }
      // Every scope implicitly admits the catch-all ``any`` permission,
      // even when the catalog enumerates none, so seed each scope's set
      // with it.
      const existing = permissionsByScope.get(entry.scope) ?? new Set([ALWAYS_AVAILABLE_PERMISSION]);
      permissions.forEach((permission, permissionIndex) => {
        // Each permission is a ``{name, description}`` object; only the
        // ``name`` matters for validating an incoming request.
        if (
          typeof permission !== 'object' ||
          permission === null ||
          Array.isArray(permission) ||
          typeof permission.name !== 'string' ||
          permission.name.length === 0
        ) {
          throw new ServicesCatalogUnavailableError(
            `entry ${index} for '${serviceName}': permission ${permissionIndex} must be ` +
              `an object with a non-empty string 'name'.`,
          );
        }
        existing.add(permission.name);
      });
      permissionsByScope.set(entry.scope, existing);
    });
  }
  return permissionsByScope;
}

/**
 * Validate that ``scope`` is known to the bundled services catalog
 * and that every entry in ``permissions`` is a valid permission under
 * that scope. Throws ``InvalidRequestBodyError`` (HTTP 400) on any
 * mismatch so a caller that asks for a scope/permission combination
 * the catalog does not know about gets a clear rejection at request
 * creation time rather than producing an effect that approval would
 * happily splice into permissions.json.
 */
function validatePredefinedAgainstCatalog(scope, permissions) {
  const permissionsByScope = loadValidPermissionsByScope();
  const validPermissions = permissionsByScope.get(scope);
  if (validPermissions === undefined) {
    throw new InvalidRequestBodyError(
      `payload.'scope' '${scope}' is not a known service scope in the catalog.`,
    );
  }
  const unknown = permissions.filter((permission) => !validPermissions.has(permission));
  if (unknown.length > 0) {
    throw new InvalidRequestBodyError(
      `payload.'permissions' contains entries not valid for scope '${scope}': ${unknown
        .map((name) => `'${name}'`)
        .join(', ')}.`,
    );
  }
}

/**
 * Validate an optional ``account`` field and normalize it to a string or
 * ``null``. An absent field and an explicit JSON ``null`` both mean "the
 * agent does not know which account this should apply to"; the empty string
 * is a real value (latchkey's unnamed default account). Any other string is
 * accepted verbatim: the account only ever appears inside the generated
 * schema's ``const`` gate and (cosmetically) in the rule key, neither of which
 * is ever parsed.
 */
function validateOptionalAccount(rawAccount, fieldPrefix) {
  if (rawAccount === undefined || rawAccount === null) {
    return null;
  }
  if (typeof rawAccount !== 'string') {
    throw new InvalidRequestBodyError(
      `${fieldPrefix}'account' must be a string, null, or omitted.`,
    );
  }
  return rawAccount;
}

/**
 * Validate a payload's optional ``proxy`` field. Returns whether the request
 * asks for a proxy; an absent field, ``null`` and ``false`` all ask for none.
 */
function validateOptionalProxy(rawProxy) {
  if (rawProxy === undefined || rawProxy === null) {
    return false;
  }
  if (typeof rawProxy !== 'boolean') {
    throw new InvalidRequestBodyError("payload.'proxy' must be a boolean when present.");
  }
  return rawProxy;
}

/**
 * Validate the payload object for a ``predefined`` permission request.
 * Returns the canonical payload shape (``{scope, permissions, account}``,
 * plus ``proxy: true`` when the request asked for one).
 *
 * Beyond structural type-checking, the scope and permissions are
 * cross-checked against the bundled services catalog so a request can
 * only ever name a (scope, permission) combination the catalog
 * actually exposes. ``account`` is optional (see the module docstring):
 * ``null`` means the approving user still has to choose one.
 */
function validatePredefinedPayload(payload) {
  if (typeof payload !== 'object' || payload === null || Array.isArray(payload)) {
    throw new InvalidRequestBodyError("'payload' must be a JSON object for type 'predefined'.");
  }
  ensureNonEmptyString('payload.', 'scope', payload.scope);
  ensureStringArray('payload.', 'permissions', payload.permissions);
  ensureNoExtraneousFields('payload ', ['scope', 'permissions', 'account', 'proxy'], payload);
  validatePredefinedAgainstCatalog(payload.scope, payload.permissions);
  const canonical = {
    scope: payload.scope,
    permissions: [...payload.permissions],
    account: validateOptionalAccount(payload.account, 'payload.'),
  };
  // Only an ask is stored: a request that asks for no proxy reads the same
  // whether it said so or said nothing.
  if (validateOptionalProxy(payload.proxy)) {
    canonical.proxy = true;
  }
  return canonical;
}

/**
 * Normalize and validate a ``custom-service`` domain, mirroring
 * ``custom_services.validate_domain``.
 *
 * Deliberately narrow. The name derived below substitutes ``_`` for ``.``,
 * which is one-to-one only while the domain itself can contain no ``_`` -- so
 * rejecting one is what keeps two domains from colliding on a single service,
 * not incidental strictness. The rest of the grammar is RFC 1123's: ASCII
 * labels of letters, digits and hyphens, no leading or trailing hyphen.
 */
function validateCustomServiceDomain(rawDomain) {
  if (typeof rawDomain !== 'string' || rawDomain.length === 0) {
    throw new InvalidRequestBodyError("payload.'domain' is required and must be a non-empty string.");
  }
  // Lower-casing is the one repair; stray whitespace is refused, not removed.
  const domain = rawDomain.toLowerCase();
  if (domain.length > CUSTOM_SERVICE_MAX_DOMAIN_LENGTH) {
    throw new InvalidRequestBodyError(
      `payload.'domain' is longer than ${CUSTOM_SERVICE_MAX_DOMAIN_LENGTH} characters: ${rawDomain}.`,
    );
  }
  if (!CUSTOM_SERVICE_DOMAIN_PATTERN.test(domain)) {
    throw new InvalidRequestBodyError(
      `payload.'domain' is not a bare hostname: expected dot-separated labels of ASCII letters, digits and hyphens `
      + `(no scheme, port, path, underscore or wildcard; non-ASCII names in punycode): ${rawDomain}.`,
    );
  }
  if (domain === GATEWAY_SELF_HOST) {
    throw new InvalidRequestBodyError(`payload.'domain' is the latchkey gateway's own address: ${rawDomain}.`);
  }
  return domain;
}

/**
 * Whether ``host`` is ``domain`` itself, a subdomain of it, or a parent of it
 * with at least two labels.
 *
 * Deliberately strict, and worth knowing the tradeoff. Latchkey's cookie flow
 * anticipates a sign-in that *starts* on another host, so a looser rule would be
 * usable -- but the browser destination is then a domain the dialog never named,
 * and a user who clicks Approve expecting a login page is exactly who should not
 * be sent somewhere unexpected. And for the ``mcp`` flow the token endpoint
 * receives the authorization code, so one run by another party than the
 * authorization endpoint steals the sign-in outright. Keeping every URL with
 * the approved party makes what the dialog says and where the credentials go
 * provably the same.
 *
 * Parents count as the approved party: a service often signs in at the domain
 * it hangs off (``mcp.example.com`` at ``example.com``), and whoever runs the
 * parent delegated the child. The two-label floor keeps a bare top-level
 * domain out. The cost is that a service at ``api.example.com`` whose login
 * lives at ``accounts.example.com`` cannot use the browser flow: the agent
 * must either request ``example.com`` (a broader grant) or request no login at
 * all and let the user paste a token, which still works. Widening to siblings
 * correctly needs a public-suffix list -- "the registrable parent" cannot be
 * had by counting labels, since that would read ``co.uk`` as a shared parent
 * -- so it is left strict rather than approximated. Mirrored by
 * ``_is_related_domain`` in custom_services.py.
 */
function isRelatedDomain(host, domain) {
  if (host === domain || host.endsWith(`.${domain}`)) {
    return true;
  }
  return domain.endsWith(`.${host}`) && host.includes('.');
}

/**
 * Validate the required ``scheme`` of a ``custom-service`` payload. Returns it
 * lower-cased.
 */
function validateCustomServiceScheme(rawScheme) {
  if (typeof rawScheme !== 'string' || !CUSTOM_SERVICE_SCHEMES.has(rawScheme.toLowerCase())) {
    throw new InvalidRequestBodyError(
      `payload.'scheme' is required and must be one of ${[...CUSTOM_SERVICE_SCHEMES].sort().join(', ')}. Got ${JSON.stringify(rawScheme)}.`,
    );
  }
  return rawScheme.toLowerCase();
}

/**
 * Require ``rawUrl`` to be an http or https URL and return it parsed. ``field``
 * names it in messages (``url``, ``flow_params.cookieUrl``). The scheme is the
 * user's business -- the dialog names where the browser will go -- so either
 * is accepted.
 */
function parseCustomServiceHttpUrl(rawUrl, field) {
  if (typeof rawUrl !== 'string' || rawUrl.length === 0) {
    throw new InvalidRequestBodyError(`payload.login.'${field}' is required and must be a non-empty string.`);
  }
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new InvalidRequestBodyError(`payload.login.'${field}' is not a valid URL: ${rawUrl}.`);
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    throw new InvalidRequestBodyError(`payload.login.'${field}' must be an http or https URL. Got ${rawUrl}.`);
  }
  // The desktop reads a filed request with ``_validate_http_url`` in
  // custom_services.py, which refuses the three forms below, and it leaves a
  // request it cannot read out of what it shows. A request filed with one
  // would be kept and never answered.
  if (CUSTOM_SERVICE_URL_REWRITTEN_CHARACTER_PATTERN.test(rawUrl)) {
    throw new InvalidRequestBodyError(`payload.login.'${field}' is not a valid URL: ${rawUrl}.`);
  }
  const authority = CUSTOM_SERVICE_URL_AUTHORITY_PATTERN.exec(rawUrl)?.[1] ?? '';
  if (authority === '') {
    throw new InvalidRequestBodyError(`payload.login.'${field}' must be an http or https URL. Got ${rawUrl}.`);
  }
  if (authority.includes('@')) {
    throw new InvalidRequestBodyError(
      `payload.login.'${field}' must not hold a username or a password. Got ${rawUrl}.`,
    );
  }
  return parsed;
}

/**
 * Require ``rawUrl`` to be an http or https URL on ``domain``, a subdomain or a
 * parent of it. The domain check is what keeps a sign-in, and the credentials
 * it captures, with the party being approved.
 */
function validateCustomServiceUrl(rawUrl, field, domain) {
  const parsed = parseCustomServiceHttpUrl(rawUrl, field);
  if (!isRelatedDomain(parsed.hostname.toLowerCase(), domain)) {
    throw new InvalidRequestBodyError(
      `payload.login.'${field}' must be on ${domain}, a subdomain or a parent domain of it. Got ${rawUrl}.`,
    );
  }
  return rawUrl;
}

// The parameters of each generic login flow, as ``latchkey services register
// --login-flow-params`` takes them (keys included). Each validator checks the
// object against that schema -- an unknown key would be carried silently by
// latchkey -- and keeps every URL in it on the requested domain. Mirrors
// ``validate_login_flow`` in custom_services.py.
function validateCookieCaptureParams(params, domain) {
  ensureNoExtraneousFields('payload.login.flow_params ', ['cookieKeys', 'cookieUrl'], params);
  ensureStringArray('payload.login.flow_params.', 'cookieKeys', params.cookieKeys);
  if (params.cookieKeys.length === 0 || params.cookieKeys.some((key) => key.length === 0)) {
    throw new InvalidRequestBodyError(
      "payload.login.'flow_params.cookieKeys' must name at least one cookie, none empty.",
    );
  }
  if (params.cookieUrl !== undefined) {
    validateCustomServiceUrl(params.cookieUrl, 'flow_params.cookieUrl', domain);
  }
}

// An RFC 7230 header-name token. Mirrored by ``HEADER_NAME_PATTERN`` in
// custom_services.py.
const HEADER_NAME_RE = /^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/;
// Every control character but HTAB, which the field-value grammar allows. A
// header line is one line: a CR or LF after the checked name would carry a
// second header behind it.
const HEADER_CONTROL_CHARACTER_RE = /[\x00-\x08\x0a-\x1f\x7f]/;
const TOKEN_PLACEHOLDER = '{token}';

/**
 * Validate a credential header line -- ``<name>: <anything with {token}>`` on
 * one line -- as latchkey requires it (a header name, a colon, the placeholder
 * after it, no control character but HTAB),
 * plus what the gateway must not let a request set: ``Host``, which would
 * redirect the credential, and the gateway's own ``X-Latchkey-*`` headers.
 * Shared by ``token-capture``'s ``header`` and the custom-service ``header``;
 * ``fieldLabel`` names the field in the refusal. Returns the line as given.
 */
function validateCredentialHeader(header, fieldLabel) {
  if (typeof header !== 'string' || header.length === 0) {
    throw new InvalidRequestBodyError(`${fieldLabel} is required and must be a non-empty string.`);
  }
  const colon = header.indexOf(':');
  const name = colon > 0 ? header.slice(0, colon) : '';
  const rest = header.slice(colon + 1);
  if (!HEADER_NAME_RE.test(name) || !rest.includes(TOKEN_PLACEHOLDER) || HEADER_CONTROL_CHARACTER_RE.test(rest)) {
    throw new InvalidRequestBodyError(
      `${fieldLabel} must be a header line containing '${TOKEN_PLACEHOLDER}', `
      + `such as 'Authorization: Bearer ${TOKEN_PLACEHOLDER}'.`,
    );
  }
  const lowered = name.toLowerCase();
  if (lowered === 'host' || lowered.startsWith('x-latchkey-')) {
    throw new InvalidRequestBodyError(`${fieldLabel} may not set the Host header or an X-Latchkey-* header.`);
  }
  return header;
}

// Mirrored by ``MAX_CREDENTIAL_INSTRUCTIONS_LENGTH`` in custom_services.py.
const MAX_CREDENTIAL_INSTRUCTIONS_LENGTH = 500;

/**
 * Validate the agent's note on where the user finds a custom service's
 * credential: non-blank text the dialog shows as-is, short enough to sit
 * beside the input. Returns it as given.
 */
function validateCredentialInstructions(instructions) {
  if (typeof instructions !== 'string' || instructions.trim().length === 0) {
    throw new InvalidRequestBodyError("payload.'credential_instructions' must be a non-empty string.");
  }
  // Counted in code points, as Python counts them.
  if ([...instructions].length > MAX_CREDENTIAL_INSTRUCTIONS_LENGTH) {
    throw new InvalidRequestBodyError(
      `payload.'credential_instructions' must be at most ${MAX_CREDENTIAL_INSTRUCTIONS_LENGTH} characters.`,
    );
  }
  return instructions;
}

function validateTokenCaptureParams(params, domain) {
  ensureNoExtraneousFields('payload.login.flow_params ', ['tokenUrl', 'tokenField', 'header'], params);
  validateCustomServiceUrl(params.tokenUrl, 'flow_params.tokenUrl', domain);
  ensureNonEmptyString('payload.login.flow_params.', 'tokenField', params.tokenField);
  if (params.header !== undefined) {
    validateCredentialHeader(params.header, "payload.login.'flow_params.header'");
  }
}

/**
 * Require ``rawUrl`` to be on the origin the service is registered under,
 * ``scheme://domain``. Stricter than ``validateCustomServiceUrl``: latchkey
 * only injects a service's credentials into requests that start with its
 * ``baseApiUrl``, which is always the bare origin here, so a URL on a
 * subdomain, the other scheme or an explicit port would register a sign-in
 * whose credentials no request could ever use.
 */
function validateCustomServiceOriginUrl(rawUrl, field, domain, scheme) {
  const parsed = parseCustomServiceHttpUrl(rawUrl, field);
  if (parsed.protocol !== `${scheme}:` || parsed.hostname.toLowerCase() !== domain || parsed.port !== '') {
    throw new InvalidRequestBodyError(
      `payload.login.'${field}' must be on the origin ${scheme}://${domain} itself. Got ${rawUrl}.`,
    );
  }
  return rawUrl;
}

// The OAuth endpoints are not held to the domain here: the desktop checks them
// against the authorization server metadata the MCP endpoint's origin publishes
// at approval time (``mcp_metadata`` in mngr_latchkey), which is what lets a
// server sign in through an authorization server on another domain, and falls
// back to the domain rule only for a server that publishes none. The gateway
// cannot do that walk before the user has even seen the request, so it checks
// the shape and the one thing it can know: that the MCP endpoint, where the
// tokens are used, is the approved origin.
function validateMcpParams(params, domain, scheme) {
  ensureNoExtraneousFields(
    'payload.login.flow_params ',
    ['mcpEndpoint', 'tokenEndpoint', 'registrationEndpoint', 'scopes', 'issuesRefreshTokens'],
    params,
  );
  validateCustomServiceOriginUrl(params.mcpEndpoint, 'flow_params.mcpEndpoint', domain, scheme);
  // What the origin publishes about the sign-in is read at this path behind a
  // well-known prefix, and a path that climbs out of the prefix would have any
  // file on the origin vouch for the sign-in's endpoints.
  const mcpEndpointPath = params.mcpEndpoint.replace(CUSTOM_SERVICE_URL_AUTHORITY_PATTERN, '').split(/[?#]/, 1)[0];
  if (CUSTOM_SERVICE_RESOLVED_PATH_SEGMENT_PATTERN.test(mcpEndpointPath)) {
    throw new InvalidRequestBodyError(
      `payload.login.'flow_params.mcpEndpoint' must not hold a '.' or '..' path segment. Got ${params.mcpEndpoint}.`,
    );
  }
  parseCustomServiceHttpUrl(params.tokenEndpoint, 'flow_params.tokenEndpoint');
  parseCustomServiceHttpUrl(params.registrationEndpoint, 'flow_params.registrationEndpoint');
  if (params.scopes !== undefined) {
    ensureStringArray('payload.login.flow_params.', 'scopes', params.scopes);
    if (params.scopes.some((scope) => scope.length === 0)) {
      throw new InvalidRequestBodyError("payload.login.'flow_params.scopes' must not contain an empty scope.");
    }
  }
  if (params.issuesRefreshTokens !== undefined && typeof params.issuesRefreshTokens !== 'boolean') {
    throw new InvalidRequestBodyError("payload.login.'flow_params.issuesRefreshTokens' must be a boolean.");
  }
}

// Per flow: its parameter validator, and whether its login URL is held to the
// domain here (the capture flows) or verified by the desktop at approval time
// against what the MCP server publishes (``mcp``, see ``validateMcpParams``).
const CUSTOM_SERVICE_LOGIN_FLOWS = new Map([
  ['cookie-capture', { validateParams: validateCookieCaptureParams, isLoginUrlHeldToDomain: true }],
  ['token-capture', { validateParams: validateTokenCaptureParams, isLoginUrlHeldToDomain: true }],
  ['mcp', { validateParams: validateMcpParams, isLoginUrlHeldToDomain: false }],
]);

/**
 * Validate the optional ``login`` object of a ``custom-service`` payload:
 * ``{url, flow, flow_params}``, which are ``latchkey services register``'s
 * ``--login-url``, ``--login-flow`` and ``--login-flow-params``. Returns it in
 * canonical shape, or ``null`` when the service has no browser sign-in.
 *
 * Absent is not the same as needing no credentials: latchkey refuses a request
 * to a registered service with nothing stored, so the user then supplies a
 * token through the dialog's credential form. Present, all three fields are
 * required -- a flow needs a URL and parameters -- and what passes here is
 * registered exactly as sent.
 */
function validateCustomServiceLogin(login, domain, scheme) {
  if (login === undefined || login === null) {
    return null;
  }
  if (typeof login !== 'object' || Array.isArray(login)) {
    throw new InvalidRequestBodyError("payload.'login' must be a JSON object, null, or omitted.");
  }
  ensureNoExtraneousFields('payload.login ', ['url', 'flow', 'flow_params'], login);
  if (typeof login.flow !== 'string' || !CUSTOM_SERVICE_LOGIN_FLOWS.has(login.flow)) {
    throw new InvalidRequestBodyError(
      `payload.login.'flow' is required and must be one of ${[...CUSTOM_SERVICE_LOGIN_FLOWS.keys()].join(', ')}. `
      + `Got ${JSON.stringify(login.flow)}.`,
    );
  }
  const flow = CUSTOM_SERVICE_LOGIN_FLOWS.get(login.flow);
  if (flow.isLoginUrlHeldToDomain) {
    validateCustomServiceUrl(login.url, 'url', domain);
  } else {
    parseCustomServiceHttpUrl(login.url, 'url');
  }
  if (typeof login.flow_params !== 'object' || login.flow_params === null || Array.isArray(login.flow_params)) {
    throw new InvalidRequestBodyError(
      `payload.login.'flow_params' is required for the ${login.flow} login flow and must be a JSON object.`,
    );
  }
  flow.validateParams(login.flow_params, domain, scheme);
  return { url: login.url, flow: login.flow, flow_params: { ...login.flow_params } };
}

/**
 * Validate the payload object for a ``custom-service`` permission request.
 * Returns the canonical payload shape (``{domain, scheme, login, header, credential_instructions}``,
 * plus ``proxy: true`` when the request asked for one).
 *
 * There is deliberately no display-name field. A custom service is labelled by
 * its origin, because that is the one string that cannot misdescribe what the
 * connection reaches -- an agent that could name it could present
 * ``evil-tracker.example`` as "Google Drive". ``ensureNoExtraneousFields``
 * rejects a smuggled one rather than ignoring it.
 */
function validateCustomServicePayload(payload) {
  if (typeof payload !== 'object' || payload === null || Array.isArray(payload)) {
    throw new InvalidRequestBodyError("'payload' must be a JSON object for type 'custom-service'.");
  }
  ensureNoExtraneousFields(
    'payload ',
    ['domain', 'scheme', 'login', 'header', 'credential_instructions', 'proxy'],
    payload,
  );
  const domain = validateCustomServiceDomain(payload.domain);
  const scheme = validateCustomServiceScheme(payload.scheme);
  const login = validateCustomServiceLogin(payload.login, domain, scheme);
  let header = null;
  if (payload.header !== undefined && payload.header !== null) {
    if (login !== null) {
      throw new InvalidRequestBodyError(
        "payload.'header' cannot be combined with 'login': a login flow supplies its own credential shape.",
      );
    }
    header = validateCredentialHeader(payload.header, "payload.'header'");
  }
  let credentialInstructions = null;
  if (payload.credential_instructions !== undefined && payload.credential_instructions !== null) {
    if (login !== null) {
      throw new InvalidRequestBodyError(
        "payload.'credential_instructions' cannot be combined with 'login': a sign-in has nothing to paste.",
      );
    }
    credentialInstructions = validateCredentialInstructions(payload.credential_instructions);
  }
  const canonical = { domain, scheme, login, header, credential_instructions: credentialInstructions };
  if (validateOptionalProxy(payload.proxy)) {
    canonical.proxy = true;
  }
  return canonical;
}

/**
 * Validate the payload object for a ``file-sharing`` permission request.
 * Returns the canonical payload shape (``{path, access}``).
 *
 * ``access`` is required and must be one of the documented modes
 * (``READ`` / ``WRITE``). It is supplied by the agent rather than
 * picked by the user so the agent's stated need is captured at
 * request creation time -- a user who wants to grant something
 * narrower can deny and ask the agent to re-request with a smaller
 * mode (no downgrade-at-approval UI today).
 */
function validateFileSharingPayload(payload) {
  if (typeof payload !== 'object' || payload === null || Array.isArray(payload)) {
    throw new InvalidRequestBodyError("'payload' must be a JSON object for type 'file-sharing'.");
  }
  // ``validateAbsoluteFileSharingPath`` expands a leading ``~`` and
  // returns the canonical absolute path, which we persist in place of
  // the (possibly ``~``-prefixed) input.
  const path = validateAbsoluteFileSharingPath(payload.path);
  ensureNonEmptyString('payload.', 'access', payload.access);
  if (!VALID_FILE_SHARING_ACCESS_MODES.has(payload.access)) {
    throw new InvalidRequestBodyError(
      `payload.'access' must be one of ${[...VALID_FILE_SHARING_ACCESS_MODES]
        .map((name) => `'${name}'`)
        .join(', ')}; got '${payload.access}'.`,
    );
  }
  ensureNoExtraneousFields('payload ', ['path', 'access', 'sync'], payload);
  const canonical = { path, access: payload.access };
  if (payload.sync !== undefined && payload.sync !== null) {
    canonical.sync = validateFileSharingSync(payload.sync);
  }
  return canonical;
}

/**
 * Validate the optional ``sync`` object of a ``file-sharing`` payload and
 * return its canonical shape, ``{conflict}``, with the default filled in.
 *
 * ``conflict`` is accepted whatever the access mode. It only matters to a
 * two-way sync, which only a ``WRITE`` grant produces, but the user can widen
 * the access later and the choice is then already recorded; refusing it on a
 * ``READ`` request would fail an agent for naming a setting the desktop
 * simply ignores.
 */
function validateFileSharingSync(sync) {
  if (typeof sync !== 'object' || Array.isArray(sync)) {
    throw new InvalidRequestBodyError("payload.'sync' must be a JSON object when present.");
  }
  ensureNoExtraneousFields('payload.sync ', ['conflict'], sync);
  const conflict = sync.conflict === undefined ? FILE_SHARING_SYNC_CONFLICT_DEFAULT : sync.conflict;
  if (!VALID_FILE_SHARING_SYNC_CONFLICTS.has(conflict)) {
    throw new InvalidRequestBodyError(
      `payload.sync.'conflict' must be one of ${[...VALID_FILE_SHARING_SYNC_CONFLICTS]
        .map((name) => `'${name}'`)
        .join(', ')}; got '${conflict}'.`,
    );
  }
  return { conflict };
}

/**
 * Validate the payload for an ``accounts`` permission request. The accounts read
 * grant is all-or-nothing with no parameters, so the payload must be an empty
 * JSON object; any field is rejected. A parameter-free payload is also what keeps
 * the persisted-request payload shape distinct from the other request types on
 * the Python side.
 */
function validateAccountsPayload(payload) {
  if (typeof payload !== 'object' || payload === null || Array.isArray(payload)) {
    throw new InvalidRequestBodyError("'payload' must be a JSON object for type 'accounts'.");
  }
  ensureNoExtraneousFields('payload ', [], payload);
  return {};
}

/**
 * Whether ``program`` is something a remote-execution grant may name: a bare
 * name the desktop resolves on the user's PATH, or a ``~``-rooted or absolute
 * path. A relative path, surrounding whitespace, or a control character is not.
 */
function isValidRemoteExecutionProgram(program) {
  if (typeof program !== 'string' || program.length === 0) return false;
  if (program.length > REMOTE_EXECUTION_PROGRAM_MAX_LENGTH) return false;
  if (program !== program.trim()) return false;
  if (!REMOTE_EXECUTION_PROGRAM_PATTERN.test(program)) return false;
  return !program.includes('/') || program.startsWith('/') || program.startsWith('~/');
}

/**
 * Validate the payload for a ``remote-execution`` permission request: ``{}``
 * for any command on the desktop this gateway runs on, or ``{program}`` for
 * one program there. Any other field is rejected.
 */
function validateRemoteExecutionPayload(payload) {
  if (typeof payload !== 'object' || payload === null || Array.isArray(payload)) {
    throw new InvalidRequestBodyError("'payload' must be a JSON object for type 'remote-execution'.");
  }
  ensureNoExtraneousFields('payload ', ['program'], payload);
  if (payload.program === undefined || payload.program === null) {
    return {};
  }
  if (!isValidRemoteExecutionProgram(payload.program)) {
    throw new InvalidRequestBodyError(
      "payload.'program' must be a bare program name or a path starting with '/' or '~/', "
      + `at most ${REMOTE_EXECUTION_PROGRAM_MAX_LENGTH} characters, without surrounding whitespace `
      + 'or control characters.',
    );
  }
  return { program: payload.program };
}

/**
 * Validate a ``{permissions, target_workspace_id}`` object for a ``workspace``
 * request, shared by the create payload and the approve override body.
 *
 * ``permissions`` is a non-empty array of ``minds-workspaces`` verb names
 * (each validated against the catalog's verb set). ``target_workspace_id``
 * is the workspace the targeted verbs (the catalog's ``targeted`` kind) act
 * on; it is optional -- absent or ``null`` denotes a request that only
 * concerns the non-targeted verbs (read / create) or, on approval, an
 * "all workspaces" grant. When present it must be a valid agent id.
 *
 * ``objectLabel``, ``fieldPrefix``, and ``extraneousLabel`` shape the error
 * messages so a create-payload problem reads as ``payload.'permissions'...``
 * and an approve-override problem as ``approve body 'permissions'...``.
 */
function validateWorkspaceVerbsAndTarget(obj, objectLabel, fieldPrefix, extraneousLabel) {
  if (typeof obj !== 'object' || obj === null || Array.isArray(obj)) {
    throw new InvalidRequestBodyError(`${objectLabel} must be a JSON object.`);
  }
  ensureStringArray(fieldPrefix, 'permissions', obj.permissions);
  if (obj.permissions.length === 0) {
    throw new InvalidRequestBodyError(`${fieldPrefix}'permissions' must list at least one verb.`);
  }
  const unknown = obj.permissions.filter((permission) => !VALID_WORKSPACE_VERBS.has(permission));
  if (unknown.length > 0) {
    throw new InvalidRequestBodyError(
      `${fieldPrefix}'permissions' contains unknown minds-workspaces verb(s): ${unknown
        .map((name) => `'${name}'`)
        .join(', ')}.`,
    );
  }
  // ``target_workspace_id`` is optional. Absent or an explicit JSON ``null``
  // both normalize to ``null`` (no specific target).
  let targetWorkspaceId = null;
  if (obj.target_workspace_id !== undefined && obj.target_workspace_id !== null) {
    if (typeof obj.target_workspace_id !== 'string' || obj.target_workspace_id.length === 0) {
      throw new InvalidRequestBodyError(
        `${fieldPrefix}'target_workspace_id' must be a non-empty string, null, or omitted.`,
      );
    }
    if (!VALID_AGENT_ID_PATTERN.test(obj.target_workspace_id)) {
      throw new InvalidRequestBodyError(
        `${fieldPrefix}'target_workspace_id' must be a valid workspace (agent) id; got `
        + `'${obj.target_workspace_id}'.`,
      );
    }
    targetWorkspaceId = obj.target_workspace_id;
  }
  ensureNoExtraneousFields(extraneousLabel, ['permissions', 'target_workspace_id'], obj);
  return { permissions: [...obj.permissions], target_workspace_id: targetWorkspaceId };
}

/**
 * Validate the payload object for a ``workspace`` permission request.
 * Returns the canonical payload shape (``{permissions, target_workspace_id}``).
 */
function validateWorkspacePayload(payload) {
  return validateWorkspaceVerbsAndTarget(payload, "'payload'", 'payload.', 'payload ');
}

/**
 * Parse the POST /permission-requests body. The body must contain
 * ``agent_id``, ``rationale``, ``type``, and ``payload``; the payload
 * shape depends on the request type. ``request_id`` and ``target`` are
 * optional (see the header comment and ``resolveTarget``); any other
 * top-level field (``effect`` in particular) is rejected so the server
 * side stays the single source of truth on what the approval would do.
 */
async function parsePermissionRequestBody(request) {
  const raw = await readRequestBody(request);
  if (raw.trim().length === 0) {
    throw new InvalidRequestBodyError('expected a JSON object, got empty body.');
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new InvalidRequestBodyError(`not valid JSON: ${message}`);
  }
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new InvalidRequestBodyError('expected a JSON object.');
  }
  ensureNonEmptyString('', 'agent_id', parsed.agent_id);
  // Reject a malformed agent_id at the gateway (the agent's tool call) rather
  // than persist it and let the consumer's ``AgentId(...)`` parse raise later --
  // an uncaught raise there killed the permission-requests consumer thread.
  if (!VALID_AGENT_ID_PATTERN.test(parsed.agent_id)) {
    throw new InvalidRequestBodyError(
      `'agent_id' must be a valid agent id ('agent-' followed by 32 hex characters); got '${parsed.agent_id}'.`,
    );
  }
  ensureNonEmptyString('', 'rationale', parsed.rationale);
  ensureNonEmptyString('', 'type', parsed.type);
  if (!VALID_REQUEST_TYPES.has(parsed.type)) {
    throw new InvalidRequestBodyError(
      `field 'type' must be one of ${[...VALID_REQUEST_TYPES].map((name) => `'${name}'`).join(', ')}; got '${parsed.type}'.`,
    );
  }
  if (parsed.payload === undefined) {
    throw new InvalidRequestBodyError("field 'payload' is required.");
  }
  // ``target`` names the permissions.json the approved effect is written into.
  // Optional, and only the desktop client may set it (see ``resolveTarget``);
  // everyone else gets their own file, which is what the context already says.
  if (parsed.target !== undefined) {
    ensureNonEmptyString('', 'target', parsed.target);
    if (!parsed.target.startsWith('/')) {
      throw new InvalidRequestBodyError(`field 'target' must be an absolute path; got '${parsed.target}'.`);
    }
  }
  if (parsed.request_id !== undefined) {
    validateRequestId(parsed.request_id);
  }
  ensureNoExtraneousFields('', ['agent_id', 'rationale', 'type', 'payload', 'target', 'request_id'], parsed);
  let payload;
  switch (parsed.type) {
    case REQUEST_TYPE_PREDEFINED:
      payload = validatePredefinedPayload(parsed.payload);
      break;
    case REQUEST_TYPE_FILE_SHARING:
      payload = validateFileSharingPayload(parsed.payload);
      break;
    case REQUEST_TYPE_WORKSPACE:
      payload = validateWorkspacePayload(parsed.payload);
      break;
    case REQUEST_TYPE_ACCOUNTS:
      payload = validateAccountsPayload(parsed.payload);
      break;
    case REQUEST_TYPE_CUSTOM_SERVICE:
      payload = validateCustomServicePayload(parsed.payload);
      break;
    case REQUEST_TYPE_REMOTE_EXECUTION:
      payload = validateRemoteExecutionPayload(parsed.payload);
      break;
    default:
      // Unreachable because VALID_REQUEST_TYPES has already gated the
      // value; the default branch satisfies linting.
      throw new InvalidRequestBodyError(`unhandled request type '${parsed.type}'.`);
  }
  return {
    agent_id: parsed.agent_id,
    rationale: parsed.rationale,
    type: parsed.type,
    payload,
    target: parsed.target,
    request_id: parsed.request_id,
  };
}

/**
 * Compute the ``effect`` (the patch that approving the request will
 * splice into the target permissions.json). ``predefined`` requests
 * grant one signed-in account of a service, so the effect carries both
 * the account-scoped rule and the generated schema that gates the
 * built-in scope (slack-api, github-rest-api, ...) on that account --
 * or, when the request names no account yet, nothing at all (an empty
 * effect a bare ``/approve`` applies as a no-op; the account has to
 * come from the approve override body). ``file-sharing`` requests
 * need a custom per-path permission schema because the proxy-mediated
 * endpoint isn't in detent's built-in catalog -- that single schema
 * goes in ``effect.schemas``. The scope it activates under is the
 * pre-existing ``latchkey-self`` scope from the agent baseline, so
 * the effect does *not* emit a scope schema of its own; only
 * ``effect.rules`` carries the grant that wires the new permission
 * onto that scope.
 */
function computeEffect(type, payload) {
  switch (type) {
    case REQUEST_TYPE_PREDEFINED:
      return computePredefinedEffect(payload.scope, payload.permissions, payload.account);
    case REQUEST_TYPE_FILE_SHARING:
      return computeFileSharingEffect(requireLocalDeviceId(), payload.path, payload.access);
    case REQUEST_TYPE_WORKSPACE:
      return computeWorkspaceEffect(payload.permissions, payload.target_workspace_id);
    case REQUEST_TYPE_ACCOUNTS:
      return computeAccountsEffect();
    case REQUEST_TYPE_CUSTOM_SERVICE:
      // Nothing is ever applied through this extension: the account to gate
      // the rule on does not exist until the desktop's sign-in produces it,
      // and the desktop then writes the grant through ``/permissions/rules``.
      // The empty effect means a bare approve only drops the record.
      return {};
    case REQUEST_TYPE_REMOTE_EXECUTION:
      return computeRemoteExecutionEffect(requireLocalDeviceId(), payload.program ?? null);
    default:
      // Already validated by parsePermissionRequestBody; this branch
      // exists only to satisfy the type system / linters.
      throw new InvalidRequestBodyError(`unhandled request type '${type}'.`);
  }
}

/**
 * Compute the ``effect`` for a ``predefined`` request: the account-scoped
 * rule plus the generated schema that backs its key.
 *
 * ``account`` is ``null`` when nobody has picked an account yet, in which
 * case there is nothing to grant and the effect is empty: approving such a
 * request without naming an account in the override body applies no change
 * (rather than silently granting every account of the service).
 */
function computePredefinedEffect(scope, permissions, account) {
  if (account === null) {
    return {};
  }
  const ruleKey = accountScopeKey(scope, account);
  return {
    schemas: { [ruleKey]: buildAccountScopeSchema(scope, account) },
    rules: [{ [ruleKey]: [...permissions] }],
  };
}

/**
 * Derive a stable, human-readable schema name for a file-sharing
 * permission targeted at ``filePath`` on desktop ``deviceId`` at the named
 * ``access`` mode.
 *
 * The name has the shape
 * ``minds-file-server-<access_lower>-<deviceId>:<filePath>`` (e.g.
 * ``minds-file-server-read-host-abc:/abs/path/to/file.txt``). Keep in sync with
 * ``file_sharing_permission_name`` in ``imbue/mngr_latchkey/file_sharing.py``,
 * which reads these names back. The shape means:
 *
 *  * grants for the same path on different desktops are different schemas;
 *
 *  * read and write grants for the same path are *different* schemas
 *    -- both can coexist in a user's permissions.json, and a
 *    later write grant does not silently replace an earlier read
 *    grant (or vice versa);
 *  * the schema name is human-readable -- both the access mode and
 *    the full file path appear in plaintext, which makes
 *    permissions.json easy to audit by eye;
 *  * the per-mode-per-path mapping is deterministic *and* injective
 *    (the path is embedded verbatim, so distinct paths cannot
 *    collide), so idempotent re-approval of the same (path, access)
 *    pair merges cleanly through the schema-by-name merge in the
 *    approve handler.
 *
 * The schema name is only ever used as a JSON object key / string
 * value inside permissions.json, so it has no filename-safety or
 * length constraints beyond what JSON itself allows. ``filePath``
 * has already been validated by ``validateAbsoluteFileSharingPath``
 * to start with ``/`` and to be traversal-free, and a device id never
 * contains a ``:``, so the first ``:`` after the access mode is where the
 * device id ends and the path begins.
 */
function fileSharingPermissionSchemaName(deviceId, filePath, access) {
  if (!VALID_FILE_SHARING_ACCESS_MODES.has(access)) {
    throw new InvalidRequestBodyError(`unhandled file-sharing access mode '${access}'.`);
  }
  return `${FILE_SHARING_PERMISSION_PREFIX}${access.toLowerCase()}-${deviceId}:${filePath}`;
}

/**
 * Escape a literal string for safe inclusion in a JavaScript regular
 * expression. Used to embed the WebDAV URL prefix into the per-file
 * permission schema's ``pattern`` without letting a literal ``.`` in
 * the file path (e.g. ``data.txt``) broaden the match.
 */
function escapeForRegex(literal) {
  return literal.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/**
 * Build the JSON-Schema ``pattern`` for the per-file permission's
 * ``path`` property. Granting access to ``<base>`` (the WebDAV URL
 * for the shared file or directory) admits:
 *
 *   * ``<base>`` itself,
 *   * ``<base>/`` (the same resource with a trailing slash, which
 *     WebDAV clients commonly emit when treating the target as a
 *     collection), and
 *   * ``<base>/<sub-path>``: any resource nested below the shared
 *     one, so a grant on a directory transitively covers every file
 *     and sub-directory inside it.
 *
 * We deliberately do not try to reject ``..`` segments in the regex
 * itself: the gateway feeds the permission check a ``Request`` built
 * from a WHATWG URL, and the WHATWG URL parser collapses both literal
 * ``..`` and percent-encoded ``%2e%2e`` segments out of ``pathname``
 * before detent ever runs this pattern. By the time we see the path,
 * ``<base>/foo/../bar`` has already been normalised to
 * ``<base>/bar`` (and ``<base>/..`` to the parent of ``<base>``,
 * which doesn't start with ``<base>`` and so doesn't match anyway).
 * That makes the literal ``..``-stripping job belong upstream of the
 * permission check, not in this regex.
 *
 * The leading ``/`` anchors the sub-path: a path like ``<base>foo``
 * (no separator) does not match, so the grant cannot be used to
 * access a sibling whose path happens to share a prefix with the
 * granted resource.
 */
function fileSharingPermissionPathPattern(fileWebdavPath) {
  return `^${escapeForRegex(fileWebdavPath)}(/.*)?$`;
}

/**
 * Normalize ``urlPath`` exactly the way the WHATWG URL parser
 * normalizes an incoming request's ``pathname``, so a per-file
 * permission pattern built from an on-disk path matches the path
 * detent actually checks at request time.
 *
 * The gateway feeds the permission check a ``Request`` built from a
 * WHATWG URL, and detent matches the per-file schema's ``pattern``
 * against ``URL.pathname``. That pathname is percent-encoded by the
 * URL parser's path-percent-encode set: a space becomes ``%20``, each
 * non-ASCII byte its UTF-8 ``%XX`` sequence, and characters like
 * ``#``/``?`` (which would otherwise start the fragment/query) their
 * encoded forms -- while ``/`` separators, ``+``/``:``/``@`` and
 * already-encoded ``%XX`` triplets are left untouched. If we embedded
 * the raw on-disk path (with a literal space, accented letter, etc.)
 * into the regex, the encoded request pathname (``...%20...``) would
 * never match it -- which is exactly the bug a path containing a space
 * (e.g. an agent-requested or user-selected directory) used to hit.
 *
 * Assigning to ``URL.pathname`` applies precisely that path-percent-
 * encode set without truncating on ``#``/``?``, and -- verified against
 * the full-URL parse detent performs -- reproduces the identical
 * canonical pathname (including dot-segment collapsing). We use the
 * same ``placeholder.invalid`` origin the route parser uses for
 * symmetry.
 */
function normalizeWebdavUrlPath(urlPath) {
  const url = new URL('http://placeholder.invalid');
  url.pathname = urlPath;
  return url.pathname;
}

function computeFileSharingEffect(deviceId, filePath, access) {
  const permissionSchemaName = fileSharingPermissionSchemaName(deviceId, filePath, access);
  // WebDAV serves the on-disk path directly under the desktop's own mount,
  // so the permission's URL path is the prefix + the device id + the
  // absolute file path.
  // ``validateAbsoluteFileSharingPath`` has already guaranteed that
  // ``filePath`` starts with ``/`` and is traversal-free. We normalize
  // the combined path the same way the WHATWG URL parser normalizes the
  // incoming request's pathname so the regex matches even when the path
  // has characters the parser percent-encodes (spaces, non-ASCII, ...).
  const fileWebdavPath = normalizeWebdavUrlPath(`${FILE_SHARING_PROXY_PATH_PREFIX}/${deviceId}${filePath}`);
  return {
    schemas: {
      [permissionSchemaName]: {
        properties: {
          method: { enum: allowedMethodsForAccess(access) },
          path: {
            type: 'string',
            pattern: fileSharingPermissionPathPattern(fileWebdavPath),
          },
        },
        required: ['method', 'path'],
      },
    },
    // The rule attaches the new per-file permission to the
    // pre-existing ``latchkey-self`` scope from the agent baseline
    // (defined in ``agent_setup.py``). We deliberately do not mint a
    // scope schema here -- the baseline already declares one that
    // matches any request with ``domain == latchkey-self.invalid``,
    // and the merge logic in ``handleApproveRequest`` unions the new
    // permission name into that scope's existing permission list.
    rules: [{ [FILE_SHARING_SCOPE_NAME]: [permissionSchemaName] }],
  };
}

/**
 * Compute the ``effect`` for an ``accounts`` request: a single fixed permission
 * (``minds-accounts-read``) matching ``GET`` on the accounts list endpoint,
 * attached to the pre-existing ``latchkey-self`` scope. Like file-sharing, no
 * scope schema is minted (the baseline already declares ``latchkey-self``); the
 * merge in ``handleApproveRequest`` unions the permission name into that scope.
 * Unlike file-sharing, the path is fixed and there is no access mode, so the
 * effect takes no arguments.
 */
function computeAccountsEffect() {
  return {
    schemas: {
      [ACCOUNTS_PERMISSION_NAME]: {
        properties: {
          method: { const: 'GET' },
          path: { type: 'string', pattern: `^${ACCOUNTS_PROXY_PATH_PREFIX}(/|$)` },
        },
        required: ['method', 'path'],
      },
    },
    rules: [{ [ACCOUNTS_SCOPE_NAME]: [ACCOUNTS_PERMISSION_NAME] }],
  };
}

/**
 * Compute the ``effect`` for a ``remote-execution`` request: one permission
 * named for this desktop (and, with ``program``, for that one program),
 * matching ``POST`` on exactly this desktop's remote-execution route, attached
 * to the pre-existing ``latchkey-self`` scope. The path is a ``const`` rather
 * than a pattern so the grant can never widen to a sibling route or to another
 * desktop's. A program grant additionally requires the URL's ``program`` query
 * parameter to be exactly the program: detent exposes the query string as
 * ``queryParams`` (decoded, so the client may percent-encode it any standard
 * way), and the gateway sees it even though it never reads the body.
 */
function computeRemoteExecutionEffect(deviceId, program) {
  const permissionName = program === null
    ? `${REMOTE_EXECUTION_PERMISSION_PREFIX}${deviceId}`
    : `${REMOTE_EXECUTION_PERMISSION_PREFIX}${deviceId}${REMOTE_EXECUTION_PROGRAM_SEPARATOR}${program}`;
  const properties = {
    method: { const: 'POST' },
    path: { const: `${REMOTE_EXECUTION_PROXY_PATH_PREFIX}/${deviceId}` },
  };
  const required = ['method', 'path'];
  if (program !== null) {
    properties.queryParams = {
      type: 'object',
      properties: { [REMOTE_EXECUTION_PROGRAM_QUERY_PARAMETER]: { const: program } },
      required: [REMOTE_EXECUTION_PROGRAM_QUERY_PARAMETER],
    };
    required.push('queryParams');
  }
  return {
    schemas: { [permissionName]: { properties, required } },
    rules: [{ [REMOTE_EXECUTION_SCOPE_NAME]: [permissionName] }],
  };
}

/**
 * Build the JSON-Schema ``method`` property for a verb. A single method string
 * becomes ``{const: <method>}``; an array of methods becomes ``{enum: [...]}``
 * so a verb that matches more than one HTTP method admits any of them.
 */
function workspaceMethodSchema(method) {
  return Array.isArray(method) ? { enum: [...method] } : { const: method };
}

/**
 * Build a targeted verb's permission schema for one id segment. ``idSegment``
 * is either the ``[^/]+`` wildcard (an "all workspaces" grant) or a single
 * regex-escaped workspace id (a "selected" grant).
 */
function workspaceTargetedVerbSchema(def, idSegment) {
  return {
    properties: {
      method: workspaceMethodSchema(def.method),
      path: {
        type: 'string',
        pattern: `^${MINDS_WORKSPACES_PATH_PREFIX}/${idSegment}${def.suffix}`,
      },
    },
    required: ['method', 'path'],
  };
}

/**
 * Build the path schema for a non-targeted verb from its ``kind``: ``tree``
 * (read) matches any path under the workspaces tree; ``collection`` (create)
 * is the exact collection root.
 */
function workspaceNonTargetedPathSchema(def) {
  if (def.kind === 'collection') {
    return { const: MINDS_WORKSPACES_PATH_PREFIX };
  }
  // ``tree`` (and any future non-targeted kind) matches the whole workspaces
  // subtree via the scope pattern.
  return { type: 'string', pattern: MINDS_WORKSPACES_SCOPE_PATTERN };
}

/**
 * Build a non-targeted verb's permission schema (read / create).
 */
function workspaceNonTargetedVerbSchema(def) {
  return {
    properties: {
      method: workspaceMethodSchema(def.method),
      path: workspaceNonTargetedPathSchema(def),
    },
    required: ['method', 'path'],
  };
}

/**
 * Compute the ``effect`` for a ``workspace`` request: a self-contained patch
 * (the per-verb permission schemas + a grant rule attaching those permissions
 * to the ``latchkey-self`` scope) that approving the request splices into the
 * target permissions.json, exactly like the file-sharing effect.
 *
 * For each requested verb:
 *  * non-targeted verbs (read / create) emit a broad schema keyed by the verb
 *    name;
 *  * targeted verbs (the catalog's ``targeted`` kind) emit, when
 *    ``targetWorkspaceId`` is ``null`` (an "all workspaces" grant), a broad
 *    schema keyed by the verb name; otherwise a per-target schema keyed
 *    ``<verb>-<target_id>`` whose path pins the single workspace id.
 *
 * Each new selected target is a distinct, uniquely-named schema, so the
 * approve handler's schema-by-name merge accumulates targets without an
 * ``anyOf`` (re-approving the same target is an idempotent overwrite). No scope
 * schema is emitted: the verbs attach to the domain-only ``latchkey-self`` scope
 * the agent baseline already declares (like file-sharing and accounts), so a
 * host file that has never seen a workspace grant gets the permissions unioned
 * onto that scope with the first grant -- no scope schema, no rule ordering, and
 * no baseline entry required.
 */
function computeWorkspaceEffect(permissions, targetWorkspaceId) {
  const schemas = {};
  const grantedNames = [];
  for (const verb of permissions) {
    const def = WORKSPACE_VERB_DEFS[verb];
    if (def === undefined) {
      // Already validated upstream; defensive only.
      throw new InvalidRequestBodyError(`unknown minds-workspaces verb '${verb}'.`);
    }
    if (!def.isTargeted) {
      schemas[verb] = workspaceNonTargetedVerbSchema(def);
      grantedNames.push(verb);
    } else if (targetWorkspaceId === null) {
      schemas[verb] = workspaceTargetedVerbSchema(def, MINDS_WORKSPACES_ANY_SEGMENT);
      grantedNames.push(verb);
    } else {
      const name = `${verb}-${targetWorkspaceId}`;
      schemas[name] = workspaceTargetedVerbSchema(def, escapeForRegex(targetWorkspaceId));
      grantedNames.push(name);
    }
  }
  return {
    schemas,
    rules: [{ [WORKSPACE_GRANT_SCOPE_NAME]: grantedNames }],
  };
}

function ensureDirectory(directory) {
  if (!existsSync(directory)) {
    mkdirSync(directory, { recursive: true, mode: 0o700 });
  }
}

/**
 * Atomic write helper. Two callers: writing a pending-request file
 * under our own ``permission_requests/v3`` directory (mode 0600) and
 * writing the target permissions.json on approval (preserves existing
 * mode if any). ``mode`` is the unix mode for the *temp* file.
 *
 * If ``filePath`` is an existing symlink, the atomic rename targets
 * the symlink's realpath rather than the link itself. ``rename(2)``
 * operates on the link, not its target, so writing to the link path
 * directly would replace the symlink with a regular file -- breaking
 * the per-agent opaque symlinks that ``mngr latchkey link-permissions``
 * swings into the canonical host permissions file. Resolving the link
 * up front means the swap lands on the underlying file and the
 * symlink stays in place.
 */
function writeJsonFileAtomic(filePath, value, mode) {
  const destinationPath = resolveSymlinkTargetForWrite(filePath);
  const directory = dirname(destinationPath);
  ensureDirectory(directory);
  const tempPath = join(
    directory,
    `.tmp.permission-request.${randomBytes(6).toString('hex')}`,
  );
  const serialized = `${JSON.stringify(value, null, 2)}\n`;
  try {
    writeFileSync(tempPath, serialized, { encoding: 'utf-8', mode });
    renameSync(tempPath, destinationPath);
  } catch (error) {
    try {
      unlinkSync(tempPath);
    } catch {
      // best-effort cleanup
    }
    const message = error instanceof Error ? error.message : String(error);
    throw new PermissionRequestsExtensionError(
      500,
      `Failed to write ${filePath}: ${message}`,
    );
  }
}

/**
 * If ``filePath`` exists and is a symlink, return its realpath; if it
 * does not exist or is a regular file, return ``filePath`` unchanged.
 * Any other error (e.g. EACCES on ``lstat``) surfaces as a 500 so we
 * don't silently fall back to clobbering the link.
 */
function resolveSymlinkTargetForWrite(filePath) {
  let stat;
  try {
    stat = lstatSync(filePath);
  } catch (error) {
    if (error && error.code === 'ENOENT') {
      return filePath;
    }
    const message = error instanceof Error ? error.message : String(error);
    throw new PermissionRequestsExtensionError(
      500,
      `Failed to stat ${filePath}: ${message}`,
    );
  }
  if (!stat.isSymbolicLink()) {
    return filePath;
  }
  try {
    return realpathSync(filePath);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new PermissionRequestsExtensionError(
      500,
      `Failed to resolve symlink ${filePath}: ${message}`,
    );
  }
}

/**
 * Validate the persisted shape of a single permission-request record.
 * Returns the parsed JSON object if it conforms, otherwise ``null`` so
 * the caller can skip stray non-conforming files in the directory.
 */
function validatePersistedRequest(parsed) {
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    return null;
  }
  for (const field of ['request_id', 'agent_id', 'rationale', 'request_type', 'target']) {
    if (typeof parsed[field] !== 'string' || parsed[field].length === 0) {
      return null;
    }
  }
  if (!VALID_REQUEST_TYPES.has(parsed.request_type)) {
    return null;
  }
  if (typeof parsed.payload !== 'object' || parsed.payload === null || Array.isArray(parsed.payload)) {
    return null;
  }
  if (typeof parsed.effect !== 'object' || parsed.effect === null || Array.isArray(parsed.effect)) {
    return null;
  }
  return parsed;
}

/**
 * Read a single permission-request file. Returns ``null`` when the file
 * is unreadable or its contents do not match the expected shape, so a
 * stray non-JSON file in the directory cannot break listing.
 */
function readRequestFile(filePath) {
  let raw;
  try {
    raw = readFileSync(filePath, 'utf-8');
  } catch {
    return null;
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  return validatePersistedRequest(parsed);
}

function listPermissionRequests() {
  const directory = resolvePermissionRequestsDirectory();
  if (!existsSync(directory)) {
    return [];
  }
  const fileNames = readdirSync(directory, { withFileTypes: true })
    .filter((entry) => entry.isFile())
    .filter((entry) => entry.name.endsWith(REQUEST_FILE_SUFFIX))
    .filter((entry) => !entry.name.startsWith('.'))
    .map((entry) => entry.name)
    .sort();
  const result = [];
  for (const fileName of fileNames) {
    const value = readRequestFile(join(directory, fileName));
    if (value !== null) {
      result.push(value);
    }
  }
  return result;
}

function decodeRequestIdSegment(rawSegment) {
  try {
    return decodeURIComponent(rawSegment);
  } catch {
    return rawSegment;
  }
}

function parseRequestUrl(requestUrl) {
  // The request URL is path-and-query only, so use a placeholder origin to
  // make WHATWG URL parsing happy.
  return new URL(requestUrl ?? '', 'http://placeholder.invalid');
}

function parseRoute(requestUrl) {
  const pathOnly = parseRequestUrl(requestUrl).pathname;
  if (pathOnly === COLLECTION_PATH || pathOnly === `${COLLECTION_PATH}/`) {
    return { kind: 'collection' };
  }
  // The approve prefix is a longer match than ITEM_PATH_PREFIX, so we
  // check it first to avoid an "approve" item-id ever shadowing the
  // approve route. (``validateRequestId`` would reject ``approve``
  // anyway, but checking order matters when the prefixes overlap.)
  if (pathOnly.startsWith(APPROVE_PATH_PREFIX)) {
    const remainder = pathOnly.slice(APPROVE_PATH_PREFIX.length);
    if (remainder.length === 0 || remainder.includes('/')) {
      return { kind: 'unhandled' };
    }
    return { kind: 'approve', requestIdFromPath: decodeRequestIdSegment(remainder) };
  }
  if (pathOnly.startsWith(ITEM_PATH_PREFIX)) {
    const remainder = pathOnly.slice(ITEM_PATH_PREFIX.length);
    if (remainder.length === 0 || remainder.includes('/')) {
      return { kind: 'unhandled' };
    }
    return { kind: 'item', requestIdFromPath: decodeRequestIdSegment(remainder) };
  }
  return { kind: 'unhandled' };
}

function parseBooleanQueryParam(rawValue) {
  if (rawValue === null || rawValue === undefined) return false;
  const normalized = rawValue.toLowerCase();
  return normalized === '1' || normalized === 'true' || normalized === 'yes';
}

function sendJson(response, statusCode, payload) {
  const body = `${JSON.stringify(payload, null, 2)}\n`;
  response.writeHead(statusCode, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(body, 'utf-8'),
  });
  response.end(body);
}

function sendError(response, statusCode, message) {
  sendJson(response, statusCode, { error: message });
}

function writeJsonLine(response, value) {
  response.write(`${JSON.stringify(value)}\n`);
}

/**
 * In-process subscribers that get invoked synchronously after each
 * successful POST to /permission-requests, and after each request stops
 * being pending through this extension. Each follow-stream adds itself
 * to this set on connect and removes itself on disconnect.
 */
const streamEventListeners = new Set();

/**
 * Cleanup callbacks for every active follow stream. The ``stop`` lifecycle
 * hook iterates this set to terminate streams promptly on gateway
 * shutdown.
 */
const activeFollowStreamCleanups = new Set();

function subscribeToStreamEvents(listener) {
  streamEventListeners.add(listener);
  return () => {
    streamEventListeners.delete(listener);
  };
}

function notifyStreamEvent(value) {
  for (const listener of streamEventListeners) {
    try {
      listener(value);
    } catch {
      // A misbehaving listener must not break the handler or other
      // listeners.
    }
  }
}

function notifyRequestDeleted(requestId) {
  notifyStreamEvent({ event: STREAM_EVENT_DELETED, request_id: requestId });
}

/**
 * Stream permission requests until the client disconnects.
 */
function streamPermissionRequests(request, response) {
  response.writeHead(200, { 'Content-Type': 'application/x-ndjson; charset=utf-8' });
  response.flushHeaders();

  const unsubscribe = subscribeToStreamEvents((value) => {
    writeJsonLine(response, value);
  });
  for (const value of listPermissionRequests()) {
    writeJsonLine(response, value);
  }

  return new Promise((resolve) => {
    let cleanedUp = false;
    const cleanup = () => {
      if (cleanedUp) return;
      cleanedUp = true;
      activeFollowStreamCleanups.delete(cleanup);
      unsubscribe();
      if (!response.writableEnded) {
        response.end();
      }
      resolve();
    };
    activeFollowStreamCleanups.add(cleanup);
    request.on('close', cleanup);
  });
}

/**
 * Gateway lifecycle hook: end every active follow stream so the gateway
 * can shut down promptly.
 */
export function stop() {
  for (const cleanup of [...activeFollowStreamCleanups]) {
    cleanup();
  }
}

/**
 * Generate a server-side request_id. We use a UUIDv4 hex so the result
 * is filename-safe under VALID_REQUEST_ID_PATTERN and trivially unique
 * across concurrent POSTs.
 */
function generateRequestId() {
  return randomUUID().replace(/-/g, '');
}

/**
 * Resolve and validate the ``permissionsConfigPath`` carried on the
 * extension context. The gateway always sets it to an absolute path,
 * but we double-check the shape so a misconfigured context surfaces as
 * a 500 rather than a confusing write failure later on.
 */
/**
 * The desktop client's own permissions file. It is the one caller allowed to
 * file a request against *another* file (see ``resolveTarget``): it is the
 * program the user drives, and it already administers every one of these
 * files. An agent's context names its own workspace's file and so never
 * matches, which is what stops one workspace granting itself access through
 * another's.
 */
function adminPermissionsPath() {
  return join(resolveLatchkeyDirectory(), 'mngr_latchkey', ADMIN_PERMISSIONS_FILE);
}

/**
 * Where an approved request's effect will be written.
 *
 * Normally the caller's own permissions file, which is what an agent asking
 * for something means. The desktop client asks on a *workspace's* behalf --
 * the user shared a path from its UI -- so it may name the file explicitly;
 * it must be absolute, and only the desktop client may do it.
 */
function resolveTarget(context, requestedTarget) {
  const callerTarget = requireTargetFromContext(context);
  if (requestedTarget === undefined) {
    return callerTarget;
  }
  if (resolve(callerTarget) !== resolve(adminPermissionsPath())) {
    throw new PermissionRequestsExtensionError(
      403,
      "only the desktop client may file a permission request against another permissions file.",
    );
  }
  return requestedTarget;
}

function requireTargetFromContext(context) {
  if (
    typeof context !== 'object' ||
    context === null ||
    typeof context.permissionsConfigPath !== 'string' ||
    context.permissionsConfigPath.length === 0
  ) {
    throw new TargetNotConfiguredError();
  }
  return context.permissionsConfigPath;
}

async function handleCreateRequest(request, response, context) {
  const body = await parsePermissionRequestBody(request);
  const target = resolveTarget(context, body.target);
  const effect = computeEffect(body.type, body.payload);
  let requestId;
  let filePath;
  if (body.request_id !== undefined) {
    requestId = body.request_id;
    filePath = requestFilePath(requestId);
    if (existsSync(filePath)) {
      throw new RequestAlreadyPendingError(requestId);
    }
  } else {
    // Loop on the astronomically rare UUID collision so we never overwrite
    // an existing pending request.
    requestId = generateRequestId();
    filePath = requestFilePath(requestId);
    while (existsSync(filePath)) {
      requestId = generateRequestId();
      filePath = requestFilePath(requestId);
    }
  }
  validateRequestId(requestId);
  // We rename the wire field ``type`` to ``request_type`` here. The
  // POST input keeps ``type`` (as documented), but the persisted and
  // streamed shapes use ``request_type`` to avoid shadowing the
  // ``type`` Python builtin in the consumer's pydantic model.
  const persisted = {
    request_id: requestId,
    agent_id: body.agent_id,
    rationale: body.rationale,
    request_type: body.type,
    payload: body.payload,
    target,
    effect,
    created_at: new Date().toISOString(),
  };
  writeJsonFileAtomic(filePath, persisted, 0o600);
  notifyStreamEvent(persisted);
  sendJson(response, 201, persisted);
}

function handleListRequests(request, response, follow) {
  if (follow) {
    return streamPermissionRequests(request, response);
  }
  response.writeHead(200, { 'Content-Type': 'application/x-ndjson; charset=utf-8' });
  for (const value of listPermissionRequests()) {
    writeJsonLine(response, value);
  }
  response.end();
  return Promise.resolve();
}

function handleDeleteRequest(response, rawRequestId) {
  const requestId = validateRequestId(rawRequestId);
  const filePath = requestFilePath(requestId);
  if (!existsSync(filePath)) {
    throw new RequestNotFoundError(requestId);
  }
  try {
    unlinkSync(filePath);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new PermissionRequestsExtensionError(
      500,
      `Failed to delete ${filePath}: ${message}`,
    );
  }
  notifyRequestDeleted(requestId);
  response.writeHead(204);
  response.end();
}

/**
 * Read an existing permissions.json into a plain object, or return a
 * fresh ``{rules: []}`` if the file does not yet exist. Anything we
 * cannot parse cleanly surfaces as a 500 -- approving against a
 * corrupted permissions file would risk silently dropping unrelated
 * rules.
 */
function readPermissionsFileOrEmpty(filePath) {
  if (!existsSync(filePath)) {
    return { rules: [], schemas: {} };
  }
  let raw;
  try {
    raw = readFileSync(filePath, 'utf-8');
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new PermissionRequestsExtensionError(
      500,
      `Failed to read permissions config at ${filePath}: ${message}`,
    );
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new PermissionRequestsExtensionError(
      500,
      `Permissions config at ${filePath} is not valid JSON: ${message}`,
    );
  }
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new PermissionRequestsExtensionError(
      500,
      `Permissions config at ${filePath} must be a JSON object.`,
    );
  }
  return parsed;
}

/**
 * Return the (single) scope key of a rule entry, or ``null`` when the
 * entry is not a single-key object. Mirrors ``permissions.mjs``'s
 * ``ruleKeyOf`` -- duplicated here rather than imported because the
 * gateway loads extensions independently and we cannot rely on
 * cross-extension imports.
 */
function ruleKeyOf(rule) {
  if (typeof rule !== 'object' || rule === null || Array.isArray(rule)) {
    return null;
  }
  const keys = Object.keys(rule);
  return keys.length === 1 ? keys[0] : null;
}

/**
 * Merge ``effect.rules`` into the target's ``rules`` array. For each
 * effect rule, look up an existing rule under the same scope key:
 * found -> union the permission lists (preserving the existing order
 * and appending only previously-unseen permissions); not found ->
 * append the new rule. The merged rules array is returned.
 */
function mergeRules(existingRules, effectRules) {
  const rules = Array.isArray(existingRules) ? [...existingRules] : [];
  for (const effectRule of effectRules) {
    const scopeKey = ruleKeyOf(effectRule);
    if (scopeKey === null) {
      throw new PermissionRequestsExtensionError(
        500,
        `Internal error: effect rule is not a single-key object: ${JSON.stringify(effectRule)}`,
      );
    }
    const effectPermissions = effectRule[scopeKey];
    if (!Array.isArray(effectPermissions) || !effectPermissions.every((item) => typeof item === 'string')) {
      throw new PermissionRequestsExtensionError(
        500,
        `Internal error: effect rule permissions for scope '${scopeKey}' must be an array of strings.`,
      );
    }
    const existingIndex = rules.findIndex((rule) => ruleKeyOf(rule) === scopeKey);
    if (existingIndex === -1) {
      rules.push({ [scopeKey]: [...effectPermissions] });
      continue;
    }
    const existingPermissions = rules[existingIndex][scopeKey];
    const merged = Array.isArray(existingPermissions) ? [...existingPermissions] : [];
    for (const permission of effectPermissions) {
      if (!merged.includes(permission)) {
        merged.push(permission);
      }
    }
    rules[existingIndex] = { [scopeKey]: merged };
  }
  return rules;
}

/**
 * Merge ``effect.schemas`` into the target's ``schemas`` object,
 * overwriting on collision. Schema definitions for the same name are
 * expected to be functionally equivalent (the file-sharing scope
 * schema is constant across requests; per-path permission schema names
 * are uniquely derived from the path), so overwriting is safe.
 */
function mergeSchemas(existingSchemas, effectSchemas) {
  const base =
    typeof existingSchemas === 'object' && existingSchemas !== null && !Array.isArray(existingSchemas)
      ? { ...existingSchemas }
      : {};
  for (const [name, schema] of Object.entries(effectSchemas)) {
    base[name] = schema;
  }
  return base;
}

/**
 * Parse the optional JSON body of a ``POST /permission-requests/approve/<id>``
 * call into a raw override object (or ``null`` for no override).
 *
 * An empty body, or a literal JSON ``null`` (which some HTTP clients serialize
 * for an absent payload), yields ``null`` -- the common case where the user
 * approved the request as-is. A non-empty body must be a JSON object; its
 * per-type validation (which fields are allowed, and how they are checked) is
 * deferred to :func:`resolveEffectForApproval`, which knows the request's type.
 *
 * The override mechanism lets the user adjust the grant at approval time: a
 * ``predefined`` request carries ``{account, permissions?}`` (the account the
 * user picked -- mandatory whenever the request itself named none -- and
 * optionally a narrowed permission list); a ``file-sharing`` request carries
 * ``{path}`` (the user-edited share path); a ``workspace`` request carries
 * ``{permissions, target_workspace_id}`` (the verbs the user ticked and
 * whether the targeted verbs apply to one workspace or all).
 */
async function parseApproveOverrideBody(request) {
  const raw = await readRequestBody(request);
  if (raw.trim().length === 0) {
    return null;
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new InvalidRequestBodyError(`approve body is not valid JSON: ${message}`);
  }
  if (parsed === null) {
    return null;
  }
  if (typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new InvalidRequestBodyError('approve body must be a JSON object.');
  }
  return parsed;
}

/**
 * Resolve the effect that approving ``requestRecord`` should splice in.
 *
 * With no override (``null`` or an empty object) this is just the precomputed
 * ``requestRecord.effect``, except that a ``file-sharing`` effect is computed
 * afresh from the stored payload. Otherwise the effect is recomputed from the user's
 * approval-time choices, dispatched on the request type:
 *
 *  * ``predefined``: ``{account, permissions?}`` -- the account the user chose
 *    to grant (an agent-supplied one may be overridden, and a request that
 *    named none can only be granted this way) and, optionally, the permission
 *    subset the user ticked. Both are re-validated exactly as at creation
 *    time.
 *  * ``file-sharing``: ``{path}`` -- the user-edited share path, re-validated
 *    with the same traversal-rejection rules as request creation. The access
 *    mode is fixed at creation and is not user-editable.
 *  * ``workspace``: ``{permissions, target_workspace_id}`` -- the verbs the
 *    user ticked and the target (a specific workspace id for a "selected"
 *    grant, or ``null`` for an "all workspaces" grant).
 *
 * A body override on any other request type is a programming error in the
 * caller and is rejected.
 */
function resolveEffectForApproval(requestRecord, override) {
  if (override === null || Object.keys(override).length === 0) {
    // CLEANUP: return the stored effect for a file-sharing request too once no
    // request filed before grants named a desktop can still be pending; such a
    // record's stored effect is a grant for the device-less URL.
    if (requestRecord.request_type === REQUEST_TYPE_FILE_SHARING) {
      return computeFileSharingEffect(
        requireLocalDeviceId(),
        requestRecord.payload.path,
        requestRecord.payload.access,
      );
    }
    return requestRecord.effect;
  }
  switch (requestRecord.request_type) {
    case REQUEST_TYPE_PREDEFINED: {
      ensureNoExtraneousFields('approve body ', ['account', 'permissions'], override);
      const account = validateOptionalAccount(override.account, 'approve body ');
      if (override.permissions !== undefined) {
        ensureStringArray('approve body ', 'permissions', override.permissions);
      }
      const permissions = [
        ...(override.permissions === undefined ? requestRecord.payload.permissions : override.permissions),
      ];
      const scope = requestRecord.payload.scope;
      validatePredefinedAgainstCatalog(scope, permissions);
      return computePredefinedEffect(scope, permissions, account ?? requestRecord.payload.account ?? null);
    }
    case REQUEST_TYPE_FILE_SHARING: {
      ensureNoExtraneousFields('approve body ', ['path'], override);
      if (override.path === undefined) {
        return requestRecord.effect;
      }
      // Expand ``~`` and canonicalize the user-edited path the same way a
      // request-creation path is handled, then recompute. The access mode is
      // fixed at creation and is not user-editable.
      const path = validateAbsoluteFileSharingPath(override.path);
      return computeFileSharingEffect(requireLocalDeviceId(), path, requestRecord.payload.access);
    }
    case REQUEST_TYPE_WORKSPACE: {
      const { permissions, target_workspace_id } = validateWorkspaceVerbsAndTarget(
        override,
        'approve body',
        'approve body ',
        'approve body ',
      );
      return computeWorkspaceEffect(permissions, target_workspace_id);
    }
    case REQUEST_TYPE_CUSTOM_SERVICE: {
      // The desktop writes this grant itself (see ``computeEffect``), so there
      // is nothing an approve body could add.
      ensureNoExtraneousFields('approve body ', [], override);
      return requestRecord.effect;
    }
    case REQUEST_TYPE_REMOTE_EXECUTION: {
      // The grant is fixed at request time (one desktop, any command or one
      // program): there is nothing to narrow or widen.
      ensureNoExtraneousFields('approve body ', [], override);
      return requestRecord.effect;
    }
    default:
      throw new InvalidRequestBodyError(
        `a body override is only valid for '${REQUEST_TYPE_PREDEFINED}', `
        + `'${REQUEST_TYPE_FILE_SHARING}', '${REQUEST_TYPE_WORKSPACE}', `
        + `'${REQUEST_TYPE_CUSTOM_SERVICE}' or '${REQUEST_TYPE_REMOTE_EXECUTION}' requests; request `
        + `${requestRecord.request_id} is '${requestRecord.request_type}'.`,
      );
  }
}

function handleApproveRequest(response, rawRequestId, override = null) {
  const requestId = validateRequestId(rawRequestId);
  const filePath = requestFilePath(requestId);
  const requestRecord = readRequestFile(filePath);
  if (requestRecord === null) {
    throw new RequestNotFoundError(requestId);
  }
  const target = requestRecord.target;
  const effect = resolveEffectForApproval(requestRecord, override);
  const permissionsFile = readPermissionsFileOrEmpty(target);

  const updatedRules = effect.rules ? mergeRules(permissionsFile.rules, effect.rules) : permissionsFile.rules;
  const updatedSchemas = effect.schemas
    ? mergeSchemas(permissionsFile.schemas, effect.schemas)
    : permissionsFile.schemas;
  const updated = {
    ...permissionsFile,
    rules: Array.isArray(updatedRules) ? updatedRules : [],
  };
  if (updatedSchemas && Object.keys(updatedSchemas).length > 0) {
    updated.schemas = updatedSchemas;
  } else if ('schemas' in updated && (!updated.schemas || Object.keys(updated.schemas).length === 0)) {
    delete updated.schemas;
  }
  // Use mode 0644 here rather than 0600 -- the permissions config is
  // readable by the gateway process and by the desktop client; it
  // does not need to be locked to the writing user the way the
  // pending-request files are.
  writeJsonFileAtomic(target, updated, 0o644);
  // Delete the pending request only after the grant has landed on
  // disk; if the write fails the request stays pending so the user
  // can retry.
  try {
    unlinkSync(filePath);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new PermissionRequestsExtensionError(
      500,
      `Approved ${requestId} but failed to remove pending request file ${filePath}: ${message}`,
    );
  }
  notifyRequestDeleted(requestId);
  sendJson(response, 200, { request_id: requestId, target, applied: updated });
}

export default async function permissionRequestsExtension(request, response, context) {
  const route = parseRoute(request.url);
  const method = (request.method ?? 'GET').toUpperCase();

  try {
    if (route.kind === 'collection' && method === 'GET') {
      const followParam = parseRequestUrl(request.url).searchParams.get('follow');
      await handleListRequests(request, response, parseBooleanQueryParam(followParam));
      return true;
    }
    if (route.kind === 'collection' && method === 'POST') {
      await handleCreateRequest(request, response, context);
      return true;
    }
    if (route.kind === 'approve' && method === 'POST') {
      const override = await parseApproveOverrideBody(request);
      handleApproveRequest(response, route.requestIdFromPath, override);
      return true;
    }
    if (route.kind === 'item' && method === 'DELETE') {
      handleDeleteRequest(response, route.requestIdFromPath);
      return true;
    }
  } catch (error) {
    if (error instanceof PermissionRequestsExtensionError) {
      sendError(response, error.statusCode, error.message);
      return true;
    }
    const message = error instanceof Error ? error.message : String(error);
    sendError(response, 500, `Internal error: ${message}`);
    return true;
  }
  return false;
}
