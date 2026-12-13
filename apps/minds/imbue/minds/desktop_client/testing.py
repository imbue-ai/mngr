"""Shared non-fixture test helpers for desktop_client tests."""

import base64
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import stat
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from http.cookies import Morsel
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from pathlib import Path
from typing import Any
from typing import Final

import httpx2
import pytest
from cheroot import wsgi
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from flask import Flask
from itsdangerous import TimestampSigner
from itsdangerous import URLSafeTimedSerializer
from loguru import logger as loguru_logger
from pydantic import AnyUrl
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import SkipValidation
from simple_websocket import Client as SimpleWebsocketClient
from werkzeug.test import TestResponse

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.event_utils import ReadOnlyEvent
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.profiling import get_profiler
from imbue.minds.config.data_types import ClientEnvConfig
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.config.data_types import MNGR_BINARY
from imbue.minds.desktop_client.app_install import INSTALLER_ABSENT_SENTINEL
from imbue.minds.desktop_client.app_install import INSTALLER_PRESENT_SENTINEL
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backend_resolver import ParsedAgentsResult
from imbue.minds.desktop_client.backend_resolver import SYSTEM_SERVICES_AGENT_NAME
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.backup_lease_stub_testing import FAKE_BACKUP_LEASE_PROGRAM_SOURCE
from imbue.minds.desktop_client.backup_lease_stub_testing import FAKE_EXEC_LOG_NAME
from imbue.minds.desktop_client.backup_lease_stub_testing import FAKE_HELD_ANSWERS_NAME
from imbue.minds.desktop_client.backup_lease_stub_testing import FAKE_LEASE_ADDRESS_ENV
from imbue.minds.desktop_client.backup_lease_stub_testing import FAKE_LEASE_FILE_NAME
from imbue.minds.desktop_client.backup_lease_stub_testing import FAKE_REAL_COMMAND_NAME
from imbue.minds.desktop_client.chat_app import EXIT_SENTINEL
from imbue.minds.desktop_client.chat_app import FALLBACK_BEGIN_SENTINEL
from imbue.minds.desktop_client.chat_app import FALLBACK_EXIT_SENTINEL
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.cookie_manager import _COOKIE_SALT
from imbue.minds.desktop_client.cookie_manager import _SESSION_PAYLOAD
from imbue.minds.desktop_client.discovery_health import DiscoveryHealth
from imbue.minds.desktop_client.discovery_health import ProducerRemediator
from imbue.minds.desktop_client.environment_signals import ConnectivityDetector
from imbue.minds.desktop_client.environment_signals import EnvironmentCondition
from imbue.minds.desktop_client.environment_signals import NetworkProber
from imbue.minds.desktop_client.environment_signals import SSH_CHECK_CONTROL_PORT
from imbue.minds.desktop_client.environment_signals import SSH_CHECK_WORKSPACE_PORT
from imbue.minds.desktop_client.environment_signals import SleepTracker
from imbue.minds.desktop_client.environment_signals import SshEndpoint
from imbue.minds.desktop_client.folder_sync import FolderSyncManager
from imbue.minds.desktop_client.folder_sync import FolderSyncStatus
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncState
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.kernel_security import KernelProbe
from imbue.minds.desktop_client.latchkey.gateway_client import AccountsRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import CustomServiceLogin
from imbue.minds.desktop_client.latchkey.gateway_client import CustomServiceRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import FileSharingRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import FileSharingSyncRequest
from imbue.minds.desktop_client.latchkey.gateway_client import PermissionEffect
from imbue.minds.desktop_client.latchkey.gateway_client import PredefinedRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_ACCOUNTS
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_CUSTOM_SERVICE
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_FILE_SHARING
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_PREDEFINED
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_REMOTE_EXECUTION
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_WORKSPACE
from imbue.minds.desktop_client.latchkey.gateway_client import RemoteExecutionRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import StreamedPermissionRequest
from imbue.minds.desktop_client.latchkey.gateway_client import WorkspaceRequestPayload
from imbue.minds.desktop_client.latchkey.machine_requests import HeldRequest
from imbue.minds.desktop_client.latchkey.pending_requests import PendingRequestWithHolder
from imbue.minds.desktop_client.latchkey.pending_requests import PendingRequestsInterface
from imbue.minds.desktop_client.latchkey.response_events import RequestResponseEvent
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.minds_config import NotificationStyle
from imbue.minds.desktop_client.notification import NotificationDispatcher
from imbue.minds.desktop_client.notification import NotificationRequest
from imbue.minds.desktop_client.notification_feed import NotificationDispatchPreferences
from imbue.minds.desktop_client.notification_feed import NotificationFeed
from imbue.minds.desktop_client.restic_cli import _get_restic_binary
from imbue.minds.desktop_client.skill_chat import ACCOUNT_ARGS_BEGIN_SENTINEL
from imbue.minds.desktop_client.skill_chat import ACCOUNT_ARGS_END_SENTINEL
from imbue.minds.desktop_client.skill_chat import ACCOUNT_ARGS_EXIT_SENTINEL
from imbue.minds.desktop_client.skill_chat import NEEDS_ACCOUNT_BINDING_SENTINEL
from imbue.minds.desktop_client.skill_chat import NO_ACCOUNT_STORE_SENTINEL
from imbue.minds.desktop_client.skill_chat import skill_sentinel
from imbue.minds.desktop_client.state import DesktopClientState
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.state import set_state
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.ui_api_passthrough import PASSTHROUGH_UPSTREAM_HEADER
from imbue.minds.desktop_client.ui_api_passthrough import PassthroughErrorCode
from imbue.minds.desktop_client.ui_auth import PASSTHROUGH_REQUEST_HEADER
from imbue.minds.desktop_client.ui_channel import UiChannelBroadcaster
from imbue.minds.desktop_client.ui_models import UiAccountsMessage
from imbue.minds.desktop_client.ui_models import UiClientStateMessage
from imbue.minds.desktop_client.ui_models import UiDeviceResourcesMessage
from imbue.minds.desktop_client.ui_models import UiDiscoveryHealthMessage
from imbue.minds.desktop_client.ui_models import UiEnvironmentMessage
from imbue.minds.desktop_client.ui_models import UiHealthMessage
from imbue.minds.desktop_client.ui_models import UiNotificationsMessage
from imbue.minds.desktop_client.ui_models import UiProvidersMessage
from imbue.minds.desktop_client.ui_models import UiRequestsMessage
from imbue.minds.desktop_client.ui_models import UiWorkspaceUpdateFactsMessage
from imbue.minds.desktop_client.ui_models import UiWorkspacesMessage
from imbue.minds.desktop_client.ui_publisher import DEFAULT_MIN_SECONDS_BETWEEN_UI_PASSES
from imbue.minds.desktop_client.ui_publisher import UiStatePublisher
from imbue.minds.desktop_client.update_apply_window import AGENTS_BEGIN_SENTINEL
from imbue.minds.desktop_client.update_apply_window import AGENTS_END_SENTINEL
from imbue.minds.desktop_client.update_apply_window import AGENTS_FAILED_SENTINEL
from imbue.minds.desktop_client.update_apply_window import BUSY_BEGIN_SENTINEL
from imbue.minds.desktop_client.update_apply_window import BUSY_END_SENTINEL
from imbue.minds.desktop_client.update_apply_window import RUN_BEGIN_SENTINEL
from imbue.minds.desktop_client.update_apply_window import RUN_END_SENTINEL
from imbue.minds.desktop_client.update_apply_window import WATCHDOG_INSTALLED_SENTINEL
from imbue.minds.desktop_client.update_program_stubs_testing import STUB_MNGR_SOURCE
from imbue.minds.desktop_client.update_program_stubs_testing import STUB_TOOL_SOURCE
from imbue.minds.desktop_client.update_status import UpdateRunStatus
from imbue.minds.desktop_client.update_status import UpdateVerdict
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.desktop_client.workspace_program_command import build_workspace_program_archive
from imbue.minds.desktop_client.workspace_program_command import extract_marker_json
from imbue.minds.desktop_client.workspace_routes import SUPPORTED_WORKSPACE_COMPATIBILITY
from imbue.minds.desktop_client.workspace_routes import UPDATE_SETTINGS_OPERATION_NAME
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_PATH
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_SCHEMA
from imbue.minds.desktop_client.workspace_routes import WorkspaceOperation
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_routes import workspace_operation_name
from imbue.minds.desktop_client.workspace_service_route import WorkspaceServiceForwardRoute
from imbue.minds.desktop_client.workspace_template_cache import WorkspaceTemplateCache
from imbue.minds.desktop_client.workspace_update_state import WorkspaceUpdateStateStore
from imbue.minds.primitives import CookieSigningKey
from imbue.minds.primitives import DeviceId
from imbue.minds.primitives import GitUrl
from imbue.minds.primitives import TemplateReleaseTag
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.minds.workspace_programs import update_workspace
from imbue.minds.workspace_programs.background_task_markers import MARKER_ROOT
from imbue.minds.workspace_programs.update_dispatcher import AGENT_PIDS_DIR
from imbue.minds.workspace_programs.update_dispatcher import AgentEnvironment
from imbue.minds.workspace_programs.update_dispatcher import ProgramContext
from imbue.minds.workspace_programs.update_protocol import UPDATE_COMMAND_RESULT_MARKER
from imbue.minds.workspace_programs.workspace_timezone import TIMEZONE_RESULT_MARKER
from imbue.mngr.api.discovery_events import DiscoveredProvider
from imbue.mngr.api.discovery_events import DiscoveryError
from imbue.mngr.api.discovery_events import PersistedProviderInstanceConfig
from imbue.mngr.api.exec import COMMAND_EXECUTION_FAILURE_PREFIX
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderBackendName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.utils.polling import poll_for_value
from imbue.mngr.utils.polling import poll_until
from imbue.mngr_forward.ssh_tunnel import RemoteSSHInfo
from imbue.mngr_forward.testing import make_in_memory_test_ca
from imbue.mngr_forward.tls import LocalCertificateAuthority
from imbue.mngr_forward.tls import build_server_ssl_context
from imbue.mngr_forward.tls import generate_server_credentials
from imbue.mngr_imbue_cloud.config import get_active_profile_dir
from imbue.mngr_imbue_cloud.config import get_sessions_dir
from imbue.mngr_imbue_cloud.connector.session_store import ImbueCloudSessionStore
from imbue.mngr_imbue_cloud.connector.session_store import make_session_from_tokens
from imbue.mngr_imbue_cloud.primitives import ImbueCloudAccount
from imbue.mngr_imbue_cloud.primitives import SuperTokensUserId
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.custom_services import Scheme
from imbue.mngr_latchkey.file_sharing import FileSharingAccess
from imbue.mngr_latchkey.forward_supervisor import LatchkeyForwardSupervisor


class OneMachineProvider(MutableModel):
    """A provider whose every host is one given outer machine."""

    outer: SkipValidation[OuterHostInterface] = Field(description="The outer machine of every host.")

    @contextmanager
    def outer_host_for(self, host_id: HostId) -> Generator[OuterHostInterface | None, None, None]:
        del host_id
        yield self.outer


def device_id_for_test(name: str) -> DeviceId:
    """Deterministic device id for a named fake device in tests (legacy host-id-shaped values)."""
    return DeviceId(f"host-{hashlib.sha256(name.encode()).hexdigest()[:32]}")


# Stand-in probe hosts. Deliberately unresolvable names, so a stub that somehow
# reached the real prober would fail rather than quietly measure the machine
# running the tests.
STUB_CONNECTIVITY_HOSTS: Final[tuple[str, ...]] = ("alpha.example", "beta.example", "gamma.example")

# The same hosts as the public quorum reaches them: port 22. A test that wants a
# network where public SSH works spells it with these.
PUBLIC_SSH_ENDPOINTS: Final[tuple[SshEndpoint, ...]] = tuple(
    SshEndpoint(host=host, port=22) for host in STUB_CONNECTIVITY_HOSTS
)

# Stand-in for Imbue's SSH check host, unresolvable for the same reason as the
# probe hosts, and the two ports the detector asks it on.
STUB_SSH_CHECK_HOST: Final[str] = "ssh-check.example"
STUB_SSH_CHECK_WORKSPACE_PORT_ENDPOINT: Final[SshEndpoint] = SshEndpoint(
    host=STUB_SSH_CHECK_HOST, port=SSH_CHECK_WORKSPACE_PORT
)
STUB_SSH_CHECK_CONTROL_ENDPOINT: Final[SshEndpoint] = SshEndpoint(
    host=STUB_SSH_CHECK_HOST, port=SSH_CHECK_CONTROL_PORT
)

# Every endpoint the SSH facet falls back on once the workspace endpoints fail,
# all answering. A test that wants a network where SSH works spells it with these.
WORKING_SSH_ENDPOINTS: Final[tuple[SshEndpoint, ...]] = PUBLIC_SSH_ENDPOINTS + (
    STUB_SSH_CHECK_WORKSPACE_PORT_ENDPOINT,
    STUB_SSH_CHECK_CONTROL_ENDPOINT,
)


class StubNetworkProber(NetworkProber):
    """Answers the detector's two endpoint questions from settable sets of hosts.

    Injected in place of the socket-backed prober, so the detector under test
    runs its real quorum logic, caching, and callbacks against a network the
    test describes. Mutate the sets mid-test to bring the network up or down.
    """

    reachable_hosts: set[str] = Field(default_factory=set, description="Hosts that answer on the HTTPS port")
    ssh_endpoints: set[SshEndpoint] = Field(
        default_factory=set, description="host:port pairs that serve an SSH banner"
    )
    probed_endpoints: list[str] = Field(
        default_factory=list,
        description=(
            "Every endpoint asked about, in the order the rounds ran. Within one round the order is "
            "whichever of its threads was scheduled first, so an assertion about it has to sort"
        ),
    )

    def is_reachable(self, host: str, port: int) -> bool:
        self.probed_endpoints.append(f"{host}:{port}")
        return host in self.reachable_hosts

    def is_ssh_server(self, host: str, port: int) -> bool:
        self.probed_endpoints.append(f"ssh://{host}:{port}")
        return SshEndpoint(host=host, port=port) in self.ssh_endpoints


class SideEffectingStubNetworkProber(StubNetworkProber):
    """A stub prober that runs a callback as it is asked a round's first question.

    For the tests where something has to land *inside* a probe rather than
    around it. The production probe is seconds long, so whatever a caller read
    before it can move underneath it: a wake that disqualifies the measurement
    in flight, a stop that claims the machine the gate is deciding about, an
    error out of the discovery walk the endpoints come from. Here the callback
    is what moves it, and one that raises interrupts the probe, since it runs
    before the answer -- though not with the exception it raised: the round asks
    its hosts on the group's threads, which hand a raise back wrapped in a
    ``ConcurrencyExceptionGroup``. A test that turns on *which* family the probe
    failed with has to fail the walk itself.

    Disarms itself after firing. Set ``is_armed`` again for a test that needs a
    later probe interrupted too, or construct it disarmed to arm it per case.
    """

    on_first_question: Callable[[], None] = Field(description="Run as the round's first endpoint is asked")
    is_armed: bool = Field(default=True, description="Whether the next round's first question fires the callback")

    # The round asks its hosts on threads of its own, so the disarm has to
    # exclude the others: read-then-clear on its own lets two of them both see
    # an armed prober and fire a callback that is meant to happen once.
    _arming_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def is_reachable(self, host: str, port: int) -> bool:
        with self._arming_lock:
            is_firing = self.is_armed
            self.is_armed = False
        if is_firing:
            self.on_first_question()
        return super().is_reachable(host, port)


def _utc_now_for_test() -> datetime:
    return datetime.now(timezone.utc)


