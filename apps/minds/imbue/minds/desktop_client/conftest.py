import base64
import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final
from uuid import uuid4

import pytest
from flask import Flask
from flask.testing import FlaskClient
from pydantic import AnyUrl
from pydantic import ConfigDict
from pydantic import Field
from pydantic import SecretStr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.secret_wrapping import SecretWrappingError
from imbue.imbue_common.secret_wrapping import compute_key_check
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.imbue_common.secret_wrapping import generate_dek
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.app import create_desktop_client
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backend_resolver import ParsedAgentsResult
from imbue.minds.desktop_client.backend_resolver import ServiceLogRecord
from imbue.minds.desktop_client.backend_resolver import ServiceShareKind
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.backend_resolver import parse_agents_from_json
from imbue.minds.desktop_client.backend_resolver import parse_service_log_records
from imbue.minds.desktop_client.connections.account_lifecycle import list_signed_in_accounts_from_session_store
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.data_types import ConnectionCredentials
from imbue.minds.desktop_client.connections.data_types import SignedInAccount
from imbue.minds.desktop_client.connections.primitives import CONNECTION_DOCUMENT_KIND
from imbue.minds.desktop_client.connections.primitives import ConnectionBackend
from imbue.minds.desktop_client.connections.primitives import ConnectionId
from imbue.minds.desktop_client.connections.provider_settings import ProviderSettingsMaterializer
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.cookie_manager import create_session_cookie
from imbue.minds.desktop_client.dek_store import delete_dek
from imbue.minds.desktop_client.dek_store import unwrap_bundle_json
from imbue.minds.desktop_client.dek_store import wrap_dek_to_bundle_json
from imbue.minds.desktop_client.dek_store import write_bundle_mirror
from imbue.minds.desktop_client.dek_store import write_dek
from imbue.minds.desktop_client.imbue_cloud_cli import AuthRefreshOutcome
from imbue.minds.desktop_client.imbue_cloud_cli import BackupRepositoryCredentials
from imbue.minds.desktop_client.imbue_cloud_cli import BackupRepositoryInfo
from imbue.minds.desktop_client.imbue_cloud_cli import BackupStorageUsage
from imbue.minds.desktop_client.imbue_cloud_cli import BrowserSessionCodeCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import IdentityRefreshCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudAuthAccount
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudAuthSession
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudDefaultKeyUnavailableCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudKeyBundleChangedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudKeyNotCurrentCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudLeaseActiveCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudMasterPasswordRequiredCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudQuotaExceededCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudRecordFormatTooNewCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSealedBlobsChangedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudShareRefusedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSyncConflictCliError
from imbue.minds.desktop_client.imbue_cloud_cli import InvitationCliResult
from imbue.minds.desktop_client.imbue_cloud_cli import InvitationOutcomeCliEntry
from imbue.minds.desktop_client.imbue_cloud_cli import MachineSizeCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import MobileAccessLinkCliResult
from imbue.minds.desktop_client.imbue_cloud_cli import R2BucketInfo
from imbue.minds.desktop_client.imbue_cloud_cli import SealedBlobsCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import SealedDocumentBlobCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import SealedRecordBlobCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import ShareCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import ShareCliRelayEndpoint
from imbue.minds.desktop_client.imbue_cloud_cli import ShareGrantsPushCliResult
from imbue.minds.desktop_client.imbue_cloud_cli import SharedWithMeListingCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import SharedWithMeMatchCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import SharedWithMeOwnerCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import SharedWithMeShareCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import SharedWithMeTargetCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import SyncRecordsPullResult
from imbue.minds.desktop_client.imbue_cloud_cli import UserIdentityCliInfo
from imbue.minds.desktop_client.latchkey.local_doorway import LocalDoorway
from imbue.minds.desktop_client.latchkey.permission_overview import clear_service_sign_in_options_cache
from imbue.minds.desktop_client.latchkey_auto_register import LatchkeyAutoRegister
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.mock_local_prerequisites_test import FakeHostProbe
from imbue.minds.desktop_client.notification import NotificationDispatcher
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.share_targets import WHOLE_MACHINE_SERVICE
from imbue.minds.desktop_client.shared_with_me_store import SHARED_WITH_ME_DOCUMENT_KIND
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeDocumentStore
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeStore
from imbue.minds.desktop_client.supertokens_routes import _web_login_flows
from imbue.minds.desktop_client.supertokens_routes import _web_login_flows_lock
from imbue.minds.desktop_client.sync_scheduler import WorkspaceSyncScheduler
from imbue.minds.desktop_client.testing import FAKE_BACKUP_STORE_URL
from imbue.minds.desktop_client.testing import FAKE_BACKUP_USER_SEGMENT
from imbue.minds.desktop_client.testing import FakeLeasingWorkspace
from imbue.minds.desktop_client.testing import StagedTimezonePaths
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.minds.desktop_client.testing import install_fake_leasing_workspace
from imbue.minds.desktop_client.testing import stage_timezone_paths
from imbue.minds.desktop_client.workspace_record_store import ReplicaRecord
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.desktop_client.workspace_record_store import encode_encrypted_secrets
from imbue.minds.primitives import ServiceName
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.minds.workspace_programs.workspace_timezone import ZONEINFO_DIR
from imbue.mngr.api.discovery_events import DiscoveredProvider
from imbue.mngr.api.discovery_events import DiscoveryError
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr_imbue_cloud.errors import GRANTS_REFUSED_CODE
from imbue.mngr_imbue_cloud.errors import SHARED_WITH_ME_UNAVAILABLE_CODE
from imbue.mngr_imbue_cloud.wire_types import SUPPORTED_RECORD_FORMAT

DEFAULT_SERVICE_NAME: ServiceName = ServiceName("web")

FAKE_CONNECTOR_URL: AnyUrl = AnyUrl("https://test--rsc-api.modal.run")

# The relay set the fake CLIs hand out for a share (one us1 relay, matching
# the workspace domains the fakes build).
TEST_RELAY_ENDPOINTS: tuple[ShareCliRelayEndpoint, ...] = (
    ShareCliRelayEndpoint(relay_id="relay-" + "1" * 16, endpoint="relay-us1.shares.example:7000"),
)


# What the connector stores for the fields a first push of a record leaves out.
_ABSENT_SYNC_RECORD_FIELDS: Final[Mapping[str, object]] = {
    "color": None,
    "hosting_device_id": None,
    "device_label": "",
    "restored_from_host_id": None,
    "backup_bucket": None,
    "encrypted_secrets": None,
}


def _sync_record_as_answered(stored: Mapping[str, object]) -> dict[str, object]:
    """A stored record as the connector answers it: no answer carries where the backups live."""
    return {name: value for name, value in stored.items() if name != "backup_bucket"}


def _is_imbue_cloud_record_to_the_connector(provider_kind: object) -> bool:
    """The connector's own reading of a record's provider, which the fake keeps apart from the client's."""
    return provider_kind == "imbue_cloud" or str(provider_kind).startswith("imbue_cloud_")


