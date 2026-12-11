// The dialog of a `predefined` permission request: a request for a service
// of the catalog. Built from the request, the machine's snapshot and catalog,
// and what the check of the service's accounts said, when it has answered.

import type {
  CatalogService,
  CredentialsCheckAnswer,
  MachineCatalog,
  MachineSnapshot,
  PermissionRequest,
} from "../platform/machine/operations";
import { accountLabel, compareAccountsForDisplay } from "./accounts";
import {
  WILDCARD_PERMISSION_NAME,
  findScope,
  isExperimentalService,
  scopeInfosOf,
  storedAccountsOf,
} from "./catalogReading";
import type { ScopeInfo } from "./catalogReading";
import { manualCredentialsPromptFor } from "./credentialsForm";
import { describeImplicitPermissions, groupPermissionsByArea } from "./permissionAreas";
import { buildRequestedProxy } from "./requestedProxy";
import type { ThisComputer } from "./thisComputer";
import type {
  PermissionAccountChoice,
  PermissionGrantGroup,
  PredefinedPermissionDetail,
  UnknownScopeDetail,
} from "./views";

/** The value of the dialog's "sign a new account in" choice. Chosen to be
 * implausible as an account's name, but nothing relies on that: a value that
 * names a stored account always is that account. */
export const NEW_ACCOUNT_FORM_VALUE = ":new-account";

/** What an agent sends with a `predefined` request. */
export interface PredefinedRequestPayload {
  scope: string;
  /** The permissions asked for. Empty asks for whatever the user chooses to grant. */
  permissions: string[];
  /** The account the grant should apply to, or null when the agent named none. */
  account: string | null;
  /** Whether the service's requests are also asked to leave through the approving computer. */
  isProxyRequested: boolean;
}

export function readPredefinedPayload(request: PermissionRequest): PredefinedRequestPayload {
  const payload = request.payload;
  return {
    scope: typeof payload.scope === "string" ? payload.scope : "",
    permissions: Array.isArray(payload.permissions)
      ? payload.permissions.filter((permission): permission is string => typeof permission === "string")
      : [],
    account: typeof payload.account === "string" ? payload.account : null,
    isProxyRequested: payload.proxy === true,
  };
}

/** Whether an account's credentials have to be established again before a
 * grant: only when the machine is certain they do not work. An account the
 * check could say nothing of proceeds: if a credential is in fact stale, the
 * agent's own request fails and says so. */
function needsCredentialSetup(account: string, checked: CredentialsCheckAnswer | null): boolean {
  return checked?.accounts.find((entry) => entry.account === account)?.status === "INVALID";
}

/** The dialog's account choices and the one to preselect. Every stored
 * account is offered, and the choice of a new one after them. An account the
 * agent named that is not stored is offered as a choice of its own, and
 * preselected: dropping it would grant another account on the next Approve
 * while the agent keeps using the one it asked for. */
export function buildAccountChoices(
  storedAccounts: readonly string[],
  requestedAccount: string | null,
  isBrowserSupported: boolean,
  checked: CredentialsCheckAnswer | null,
): { choices: PermissionAccountChoice[]; selected: string } {
  // What an account with no usable credentials needs: a service with no
  // browser sign-in asks for them in the dialog, so its hint may not say "sign in".
  const needsSetupHint = isBrowserSupported ? "needs sign-in" : "needs credentials";
  const ordered = [...storedAccounts].sort(compareAccountsForDisplay);
  const choices: PermissionAccountChoice[] = ordered.map((account) => {
    const isSetupNeeded = needsCredentialSetup(account, checked);
    return {
      value: account,
      label: accountLabel(account),
      hint: isSetupNeeded ? needsSetupHint : "",
      is_credential_setup_needed: isSetupNeeded,
      is_account_name_needed: false,
      is_stored: true,
    };
  });
  if (requestedAccount !== null && !ordered.includes(requestedAccount))
    choices.push({
      value: requestedAccount,
      label: accountLabel(requestedAccount),
      hint: needsSetupHint,
      is_credential_setup_needed: true,
      is_account_name_needed: false,
      is_stored: false,
    });
  const firstConnectionLabel = isBrowserSupported ? "Sign in" : "Connect";
  choices.push({
    value: NEW_ACCOUNT_FORM_VALUE,
    // "Sign in" only reads right as the single choice; otherwise this is the
    // last entry of the account picker.
    label: choices.length === 0 ? firstConnectionLabel : "Add account",
    hint: "",
    is_credential_setup_needed: true,
    is_account_name_needed: ordered.length > 0,
    is_stored: false,
  });
  return { choices, selected: requestedAccount ?? ordered[0] ?? NEW_ACCOUNT_FORM_VALUE };
}

