// The dialog of a `custom-service` permission request: a request to reach a
// domain the machine's catalog has no service for, and to grant the asking
// workspace access to it, in one decision.
//
// A service the machine already has keeps its registration: the request's
// sign-in is only what the agent guessed, and counts for a service being
// created.

import type { CatalogService, MachineCatalog, MachineSnapshot, PermissionRequest, ServiceLogin } from "../platform/machine/operations";
import type { JsonObject } from "../platform/result";
import { findService } from "./catalogReading";
import { DEFAULT_CREDENTIAL_HEADER, credentialParametersOf, unusableCredentialFormMessage } from "./credentialsForm";
import { buildRequestedProxy } from "./requestedProxy";
import type { ThisComputer } from "./thisComputer";
import type { CustomServicePermissionDetail, DomainWarning, ManualCredentialsPrompt } from "./views";

const CUSTOM_SERVICE_NAME_PREFIX = "custom_";

const MCP_LOGIN_FLOW = "mcp";
const CAPTURE_LOGIN_FLOWS: ReadonlySet<string> = new Set(["cookie-capture", "token-capture"]);

/** What an agent sends with a `custom-service` request. */
export interface CustomServiceRequestPayload {
  domain: string;
  scheme: string;
  /** The browser sign-in, or null when the user types a token in. */
  login: ServiceLogin | null;
  /** The header the typed token is sent under, or null for the default. */
  header: string | null;
  /** The agent's note on where the user finds the credential. */
  credentialInstructions: string | null;
  isProxyRequested: boolean;
}