class FakeImbueCloudCli(ImbueCloudCli):
    """In-memory test double for :class:`ImbueCloudCli`.

    Tests register accounts via :meth:`set_accounts` /
    :meth:`add_account`; :meth:`auth_list` reads them and
    :meth:`auth_signout` drops one. Other
    subprocess-driven methods on the real CLI keep their default
    implementations and will spawn ``mngr imbue_cloud …`` if a test
    invokes them, so prefer narrower stubs when those paths matter.

    The ``mngr_caller`` defaults to a :class:`RecordingMngrCaller` (rather than
    the process-wide warm-process caller) so any code that reaches through
    ``cli.mngr_caller`` is a fast in-memory no-op instead of spawning a real
    ``mngr`` process.
    """

    # The ``*_error_to_raise`` fields hold exception instances, which pydantic
    # cannot schema-generate; allow arbitrary types for this test double.
    model_config = ConfigDict(frozen=False, extra="forbid", arbitrary_types_allowed=True)

    mngr_caller: MngrCaller = Field(default_factory=RecordingMngrCaller)
    accounts_to_return: list[ImbueCloudAuthAccount] = Field(default_factory=list)
    login_session_to_return: ImbueCloudAuthSession | None = Field(
        default=None, description="Session auth_login returns; raises ImbueCloudCliError when unset"
    )
    login_url_to_write: str = Field(
        default="https://accounts.example.com/login?next=%2Faccounts%2Fauthorize",
        description="Sign-in URL auth_login writes to its url_file (the copy-the-link fallback)",
    )
    login_error_to_raise: Exception | None = Field(
        default=None, description="Error auth_login raises instead of returning a session, when set"
    )
    is_auth_list_failing: bool = Field(
        default=False,
        description="When True, auth_list raises ImbueCloudCliError (simulates a transient subprocess failure)",
    )
    is_auth_signout_failing: bool = Field(
        default=False, description="When True, auth_signout raises ImbueCloudCliError and the account stays signed in"
    )
    shares_by_account: dict[str, dict[str, str]] = Field(
        default_factory=dict, description="account email -> {host_id: share state}"
    )
    deleted_share_host_ids: list[str] = Field(
        default_factory=list, description="Every host id delete_share was called with, in order"
    )
    is_share_lookup_failing: bool = Field(
        default=False,
        description="When True, get_share_status raises ImbueCloudCliError (simulates a connector hiccup)",
    )
    create_share_error_to_raise: ImbueCloudCliError | None = Field(
        default=None,
        description=(
            "Error create_share raises instead of creating a share, when set (an ImbueCloudQuotaExceededCliError "
            "plays the connector's structured quota refusal); honored by every create_share override"
        ),
    )
    relays_to_return: dict[str, tuple[str, ...]] = Field(
        default_factory=dict,
        description=(
            "Relay map list_share_relays returns. Empty (the default) makes the "
            "latency-based region picker a no-op, so tests never probe the network."
        ),
    )

    def auth_list(self) -> list[ImbueCloudAuthAccount]:
        if self.is_auth_list_failing:
            raise ImbueCloudCliError("fake transient auth list failure")
        return list(self.accounts_to_return)

    auth_refresh_outcome_to_return: AuthRefreshOutcome = Field(
        default=AuthRefreshOutcome.REFRESHED, description="What auth_refresh_outcome reports for every account"
    )
    refreshed_accounts: list[str] = Field(
        default_factory=list, description="Every account auth_refresh_outcome was called with, in order"
    )
    is_verified_error_cleared_by_refresh: bool = Field(
        default=False,
        description="When True, an auth_refresh_outcome answering REFRESHED clears is_verified_error_to_raise",
    )
    signed_out_accounts: list[str] = Field(
        default_factory=list, description="Every account auth_signout was called with, in order"
    )

    def auth_refresh_outcome(self, account: str) -> AuthRefreshOutcome:
        self.refreshed_accounts.append(account)
        if (
            self.is_verified_error_cleared_by_refresh
            and self.auth_refresh_outcome_to_return == AuthRefreshOutcome.REFRESHED
        ):
            self.is_verified_error_to_raise = None
        return self.auth_refresh_outcome_to_return

    identity_at_connector_by_email: dict[str, tuple[str | None, str | None]] = Field(
        default_factory=dict,
        description=(
            "account email -> the (display name, profile picture URL) the connector holds for it; for an "
            "account absent here the connector holds what the account's session already says"
        ),
    )
    identity_refreshed_accounts: list[str] = Field(
        default_factory=list, description="Every account auth_refresh_identity was called with, in order"
    )
    is_identity_refresh_failing: bool = Field(
        default=False, description="When True, auth_refresh_identity raises ImbueCloudCliError (connector down)"
    )

    def auth_refresh_identity(self, account: str) -> IdentityRefreshCliInfo:
        """Answer as the plugin does: the account's session takes the connector's name and picture where either differs."""
        self.identity_refreshed_accounts.append(account)
        if self.is_identity_refresh_failing:
            raise ImbueCloudCliError("auth refresh-identity failed: fake identity refresh failure")
        session = next((entry for entry in self.accounts_to_return if entry.email == account), None)
        if session is None:
            raise ImbueCloudCliError(f"auth refresh-identity failed: No imbue_cloud session for account {account}.")
        held = (session.display_name, session.profile_picture_url)
        display_name, profile_picture_url = self.identity_at_connector_by_email.get(account, held)
        is_changed = (display_name, profile_picture_url) != held
        if is_changed:
            renamed_session = session.model_copy_update(
                to_update(session.field_ref().display_name, display_name),
                to_update(session.field_ref().profile_picture_url, profile_picture_url),
            )
            self.accounts_to_return = [
                renamed_session if entry.email == account else entry for entry in self.accounts_to_return
            ]
        return IdentityRefreshCliInfo(
            user_id=session.user_id,
            email=session.email,
            display_name=display_name,
            profile_picture_url=profile_picture_url,
            is_changed=is_changed,
        )

    def auth_signout(self, account: str) -> None:
        self.signed_out_accounts.append(account)
        if self.is_auth_signout_failing:
            raise ImbueCloudCliError("fake auth signout failure")
        self.remove_account_by_email(account)

    def remove_account_by_email(self, email: str) -> None:
        self.accounts_to_return = [a for a in self.accounts_to_return if a.email != email]

    def auth_login(
        self,
        success_redirect_url: str | None = None,
        url_file: Path | None = None,
    ) -> ImbueCloudAuthSession:
        if url_file is not None:
            url_file.write_text(self.login_url_to_write + "\n")
        if self.login_error_to_raise is not None:
            raise self.login_error_to_raise
        session = self.login_session_to_return
        if session is None:
            raise ImbueCloudCliError("auth login: no fake login session configured on FakeImbueCloudCli")
        # The real plugin writes the session to its state dir (replacing any earlier one for the
        # same user), so the account is listed once from then on.
        self.remove_account(session.user_id)
        self.add_account(user_id=session.user_id, email=session.email, display_name=session.display_name)
        return session

    def set_accounts(self, accounts: list[ImbueCloudAuthAccount]) -> None:
        self.accounts_to_return = list(accounts)

    def add_account(
        self,
        user_id: str,
        email: str,
        display_name: str | None = None,
        is_active: bool = False,
        profile_picture_url: str | None = None,
    ) -> None:
        self.accounts_to_return.append(
            ImbueCloudAuthAccount(
                user_id=user_id,
                email=email,
                display_name=display_name,
                profile_picture_url=profile_picture_url,
                is_active=is_active,
            )
        )

    def remove_account(self, user_id: str) -> None:
        self.accounts_to_return = [a for a in self.accounts_to_return if a.user_id != user_id]

    # In-memory machine shares (drives the teardown tests)

    def add_share(self, account: str, host_id: str) -> None:
        self.shares_by_account.setdefault(account, {})[host_id] = "active"

    def _raise_create_share_error_if_configured(self) -> None:
        if self.create_share_error_to_raise is not None:
            raise self.create_share_error_to_raise

    def create_share(
        self,
        *,
        account: str,
        host_id: str,
        entry_label: str | None = None,
        preferred_region: str | None = None,
        workspace_id: str | None = None,
    ) -> ShareCliInfo:
        self._raise_create_share_error_if_configured()
        return super().create_share(
            account=account,
            host_id=host_id,
            entry_label=entry_label,
            preferred_region=preferred_region,
            workspace_id=workspace_id,
        )

    def get_share_status(self, *, account: str, host_id: str) -> ShareCliInfo | None:
        if self.is_share_lookup_failing:
            raise ImbueCloudCliError("fake transient share lookup failure")
        state = self.shares_by_account.get(account, {}).get(host_id)
        if state is None:
            return None
        return ShareCliInfo(
            host_id=host_id,
            workspace_domain=f"{host_id}.owner1234.us1.shares.example",
            region="us1",
            state=state,
            relay_endpoints=TEST_RELAY_ENDPOINTS,
        )

    def delete_share(self, *, account: str, host_id: str) -> None:
        self.deleted_share_host_ids.append(host_id)
        self.shares_by_account.get(account, {}).pop(host_id, None)

    def list_share_relays(self, *, account: str) -> dict[str, tuple[str, ...]]:
        return {region: tuple(endpoints) for region, endpoints in self.relays_to_return.items()}

    # The invitation surface (specs/inviting-granted-visitors/spec.md)

    pushed_grants_documents: list[tuple[str, str, dict[str, Any]]] = Field(
        default_factory=list, description="(account email, host id, document) for every push_share_grants call"
    )
    is_grants_push_failing: bool = Field(
        default=False, description="When True, push_share_grants raises ImbueCloudCliError (connector down)"
    )
    grants_push_refusals: list[dict[str, str]] = Field(
        default_factory=list,
        description="When set, push_share_grants refuses with grants_refused naming these entries",
    )
    invite_calls: list[dict[str, Any]] = Field(
        default_factory=list, description="Every invite_grantee call's arguments"
    )
    invite_results: list[InvitationCliResult | ImbueCloudCliError] = Field(
        default_factory=list,
        description="What invite_grantee answers, consumed in order (the last repeats); an error is raised",
    )
    invitation_outcomes_to_return: list[InvitationOutcomeCliEntry] = Field(
        default_factory=list, description="What list_invitation_outcomes answers"
    )
    invitation_outcomes_error_to_raise: ImbueCloudCliError | None = Field(
        default=None, description="When set, list_invitation_outcomes raises it"
    )
    identities_to_return: list[UserIdentityCliInfo] | None = Field(
        default=None,
        description=(
            "The granted accounts' records push_share_grants answers; None plays a connector that does not say"
        ),
    )

    def push_share_grants(
        self, *, account: str, host_id: str, document: Mapping[str, Any]
    ) -> ShareGrantsPushCliResult:
        """Answer as the connector does: refuse an unpublished share, else carry its status beside the count."""
        if self.is_grants_push_failing:
            raise ImbueCloudCliError("fake grants push failure")
        if self.grants_push_refusals:
            refused = ImbueCloudShareRefusedCliError("shares push-grants: the connector refused the grants")
            refused.code = GRANTS_REFUSED_CODE
            refused.refusals = tuple(dict(entry) for entry in self.grants_push_refusals)
            raise refused
        share = self.share_as_the_connector_holds_it(account=account, host_id=host_id)
        if share is None or share.state != "active":
            refused = ImbueCloudShareRefusedCliError("shares push-grants: the workspace is unpublished")
            refused.code = "not_published"
            raise refused
        self.pushed_grants_documents.append((account, host_id, dict(document)))
        return ShareGrantsPushCliResult(
            appended=1,
            share=share,
            outcomes=tuple(self.invitation_outcomes_to_return),
            identities=tuple(self.identities_to_return) if self.identities_to_return is not None else None,
        )

    def share_as_the_connector_holds_it(self, *, account: str, host_id: str) -> ShareCliInfo | None:
        """The share a push answers with: the status document, read without counting as a status read."""
        return self.get_share_status(account=account, host_id=host_id)

    def invite_grantee(
        self,
        *,
        account: str,
        host_id: str,
        user_id: str | None,
        email: str | None,
        app: str | None,
        link: str | None,
        workspace_name: str | None,
        app_display_name: str | None,
    ) -> InvitationCliResult:
        self.invite_calls.append(
            {
                "account": account,
                "host_id": host_id,
                "user_id": user_id,
                "email": email,
                "app": app,
                "link": link,
                "workspace_name": workspace_name,
                "app_display_name": app_display_name,
            }
        )
        if not self.invite_results:
            return InvitationCliResult(outcome="invited", invited_at="2026-09-30T12:00:00+00:00")
        result = self.invite_results.pop(0) if len(self.invite_results) > 1 else self.invite_results[0]
        if isinstance(result, ImbueCloudCliError):
            raise result
        return result

    mobile_access_link_calls: list[dict[str, Any]] = Field(
        default_factory=list, description="Every send_mobile_access_link call's arguments"
    )
    mobile_access_link_results: list[MobileAccessLinkCliResult | ImbueCloudCliError] = Field(
        default_factory=list,
        description="What send_mobile_access_link answers, consumed in order (the last repeats); an error is raised",
    )

    def send_mobile_access_link(
        self, *, account: str, host_id: str, link: str | None, workspace_name: str | None, app_name: str | None
    ) -> MobileAccessLinkCliResult:
        self.mobile_access_link_calls.append(
            {
                "account": account,
                "host_id": host_id,
                "link": link,
                "workspace_name": workspace_name,
                "app_name": app_name,
            }
        )
        if not self.mobile_access_link_results:
            return MobileAccessLinkCliResult(
                outcome="sent", recipient_email=account, sent_at="2026-09-30T12:00:00+00:00"
            )
        result = (
            self.mobile_access_link_results.pop(0)
            if len(self.mobile_access_link_results) > 1
            else self.mobile_access_link_results[0]
        )
        if isinstance(result, ImbueCloudCliError):
            raise result
        return result

    def list_invitation_outcomes(self, *, account: str, host_id: str) -> list[InvitationOutcomeCliEntry]:
        if self.invitation_outcomes_error_to_raise is not None:
            raise self.invitation_outcomes_error_to_raise
        return list(self.invitation_outcomes_to_return)

    # The recipient's side of sharing (specs/shared-with-me/spec.md)

    shared_with_me_by_email: dict[str, SharedWithMeListingCliInfo] = Field(
        default_factory=dict,
        description="account email -> the listing shares shared-with-me answers (absent means an empty listing)",
    )
    shared_with_me_fetch_count: int = Field(default=0, description="How many times list_shared_with_me ran")
    is_shared_with_me_failing: bool = Field(
        default=False, description="When True, list_shared_with_me raises ImbueCloudCliError (connector down)"
    )
    is_shared_with_me_unavailable: bool = Field(
        default=False,
        description="When True, list_shared_with_me refuses with shared_with_me_unavailable (an old connector)",
    )
    browser_session_codes_minted: list[str] = Field(
        default_factory=list, description="Every account a browser session code was minted for, in order"
    )
    is_browser_session_code_failing: bool = Field(
        default=False, description="When True, mint_browser_session_code raises ImbueCloudCliError"
    )

    def list_shared_with_me(self, *, account: str) -> SharedWithMeListingCliInfo:
        self.shared_with_me_fetch_count += 1
        if self.is_shared_with_me_failing:
            raise ImbueCloudCliError("fake shared-with-me listing failure")
        if self.is_shared_with_me_unavailable:
            refused = ImbueCloudShareRefusedCliError("shares shared-with-me: the connector predates the listing")
            refused.code = SHARED_WITH_ME_UNAVAILABLE_CODE
            raise refused
        return self.shared_with_me_by_email.get(account, SharedWithMeListingCliInfo(matches=(), shares=()))

    def mint_browser_session_code(self, *, account: str) -> BrowserSessionCodeCliInfo:
        if self.is_browser_session_code_failing:
            raise ImbueCloudCliError("fake browser session code failure")
        self.browser_session_codes_minted.append(account)
        return BrowserSessionCodeCliInfo(code=f"code-{len(self.browser_session_codes_minted)}", expires_in_seconds=60)

    # In-memory backup store (drives the provisioning, trim, reaper, and migration tests)

    backup_usage_results: list[BackupStorageUsage] = Field(
        default_factory=list,
        description="Queue of get_backup_usage results, consumed in order (the last entry repeats)",
    )
    backup_repositories: list[BackupRepositoryInfo] = Field(
        default_factory=list, description="What list_backup_repositories answers, every account"
    )
    backup_store_url: str = Field(
        default=FAKE_BACKUP_STORE_URL,
        description="Origin the fake mints repository URLs under (rest:<origin>/<user>/<workspace>/)",
    )
    backup_user_segment: str = Field(
        default=FAKE_BACKUP_USER_SEGMENT,
        description="The user path segment the fake mints repository URLs under",
    )
    created_backup_repositories: list[str] = Field(
        default_factory=list, description="Every workspace id create_backup_repository was called with, in order"
    )
    destroyed_backup_repositories: list[str] = Field(
        default_factory=list, description="Every workspace id destroy_backup_repository was called with, in order"
    )
    frozen_buckets: list[str] = Field(
        default_factory=list, description="Every legacy bucket short name freeze_bucket was called with, in order"
    )
    freeze_error_to_raise: ImbueCloudCliError | None = Field(
        default=None, description="When set, freeze_bucket raises this after recording the call"
    )
    legacy_bucket_names: list[str] = Field(
        default_factory=list,
        description="The legacy bucket short names get_bucket_info finds; any other name is not found",
    )
    backup_mint_count: int = Field(default=0, description="How many tokens the fake has minted (makes each unique)")

    def _mint_backup_credentials(self, workspace_id: str) -> BackupRepositoryCredentials:
        self.backup_mint_count += 1
        return BackupRepositoryCredentials(
            workspace_id=workspace_id,
            repository_url=f"rest:{self.backup_store_url}/{self.backup_user_segment}/{workspace_id}/",
            rest_username=workspace_id,
            rest_password=SecretStr(f"fake-token-{self.backup_mint_count}"),
        )

    def create_backup_repository(self, *, account: str, workspace_id: str) -> BackupRepositoryCredentials:
        self.created_backup_repositories.append(workspace_id)
        if all(info.workspace_id != workspace_id for info in self.backup_repositories):
            self.backup_repositories.append(
                BackupRepositoryInfo(
                    workspace_id=workspace_id,
                    repository_url=f"rest:{self.backup_store_url}/{self.backup_user_segment}/{workspace_id}/",
                    used_bytes=0,
                    created_at="2026-01-01T00:00:00+00:00",
                )
            )
        return self._mint_backup_credentials(workspace_id)

    is_backup_repository_listing_failing: bool = Field(
        default=False,
        description="When True, list_backup_repositories raises ImbueCloudCliError (connector unreachable)",
    )

    def list_backup_repositories(self, account: str) -> list[BackupRepositoryInfo]:
        if self.is_backup_repository_listing_failing:
            raise ImbueCloudCliError("backup-repo list: connector unreachable")
        return list(self.backup_repositories)

    def destroy_backup_repository(self, account: str, workspace_id: str) -> None:
        self.destroyed_backup_repositories.append(workspace_id)
        self.backup_repositories = [info for info in self.backup_repositories if info.workspace_id != workspace_id]

    def get_backup_usage(self, account: str) -> BackupStorageUsage:
        if not self.backup_usage_results:
            raise ImbueCloudCliError("backup-repo usage: no fake results configured on FakeImbueCloudCli")
        if len(self.backup_usage_results) > 1:
            return self.backup_usage_results.pop(0)
        return self.backup_usage_results[0]

    def freeze_bucket(self, account: str, name: str) -> None:
        self.frozen_buckets.append(name)
        if self.freeze_error_to_raise is not None:
            raise self.freeze_error_to_raise

    def get_bucket_info(self, account: str, name: str) -> R2BucketInfo:
        if name not in self.legacy_bucket_names:
            # The plugin CLI's stderr for a bucket the connector no longer has.
            error = ImbueCloudCliError(f"bucket info: 'Bucket not found: {name}'")
            error.stderr = json.dumps(
                {"error": f"Bucket not found: {name}", "error_class": "ImbueCloudBucketNotFoundError"}
            )
            raise error
        return R2BucketInfo(bucket_name=name, s3_endpoint=AnyUrl("https://acct.r2.cloudflarestorage.com"))

    # In-memory machine listing (drives the stop-kind tracker)

    machines: list[MachineSizeCliInfo] = Field(
        default_factory=list, description="The machines list_machines and show_machine answer from, every account"
    )
    is_machine_listing_failing: bool = Field(
        default=False, description="When True, list_machines raises ImbueCloudCliError (connector unreachable)"
    )
    machine_list_call_count: int = Field(default=0, description="How many times list_machines was called")
    machine_show_call_count: int = Field(default=0, description="How many times show_machine was called")

    def list_machines(self, account: str) -> list[MachineSizeCliInfo]:
        self.machine_list_call_count += 1
        if self.is_machine_listing_failing:
            raise ImbueCloudCliError("machines show: connector unreachable (fake)")
        return list(self.machines)

    def show_machine(self, account: str, machine_ref: str) -> MachineSizeCliInfo | None:
        self.machine_show_call_count += 1
        return next((machine for machine in self.machines if machine.host_id == machine_ref), None)

    resize_calls: list[tuple[str, str, int | None, int | None]] = Field(
        default_factory=list, description="Every resize_machine call: (account, machine ref, units, disk GB)"
    )
    resize_error_to_raise: Exception | None = Field(
        default=None, description="Error resize_machine raises instead of recording the targets, when set"
    )

    def resize_machine(
        self, account: str, machine_ref: str, target_memory_units: int | None, target_disk_gb: int | None
    ) -> MachineSizeCliInfo:
        self.resize_calls.append((account, machine_ref, target_memory_units, target_disk_gb))
        if self.resize_error_to_raise is not None:
            raise self.resize_error_to_raise
        machine = next((entry for entry in self.machines if entry.host_id == machine_ref), None)
        if machine is None:
            raise ImbueCloudCliError(f"machines resize: no machine matches {machine_ref!r} (fake)")
        # The connector's semantics: a target equal to the current size clears that dimension.
        recorded = machine.model_copy_update(
            to_update(
                machine.field_ref().target_memory_units,
                None
                if target_memory_units is None or target_memory_units == machine.memory_units
                else target_memory_units,
            ),
            to_update(
                machine.field_ref().target_disk_gb,
                None if target_disk_gb is None or target_disk_gb == machine.disk_gb else target_disk_gb,
            ),
        )
        stamped = recorded.model_copy_update(
            to_update(
                recorded.field_ref().is_restart_needed_to_apply,
                recorded.target_memory_units is not None or recorded.target_disk_gb is not None,
            )
        )
        self.machines = [stamped if entry.host_id == machine_ref else entry for entry in self.machines]
        return stamped

    # In-memory workspace-sync backend (mirrors the connector's semantics)

    sync_records_by_email: dict[str, dict[str, dict[str, object]]] = Field(
        default_factory=dict, description="email -> workspace id -> wire record (the fake server state)"
    )
    sync_bundle_by_email: dict[str, dict[str, object]] = Field(
        default_factory=dict, description="email -> key bundle (the fake server state)"
    )
    is_sync_offline: bool = Field(default=False, description="When True, every sync call raises (connector down)")
    lease_holding_workspace_ids: set[str] = Field(
        default_factory=set,
        description="Workspace ids whose record delete the fake connector refuses with lease_active (a live lease)",
    )

    def _check_sync_online(self, command_repr: str) -> None:
        if self.is_sync_offline:
            raise ImbueCloudCliError(f"{command_repr}: connector unreachable (fake offline)")

    shared_agent_ids_by_email: dict[str, set[str]] = Field(
        default_factory=dict, description="email -> agent ids the fake connector's shares index lists as shared"
    )

    def sync_records_pull(self, account: str) -> SyncRecordsPullResult:
        self._check_sync_online("sync records pull")
        listing = self.shared_with_me_by_email.get(account)
        return SyncRecordsPullResult(
            records=tuple(
                _sync_record_as_answered(record) for record in self.sync_records_by_email.get(account, {}).values()
            ),
            shared_agent_ids=tuple(sorted(self.shared_agent_ids_by_email.get(account, set()))),
            shared_with_me_matches=listing.matches if listing is not None else None,
        )

    def sync_record_push(self, account: str, record: Mapping[str, object]) -> dict[str, object]:
        self._check_sync_online("sync records push")
        # Mirrors the workspace-keyed connector: one row per workspace id,
        # host_id is a mutable attribute, CAS on the row's revision, and a
        # field the request leaves out keeps its stored value.
        # A stored row of a newer format outranks the CAS, and the checks a
        # sealed part is held to come last, as the connector orders them.
        by_workspace = self.sync_records_by_email.setdefault(account, {})
        workspace_id = str(record["agent_id"])
        existing = by_workspace.get(workspace_id)
        pushed_revision = int(str(record["revision"]))
        if existing is not None and int(str(record.get("record_format", 1))) < int(
            str(existing.get("record_format", 1))
        ):
            too_new = ImbueCloudRecordFormatTooNewCliError(
                "sync records push: the record was written by a newer client"
            )
            too_new.stored_record = _sync_record_as_answered(existing)
            raise too_new
        if existing is not None and pushed_revision != int(str(existing["revision"])) + 1:
            conflict = ImbueCloudSyncConflictCliError("sync records push: revision conflict")
            conflict.stored_record = _sync_record_as_answered(existing)
            raise conflict
        if record.get("encrypted_secrets") is not None:
            provider_kind_as_stored = (
                record["provider_kind"] if "provider_kind" in record or existing is None else existing["provider_kind"]
            )
            self._check_sealed_write(
                account,
                "sync records push",
                record.get("sealing_key_check"),
                is_protected_material=not _is_imbue_cloud_record_to_the_connector(provider_kind_as_stored),
            )
        pushed_fields = {name: value for name, value in record.items() if name != "sealing_key_check"}
        stored = {**(existing if existing is not None else _ABSENT_SYNC_RECORD_FIELDS), **pushed_fields}
        by_workspace[workspace_id] = stored
        return _sync_record_as_answered(stored)

    def sync_record_delete(self, account: str, record_id: str) -> None:
        self._check_sync_online("sync records delete")
        if record_id in self.lease_holding_workspace_ids:
            raise ImbueCloudLeaseActiveCliError("sync records delete: the workspace still holds its cloud lease")
        by_workspace = self.sync_records_by_email.get(account, {})
        if record_id in by_workspace:
            del by_workspace[record_id]
            return
        # Legacy host-id addressing resolves through the row's host column.
        for workspace_id, record in list(by_workspace.items()):
            if record.get("host_id") == record_id:
                del by_workspace[workspace_id]
                return

    def sync_record_retire(self, account: str, workspace_id: str) -> bool:
        # Mirrors the connector's release-style retirement: an untouched stub
        # is deleted, any other active record becomes a destroyed tombstone.
        self._check_sync_online("sync records retire")
        if workspace_id in self.lease_holding_workspace_ids:
            raise ImbueCloudLeaseActiveCliError("sync records retire: the workspace still holds its cloud lease")
        by_workspace = self.sync_records_by_email.get(account, {})
        record = by_workspace.get(workspace_id)
        if record is None:
            return False
        if record.get("state") == "active":
            is_untouched_stub = (
                int(str(record.get("revision", 0))) == 1
                and record.get("encrypted_secrets") is None
                and record.get("backup_bucket") is None
            )
            if is_untouched_stub:
                del by_workspace[workspace_id]
                return False
            record["state"] = "destroyed"
            record["destroyed_at"] = record.get("destroyed_at") or datetime.now(timezone.utc).isoformat()
            record["revision"] = int(str(record.get("revision", 0))) + 1
        return record.get("state") == "destroyed"

    # In-memory account documents (mirrors the connector's /sync/documents semantics)

    sync_documents_by_email: dict[str, dict[str, dict[str, dict[str, Any]]]] = Field(
        default_factory=dict, description="email -> kind -> doc_id -> wire document (the fake server state)"
    )
    document_push_count: int = Field(default=0, description="How many document pushes reached the fake server")
    document_pushes: list[dict[str, Any]] = Field(
        default_factory=list, description="Each document push as it reached the fake server, refused or not, in order"
    )
    on_sync_documents_pull: Callable[[str], None] | None = Field(
        default=None,
        description=(
            "Invoked with the account email on every document pull, before it answers: a test's hook for "
            "something happening (a signout) while a sync pass is mid-pull"
        ),
    )

    def seed_connection_document(
        self,
        account: str,
        doc_id: str,
        metadata: Mapping[str, Any],
        encrypted_payload: str | None = None,
        revision: int = 1,
    ) -> None:
        """Place an ACTIVE connection document on the fake server, as another device would have pushed it."""
        by_doc_id = self.sync_documents_by_email.setdefault(account, {}).setdefault(CONNECTION_DOCUMENT_KIND, {})
        by_doc_id[doc_id] = {
            "kind": CONNECTION_DOCUMENT_KIND,
            "doc_id": doc_id,
            "metadata": dict(metadata),
            "encrypted_payload": encrypted_payload,
            "state": "active",
            "revision": revision,
            "document_format": 1,
        }

    def sync_documents_pull(self, account: str, kind: str) -> list[dict[str, Any]]:
        self._check_sync_online("sync documents pull")
        if self.on_sync_documents_pull is not None:
            self.on_sync_documents_pull(account)
        by_doc_id = self.sync_documents_by_email.get(account, {}).get(kind, {})
        return [dict(document) for document in by_doc_id.values()]

    def sync_document_push(self, account: str, document: Mapping[str, Any]) -> dict[str, Any]:
        self._check_sync_online("sync documents push")
        self.document_push_count += 1
        self.document_pushes.append(dict(document))
        kind = str(document["kind"])
        doc_id = str(document["doc_id"])
        by_doc_id = self.sync_documents_by_email.setdefault(account, {}).setdefault(kind, {})
        existing = by_doc_id.get(doc_id)
        pushed_revision = int(str(document["revision"]))
        expected_revision = 1 if existing is None else int(str(existing["revision"])) + 1
        if existing is not None and int(str(document.get("document_format", 1))) < int(
            str(existing.get("document_format", 1))
        ):
            too_new = ImbueCloudRecordFormatTooNewCliError(
                "sync documents push: the document was written by a newer client"
            )
            too_new.stored_record = dict(existing)
            raise too_new
        if pushed_revision != expected_revision:
            conflict = ImbueCloudSyncConflictCliError("sync documents push: revision conflict")
            conflict.stored_record = dict(existing) if existing is not None else None
            raise conflict
        # A tombstone never keeps its payload, so a write into ``deleted`` carries no sealed blob.
        if document.get("encrypted_payload") is not None and document.get("state") != "deleted":
            self._check_sealed_write(
                account, "sync documents push", document.get("sealing_key_check"), is_protected_material=True
            )
        # The payload is preserved when absent from the push and cleared by an explicit null.
        stored: dict[str, Any] = dict(existing) if existing is not None else {}
        stored.update({name: value for name, value in document.items() if name != "sealing_key_check"})
        previous_state = existing.get("state") if existing is not None else None
        if stored.get("state") == "deleted":
            if previous_state != "deleted":
                stored["deleted_at"] = "2026-01-01T00:00:00+00:00"
        else:
            stored["deleted_at"] = None
        by_doc_id[doc_id] = stored
        return dict(stored)

    def tombstone_connection_document(self, account: str, doc_id: str) -> None:
        """Tombstone a connection document on the fake server, as another device's removal would have."""
        stored = self.sync_documents_by_email[account][CONNECTION_DOCUMENT_KIND][doc_id]
        stored["state"] = "deleted"
        stored["revision"] = int(str(stored["revision"])) + 1
        stored["encrypted_payload"] = None
        stored["deleted_at"] = "2026-01-01T00:00:00+00:00"

    # In-memory account key (mirrors the connector's bundle, default-key, sealed-blobs and rekey semantics)

    is_default_key_unavailable: bool = Field(
        default=False, description="When True, the fake connector holds no secret to derive a default key from"
    )
    default_key_fetch_count: int = Field(default=0, description="How many default-key reads the fake answered")
    on_sealed_blobs_listed: Callable[[str], None] | None = Field(
        default=None,
        description=(
            "Invoked with the account email after each listing of its sealed blobs is taken: a test's hook for "
            "another client writing a record while a rekey is being built from the listing"
        ),
    )

    default_key_secret_count: int = Field(
        default=1, description="How many default-key secrets the fake connector has held, the current one included"
    )

    def _default_key_under_secret(self, account: str, secret_idx: int) -> bytes:
        secret = f"fake-default-key-secret-{secret_idx}".encode("utf-8")
        return hashlib.sha256(secret + b"\x00" + account.encode("utf-8")).digest()

    def default_key_of(self, account: str) -> bytes:
        """The default key the fake connector derives for ``account`` from its current secret.

        Fixed for an account while the secret stands, and different between two accounts.
        """
        return self._default_key_under_secret(account, self.default_key_secret_count)

    def rotate_default_key_secret(self) -> None:
        """Replace the secret every default key is derived from, as the deploy of a rotation does.

        Every account's default key changes at once, and nothing sealed under
        the one before is sealed again until :meth:`sweep_default_key_rotation` runs.
        """
        self.default_key_secret_count += 1

    def sweep_default_key_rotation(self, account: str) -> None:
        """Seal again every record part of ``account`` that its previous default key opens, as the rotation sweep does.

        Each such row's revision goes up by one and nothing else of it moves.
        A part the previous default key does not open is left as stored.
        """
        previous_key = self._default_key_under_secret(account, self.default_key_secret_count - 1)
        current_key = self.default_key_of(account)
        for record in self.sync_records_by_email.get(account, {}).values():
            blob = record.get("encrypted_secrets")
            if not isinstance(blob, str):
                continue
            try:
                plaintext = decrypt_secrets(previous_key, base64.b64decode(blob))
            except SecretWrappingError:
                continue
            record["encrypted_secrets"] = encode_encrypted_secrets(current_key, plaintext)
            record["revision"] = int(str(record["revision"])) + 1

    def _account_key_check(self, account: str) -> str | None:
        """The check value the connector holds a named sealing key to: the stored bundle's, else the default key's.

        None where it can make no comparison: the stored bundle carries no
        check value, or the connector cannot derive the default key.
        """
        stored_bundle = self.sync_bundle_by_email.get(account)
        if stored_bundle is not None:
            stored_key_check = stored_bundle.get("key_check")
            return str(stored_key_check) if stored_key_check is not None else None
        if self.is_default_key_unavailable:
            return None
        return base64.b64encode(compute_key_check(self.default_key_of(account))).decode("ascii")

    def _check_sealed_write(
        self, account: str, command_repr: str, named_key_check: object, is_protected_material: bool
    ) -> None:
        """Refuse a write that carries a sealed blob as the connector does: the key it names first, then the state."""
        account_key_check = self._account_key_check(account)
        if named_key_check is not None and account_key_check is not None and named_key_check != account_key_check:
            raise ImbueCloudKeyNotCurrentCliError(
                f"{command_repr}: the blob is sealed under a key that is not current"
            )
        if account not in self.sync_bundle_by_email and is_protected_material:
            raise ImbueCloudMasterPasswordRequiredCliError(
                f"{command_repr}: the account has no master password to protect this blob"
            )

    def sync_default_key(self, account: str) -> bytes:
        self._check_sync_online("sync default-key")
        if self.is_default_key_unavailable:
            raise ImbueCloudDefaultKeyUnavailableCliError(
                "sync default-key: the connector holds no default-key secret"
            )
        self.default_key_fetch_count += 1
        return self.default_key_of(account)

    def _sealed_blobs_of(self, account: str) -> SealedBlobsCliInfo:
        records = tuple(
            SealedRecordBlobCliInfo(
                workspace_id=workspace_id,
                revision=int(str(record["revision"])),
                provider_kind=str(record.get("provider_kind", "")),
                encrypted_secrets=str(record["encrypted_secrets"]),
            )
            for workspace_id, record in sorted(self.sync_records_by_email.get(account, {}).items())
            if record.get("encrypted_secrets") is not None
        )
        documents = tuple(
            SealedDocumentBlobCliInfo(
                kind=kind,
                doc_id=doc_id,
                revision=int(str(document["revision"])),
                encrypted_payload=str(document["encrypted_payload"]),
            )
            for kind, by_doc_id in sorted(self.sync_documents_by_email.get(account, {}).items())
            for doc_id, document in sorted(by_doc_id.items())
            if document.get("encrypted_payload") is not None
        )
        return SealedBlobsCliInfo(records=records, documents=documents)

    def sync_sealed_blobs(self, account: str) -> SealedBlobsCliInfo:
        self._check_sync_online("sync sealed-blobs")
        blobs = self._sealed_blobs_of(account)
        if self.on_sealed_blobs_listed is not None:
            self.on_sealed_blobs_listed(account)
        return blobs

    def _key_check_a_rekey_leaves(self, account: str, bundle: Mapping[str, Any] | None) -> str | None:
        """The check value of the key a rekey leaves the account with: its bundle's, else the current default key's.

        None where the connector can make no comparison: the bundle carries
        no check value, or it cannot derive the default key.
        """
        if bundle is not None:
            bundle_key_check = bundle.get("key_check")
            return str(bundle_key_check) if bundle_key_check is not None else None
        if self.is_default_key_unavailable:
            return None
        return base64.b64encode(compute_key_check(self.default_key_of(account))).decode("ascii")

    def sync_rekey(self, account: str, rekey_request: Mapping[str, Any]) -> None:
        """Replace the bundle and every listed blob together, or refuse and change nothing, as the connector does.

        The refusals come in the connector's order: a changed bundle, the key
        the request names, the rows it lists, and what only a master password
        may protect.
        """
        self._check_sync_online("sync rekey")
        stored_bundle = self.sync_bundle_by_email.get(account)
        stored_wrapped_dek = stored_bundle.get("wrapped_dek") if stored_bundle is not None else None
        if stored_wrapped_dek != rekey_request["expected_wrapped_dek"]:
            raise ImbueCloudKeyBundleChangedCliError("sync rekey: the stored key bundle is not the one expected")

        named_key_check = rekey_request.get("sealing_key_check")
        key_check_afterwards = self._key_check_a_rekey_leaves(account, rekey_request["bundle"])
        if (
            named_key_check is not None
            and key_check_afterwards is not None
            and named_key_check != key_check_afterwards
        ):
            raise ImbueCloudKeyNotCurrentCliError(
                "sync rekey: the blobs are sealed under a key that is not the one the rekey leaves the account with"
            )

        stored_blobs = self._sealed_blobs_of(account)
        stored_record_revisions = {record.workspace_id: record.revision for record in stored_blobs.records}
        listed_record_revisions = {
            str(entry["workspace_id"]): int(entry["revision"]) for entry in rekey_request["records"]
        }
        changed_workspace_ids = sorted(
            workspace_id
            for workspace_id in stored_record_revisions.keys() | listed_record_revisions.keys()
            if stored_record_revisions.get(workspace_id) != listed_record_revisions.get(workspace_id)
        )
        stored_document_revisions = {
            (document.kind, document.doc_id): document.revision for document in stored_blobs.documents
        }
        listed_document_revisions = {
            (str(entry["kind"]), str(entry["doc_id"])): int(entry["revision"]) for entry in rekey_request["documents"]
        }
        changed_document_keys = sorted(
            document_key
            for document_key in stored_document_revisions.keys() | listed_document_revisions.keys()
            if stored_document_revisions.get(document_key) != listed_document_revisions.get(document_key)
        )
        if changed_workspace_ids or changed_document_keys:
            blobs_changed = ImbueCloudSealedBlobsChangedCliError("sync rekey: the account's sealed blobs changed")
            blobs_changed.workspace_ids = tuple(changed_workspace_ids)
            blobs_changed.document_keys = tuple(changed_document_keys)
            raise blobs_changed

        if rekey_request["bundle"] is None:
            protected_workspace_ids = sorted(
                record.workspace_id
                for record in stored_blobs.records
                if not _is_imbue_cloud_record_to_the_connector(record.provider_kind)
            )
            protected_document_keys = sorted(stored_document_revisions)
            if protected_workspace_ids or protected_document_keys:
                required = ImbueCloudMasterPasswordRequiredCliError(
                    "sync rekey: the account holds blobs only a master password may protect"
                )
                required.workspace_ids = tuple(protected_workspace_ids)
                required.document_keys = tuple(protected_document_keys)
                raise required

        for entry in rekey_request["records"]:
            if entry["encrypted_secrets"] is not None:
                record = self.sync_records_by_email[account][str(entry["workspace_id"])]
                record["encrypted_secrets"] = entry["encrypted_secrets"]
                record["revision"] = int(str(record["revision"])) + 1
        for entry in rekey_request["documents"]:
            if entry["encrypted_payload"] is not None:
                document = self.sync_documents_by_email[account][str(entry["kind"])][str(entry["doc_id"])]
                document["encrypted_payload"] = entry["encrypted_payload"]
                document["revision"] = int(str(document["revision"])) + 1
        if rekey_request["bundle"] is None:
            self.sync_bundle_by_email.pop(account, None)
        else:
            self.sync_bundle_by_email[account] = dict(rekey_request["bundle"])

    def sync_bundle_pull(self, account: str) -> dict[str, object] | None:
        self._check_sync_online("sync bundle pull")
        bundle = self.sync_bundle_by_email.get(account)
        return dict(bundle) if bundle is not None else None

    def sync_bundle_push(self, account: str, bundle: Mapping[str, object], expected_wrapped_dek: str) -> None:
        """Replace the bundle only while the stored one wraps the expected key; it is stored as pushed, check value or none."""
        self._check_sync_online("sync bundle push")
        stored_bundle = self.sync_bundle_by_email.get(account)
        if stored_bundle is None or stored_bundle.get("wrapped_dek") != expected_wrapped_dek:
            raise ImbueCloudKeyBundleChangedCliError("sync bundle push: the stored key bundle is not the one expected")
        self.sync_bundle_by_email[account] = dict(bundle)

    def reset_master_password_as_support(self, account: str) -> None:
        """Delete the account's bundle and strip every sealed blob it holds, raising each stripped row's revision.

        What the connector's support reset does, and (but for the revisions)
        what a released desktop does when it clears a master password.
        """
        self.sync_bundle_by_email.pop(account, None)
        for record in self.sync_records_by_email.get(account, {}).values():
            if record.get("encrypted_secrets") is not None:
                record["encrypted_secrets"] = None
                record["revision"] = int(str(record["revision"])) + 1
        for by_doc_id in self.sync_documents_by_email.get(account, {}).values():
            for document in by_doc_id.values():
                if document.get("encrypted_payload") is not None:
                    document["encrypted_payload"] = None
                    document["revision"] = int(str(document["revision"])) + 1