def build_connectivity_detector_over(
    prober: NetworkProber,
    concurrency_group: ConcurrencyGroup,
    *,
    poll_interval_seconds: float = 0.02,
    workspace_ssh_endpoints: tuple[SshEndpoint, ...] = (),
    now_fn: Callable[[], datetime] = _utc_now_for_test,
    shutdown_event: ReadOnlyEvent | None = None,
) -> ConnectivityDetector:
    """A real detector over ``prober``, on hosts that cannot resolve to a real one.

    What a test that brings its own prober wants: the detector's own quorum
    logic, caching, reading generations and callbacks, measuring the network the
    prober describes. Several of these files' probers subclass
    :class:`StubNetworkProber` to make something happen *inside* a round -- a
    wake, a stop, a raise -- which is why they cannot go through
    :func:`build_stub_connectivity_detector`, which builds its own.

    ``probe_hosts`` and ``ssh_check_host`` are not parameters: every test wants
    :data:`STUB_CONNECTIVITY_HOSTS` and :data:`STUB_SSH_CHECK_HOST`, and a site
    that spelled its own could dial the real hosts and measure the machine
    running the suite instead.

    ``concurrency_group`` is the one both of the probe's rounds fan out under,
    the same way production hands it the app's root group -- so a test measures
    the rounds the app actually runs, including a group that refuses them. The
    ``root_concurrency_group`` fixture is one.
    """
    return ConnectivityDetector(
        prober=prober,
        probe_hosts=STUB_CONNECTIVITY_HOSTS,
        ssh_check_host=STUB_SSH_CHECK_HOST,
        poll_interval_seconds=poll_interval_seconds,
        workspace_ssh_endpoints_fn=lambda: workspace_ssh_endpoints,
        now_fn=now_fn,
        shutdown_event=shutdown_event,
        concurrency_group=concurrency_group,
    )


def build_stub_connectivity_detector(
    concurrency_group: ConcurrencyGroup,
    *,
    is_internet_up: bool = True,
    is_ssh_up: bool = True,
    poll_interval_seconds: float = 0.02,
    workspace_ssh_endpoints: tuple[SshEndpoint, ...] = (),
    shutdown_event: ReadOnlyEvent | None = None,
) -> tuple[ConnectivityDetector, StubNetworkProber]:
    """A real detector over a stub prober, plus the prober so a test can change the network.

    ``concurrency_group`` is the one both of the probe's rounds fan out under,
    the same way production hands it the app's root group -- so a test measures
    the rounds the app actually runs. The ``root_concurrency_group`` fixture is
    one.

    ``workspace_ssh_endpoints`` are the endpoints Imbue Studio itself would dial -- the
    ones the SSH facet asks about first. Empty (the default) leaves that facet on
    the check host and the public quorum alone, which is what an app with no
    remote machines has.

    ``is_ssh_up`` only has effect while ``is_internet_up``. A network that answers
    nothing on 443 serves no SSH banner either, so the two spelled independently
    would describe a network ``SocketNetworkProber`` cannot produce, and a test
    that reached the SSH facet over it would be measuring nothing real.

    ``shutdown_event`` is the app going down, for the tests about what a probe
    is allowed to do on the way out. Passed to the constructor rather than
    assigned afterwards, because the constructor is the only way production
    supplies it.

    Returns the detector unprobed: its reading is UNKNOWN until the test calls
    ``probe_now`` (or its background loop does), which is the same state a
    freshly-started or just-woken app is in.
    """
    prober = StubNetworkProber(
        reachable_hosts=set(STUB_CONNECTIVITY_HOSTS) if is_internet_up else set(),
        ssh_endpoints=set(WORKING_SSH_ENDPOINTS) if is_internet_up and is_ssh_up else set(),
    )
    detector = build_connectivity_detector_over(
        prober,
        concurrency_group,
        poll_interval_seconds=poll_interval_seconds,
        workspace_ssh_endpoints=workspace_ssh_endpoints,
        shutdown_event=shutdown_event,
    )
    return detector, prober


def bring_stub_network_up(prober: StubNetworkProber) -> None:
    """Put the stub network back up: every probe host answers on HTTPS, and every SSH endpoint answers.

    The counterpart to ``build_stub_connectivity_detector``'s ``is_internet_up`` /
    ``is_ssh_up``, for the tests that take the network down and then restore it
    mid-test. Leaves the detector's cached reading alone -- a caller that needs
    the detector to *notice* wants :func:`bring_stub_network_back`, or its own
    ``probe_now`` where the number of probes is what it is measuring.
    """
    prober.reachable_hosts = set(STUB_CONNECTIVITY_HOSTS)
    prober.ssh_endpoints = set(WORKING_SSH_ENDPOINTS)


def bring_stub_network_back(detector: ConnectivityDetector, prober: StubNetworkProber) -> None:
    """Bring the stub network up and take the probe that observes it, as the poll loop would."""
    bring_stub_network_up(prober)
    detector.probe_now()


class WriteCountingMindsConfig(MindsConfig):
    """MindsConfig double that counts config-file writes (each is one atomic replace)."""

    _write_count: int = PrivateAttr(default=0)

    def _write_raw(self, data: dict[str, object]) -> None:
        self._write_count += 1
        super()._write_raw(data)

    @property
    def write_count(self) -> int:
        return self._write_count


def make_minds_config_allowing_agent_command_execution(data_dir: Path) -> MindsConfig:
    """A config store with this device's remote-execution switch (Settings > This computer) already on."""
    minds_config = MindsConfig(data_dir=data_dir)
    assert minds_config.set_allow_agent_command_execution_if_version_matches(
        "off", lambda on: "on" if on else "off", True
    )
    return minds_config


def is_workspace_options_pane_hidden(html: str, pane: str) -> bool:
    """Whether the workspace options panel ships ``pane`` hidden (it must ship both).

    Reads the ``hidden`` class off the pane rather than matching its whole class
    attribute, which also carries the layout that lets the pane pin its title
    and nav and scroll its right side. Explodes if the pane is not in the HTML
    at all, so a test cannot pass by asserting a missing pane is not shown.
    """
    match = re.search(rf'data-wsopt-panel="{re.escape(pane)}" class="([^"]*)"', html)
    assert match is not None, f"no {pane!r} pane in the rendered options panel"
    return "hidden" in match.group(1).split()


def workspace_options_pane_html(html: str, pane: str) -> str:
    """The markup of one pane of the workspace options panel, for asserting on its layout.

    The panel ships both panes, so a naive substring search cannot tell which
    one it matched. This slices from the pane's own element to the start of the
    next pane (or the end), which is enough because the two are siblings.
    """
    start = html.find(f'data-wsopt-panel="{pane}"')
    assert start != -1, f"no {pane!r} pane in the rendered options panel"
    next_pane = html.find("data-wsopt-panel=", start + 1)
    return html[start:] if next_pane == -1 else html[start:next_pane]


def make_backdated_session_cookie(signing_key: CookieSigningKey, age_seconds: int) -> str:
    """A session cookie signed with ``signing_key`` but stamped ``age_seconds`` in the past.

    itsdangerous embeds the sign time in the token, so a backdated
    ``TimestampSigner`` mints a structurally valid cookie whose age the
    verifier can measure against the 30-day ceiling -- the only way to witness
    the expiry boundary without controlling the wall clock.
    """

    class _BackdatedSigner(TimestampSigner):
        def get_timestamp(self) -> int:
            return int(time.time()) - age_seconds

    serializer = URLSafeTimedSerializer(
        secret_key=signing_key.get_secret_value(), salt=_COOKIE_SALT, signer=_BackdatedSigner
    )
    return serializer.dumps(_SESSION_PAYLOAD)


def session_cookie_morsel_from_response(response: TestResponse) -> Morsel[str] | None:
    """The ``minds_session`` cookie a response sets, with its attributes, or None when it sets none."""
    jar: SimpleCookie = SimpleCookie()
    for header in response.headers.getlist("Set-Cookie"):
        jar.load(header)
    return jar.get(SESSION_COOKIE_NAME)


def tamper_session_cookie_signed_content(cookie_value: str) -> str:
    """Return a copy of a session cookie altered so it can never re-verify.

    A session cookie is an itsdangerous ``signed-content.signature`` token whose
    signature is an HMAC over the signed-content string; the signature is the
    only segment a verifier base64-decodes, so a flip in its base64 tail can be
    absorbed by the tail's spare bits and still verify. Altering the signed
    content instead -- anything left of the final "." -- always changes the HMAC
    input, so it is rejected whatever the payload.
    """
    signed_content, separator, signature = cookie_value.rpartition(".")
    assert separator, f"not a signed token: {cookie_value!r}"
    flipped_head = ("A" if signed_content[0] != "A" else "B") + signed_content[1:]
    return flipped_head + separator + signature


_WSGI_SERVER_STOP_TIMEOUT_SECONDS: Final[float] = 5.0


@contextmanager
def serve_wsgi_server_in_thread(server: wsgi.Server, thread_name: str) -> Generator[None, None, None]:
    """Bind a cheroot server and serve it on a daemon thread for the duration of the block.

    The server is prepared (bound and listening) before the block runs, so a
    client can connect at once, and stopped and joined on the way out.
    """
    server.prepare()
    thread = threading.Thread(target=server.serve, name=thread_name, daemon=True)
    thread.start()
    try:
        yield
    finally:
        server.stop()
        thread.join(timeout=_WSGI_SERVER_STOP_TIMEOUT_SECONDS)


@contextmanager
def capture_error_logs() -> Generator[list[str], None, None]:
    """Capture loguru ERROR-level records (a loguru sink; caplog can't hook loguru).

    Every RECOVERY_FAILED transition must reach error reporting (Principle 3:
    the recovery surface is quiet), so the recovery-failure tests assert exactly
    one error record per attempt through this capture.
    """
    records: list[str] = []
    sink_id = loguru_logger.add(lambda msg: records.append(str(msg)), level="ERROR")
    try:
        yield records
    finally:
        loguru_logger.remove(sink_id)


def flushed_trace_events(trace_path: Path) -> list[dict[str, Any]]:
    """Every event the live writer has recorded into ``trace_path`` so far, in order.

    The writer buffers and only terminates the array when it closes, so this
    flushes it and completes the array itself to read mid-test.
    """
    get_profiler().flush()
    text = trace_path.read_text()
    return json.loads(text if text.rstrip().endswith("]") else text + "]")


def trace_spans_named(events: Sequence[Mapping[str, Any]], name: str) -> list[Mapping[str, Any]]:
    """The complete ("X") events of one name, in recording order."""
    return [event for event in events if event["ph"] == "X" and event["name"] == name]


def is_span_within(inner: Mapping[str, Any], outer: Mapping[str, Any]) -> bool:
    """Whether ``inner`` nests under ``outer``: same process and thread, and inside its time range."""
    return (
        inner["pid"] == outer["pid"]
        and inner["tid"] == outer["tid"]
        and outer["ts"] <= inner["ts"]
        and inner["ts"] + inner["dur"] <= outer["ts"] + outer["dur"]
    )


def write_dead_destroy_marker(
    paths: InstallationPaths, agent_id: AgentId, host_id: HostId, exit_code: int | None = None
) -> None:
    """Create a destroying/<agent_id>/ dir whose wrapper pid is already dead.

    Spawns and reaps a trivial child so its pid is reliably not alive, then
    writes a legacy-shaped destroy marker (pid, host_id, log -- no ``provider``
    file, which ``start_destroy`` also writes when discovery knows the owning
    provider), so status reads take the legacy absence-equals-gone path.
    ``exit_code`` is written the way the detached wrapper records it; None
    leaves it absent, as for a marker from before it was recorded.
    """
    dir_path = paths.data_dir / "destroying" / str(agent_id)
    dir_path.mkdir(parents=True)
    proc = subprocess.Popen(["true"])
    proc.wait()
    (dir_path / "pid").write_text(f"{proc.pid}\n")
    (dir_path / "host_id").write_text(f"{host_id}\n")
    (dir_path / "output.log").write_text("done\n")
    if exit_code is not None:
        (dir_path / "exit_code").write_text(f"{exit_code}\n")


def drain_ui_channel_frames(client_queue: "queue.Queue[str | None]") -> list[dict[str, Any]]:
    """Every frame waiting on one ``/ui/ws`` connection's queue, parsed, in order.

    Takes the queue ``UiChannelBroadcaster.register`` hands a connection, which
    is how a test stands in for a window without a socket. ``None`` on it is the
    eviction/shutdown sentinel rather than a frame, so it is skipped.
    """
    frames: list[dict[str, Any]] = []
    is_drained = False
    while not is_drained:
        try:
            raw = client_queue.get_nowait()
        except queue.Empty:
            is_drained = True
            continue
        if raw is None:
            continue
        frames.append(json.loads(raw))
    return frames


def await_ui_channel_frame(client_queue: "queue.Queue[str | None]", frame_type: str) -> dict[str, Any]:
    """Block for the next frame of ``frame_type`` on one ``/ui/ws`` connection's queue, skipping the others.

    The publish strand wakes on an event, so the frame arrives at once; the
    three seconds are there so a wake that never comes fails the test with a
    sentence, well inside the suite's own per-test timeout.
    """
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            raw = client_queue.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            break
        if raw is None:
            continue
        frame = json.loads(raw)
        if frame.get("type") == frame_type:
            return frame
    raise AssertionError(f"no {frame_type} frame was published within the timeout")


def register_ui_window(app: Flask, account_id: str) -> tuple[UiStatePublisher, "queue.Queue[str | None]"]:
    """Stand in for a window on ``account_id``: the app's publisher, and the queue of a connection that reported it."""
    publisher = get_state(app).ui_publisher
    assert publisher is not None
    client_queue = publisher.broadcaster.register()
    publisher.broadcaster.set_client_state(
        client_queue, UiClientStateMessage(client_id="win", route="/", account_id=account_id)
    )
    return publisher, client_queue


@contextmanager
def running_ui_publisher(
    publisher: UiStatePublisher, concurrency_group: ConcurrencyGroup
) -> Generator[None, None, None]:
    """Run the publisher's strand for the block, and stop it on the way out.

    The strand parks on its wake event, so a group left to exit with it running
    would time out waiting for it, and that failure would mask one raised in
    the block.
    """
    publisher.start(concurrency_group)
    try:
        yield
    finally:
        publisher.stop()


def _empty_workspaces_message() -> UiWorkspacesMessage:
    return UiWorkspacesMessage(
        workspaces=(), destroying_agent_ids=(), restorable_workspace_ids=(), remote_workspace_states={}
    )


def build_ui_state_publisher_for_test(
    derive_workspaces: Callable[[], UiWorkspacesMessage] = _empty_workspaces_message,
    derive_health_states: Callable[[], tuple[UiHealthMessage, ...]] = tuple,
    min_seconds_between_passes: float = DEFAULT_MIN_SECONDS_BETWEEN_UI_PASSES,
    resolve_workspace_account_id: Callable[[str], str] = lambda _agent_id: LOCAL_PROFILE_USER_ID,
    derive_is_shared_listing_read: Callable[[str], bool] = lambda _account_id: True,
) -> tuple[UiStatePublisher, "queue.Queue[str | None]"]:
    """A publisher over a fresh broadcaster, plus the queue one registered window reads.

    Every derive answers an empty frame, because the tests that build one of
    these are about what the publisher *does* with the frames rather than what is
    in them. The exceptions are the ones a test can want to say something about:
    the workspace list a caller mutates between passes, the health states a
    snapshot replays, which account a health edge is routed to (the device's
    by default), and whether what is shared with an account has been listed
    (it has, by default).

    Shared rather than rebuilt per file: the derive list is the publisher's
    constructor signature, so every frame added to the wire would otherwise have
    to be added to each copy, and a copy that was missed fails on a required
    field rather than on anything the test is about.
    """
    broadcaster = UiChannelBroadcaster()
    publisher = UiStatePublisher(
        broadcaster=broadcaster,
        derive_workspaces=derive_workspaces,
        derive_accounts=lambda: UiAccountsMessage(account_id=LOCAL_PROFILE_USER_ID, has_accounts=False, accounts=()),
        derive_providers=lambda: UiProvidersMessage(
            accounts=(), device_providers=(), last_event_at=None, last_full_snapshot_at=None
        ),
        derive_requests_and_notifications=lambda: (
            UiRequestsMessage(count=0, request_ids=()),
            UiNotificationsMessage(entries=(), unresolved_count=0),
        ),
        derive_discovery_health=lambda: UiDiscoveryHealthMessage(state=DiscoveryHealth.HEALTHY),
        derive_environment=lambda: UiEnvironmentMessage(state=EnvironmentCondition.NONE),
        derive_device_resources=lambda: UiDeviceResourcesMessage(view=None),
        derive_health_states=derive_health_states,
        derive_workspace_updates=lambda: UiWorkspaceUpdateFactsMessage(facts={}, update_window="2:00 AM-5:00 AM"),
        derive_account_update_settings=lambda _account_id: ((2, 5), False),
        derive_is_shared_listing_read=derive_is_shared_listing_read,
        resolve_workspace_account_id=resolve_workspace_account_id,
        min_seconds_between_passes=min_seconds_between_passes,
    )
    client_queue = broadcaster.register()
    # The window shows the device account, as a fresh install's first window does,
    # so the account-scoped frames reach it.
    broadcaster.set_client_state(
        client_queue, UiClientStateMessage(client_id="test-window", route="/", account_id=LOCAL_PROFILE_USER_ID)
    )
    return publisher, client_queue


