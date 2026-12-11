"""Test doubles for the latchkey-extension HTTP client and the latchkey CLI.

Per CLAUDE.md, do not create tests for this module itself; the helpers
are exercised through the tests that import them.
"""

import json
import os
import sys
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Final
from uuid import uuid4

import psutil
from pydantic import Field
from pydantic import JsonValue
from pydantic import PrivateAttr
from pydantic import SecretStr
from pydantic import SkipValidation

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClientError
from imbue.minds.desktop_client.latchkey.gateway_client import PermissionRequestRefusedError
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_ACCOUNTS
from imbue.minds.desktop_client.latchkey.handlers.messaging import MngrMessageSender
from imbue.minds.desktop_client.latchkey.latchkey_access import LatchkeyAccess
from imbue.minds.desktop_client.latchkey.local_doorway import LocalDoorway
from imbue.minds.desktop_client.latchkey.local_doorway import LocalDoorwayAddresses
from imbue.minds.desktop_client.latchkey.local_doorway import choose_local_doorway_addresses
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_local_doorway_answer_key_path
from imbue.minds.desktop_client.latchkey.machine_access import MachineAccess
from imbue.minds.desktop_client.latchkey.machine_requests import MachineHeldRequests
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequest
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequestsReading
from imbue.minds.desktop_client.latchkey.machine_requests import MachineVerdict
from imbue.minds.desktop_client.latchkey.machine_requests import REQUESTS_OPERATION
from imbue.minds.desktop_client.latchkey.permission_overview import SELF_SCOPE
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import write_executable_script
from imbue.mngr_latchkey.account_scopes import build_account_grant
from imbue.mngr_latchkey.baseline_permissions import AGENT_BASELINE_PERMISSIONS
from imbue.mngr_latchkey.core import CredentialStatus
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyServiceInfo
from imbue.mngr_latchkey.core import ServiceAccountCredential
from imbue.mngr_latchkey.desktop_egress import DesktopEgressRoute
from imbue.mngr_latchkey.desktop_egress import parse_desktop_egress_rules
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.devices import DesktopDeviceIdentity
from imbue.mngr_latchkey.file_sharing import FileSharingAccess
from imbue.mngr_latchkey.file_sharing import FileSharingGrant
from imbue.mngr_latchkey.file_sharing import file_sharing_permission_name
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote.credentials import POLICY_ROUTE_OPERATION
from imbue.mngr_latchkey.services_catalog import ServicePermissionInfo
from imbue.mngr_latchkey.services_catalog import ServicesCatalog
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import desktop_egress_rules_path_for_host
from imbue.mngr_latchkey.store import link_opaque_permissions_to_host
from imbue.mngr_latchkey.store import new_opaque_permissions_path
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import save_permissions
from imbue.mngr_latchkey.testing import make_full_fake_latchkey