class UnreachableBackupStoreCli(FakeImbueCloudCli):
    """A connector that cannot reach the backup store: every ask for a repository is recorded and refused."""

    def create_backup_repository(self, *, account: str, workspace_id: str) -> BackupRepositoryCredentials:
        self.created_backup_repositories.append(workspace_id)
        raise ImbueCloudCliError("backup-repo create: the backup store did not answer")


class QuotaThenSuccessCli(FakeImbueCloudCli):
    """Refuses a repository for want of room until ``quota_failures`` creates have been attempted."""

    quota_failures: int = Field(default=1)
    attempt_count: int = Field(default=0)

    def create_backup_repository(self, *, account: str, workspace_id: str) -> BackupRepositoryCredentials:
        self.attempt_count += 1
        if self.attempt_count <= self.quota_failures:
            raise ImbueCloudQuotaExceededCliError("backup-repo create: quota exceeded")
        return super().create_backup_repository(account=account, workspace_id=workspace_id)


class SucceedingCreateShareCli(FakeImbueCloudCli):
    """A ``create_share`` returning real relay coordinates, so the full client-side bring-up runs.

    The returned share carries a relay endpoint + token, letting the share
    flow continue through share-env rendering and materials injection (the
    default ``RecordingMngrCaller`` records the exec writes). Every call is
    recorded for seam assertions.
    """

    create_share_calls: list[tuple[str, str, str | None, str | None, str | None]] = Field(
        default_factory=list,
        description=(
            "(account email, host id, entry label, preferred region, workspace id) for every create_share call, in order"
        ),
    )
    chrome_origin_to_return: str | None = Field(
        default=None,
        description=(
            "chrome_origin the returned share carries; None (the default) simulates a connector "
            "that predates the field or a tier with no hosted chrome configured"
        ),
    )

    created_workspace_domain_to_return: str | None = Field(
        default=None,
        description="workspace_domain the created share carries; None uses the canned <host>.owner1234 shape",
    )

    def create_share(
        self,
        *,
        account: str,
        host_id: str,
        entry_label: str | None = None,
        preferred_region: str | None = None,
        workspace_id: str | None = None,
    ) -> ShareCliInfo:
        self.create_share_calls.append((account, host_id, entry_label, preferred_region, workspace_id))
        self._raise_create_share_error_if_configured()
        self.add_share(account, host_id)
        return ShareCliInfo(
            host_id=host_id,
            workspace_domain=self.created_workspace_domain_to_return or f"{host_id}.owner1234.us1.shares.example",
            region="us1",
            state="active",
            relay_endpoints=TEST_RELAY_ENDPOINTS,
            relay_token=SecretStr("relay-token-xyz"),
            chrome_origin=self.chrome_origin_to_return,
        )


