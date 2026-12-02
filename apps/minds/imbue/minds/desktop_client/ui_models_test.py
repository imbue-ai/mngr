import json

import pytest
from inline_snapshot import snapshot
from pydantic import ValidationError

from imbue.minds.desktop_client.system_interface_health import AgentHealth
from imbue.minds.desktop_client.ui_models import RemoteTileState
from imbue.minds.desktop_client.ui_models import UI_CLIENT_MESSAGE_ADAPTER
from imbue.minds.desktop_client.ui_models import UI_SCHEMA_VERSION
from imbue.minds.desktop_client.ui_models import UiClientStateMessage
from imbue.minds.desktop_client.ui_models import UiHealthMessage
from imbue.minds.desktop_client.ui_models import UiHelloMessage
from imbue.minds.desktop_client.ui_models import UiWireSchema
from imbue.minds.desktop_client.ui_models import UiWorkspaceEntry
from imbue.minds.desktop_client.ui_models import UiWorkspacesMessage


# FIXME: lol, what the hell is that record of changes?
#  also, this is a nightmare to merge
#  please break the history into something that merges more cleanly.
def test_schema_version_tracks_breaking_wire_changes() -> None:
    """Bumped to 2 when the inbox detail payload replaced its flat permission
    lists with server-grouped rows, to 3 when every offered connection started
    carrying how it is connected, and to 4 when the requests frame and the
    inbox list response dropped ``auto_open`` (and the predefined detail gained
    ``service_name``), to 5 when workspace entries replaced ``is_stale``
    with ``is_backend_unreachable``, to 6 when the snapshot gained a required
    ``environment`` frame carrying this device's own connectivity condition, to
    7 when that frame's state gained ``UNKNOWN`` (an unmeasured device is no
    longer reported as a fine one) alongside the workspace entries' new
    ``remote_kind`` and ``backup_access``, to 8 when the health frame replaced
    the ``is_restart_start_only`` boolean with a ``recovery_kind`` naming which
    of the two recoveries is running, renamed ``is_restart_a_no_op`` to
    ``is_recovery_a_no_op``, and let the two recovery health values shed their
    ``restart`` spelling for ``recovering`` / ``recovery_failed``, and to 9 when
    the snapshot gained a required ``workspace_updates`` frame: a window held
    open across any of these upgrades would otherwise reconnect and act on a
    payload it does not know -- for 3, by offering a browser sign-in to a
    service that has none; for 4, by expecting a field the server no longer
    sends; for 5, by reading a field that is gone and so never naming the
    backend its band is about; for 6 and 9, by reading a state off a snapshot
    field the older server does not send at all; for 7, by failing to parse the
    new condition and reading it as no condition at all, and by rendering every
    remote record as "on <device>" with no way in to its backups; and for 8, by
    reading a boolean where a string now sits, so every in-flight recovery would
    read as the neutral one and a user's own restart would never be named, by
    missing the renamed no-op field, so a machine that merely never answered
    would be badged as a restart that failed, and by matching neither recovery
    value, so an in-flight recovery would raise no band and a failed one no
    card, while the content stayed withheld either way; and to 10 when Local files
    became one row per shared path, carrying the access the agent holds and the
    sync running on it, in place of one row per granted permission name, so an
    older client reads a field that is gone and lists nothing at all where the
    user's shared paths used to be, and to 12 when the bootstrap seed gained a
    required ``is_onboarding_complete`` flag, and to 15 when a shared path's sync gained
    RESTARTING as a state -- an older client has no label for a value it has
    never seen, so a sync coming back up on a changed setting would show a
    blank status where it says what it is doing -- and to 16 when the three
    folder-sync routes moved out from under ``permissions/`` to their own
    ``folder-syncs/`` prefix, so an older window's clicks would post to URLs
    that are no longer registered and every one of them would 404, and to 17
    when a shared path gained ``sync_overlap_warning`` -- an older window drops
    it, so a folder another workspace also syncs would be offered with nothing
    said about it, and to 18 when a failed sync gained a retry route -- an
    older window has no way to ask for it, so a sync that failed on its own is
    a resting place it cannot leave, and to 19 when the sync state gained
    UNKNOWN -- an older window has no label for it, so a folder that should be
    syncing and is not would show a blank status, which is the very thing the
    state was added to stop, and to 20 when a shared path gained
    ``sync_unavailable_reason`` -- an older window drops it and so offers the
    option on folders that cannot have it, which is the silent refusal the
    field exists to prevent, and to 21 when the poll's rows gained
    ``overlap_warning`` -- an older window drops it and so keeps whatever
    warning it opened with, which is the staleness the field was added to
    end, and to 22 when a shared path lost ``is_directory`` -- nothing read it
    once the reason a folder cannot be synced was sent as a sentence, and an
    older window reads its absence as "not a folder" and hides the option on
    every row, and to 23 when the accounts frame gained the account list and
    ``/ui/api/accounts`` was removed -- an older window's Manage Accounts still
    fetches that route, and would say its accounts could not be loaded, and to
    24 when an update row gained ``dispatch_failure`` -- an older window drops
    it, so an update that never went out would leave the row saying nothing
    once its modal closed, which is the silence the field was added to end, and
    to 25 when a connection's desktop egress became a route set through
    ``desktop-egress-route`` -- an older window reads ``is_enabled`` off a
    setting that no longer has it, and posts to a toggle route that is no
    longer registered, and to 26 when the providers frame became an
    accounts-and-connections list (``accounts`` and ``device_providers``
    replacing the flat ``providers``), so a window on the old shape would
    render an empty panel and offer an Enable/Disable on rows that no longer
    exist, and to 27 when a remote tile's state became a ``RemoteTileState``
    pair (its state and the detail behind an error) and a connection row
    gained ``backend_label`` -- an older window reads an object where a string
    sat and so renders every remote tile's chip from ``[object Object]``, and
    to 28 when every window became one account's: the accounts frame dropped
    the install-wide default (``is_default``, ``account_email``,
    ``extra_account_count``) for the window's ``account_id`` and the
    signed-out accounts, the bootstrap seed gained a required ``account_id``,
    and the requests frame gained each request's workspace -- an older window
    labels its launcher from a field that is gone and never learns which
    account it shows, and to 29 when workspace entries gained ``is_owned``
    and the ``share`` object of a workspace shared with the account -- an
    older window would render someone else's workspace as the account's own
    and offer the owner-only controls on it, and to 30 when the snapshot
    gained a required ``device_resources`` frame (this computer's resource
    readings and warnings) -- an older window would read the warnings off a
    snapshot field the older server does not send, and to 31 when the
    ``workspace_updates`` frame of finished rows gave way to
    ``workspace_update_facts``, which the window composes its rows from -- an
    older window would wait for a frame the server no longer sends."""
    assert UI_SCHEMA_VERSION == 31