def _atomic_write_text(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` atomically (tmp file + ``os.replace``).

    Mirrors the real gateway ``permissions`` extension, which never leaves a
    partially-written file behind. This matters because Imbue Studio revokes across
    workspaces on a background thread while other code (and tests) may read the
    same file concurrently; a plain ``write_text`` truncates first, so a racing
    reader could observe an empty file and fail to parse it.
    """
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(content)
    os.replace(tmp_path, path)


# What approving an ``accounts`` request writes, as the gateway's extension names it.
_ACCOUNTS_READ_PERMISSION: Final[str] = "minds-accounts-read"


class RecordedSetPermissionCall(FrozenModel):
    """Recorded args from one :meth:`FakeLatchkeyGatewayClient.set_permission_rule` call."""

    permissions_file_path: Path = Field(description="Target permissions file the caller asked us to edit.")
    rule_key: str = Field(description="Detent schema name being upserted as a rule.")
    granted_permissions: tuple[str, ...] = Field(description="Permission schemas the caller granted.")
    schemas: Mapping[str, JsonValue] = Field(
        default_factory=dict,
        description="Schema definitions the caller asked us to merge into the file.",
    )


class FakeLatchkeyGatewayClient(LatchkeyGatewayClient):
    """In-process double for :class:`LatchkeyGatewayClient`.

    Behaves like the real client minus the HTTP layer:

    * ``set_permission_rule`` actually mutates the named file on disk
      via the same :mod:`imbue.mngr_latchkey.store` helpers the real
      extension uses, so tests that assert on the post-grant
      permissions file work unchanged.
    * ``delete_permission_request`` records the deleted ids in memory.
    * ``file_permission_request_as_filed_elsewhere`` records the body and
      target under the given id (``filed_elsewhere``), refusing the ids in
      ``refused_request_ids`` as the gateway would a bad body, and answering
      that it filed nothing for the ids in ``already_pending_request_ids``,
      as the gateway does for a request it holds. Approving an
      ``accounts`` request filed that way writes its permission into the
      target, as the extension does for the request it holds.
    * ``iter_permission_requests`` raises -- streaming is not modelled
      by this fake; tests that need streaming should use a custom
      subclass or talk to a real gateway.
    """

    local_device_id: str = Field(
        default="",
        description=(
            "The desktop the stand-in gateway runs on, which file-sharing grants are minted for. Empty, like a "
            "gateway not told its device, it refuses to grant file sharing."
        ),
    )
    _set_calls: list[RecordedSetPermissionCall] = PrivateAttr(default_factory=list)
    _deleted_request_ids: list[str] = PrivateAttr(default_factory=list)
    _deleted_rule_calls: list[tuple[Path, str]] = PrivateAttr(default_factory=list)
    # Requests filed through this fake, by id, awaiting approval.
    _pending_file_shares: dict[str, tuple[str, FileSharingAccess, Path]] = PrivateAttr(default_factory=dict)
    # Requests filed here as a remote machine recorded them, by id: the body and the target.
    _filed_elsewhere: dict[str, tuple[dict[str, JsonValue], Path]] = PrivateAttr(default_factory=dict)
    _approved_request_ids: list[str] = PrivateAttr(default_factory=list)
    refused_request_ids: tuple[str, ...] = Field(
        default=(),
        description="Request ids this fake refuses to file as filed elsewhere, as the gateway would a bad body.",
    )
    already_pending_request_ids: tuple[str, ...] = Field(
        default=(),
        description="Request ids this fake holds as pending already, so filing one as filed elsewhere files nothing.",
    )

    @property
    def set_calls(self) -> tuple[RecordedSetPermissionCall, ...]:
        """Recorded set_permission_rule calls in the order they arrived."""
        return tuple(self._set_calls)

    @property
    def deleted_request_ids(self) -> tuple[str, ...]:
        """Request ids the test code asked to delete, in arrival order."""
        return tuple(self._deleted_request_ids)

    @property
    def approved_request_ids(self) -> tuple[str, ...]:
        """The requests filed here as filed elsewhere that were then approved, in arrival order."""
        return tuple(self._approved_request_ids)

    @property
    def filed_elsewhere(self) -> dict[str, tuple[dict[str, JsonValue], Path]]:
        """The requests filed here under a machine's id: ``(body, target)`` by request id."""
        return dict(self._filed_elsewhere)

    @property
    def deleted_rule_calls(self) -> tuple[tuple[Path, str], ...]:
        """``(path, rule_key)`` pairs the test code asked to delete, in arrival order."""
        return tuple(self._deleted_rule_calls)

    # ``get_permission_rules`` is deliberately *not* overridden: the real
    # implementation is a pure view over ``get_permissions_config``, which this
    # fake replaces, so it works unchanged (and cannot drift).

    def delete_permission_rule(
        self,
        permissions_file_path: Path,
        rule_key: str,
    ) -> None:
        """Remove the rule in-process, matching the real extension's filesystem effect."""
        self._deleted_rule_calls.append((permissions_file_path, rule_key))
        if not permissions_file_path.is_file():
            return
        existing = json.loads(permissions_file_path.read_text())
        existing_rules = existing.get("rules", [])
        new_rules = [rule for rule in existing_rules if rule_key not in rule]
        updated = {**existing, "rules": new_rules}
        _atomic_write_text(permissions_file_path, json.dumps(updated, indent=2))

    def get_permissions_config(
        self,
        permissions_file_path: Path,
    ) -> LatchkeyPermissionsConfig:
        """Read the on-disk file directly, matching the real extension's GET response."""
        if not permissions_file_path.is_file():
            return LatchkeyPermissionsConfig()
        return LatchkeyPermissionsConfig.model_validate_json(permissions_file_path.read_text())

    def create_file_sharing_request(
        self,
        agent_id: str,
        path: str,
        access: FileSharingAccess,
        target: Path,
    ) -> str:
        """Record a file-sharing request; :meth:`approve_permission_request` applies it."""
        if not self.local_device_id:
            raise LatchkeyGatewayClientError("file sharing is not configured on this gateway: no local device id")
        if not path.startswith(("/", "~")):
            raise PermissionRequestRefusedError(f"Invalid request body: payload.'path' must be absolute: got {path}.")
        request_id = f"fake-request-{len(self._pending_file_shares) + 1}"
        self._pending_file_shares[request_id] = (path, access, target)
        return request_id

    def approve_permission_request(
        self,
        request_id: str,
        override_body: Mapping[str, JsonValue] | None = None,
    ) -> None:
        """Apply a request filed through this fake, the way the extension would.

        The real gateway computes a per-path URL pattern and WebDAV verb set;
        the schema written here is a stand-in, since nothing on this side of the
        wire reads it -- only its presence matters, which is what makes a
        revoked grant re-grantable.
        """
        filed_elsewhere = self._filed_elsewhere.get(request_id)
        if filed_elsewhere is not None and filed_elsewhere[0].get("type") == REQUEST_TYPE_ACCOUNTS:
            self._approved_request_ids.append(request_id)
            existing_config = self.get_permissions_config(filed_elsewhere[1])
            names = [name for rule in existing_config.rules for name in rule.get(SELF_SCOPE, [])]
            self.set_permission_rule(
                filed_elsewhere[1],
                SELF_SCOPE,
                [*names, *([] if _ACCOUNTS_READ_PERMISSION in names else [_ACCOUNTS_READ_PERMISSION])],
                schemas={_ACCOUNTS_READ_PERMISSION: {"type": "object"}},
            )
            return
        pending = self._pending_file_shares.pop(request_id, None)
        if pending is None:
            raise LatchkeyGatewayClientError(f"no such request: {request_id}")
        path, access, target = pending
        if override_body is not None and isinstance(override_body.get("path"), str):
            path = str(override_body["path"])
        permission = file_sharing_permission_name(
            FileSharingGrant(access=access, device_id=DesktopDeviceId(self.local_device_id), path=path)
        )
        existing = self.get_permissions_config(target)
        granted = [name for rule in existing.rules for name in rule.get(SELF_SCOPE, [])]
        if permission not in granted:
            granted.append(permission)
        self.set_permission_rule(target, SELF_SCOPE, granted, schemas={permission: {"type": "object"}})

    def set_permission_rule(
        self,
        permissions_file_path: Path,
        rule_key: str,
        granted_permissions: Sequence[str],
        schemas: Mapping[str, JsonValue] | None = None,
    ) -> None:
        """Apply the grant in-process, matching the real extension's filesystem effect."""
        granted_tuple = tuple(granted_permissions)
        self._set_calls.append(
            RecordedSetPermissionCall(
                permissions_file_path=permissions_file_path,
                rule_key=rule_key,
                granted_permissions=granted_tuple,
                schemas=dict(schemas or {}),
            ),
        )
        permissions_file_path.parent.mkdir(parents=True, exist_ok=True)
        existing: dict = {"rules": []}
        if permissions_file_path.is_file():
            existing = json.loads(permissions_file_path.read_text())
        existing_rules = existing.get("rules", [])
        replaced = False
        new_rules: list[dict[str, list[str]]] = []
        for rule in existing_rules:
            if rule_key not in rule:
                new_rules.append(rule)
            elif not replaced:
                new_rules.append({rule_key: list(granted_tuple)})
                replaced = True
            else:
                # Duplicate rule for the same scope; drop it.
                continue
        if not replaced:
            new_rules.append({rule_key: list(granted_tuple)})
        # Mirror the real extension's spread semantics: every key other
        # than ``rules`` is preserved verbatim (notably ``schemas``).
        updated = {**existing, "rules": new_rules}
        # ... and its schema handling: whatever the caller supplied is merged in
        # by name (the extension authors nothing itself).
        if schemas:
            updated["schemas"] = {**existing.get("schemas", {}), **dict(schemas)}
        _atomic_write_text(permissions_file_path, json.dumps(updated, indent=2))

    def delete_permission_request(self, request_id: str) -> None:
        self._deleted_request_ids.append(request_id)

    def file_permission_request_as_filed_elsewhere(
        self,
        body: Mapping[str, JsonValue],
        request_id: str,
        target: Path,
    ) -> bool:
        if request_id in self.refused_request_ids:
            raise PermissionRequestRefusedError(f"refused permission request {request_id}")
        if request_id in self.already_pending_request_ids:
            return False
        self._filed_elsewhere[request_id] = (dict(body), target)
        return True


class UnreadablePermissionsGatewayClient(FakeLatchkeyGatewayClient):
    """A gateway that cannot be asked for a host's permissions."""

    def get_permissions_config(self, permissions_file_path: Path) -> LatchkeyPermissionsConfig:
        raise LatchkeyGatewayClientError(f"the gateway did not answer for {permissions_file_path.name}")


class FixedHostBackendResolver(StaticBackendResolver):
    """Static resolver mapping every known agent to one fixed host.

    What makes a test agent resolvable to a host at all, which is the gate on
    every "carry this edit to the workspace's machine" path.
    """

    fixed_host_id: HostId = Field(description="Host id reported for every known agent.")
    known_agent_ids: tuple[AgentId, ...] = Field(default=(), description="Agents this resolver knows about.")
    provider_name: str | None = Field(
        default=None, description="The provider instance reported for every known agent; None reports none."
    )

    def list_known_agent_ids(self) -> tuple[AgentId, ...]:
        return self.known_agent_ids

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        if agent_id not in self.known_agent_ids:
            return None
        return AgentDisplayInfo(
            agent_name=str(agent_id), host_id=str(self.fixed_host_id), provider_name=self.provider_name
        )


def leave_permissions_on_this_computer(workspace_agent_id: str) -> None:
    """Stand in for the permissions handover of a workspace whose agents run on this computer.

    Satisfies the ``push_permissions_to_machine`` parameter that every edit to a
    host's canonical policy takes. Tests that care what was pushed pass a
    recorder instead; this is for the ones whose subject is the edit.
    """


def leave_copies_on_this_computer_as_they_are(workspace_agent_id: str) -> None:
    """Stand in for reading back the machine of a workspace whose agents run on this computer.

    The real :class:`MachineOperator` finds no machine to read for such a
    workspace, whose copies here are the ones its gateway uses.
    """


def no_well_known_documents(url: str) -> JsonValue | None:
    """Stand in for reading sign-in metadata from a server that publishes none."""
    return None


def build_latchkey_access(
    data_dir: Path,
    latchkey: Latchkey,
    gateway_client: FakeLatchkeyGatewayClient | None = None,
    services_catalog: ServicesCatalog | None = None,
    mngr_caller: RecordingMngrCaller | None = None,
    # The group a notice is sent on: a running one for a test that has one sent, or None for one that does not.
    concurrency_group: ConcurrencyGroup | None = None,
) -> LatchkeyAccess:
    """What the routes about a machine's connections reach ``latchkey`` through, over stand-ins.

    The gateway client defaults to a fresh :func:`build_fake_gateway_client`
    and the catalog to :func:`build_permissions_test_catalog`. The message
    sender records what it was asked to send on ``mngr_caller``, or on a
    caller of its own that nothing reads.
    """
    return LatchkeyAccess(
        data_dir=data_dir,
        latchkey=latchkey,
        services_catalog=services_catalog if services_catalog is not None else build_permissions_test_catalog(),
        gateway_client=gateway_client if gateway_client is not None else build_fake_gateway_client(),
        mngr_message_sender=MngrMessageSender(
            mngr_caller=mngr_caller if mngr_caller is not None else RecordingMngrCaller(),
            concurrency_group=(
                concurrency_group if concurrency_group is not None else ConcurrencyGroup(name="latchkey-access-test")
            ),
        ),
        fetch_well_known_json=no_well_known_documents,
    )


def build_fake_gateway_client() -> FakeLatchkeyGatewayClient:
    """Return a :class:`FakeLatchkeyGatewayClient` ready for use in tests.

    Tests that just need *a* gateway client (rather than one with
    specific URL / password / JWT semantics) call this helper. The fake overrides every method that would otherwise touch
    the credentials, so it needs none of them set.
    """
    return FakeLatchkeyGatewayClient()


# AWS is the browser-less service of the catalog below: latchkey cannot sign in
# to it and advertises the command that stores its credentials instead.
AWS_CREDENTIALS_EXAMPLE: str = "latchkey auth set-nocurl aws <access-key-id> <secret-access-key>"


def _default_credential_examples() -> dict[str, str | None]:
    """The default ``credential_example_by_service``, named rather than a lambda
    so its value type is the field's own.

    ``dict`` is invariant, so a lambda returning ``{"aws": AWS_CREDENTIALS_EXAMPLE}``
    infers ``dict[str, str]``, which is not assignable to ``dict[str, str | None]``
    -- the ``None`` a service advertising no example needs.
    """
    return {"aws": AWS_CREDENTIALS_EXAMPLE}


class FakeAccountsLatchkey(Latchkey):
    """``Latchkey`` double whose account commands run against an in-memory map.

    Covers the five calls every permissions surface makes: ``auth_list`` and
    ``services_info`` report the configured accounts, ``auth_set_credentials``
    and ``add_account`` each store one (so a connect really does produce an
    account on the next read, whether it was typed in or signed in), and
    ``auth_clear`` removes one -- which is what lets
    :func:`disconnect_account`'s follow-up read see the clear.

    ``credential_example_by_service`` names the services latchkey CANNOT sign in
    to through a browser, mapped to the ``setCredentialsExample`` each one
    advertises (``None`` for a service that advertises none). Everything absent
    from it signs in through a browser, so a caller that treats the two alike
    fails somewhere. It defaults to AWS, the browser-less service of
    :data:`PERMISSIONS_CATALOG_PAYLOAD`, so the two ways of connecting a service
    are both reachable without every test spelling the mapping out; a test that
    passes its own mapping replaces the default entirely.
    """

    accounts_by_service: dict[str, list[str]] = Field(default_factory=dict)
    credential_example_by_service: dict[str, str | None] = Field(
        default_factory=_default_credential_examples,
    )
    auth_set_result: tuple[bool, str] = Field(default=(True, ""))
    auth_set_calls: list[tuple[str, tuple[str, ...]]] = Field(default_factory=list)
    auth_clear_result: tuple[bool, str] = Field(default=(True, ""))
    cleared_calls: list[tuple[str, str | None]] = Field(default_factory=list)
    sign_in_result: tuple[bool, str] = Field(
        default=(True, ""),
        description="What every browser sign-in of the fake (``add_account`` and ``auth_browser``) returns.",
    )
    added_account_calls: list[tuple[str, bool]] = Field(
        default_factory=list,
        description="Every ``add_account`` call as ``(service_name, is_system_browser)``.",
    )
    auth_browser_calls: list[tuple[str, bool]] = Field(
        default_factory=list,
        description="Every ``auth_browser`` call as ``(service_name, is_system_browser)``.",
    )
    system_browser_services: frozenset[str] = Field(
        default=frozenset(),
        description="Services whose ``services_info`` reports the ``systemBrowserLogin`` capability.",
    )
    added_account_name: str = Field(
        default="signed-in@example.com",
        description="Account a successful browser sign-in stores, the way latchkey reports the one logged in as.",
    )

    def _accounts_for(self, service_name: str) -> tuple[ServiceAccountCredential, ...]:
        return tuple(
            ServiceAccountCredential(account=account, credential_status=CredentialStatus.VALID)
            for account in self.accounts_by_service.get(service_name, [])
        )

    def read_auth_list(self, *, is_offline: bool = False) -> dict[str, tuple[ServiceAccountCredential, ...]]:
        del is_offline
        return {service: self._accounts_for(service) for service in self.accounts_by_service}

    def services_info(self, service_name: str, *, is_offline: bool = False) -> LatchkeyServiceInfo | None:
        del is_offline
        accounts = self._accounts_for(service_name)
        is_credentials_only = service_name in self.credential_example_by_service
        return LatchkeyServiceInfo(
            credential_status=CredentialStatus.VALID if accounts else CredentialStatus.MISSING,
            accounts=accounts,
            auth_options=frozenset({"set"} if is_credentials_only else {"browser", "set"}),
            set_credentials_example=self.credential_example_by_service.get(service_name),
            is_system_browser_login_supported=service_name in self.system_browser_services,
        )

    def add_account(self, service_name: str, *, is_system_browser: bool = False) -> tuple[bool, str]:
        self.added_account_calls.append((service_name, is_system_browser))
        return self._complete_sign_in(service_name)

    def auth_browser(
        self,
        service_name: str,
        *,
        is_ephemeral: bool = False,
        account: str | None = None,
        is_system_browser: bool = False,
    ) -> tuple[bool, str]:
        del is_ephemeral, account
        self.auth_browser_calls.append((service_name, is_system_browser))
        return self._complete_sign_in(service_name)

    def _complete_sign_in(self, service_name: str) -> tuple[bool, str]:
        if not self.sign_in_result[0]:
            return self.sign_in_result
        # Mirror latchkey: a completed sign-in turns into an account of the service.
        self.accounts_by_service.setdefault(service_name, []).append(self.added_account_name)
        return self.sign_in_result

    def auth_set_credentials(self, service_name: str, argv: Sequence[str]) -> tuple[bool, str]:
        self.auth_set_calls.append((service_name, tuple(argv)))
        if not self.auth_set_result[0]:
            return self.auth_set_result
        # Mirror latchkey: a stored credential turns into an account of the service.
        account = argv[list(argv).index("--account") + 1]
        self.accounts_by_service.setdefault(service_name, []).append(account)
        return True, ""

    def auth_clear(
        self,
        service_name: str,
        *,
        account: str | None = None,
        is_all: bool = False,
    ) -> tuple[bool, str]:
        del is_all
        self.cleared_calls.append((service_name, account))
        if not self.auth_clear_result[0]:
            return self.auth_clear_result
        if account is not None and service_name in self.accounts_by_service:
            remaining = [stored for stored in self.accounts_by_service[service_name] if stored != account]
            if remaining:
                self.accounts_by_service[service_name] = remaining
            else:
                del self.accounts_by_service[service_name]
        return self.auth_clear_result


# One catalog for every permissions suite, covering the shapes they all need:
# a multi-permission scope with descriptions (Slack), a service with no account
# to offer under Add connection (GitHub), and a browser-less one (AWS).
PERMISSIONS_CATALOG_PAYLOAD: dict[str, object] = {
    "slack": [
        {
            "scope": "slack-api",
            "display_name": "Slack",
            "permissions": [
                {"name": "slack-read-all", "description": "All reads."},
                {"name": "slack-write-all", "description": "All writes."},
                {"name": "slack-chat-read", "description": "Get permalinks."},
                {"name": "slack-chat-write", "description": "Send messages."},
            ],
        },
    ],
    "github": [
        {
            "scope": "github-rest-api",
            "display_name": "GitHub",
            "permissions": [{"name": "github-read-all"}],
        },
    ],
    "aws": [
        {
            "scope": "aws-api",
            "display_name": "AWS",
            "permissions": [{"name": "aws-s3"}],
        },
    ],
}


def build_permissions_test_catalog() -> ServicesCatalog:
    """The catalog :data:`PERMISSIONS_CATALOG_PAYLOAD` describes."""
    return ServicesCatalog.from_catalog_payload(PERMISSIONS_CATALOG_PAYLOAD)


# A hosted MCP service, for the suites that exercise implicit permissions: the
# session handshake every grant carries, beside two permissions the user picks.
IMPLICIT_PERMISSIONS_CATALOG_PAYLOAD: dict[str, object] = {
    "notion-mcp": [
        {
            "scope": "notion-mcp-api",
            "display_name": "Notion (MCP)",
            "permissions": [
                {
                    "name": "notion-mcp-session",
                    "description": "Open and maintain an MCP session.",
                    "is_implicit": True,
                },
                {"name": "notion-mcp-read-all", "description": "Read everything."},
                {"name": "notion-mcp-search", "description": "Search the workspace."},
            ],
        },
    ],
}


def build_implicit_permissions_test_catalog() -> ServicesCatalog:
    """The catalog :data:`IMPLICIT_PERMISSIONS_CATALOG_PAYLOAD` describes."""
    return ServicesCatalog.from_catalog_payload(IMPLICIT_PERMISSIONS_CATALOG_PAYLOAD)


def implicit_permissions_test_info() -> ServicePermissionInfo:
    """The ``notion-mcp-api`` scope of :data:`IMPLICIT_PERMISSIONS_CATALOG_PAYLOAD`."""
    info = build_implicit_permissions_test_catalog().get_by_scope("notion-mcp-api")
    if info is None:
        raise AssertionError("expected the implicit-permissions test catalog to expose the notion-mcp-api scope")
    return info


def seed_connector_grant(
    plugin_data_dir: Path,
    host_id: HostId,
    scope: str,
    account: str,
    permissions: tuple[str, ...],
    base_scope_schema: Mapping[str, JsonValue] | None = None,
) -> None:
    """Write the per-host permissions file production writes for a connector grant."""
    rule_key, granted, schemas = build_account_grant(scope, account, permissions, base_scope_schema)
    save_permissions(
        permissions_path_for_host(plugin_data_dir, host_id),
        LatchkeyPermissionsConfig(rules=({rule_key: list(granted)},), schemas=schemas),
    )


def read_desktop_egress_rules_copy(plugin_data_dir: Path, host_id: HostId) -> dict[str, DesktopEgressRoute]:
    """The routes this computer's copy of the host's desktop egress rules file names."""
    rules_path = desktop_egress_rules_path_for_host(plugin_data_dir, host_id)
    return parse_desktop_egress_rules(rules_path.read_text()).route_by_service_name


STAND_IN_DOORWAY_REPORT_ENV_VAR: Final[str] = "STAND_IN_DOORWAY_REPORT"

# The computer a doorway under test is started as.
LOCAL_DOORWAY_TEST_DEVICE: Final[DesktopDeviceIdentity] = DesktopDeviceIdentity(
    device_id=DesktopDeviceId("desktop-3382"), hostname="laptop-3382.local"
)


def write_stand_in_doorway(
    directory: Path,
    # Whether the stand-in stays up when it is asked to stop, as a doorway does while it holds a request.
    is_sigterm_ignored: bool = False,
    # Why the stand-in serves no agent, which its status then says, never opening the agent port.
    # None for a stand-in that serves agents.
    agent_listener_not_serving_reason: str | None = None,
    # The key the stand-in's status says its signed listener answers with. None for a stand-in from before
    # that listener, whose status names none.
    answer_key: str | None = None,
) -> Path:
    """Write a stand-in for the doorway: it binds what it is told, reports its start, and answers its status.

    Each start appends one line to the file ``STAND_IN_DOORWAY_REPORT_ENV_VAR`` names: its arguments, its pid
    and its environment. The line is written before either listener accepts a connection, so whatever waited
    for them can read it.
    """
    is_serving_agents = agent_listener_not_serving_reason is None
    status: dict[str, JsonValue] = {
        "doorway_version": "stand-in",
        "role": "desktop",
        "agent_listener": {
            "state": "SERVING" if is_serving_agents else "NOT_SERVING",
            "reason": agent_listener_not_serving_reason,
        },
    }
    if answer_key is not None:
        status["signed_listener"] = {"state": "OPEN", "reason": None, "host_id": None, "answer_key": answer_key}
    bind_agent_port = (
        "agents = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "agents.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "agents.bind((os.environ['LATCHKEY_GATEWAY_LISTEN_HOST'], int(os.environ['LATCHKEY_GATEWAY_LISTEN_PORT'])))\n"
        "listeners.append(agents)\n"
    )
    script = directory / "doorway"
    write_executable_script(
        script,
        f"#!{sys.executable}\n"
        "import json, os, signal, socket, socketserver, sys\n"
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if is_sigterm_ignored else "")
        + "listeners = []\n"
        + (bind_agent_port if is_serving_agents else "")
        + "owner_socket_path = os.environ['DOORWAY_OWNER_SOCKET_PATH']\n"
        "if os.path.exists(owner_socket_path):\n"
        "    os.unlink(owner_socket_path)\n"
        f"status = {json.dumps(status)!r}.encode()\n"
        "head = 'HTTP/1.1 %s\\r\\nContent-Type: application/json\\r\\nContent-Length: %d\\r\\nConnection: close\\r\\n\\r\\n'\n"
        "class Owner(socketserver.BaseRequestHandler):\n"
        "    def handle(self):\n"
        "        connection = self.request\n"
        "        connection.settimeout(5)\n"
        "        request = b''\n"
        "        try:\n"
        "            while b'\\r\\n\\r\\n' not in request:\n"
        "                received = connection.recv(65536)\n"
        "                if not received:\n"
        "                    break\n"
        "                request += received\n"
        "            is_status_read = request.startswith(b'GET /doorway/v1/status ')\n"
        "            body = status if is_status_read else b'{}'\n"
        "            code = '200 OK' if is_status_read else '404 Not Found'\n"
        # A caller that only tried the socket sent nothing, and is answered nothing.
        "            if request:\n"
        "                connection.sendall((head % (code, len(body))).encode() + body)\n"
        "        except OSError:\n"
        "            pass\n"
        "owner = socketserver.UnixStreamServer(owner_socket_path, Owner, bind_and_activate=False)\n"
        "owner.server_bind()\n"
        f"with open(os.environ['{STAND_IN_DOORWAY_REPORT_ENV_VAR}'], 'a') as report:\n"
        "    report.write(json.dumps({'role': sys.argv[1:], 'pid': os.getpid(), 'env': dict(os.environ)}) + '\\n')\n"
        "for listener in listeners:\n"
        "    listener.listen()\n"
        "owner.server_activate()\n"
        "owner.serve_forever()\n",
    )
    return script


def stand_in_doorway_report_path(tmp_path: Path) -> Path:
    """Where the stand-in doorway of a doorway built by :func:`build_local_doorway_for_test` reports its starts."""
    return tmp_path / "doorway-starts.jsonl"


def _prepare_nothing() -> None:
    pass


def local_doorway_latchkey_directory_for_test(tmp_path: Path) -> Path:
    """The latchkey directory of the doorway :func:`build_local_doorway_for_test` builds under ``tmp_path``."""
    return tmp_path / "doorway-latchkey"


def build_local_doorway_for_test(
    tmp_path: Path,
    concurrency_group: ConcurrencyGroup,
    # The program the doorway is started from, or None for a build that has none.
    doorway_binary: Path | str | None,
    prepare_directory: Callable[[], None] = _prepare_nothing,
    # Where the doorway is told to listen; a free port and a socket under ``tmp_path`` when not given.
    addresses: LocalDoorwayAddresses | None = None,
    start_timeout_seconds: float = 20.0,
    watch_interval_seconds: float = 3600.0,
) -> LocalDoorway:
    """A doorway of this computer over a fake latchkey under ``tmp_path``, never watched unless a test asks.

    A stand-in program it starts reports to :func:`stand_in_doorway_report_path`.
    """
    latchkey = make_full_fake_latchkey(local_doorway_latchkey_directory_for_test(tmp_path))
    return LocalDoorway(
        doorway_binary=None if doorway_binary is None else str(doorway_binary),
        latchkey=latchkey,
        device=LOCAL_DOORWAY_TEST_DEVICE,
        prepare_directory=prepare_directory,
        addresses=(
            addresses
            if addresses is not None
            # A tier of this doorway's own: where ``tmp_path`` is too long for a socket, the socket goes to a
            # directory named for the tier, which no other test's doorway may share.
            else choose_local_doorway_addresses(
                latchkey.listen_host, tmp_path / "state", f"test-{get_short_random_string()}"
            )
        ),
        answer_key_path=resolve_local_doorway_answer_key_path(tmp_path / "state"),
        extra_env={
            "LATCHKEY_EXTENSION_MINDS_API_URL": "http://127.0.0.1:8420",
            STAND_IN_DOORWAY_REPORT_ENV_VAR: str(stand_in_doorway_report_path(tmp_path)),
        },
        parent_pid=os.getpid(),
        concurrency_group=concurrency_group,
        start_timeout_seconds=start_timeout_seconds,
        watch_interval_seconds=watch_interval_seconds,
    )


class StandInDoorwayStart(FrozenModel):
    """One start of the stand-in doorway, as it reported it."""

    role: tuple[str, ...]
    pid: int
    env: Mapping[str, str]


def read_stand_in_doorway_starts(report_path: Path) -> tuple[StandInDoorwayStart, ...]:
    """Every start the stand-in doorway reported to ``report_path``, oldest first."""
    if not report_path.exists():
        return ()
    return tuple(StandInDoorwayStart.model_validate_json(line) for line in report_path.read_text().splitlines())


def is_doorway_program_running(doorway_binary: Path) -> bool:
    """Whether any process is running the program at ``doorway_binary``.

    What ``LocalDoorway.is_running`` cannot say of a doorway it stopped or
    failed to start: it no longer holds that process. A process that has
    exited and is not reaped yet is not running.
    """
    return any(
        str(doorway_binary) in (process.info["cmdline"] or ()) and process.info["status"] != psutil.STATUS_ZOMBIE
        for process in psutil.process_iter(["cmdline", "status"])
    )


class PinnedProviderMachineAccess(MachineAccess):
    """A ``MachineAccess`` whose every workspace runs on one given provider instance, so no settings are loaded."""

    pinned_provider: SkipValidation[ProviderInstanceInterface] = Field(
        frozen=True, description="The provider instance every machine is opened through."
    )

    def _provider_name_for(self, workspace_agent_id: str) -> str:
        del workspace_agent_id
        return "imbue_cloud"

    def _provider_for(self, provider_name: str) -> ProviderInstanceInterface:
        del provider_name
        return self.pinned_provider


def machine_access_over_one_remote_workspace(
    tmp_path: Path,
    provider: ProviderInstanceInterface,
    # The workspace's agent id, or None for a new one.
    agent_id: AgentId | None = None,
) -> tuple[MachineAccess, HostId, str]:
    """A ``MachineAccess`` that knows one workspace, whose host has a machine of its own reached through ``provider``.

    Returns the access, the workspace's host, and the workspace's agent id.
    """
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir(parents=True)
    latchkey = FakeAccountsLatchkey(latchkey_directory=latchkey_directory, latchkey_binary="/nonexistent")
    known_agent_id = agent_id if agent_id is not None else AgentId()
    host_id = HostId.generate()
    store_machine_encryption_key(latchkey.plugin_data_dir, host_id, SecretStr("machine-key-4471"))
    access = PinnedProviderMachineAccess(
        latchkey=latchkey,
        device_id=device_id_for_test("machine-access"),
        concurrency_group=ConcurrencyGroup(name="machine-access-test"),
        backend_resolver=FixedHostBackendResolver(
            url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(known_agent_id,)
        ),
        pinned_provider=provider,
    )
    return access, host_id, str(known_agent_id)


# The operations of a machine that keeps its own policy and its agents' requests, as its doorway names them: the
# ones about its policy and its requests, and none of the ones whose naming stops a push of credentials.
OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY: Final[frozenset[str]] = frozenset(
    {"snapshot", "policy.grant", POLICY_ROUTE_OPERATION, REQUESTS_OPERATION, "requests.resolve"}
)

# When the requests a test's machine keeps were filed.
MACHINE_REQUEST_FILED_AT: Final[datetime] = datetime(2026, 11, 28, 0, 54, 44, 270000, tzinfo=timezone.utc)


def build_machine_request(
    agent_id: str,
    kind: str,
    payload: Mapping[str, JsonValue],
    # The computers the request is addressed to: '*', their device ids, or None for a third-party service's.
    devices: str | tuple[str, ...] | None,
) -> MachineRequest:
    """A pending request as a machine that keeps its own answers it, under a fresh id."""
    return MachineRequest(
        request_id=uuid4().hex,
        agent_id=agent_id,
        kind=kind,
        payload=dict(payload),
        rationale="The agent's reason.",
        created_at=MACHINE_REQUEST_FILED_AT,
        devices=devices,
    )


def link_permissions_handle_to_host(plugin_data_dir: Path, host_id: HostId) -> Path:
    """The handle an agent's gateway token names, linked to its host's policy as creating the agent links it.

    This computer's gateway records it as the ``target`` of every request an
    agent on ``host_id`` files, whatever agent the request names.
    """
    handle = new_opaque_permissions_path(plugin_data_dir)
    handle.parent.mkdir(parents=True, exist_ok=True)
    save_permissions(handle, AGENT_BASELINE_PERMISSIONS)
    link_opaque_permissions_to_host(plugin_data_dir, handle, host_id)
    return handle


def machine_requests_held_for(
    host_id: HostId,
    pending: Sequence[MachineRequest] = (),
    resolved: Sequence[MachineVerdict] = (),
) -> MachineHeldRequests:
    """What this computer holds once the machine of ``host_id`` was read to keep ``pending`` and ``resolved``."""
    held_requests = MachineHeldRequests()
    held_requests.serve(frozenset({host_id}))
    held_requests.record(host_id, MachineRequestsReading(pending=tuple(pending), resolved=tuple(resolved)))
    return held_requests