# The signed-in account the desktop backup tests share, with its backup-store coordinates.
FAKE_BACKUP_USER_ID: Final[str] = "01234567-89ab-cdef-0123-456789abcdef"
FAKE_BACKUP_USER_SEGMENT: Final[str] = "0123456789abcdef0123456789abcdef"
FAKE_BACKUP_STORE_URL: Final[str] = "https://backups.example.com"


def store_repository_url(workspace_id: str, *, user_segment: str = FAKE_BACKUP_USER_SEGMENT) -> str:
    """The restic ``rest:`` URL the fake CLI mints for a workspace's backup-store repository."""
    return f"rest:{FAKE_BACKUP_STORE_URL}/{user_segment}/{workspace_id}/"


def store_restic_env(
    workspace_id: str, *, user_segment: str = FAKE_BACKUP_USER_SEGMENT, is_with_rest_credentials: bool = False
) -> str:
    """A canonical restic.env naming a workspace's backup-store repository (optionally with its REST credentials)."""
    lines = [
        f"RESTIC_REPOSITORY={store_repository_url(workspace_id, user_segment=user_segment)}",
        "RESTIC_PASSWORD=pw",
    ]
    if is_with_rest_credentials:
        lines.extend([f"RESTIC_REST_USERNAME={workspace_id}", "RESTIC_REST_PASSWORD=tok"])
    return "\n".join(lines) + "\n"


def legacy_restic_env(bucket_name: str) -> str:
    """A canonical restic.env naming a legacy per-workspace R2 bucket over S3, with its key."""
    return (
        f"RESTIC_REPOSITORY=s3:https://acct.r2.cloudflarestorage.com/{bucket_name}\n"
        "RESTIC_PASSWORD=pw\nAWS_ACCESS_KEY_ID=k\nAWS_SECRET_ACCESS_KEY=s\n"
    )


_DEFAULT_WORKSPACE_AGENT_NAME: Final[AgentName] = AgentName("my-claude-agent")
# The provider every agent from :func:`build_resolver_with_system_services` sits
# on. Named so a test that has to seed a snapshot for that provider cannot drift
# from the builder it is describing.
SYSTEM_SERVICES_PROVIDER_NAME: Final[ProviderInstanceName] = ProviderInstanceName("docker")


def build_resolver_with_system_services(
    workspace_agent: AgentId,
    services_agent: AgentId,
    *,
    host_id: HostId | None = None,
    host_state: HostState | None = None,
    workspace_agent_name: AgentName = _DEFAULT_WORKSPACE_AGENT_NAME,
    workspace_certified_data: Mapping[str, Any] | None = None,
    provider_name: ProviderInstanceName = SYSTEM_SERVICES_PROVIDER_NAME,
    provider_backend: str | None = None,
) -> MngrCliBackendResolver:
    """Build a resolver where the machine agent and system-services agent share a host.

    The shape every host lifecycle helper resolves against: it is the
    system-services agent beside the workspace that stop / start / restart
    actually target.

    ``host_state`` records an observed lifecycle state for that shared host in
    the snapshot; None leaves the host state undiscovered.
    ``workspace_certified_data`` carries the workspace's ``data.json`` fields --
    the ``workspace`` / ``is_primary`` labels a caller needs when it reads
    liveness rather than just resolving agents.

    ``provider_backend`` seeds a clean poll of ``provider_name`` naming that
    backend, which is what makes the machine's *locality* answerable here: this
    builder seeds no SSH coordinate, so the backend name is all its machines
    have to be judged by. Without one the resolver has agents on a provider it
    has never been told about, and ``is_network_dependent_provider`` answers from
    its "cannot identify it" fallback rather than from the backend. None (the
    default) leaves it that way, which is the right shape for a test that is not
    about locality at all.
    """
    resolved_host_id = host_id if host_id is not None else HostId.generate()
    resolver = MngrCliBackendResolver()
    resolver.update_agents(
        ParsedAgentsResult(
            agent_ids=(workspace_agent, services_agent),
            discovered_agents=(
                DiscoveredAgent(
                    host_id=resolved_host_id,
                    agent_id=workspace_agent,
                    agent_name=workspace_agent_name,
                    provider_name=provider_name,
                    certified_data=workspace_certified_data if workspace_certified_data is not None else {},
                ),
                DiscoveredAgent(
                    host_id=resolved_host_id,
                    agent_id=services_agent,
                    agent_name=AgentName("system-services"),
                    provider_name=provider_name,
                ),
            ),
            host_state_by_host_id=({str(resolved_host_id): host_state} if host_state is not None else {}),
        )
    )
    if provider_backend is not None:
        seed_provider_backend(resolver, provider_name=str(provider_name), backend=provider_backend)
    return resolver


class SeededAgent(FrozenModel):
    """One machine for :func:`build_resolver_with_provider_backends` to report.

    Named fields rather than a positional tuple because two of them are provider
    strings that mean opposite things -- the provider *instance* a machine sits
    on, and the *backend* that instance runs -- and neither of them is what
    decides whether the machine is on this device. ``ssh_info`` is: a machine
    with a loopback coordinate is dialled here and one with any other coordinate
    is not, whatever backend it names. The backend answers only for a machine
    seeded without a coordinate. A machine with neither -- no coordinate and no
    backend, because no poll has ever described its provider -- is the third
    case, and the one every caller has to answer conservatively.
    """

    agent_id: AgentId = Field(description="The workspace agent discovery reports")
    provider_name: str = Field(description="Provider instance the agent's host runs on")
    backend: str | None = Field(
        default=None,
        description=(
            "Backend that provider instance runs (local / docker / imbue_cloud / ...), or None to leave "
            "the provider undescribed, as one no discovery poll has reported is"
        ),
    )
    ssh_info: RemoteSSHInfo | None = Field(default=None, description="SSH coordinate, or None for a host without one")
    host_state: HostState | None = Field(
        default=None, description="Host state, or None for a host discovery has not reported one for"
    )
    host_id: HostId | None = Field(
        default=None,
        description=(
            "Host to place this agent on. None gives it one of its own; share one to build the "
            "shape a real machine has, where the workspace agent and its system-services agent "
            "sit on the same host and so report the same SSH coordinate."
        ),
    )


def build_resolver_with_provider_backends(agents: tuple[SeededAgent, ...]) -> MngrCliBackendResolver:
    """A resolver reporting each :class:`SeededAgent` it is given, on its own host unless it names one."""
    hosted_agents = tuple(
        (agent.host_id if agent.host_id is not None else HostId.generate(), agent) for agent in agents
    )
    resolver = MngrCliBackendResolver()
    resolver.update_agents(
        ParsedAgentsResult(
            agent_ids=tuple(agent.agent_id for agent in agents),
            discovered_agents=tuple(
                DiscoveredAgent(
                    host_id=host_id,
                    agent_id=agent.agent_id,
                    agent_name=AgentName("machine"),
                    provider_name=ProviderInstanceName(agent.provider_name),
                )
                for host_id, agent in hosted_agents
            ),
            ssh_info_by_agent_id={
                str(agent.agent_id): agent.ssh_info for agent in agents if agent.ssh_info is not None
            },
            host_state_by_host_id={
                str(host_id): agent.host_state for host_id, agent in hosted_agents if agent.host_state is not None
            },
        )
    )
    for agent in agents:
        if agent.backend is not None:
            seed_provider_backend(resolver, provider_name=agent.provider_name, backend=agent.backend)
    return resolver


def seed_provider_backend(resolver: MngrCliBackendResolver, provider_name: str, backend: str) -> None:
    """Report a clean poll of ``provider_name``, naming the backend it runs.

    The backend is where ``is_network_dependent_provider`` starts -- a remote one
    settles it outright, an on-device one sends it on to its machines'
    coordinates -- and a resolver that has never been told about a provider
    answers "cannot identify it", which is a different code path from either. A
    test about any of them has to say which.
    """
    resolver.update_providers(
        ProviderInstanceName(provider_name),
        provider=DiscoveredProvider(
            provider_name=ProviderInstanceName(provider_name),
            config=PersistedProviderInstanceConfig(backend=ProviderBackendName(backend)),
        ),
        error=None,
        last_snapshot_at=datetime.now(timezone.utc),
    )


def build_resolver_with_provider_backend(
    agent_id: AgentId, provider_name: str, backend: str
) -> MngrCliBackendResolver:
    """A resolver reporting ``agent_id`` on a provider running ``backend``."""
    return build_resolver_with_provider_backends(
        (SeededAgent(agent_id=agent_id, provider_name=provider_name, backend=backend),)
    )


def build_resolver_restarted_after_discovering(
    last_good_agents_path: Path, agent_id: AgentId, provider_name: str
) -> MngrCliBackendResolver:
    """The resolver of a run of the app that has discovered nothing yet, after a run that found ``agent_id``.

    The earlier run found it as the system-services agent of a host of its own
    on ``provider_name``, which is a complete enumeration of that host, so the
    topology file at ``last_good_agents_path`` places it there.
    """
    MngrCliBackendResolver(last_good_agents_path=last_good_agents_path).update_agents(
        ParsedAgentsResult(
            agent_ids=(agent_id,),
            discovered_agents=(
                DiscoveredAgent(
                    host_id=HostId.generate(),
                    agent_id=agent_id,
                    agent_name=AgentName(SYSTEM_SERVICES_AGENT_NAME),
                    provider_name=ProviderInstanceName(provider_name),
                ),
            ),
        )
    )
    return MngrCliBackendResolver(last_good_agents_path=last_good_agents_path)


def record_provider_discovery_error(
    resolver: MngrCliBackendResolver,
    provider_name: str,
    message: str,
    last_snapshot_at: datetime | None = None,
    error_type_name: str = "ProviderUnavailableError",
    remediation: str | None = None,
) -> None:
    """Surface a discovery error for ``provider_name``, as an errored poll would.

    The snapshot time defaults to now, so the reading is fresh enough for the
    freshness-gated recovery verdicts. Pass ``last_snapshot_at`` to place the
    errored poll at a particular moment relative to an outage onset -- it must be
    set here rather than afterwards, because a later clean snapshot is what
    *clears* the error.
    """
    resolver.update_providers(
        ProviderInstanceName(provider_name),
        provider=None,
        error=DiscoveryError(
            type_name=error_type_name,
            message=message,
            provider_name=ProviderInstanceName(provider_name),
            remediation=remediation,
        ),
        last_snapshot_at=last_snapshot_at if last_snapshot_at is not None else datetime.now(timezone.utc),
    )


# Stub mngr binaries, for the host lifecycle helpers that shell out
def write_stub_mngr(tmp_path: Path, name: str, body: str) -> str:
    """Write an executable stub standing in for ``mngr`` with ``body`` as its script."""
    script = tmp_path / name
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return str(script)


def install_stub_on_path(bin_dir: Path, monkeypatch: pytest.MonkeyPatch, name: str, body: str) -> str:
    """Install an executable stub ``name`` in ``bin_dir``, first on ``PATH``, and return its path.

    For the desktop-client paths that resolve a binary the way production does
    -- via ``PATH`` -- so a test can shape what the real subprocess invocation
    sees without threading a binary path through the code under test. A second
    stub in the same ``bin_dir`` reuses the PATH entry the first one put there.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = write_stub_mngr(bin_dir, name, body)
    if os.environ["PATH"].split(os.pathsep)[0] != str(bin_dir):
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return script


def install_stub_mngr_on_path(bin_dir: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> str:
    """Install an executable ``mngr`` stub in ``bin_dir``, first on ``PATH``, and return its path."""
    return install_stub_on_path(bin_dir, monkeypatch, MNGR_BINARY, body)


class FakeLeasingWorkspace(FrozenModel):
    """A directory standing in for a workspace's checkout, which a stub ``mngr exec`` runs lease commands in."""

    root: Path = Field(description="The checkout: the directory every exec'd command runs in")

    def exec_log(self) -> list[str]:
        """Every exec the workspace was sent, in order: ``lease <arguments>`` for one that ran the lease
        program (a held command shown as ``-- <command>``, a bare renewal as ``-- true``), ``absent`` for a
        lease command sent to a checkout with no lease program, ``exec`` for any other."""
        log_path = self.root / FAKE_EXEC_LOG_NAME
        return log_path.read_text().splitlines() if log_path.exists() else []

    def lease_holder(self) -> str | None:
        """Who holds a backup lease now, in any workspace reached; None when nobody does."""
        lease_paths = sorted(self.root.glob("fake-backup-lease*.json"))
        return json.loads(lease_paths[0].read_text())["holder"] if lease_paths else None

    def hold_lease_as(self, holder: str, *, taken_seconds_ago: float = 0.0) -> None:
        """Have ``holder`` hold the lease, as the workspace's own setup or another program would.

        A lease a program held until now is gone, as one that ran out before ``holder`` took it.
        """
        for lease_path in self.root.glob("fake-backup-lease*.json"):
            lease_path.unlink()
        now = datetime.now(timezone.utc).timestamp()
        (self.root / FAKE_LEASE_FILE_NAME).write_text(
            json.dumps({"holder": holder, "taken_at": now - taken_seconds_ago, "expires_at": now + 600.0})
        )

    def answer_held_commands(self, *answers: str) -> None:
        """Queue one line of output for each command next run under the lease, printed in the command's place."""
        (self.root / FAKE_HELD_ANSWERS_NAME).write_text("\n".join(answers))

    def run_for_real(self, command_str: str) -> None:
        """Have ``command_str`` run in the checkout when it is sent as it is, under no lease."""
        (self.root / FAKE_REAL_COMMAND_NAME).write_text(command_str)

    def remove_lease_program(self) -> None:
        """Take the lease program out of the checkout, as a restore of an older template's snapshot does."""
        (self.root / "system" / "scripts" / "backup_lease.py").unlink()

    def break_lease_program(self, complaint: str) -> None:
        """Leave a lease program that cannot run: it writes ``complaint`` to stderr and exits 1."""
        (self.root / "system" / "scripts" / "backup_lease.py").write_text(
            f"import sys\nsys.stderr.write({complaint!r})\nraise SystemExit(1)\n"
        )


def install_fake_leasing_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_lease_program_present: bool = True,
    is_take_answer_lost: bool = False,
) -> FakeLeasingWorkspace:
    """Put a stub ``mngr`` on ``PATH`` whose ``exec`` reaches a fake workspace with a backup lease of its own.

    A command that names the lease program is run for real in the workspace's checkout, against a stand-in
    for the template's program. Any other command is logged and answered with nothing, as a command that
    succeeded quietly, unless ``run_for_real`` named it. ``is_lease_program_present=False`` is a workspace on a template from before the lease.
    ``is_take_answer_lost=True`` runs a take of the lease and prints none of its output, as an exec whose
    connection dropped before the answer came back.
    """
    root = tmp_path / "leasing-workspace"
    scripts_dir = root / "system" / "scripts"
    scripts_dir.mkdir(parents=True)
    if is_lease_program_present:
        (scripts_dir / "backup_lease.py").write_text(FAKE_BACKUP_LEASE_PROGRAM_SOURCE)
    quoted_root = shlex.quote(str(root))
    install_stub_mngr_on_path(
        tmp_path / "leasing-bin",
        monkeypatch,
        f'[ "$1" = exec ] || exit 0\ncd {quoted_root} || exit 1\nexport {FAKE_LEASE_ADDRESS_ENV}="$2"\n'
        'case "$3" in\n'
        + ('*"backup_lease.py take "*) sh -c "$3" > /dev/null ;;\n' if is_take_answer_lost else "")
        + "*system/scripts/backup_lease.py*)\n"
        + f"[ -f system/scripts/backup_lease.py ] || echo absent >> {FAKE_EXEC_LOG_NAME}\n"
        + 'exec sh -c "$3" ;;\n'
        f"*) echo exec >> {FAKE_EXEC_LOG_NAME}\n"
        f'if [ -f {FAKE_REAL_COMMAND_NAME} ] && [ "$3" = "$(cat {FAKE_REAL_COMMAND_NAME})" ]; then exec sh -c "$3"; fi ;;\n'
        "esac",
    )
    return FakeLeasingWorkspace(root=root)


