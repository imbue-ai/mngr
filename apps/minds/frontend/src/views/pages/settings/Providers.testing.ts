// Fixtures for the suites that draw the providers in Settings: the providers
// frame a window is sent, with its window's account's entry, the local
// account's, and this computer's own providers.

import type { UiAccountProvidersEntry, UiConnectionEntry, UiProviderEntry } from "../../../generated/ui";
import { LOCAL_PROFILE_USER_ID } from "../../../models/providers";
import type { UiProvidersMessage } from "../../../platform/feed/messages";
import { accountEntry, attrsOf, collectVnodes } from "../../../testing";

/** One connection: "team aws", pinned to us-west-2, checked and fine, with no workspace on it. */
export function connectionEntry(overrides: Partial<UiConnectionEntry> = {}): UiConnectionEntry {
  return {
    id: "conn-1",
    instance: "aws_" + "1".repeat(32),
    backend: "aws",
    backend_label: "AWS",
    alias: "team aws",
    identifier: "AKIA…1234",
    placement: { default_region: "us-west-2" },
    status: "OK",
    workspace_count: 0,
    ...overrides,
  };
}

/** A connection whose last check failed, with the provider's own reason and fix. */
export function erroredConnectionEntry(overrides: Partial<UiConnectionEntry> = {}): UiConnectionEntry {
  return connectionEntry({
    id: "conn-errored",
    instance: "aws_" + "e".repeat(32),
    alias: "expired aws",
    identifier: "work",
    placement: {},
    status: "ERROR",
    error_type: "ProviderNotAuthorizedError",
    error_message: "The SSO session for profile 'work' has expired",
    remediation: "run `aws sso login --profile work`",
    ...overrides,
  });
}

/** A connection that names a login this computer does not have. */
export function profileMissingConnectionEntry(overrides: Partial<UiConnectionEntry> = {}): UiConnectionEntry {
  return connectionEntry({
    id: "conn-missing",
    instance: "aws_" + "f".repeat(32),
    alias: "home aws",
    identifier: "home",
    placement: {},
    status: "PROFILE_MISSING",
    credential_source: "local_profile",
    error_type: "ProviderCredentialSourceMissingError",
    error_message: "AWS profile 'home' is not configured on this machine",
    remediation: "run `aws configure --profile home`",
    ...overrides,
  });
}

/** The providers entry of `accountEntry`'s account: signed in, able to own a connection, its Imbue Cloud fine,
 * and no connections. */
export function accountProvidersEntry(overrides: Partial<UiAccountProvidersEntry> = {}): UiAccountProvidersEntry {
  const account = accountEntry();
  return {
    user_id: account.user_id,
    email: account.email,
    state: "SIGNED_IN",
    is_connection_owner_eligible: true,
    imbue_cloud: { name: `imbue_cloud_${account.user_id}`, backend: "imbue_cloud", status: "OK" },
    connections: [],
    ...overrides,
  };
}

/** A connection of the local account: "kept here", on this computer only. */
export function localConnectionEntry(overrides: Partial<UiConnectionEntry> = {}): UiConnectionEntry {
  return connectionEntry({ id: "conn-local", instance: "aws_" + "9".repeat(32), alias: "kept here", ...overrides });
}

/** The local account's entry, which every window is sent: no Imbue Cloud, and always able to own a connection. */
export function localProvidersEntry(connections: UiConnectionEntry[] = []): UiAccountProvidersEntry {
  return {
    user_id: LOCAL_PROFILE_USER_ID,
    email: "",
    state: "SIGNED_IN",
    is_connection_owner_eligible: true,
    imbue_cloud: null,
    connections,
  };
}

/** This computer's own providers: Docker and Lima, both fine. */
export function deviceProviderEntries(): UiProviderEntry[] {
  return [
    { name: "docker", backend: "docker", status: "OK" },
    { name: "lima", backend: "lima", status: "OK" },
  ];
}

/** This computer's own providers with Lima's last check failed, as "limactl list timed out". */
export function deviceProviderEntriesWithLimaFailed(): UiProviderEntry[] {
  return [
    { name: "docker", backend: "docker", status: "OK" },
    { name: "lima", backend: null, status: "ERROR", error_type: "DiscoveryError", error_message: "limactl list timed out" },
  ];
}

/** The providers frame of a window on `accountEntry`'s account. */
export function providersMessage(overrides: Partial<UiProvidersMessage> = {}): UiProvidersMessage {
  return {
    type: "providers",
    accounts: [accountProvidersEntry(), localProvidersEntry()],
    device_providers: deviceProviderEntries(),
    last_event_at: null,
    last_full_snapshot_at: null,
    ...overrides,
  };
}

/** The provider and connection rows drawn under `root`, each by its name or instance, in the order drawn. */
export function rowOrder(root: unknown): string[] {
  return collectVnodes(root)
    .map((vnode) => attrsOf(vnode)["data-provider-name"] ?? attrsOf(vnode)["data-connection-instance"])
    .filter((name): name is string => typeof name === "string");
}
