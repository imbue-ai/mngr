"""`mngr imbue_cloud shares ...` subcommands (self-hosted relay sharing)."""

import json
from pathlib import Path

import click

from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.mngr_imbue_cloud.cli._common import emit_json
from imbue.mngr_imbue_cloud.cli._common import fail_with_json
from imbue.mngr_imbue_cloud.cli._common import handle_imbue_cloud_errors
from imbue.mngr_imbue_cloud.cli._common import make_connector_client
from imbue.mngr_imbue_cloud.cli._common import make_session_store
from imbue.mngr_imbue_cloud.cli._common import resolve_account_or_active
from imbue.mngr_imbue_cloud.connector.auth_helper import get_active_token
from imbue.mngr_imbue_cloud.primitives import WorkspaceId
from imbue.mngr_imbue_cloud.wire_types import ShareGrantsPushResult
from imbue.mngr_imbue_cloud.wire_types import ShareInfo
from imbue.mngr_imbue_cloud.wire_types import ShareResponseKind


@click.group(name="shares")
def shares() -> None:
    """Manage self-hosted workspace shares (relay tunnels + workspace-terminated TLS)."""


def _share_to_json(info: ShareInfo, include_token: bool) -> dict[str, object]:
    payload: dict[str, object] = {
        "host_id": info.host_id,
        "workspace_id": info.workspace_id,
        "workspace_domain": info.workspace_domain,
        "region": info.region,
        "state": info.state,
        "relay_endpoints": [entry.model_dump() for entry in info.relay_endpoints],
        # Per-relay tunnel login stamps (populated by status documents only).
        "relays": [entry.model_dump() for entry in info.relays],
        "last_tunnel_login_at": info.last_tunnel_login_at,
        # When the tunnel last proved itself alive (Login or heartbeat).
        "last_seen_at": info.last_seen_at,
        "created_at": info.created_at,
        "updated_at": info.updated_at,
        "entry_label": info.entry_label,
        "share_label": info.share_label,
        "cert_not_after": info.cert_not_after,
        # The tier's hosted web-chrome origin (None on connectors that predate
        # it); the desktop stamps it into share.env as SHARE_CHROME_ORIGIN.
        "chrome_origin": info.chrome_origin,
        # True while the share sits on a content domain the tier no longer
        # serves; the desktop repairs it by re-sharing.
        "needs_reshare": info.needs_reshare,
    }
    if include_token:
        payload["relay_token"] = info.relay_token.get_secret_value() if info.relay_token else None
    return payload


@shares.command(name="create")
@click.argument("host_id")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@click.option(
    "--entry-label",
    default=None,
    help=(
        "The workspace's shell-service origin label (e.g. system-interface-<rand>); the hosted "
        "web chrome enters the workspace at <entry-label>.<workspace-domain>. Omit to keep any "
        "previously recorded label."
    ),
)
@click.option(
    "--preferred-region",
    default=None,
    help=(
        "Preferred relay region code (e.g. us1) for a first-time share of a local workspace. "
        "Ignored for pool hosts, unknown regions, and re-shares (the existing region sticks)."
    ),
)
@click.option(
    "--workspace-id",
    default=None,
    help=(
        "The workspace's id (agent-<hex>). When given, the share is workspace-keyed: its domain "
        "leads with a minted, persisted share label instead of the host id, and re-shares resolve "
        "through the workspace id."
    ),
)
@handle_imbue_cloud_errors
def create_share(
    host_id: str,
    account: str | None,
    connector_url: str | None,
    entry_label: str | None,
    preferred_region: str | None,
    workspace_id: str | None,
) -> None:
    """Enable sharing for the given workspace (prints the one-time relay token).

    HOST_ID is the machine the workspace currently runs on; pass
    --workspace-id to key the share by the workspace itself.
    """
    if workspace_id is not None:
        # Reject malformed (or machine-shaped) ids here rather than letting
        # them ride to the connector: a workspace id is always the workspace's
        # agent-<32hex> services-agent id.
        try:
            WorkspaceId(workspace_id)
        except InvalidRandomIdError as exc:
            fail_with_json(f"invalid workspace id: {exc}", error_class="UsageError", exit_code=2)
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    info = client.create_share(
        token, host_id, entry_label=entry_label, preferred_region=preferred_region, workspace_id=workspace_id
    )
    emit_json(_share_to_json(info, include_token=True))