def vault_kv_stub_body(keys: Sequence[str], value: str) -> str:
    """Shell lines for a ``vault`` stub whose one KV directory lists ``keys``, each a leaf holding ``value``.

    Answers ``vault kv list`` and ``vault kv get`` in the split-layout shapes ``vault_reader``
    parses, so a test can put a shared credential in front of the Vault fallback.
    """
    listing = json.dumps(list(keys))
    leaf = json.dumps({"data": {"data": {"value": value}}})
    return f"case \"$2\" in list) echo '{listing}';; get) echo '{leaf}';; esac"


# Iterations of the blocking stub's 0.05s poll before it gives up on its release
# file. Bounded because a pytest run killed mid-test orphans this detached shell
# with nothing left to write the file it waits for. Well clear of
# SUPPRESSION_WAIT_SECONDS, so only an abandoned run reaches the ceiling.
_BLOCKING_STUB_MAX_POLLS: Final[int] = 1200


def blocking_release_wait_body(release_path: Path) -> str:
    """Shell lines that poll for ``release_path``, exiting 1 at the bounded ceiling.

    The one release-wait fragment every blocking stub shares: the bound is what
    keeps a pytest run killed mid-test from leaving the orphaned, detached stub
    shell polling forever (see ``_BLOCKING_STUB_MAX_POLLS``).
    """
    return (
        "polls=0\n"
        f'while [ ! -f "{release_path}" ]; do\n'
        "  polls=$((polls + 1))\n"
        f"  [ $polls -ge {_BLOCKING_STUB_MAX_POLLS} ] && exit 1\n"
        "  sleep 0.05\n"
        "done"
    )


def write_blocking_stub_mngr(tmp_path: Path, name: str, release_path: Path) -> str:
    """A stub ``mngr`` that does not return until ``release_path`` appears.

    Stands in for a real stop, which runs for tens of seconds to minutes while
    the machine's system interface is already gone -- the window in which the
    intentional-stop mark has to hold.
    """
    return write_stub_mngr(tmp_path, name, blocking_release_wait_body(release_path) + "\nexit 0")


# Ceiling on "the blocking command has reached the point where it marks the
# tracker": the wait ends the instant the mark lands, so this only bounds a
# failing run. Kept inside the suite's own ``--timeout=10`` per-test budget, so
# a regression fails on the assertion that says what went wrong rather than on
# pytest's opaque timeout.
SUPPRESSION_WAIT_SECONDS: Final[float] = 5.0


class RecordingNotificationDispatcher(NotificationDispatcher):
    """Dispatcher double that records dispatch calls instead of writing the Electron event."""

    _dispatched: list[NotificationRequest] = PrivateAttr(default_factory=list)
    _read_chat_agent_ids: list[str] = PrivateAttr(default_factory=list)

    def dispatch(self, request: NotificationRequest) -> None:
        self._dispatched.append(request)

    def dispatch_read(self, chat_agent_id: str) -> None:
        self._read_chat_agent_ids.append(chat_agent_id)

    @property
    def dispatched(self) -> list[NotificationRequest]:
        return self._dispatched

    @property
    def read_chat_agent_ids(self) -> list[str]:
        return self._read_chat_agent_ids


def make_notification_feed_for_test(
    dispatcher: NotificationDispatcher | None,
    is_main_window_focused: bool,
) -> NotificationFeed:
    """A feed with notifications on in the "both" style, dispatching through ``dispatcher``."""
    preferences = NotificationDispatchPreferences(is_enabled=True, style=NotificationStyle.BOTH)
    return NotificationFeed(
        notification_dispatcher=dispatcher,
        get_dispatch_preferences=lambda _account_id, _workspace_agent_id: preferences,
        is_main_window_focused=lambda: is_main_window_focused,
        is_screen_locked=lambda: False,
    )


class ChatInWorkspaceResolver(StaticBackendResolver):
    """Resolver shaped like production: a workspace's primary agent and a chat agent sharing its name.

    The chat names itself "Migration chat"; both agents report the workspace
    name "alpha", and only the primary agent carries the workspace's accent.
    """

    workspace_agent_id: AgentId = Field(description="The primary agent whose tile is on screen.")
    chat_agent_id: AgentId = Field(description="A chat agent living in that workspace.")

    def list_known_agent_ids(self) -> tuple[AgentId, ...]:
        return (self.workspace_agent_id, self.chat_agent_id)

    def list_known_workspace_ids(self) -> tuple[AgentId, ...]:
        return (self.workspace_agent_id,)

    def get_workspace_name(self, agent_id: AgentId) -> str | None:
        return "alpha" if agent_id in self.list_known_agent_ids() else None

    def get_workspace_color(self, agent_id: AgentId) -> str | None:
        return "#123456" if agent_id == self.workspace_agent_id else None

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        if agent_id == self.chat_agent_id:
            return AgentDisplayInfo(agent_name="Migration chat", host_id="host-" + "0" * 32)
        if agent_id == self.workspace_agent_id:
            return AgentDisplayInfo(agent_name="alpha", host_id="host-" + "0" * 32)
        return None


class WorkspaceOnOwnHost(FrozenModel):
    """A workspace as :class:`DistinctWorkspacesResolver` places it."""

    host_id: HostId = Field(default_factory=HostId.generate, description="The host its agents run on")
    agent_ids: tuple[AgentId, ...] = Field(description="Its agents, the primary agent first")
    name: str = Field(description="Its name, which no other workspace of the resolver shares")
    accent: str = Field(description="The ``#rrggbb`` accent of its tile")


class DistinctWorkspacesResolver(StaticBackendResolver):
    """Places each workspace on a host of its own, under a name and an accent of its own.

    A request drawn with the name or the accent of the wrong workspace is
    then told apart from one drawn with the right one, which workspaces that
    share a name do not show.
    """

    workspaces: tuple[WorkspaceOnOwnHost, ...] = Field(description="The workspaces discovery knows")

    def list_known_agent_ids(self) -> tuple[AgentId, ...]:
        return tuple(agent_id for workspace in self.workspaces for agent_id in workspace.agent_ids)

    def list_known_workspace_ids(self) -> tuple[AgentId, ...]:
        return tuple(workspace.agent_ids[0] for workspace in self.workspaces)

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        workspace = self._workspace_of(agent_id)
        return (
            None if workspace is None else AgentDisplayInfo(agent_name=str(agent_id), host_id=str(workspace.host_id))
        )

    def get_workspace_name(self, agent_id: AgentId) -> str | None:
        workspace = self._workspace_of(agent_id)
        return None if workspace is None else workspace.name

    def get_workspace_color(self, agent_id: AgentId) -> str | None:
        workspace = self._workspace_of(agent_id)
        return None if workspace is None else workspace.accent

    def _workspace_of(self, agent_id: AgentId) -> WorkspaceOnOwnHost | None:
        return next((workspace for workspace in self.workspaces if agent_id in workspace.agent_ids), None)


class SuppressionAnnouncingTracker(SystemInterfaceHealthTracker):
    """A tracker that signals when an intentional-stop mark is set.

    Lets a test observe the mark *while* the command that set it is still
    running, rather than polling for a state it might miss: the window under
    test opens the moment the stop marks and closes when its ``mngr`` returns.
    """

    _suppression_event: threading.Event = PrivateAttr(default_factory=threading.Event)

    def suppress_unattended_recovery(self, agent_id: AgentId, *, is_stop_in_flight: bool = False) -> None:
        super().suppress_unattended_recovery(agent_id, is_stop_in_flight=is_stop_in_flight)
        self._suppression_event.set()

    def wait_for_suppression(self, timeout_seconds: float) -> bool:
        """Block until the mark is set, reporting whether it arrived in time."""
        return self._suppression_event.wait(timeout=timeout_seconds)


def restic_backup_a_file(
    repository: str,
    password: str,
    source: Path,
    *,
    # Back up `.` from inside ``source`` (as host_backup does), so the snapshot
    # holds the tree at its root rather than under ``source``'s absolute path.
    is_tree_at_snapshot_root: bool = False,
) -> None:
    """Create one snapshot in ``repository`` from ``source`` using plain restic."""
    env = dict(os.environ)
    env.update({"RESTIC_REPOSITORY": repository, "RESTIC_PASSWORD": password})
    result = subprocess.run(
        [_get_restic_binary(), "backup", "." if is_tree_at_snapshot_root else str(source)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        cwd=source if is_tree_at_snapshot_root else None,
        timeout=120.0,
    )
    assert result.returncode == 0, result.stderr


class _ScriptedWorkspaceProbeHandler(BaseHTTPRequestHandler):
    """Stands in for the ``mngr forward`` plugin: 503 for the first N probes, then 200.

    Models a container that is still booting: the plugin itself answers, but the
    inner system interface is not listening yet, which is the 503 the real
    plugin's auto-refresh page returns.
    """

    not_ready_count: int = 0
    request_count: int = 0
    lock: threading.Lock = threading.Lock()
    # Fired on the first probe. Lets a test act at the exact moment a readiness
    # wait is known to have started, instead of racing it with a sleep.
    on_first_request: Callable[[], None] | None = None

    def do_GET(self) -> None:
        with type(self).lock:
            type(self).request_count += 1
            attempt = type(self).request_count
        on_first_request = type(self).on_first_request
        if attempt == 1 and on_first_request is not None:
            on_first_request()
        is_booting = attempt <= type(self).not_ready_count
        self.send_response(503 if is_booting else 200)
        self.end_headers()
        self.wfile.write(b"booting" if is_booting else b"ok")

    def log_message(self, format: str, *args: object) -> None:
        del format, args


def write_forward_ca_for_test(ca_cert_path: Path) -> LocalCertificateAuthority:
    """Mint a fresh in-memory CA and write its certificate to ``ca_cert_path``, as the proxy does before it listens.

    The probe clients pin the certificate at that path, so a stand-in for the
    proxy serves a leaf signed by the CA this returns, and a test of a probe
    that never reaches a server still needs the file to build its client.
    """
    ca = make_in_memory_test_ca()
    ca_cert_path.parent.mkdir(parents=True, exist_ok=True)
    ca_cert_path.write_bytes(ca.cert_pem)
    return ca


@contextmanager
def scripted_workspace_probe_server(
    not_ready_count: int, ca_cert_path: Path, on_first_request: Callable[[], None] | None = None
) -> Generator[int, None, None]:
    """Serve a plugin stand-in on loopback, yielding its port.

    Answers 503 for the first ``not_ready_count`` probes and 200 thereafter, so a
    readiness wait sees a workspace that becomes reachable partway through
    (``10**6`` stands in for "never ready"). Shared by every test that drives a
    readiness poll -- the create attempt's wait and the recovery worker's -- so
    both exercise the same stand-in.

    Speaks TLS with the proxy's own CA-backed cert helpers: Imbue Studio always runs
    ``mngr forward`` with HTTP/2, so a readiness probe dials https and would fail
    the handshake against a plain-HTTP socket. The CA's certificate is written to
    ``ca_cert_path``, where the probe under test pins it.
    """
    handler_cls = type(
        "_ScopedWorkspaceProbeHandler",
        (_ScriptedWorkspaceProbeHandler,),
        {
            "not_ready_count": not_ready_count,
            "request_count": 0,
            "lock": threading.Lock(),
            # Wrapped in staticmethod so the class attribute stays a plain
            # callable rather than binding as a method on each handler instance.
            "on_first_request": staticmethod(on_first_request) if on_first_request is not None else None,
        },
    )
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    ca = write_forward_ca_for_test(ca_cert_path)
    chain_pem, key_pem = generate_server_credentials(ca)
    server.socket = build_server_ssl_context(chain_pem, key_pem, ca).wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


class RecordedCallbackRequest(FrozenModel):
    """One request the chat-app callback stand-in received."""

    path: str = Field(description="The request path")
    host: str = Field(description="The Host header")
    cookie: str = Field(description="The Cookie header")
    body: str = Field(description="The request body")


class _ScriptedChatCallbackHandler(BaseHTTPRequestHandler):
    """Stands in for a workspace chat app's sign-in callback route, behind the forward plugin."""

    answer_status: int = 200
    answer_body: bytes = b""
    recorded: list[RecordedCallbackRequest] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        type(self).recorded.append(
            RecordedCallbackRequest(
                path=self.path,
                host=self.headers.get("Host", ""),
                cookie=self.headers.get("Cookie", ""),
                body=self.rfile.read(length).decode("utf-8"),
            )
        )
        self.send_response(type(self).answer_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(type(self).answer_body)))
        self.end_headers()
        self.wfile.write(type(self).answer_body)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@contextmanager
def scripted_chat_callback_server(
    answer_status: int, answer_body: bytes, ca_cert_path: Path
) -> Generator[tuple[int, list[RecordedCallbackRequest]], None, None]:
    """Serve a TLS stand-in for the forward plugin fronting a chat app's callback route.

    Every POST is recorded and answered with ``answer_status`` and ``answer_body``. Yields the
    port and the live list of recorded requests. The CA's certificate is written to
    ``ca_cert_path``, where the forwarder under test pins it.
    """
    recorded: list[RecordedCallbackRequest] = []
    handler_cls = type(
        "_ScopedChatCallbackHandler",
        (_ScriptedChatCallbackHandler,),
        {"answer_status": answer_status, "answer_body": answer_body, "recorded": recorded},
    )
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    ca = write_forward_ca_for_test(ca_cert_path)
    chain_pem, key_pem = generate_server_credentials(ca)
    server.socket = build_server_ssl_context(chain_pem, key_pem, ca).wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1], recorded
    finally:
        server.shutdown()
        server.server_close()


# One machine's kernel as ``uname -r`` names it, below the floor and (after its restart) at it.
VULNERABLE_KERNEL_NAME: Final[str] = "6.12.96+deb13-cloud-arm64"
FIXED_KERNEL_NAME: Final[str] = "6.12.113+deb13-cloud-arm64"
KERNEL_METAPACKAGE_NAME: Final[str] = "linux-image-cloud-arm64"
# The same machine as the sweep reads it.
VULNERABLE_KERNEL_PROBE: Final[KernelProbe] = KernelProbe(
    running_kernel=VULNERABLE_KERNEL_NAME,
    boot_id="boot-1",
    metapackage=KERNEL_METAPACKAGE_NAME,
    installed_package_version="",
)
FIXED_KERNEL_PROBE: Final[KernelProbe] = KernelProbe(
    running_kernel=FIXED_KERNEL_NAME,
    boot_id="boot-2",
    metapackage=KERNEL_METAPACKAGE_NAME,
    installed_package_version="6.12.113-1",
)


def machine_script_output(
    running: str, *, boot_id: str = "boot-1", installed: str = "", status: str | None = None, detail: str = ""
) -> str:
    """What one run of the kernel machine script prints: its probe line, and its verdict line when it reached one."""
    lines = [
        f"MINDS_KERNEL probe=1 running={running} boot_id={boot_id} metapackage={KERNEL_METAPACKAGE_NAME} "
        f"installed={installed}"
    ]
    if status is not None:
        encoded = base64.b64encode(detail.encode("utf-8")).decode("ascii")
        lines.append(f"MINDS_KERNEL status={status} detail_b64={encoded}")
    return "\n".join(lines) + "\n"


def services_agent_listing_line(agent_id: AgentId | str) -> str:
    """The workspace's own services agent as the run probe's listing names it: always running, never a chat.

    In a real workspace its id is the workspace's own agent id.
    """
    return f"system-services\tRUNNING\t{agent_id}\t\n"


def exec_json_envelope(
    remote_stdout: str, *, success: bool = True, stderr: str = "", results_key: str = "results"
) -> str:
    """The ``mngr exec --format json`` envelope wrapping one remote result.

    ``results_key`` is ``"results"`` for in-container execs and
    ``"outer_results"`` for ``--outer`` ones, mirroring mngr's own output.
    """
    return json.dumps({results_key: [{"stdout": remote_stdout, "stderr": stderr, "success": success}]})


# How long a held exec waits to be let go before it runs anyway, so a test that never lets it go fails on its
# assertions instead of hanging.
_HELD_EXEC_MAX_WAIT_SECONDS: Final[float] = 5.0

