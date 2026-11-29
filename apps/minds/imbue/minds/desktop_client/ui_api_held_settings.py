"""What a workspace should hold of its owning account's settings (``GET /ui/api/workspaces/<agent_id>/held-settings``).

The front end writes three things into a workspace through the workspace's own routes: the profile snapshot, the
timezone and the update settings. The timezone is the browser's own. This route answers where the other two come
from on the desktop: the owning account's settings record, the release channel the shell is on, and the tier's
release feed. The backend itself writes none of them into a workspace that serves those routes, with one
exception: a workspace it creates is handed all three in its initial data (``build_initial_data_for_create``),
from the same sources, so that it holds them before any window opens it.
"""

import hashlib
import json
from datetime import datetime
from datetime import timezone
from typing import Final
from typing import assert_never

from flask import Blueprint
from flask import Response
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.minds.desktop_client.backup_provisioning import BackupSetupRequest
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.host_timezone import read_host_timezone
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.minds_config import WorkspaceAutoUpdateMode
from imbue.minds.desktop_client.minds_config import is_usable_update_window
from imbue.minds.desktop_client.responses import make_json_error_response
from imbue.minds.desktop_client.responses import make_response
from imbue.minds.desktop_client.session_store import get_owning_account_id_for_workspace
from imbue.minds.desktop_client.settings.resolve import resolve_auto_update_workspaces
from imbue.minds.desktop_client.settings.resolve import resolve_keybindings
from imbue.minds.desktop_client.settings.resolve import resolve_update_window
from imbue.minds.desktop_client.settings.storage import load_settings_context
from imbue.minds.desktop_client.state import DesktopClientState
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.desktop_client.update_channel import ReleaseChannel
from imbue.minds.desktop_client.update_channel import read_release_channel
from imbue.minds.desktop_client.update_channel import release_channel_name
from imbue.minds.desktop_client.workspace_initial_data import InitialDataUpdateSettings
from imbue.minds.desktop_client.workspace_initial_data import WorkspaceInitialData
from imbue.minds.desktop_client.workspace_initial_data import build_workspace_initial_data
from imbue.minds.desktop_client.workspace_profile_writer import build_profile_snapshot_document
from imbue.minds.desktop_client.workspace_profile_writer import profile_snapshot_content_hash
from imbue.mngr.primitives import AgentId

# A workspace refuses update settings that name a feed at any other address, so a tier configured with one
# hands a workspace none.
_FEED_SCHEMES_A_WORKSPACE_TAKES: Final[frozenset[str]] = frozenset({"http", "https"})


class HeldSettingsSource(FrozenModel):
    """What the owning account's settings say one workspace should hold (``HeldSettingsSource`` in the front end's
    ``platform/workspace/heldSettings.ts``, which is written by hand to match)."""

    profile_snapshot: dict[str, object] = Field(description="The profile snapshot document to write, whole")
    channel: str = Field(
        description="The release channel this app is on, which a workspace that holds no update settings is given"
    )
    feed_base_url: str = Field(description="Where the channels' files are read from; '' on a tier that publishes none")
    is_auto_update_enabled: bool = Field(description="Whether the account's workspaces arm their own updates")
    window_start_hour: int = Field(description="The hour of the owner's day an armed update may start from")
    window_end_hour: int = Field(description="The hour it may no longer start at")
    own_auto_update: bool | None = Field(
        description="The workspace's own auto-update answer as this app's configuration file keeps it; None when "
        "it keeps none"
    )
    own_window_start_hour: int | None = Field(
        description="The workspace's own update window as that file keeps it, the hour it starts from; None when "
        "the file keeps no window for it"
    )
    own_window_end_hour: int | None = Field(
        description="The hour that window ends at; None exactly when ``own_window_start_hour`` is"
    )


def _release_channel(state: DesktopClientState) -> ReleaseChannel:
    minds_config = state.minds_config
    if minds_config is None:
        return ReleaseChannel.STABLE
    client_env_config = state.client_env_config
    return read_release_channel(
        minds_config.data_dir,
        is_update_feed_configured=client_env_config is not None and client_env_config.update_feed_base_url is not None,
    )


def _feed_base_url(state: DesktopClientState) -> str:
    client_env_config = state.client_env_config
    if client_env_config is None or client_env_config.update_feed_base_url is None:
        return ""
    if client_env_config.update_feed_base_url.scheme not in _FEED_SCHEMES_A_WORKSPACE_TAKES:
        return ""
    # A bare origin gains a trailing slash as a URL; the workspace joins a file's name onto the base itself.
    return str(client_env_config.update_feed_base_url).rstrip("/")


class _OwnUpdateSettingsInConfig(FrozenModel):
    """What this app's configuration file keeps of one workspace's own update settings."""

    auto_update: bool | None = Field(description="Its own auto-update answer; None when the file keeps none")
    window: tuple[int, int] | None = Field(description="Its own hours [start, end); None when the file keeps none")