@shares.command(name="delete")
@click.argument("host_id")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def delete_share(host_id: str, account: str | None, connector_url: str | None) -> None:
    """Disable sharing for the given workspace host id (revokes its relay token)."""
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    client.delete_share(token, host_id)
    emit_json({"host_id": host_id, "state": "inactive"})


@shares.command(name="status")
@click.argument("host_id")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def share_status(host_id: str, account: str | None, connector_url: str | None) -> None:
    """Show one share's status (state, relay endpoints, per-relay tunnel login stamps, cert expiry)."""
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    info = client.get_share_status(token, host_id)
    if info is None:
        emit_json({"host_id": host_id, "state": "none"})
        return
    emit_json(_share_to_json(info, include_token=False))


@shares.command(name="list")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def list_shares(account: str | None, connector_url: str | None) -> None:
    """List all of this account's share records (active and inactive)."""
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    items = client.list_shares(token)
    emit_json([_share_to_json(entry, include_token=False) for entry in items])


@shares.command(name="relays")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def list_share_relays(account: str | None, connector_url: str | None) -> None:
    """Show the relay fleet (region -> tunnel-control endpoints)."""
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    relay_map = client.list_share_relays(token)
    emit_json(
        {"relays": {region: list(endpoints) for region, endpoints in relay_map.relay_endpoints_by_region.items()}}
    )


@shares.command(name="set-grantees")
@click.argument("host_id")
@click.option(
    "--user-id",
    "user_ids",
    multiple=True,
    help="A grantee's user id (repeatable); passing none clears the desktop-written index for this share.",
)
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def set_share_grantees(
    host_id: str, user_ids: tuple[str, ...], account: str | None, connector_url: str | None
) -> None:
    """Replace the share's grantee index (who it was shared with, by user id).

    Discovery only: the workspace's grants file stays the sole authority over
    who may visit; this index is what lets grantees find the share.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    count = client.set_share_grantees(token, host_id, list(user_ids))
    emit_json({"host_id": host_id, "count": count})


@shares.command(name="push-grants")
@click.argument("host_id")
@click.option(
    "--document-file",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help=(
        "A JSON file holding the workspace's parsed grants document: "
        '{"workspace": {"users": [], "emails": [], "email_domains": []}, "services": {"<app>": {...}}}, '
        'optionally with "workspace_name" and "targets" ({"<app>": {"label", "display_name"}}, the origin label '
        "and display name of every grantable target), from which a recipient's listing renders links and names."
    ),
)
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def push_share_grants(host_id: str, document_file: Path, account: str | None, connector_url: str | None) -> None:
    """Record the workspace's grants document in Imbue Cloud's centralized grants table.

    Discovery and invitations only: the workspace's own grants file stays the
    sole authority over who may enter. Pushing the same document twice appends
    nothing. Imbue Cloud also replaces the share's grantee index and adds the
    granted accounts to your contacts, and answers the share's status
    (``share``), the invitation outcomes (``outcomes``), and the granted
    accounts' identity records (``identities``) beside ``appended``. Fails
    with code ``not_published`` while the workspace is unpublished.
    """
    document = json.loads(document_file.read_text())
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    emit_json(_push_result_to_json(client.push_share_grants(token, host_id, document)))


def _push_result_to_json(result: ShareGrantsPushResult) -> dict[str, object]:
    """The push's answer with its share spelled the way ``shares status`` spells one, so one reader parses both."""
    return {
        "host_id": result.host_id,
        "appended": result.appended,
        "share": _share_to_json(result.share, include_token=False) if result.share is not None else None,
        "outcomes": (
            [entry.model_dump(mode="json") for entry in result.outcomes] if result.outcomes is not None else None
        ),
        "identities": (
            [record.model_dump(mode="json") for record in result.identities] if result.identities is not None else None
        ),
    }