# What ``mngr exec --no-start`` says of a workspace whose host is stopped.
STOPPED_WORKSPACE_EXEC_ERROR: Final[str] = "Host 'host-1' is offline and automatic starting is disabled."


def _set_event() -> threading.Event:
    event = threading.Event()
    event.set()
    return event


def _path_with_flock(stand_in_directory: Path) -> str:
    """``PATH``, with a ``flock`` that runs its command unlocked ahead of it where the computer has none."""
    path = os.environ.get("PATH", "")
    if shutil.which("flock") is not None:
        return path
    stand_in = stand_in_directory / "flock"
    if not stand_in.exists():
        stand_in_directory.mkdir(parents=True, exist_ok=True)
        stand_in.write_text('#!/bin/sh\nshift\nexec "$@"\n')
        stand_in.chmod(0o755)
    return f"{stand_in_directory}{os.pathsep}{path}"


class WorkspaceDirectoryMngrCaller(RecordingMngrCaller):
    """A workspace played by a local directory: each ``mngr exec``'s command runs under bash with the directory as
    the workspace's root, and every call is recorded.

    The real shell is exercised (mktemp, the atomic mv, base64 in transit, the probe's markers), and the output
    keeps the CLI's contract: ``--format json`` wraps the command's output in the result envelope, and the human
    format appends mngr's own ``Command succeeded`` line. On a computer with no ``flock`` (macOS), a stand-in
    runs the locked command without taking the lock. While held, a call is recorded and then waits to be let go,
    so a test can keep one read in flight while another arrives.
    """

    work_dir: Path = Field(frozen=True, description="Directory standing in for the workspace root")
    is_stopped: bool = Field(
        default=False, description="Whether the workspace is stopped: an exec with --no-start then fails"
    )
    _is_let_go: threading.Event = PrivateAttr(default_factory=_set_event)

    def hold(self) -> None:
        """Make every call from now on wait, once recorded, until :meth:`let_go`."""
        self._is_let_go.clear()

    def let_go(self) -> None:
        self._is_let_go.set()

    @property
    def exec_commands(self) -> list[str]:
        """The shell command of every ``mngr exec`` recorded, in order."""
        return [call[2] for call in self.calls if call and call[0] == "exec"]

    def call(
        self,
        argv: Sequence[str],
        timeout: float | None = None,
        env_overrides: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> MngrCallResult:
        super().call(argv, timeout=timeout, env_overrides=env_overrides, cwd=cwd)
        self._is_let_go.wait(timeout=_HELD_EXEC_MAX_WAIT_SECONDS)
        is_json_format = "--format" in argv and "json" in argv
        if self.is_stopped:
            if "--no-start" in argv:
                return MngrCallResult(
                    returncode=1,
                    stdout=json.dumps({"results": [], "failed_agents": [{"error": STOPPED_WORKSPACE_EXEC_ERROR}]})
                    if is_json_format
                    else "",
                    stderr="" if is_json_format else STOPPED_WORKSPACE_EXEC_ERROR,
                    is_mngr_output=True,
                )
            self.is_stopped = False
        completed = subprocess.run(
            ["bash", "-c", argv[2]],
            cwd=self.work_dir,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "PATH": _path_with_flock(self.work_dir.parent / "flock-stand-in")},
        )
        if is_json_format:
            envelope = exec_json_envelope(completed.stdout, success=completed.returncode == 0, stderr=completed.stderr)
            return MngrCallResult(returncode=completed.returncode, stdout=envelope, stderr="", is_mngr_output=True)
        trailer = f"Command succeeded on agent {argv[1]}\n" if completed.returncode == 0 else ""
        return MngrCallResult(
            returncode=completed.returncode,
            stdout=completed.stdout + trailer,
            stderr=completed.stderr,
            is_mngr_output=True,
        )


def make_share_workspace(
    root: Path, *, is_gateway_present: bool, grants_toml_text: str | None, share_env_text: str | None
) -> WorkspaceDirectoryMngrCaller:
    """A workspace played by ``root``, holding the given share files, on a template with the share gateway or one
    from before it."""
    root.mkdir(parents=True)
    if is_gateway_present:
        (root / "system" / "services" / "share_gateway").mkdir(parents=True)
    secrets_directory = root / "data" / ".secrets"
    secrets_directory.mkdir(parents=True)
    if grants_toml_text is not None:
        (secrets_directory / "share_grants.toml").write_text(grants_toml_text)
    if share_env_text is not None:
        (secrets_directory / "share.env").write_text(share_env_text)
    return WorkspaceDirectoryMngrCaller(work_dir=root)


def is_share_grants_written_by(command: str) -> bool:
    """Whether a recorded ``mngr exec`` command writes the share grants document."""
    return 'mv "$tmp_grants" data/.secrets/share_grants.toml' in command


def is_share_env_written_by(command: str) -> bool:
    """Whether a recorded ``mngr exec`` command writes share.env, which brings the workspace's share up."""
    return 'mv "$tmp_env" data/.secrets/share.env' in command


def share_files_removed_by(command: str) -> tuple[str, ...]:
    """The share files a recorded ``mngr exec`` command removes."""
    removed = re.search(r"rm -f ((?:data/[^ ;]+ ?)+)", command)
    return tuple(removed.group(1).split()) if removed is not None else ()


def make_update_state_store(
    tmp_path: Path, *, facts_cache: WorkspaceFactsCache | None = None
) -> WorkspaceUpdateStateStore:
    """An update state store over the facts cache under ``tmp_path``.

    A second call on the same ``tmp_path`` reads what the first one wrote, as a relaunched app would.
    """
    return WorkspaceUpdateStateStore(
        facts_cache=facts_cache
        if facts_cache is not None
        else WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache"),
    )


def landed_verdict(
    verdict: UpdateVerdict,
    *,
    chat_agent_name: str = "",
    detail: str = "",
    resulting_ref: str = "",
    in_place_compatible_ref: str = "",
) -> UpdateRunStatus:
    """A run record as the skill leaves it once ``verdict`` has landed, timed now."""
    return UpdateRunStatus(
        chat_agent_name=chat_agent_name,
        verdict=verdict,
        detail=detail,
        resulting_ref=resulting_ref,
        in_place_compatible_ref=in_place_compatible_ref,
        verdict_at=datetime.now(timezone.utc),
    )


SIGNED_IN_ACCOUNT_DIR: Final[str] = "/home/user/.minds/accounts/account-1"


def account_binding_probe_stdout(*, account_dir: str | None = SIGNED_IN_ACCOUNT_DIR, exit_code: int = 0) -> str:
    """One workspace's answer to the account probe: the resolver's fenced arguments and its status.

    ``account_dir=""`` renders a workspace that keeps accounts but resolved none;
    ``account_dir=None`` renders one whose template predates the account store;
    a non-zero ``exit_code`` renders a resolver that broke rather than declined.
    """
    if account_dir is None:
        return f"{NO_ACCOUNT_STORE_SENTINEL}\n"
    body = f"--env\nCLAUDE_CONFIG_DIR={account_dir}\n" if account_dir else ""
    return (
        f"{ACCOUNT_ARGS_BEGIN_SENTINEL}\n{body}{ACCOUNT_ARGS_END_SENTINEL}\n{ACCOUNT_ARGS_EXIT_SENTINEL}{exit_code}\n"
    )


def exec_result_stdout(inner_stdout: str, inner_stderr: str = "", agent: str = "workspace") -> str:
    """One ``mngr exec --format jsonl`` stdout: the ``exec_result`` event carrying the inner command's output."""
    event = {"event": "exec_result", "agent": agent, "stdout": inner_stdout, "stderr": inner_stderr, "success": True}
    return json.dumps(event) + "\n"


def exec_error_stdout(error: str, agent: str = "workspace") -> str:
    """One ``mngr exec --format jsonl`` stdout for a run that failed without a result: only mngr's reason."""
    return json.dumps({"event": "exec_error", "agent": agent, "error": error}) + "\n"


def host_offline_exec_result() -> MngrCallResult:
    """What ``mngr exec --no-start`` answers when the agent's host is down: mngr's own refusal, before it reached the host."""
    return MngrCallResult(
        returncode=1,
        stdout=exec_error_stdout("Host 'host-1' is offline and automatic starting is disabled."),
        is_mngr_output=True,
    )


def timezone_program_answer(**overrides: object) -> MngrCallResult:
    """What ``mngr exec`` returns when the workspace timezone program answers; by default, a read of an inherited zone."""
    payload = {
        "schema": 1,
        "timezone": "Asia/Tokyo",
        "is_chosen_by_user": False,
        "container_timezone": "Asia/Tokyo",
        "set_outcome": "not_requested",
        "set_error": "",
        **overrides,
    }
    return MngrCallResult(returncode=0, stdout=exec_result_stdout(f"{TIMEZONE_RESULT_MARKER}{json.dumps(payload)}\n"))


def script_exit_stdout(exit_code: int, inner_stdout: str = "", inner_stderr: str = "") -> str:
    """The exec stdout of a ``build_message_chat_command`` run whose script exited with ``exit_code``."""
    return exec_result_stdout(f"{inner_stdout}{EXIT_SENTINEL}{exit_code}\n", inner_stderr)


def _chat_app_command_streams(
    *,
    script_exit_code: int,
    script_stderr: str,
    fallback_stdout: str | None,
    fallback_exit_code: int | None,
    fallback_stderr: str,
) -> tuple[str, str]:
    """The inner stdout and stderr of one ``build_message_chat_command`` run.

    ``fallback_stdout=None`` renders a script that gave a verdict, so no fallback ran;
    ``fallback_exit_code=None`` renders a fallback cut off before it reported its status.
    """
    inner_stdout = f"{EXIT_SENTINEL}{script_exit_code}\n"
    inner_stderr = script_stderr
    if fallback_stdout is not None:
        fallback_exit = "" if fallback_exit_code is None else f"{FALLBACK_EXIT_SENTINEL}{fallback_exit_code}\n"
        inner_stdout += f"{FALLBACK_BEGIN_SENTINEL}\n{fallback_stdout}{fallback_exit}"
        inner_stderr += f"{FALLBACK_BEGIN_SENTINEL}\n{fallback_stderr}"
    return inner_stdout, inner_stderr


def script_fallback_stdout(fallback_stdout: str, *, script_stderr: str = "", fallback_exit_code: int = 0) -> str:
    """The exec stdout of a ``build_message_chat_command`` run whose script gave no verdict, so the fallback ran."""
    return exec_result_stdout(
        *_chat_app_command_streams(
            script_exit_code=2,
            script_stderr=script_stderr,
            fallback_stdout=fallback_stdout,
            fallback_exit_code=fallback_exit_code,
            fallback_stderr="",
        )
    )


def skill_chat_launch_stdout(
    skill_name: str,
    *,
    is_skill_present: bool = True,
    script_exit_code: int = 0,
    script_stderr: str = "",
    fallback_stdout: str | None = None,
    fallback_exit_code: int | None = 0,
    fallback_stderr: str = "",
) -> str:
    """The exec stdout of one skill-chat launch (``build_skill_chat_launch_command``).

    The fallback arguments render as :func:`_chat_app_command_streams` describes.
    """
    if not is_skill_present:
        return exec_result_stdout(f"{skill_sentinel(skill_name, 'ABSENT')}\n")
    chat_app_stdout, chat_app_stderr = _chat_app_command_streams(
        script_exit_code=script_exit_code,
        script_stderr=script_stderr,
        fallback_stdout=fallback_stdout,
        fallback_exit_code=fallback_exit_code,
        fallback_stderr=fallback_stderr,
    )
    return exec_result_stdout(f"{skill_sentinel(skill_name, 'PRESENT')}\n{chat_app_stdout}", chat_app_stderr)


def app_install_exec_result(
    verdict: Mapping[str, object] | None, *, chatter: str = "", inner_stderr: str = ""
) -> MngrCallResult:
    """One ``mngr exec`` of ``build_app_install_command`` in a workspace that has the installer.

    ``verdict`` is the installer's one JSON line; None renders an installer that died without printing it.
    """
    verdict_line = "" if verdict is None else json.dumps(verdict) + "\n"
    return MngrCallResult(
        returncode=0,
        stdout=exec_result_stdout(f"{INSTALLER_PRESENT_SENTINEL}\n{chatter}{verdict_line}", inner_stderr),
        is_mngr_output=True,
    )


def app_installer_missing_exec_result() -> MngrCallResult:
    """One ``mngr exec`` of ``build_app_install_command`` in a workspace whose template predates the installer."""
    return MngrCallResult(
        returncode=0, stdout=exec_result_stdout(f"{INSTALLER_ABSENT_SENTINEL}\n"), is_mngr_output=True
    )


def ready_machine_launch_stdout(
    skill_name: str,
    *,
    has_chat_create_script: bool = False,
    is_bound_by_resolver: bool = False,
    account_dir: str | None = SIGNED_IN_ACCOUNT_DIR,
) -> str:
    """The one answer a machine ready to host a skill chat gives, whichever step of the launch asks.

    ``RecordingMngrCaller`` answers every call alike, so this carries the launch's exec result and,
    for a legacy machine, the account probe's fenced binding too. ``has_chat_create_script``
    renders a template whose script makes the chat (exit 0); the default renders one whose script
    predates its create mode (argparse's 2), so the launch's bare create runs.
    ``is_bound_by_resolver`` renders a machine that keeps accounts but writes no create defaults
    (minds-v0.5.0 through v0.5.2), whose bare create waits on its resolver; ``account_dir`` keeps
    ``account_binding_probe_stdout``'s three-way contract for it.
    """
    if has_chat_create_script:
        return skill_chat_launch_stdout(skill_name, script_exit_code=0)
    if is_bound_by_resolver:
        launch = skill_chat_launch_stdout(
            skill_name, script_exit_code=2, fallback_stdout=f"{NEEDS_ACCOUNT_BINDING_SENTINEL}\n"
        )
        return launch + account_binding_probe_stdout(account_dir=account_dir)
    return skill_chat_launch_stdout(skill_name, script_exit_code=2, fallback_stdout="")


def update_run_probe_stdout(
    *, run: str = "", agents: str | None = "", busy: str | None = "", is_watchdog_installed: bool = False
) -> str:
    """One workspace's answer to the update run probe, in the wire format.

    Section bodies pass through verbatim (no newline added); ``agents=None``
    renders the listing-failed sentinel, and ``busy=None`` leaves the busy-chat
    section out altogether.
    """
    agent_section = f"{AGENTS_FAILED_SENTINEL}\n" if agents is None else agents
    busy_section = "" if busy is None else f"{BUSY_BEGIN_SENTINEL}\n{busy}{BUSY_END_SENTINEL}\n"
    watchdog_line = f"{WATCHDOG_INSTALLED_SENTINEL}\n" if is_watchdog_installed else ""
    return (
        f"{RUN_BEGIN_SENTINEL}\n{run}{RUN_END_SENTINEL}\n"
        f"{AGENTS_BEGIN_SENTINEL}\n{agent_section}{AGENTS_END_SENTINEL}\n"
        f"{busy_section}"
        f"{watchdog_line}"
    )