def make_share_probe_result(
    is_gateway_present: bool = True,
    is_share_env_present: bool = False,
    grants_toml_text: str | None = None,
) -> MngrCallResult:
    """A canned ``mngr exec --format json`` result answering the share state probe.

    Tests hand this to a :class:`RecordingMngrCaller` so the enable flow's
    one-exec probe (``read_share_state_from_agent``) parses a realistic
    envelope. The same result is returned for every later call too: a write
    that reads the share state back is told it wrote what it was asked to, and
    reads back this same state.
    """
    grants_line = (
        "MNGR_SHARE_GRANTS_B64=" + base64.b64encode(grants_toml_text.encode()).decode("ascii")
        if grants_toml_text is not None
        else "MNGR_SHARE_GRANTS_B64=ABSENT"
    )
    stdout = "\n".join(
        [
            "MNGR_SHARE_GRANTS_WRITE=WRITTEN",
            "MNGR_SHARE_ENV_WRITE=WRITTEN",
            "MNGR_SHARE_CLEARED=1",
            f"MNGR_SHARE_GATEWAY={1 if is_gateway_present else 0}",
            f"MNGR_SHARE_ENV={1 if is_share_env_present else 0}",
            grants_line,
        ]
    )
    envelope = {"results": [{"agent": "probe", "stdout": stdout, "stderr": "", "success": True}]}
    return MngrCallResult(returncode=0, stdout=json.dumps(envelope))