function isJsonObject(value: unknown): value is JsonObject {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function readLogin(value: unknown): ServiceLogin | null {
  if (!isJsonObject(value) || typeof value.url !== "string" || typeof value.flow !== "string") return null;
  return { url: value.url, flow: value.flow, flow_params: isJsonObject(value.flow_params) ? value.flow_params : {} };
}

export function readCustomServicePayload(request: PermissionRequest): CustomServiceRequestPayload {
  const payload = request.payload;
  return {
    // Domains are case-insensitive, and everything named after one has to agree on a spelling.
    domain: typeof payload.domain === "string" ? payload.domain.toLowerCase() : "",
    scheme: typeof payload.scheme === "string" ? payload.scheme : "https",
    login: readLogin(payload.login),
    header: typeof payload.header === "string" ? payload.header : null,
    credentialInstructions:
      typeof payload.credential_instructions === "string" ? payload.credential_instructions : null,
    isProxyRequested: payload.proxy === true,
  };
}

/** The name a machine registers the service for a scheme and a domain under:
 * `https` and `example.com` make `custom_https_example_com`. */
export function customServiceName(domain: string, scheme: string): string {
  return `${CUSTOM_SERVICE_NAME_PREFIX}${scheme}_${domain.replaceAll(".", "_")}`;
}

/** The origin a registered service covers, which is also what it is called
 * wherever it is named: the one string that cannot misdescribe what the
 * connection reaches. */
export function baseApiUrlForDomain(domain: string, scheme: string): string {
  return `${scheme}://${domain}/`;
}

const UNREACHABLE_SUFFIXES: ReadonlySet<string> = new Set(["invalid", "test", "example", "onion"]);
const UNREACHABLE_DOMAINS = ["example.com", "example.net", "example.org"];
const LOCAL_SUFFIXES: ReadonlySet<string> = new Set(["localhost", "local", "internal", "lan", "corp", "home"]);
const PUNYCODE_LABEL_PREFIX = "xn--";

/** Why a domain deserves a second look before it is approved, or null for an
 * ordinary public name. None of these is a refusal. Checked from most to
 * least certain: a reserved name is a mistake whatever else it looks like, a
 * punycode label is worth flagging even on a public suffix, and a last label
 * that is all digits is an address, before the shapes of a local name. */
export function domainWarning(domain: string): DomainWarning | null {
  const labels = domain.split(".");
  const last = labels[labels.length - 1];
  if (
    UNREACHABLE_SUFFIXES.has(last) ||
    UNREACHABLE_DOMAINS.some((reserved) => domain === reserved || domain.endsWith(`.${reserved}`))
  )
    return "unreachable";
  if (labels.some((label) => label.startsWith(PUNYCODE_LABEL_PREFIX))) return "lookalike";
  if (/^[0-9]+$/.test(last)) return "ip_address";
  if (labels.length === 1 || LOCAL_SUFFIXES.has(last) || domain.endsWith(".home.arpa")) return "local_name";
  return null;
}

/** Whether a service registered with `flow` signs in through the user's own
 * browser: an OAuth sign-in only needs a page opened and a callback caught,
 * while a capture reads what the browser ends up holding. */
function isSystemBrowserLoginFlow(flow: string): boolean {
  return flow === MCP_LOGIN_FLOW;
}

/** Whether `flow` signs in by capturing what the service's own website ends
 * up holding, so the connection may ride an API the service does not document. */
function isCaptureLoginFlow(flow: string): boolean {
  return CAPTURE_LOGIN_FLOWS.has(flow);
}

/** The machine's own registration of the service the request names, or null
 * when it has none. */
export function existingCustomService(
  catalog: MachineCatalog,
  payload: CustomServiceRequestPayload,
): CatalogService | null {
  const service = findService(catalog, customServiceName(payload.domain, payload.scheme));
  return service !== null && service.registration !== null ? service : null;
}

/** Where the browser sign-in goes, or null when credentials have to be typed. */
export function customServiceSignInUrl(
  existing: CatalogService | null,
  payload: CustomServiceRequestPayload,
): string | null {
  if (existing !== null) return existing.registration?.login?.url ?? null;
  return payload.login?.url ?? null;
}

/** How the service a `custom-service` request names is connected from one
 * client: through a browser sign-in, by typing its credentials in, or not at
 * all, where it takes a browser sign-in and the client has no browser to
 * sign in with. */
export type CustomServiceConnect = "BROWSER_SIGN_IN" | "TYPED_CREDENTIALS" | "NEEDS_BROWSER_SIGN_IN";

/** `existing` is the machine's own registration of the service, or null
 * before it has one. A service that is registered with a sign-in may take
 * typed values beside it, which the catalog then names; one that is not
 * registered yet says nothing of the values it would take. */
export function customServiceConnect(
  existing: CatalogService | null,
  payload: CustomServiceRequestPayload,
  hasBrowserSignIn: boolean,
): CustomServiceConnect {
  if (customServiceSignInUrl(existing, payload) === null) return "TYPED_CREDENTIALS";
  if (hasBrowserSignIn) return "BROWSER_SIGN_IN";
  return existing !== null && existing.sign_in.credential_fields.length > 0
    ? "TYPED_CREDENTIALS"
    : "NEEDS_BROWSER_SIGN_IN";
}

/** The header a typed token is sent under. */
function customServiceCredentialHeader(
  existing: CatalogService | null,
  payload: CustomServiceRequestPayload,
): string {
  const header = existing !== null ? existing.registration?.credential_header : payload.header;
  return header || DEFAULT_CREDENTIAL_HEADER;
}

/** `hasBrowserSignIn` is whether the client the dialog is drawn in has a
 * browser to sign in with. */
export function buildCustomServiceDialog(
  request: PermissionRequest,
  snapshot: MachineSnapshot,
  catalog: MachineCatalog,
  computer: ThisComputer,
  hasBrowserSignIn: boolean,
): CustomServicePermissionDetail {
  const payload = readCustomServicePayload(request);
  const existing = existingCustomService(catalog, payload);
  const existingLogin = existing?.registration?.login ?? null;
  const connect = customServiceConnect(existing, payload, hasBrowserSignIn);
  const isSignedInThroughBrowser = connect === "BROWSER_SIGN_IN";
  return {
    kind: "custom_service",
    request_id: request.request_id,
    agent_id: request.agent_id,
    ws_name: request.workspace_name,
    domain: payload.domain,
    is_already_registered: existing !== null,
    domain_warning: domainWarning(payload.domain),
    base_api_url: baseApiUrlForDomain(payload.domain, payload.scheme),
    login_url: isSignedInThroughBrowser ? customServiceSignInUrl(existing, payload) : null,
    is_system_browser_login_supported:
      isSignedInThroughBrowser &&
      (existing !== null
        ? existingLogin !== null && existing.sign_in.is_system_browser_supported
        : payload.login !== null && isSystemBrowserLoginFlow(payload.login.flow)),
    is_capture_login:
      isSignedInThroughBrowser &&
      (existing !== null
        ? existingLogin !== null && isCaptureLoginFlow(existingLogin.flow)
        : payload.login !== null && isCaptureLoginFlow(payload.login.flow)),
    credential_header: connect === "TYPED_CREDENTIALS" ? customServiceCredentialHeader(existing, payload) : null,
    unconnectable_reason:
      connect === "NEEDS_BROWSER_SIGN_IN" ? unusableCredentialFormMessage(payload.domain) : null,
    rationale: request.rationale,
    proxy: buildRequestedProxy(
      payload.isProxyRequested,
      customServiceName(payload.domain, payload.scheme),
      snapshot,
      computer,
    ),
  };
}

/** The form that asks for the credentials of a registered service: one with
 * no browser sign-in, or one whose sign-in this client has no browser for. It
 * can only be built once the machine has the service, which is what gives it
 * fields to ask for. */
export function customServiceCredentialsPrompt(
  service: CatalogService,
  payload: CustomServiceRequestPayload,
): ManualCredentialsPrompt {
  const parameters = credentialParametersOf(service.sign_in.credential_fields);
  if (parameters.length === 0)
    return { parameters: [], message: unusableCredentialFormMessage(payload.domain) };
  const opening =
    service.registration?.login === null || service.registration?.login === undefined
      ? `${payload.domain} has no browser sign-in, so Imbue Studio needs its credentials.`
      : `Imbue Studio needs the credentials for ${payload.domain}.`;
  return {
    parameters,
    message: `${opening} Get them from the provider and fill them in -- Approve stores them and creates the connection.`,
    instructions: payload.credentialInstructions,
  };
}

/** Whether no client can connect the service: the machine has it, it has no
 * sign-in, and nothing can be asked for. */
export function isCustomServiceUnconnectable(catalog: MachineCatalog, payload: CustomServiceRequestPayload): boolean {
  const existing = existingCustomService(catalog, payload);
  if (existing === null || customServiceSignInUrl(existing, payload) !== null) return false;
  return existing.sign_in.credential_fields.length === 0;
}