class ManualClock:
    """A UTC clock that only moves when a test advances it.

    For the watchdog, whose backoff waits and stall threshold are durations
    between two of its own readings: a real clock would make those races. Also
    handed to a sleep tracker where a test needs the two to agree on now.
    """

    def __init__(self, start: datetime) -> None:
        self._now = start

    def __call__(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


class SettableSecondsClock(MutableModel):
    """A clock in seconds since the epoch that a test moves by hand."""

    now: float = Field(default=1_000_000.0, description="The current reading")

    def __call__(self) -> float:
        return self.now


class RecordingProducerRemediator(ProducerRemediator):
    """Records remediation calls instead of touching a real supervisor.

    ``fail_restart``, when True, makes ``restart`` raise after recording the
    call -- mirroring a real supervisor restart that fails, which the watchdog
    must treat as "did not help" (retry), not give up.
    """

    calls: list[str] = Field(default_factory=list, description="Remediations requested, in order")
    fail_restart: bool = Field(default=False, description="Whether restart raises after recording the call")

    def bounce(self) -> None:
        self.calls.append("bounce")

    def restart(self) -> None:
        self.calls.append("restart")
        if self.fail_restart:
            raise LatchkeyError("simulated supervisor restart failure")


class CatchUpClock:
    """A wall clock reported behind real time by a settable lag.

    Dropping the lag to zero produces exactly the heartbeat gap a real sleep
    produces: an interval whose end is *now*, the same now the tracker stamps
    its probe-failure runs with. A freely-advancing fake clock cannot stand in
    for it -- its intervals would end in the tracker's future, and every
    subsequent probe would keep re-reading the same sleep.
    """

    def __init__(self, lag_seconds: float) -> None:
        self.lag_seconds = lag_seconds

    def __call__(self) -> datetime:
        return datetime.now(timezone.utc) - timedelta(seconds=self.lag_seconds)


def make_sleep_tracker() -> tuple[SleepTracker, CatchUpClock]:
    """A tracker on a :class:`CatchUpClock` currently telling real time."""
    clock = CatchUpClock(lag_seconds=0.0)
    return SleepTracker(now_fn=clock), clock


def record_sleep_of(sleep_tracker: SleepTracker, clock: CatchUpClock, seconds: float) -> None:
    """Record one sleep interval of ``seconds`` ending now, through the real entry point."""
    clock.lag_seconds = seconds
    sleep_tracker.record_heartbeat()
    clock.lag_seconds = 0.0
    sleep_tracker.record_heartbeat()


def mngr_create_stub_body(agent_id: AgentId, host_id: HostId) -> str:
    """Shell lines for a ``mngr`` stub whose ``create`` reports ``agent_id`` on ``host_id``; every other command exits 0.

    The agent creator runs ``mngr create`` through the ``MNGR_BINARY`` constant, so a test installs this with
    ``install_stub_mngr_on_path`` rather than through the creator's ``mngr_binary`` field (which only the
    implicit-discard commands use).
    """
    created = json.dumps({"event": "created", "agent_id": str(agent_id), "host_id": str(host_id)})
    return f'if [ "$1" = "create" ]; then echo \'{created}\'; fi\nexit 0'


FAKE_WORKSPACE_HOME: Final[str] = "/home/agent"
_FAKE_MNGR_EXEC_HELD_NAME: Final[str] = "fake-mngr-exec-held"
_FAKE_MNGR_EXEC_RELEASE_NAME: Final[str] = "fake-mngr-exec-release"
_FAKE_MNGR_PAIR_ATTEMPTS_NAME: Final[str] = "fake-mngr-pair-attempts"
_FAKE_MNGR_PAIR_PIDS_NAME: Final[str] = "fake-mngr-pair-pids"


class OneMachineBackendResolver(StaticBackendResolver):
    """A static resolver that places every known agent on one machine, whose state the test sets."""

    host_id: HostId = Field(frozen=True, description="The machine every known agent runs on")
    _host_state: HostState | None = PrivateAttr(default=None)

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        if agent_id not in self.list_known_agent_ids():
            return None
        return AgentDisplayInfo(agent_name=str(agent_id), host_id=str(self.host_id))

    def get_host_state(self, host_id: HostId) -> HostState | None:
        return self._host_state if host_id == self.host_id else None

    def set_host_state(self, state: HostState | None) -> None:
        self._host_state = state


def write_fake_mngr_pair_script(
    directory: Path,
    argv_record_path: Path,
    unanswered_exec_count_path: Path | None = None,
    held_exec_containing: str = "",
    failing_pair_attempts: int = 0,
    is_losing_connection: bool = False,
) -> Path:
    """A stand-in ``mngr`` for folder-sync tests: records its argv, then waits.

    It answers the two commands a folder sync runs. ``mngr exec`` (which makes
    the workspace side exist and reports the agent's home directory) prints the
    success envelope carrying :data:`FAKE_WORKSPACE_HOME` and exits. ``mngr pair`` writes the arguments it was handed to
    ``argv_record_path``, emits the ``pair_syncing`` event a real pairing emits
    once unison is watching both replicas and the ``pair_transferring`` settle
    it emits once unison's first pass has left them level, and then blocks on
    ``signal.pause`` until it is signalled -- which is how a real ``mngr pair``
    spends the sync. ``FolderSyncManager.wait_until_started`` returns once
    ``pair_syncing`` arrives, so a pairing that got that far has its argv file
    on disk by then.

    An ``mngr exec`` whose script contains ``held_exec_containing`` (when it
    is not empty) does not answer until :func:`release_held_fake_mngr_exec`,
    which holds a converger part-way through that step; see
    :func:`wait_for_held_fake_mngr_exec`. The first ``failing_pair_attempts``
    runs of ``mngr pair`` exit 1 at once, the way a pairing that dies on its
    own does.

    With ``unanswered_exec_count_path``, that file holds how many more
    ``mngr exec`` calls fail as they do against a workspace that does not
    answer -- exit 1 and nothing said -- and each one counts it down.

    With ``is_losing_connection``, every ``mngr pair`` reports losing its
    connection right after settling -- a ``pair_reconnecting`` event -- and
    then waits as one that is trying to get it back would. Each such run also
    appends its pid to a file; see :func:`read_fake_mngr_pair_pids`.
    """
    exec_hold = ""
    if held_exec_containing:
        os.mkfifo(directory / _FAKE_MNGR_EXEC_RELEASE_NAME)
        # Released by a byte, not by the writer closing: on macOS under load a
        # read-only reader waiting for EOF can miss it and hang. Opened
        # read-write, the open never blocks and the read ends on the byte.
        exec_hold = (
            f"    if {held_exec_containing!r} in sys.argv[3]:\n"
            f"        open({str(directory / _FAKE_MNGR_EXEC_HELD_NAME)!r}, 'w').close()\n"
            f"        os.read(os.open({str(directory / _FAKE_MNGR_EXEC_RELEASE_NAME)!r}, os.O_RDWR), 1)\n"
        )
    # Only when asked for: the count is a read-modify-write of a shared file,
    # which two pairings started together from one script would race on.
    pair_failure = ""
    if failing_pair_attempts > 0:
        pair_failure = (
            f"attempts_path = {str(directory / _FAKE_MNGR_PAIR_ATTEMPTS_NAME)!r}\n"
            "attempts = int(open(attempts_path).read()) if os.path.exists(attempts_path) else 0\n"
            "open(attempts_path, 'w').write(str(attempts + 1))\n"
            f"if attempts < {failing_pair_attempts}:\n"
            "    sys.stderr.write('Error: the fake pairing failed\\n')\n"
            "    sys.exit(1)\n"
        )
    lost_connection = ""
    if is_losing_connection:
        lost_connection = (
            f"open({str(directory / _FAKE_MNGR_PAIR_PIDS_NAME)!r}, 'a').write(str(os.getpid()) + '\\n')\n"
            "sys.stdout.write(json.dumps({'event': 'pair_reconnecting', "
            "'reason': 'Unison lost its connection to the host. ssh reported: Broken pipe'}) + '\\n')\n"
        )
    script = directory / "fake-mngr"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "import os\n"
        "import pathlib\n"
        "import signal\n"
        "import sys\n"
        f"unanswered_path = {None if unanswered_exec_count_path is None else str(unanswered_exec_count_path)!r}\n"
        "if sys.argv[1] == 'exec':\n"
        "    if unanswered_path is not None:\n"
        "        unanswered = int(pathlib.Path(unanswered_path).read_text())\n"
        "        if unanswered > 0:\n"
        "            pathlib.Path(unanswered_path).write_text(str(unanswered - 1))\n"
        "            sys.exit(1)\n"
        f"{exec_hold}"
        f"    print(json.dumps({{'results': [{{'stdout': {FAKE_WORKSPACE_HOME!r}, 'stderr': '', 'success': True}}]}}))\n"
        "    sys.exit(0)\n"
        f"{pair_failure}"
        f"open({str(argv_record_path)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
        "sys.stdout.write(json.dumps({'event': 'pair_syncing'}) + '\\n')\n"
        "sys.stdout.write(json.dumps({'event': 'pair_transferring', 'is_transferring': False}) + '\\n')\n"
        f"{lost_connection}"
        "sys.stdout.flush()\n"
        "signal.pause()\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return script


def read_fake_mngr_pair_pids(directory: Path) -> tuple[int, ...]:
    """The pid of every ``mngr pair`` a connection-losing stand-in has run, oldest first."""
    pids_path = directory / _FAKE_MNGR_PAIR_PIDS_NAME
    if not pids_path.exists():
        return ()
    return tuple(int(line) for line in pids_path.read_text().split())


def wait_for_held_fake_mngr_exec(directory: Path, timeout: float) -> bool:
    """Whether the ``mngr exec`` held by :func:`write_fake_mngr_pair_script` got that far within ``timeout``."""
    return poll_until(lambda: (directory / _FAKE_MNGR_EXEC_HELD_NAME).exists(), timeout=timeout)


def release_held_fake_mngr_exec(directory: Path) -> None:
    """Let the held ``mngr exec`` answer. Call only once it is known to be held."""
    with open(directory / _FAKE_MNGR_EXEC_RELEASE_NAME, "wb") as release:
        release.write(b"\n")


def wait_until_synced(manager: FolderSyncManager, agent_id: str, local_path: str, timeout: float) -> FolderSyncStatus:
    """Block until a sync's first pass has left the two sides level, and return its status.

    ``wait_until_started`` returns once unison is up, a step before that: the
    fake reports the settle on the next line, which the sink may not have read.
    """
    status, _polls, _elapsed = poll_for_value(
        lambda: _synced_status_or_none(manager, agent_id, local_path), timeout=timeout, poll_interval=0.05
    )
    assert status is not None, f"The sync of {local_path} never reached SYNCED"
    return status


def _synced_status_or_none(manager: FolderSyncManager, agent_id: str, local_path: str) -> FolderSyncStatus | None:
    status = manager.status_for_path(agent_id, local_path)
    return status if status is not None and status.state == FolderSyncState.SYNCED else None


def _streamed_request(
    agent_id: str,
    rationale: str,
    request_type: str,
    payload: (
        PredefinedRequestPayload
        | FileSharingRequestPayload
        | WorkspaceRequestPayload
        | AccountsRequestPayload
        | RemoteExecutionRequestPayload
        | CustomServiceRequestPayload
    ),
    target: str,
) -> StreamedPermissionRequest:
    """Assemble one gateway permission request with a fresh request id."""
    return StreamedPermissionRequest(
        request_id=f"req-{uuid.uuid4().hex}",
        agent_id=agent_id,
        rationale=rationale,
        request_type=request_type,
        payload=payload,
        target=target,
        effect=PermissionEffect(),
    )


def create_predefined_permission_request(
    agent_id: str,
    scope: str,
    rationale: str,
    permissions: tuple[str, ...] = (),
    account: str | None = None,
    target: str = "/tmp/permissions.json",
    proxy: bool = False,
) -> StreamedPermissionRequest:
    """Build a predefined permission request as the gateway would stream it."""
    return _streamed_request(
        agent_id=agent_id,
        rationale=rationale,
        request_type=REQUEST_TYPE_PREDEFINED,
        payload=PredefinedRequestPayload(scope=scope, permissions=permissions, account=account, proxy=proxy),
        target=target,
    )


def create_file_sharing_permission_request(
    agent_id: str,
    path: str,
    access: str,
    rationale: str,
    target: str = "/tmp/permissions.json",
    sync: FileSharingSyncRequest | None = None,
) -> StreamedPermissionRequest:
    """Build a file-sharing permission request as the gateway would stream it."""
    return _streamed_request(
        agent_id=agent_id,
        rationale=rationale,
        request_type=REQUEST_TYPE_FILE_SHARING,
        payload=FileSharingRequestPayload(path=path, access=FileSharingAccess(access), sync=sync),
        target=target,
    )


def create_workspace_permission_request(
    agent_id: str,
    rationale: str,
    permissions: tuple[str, ...] = (),
    target_workspace_id: str | None = None,
) -> StreamedPermissionRequest:
    """Build a workspace permission request as the gateway would stream it."""
    return _streamed_request(
        agent_id=agent_id,
        rationale=rationale,
        request_type=REQUEST_TYPE_WORKSPACE,
        payload=WorkspaceRequestPayload(permissions=permissions, target_workspace_id=target_workspace_id),
        target="/tmp/permissions.json",
    )


def create_accounts_permission_request(
    agent_id: str,
    rationale: str,
) -> StreamedPermissionRequest:
    """Build an accounts permission request as the gateway would stream it."""
    return _streamed_request(
        agent_id=agent_id,
        rationale=rationale,
        request_type=REQUEST_TYPE_ACCOUNTS,
        payload=AccountsRequestPayload(),
        target="/tmp/permissions.json",
    )


def request_detail_route(permission_request: StreamedPermissionRequest) -> str:
    """The route that answers one pending request and the content of its dialog."""
    return f"/ui/api/workspaces/{permission_request.agent_id}/machine/requests/{permission_request.request_id}"


def create_remote_execution_permission_request(
    agent_id: str,
    rationale: str,
    program: str | None = None,
) -> StreamedPermissionRequest:
    """Build a remote-execution permission request as the gateway would stream it, for any command or one program."""
    return _streamed_request(
        agent_id=agent_id,
        rationale=rationale,
        request_type=REQUEST_TYPE_REMOTE_EXECUTION,
        payload=RemoteExecutionRequestPayload(program=program),
        target="/tmp/permissions.json",
    )


def create_custom_service_permission_request(
    agent_id: str,
    domain: str,
    rationale: str,
    scheme: Scheme = Scheme.HTTPS,
    login: CustomServiceLogin | None = None,
    header: str | None = None,
    credential_instructions: str | None = None,
    proxy: bool = False,
) -> StreamedPermissionRequest:
    """Build a custom-service permission request as the gateway would stream it.

    ``login`` is the browser sign-in when the service has one; ``None`` is the
    other real case, where the user supplies a token instead, sent as ``header``
    (or the bearer default), with ``credential_instructions`` saying where it
    comes from. ``proxy`` is whether it also asks for the service's requests to
    leave through the approving computer.
    """
    return _streamed_request(
        agent_id=agent_id,
        rationale=rationale,
        request_type=REQUEST_TYPE_CUSTOM_SERVICE,
        payload=CustomServiceRequestPayload(
            domain=domain,
            scheme=scheme,
            login=login,
            header=header,
            credential_instructions=credential_instructions,
            proxy=proxy,
        ),
        target="/tmp/permissions.json",
    )


class StaticPendingRequests(MutableModel, PendingRequestsInterface):
    """In-memory :class:`PendingRequestsInterface` for tests: fixed pending set, recorded verdicts."""

    pending: tuple[StreamedPermissionRequest, ...] = Field(default=(), description="The fixed pending set")
    answered: tuple[RequestResponseEvent, ...] = Field(
        default=(), description="Verdicts already recorded when the view is built"
    )
    recorded: list[RequestResponseEvent] = Field(
        default_factory=list, description="Verdicts recorded through the view, for assertions"
    )
    held: tuple[HeldRequest, ...] = Field(
        default=(), description="The pending requests a machine keeps, as that machine answers them"
    )

    _responses_by_request_id: dict[str, RequestResponseEvent] = PrivateAttr(default_factory=dict)

    model_config = {"arbitrary_types_allowed": True, "frozen": False, "extra": "forbid"}

    def model_post_init(self, context: object) -> None:
        for event in self.answered:
            self._responses_by_request_id[event.request_event_id] = event

    def list_pending(self) -> tuple[StreamedPermissionRequest, ...]:
        return tuple(req for req in self.pending if req.request_id not in self._responses_by_request_id)

    def get_pending(self, request_id: str) -> StreamedPermissionRequest | None:
        return next((req for req in self.list_pending() if req.request_id == request_id), None)

    def get_pending_with_holder(self, request_id: str) -> PendingRequestWithHolder | None:
        request = self.get_pending(request_id)
        if request is None:
            return None
        return PendingRequestWithHolder(request=request, held=self.held_by_machine(request_id))

    def is_resolved(self, request_id: str) -> bool:
        return request_id in self._responses_by_request_id

    def record_response(self, event: RequestResponseEvent) -> None:
        self._responses_by_request_id[event.request_event_id] = event
        self.recorded.append(event)

    def responses(self) -> tuple[RequestResponseEvent, ...]:
        return tuple(self._responses_by_request_id.values())

    def held_by_machine(self, request_id: str) -> HeldRequest | None:
        return next((held for held in self.held if held.request.request_id == request_id), None)

    def hosts_keeping_verdicts(self) -> dict[str, HostId]:
        return {}


class ListCountingPendingRequests(StaticPendingRequests):
    """Counts reads of the pending set, each of which is a gateway round-trip in production."""

    list_pending_call_count: int = Field(default=0, description="How many times list_pending ran")

    def list_pending(self) -> tuple[StreamedPermissionRequest, ...]:
        self.list_pending_call_count += 1
        return super().list_pending()


@contextmanager
def desktop_state_app_context(
    tmp_path: Path,
    pending_requests: StaticPendingRequests | None = None,
) -> Generator[StaticPendingRequests, None, None]:
    """A minimal Flask app context carrying a DesktopClientState, for direct handler calls.

    Handler unit tests invoke grant/deny methods without the full desktop
    client; the shared resolve epilogue still reads ``get_state()`` for the
    pending-requests view and the backend resolver. Yields the view so tests
    can assert on what was recorded.
    """
    view = pending_requests if pending_requests is not None else StaticPendingRequests()
    app = Flask("minds-test-state")
    set_state(
        app,
        DesktopClientState(
            auth_store=FileAuthStore(data_directory=tmp_path / "auth-state"),
            backend_resolver=MngrCliBackendResolver(),
            pending_requests=view,
        ),
    )
    with app.app_context():
        yield view


def read_injected_share_env_text(cli: ImbueCloudCli) -> str:
    """Decode the share.env body the (recorded) ``mngr exec`` write shipped into the agent.

    Requires the cli's ``mngr_caller`` to be a :class:`RecordingMngrCaller`
    (the fake CLIs' default), whose recorded calls are scanned for the
    combined share-materials write.
    """
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    for argv in caller.calls:
        if not argv or argv[0] != "exec":
            continue
        command = argv[2]
        if "data/.secrets/share.env" not in command or "printf '%s'" not in command:
            continue
        # The combined write carries one clause per file; the share.env clause
        # is the one whose payload lands in $tmp_env.
        for clause in command.split(" && "):
            if 'base64 -d > "$tmp_env"' in clause:
                encoded = clause.split("printf '%s' ", 1)[1].split(" | base64 -d", 1)[0].strip()
                return base64.b64decode(encoded).decode("utf-8")
    raise AssertionError("no share.env write was recorded")


def decode_written_profile_snapshot(exec_command: str) -> dict[str, object]:
    """The profile snapshot document a recorded ``mngr exec`` atomic write carries as its first base64 payload."""
    encoded_payloads = re.findall(r"printf '%s' ([A-Za-z0-9+/=]+) \| base64 -d", exec_command)
    assert encoded_payloads, exec_command
    return json.loads(base64.b64decode(encoded_payloads[0]).decode("utf-8"))


TEMPLATE_MNGR_PIN_REV_FOR_TEST: Final[str] = "0123456789abcdef0123456789abcdef01234567"


def template_pyproject_pinning_mngr(repo_url: str, rev: str = TEMPLATE_MNGR_PIN_REV_FOR_TEST) -> str:
    """A default-workspace-template-shaped ``pyproject.toml`` whose ``imbue-mngr`` source pins ``repo_url`` at ``rev``."""
    return f'[tool.uv.sources]\nimbue-mngr = {{ git = "{repo_url}", rev = "{rev}", subdirectory = "libs/mngr" }}\n'


def write_template_pyproject_pinning_mngr(
    template_dir: Path, repo_url: str, rev: str = TEMPLATE_MNGR_PIN_REV_FOR_TEST
) -> None:
    """Give the tree at ``template_dir`` a template-shaped ``pyproject.toml`` pinning mngr from ``repo_url`` at ``rev``."""
    (template_dir / "pyproject.toml").write_text(template_pyproject_pinning_mngr(repo_url, rev=rev))


def generate_test_ssh_private_key() -> str:
    """An OpenSSH-format Ed25519 key, the exact flavor mngr's ``generate_ssh_keypair`` produces."""
    private_key = ed25519.Ed25519PrivateKey.generate()
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def generate_test_ssh_public_key_line() -> str:
    """The public half of a new Ed25519 key, as an ``ssh-ed25519`` line with no comment."""
    public_key = ed25519.Ed25519PrivateKey.generate().public_key()
    return public_key.public_bytes(
        encoding=serialization.Encoding.OpenSSH, format=serialization.PublicFormat.OpenSSH
    ).decode("utf-8")


class HandshakeDrainingWebSocketClient(SimpleWebsocketClient):
    """A ``simple_websocket`` client that also delivers frames read together with the handshake response.

    ``simple_websocket.Client.handshake`` (1.1.0) stops at the first protocol event, the accept. Frames the
    server sent right after accepting that arrive in the same socket read stay buffered in the protocol
    state, and the reader thread only processes buffered events once more bytes arrive, so a server that
    then goes quiet leaves them unread until ``receive`` times out.
    """

    def handshake(self) -> None:
        super().handshake()
        self.connected = self._handle_events()


class ScriptedToolAnswer(FrozenModel):
    """One answer a stubbed in-workspace tool gives, in order."""

    exit_code: int = Field(default=0, description="The tool's exit status")
    stdout: str = Field(default="", description="What it prints on stdout")
    stderr: str = Field(default="", description="What it prints on stderr")


_SERVICES_AGENT: Final[dict[str, str]] = {
    "id": "agent-" + "0" * 32,
    "name": "system-services",
    "state": "RUNNING",
    "is_primary": "true",
}


class StagedTimezonePaths(FrozenModel):
    """The files the workspace timezone program touches, under a temporary root."""

    user_timezone: Path = Field(description="The workspace's data/.state/user_timezone")
    user_timezone_source: Path = Field(description="The workspace's data/.state/user_timezone_source")
    localtime: Path = Field(description="The container's /etc/localtime")
    timezone_name: Path = Field(description="The container's /etc/timezone")


def stage_timezone_paths(root: Path, etc_dir: Path) -> StagedTimezonePaths:
    state_dir = root / "workspace" / "data" / ".state"
    return StagedTimezonePaths(
        user_timezone=state_dir / "user_timezone",
        user_timezone_source=state_dir / "user_timezone_source",
        localtime=etc_dir / "localtime",
        timezone_name=etc_dir / "timezone",
    )


class StagedUpdateWorkspace(FrozenModel):
    """A workspace root on disk, laid out as far as the update program reads it, with stubbed tools on PATH."""

    root: Path = Field(description="The workspace root; the program's cwd")
    bin_dir: Path = Field(description="Holds the stub mngr, tk and cron")
    calls_log: Path = Field(description="One JSON argv per line, for every stub mngr and tk call")
    agents_file: Path = Field(description="What the stub ``mngr list`` answers")
    live_cron_dir: Path = Field(description="Stands in for /etc/cron.d")
    proc_root: Path = Field(description="Stands in for /proc")
    agent_pids_dir: Path = Field(description="The template's agent-pid registry, at its place in the workspace")
    program_archive: Path = Field(description="The update program's zip application, as the app ships it")

    def set_agents(self, agents: Sequence[Mapping[str, str]], *, is_services_agent_listed: bool = True) -> None:
        """What the stub ``mngr list`` answers: ``agents`` (``id``, ``name``, ``state``, optionally ``chat_id``),
        beside the workspace's services agent unless told not to."""
        listed = ([_SERVICES_AGENT] if is_services_agent_listed else []) + [dict(agent) for agent in agents]
        self.agents_file.write_text(json.dumps(listed))

    def script_tool(self, relative_path: str, answers: Sequence[ScriptedToolAnswer]) -> None:
        """Put a stand-in for the template script at ``relative_path`` that answers ``answers`` in order."""
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_scripted_tool(path, answers)

    def script_program_on_path(self, name: str, answers: Sequence[ScriptedToolAnswer]) -> None:
        """Put a stand-in for the program ``name`` on the stub PATH that answers ``answers`` in order."""
        _write_scripted_tool(self.bin_dir / name, answers)

    def tool_calls(self, script_name: str) -> list[list[str]]:
        """The recorded argv of every call to the stubbed template script named ``script_name``."""
        return [call[1:] for call in self.recorded_calls() if call[:1] == [script_name]]

    def chat_creates(self) -> list[list[str]]:
        """Every chat the stubbed messenger was asked to create; the message text is the last item of each."""
        return [call for call in self.tool_calls("message_chat.py") if call[:1] == ["--create"]]

    def recorded_calls(self) -> list[list[str]]:
        if not self.calls_log.exists():
            return []
        return [json.loads(line) for line in self.calls_log.read_text().splitlines() if line.strip()]

    def write_state(self, name: str, content: Mapping[str, Any]) -> None:
        path = self.root / "data" / ".state" / "update-apply" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(content)))

    def read_state(self, name: str) -> dict[str, Any] | None:
        path = self.root / "data" / ".state" / "update-apply" / name
        return json.loads(path.read_text()) if path.exists() else None

    def register_agent_process(
        self,
        pid: int,
        agent_name: str,
        *,
        is_worker: bool,
        agent_id: str | None,
        oom_score_adj: int,
        environ_agent_name: str | None = None,
        tgid: int | None = None,
    ) -> None:
        """A live agent main process as the template's launch wrapper leaves it: its registry entry (with no
        ``agent_id`` key when ``agent_id`` is None) and its ``/proc`` files, whose agent name and thread group
        default to the entry's own."""
        self.agent_pids_dir.mkdir(parents=True, exist_ok=True)
        entry: dict[str, object] = {"agent_name": agent_name, "is_worker": is_worker}
        if agent_id is not None:
            entry["agent_id"] = agent_id
        (self.agent_pids_dir / f"{pid}.json").write_text(json.dumps(entry))
        process_dir = self.proc_root / str(pid)
        process_dir.mkdir(parents=True, exist_ok=True)
        (process_dir / "status").write_text(f"Name:\tclaude\nTgid:\t{pid if tgid is None else tgid}\nPid:\t{pid}\n")
        environ = f"HOME=/home/user\0MNGR_AGENT_NAME={environ_agent_name or agent_name}\0"
        (process_dir / "environ").write_bytes(environ.encode())
        (process_dir / "oom_score_adj").write_text(f"{oom_score_adj}\n")

    def registry_entry(self, pid: int) -> dict[str, Any]:
        return json.loads((self.agent_pids_dir / f"{pid}.json").read_text())

    def oom_score_adj(self, pid: int) -> int:
        return int((self.proc_root / str(pid) / "oom_score_adj").read_text())


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _write_scripted_tool(path: Path, answers: Sequence[ScriptedToolAnswer]) -> None:
    _write_executable(path, STUB_TOOL_SOURCE)
    path.with_name(path.name + ".answers.json").write_text(json.dumps([answer.model_dump() for answer in answers]))