def make_fake_imbue_cloud_cli() -> FakeImbueCloudCli:
    """Build a :class:`FakeImbueCloudCli` rooted at a fresh ``ConcurrencyGroup``."""
    return FakeImbueCloudCli(
        connector_url=FAKE_CONNECTOR_URL,
    )


def seed_shared_with_me_entry(
    cli: FakeImbueCloudCli,
    email: str,
    doc_id: str,
    metadata: Mapping[str, Any],
    document_format: int = 1,
) -> None:
    """Place an ACTIVE ``shared_with_me`` document on the fake server, as the app's page writes one there."""
    by_doc_id = cli.sync_documents_by_email.setdefault(email, {}).setdefault(SHARED_WITH_ME_DOCUMENT_KIND, {})
    existing = by_doc_id.get(doc_id)
    by_doc_id[doc_id] = {
        "kind": SHARED_WITH_ME_DOCUMENT_KIND,
        "doc_id": doc_id,
        "metadata": dict(metadata),
        "encrypted_payload": None,
        "state": "active",
        "revision": 1 if existing is None else int(str(existing["revision"])) + 1,
        "document_format": document_format,
    }


def make_shared_with_me_store_for_test(data_dir: Path, cli: ImbueCloudCli | None) -> SharedWithMeStore:
    """A :class:`SharedWithMeStore` (with its document store) over ``data_dir``, fetching through ``cli``."""
    return SharedWithMeStore(
        data_dir=data_dir, cli=cli, documents=SharedWithMeDocumentStore(data_dir=data_dir, cli=cli)
    )