export function buildPermissionGrantGroups(info: ScopeInfo): PermissionGrantGroup[] {
  return groupPermissionsByArea(info).map((group) => ({
    heading: group.heading,
    is_extras: group.isExtras,
    rows: group.permissions.map((classified) => ({
      permission: classified.permission,
      label: classified.label,
      description: info.descriptionByPermissionName.get(classified.permission) ?? "",
      is_wildcard: classified.permission === WILDCARD_PERMISSION_NAME,
    })),
  }));
}

/** What the dialog ticks to begin with: what the account already holds for
 * the service together with what the agent asked for, both within what the
 * scope offers, in the scope's order. Approving without a change grants
 * exactly that. */
export function initialCheckedPermissions(
  snapshot: MachineSnapshot,
  service: CatalogService,
  info: ScopeInfo,
  requestedPermissions: readonly string[],
  account: string,
): string[] {
  const serviceScopes = new Set(scopeInfosOf(service).map((entry) => entry.scope));
  const held = new Set(
    snapshot.grants
      .filter((grant) => serviceScopes.has(grant.scope) && grant.account === account)
      .flatMap((grant) => grant.permissions),
  );
  const requested = new Set(requestedPermissions);
  return info.permissionSchemas.filter((permission) => held.has(permission) || requested.has(permission));
}

/** The dialog of one `predefined` request, or what stands in its place for a
 * scope the machine's catalog does not have. `hasBrowserSignIn` is whether
 * the client the dialog is drawn in has a browser to sign in with: one that
 * has none offers the service's credential form in place of its sign-in. */
export function buildPredefinedDialog(
  request: PermissionRequest,
  snapshot: MachineSnapshot,
  catalog: MachineCatalog,
  computer: ThisComputer,
  checked: CredentialsCheckAnswer | null,
  hasBrowserSignIn: boolean,
): PredefinedPermissionDetail | UnknownScopeDetail {
  const payload = readPredefinedPayload(request);
  const found = findScope(catalog, payload.scope);
  if (found === null) return { kind: "unknown_scope", request_id: request.request_id, scope: payload.scope };
  const { service, info } = found;
  const isBrowserSupported = service.sign_in.is_browser_supported && hasBrowserSignIn;
  const isSystemBrowserSupported = isBrowserSupported && service.sign_in.is_system_browser_supported;
  const { choices, selected } = buildAccountChoices(
    storedAccountsOf(snapshot, service.name),
    payload.account,
    isBrowserSupported,
    checked,
  );
  return {
    kind: "predefined",
    request_id: request.request_id,
    agent_id: request.agent_id,
    ws_name: request.workspace_name,
    rationale: request.rationale,
    scope: info.scope,
    display_name: info.displayName,
    service_name: service.name,
    is_experimental: isExperimentalService(service),
    permission_groups: buildPermissionGrantGroups(info),
    implicit_note: describeImplicitPermissions(info),
    checked_permissions: initialCheckedPermissions(snapshot, service, info, payload.permissions, selected),
    account_choices: choices,
    selected_account_value: selected,
    new_account_value: NEW_ACCOUNT_FORM_VALUE,
    wildcard_permission: WILDCARD_PERMISSION_NAME,
    is_browser_auth_supported: isBrowserSupported,
    is_system_browser_login_supported: isSystemBrowserSupported,
    is_system_browser_add_account_supported:
      isSystemBrowserSupported && computer.accountChoosingSignInServices.includes(service.name),
    manual_credentials: manualCredentialsPromptFor(service, info.displayName, hasBrowserSignIn),
    proxy: buildRequestedProxy(payload.isProxyRequested, service.name, snapshot, computer),
  };
}

/** Whether the dialog offers nothing but Deny: the service has neither a
 * browser sign-in the client can run nor a form, and no stored account that
 * works. */
export function isPredefinedDialogUnanswerable(detail: PredefinedPermissionDetail): boolean {
  if (detail.is_browser_auth_supported) return false;
  if (detail.manual_credentials !== null && detail.manual_credentials.parameters.length > 0) return false;
  return detail.account_choices.filter((choice) => choice.is_stored).every((choice) => choice.is_credential_setup_needed);
}