@shares.command(name="invite")
@click.argument("host_id")
@click.option("--user-id", default=None, help="The account of a user grant to invite")
@click.option("--email", default=None, help="The address of an email grant to invite")
@click.option("--app", default=None, help="The app the invitation is for (the whole workspace when omitted)")
@click.option("--link", default=None, help="The share URL of that app; the shell's entry origin when omitted")
@click.option("--workspace-name", default=None, help="The workspace's display name, as the invitation should say it")
@click.option(
    "--app-display-name", default=None, help="The name a person reads for that app, as the invitation should say it"
)
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def invite_grantee(
    host_id: str,
    user_id: str | None,
    email: str | None,
    app: str | None,
    link: str | None,
    workspace_name: str | None,
    app_display_name: str | None,
    account: str | None,
    connector_url: str | None,
) -> None:
    """Invite the grantee of one user grant or one email grant, and print what the granter may learn.

    Exactly one of --user-id and --email. The outcome is one of invited,
    could_not_invite, over_allowance, or too_soon; the connector never says why
    a delivery could not be made. Fails with code ``grants_out_of_date`` when
    the centralized grants table holds no open grant for the subject (push the
    document, then try once more), ``not_invitable`` when the grantee has
    already joined, and ``no_workspace_link`` until the workspace's shell has
    registered an address and a name.
    """
    if (user_id is None) == (email is None):
        fail_with_json("pass exactly one of --user-id and --email", error_class="UsageError", exit_code=2)
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    result = client.invite_grantee(
        token,
        host_id,
        user_id=user_id,
        email=email,
        app=app,
        link=link,
        workspace_name=workspace_name,
        app_display_name=app_display_name,
    )
    emit_json(result.model_dump(mode="json"))


@shares.command(name="mobile-access-link")
@click.argument("host_id")
@click.option("--link", default=None, help="The workspace's share URL; the shell's entry origin when omitted")
@click.option("--workspace-name", default=None, help="The workspace's display name, as the message should say it")
@click.option(
    "--app-name",
    default=None,
    help="The display name of the one app the link opens; the message is about the whole workspace when omitted",
)
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def send_mobile_access_link(
    host_id: str,
    link: str | None,
    workspace_name: str | None,
    app_name: str | None,
    account: str | None,
    connector_url: str | None,
) -> None:
    """Email yourself the link to one of your published workspaces, or to one app of it, to open it on a phone or another browser.

    The message always goes to the account's own address, which the connector
    reads from the session: there is no way to send it anywhere else. The
    outcome is sent or failed. Fails with code ``not_published`` while the
    workspace is unpublished and ``no_workspace_link`` until its shell has
    registered an address and a name, or when ``--app-name`` is given without
    the app's ``--link``.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    result = client.send_mobile_access_link(
        token, host_id, link=link, workspace_name=workspace_name, app_name=app_name
    )
    emit_json(result.model_dump(mode="json"))


@shares.command(name="invitation-outcomes")
@click.argument("host_id")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def list_invitation_outcomes(host_id: str, account: str | None, connector_url: str | None) -> None:
    """Print, per open user or email grant of the share, what the granter may learn: invited, could_not_invite, or joined."""
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    emit_json([entry.model_dump(mode="json") for entry in client.list_invitation_outcomes(token, host_id)])


# The recipient's side of sharing (specs/shared-with-me/spec.md).


@shares.command(name="shared-with-me")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def list_shared_with_me(account: str | None, connector_url: str | None) -> None:
    """Print every active share whose grants name this account, with what it may open and where each stands.

    Discovery only: the workspace's own grants file decides whether a visit is
    admitted. ``matches`` is the match set the listing was built from: a client
    refetches the listing when it differs from the last one it saw.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    emit_json(client.list_shared_with_me(token).model_dump(mode="json"))


@shares.command(name="shared-with-me-matches")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def list_shared_with_me_matches(account: str | None, connector_url: str | None) -> None:
    """Print the shared-with-me match set alone (each share's key, listing version, and this account's standing), for polling for change without fetching the listing."""
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    emit_json({"matches": [match.model_dump(mode="json") for match in client.list_shared_with_me_matches(token)]})


@shares.command(name="respond")
@click.argument("host_id")
@click.option(
    "--response",
    "response_kind",
    required=True,
    type=click.Choice([kind.value for kind in ShareResponseKind if kind is not ShareResponseKind.UNKNOWN]),
    help="accepted, declined, or reported (a report is a strike against the owner and cannot be withdrawn)",
)
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def respond_to_share(host_id: str, response_kind: str, account: str | None, connector_url: str | None) -> None:
    """Record this account's response to a share that names it.

    Fails with code ``already_reported`` once reported, and ``share_not_found`` when the share names no identity of this account.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    result = client.set_share_response(token, host_id, ShareResponseKind(response_kind))
    emit_json(result.model_dump(mode="json"))


@shares.command(name="clear-response")
@click.argument("host_id")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def clear_share_response(host_id: str, account: str | None, connector_url: str | None) -> None:
    """Remove this account's response to a share (a declined one reads invited again, or accepted once visited); never a report."""
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    emit_json(client.clear_share_response(token, host_id).model_dump(mode="json"))