# The share every shared-with-me test lists unless it says otherwise.
SHARED_TEST_HOST_ID: Final[str] = "host-" + "a" * 32
SHARED_TEST_WORKSPACE_ID: Final[str] = "agent-" + "b" * 32


def matches_of_shares(
    shares: Sequence[SharedWithMeShareCliInfo], version: int = 1
) -> tuple[SharedWithMeMatchCliInfo, ...]:
    """The match set the fake connector derives for ``shares``: one entry per share at ``version``, standing from its status."""
    return tuple(
        SharedWithMeMatchCliInfo(
            share_key=share.share_key,
            version=version,
            response=share.status if share.status in ("accepted", "declined") else None,
            is_visited=False,
        )
        for share in shares
    )


def seed_shared_with_me_listing(
    cli: FakeImbueCloudCli, email: str, *shares: SharedWithMeShareCliInfo, version: int = 1
) -> None:
    """Make the fake connector answer ``shares`` (each at listing ``version``) to the account's next listing fetch."""
    cli.shared_with_me_by_email[email] = SharedWithMeListingCliInfo(
        matches=matches_of_shares(shares, version=version), shares=shares
    )


def make_shared_share(
    host_id: str,
    workspace_id: str | None = None,
    owner_email: str | None = "owner@acme.example",
    workspace_name: str | None = "Alpha",
    status: str = "invited",
    shell_label: str = "system-interface-k3j9",
    app_labels: Mapping[str, str] | None = None,
    granted_apps: AbstractSet[str] = frozenset(),
) -> SharedWithMeShareCliInfo:
    """One listing row as the connector answers it, with a shell link and optional per-app links.

    ``granted_apps`` names the apps of ``app_labels`` a grant names in their own right.
    """
    domain = f"{host_id}.ownerlabel.us1.shares.example"
    targets = [
        SharedWithMeTargetCliInfo(
            app=WHOLE_MACHINE_SERVICE,
            display_name=workspace_name,
            link=f"https://{shell_label}.{domain}/",
            granted_via="user",
        )
    ]
    for app, label in (app_labels or {}).items():
        targets.append(
            SharedWithMeTargetCliInfo(
                app=app,
                display_name=app.title(),
                link=f"https://{label}.{domain}/",
                is_granted_as_app=app in granted_apps,
            )
        )
    return SharedWithMeShareCliInfo(
        host_id=host_id,
        workspace_id=workspace_id,
        share_key=workspace_id or host_id,
        workspace_domain=domain,
        workspace_name=workspace_name,
        owner=SharedWithMeOwnerCliInfo(
            user_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", email=owner_email, display_name="Owner"
        ),
        status=status,
        granted_via="user",
        last_seen_at="2026-11-04T09:00:00+00:00",
        latest_grant_at="2026-11-03T18:12:41+00:00",
        targets=tuple(targets),
    )


_SHARED_TEST_RECIPIENT_USER_ID: Final[str] = "55555555-5555-5555-5555-555555555555"
_SHARED_TEST_RECIPIENT_EMAIL: Final[str] = "viewer@example.com"


def make_store_listing_the_shared_test_workspace(data_dir: Path, cli: FakeImbueCloudCli) -> SharedWithMeStore:
    """A store on which ``SHARED_TEST_WORKSPACE_ID`` is listed as shared with an account here, not owned."""
    seed_shared_with_me_listing(
        cli, _SHARED_TEST_RECIPIENT_EMAIL, make_shared_share(SHARED_TEST_HOST_ID, SHARED_TEST_WORKSPACE_ID)
    )
    store = make_shared_with_me_store_for_test(data_dir, cli)
    assert (
        store.refresh(_SHARED_TEST_RECIPIENT_USER_ID, _SHARED_TEST_RECIPIENT_EMAIL, datetime.now(timezone.utc)) is True
    )
    return store


def make_session_store_for_test(
    data_dir: Path,
    cli: ImbueCloudCli | None = None,
    mngr_host_dir: Path | None = None,
    connection_store: ConnectionStore | None = None,
    discovered_provider_kind_of: Callable[[str], str | None] | None = None,
) -> MultiAccountSessionStore:
    """Build a :class:`MultiAccountSessionStore` (with its record store) over a fake CLI by default.

    ``mngr_host_dir`` (default None: disabled) enables the identity cache's
    on-disk sessions-dir coherence check, exactly as the app wires it;
    ``connection_store`` (default None) lets the record store classify
    connection rows, as the app wires it; ``discovered_provider_kind_of``
    (default None: the device knows no workspace) answers the provider this
    device's discovery places a workspace on, as the app wires it.
    """
    effective_cli = cli or make_fake_imbue_cloud_cli()
    record_store = WorkspaceRecordStore(
        paths=InstallationPaths(data_dir=data_dir),
        cli=effective_cli,
        device_id=device_id_for_test("session-store"),
        device_label="test-device",
        connection_store=connection_store,
        discovered_provider_kind_of=discovered_provider_kind_of,
    )
    return MultiAccountSessionStore(
        data_dir=data_dir, cli=effective_cli, record_store=record_store, mngr_host_dir=mngr_host_dir
    )


def make_sync_test_device(
    base_dir: Path, name: str, cli: FakeImbueCloudCli
) -> tuple[WorkspaceRecordStore, MultiAccountSessionStore]:
    """One device of a multi-device sync test: its own stores (and device id) over ``cli``'s shared fake connector."""
    paths = InstallationPaths(data_dir=base_dir / name)
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    record_store = WorkspaceRecordStore(
        paths=paths,
        cli=cli,
        device_id=device_id_for_test(name),
        device_label=name,
    )
    session_store = MultiAccountSessionStore(data_dir=paths.data_dir, cli=cli, record_store=record_store)
    return record_store, session_store


def make_fresh_device_scheduler(base_dir: Path, cli: FakeImbueCloudCli) -> WorkspaceSyncScheduler:
    """A sync scheduler over a fresh device (no records pulled yet) sharing ``cli``'s fake connector."""
    record_store, session_store = make_sync_test_device(base_dir, f"fresh-{uuid4().hex}", cli)
    empty_resolver = make_resolver_with_data(agents_json=json.dumps({"agents": []}))
    return WorkspaceSyncScheduler(record_store=record_store, session_store=session_store, resolver=empty_resolver)


def push_remote_workspace_record(
    base_dir: Path, cli: FakeImbueCloudCli, user_id: str, workspace_name: str = "ws-1"
) -> None:
    """Simulate another device having synced one active workspace for the account."""
    _, session_store = make_sync_test_device(base_dir, f"pusher-{uuid4().hex}", cli)
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    agents = [
        {"id": str(agent_id), "labels": {"is_primary": "true"}, "host": {"id": str(host_id), "name": workspace_name}}
    ]
    resolver = make_resolver_with_data(agents_json=json.dumps({"agents": agents}))
    session_store.associate_workspace(user_id, str(agent_id), resolver)


TEST_CLOUD_PROVIDER_NAME: Final[str] = "imbue_cloud_alice"


def plant_cloud_workspace_record(
    cli: FakeImbueCloudCli, email: str, agent_id: AgentId, *, revision: int = 2, **fields: object
) -> dict[str, object]:
    """Have the fake connector hold a record another client wrote, with ``fields`` over a cloud row's defaults."""
    wire = ReplicaRecord(
        host_id="host-1", agent_id=str(agent_id), display_name="record name", provider_kind=TEST_CLOUD_PROVIDER_NAME
    ).to_wire(revision)
    wire.update({"device_label": "another-desktop", **fields})
    cli.sync_records_by_email.setdefault(email, {})[str(agent_id)] = wire
    return wire


def make_resolver_with_labelled_cloud_workspace(
    agent_id: AgentId, display_name: str, color: str | None = None, host_id: HostId | None = None
) -> MngrCliBackendResolver:
    """A discovery view of one cloud workspace whose labels say ``display_name`` and ``color``."""
    labels = {"is_primary": "true", "workspace_display_name": display_name}
    if color is not None:
        labels["color"] = color
    host = {"name": "my-ws"} if host_id is None else {"id": str(host_id), "name": "my-ws"}
    agent = {"id": str(agent_id), "labels": labels, "host": host, "provider": TEST_CLOUD_PROVIDER_NAME}
    return make_resolver_with_data(agents_json=json.dumps({"agents": [agent]}))


def rewrite_record_as_a_newer_app(
    cli: FakeImbueCloudCli, record_store: WorkspaceRecordStore, user_id: str, email: str, agent_id: AgentId
) -> None:
    """Have the connector hold ``agent_id``'s record as a newer app wrote it, and this device read it."""
    server_row = cli.sync_records_by_email[email][str(agent_id)]
    cli.sync_records_by_email[email][str(agent_id)] = {
        **server_row,
        "revision": int(str(server_row["revision"])) + 1,
        "record_format": SUPPORTED_RECORD_FORMAT + 1,
    }
    record_store.pull(user_id, email)


def rewrite_record_secrets_as_another_client(
    cli: FakeImbueCloudCli, email: str, agent_id: AgentId, dek: bytes, secrets: Mapping[str, object]
) -> None:
    """Have the connector hold ``secrets`` as the encrypted part of ``agent_id``'s record, written by another client."""
    server_row = cli.sync_records_by_email[email][str(agent_id)]
    cli.sync_records_by_email[email][str(agent_id)] = {
        **server_row,
        "revision": int(str(server_row["revision"])) + 1,
        "encrypted_secrets": encode_encrypted_secrets(dek, json.dumps(secrets).encode("utf-8")),
    }


def write_replica_as_an_earlier_build(paths: InstallationPaths, user_id: str, row: ReplicaRecord) -> None:
    """Leave ``row`` as the account's replica, as a build from before a row named its changes wrote it."""
    records_dir = paths.data_dir / "workspace_records"
    records_dir.mkdir(parents=True, exist_ok=True)
    row_of_that_build = row.model_dump(
        mode="json", exclude={"dirty_fields", "pending_secrets_actions", "access_material_parity_hash"}
    )
    (records_dir / f"{user_id}.json").write_text(json.dumps({"records": [row_of_that_build]}))


