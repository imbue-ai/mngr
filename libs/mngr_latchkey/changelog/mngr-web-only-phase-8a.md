A machine whose doorway serves the owner's operations is changed through them and each computer keeps the grants for its own features (`specs/web-desktop-consolidation/phase_8_owner_operations.md`, steps 8a and 8b).

- A read of a machine records the operations its doorway names (the `OPERATIONS` line of `read-state`). A push of a credential, a clearing, a registration or a policy to a machine that names the operation that owns it raises `MachineOperationOwnedError`, naming the operation.

- `mngr latchkey forward` announces this computer with the doorway's `devices/announce` operation where the machine names it, and with the `announce-device` document otherwise.

- `Latchkey` can end a running `latchkey auth` command (a shutdown event), so an embedder can cancel a browser sign-in.

- New `Latchkey.read_auth_list`: lists the stored accounts as `auth_list` does, and raises `LatchkeyAuthListError` where `auth_list` answers no accounts, for a caller that must tell an empty store from one that could not be listed.

- New `remote/sign_in_store.py`: a directory for one browser sign-in, which shares this computer's browser session, and the export of the one account it stored as a bundle under a key of its own, for a doorway's `credentials/add`.

- A test holds the doorway's copies of the service catalog, the additional services, the pinned plugins' services, the baseline permission names and the policy's format version to this package's.

- For a machine whose doorway names `policy.route`, this computer's file for the host is its own policy, not a copy of the machine's: a provisioning pass sends the machine no policy or config and adopts none, and `register-agent` writes locally only.

- New `computer_policy.py`: takes this computer's own grants over once, from its old copy and from what the machine kept of them at its migration, and drops the grants that are the machine's or another computer's. New `COMPUTER_BASELINE_PERMISSIONS`, the agent baseline plus the machine's signal that its requests changed. `reconcile_baseline_permissions` takes the baseline to reconcile a policy against. A file taken over stays this computer's own whatever its machine names afterwards.

- A machine's policy stamped with a format newer than this build reads is no longer copied to this computer by a read or a provisioning pass: the copy here stays as it was, nothing is pushed on top of the machine's, and `read_host_policy_format_version` answers the machine's format.

- `mngr latchkey set-machine-generation` no longer moves a machine back from the doorway to the `mngr-latchkey` package once its doorway has rewritten its policy in format 2, which that package's side does not read.

- Removed, as nothing in this repository reads them any more: `custom_services.domain_warning`, `custom_services.DomainWarning`, `custom_services.is_capture_login_flow` and `custom_services.is_capture_login_registration`; `core.LATCHKEY_AUTH_OPTION_SET` and `core.is_scopes_not_granted_failure`; `desktop_egress.DesktopEgressMode`, `desktop_egress.desktop_egress_mode_for_route` and `desktop_egress.desktop_egress_route_for_service`; and `MachineCredentials.connect_service_with_permissions_and_desktop_egress_rules`, with the desktop egress rules that `push_credentials_with_permissions` carried for it. An embedder's front end works out a domain's warning, and what a switch shows for a route, itself.

- `custom_services` refuses a sign-in URL that holds a username or a password, or a backslash, white space or a control character (which a browser reads another host out of than `urlsplit` does), as the doorway does and as the gateway extension now does where a request is filed, and gains `is_same_custom_service_description`, which says whether two registrations describe one service the same way. A service registered under an IPv4 address signs in on that address alone: a host a browser reads as another address (`3.4`, for `1.2.3.4`) is not taken for its parent domain. An `mcp` sign-in whose `mcpEndpoint` holds a `.` or `..` path segment, written out or percent-encoded, is refused, there and in the gateway extension: what the server publishes about its sign-in is read at that path behind a well-known prefix, and a path that climbs out of it would have any file on the origin vouch for the OAuth endpoints. `ServicePermissionInfo` keeps a scope's permission names in the catalog's order (`permission_names_in_catalog_order`). `mcp_metadata.published_authorization_servers` asks at most the first five authorization servers an MCP server lists (`MAX_AUTHORIZATION_SERVERS_READ`), as the doorway does, and `verify_mcp_login` no longer raises for a published authorization server or endpoint that is not a URL: the server is left out, and the endpoint matches nothing.