def test_hello_message_serializes_with_type_discriminator() -> None:
    # The version travels as a literal here, not as the constant the frame was
    # built from: comparing a field to the value just passed into it cannot
    # fail, whatever the constant becomes.
    frame = UiHelloMessage(schema_version=UI_SCHEMA_VERSION).model_dump_json()
    parsed = json.loads(frame)
    assert parsed == {"type": "hello", "schema_version": 31}


def test_workspaces_message_round_trips_through_json() -> None:
    message = UiWorkspacesMessage(
        workspaces=(
            UiWorkspaceEntry(
                id="agent-0123456789abcdef0123456789abcdef",
                name="my workspace",
                accent="#aabbcc",
                host_id="host-0123456789abcdef0123456789abcdef",
                supports_shutdown=True,
                liveness="RUNNING",
            ),
        ),
        destroying_agent_ids=("agent-ffffffffffffffffffffffffffffffff",),
        restorable_workspace_ids=("agent-0123456789abcdef0123456789abcdef",),
        remote_workspace_states={
            "agent-11111111111111111111111111111111": RemoteTileState(state="connecting", detail=None),
            "agent-22222222222222222222222222222222": RemoteTileState(state="error", detail="could not decrypt"),
        },
    )

    restored = UiWorkspacesMessage.model_validate_json(message.model_dump_json())

    assert restored == message
    assert restored.workspaces[0].supports_shutdown is True
    assert restored.workspaces[0].is_remote is False


def test_health_message_carries_enum_status_as_wire_string() -> None:
    frame = UiHealthMessage(agent_id="agent-abc", status=AgentHealth.RECOVERY_FAILED, error="boom").model_dump_json()
    parsed = json.loads(frame)
    assert parsed["status"] == "recovery_failed"
    assert parsed["error"] == "boom"


def test_client_message_adapter_parses_client_state() -> None:
    raw = json.dumps({"type": "client_state", "client_id": "win-1", "route": "/settings", "workspace_agent_id": None})
    parsed = UI_CLIENT_MESSAGE_ADAPTER.validate_json(raw)
    assert isinstance(parsed, UiClientStateMessage)
    assert parsed.route == "/settings"
    # A renderer from before window kinds and the lock relay still registers, as an unlocked main window.
    assert parsed.window_kind == "main"
    assert parsed.is_screen_locked is False


def test_client_message_adapter_rejects_server_message_types() -> None:
    with pytest.raises(ValidationError):
        UI_CLIENT_MESSAGE_ADAPTER.validate_json(json.dumps({"type": "hello", "schema_version": 1}))