def associate_hosted_workspace(
    store: MultiAccountSessionStore,
    agent_id: AgentId,
    resolver: BackendResolverInterface,
    user_id: str,
    display_name: str = "alpha",
) -> str:
    """Associate the workspace ``resolver`` discovers as ``agent_id`` with ``user_id``'s account; returns its host id.

    The setup of a workspace this device hosts under a signed-in account,
    which the sharing paths resolve back to the account through the host id.
    """
    display_info = resolver.get_agent_display_info(agent_id)
    assert display_info is not None
    host_id = str(display_info.host_id)
    store.associate_created_workspace(
        user_id=user_id,
        agent_id=str(agent_id),
        host_id=host_id,
        display_name=display_name,
        color=None,
        is_cloud_row=False,
    )
    return host_id


def make_profiled_device_with_connections_for_test(
    base: Path, name: str, cli: FakeImbueCloudCli
) -> tuple[InstallationPaths, WorkspaceRecordStore, MultiAccountSessionStore, ConnectionStore, Path]:
    """A device (paths, record store, session store, connection store) whose mngr profile dir exists, plus that
    profile dir.

    Host access material collection and materialization need the profile dir;
    the per-host key of a cloud machine lives under it. The connection store is
    wired into the record store, so rows on the device's connections resolve.
    """
    paths = InstallationPaths(data_dir=base / name)
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    mngr_host_dir = base / name / "mngr"
    profile_id = uuid4().hex
    profile_dir = mngr_host_dir / "profiles" / profile_id
    profile_dir.mkdir(parents=True)
    (mngr_host_dir / "config.toml").write_text(f'profile = "{profile_id}"\n')
    connection_store = ConnectionStore(paths=paths, cli=cli, device_label=name)
    record_store = WorkspaceRecordStore(
        paths=paths,
        mngr_host_dir=mngr_host_dir,
        cli=cli,
        device_id=device_id_for_test(name),
        device_label=name,
        connection_store=connection_store,
    )
    session_store = MultiAccountSessionStore(data_dir=paths.data_dir, cli=cli, record_store=record_store)
    return paths, record_store, session_store, connection_store, profile_dir


def make_profiled_device_for_test(
    base: Path, name: str, cli: FakeImbueCloudCli
) -> tuple[InstallationPaths, WorkspaceRecordStore, MultiAccountSessionStore, Path]:
    """:func:`make_profiled_device_with_connections_for_test` for tests that never touch the connection store."""
    paths, record_store, session_store, _, profile_dir = make_profiled_device_with_connections_for_test(
        base, name, cli
    )
    return paths, record_store, session_store, profile_dir


def make_connection_store_for_test(data_dir: Path, cli: ImbueCloudCli | None = None) -> ConnectionStore:
    """Build a :class:`ConnectionStore` over a fake CLI by default."""
    return ConnectionStore(
        paths=InstallationPaths(data_dir=data_dir),
        cli=cli or make_fake_imbue_cloud_cli(),
        device_label="test-device",
    )


def rename_connection_for_test(store: ConnectionStore, user_id: str, doc_id: str, alias: str) -> None:
    """Give a connection another alias and leave the row owing a push: a change of its metadata alone."""
    record = store.get_record(user_id, doc_id)
    assert record is not None
    with store._lock:
        store._change_metadata_unlocked(user_id, doc_id, {"alias": alias})


TEST_MASTER_PASSWORD: Final[str] = "the master password"


def hold_data_key_for_test(paths: InstallationPaths, user_id: str) -> bytes:
    """Have this device hold a data key for an account with no master password; returns the key.

    The key is a random one, which stands for the account's default key in a
    test that never has the device check its key against a connector.
    """
    dek = generate_dek()
    write_dek(paths, user_id, dek)
    return dek


def unlock_account_with_master_password_for_test(paths: InstallationPaths, user_id: str) -> bytes:
    """Make ``user_id`` an unlocked account with a master password on this device alone; returns its data key.

    The state a synced connection needs. For a test whose device talks to a
    fake connector, :func:`protect_account_for_test` gives the connector the
    bundle as well, without which the device's next check of its key reads the
    master password as removed.
    """
    dek = generate_dek()
    write_dek(paths, user_id, dek)
    write_bundle_mirror(paths, user_id, wrap_dek_to_bundle_json(dek, SecretStr(TEST_MASTER_PASSWORD), key_epoch=1))
    return dek


def protect_account_for_test(cli: FakeImbueCloudCli, paths: InstallationPaths, user_id: str, email: str) -> bytes:
    """Make the account one with a master password that has been entered on this device; returns its data key.

    The first device to ask makes the key and the bundle the fake connector
    stores, under :data:`TEST_MASTER_PASSWORD`. A later one unlocks with that bundle.
    """
    stored_bundle = cli.sync_bundle_by_email.get(email)
    if stored_bundle is not None:
        dek = unwrap_bundle_json(stored_bundle, SecretStr(TEST_MASTER_PASSWORD))
        bundle = stored_bundle
    else:
        dek = generate_dek()
        bundle = wrap_dek_to_bundle_json(dek, SecretStr(TEST_MASTER_PASSWORD), key_epoch=1)
        cli.sync_bundle_by_email[email] = dict(bundle)
    write_dek(paths, user_id, dek)
    write_bundle_mirror(paths, user_id, bundle)
    return dek


def add_modal_connection_for_test(
    store: ConnectionStore,
    owner_user_id: str,
    alias: str,
    *,
    connection_id: ConnectionId | None = None,
    token_id: str = "ak",
    token_secret: str = "as",
) -> ConnectionId:
    """Add a Modal connection with fake credentials under ``owner_user_id``; returns its id.

    A test that snapshots the materialized block pins ``connection_id`` (it names
    the instance) and the token it expects to see written.
    """
    connection_id = connection_id or ConnectionId.generate()
    store.add_connection(
        owner_user_id,
        connection_id,
        ConnectionBackend.MODAL,
        alias,
        f"{token_id}…",
        {},
        ConnectionCredentials(token_id=token_id, token_secret=SecretStr(token_secret)),
    )
    return connection_id


def lock_account_for_test(connection_store: ConnectionStore, user_id: str) -> None:
    """Make ``user_id`` a locked account with a synced connection: it has a master password, and its key is not here."""
    unlock_account_with_master_password_for_test(connection_store.paths, user_id)
    add_modal_connection_for_test(connection_store, user_id, "elsewhere modal")
    delete_dek(connection_store.paths, user_id)


def make_provider_materializer_for_test(
    root_name: str,
    connection_store: ConnectionStore,
    list_accounts: Callable[[], Sequence[SignedInAccount] | None],
    connector_url: str = str(FAKE_CONNECTOR_URL),
) -> ProviderSettingsMaterializer:
    """Build a :class:`ProviderSettingsMaterializer` with no discovery bounce (tests assert on the file).

    ``list_accounts`` is the account source: a fixed list for a pure
    materializer test, or :func:`session_store_account_source` for a device
    whose signed-in accounts the fake plugin tracks.
    """
    return ProviderSettingsMaterializer(
        root_name=root_name,
        connection_store=connection_store,
        connector_url=connector_url.rstrip("/"),
        list_accounts=list_accounts,
    )


def session_store_account_source(
    session_store: MultiAccountSessionStore,
) -> Callable[[], Sequence[SignedInAccount] | None]:
    """The materializer's production account source over a session store (None when the listing failed)."""
    return lambda: list_signed_in_accounts_from_session_store(session_store)


def build_desktop_client_for_test(
    tmp_path: Path,
    is_authenticated: bool,
    backend_resolver: BackendResolverInterface | None = None,
    **create_kwargs: Any,
) -> tuple[FlaskClient, Flask, FileAuthStore]:
    """Build a desktop-client Flask app over a fresh ``FileAuthStore`` and return its test client.

    ``backend_resolver`` defaults to a bare ``MngrCliBackendResolver``; any extra
    keyword arguments are forwarded to ``create_desktop_client`` (the app has
    no HTTP client unless ``http_client`` is given). When ``is_authenticated``
    is True the returned client already carries a valid session cookie signed
    with the auth store's key.
    """
    auth_store = FileAuthStore(data_directory=tmp_path / "auth")
    effective_resolver = backend_resolver if backend_resolver is not None else MngrCliBackendResolver()
    # A described machine rather than the real one: the create form's defaults
    # probe the local backends, and a real probe would run docker in a test.
    create_kwargs.setdefault("host_probe", FakeHostProbe())
    create_kwargs.setdefault("http_client", None)
    app = create_desktop_client(
        auth_store=auth_store,
        backend_resolver=effective_resolver,
        **create_kwargs,
    )
    client = app.test_client()
    if is_authenticated:
        client.set_cookie(SESSION_COOKIE_NAME, create_session_cookie(signing_key=auth_store.get_signing_key()))
    return client, app, auth_store


def build_desktop_client_with_accounts(
    tmp_path: Path,
    signed_in_user_ids: tuple[str, ...],
    cli: FakeImbueCloudCli | None = None,
) -> tuple[FlaskClient, MindsConfig]:
    """An authenticated desktop client with ``signed_in_user_ids`` signed in (as ``<user_id>@example.com``).

    The accounts are signed in on ``cli``, a fresh fake by default. Returns the
    client and its config.
    """
    effective_cli = cli or make_fake_imbue_cloud_cli()
    for user_id in signed_in_user_ids:
        effective_cli.add_account(user_id=user_id, email=f"{user_id}@example.com")
    minds_config = MindsConfig(data_dir=tmp_path / "minds-config")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        imbue_cloud_cli=effective_cli,
        session_store=make_session_store_for_test(tmp_path / "session-store", effective_cli),
        minds_config=minds_config,
    )
    return client, minds_config


@pytest.fixture
def agent_id() -> AgentId:
    """A fresh workspace agent id, for tests that need exactly one."""
    return AgentId.generate()


@pytest.fixture
def staged_timezone_paths(tmp_path: Path) -> StagedTimezonePaths:
    """A workspace with no timezone files, beside an /etc whose localtime points at UTC."""
    if not Path(ZONEINFO_DIR, "Europe", "Paris").is_file():
        pytest.skip("this machine has no zoneinfo database to point the staged localtime at")
    etc_dir = tmp_path / "etc"
    etc_dir.mkdir()
    os.symlink(f"{ZONEINFO_DIR}/UTC", etc_dir / "localtime")
    return stage_timezone_paths(tmp_path, etc_dir)


@pytest.fixture
def doorways_to_stop() -> Iterator[list[LocalDoorway]]:
    """Doorways a test built: each one a test appends is stopped when the test ends, started or not."""
    doorways: list[LocalDoorway] = []
    yield doorways
    for doorway in doorways:
        doorway.stop()


@pytest.fixture
def root_concurrency_group() -> Iterator[ConcurrencyGroup]:
    """Root ``ConcurrencyGroup`` for tests that construct something requiring one.

    Several components take it as a required field -- ``AgentCreator``,
    ``ConnectivityDetector``, ``WorkspaceViewRefresher`` -- and in production all
    of them are handed the one group ``start_desktop_client`` owns, which
    brackets the app's lifespan. This fixture enters an equivalent group for the
    test's duration and exits it cleanly afterwards so any strand tracking /
    shutdown semantics match.
    """
    cg = ConcurrencyGroup(name="test-root")
    with cg:
        yield cg