def _own_update_settings_in_config(minds_config: MindsConfig | None, agent_id: AgentId) -> _OwnUpdateSettingsInConfig:
    # CLEANUP: drop this (each answer is then always None, and the three fields can go from both sides) once
    # every workspace this desktop knows holds its own update settings, which is when the per-workspace settings
    # in config.toml (``updates.workspace_settings``) are removed.
    override = minds_config.get_workspace_auto_update_override(str(agent_id)) if minds_config is not None else None
    if override is None:
        return _OwnUpdateSettingsInConfig(auto_update=None, window=None)
    match override.mode:
        case WorkspaceAutoUpdateMode.CUSTOM_WINDOW:
            return _OwnUpdateSettingsInConfig(auto_update=True, window=override.window)
        case WorkspaceAutoUpdateMode.MANUAL:
            return _OwnUpdateSettingsInConfig(auto_update=False, window=None)
        case _ as unreachable:
            assert_never(unreachable)


def build_held_settings_source(
    state: DesktopClientState, agent_id: AgentId, written_at: datetime
) -> HeldSettingsSource:
    """What ``agent_id``'s owning account says the workspace should hold.

    The auto-update switch and the window are the account's own: a workspace's own answer and its own hours are
    separate fields, which the workspace keeps once it holds them.
    """
    account_id = get_owning_account_id_for_workspace(session_store=state.session_store, workspace_any_id=str(agent_id))
    settings_context = load_settings_context(state.minds_config, state.account_settings_store, account_id)
    window_start_hour, window_end_hour = resolve_update_window(settings_context)
    own = _own_update_settings_in_config(state.minds_config, agent_id)
    return HeldSettingsSource(
        profile_snapshot=build_profile_snapshot_document(
            account_id, state.device_id, written_at, resolve_keybindings(settings_context)
        ),
        channel=release_channel_name(_release_channel(state)),
        feed_base_url=_feed_base_url(state),
        is_auto_update_enabled=resolve_auto_update_workspaces(settings_context),
        window_start_hour=window_start_hour,
        window_end_hour=window_end_hour,
        own_auto_update=own.auto_update,
        own_window_start_hour=own.window[0] if own.window is not None else None,
        own_window_end_hour=own.window[1] if own.window is not None else None,
    )


def build_initial_data_for_create(
    state: DesktopClientState,
    # The account the workspace is created under; '' for a workspace under none.
    account_id: str,
    backup_request: BackupSetupRequest | None,
    written_at: datetime,
) -> WorkspaceInitialData:
    """What a workspace created now, under ``account_id``, is handed: the same account settings a window writes
    into a workspace it opens, this computer's timezone, and where the create sends the backups.

    Update settings whose window has no length are left out: a workspace refuses them, which would fail the
    create, and a window writes the account's settings into the workspace when it is opened.

    Raises what ``build_workspace_initial_data`` raises for a backup choice that cannot be handed over.
    """
    owning_account_id = account_id or LOCAL_PROFILE_USER_ID
    settings_context = load_settings_context(state.minds_config, state.account_settings_store, owning_account_id)
    window_start_hour, window_end_hour = resolve_update_window(settings_context)
    return build_workspace_initial_data(
        profile_snapshot=build_profile_snapshot_document(
            owning_account_id, state.device_id, written_at, resolve_keybindings(settings_context)
        ),
        timezone_name=read_host_timezone(),
        update_settings=(
            InitialDataUpdateSettings(
                channel=release_channel_name(_release_channel(state)),
                feed_base_url=_feed_base_url(state),
                is_auto_update_enabled=resolve_auto_update_workspaces(settings_context),
                window_start_hour=window_start_hour,
                window_end_hour=window_end_hour,
            )
            if is_usable_update_window(window_start_hour, window_end_hour)
            else None
        ),
        backup_request=backup_request,
    )


def held_settings_fingerprint(source: HeldSettingsSource) -> str:
    """A value that moves exactly when what a workspace should hold moves, whoever changed the account's settings.

    When the snapshot was written is left out, as it is where a snapshot is compared with the one stored.
    """
    stable = {
        **source.model_dump(mode="json", exclude={"profile_snapshot"}),
        "profile_snapshot": profile_snapshot_content_hash(source.profile_snapshot),
    }
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode("utf-8")).hexdigest()


def _handle_held_settings(agent_id: str) -> Response:
    if not is_ui_request_authenticated():
        return make_json_error_response("Not authenticated", 401)
    try:
        parsed_agent_id = AgentId(agent_id)
    except InvalidRandomIdError:
        return make_json_error_response("Unknown workspace", 404)
    source = build_held_settings_source(get_state(), parsed_agent_id, datetime.now(timezone.utc))
    return make_response(content=source.model_dump_json(), media_type="application/json")


def register_held_settings_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    blueprint.add_url_rule(
        "/api/workspaces/<agent_id>/held-settings", view_func=_handle_held_settings, methods=["GET"]
    )