STAGED_CREATED_CHAT: Final[dict[str, str]] = {
    "chat_id": "agent-" + "a" * 32,
    "name": "Update-to-v090",
    "display_name": "Update to v0.9.0",
}


def stage_update_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    has_skill: bool = True,
    is_signed_in: bool = True,
    has_cron: bool = True,
    has_message_chat: bool = True,
) -> StagedUpdateWorkspace:
    """Lay out a workspace under ``tmp_path``, cd into it, and put stub tools first on PATH.

    The environment reads as ``mngr exec``'s (``MNGR_HOST_DIR`` set), so the program uses it as is.
    The template's chat messenger (unless ``has_message_chat`` is False) creates every chat it is
    asked for, and its update-self recorder records every verdict, until a test scripts otherwise.
    """
    root = tmp_path / "workspace"
    (root / ".mngr").mkdir(parents=True)
    (root / "system" / "scripts").mkdir(parents=True)
    (root / "system" / "scripts" / "require_create_account.py").write_text("")
    if has_skill:
        (root / ".agents" / "skills" / "update-self").mkdir(parents=True)
        (root / ".agents" / "skills" / "update-self" / "SKILL.md").write_text("# update-self\n")
    if is_signed_in:
        (root / ".mngr" / "settings.local.toml").write_text('[commands.create]\ntype = "claude"\n')
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "mngr", STUB_MNGR_SOURCE)
    _write_executable(bin_dir / "tk", STUB_MNGR_SOURCE)
    if has_cron:
        _write_executable(bin_dir / "cron", "#!/bin/sh\nexit 0\n")
    live_cron_dir = tmp_path / "etc-cron.d"
    # A workspace with no cron has no drop-in directory for one either.
    if has_cron:
        live_cron_dir.mkdir()
    program_archive = tmp_path / "update-program.pyz"
    program_archive.write_bytes(build_workspace_program_archive(update_workspace))
    staged = StagedUpdateWorkspace(
        root=root,
        bin_dir=bin_dir,
        calls_log=tmp_path / "stub-calls.jsonl",
        agents_file=tmp_path / "stub-agents.json",
        live_cron_dir=live_cron_dir,
        proc_root=tmp_path / "proc",
        agent_pids_dir=root / AGENT_PIDS_DIR,
        program_archive=program_archive,
    )
    staged.set_agents([])
    if has_message_chat:
        staged.script_tool(
            "system/scripts/message_chat.py",
            [ScriptedToolAnswer(stdout=json.dumps(STAGED_CREATED_CHAT) + "\n")],
        )
    if has_skill:
        staged.script_tool(".agents/skills/update-self/scripts/update_self.py", [ScriptedToolAnswer()])
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("MNGR_HOST_DIR", str(tmp_path / "host-dir"))
    monkeypatch.setenv("TICKETS_DIR", str(root / "data" / ".tickets"))
    monkeypatch.setenv("STUB_CALLS_LOG", str(staged.calls_log))
    monkeypatch.setenv("STUB_AGENTS_FILE", str(staged.agents_file))
    monkeypatch.chdir(root)
    return staged


def update_program_context(staged: StagedUpdateWorkspace, argv: Sequence[str], now: float) -> ProgramContext:
    """The context the update program's ``main`` hands a mode, for a run against ``staged`` at ``now``."""
    return {
        "argv": list(argv),
        "program_path": str(staged.program_archive),
        "live_cron_dir": str(staged.live_cron_dir),
        "proc_root": str(staged.proc_root),
        "agent_pids_dir": str(staged.agent_pids_dir),
        "now": now,
        "agent_environment": AgentEnvironment(),
    }


def read_update_program_answer(captured_stdout: str) -> dict[str, Any]:
    """The program's one marker-wrapped JSON answer from what it printed."""
    payload = extract_marker_json(captured_stdout, UPDATE_COMMAND_RESULT_MARKER)
    assert payload is not None, captured_stdout
    return dict(payload)


# CLEANUP: drop with ``background_task_markers`` and its tests, once ``OLDEST_IN_PLACE_UPDATABLE_VERSION``
# reaches minds-v0.8.7.
def write_background_task_marker(workspace_root: Path, chat_id: str, pid: int) -> None:
    """Record a background command pending for ``chat_id`` the way the template's ``run_in_background.py`` does,
    run by the process ``pid``."""
    chat_dir = workspace_root / MARKER_ROOT / chat_id
    chat_dir.mkdir(parents=True, exist_ok=True)
    marker = {
        "source": "run_in_background",
        "id": f"20261027T174227Z-16f569-{pid}",
        "description": "Watch the update's background worker",
        "command": "sleep 3600",
        "started_at": "2026-10-27T17:42:27+00:00",
        "pid": pid,
        "pid_start": "",
    }
    (chat_dir / f"run_in_background-{marker['id']}.json").write_text(json.dumps(marker))


# CLEANUP: drop with ``write_background_task_marker``.
def exited_process_pid() -> int:
    """The pid of a process that has already exited."""
    process = subprocess.Popen(["true"])
    process.wait()
    return process.pid


def update_command_exec_result(payload: Mapping[str, Any]) -> MngrCallResult:
    """What ``mngr exec --format jsonl`` answers when the workspace's update program printed ``payload``."""
    inner_stdout = f"{UPDATE_COMMAND_RESULT_MARKER}{json.dumps({**payload, 'schema': 1})}\n"
    event = {"event": "exec_result", "agent": "workspace", "stdout": inner_stdout, "stderr": "", "success": True}
    return MngrCallResult(returncode=0, stdout=json.dumps(event) + "\n", stderr="", is_mngr_output=True)


def update_command_answer(outcome: str, detail: str = "", **extra: Any) -> MngrCallResult:
    """The workspace update program answering ``outcome`` through ``mngr exec``."""
    return update_command_exec_result({"outcome": outcome, "detail": detail, **extra})