@pytest.fixture
def build_latchkey_auto_register(
    root_concurrency_group: ConcurrencyGroup,
) -> Iterator[Callable[..., LatchkeyAutoRegister]]:
    """Builds ``LatchkeyAutoRegister`` instances on the root group and stops each at teardown.

    A held push starts a machine watch that polls until the group shuts down, which the
    production app does at exit and the ``root_concurrency_group`` fixture does not; stopping
    every instance first is what lets that fixture's exit find no thread still waiting.
    """
    built: list[LatchkeyAutoRegister] = []

    def build(**fields: Any) -> LatchkeyAutoRegister:
        auto_register = LatchkeyAutoRegister(concurrency_group=root_concurrency_group, **fields)
        built.append(auto_register)
        return auto_register

    yield build
    for auto_register in built:
        auto_register.stop()


@pytest.fixture
def leasing_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeLeasingWorkspace:
    """A fake workspace with a backup lease of its own, which a stub ``mngr exec`` on ``PATH`` reaches."""
    return install_fake_leasing_workspace(tmp_path, monkeypatch)


@pytest.fixture
def notification_dispatcher() -> NotificationDispatcher:
    """A ``NotificationDispatcher`` outside Electron, so no ``emit_event`` JSONL lines leak into the test's stdout."""
    return NotificationDispatcher(is_electron=False)


@pytest.fixture
def short_tmp_path() -> Iterator[Path]:
    """Temporary directory with a short path, for use with AF_UNIX sockets.

    pytest's tmp_path embeds the test function name, which can push Unix socket
    paths over the 104-char limit on macOS. This fixture uses a short prefix
    directly in the system tmpdir instead.
    """
    with tempfile.TemporaryDirectory(prefix="ssh") as d:
        yield Path(d)


_FIXED_TEST_HOST_ID: str = "host-00000000000000000000000000000000"

# An app icon that passes the serving gate (``accepted_service_icon``) as a workspace would register it.
GOOD_APP_ICON: str = '<svg viewBox="0 0 24 24"><path d="M2 2h20"/></svg>'


class AppsSeededResolver(StaticBackendResolver):
    """Static resolver carrying the labels, icons, display names, and share kinds the home page's app list reads."""

    labels_by_agent_id: dict[str, dict[str, str]] = Field(default_factory=dict, frozen=True)
    icons_by_agent_id: dict[str, dict[str, str]] = Field(default_factory=dict, frozen=True)
    display_names_by_agent_id: dict[str, dict[str, str]] = Field(default_factory=dict, frozen=True)
    share_kinds_by_agent_id: dict[str, dict[str, ServiceShareKind]] = Field(default_factory=dict, frozen=True)

    def list_service_labels_for_agent(self, agent_id: AgentId) -> dict[ServiceName, str]:
        return {ServiceName(name): label for name, label in self.labels_by_agent_id.get(str(agent_id), {}).items()}

    def list_service_icons_for_agent(self, agent_id: AgentId) -> dict[ServiceName, str]:
        return {ServiceName(name): icon for name, icon in self.icons_by_agent_id.get(str(agent_id), {}).items()}

    def list_service_display_names_for_agent(self, agent_id: AgentId) -> dict[ServiceName, str]:
        return {
            ServiceName(name): value for name, value in self.display_names_by_agent_id.get(str(agent_id), {}).items()
        }

    def list_service_share_kinds_for_agent(self, agent_id: AgentId) -> dict[ServiceName, ServiceShareKind]:
        return {ServiceName(name): kind for name, kind in self.share_kinds_by_agent_id.get(str(agent_id), {}).items()}


def make_apps_seeded_resolver(agent_id: str) -> AppsSeededResolver:
    """A workspace with one app with a good icon, one with an unusable icon, a system app, and an internal service."""
    return AppsSeededResolver(
        url_by_agent_and_service={
            agent_id: {
                "system_interface": "http://127.0.0.1:9001",
                "reading-list": "http://127.0.0.1:9002",
                "terminal": "http://127.0.0.1:9003",
                "owner-exec": "http://127.0.0.1:9004",
                "zenbox": "http://127.0.0.1:9005",
            }
        },
        labels_by_agent_id={agent_id: {"reading-list": "reading-list-k3j9x2ab", "terminal": "terminal-aa"}},
        icons_by_agent_id={agent_id: {"reading-list": GOOD_APP_ICON, "zenbox": '<svg onload="x()"></svg>'}},
        display_names_by_agent_id={agent_id: {"reading-list": "Reading List"}},
        share_kinds_by_agent_id={
            agent_id: {
                "reading-list": ServiceShareKind.APP,
                "terminal": ServiceShareKind.SYSTEM,
                "owner-exec": ServiceShareKind.INTERNAL,
                "zenbox": ServiceShareKind.APP,
            }
        },
    )


def make_agents_json(
    *agent_ids: AgentId,
    labels: dict[str, str] | None = None,
    host_name: str | None = None,
    published_endpoints: Sequence[Mapping[str, object]] | None = None,
) -> str:
    """Build a JSON string matching `mngr list --format json` output for the given agent IDs.

    When ``host_name`` is given, each agent carries a ``host`` object with that
    name so the resolver's ``host_name_by_host_id`` (the canonical host-name
    source) is populated, mirroring real discovery output. ``published_endpoints``
    (raw ``PublishedEndpoint`` objects) lands on that host object as
    ``host.published_endpoints``.
    """
    effective_labels = labels if labels is not None else {"is_primary": "true"}

    def _agent(agent_id: AgentId) -> dict[str, object]:
        entry: dict[str, object] = {"id": str(agent_id), "labels": effective_labels}
        if host_name is not None or published_endpoints is not None:
            host: dict[str, object] = {"id": _FIXED_TEST_HOST_ID}
            if host_name is not None:
                host["name"] = host_name
            if published_endpoints is not None:
                host["published_endpoints"] = [dict(endpoint) for endpoint in published_endpoints]
            entry["host"] = host
        return entry

    return json.dumps({"agents": [_agent(agent_id) for agent_id in agent_ids]})


def make_service_log(service: str, url: str, label: str = "", display_name: str = "") -> str:
    """Build a single JSONL line matching the services/events.jsonl format.

    ``label`` is the service's origin label (``<name>-<rand>``); omit it for the
    legacy (label-less) shape. ``display_name`` is what users read for the
    service; omit it for a service registered without a manifest.
    """
    entry: dict[str, str] = {"service": service, "url": url}
    if label:
        entry["label"] = label
    if display_name:
        entry["display_name"] = display_name
    return json.dumps(entry) + "\n"


def seed_provider_snapshots(
    resolver: MngrCliBackendResolver,
    providers: tuple[DiscoveredProvider, ...] = (),
    error_by_provider_name: Mapping[ProviderInstanceName, DiscoveryError] | None = None,
    last_snapshot_at: datetime | None = None,
) -> None:
    """Feed per-provider discovery snapshots into ``resolver`` via its per-provider merge API.

    Convenience for tests that previously seeded provider state through the old
    global ``update_providers`` in a single call: it fans the healthy providers
    and the errored-provider entries into one ``update_providers`` call each,
    every entry stamped with ``last_snapshot_at`` (defaulting to now). A real
    provider snapshot carries either a constructed provider or an error, so the
    two groups are kept distinct here.
    """
    snapshot_at = last_snapshot_at if last_snapshot_at is not None else datetime.now(timezone.utc)
    for provider in providers:
        resolver.update_providers(
            provider_name=provider.provider_name, provider=provider, error=None, last_snapshot_at=snapshot_at
        )
    for provider_name, error in (error_by_provider_name or {}).items():
        resolver.update_providers(
            provider_name=provider_name, provider=None, error=error, last_snapshot_at=snapshot_at
        )


def make_resolver_with_data(
    agents_json: str | None = None,
    service_logs: dict[str, str] | None = None,
) -> MngrCliBackendResolver:
    """Create a MngrCliBackendResolver pre-populated with test data.

    agents_json is a JSON string matching `mngr list --format json` format, used to populate
    agent IDs and SSH info. service_logs is a mapping of agent ID string to raw
    services/events.jsonl content, parsed to populate the service URL map for each agent.
    """
    resolver = MngrCliBackendResolver()

    if agents_json is not None:
        parsed = parse_agents_from_json(agents_json)
        # Build DiscoveredAgent objects from the JSON for list_known_workspace_ids()
        raw = json.loads(agents_json)
        discovered = tuple(
            DiscoveredAgent(
                # Honor a per-agent host id when the test data provides one so
                # multi-workspace tests get distinct hosts; else the fixed id.
                host_id=HostId(a.get("host", {}).get("id", _FIXED_TEST_HOST_ID)),
                agent_id=AgentId(a["id"]),
                agent_name=AgentName(a.get("name", a["id"])),
                # Honor a per-agent provider instance name (e.g. an imbue_cloud
                # account instance for cloud-row tests); else the local default.
                provider_name=ProviderInstanceName(a.get("provider", "local")),
                certified_data={"labels": a.get("labels", {})},
            )
            for a in raw.get("agents", [])
            if "id" in a
        )
        resolver.update_agents(
            ParsedAgentsResult(
                agent_ids=parsed.agent_ids,
                discovered_agents=discovered,
                ssh_info_by_agent_id=parsed.ssh_info_by_agent_id,
                host_name_by_host_id=parsed.host_name_by_host_id,
                published_endpoints_by_agent_id=parsed.published_endpoints_by_agent_id,
            )
        )

    if service_logs:
        for agent_id_str, log_content in service_logs.items():
            records = parse_service_log_records(log_content)
            services: dict[str, str] = {}
            labels: dict[str, str] = {}
            display_names: dict[str, str] = {}
            for record in records:
                if isinstance(record, ServiceLogRecord):
                    services[str(record.service)] = record.url
                    if record.label:
                        labels[str(record.service)] = record.label
                    if record.display_name:
                        display_names[str(record.service)] = record.display_name
            resolver.update_services(AgentId(agent_id_str), services, labels, display_names=display_names)

    return resolver


@pytest.fixture(autouse=True)
def _forget_web_login_flows() -> Iterator[None]:
    """Start each test with no browser sign-in flows tracked.

    The flow table is process-wide, and a new sign-in joins any flow still
    running, so a flow one test leaves running would be joined by the next.
    """
    with _web_login_flows_lock:
        _web_login_flows.clear()
    yield
    with _web_login_flows_lock:
        _web_login_flows.clear()


@pytest.fixture(autouse=True)
def _forget_service_sign_in_options() -> Iterator[None]:
    """Keep each test's latchkey double out of the next test's sign-in cache.

    How a service connects is remembered for the life of the process, since it
    is a property of the latchkey binary. Tests swap that binary for a double
    per test, so the memo has to go with it.
    """
    clear_service_sign_in_options_cache()
    yield
    clear_service_sign_in_options_cache()