def test_wire_schema_defs_inventory_is_stable() -> None:
    """The generated-TS contract: any def appearing/disappearing must be a conscious change."""
    schema = UiWireSchema.model_json_schema()
    assert sorted(schema["$defs"].keys()) == snapshot(
        [
            "AccountPanelState",
            "AgentHealth",
            "AlertSeverity",
            "AmountReading",
            "AutoUpdatePromptDecision",
            "BackupOperationStatusResponse",
            "BackupProgramFailureReason",
            "BackupSnapshotSummary",
            "ClientPermissionDecision",
            "ClientPermissionSource",
            "ConnectionPanelStatus",
            "CpuReading",
            "DeviceReadings",
            "DeviceResourceSettings",
            "DeviceResourceView",
            "DiscoveryHealth",
            "DiskReading",
            "EnvironmentCondition",
            "ErrorRemedy",
            "FolderSyncActivity",
            "FolderSyncConflict",
            "FolderSyncDirection",
            "FolderSyncState",
            "GaugeResource",
            "HostRecoveryKind",
            "KernelFixActivity",
            "KernelSecurityStatus",
            "MasterPasswordRefusal",
            "MasterPasswordRemovalBlocker",
            "MasterPasswordRemovalBlockerKind",
            "MasterPasswordState",
            "NotificationDestination",
            "NotificationKind",
            "NotificationOutcome",
            "OperationFailureReason",
            "PreviousBackupRepository",
            "ProviderPanelStatus",
            "RecoveryFailureCause",
            "RemoteTileState",
            "ResourceAlert",
            "UiAccountEntry",
            "UiAccountProvidersEntry",
            "UiAccountSettings",
            "UiAccountSettingsWrite",
            "UiAccountsMessage",
            "UiBackupExportsInFlight",
            "UiBackupVerificationWritten",
            "UiBootstrap",
            "UiBootstrapSeed",
            "UiBringAppToFrontMessage",
            "UiClientPermissionDecision",
            "UiClientPermissionRow",
            "UiClientPermissionWriteRequest",
            "UiClientPermissions",
            "UiClientStateMessage",
            "UiConnectionEntry",
            "UiDeviceResourcesMessage",
            "UiDiscoveryHealthMessage",
            "UiEnvironmentMessage",
            "UiFolderSyncCensus",
            "UiFolderSyncDiscardCopyRequest",
            "UiFolderSyncRetryRequest",
            "UiFolderSyncRow",
            "UiFolderSyncToggleRequest",
            "UiFolderSyncs",
            "UiHealthMessage",
            "UiHelloMessage",
            "UiMasterPasswordRefusal",
            "UiMasterPasswordStatus",
            "UiMasterPasswordWrite",
            "UiNotificationEntry",
            "UiNotificationsMessage",
            "UiOpenHelpMessage",
            "UiPathSync",
            "UiProfileEvent",
            "UiProfileEventKind",
            "UiProfileEventsBatch",
            "UiProfilingBootstrap",
            "UiProviderEntry",
            "UiProvidersMessage",
            "UiReloadMessage",
            "UiRequestsMessage",
            "UiRouteAccountResponse",
            "UiSharedWorkspace",
            "UiSharedWorkspaceOwner",
            "UiSharedWorkspaceTarget",
            "UiSnapshot",
            "UiSwitchAccountRequest",
            "UiSwitchAccountResponse",
            "UiUpdateRowState",
            "UiWindowKind",
            "UiWorkspaceApp",
            "UiWorkspaceAutoUpdateOverride",
            "UiWorkspaceEntry",
            "UiWorkspaceKernel",
            "UiWorkspaceRefreshMessage",
            "UiWorkspaceStoppedMessage",
            "UiWorkspaceUpdate",
            "UiWorkspaceUpdateFacts",
            "UiWorkspaceUpdateFactsMessage",
            "UiWorkspaceUpdatesMessage",
            "UiWorkspacesMessage",
            "UpdateActivity",
            "UpdateAvailability",
            "UpdateDispatchFailure",
            "UpdateSkipReason",
            "UpdateStartedBy",
            "UpdateUnknownReason",
            "UpdateVerdict",
            "WorkspaceAutoUpdateMode",
            "WorkspaceBackupsResponse",
            "WorkspaceUpdateAction",
            "WorkspaceUpdateChannelVersion",
            "WorkspaceUpdateRun",
            "WorkspaceUpdateSchedule",
            "WorkspaceUpdateSettings",
            "WorkspaceUpdateStartAttempt",
            "WorkspaceUpdateStartFailure",
            "WorkspaceUpdateState",
        ]
    )


def test_wire_schema_generation_is_deterministic() -> None:
    first = json.dumps(UiWireSchema.model_json_schema(), sort_keys=True)
    second = json.dumps(UiWireSchema.model_json_schema(), sort_keys=True)
    assert first == second