UPDATE_CHAT_NAME: Final[str] = "Update-to-v090"
UPDATE_CHAT_ID: Final[str] = "agent-" + "d" * 32
CREATED_UPDATE_COMMAND_RESULT: Final[MngrCallResult] = update_command_answer(
    "CREATED", chat_agent_name=UPDATE_CHAT_NAME, chat_id=UPDATE_CHAT_ID
)
NEEDS_SIGN_IN_UPDATE_COMMAND_RESULT: Final[MngrCallResult] = update_command_answer(
    "NEEDS_SIGN_IN", "No AI account is signed in to this workspace."
)
CANCELLED_UPDATE_COMMAND_RESULT: Final[MngrCallResult] = update_command_exec_result(
    {"mode": "cancel", "is_cancelled": True}
)
# An exec that reached the workspace and was cut off there, so the program may have run.
EXEC_CUT_OFF_REASON: Final[str] = f"{COMMAND_EXECUTION_FAILURE_PREFIX} workspace: Connection reset by peer"
CUT_OFF_ON_REACHED_HOST_EXEC_RESULT: Final[MngrCallResult] = MngrCallResult(
    returncode=1, stdout=exec_error_stdout(EXEC_CUT_OFF_REASON), is_mngr_output=True
)


def begin_dispatched_update_run(
    store: WorkspaceUpdateStateStore, agent_id: AgentId, chat_agent_name: str, *, chat_agent_id: str = ""
) -> None:
    """Put ``agent_id``'s row where a dispatch whose chat the workspace created leaves it.

    ``chat_agent_id`` is the id the create answered with, '' for a create that named none.
    """
    assert store.try_begin_run(agent_id, target_override="")
    assert store.adopt_dispatched_chat(agent_id, chat_agent_name=chat_agent_name, chat_agent_id=chat_agent_id)


def update_program_invocation(argv: Sequence[str]) -> tuple[str, dict[str, str]]:
    """The mode and ``--flag value`` arguments one recorded ``mngr exec`` ran the workspace update program with.

    Read back out of the shell string ``build_update_workspace_command`` ships: the
    arguments follow the program's scratch path and end where its exit status is kept.
    """
    command = argv[3]
    invocation = command.split("; minds_program_exit=$?", 1)[0].rsplit('"$minds_program" ', 1)[1]
    mode, *arguments = shlex.split(invocation)
    assert len(arguments) % 2 == 0, arguments
    return mode, dict(zip(arguments[::2], arguments[1::2], strict=True))


def armed_update_schedule_file(
    *,
    ceiling_ref: str,
    override_ref: str = "",
    window_start_minute_utc: int = 9 * 60,
    window_length_minutes: int = 3 * 60,
    is_auto_armed: bool = False,
) -> dict[str, Any]:
    """A ``schedule.json`` as the update program's arm writes it, and as its ARMED answer carries it."""
    return {
        "schema": 1,
        "armed_at": datetime.now(timezone.utc).timestamp(),
        "ceiling": ceiling_ref,
        "window_start_minute_utc": window_start_minute_utc,
        "window_length_minutes": window_length_minutes,
        "override_ref": override_ref,
        "is_auto_armed": is_auto_armed,
        "is_backup_configured": False,
        "marked_chat": "",
        "marked_at": None,
        "window_seen_open_at": None,
        "pending_skip_reason": "",
        "next_attempt_at": None,
        "last_skip_reason": "",
        "last_skip_at": None,
    }


def make_test_workspace_template_cache(
    repo_url: str,
    release_tag: TemplateReleaseTag,
    tmp_path: Path,
    concurrency_group: ConcurrencyGroup,
    prefetch_retry_waits_seconds: tuple[float, ...] = (),
) -> WorkspaceTemplateCache:
    """A template cache of ``repo_url`` at ``release_tag`` under ``tmp_path``, with no prefetch retries unless given."""
    return WorkspaceTemplateCache(
        repo_url=GitUrl(repo_url),
        release_tag=release_tag,
        cache_dir=tmp_path / "template-cache",
        concurrency_group=concurrency_group,
        prefetch_retry_waits_seconds=prefetch_retry_waits_seconds,
    )


def materialize_cached_release(
    cache: WorkspaceTemplateCache, clone_dir: Path, waits_out: list[str], stall_timeout_seconds: float = 30.0
) -> bool:
    """Ask ``cache`` for a clone of its own repo and release, as a create of it would; each wait appends to ``waits_out``."""
    return cache.materialize_clone(
        repo_url=str(cache.repo_url),
        ref=str(cache.release_tag),
        clone_dir=clone_dir,
        stall_timeout_seconds=stall_timeout_seconds,
        on_waiting=lambda: waits_out.append("waited"),
    )


FAKE_FORWARD_PORT: Final[int] = 8421

ForwardHandler = Callable[[httpx2.Request], httpx2.Response]


def answering_forward(*answers: httpx2.Response | Exception) -> tuple[list[httpx2.Request], ForwardHandler]:
    """A forward that answers each request with the next of ``answers`` (the last one repeats), and what it was sent."""
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        answer = answers[min(len(requests), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        # A fresh copy: a response's body stream is consumed by the client that reads it.
        return httpx2.Response(answer.status_code, headers=answer.headers, content=answer.content)

    return requests, handler


def make_fake_workspace_service_forward_route(handler: ForwardHandler) -> WorkspaceServiceForwardRoute:
    """The route to a workspace's services with ``handler`` standing in for the proxy."""
    return WorkspaceServiceForwardRoute(
        forward_port=FAKE_FORWARD_PORT,
        make_client=lambda: httpx2.Client(transport=httpx2.MockTransport(handler), follow_redirects=False),
    )


def workspace_status_response(
    operations: Sequence[WorkspaceOperation] | None = None,
    template_ref: str = "",
    # None leaves the field out, as a template from before the compatibility number does.
    compatibility: int | None = None,
    # Whether the workspace holds its own update settings, and so names the operation that says it does.
    is_holding_update_settings: bool = False,
    # How the workspace's initial data stands; None leaves the member out, as a template from before it does.
    initial_data: Mapping[str, object] | None = None,
) -> httpx2.Response:
    """A workspace's answer to its status route, naming ``operations`` (every one this app knows, by default)."""
    served = list(WorkspaceOperation) if operations is None else list(operations)
    document: dict[str, object] = {
        "schema": WORKSPACE_STATUS_SCHEMA,
        "template_ref": template_ref,
        "operations": [
            *(workspace_operation_name(operation) for operation in served),
            *([UPDATE_SETTINGS_OPERATION_NAME] if is_holding_update_settings else []),
        ],
    }
    if compatibility is not None:
        document["compatibility"] = compatibility
    if initial_data is not None:
        document["initial_data"] = dict(initial_data)
    return httpx2.Response(200, json=document)


def applied_initial_data_status() -> dict[str, object]:
    """The ``initial_data`` member of a workspace whose boot applied the document it was handed."""
    return {"state": "APPLIED", "detail": "", "applied_at": 1_790_000_000.0}


def workspace_backup_state_body(destination: str, setup_state: str) -> dict[str, object]:
    """A workspace's backup state as ``GET /api/workspace/backups`` answers it, with ``destination`` standing as
    ``setup_state`` says and nothing installed."""
    return {
        "destination": destination,
        "setup": {"state": setup_state, "detail": "", "started_at": None, "finished_at": None, "retry_at": None},
        "is_configured": False,
        "is_verification_enabled": False,
        "repository": "",
        "credentials_digest": "",
        "lease": None,
    }


def workspace_update_run_body(
    chat_agent_name: str, *, chat_id: str = "", started_at: float | None = None, is_chat_gone: bool = False
) -> dict[str, object]:
    """The run a workspace's update state shows under ``chat_agent_name``, with no verdict and no hold."""
    return {
        "started_at": started_at,
        "chat_agent_name": chat_agent_name,
        "chat_id": chat_id,
        "is_chat_gone": is_chat_gone,
        "started_by": None,
        "target_ref": "",
        "override_ref": "",
        "is_holding": False,
        "hold_detail": "",
        "verdict": None,
        "verdict_detail": "",
        "in_place_compatible_ref": "",
        "updated_to": "",
    }


def workspace_update_state_body(
    activity: str = "IDLE",
    *,
    run: Mapping[str, object] | None = None,
    run_record: Mapping[str, object] | None = None,
    last_start: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """A workspace's updates as ``GET /api/workspace/update`` answers them: nothing armed, no settings held, and
    ``run`` doing ``activity``."""
    return {
        "as_of": 1_795_000_000.0,
        "installed_version": "minds-v0.11.0",
        "settings": None,
        "channel_version": None,
        "activity": activity,
        "run": dict(run) if run is not None else None,
        "start_failure": None,
        "schedule": None,
        "needs_sign_in": False,
        "is_update_skipped": False,
        "will_self_arm": False,
        "is_backup_configured": False,
        "allowed_actions": [],
        "run_record": dict(run_record) if run_record is not None else None,
        "last_start": dict(last_start) if last_start is not None else None,
    }


def workspace_update_outcome_response(
    status_code: int, outcome: str, state: Mapping[str, object] | None = None, **fields: object
) -> httpx2.Response:
    """A start's or an arm's answer, with the workspace's updates as the request left them."""
    answer: dict[str, object] = {
        "outcome": outcome,
        "detail": "",
        "attempt_id": "",
        "state": dict(state) if state is not None else workspace_update_state_body(),
    }
    return httpx2.Response(status_code, json={**answer, **fields})


def workspace_update_cancelled_response() -> httpx2.Response:
    """A cancel's or a skip's answer that there was a schedule to cancel, with the workspace's updates as the
    request left them."""
    return httpx2.Response(200, json={"is_cancelled": True, "state": workspace_update_state_body()})


def too_new_workspace_status_response() -> httpx2.Response:
    """The status of a workspace whose compatibility number is one higher than this build knows."""
    return workspace_status_response(compatibility=SUPPORTED_WORKSPACE_COMPATIBILITY + 1)


def too_new_workspace_forward() -> tuple[list[httpx2.Request], ForwardHandler]:
    """A forward standing in for the shell of a workspace that is too new for this build, and what it was sent."""
    return routing_workspace_forward({}, status=too_new_workspace_status_response())


ForwardAnswer = httpx2.Response | Exception

# What a shell from before the workspace routes answers its status route with (minds-v0.7.0 on; an older one
# answers the workspace's page).
WORKSPACE_STATUS_NOT_FOUND: Final[httpx2.Response] = httpx2.Response(404, json={"detail": "Not found"})


def routing_workspace_forward(
    answers_by_route: Mapping[tuple[str, str], ForwardAnswer | Sequence[ForwardAnswer]],
    status: ForwardAnswer | None = None,
) -> tuple[list[httpx2.Request], ForwardHandler]:
    """A forward standing in for one workspace's shell, and every request it was sent.

    Its status route names every operation this app knows unless ``status`` says otherwise. Each
    ``(method, path)`` answers what ``answers_by_route`` holds for it (a sequence is answered in order, its
    last answer repeating), and any other route answers a 404, as a shell without it would.
    """
    requests: list[httpx2.Request] = []
    served_count_by_route: dict[tuple[str, str], int] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        route = (request.method, request.url.path)
        if route == ("GET", WORKSPACE_STATUS_PATH):
            answer: ForwardAnswer = status if status is not None else workspace_status_response()
        elif route in answers_by_route:
            held = answers_by_route[route]
            sequence = [held] if isinstance(held, (httpx2.Response, Exception)) else list(held)
            served_count = served_count_by_route.get(route, 0)
            served_count_by_route[route] = served_count + 1
            answer = sequence[min(served_count, len(sequence) - 1)]
        else:
            answer = WORKSPACE_STATUS_NOT_FOUND
        if isinstance(answer, Exception):
            raise answer
        # A fresh copy: a response's body stream is consumed by the client that reads it.
        return httpx2.Response(answer.status_code, headers=answer.headers, content=answer.content)

    return requests, handler


def make_fake_workspace_routes_client(handler: ForwardHandler) -> WorkspaceRoutesClient:
    """A client for a workspace's routes with ``handler`` standing in for the proxy."""
    return WorkspaceRoutesClient(route=make_fake_workspace_service_forward_route(handler))


def too_new_workspace_routes_client() -> tuple[list[httpx2.Request], WorkspaceRoutesClient]:
    """A client for the routes of a workspace that is too new for this build, and what its shell was sent."""
    requests, handler = too_new_workspace_forward()
    return requests, make_fake_workspace_routes_client(handler)


READ_BACKUP_STATE_ROUTE: Final[tuple[str, str]] = ("GET", "/api/workspace/backups")
WRITE_BACKUP_DESTINATION_ROUTE: Final[tuple[str, str]] = ("PUT", "/api/workspace/backups/destination")


def workspace_route_requests(requests: Sequence[httpx2.Request]) -> list[tuple[str, str]]:
    """The ``(method, path)`` of every request sent to a workspace's routes, the status reads left out."""
    return [(request.method, request.url.path) for request in requests if request.url.path != WORKSPACE_STATUS_PATH]


def make_fake_access_token(expires_at: datetime) -> str:
    """An access token whose one readable claim is its expiry, which is all the plugin's session store decodes."""
    payload = base64.urlsafe_b64encode(json.dumps({"exp": int(expires_at.timestamp())}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{payload}.sig"


def save_plugin_session(
    mngr_host_dir: Path, user_id: str, access_token: str, email: str = "alice@example.com"
) -> None:
    """Write an account's session to the plugin's session store, under the mngr host dir's active profile.

    The first call makes a profile active under ``mngr_host_dir``; a later one writes to that profile, which
    is how a test plays the plugin refreshing a token.
    """
    config_path = mngr_host_dir / "config.toml"
    if not config_path.exists():
        profile_id = uuid.uuid4().hex
        (mngr_host_dir / "profiles" / profile_id).mkdir(parents=True)
        config_path.write_text(f'profile = "{profile_id}"\n')
    ImbueCloudSessionStore(sessions_dir=get_sessions_dir(get_active_profile_dir(mngr_host_dir))).save(
        make_session_from_tokens(
            user_id=SuperTokensUserId(user_id),
            email=ImbueCloudAccount(email),
            display_name=None,
            access_token=access_token,
            refresh_token=None,
            profile_picture_url=None,
        )
    )


# An env on which a create may ask for its workspace's machine to run the doorway, and gets the gateway's
# package unless it does.
DOORWAY_OFFERING_CLIENT_ENV_CONFIG: Final[ClientEnvConfig] = ClientEnvConfig(
    connector_url=AnyUrl("https://connector.doorway.example"),
    litellm_proxy_url=AnyUrl("https://llm.doorway.example"),
    is_doorway_offered=True,
    is_doorway_on_by_default=False,
)

# An env on which a create runs its workspace's machine on the doorway unless it says otherwise.
DOORWAY_DEFAULT_CLIENT_ENV_CONFIG: Final[ClientEnvConfig] = ClientEnvConfig(
    connector_url=AnyUrl("https://connector.doorway.example"),
    litellm_proxy_url=AnyUrl("https://llm.doorway.example"),
    is_doorway_offered=True,
    is_doorway_on_by_default=True,
)


def forward_supervisor_holding_the_doorway_package(tmp_path: Path) -> LatchkeyForwardSupervisor:
    """The forward supervisor of an app that can install the doorway on a machine. Never started."""
    return LatchkeyForwardSupervisor(
        latchkey_directory=tmp_path / "forward-latchkey",
        doorway_package_directory=tmp_path / "doorway-package",
    )


PASSTHROUGH_REQUEST_HEADERS: Final[Mapping[str, str]] = {PASSTHROUGH_REQUEST_HEADER: "1"}


def passthrough_answer_json(response: TestResponse) -> dict[str, object]:
    return json.loads(response.get_data(as_text=True))


def assert_passthrough_own_answer(response: TestResponse, code: PassthroughErrorCode, status_code: int) -> None:
    """The answer is the pass-through's own: its status, its code, an error sentence, and no upstream mark."""
    assert response.status_code == status_code
    body = passthrough_answer_json(response)
    assert body["code"] == str(code)
    assert isinstance(body["error"], str) and body["error"]
    assert PASSTHROUGH_UPSTREAM_HEADER not in response.headers
