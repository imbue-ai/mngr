import base64
import errno
import hashlib
import json
import signal
import socket
import threading
import time
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import cast
from uuid import uuid4

import paramiko
import pytest
from loguru import logger
from paramiko.ssh_exception import NoValidConnectionsError
from pydantic import Field
from pydantic import JsonValue
from pydantic import PrivateAttr
from pydantic import SecretStr
from pyinfra.api.exceptions import ConnectError

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroupState
from imbue.concurrency_group.event_utils import ShutdownEvent
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.primitives import PositiveInt
from imbue.imbue_common.suspension import ClockReading
from imbue.imbue_common.suspension import read_clocks
from imbue.mngr.api.providers import _instance_cache
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import ProviderInstanceConfig
from imbue.mngr.config.loader import get_or_create_profile_dir
from imbue.mngr.errors import HostAuthenticationError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import HostNotFoundError
from imbue.mngr.errors import LocalFileDescriptorsExhaustedError
from imbue.mngr.errors import ProviderNotAuthorizedError
from imbue.mngr.errors import ProviderUnavailableError
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderBackendName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.utils.polling import wait_for
from imbue.mngr_forward.ssh_tunnel import RemoteSSHInfo
from imbue.mngr_forward.ssh_tunnel import SSHTunnelError
from imbue.mngr_forward.ssh_tunnel import SSHTunnelManager
from imbue.mngr_forward.ssh_tunnel import SSHTunnelPhase
from imbue.mngr_latchkey.additional_services import additional_service_registration_entries
from imbue.mngr_latchkey.cli import _run_gateway_health_check_loop
from imbue.mngr_latchkey.core import AGENT_SIDE_LATCHKEY_PORT
from imbue.mngr_latchkey.core import AGENT_SIDE_SIGNED_LISTENER_PORT
from imbue.mngr_latchkey.core import CONFIG_FILENAME
from imbue.mngr_latchkey.core import CREDENTIALS_STORE_FILENAME
from imbue.mngr_latchkey.core import ChromeImportOutcome
from imbue.mngr_latchkey.core import CodedLatchkeyFailure
from imbue.mngr_latchkey.core import CredentialStatus
from imbue.mngr_latchkey.core import EncryptedCredentialStore
from imbue.mngr_latchkey.core import GatewayOutputTail
from imbue.mngr_latchkey.core import HIDDEN_BUILTIN_SERVICES
from imbue.mngr_latchkey.core import LATCHKEY_CREDENTIAL_TYPE_OAUTH
from imbue.mngr_latchkey.core import LATCHKEY_MIN_VERSION
from imbue.mngr_latchkey.core import LATCHKEY_WITH_PREPARATION_FLAG
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyAuthListError
from imbue.mngr_latchkey.core import LatchkeyBinaryNotFoundError
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.core import LatchkeyErrorCode
from imbue.mngr_latchkey.core import LatchkeyJwtMintError
from imbue.mngr_latchkey.core import LatchkeyNotInitializedError
from imbue.mngr_latchkey.core import LatchkeyVersionError
from imbue.mngr_latchkey.core import MINDS_GOOGLE_OAUTH_CLIENT_ID
from imbue.mngr_latchkey.core import MINDS_GOOGLE_OAUTH_CLIENT_SECRET
from imbue.mngr_latchkey.core import MINDS_GOOGLE_OAUTH_SERVICES
from imbue.mngr_latchkey.core import MINDS_OAUTH_REDIRECT_URI
from imbue.mngr_latchkey.core import SIGN_IN_METHODS_BY_SERVICE
from imbue.mngr_latchkey.core import STUDIO_GITHUB_APP_CLIENT_ID
from imbue.mngr_latchkey.core import STUDIO_GITHUB_APP_CLIENT_SECRET
from imbue.mngr_latchkey.core import SignInMethod
from imbue.mngr_latchkey.core import UPSTREAM_DATA_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.core import _GATEWAY_OUTPUT_TAIL_MAX_LINES
from imbue.mngr_latchkey.core import _GATEWAY_OUTPUT_TAIL_MAX_LINE_CHARS
from imbue.mngr_latchkey.core import _REENCRYPT_TIMEOUT_SECONDS
from imbue.mngr_latchkey.core import _describe_port_bindability
from imbue.mngr_latchkey.core import _foreign_store_directory
from imbue.mngr_latchkey.core import _log_gateway_output_line
from imbue.mngr_latchkey.core import _terminate_and_diagnose_unbound_gateway
from imbue.mngr_latchkey.core import allocate_free_port
from imbue.mngr_latchkey.core import is_account_chosen_in_system_browser_login
from imbue.mngr_latchkey.core import is_mcp_oauth_service
from imbue.mngr_latchkey.core import merge_minds_latchkey_config
from imbue.mngr_latchkey.core import parse_coded_latchkey_failure
from imbue.mngr_latchkey.core import secrets_in_gateway_environment
from imbue.mngr_latchkey.core import summarize_latchkey_failure
from imbue.mngr_latchkey.core import write_custom_service_registration
from imbue.mngr_latchkey.custom_services import LoginFlow
from imbue.mngr_latchkey.custom_services import build_custom_service_registration
from imbue.mngr_latchkey.custom_services import custom_service_name
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.devices import DesktopDeviceIdentity
from imbue.mngr_latchkey.discovery import LatchkeyDestructionHandler
from imbue.mngr_latchkey.discovery import LatchkeyDiscoveryHandler
from imbue.mngr_latchkey.discovery import TRANSIENT_FAILURE_REPORT_THRESHOLD
from imbue.mngr_latchkey.discovery import _ContainerEndpoint
from imbue.mngr_latchkey.discovery import _GatewayRoute
from imbue.mngr_latchkey.discovery import _ObservedHostState
from imbue.mngr_latchkey.discovery import _RemoteWiringStep
from imbue.mngr_latchkey.discovery import _RouteStanding
from imbue.mngr_latchkey.discovery import _TransientFailureStreak
from imbue.mngr_latchkey.discovery import _TransientFailureStreakKey
from imbue.mngr_latchkey.discovery import _describe_connect_errors
from imbue.mngr_latchkey.discovery import _describe_provider
from imbue.mngr_latchkey.discovery import is_transient_remote_wiring_error
from imbue.mngr_latchkey.doorway_source import DEFAULT_DOORWAY_SOURCE
from imbue.mngr_latchkey.doorway_source import DoorwayChannel
from imbue.mngr_latchkey.doorway_source import DoorwayRepository
from imbue.mngr_latchkey.doorway_source import DoorwaySource
from imbue.mngr_latchkey.encryption_key import load_or_create_encryption_key
from imbue.mngr_latchkey.remote._machine import OUTCOME_MACHINE_NEWER_MARKER
from imbue.mngr_latchkey.remote._machine import REMOTE_COMMAND_NAME
from imbue.mngr_latchkey.remote._machine import _ANNOUNCE_DEVICE_SUBCOMMAND
from imbue.mngr_latchkey.remote._mirror import is_machine_pass_recorded_as_finished
from imbue.mngr_latchkey.remote._mirror import is_machine_recorded_as_keeping_gateway
from imbue.mngr_latchkey.remote._mirror import is_machine_recorded_as_newer
from imbue.mngr_latchkey.remote._mirror import machine_store_dir
from imbue.mngr_latchkey.remote.credentials import operations_named_by_machine
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.remote.doorway_owner import OUTCOME_DOORWAY_NOT_RUNNING_MARKER
from imbue.mngr_latchkey.remote.doorway_owner import OUTCOME_NO_DOORWAY_MARKER
from imbue.mngr_latchkey.remote.errors import DoorwayPackageError
from imbue.mngr_latchkey.remote.errors import DoorwayRepositoryNotReadError
from imbue.mngr_latchkey.remote.errors import MachineNewerError
from imbue.mngr_latchkey.remote.errors import RemoteGatewayError
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_PACKAGE_CONTENT
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_PACKAGE_VERSION
from imbue.mngr_latchkey.remote.mock_outer_host_test import OUTER_HOST_EXTRA_HOST
from imbue.mngr_latchkey.remote.mock_outer_host_test import ScriptedOuter
from imbue.mngr_latchkey.remote.mock_outer_host_test import doorway_owner_answer_stdout
from imbue.mngr_latchkey.remote.mock_outer_host_test import doorway_test_package_filename
from imbue.mngr_latchkey.remote.mock_outer_host_test import machine_command_document
from imbue.mngr_latchkey.remote.mock_outer_host_test import machine_command_lines
from imbue.mngr_latchkey.remote.mock_outer_host_test import scripted_outer
from imbue.mngr_latchkey.remote.mock_outer_host_test import write_doorway_package_directory
from imbue.mngr_latchkey.remote.provisioning import MachinePassOutcome
from imbue.mngr_latchkey.service_plugins import plugins_dir
from imbue.mngr_latchkey.store import admin_permissions_path
from imbue.mngr_latchkey.store import default_permissions_path
from imbue.mngr_latchkey.store import ensure_browser_log_path

_POLL_INTERVAL_SECONDS = 0.05

# Who the handlers under test are to the machines they connect to.
_DEVICE = DesktopDeviceIdentity(device_id=DesktopDeviceId("desktop-test"), hostname="test-laptop")
# The port the recording tunnel manager's "machine" assigns a dynamically-requested tunnel.
_ASSIGNED_DEVICE_PORT = 41988


@contextmanager
def _captured_log_records() -> Generator[list[tuple[str, str]], None, None]:
    """Collect every loguru record emitted inside the block as ``(level name, message)``."""
    captured: list[tuple[str, str]] = []
    sink_id = logger.add(lambda m: captured.append((m.record["level"].name, m.record["message"])), level=0)
    try:
        yield captured
    finally:
        logger.remove(sink_id)


def test_gateway_output_is_routed_through_loguru() -> None:
    """Gateway output lines are emitted as structured loguru events (not a raw file).

    This is what folds the gateway's otherwise-unstructured output into the
    supervisor's standard rotating, timestamped JSONL log.
    """
    with _captured_log_records() as captured:
        _log_gateway_output_line("hello from the gateway\n", is_stdout=True)

    assert ("DEBUG", "[latchkey gateway] hello from the gateway") in captured


def test_gateway_output_tail_keeps_routing_and_reports_the_last_lines_redacted() -> None:
    """The tail still logs every line at DEBUG, keeps only the newest ones, and redacts and truncates on render."""
    tail = GatewayOutputTail()
    secret = "listen-password-value"
    with _captured_log_records() as captured:
        for index in range(_GATEWAY_OUTPUT_TAIL_MAX_LINES + 5):
            tail.on_output(f"line {index}\n", is_stdout=True)
        tail.on_output(f"config: password={secret}\n", is_stdout=False)
        tail.on_output("x" * (_GATEWAY_OUTPUT_TAIL_MAX_LINE_CHARS + 50) + "\n", is_stdout=False)

    assert ("DEBUG", "[latchkey gateway] line 0") in captured
    rendered_lines = tail.render((secret, "")).split("\n")
    assert len(rendered_lines) == _GATEWAY_OUTPUT_TAIL_MAX_LINES
    assert "line 0" not in rendered_lines
    assert rendered_lines[-2] == "config: password=<redacted>"
    assert rendered_lines[-1] == "x" * _GATEWAY_OUTPUT_TAIL_MAX_LINE_CHARS + "...<truncated>"
    assert all(secret not in line for line in rendered_lines)


def test_gateway_output_tail_routes_each_line_where_it_is_told() -> None:
    """Whatever starts the doorway in the gateway's place sends its output to a log of its own."""
    routed: list[tuple[str, bool]] = []
    tail = GatewayOutputTail(log_line=lambda line, is_stdout: routed.append((line, is_stdout)))
    with _captured_log_records() as captured:
        tail.on_output("from the doorway\n", is_stdout=False)

    assert routed == [("from the doorway\n", False)]
    assert not any("from the doorway" in message for _level, message in captured)
    assert tail.render(()) == "from the doorway"


def test_describe_port_bindability_names_the_errno_of_a_held_port() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        held_port = holder.getsockname()[1]
        assert _describe_port_bindability("127.0.0.1", held_port) == "EADDRINUSE"


def test_describe_port_bindability_reports_a_released_port_as_free() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        released_port = probe.getsockname()[1]
    assert _describe_port_bindability("127.0.0.1", released_port) == "free"


def test_diagnosing_a_silent_gateway_still_starting_on_a_fresh_port(tmp_path: Path) -> None:
    """A gateway alive but unbound at the deadline is terminated and reported as still running on a fresh port."""
    port = allocate_free_port("127.0.0.1")
    events_log_path = tmp_path / "events.jsonl"
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        process = cg.run_process_in_background(command=["sleep", "30"], is_checked_by_group=False)
        tail = GatewayOutputTail()
        with _captured_log_records() as captured:
            error = _terminate_and_diagnose_unbound_gateway(
                process=process,
                output_tail=tail,
                host="127.0.0.1",
                port=port,
                is_reused_port=False,
                redacted_values=("secret",),
                events_log_path=events_log_path,
            )
        assert process.poll() is not None

    assert (
        f"(gateway still running at the deadline; port free after cleanup; fresh port); see {events_log_path}"
        in str(error)
    )
    assert (
        "WARNING",
        f"Latchkey gateway output before it failed to bind 127.0.0.1:{port}:\n<no output>",
    ) in captured


# The previous on-disk gateway-record tests went away when the record
# itself did -- gateway lifetime is now scoped to a single ``mngr
# latchkey forward`` subprocess. The cmdline-matcher / cross-process
# adoption / stale-record tests below are dropped for the same reason.


def test_start_gateway_requires_initialize(tmp_path: Path) -> None:
    manager = Latchkey(latchkey_directory=tmp_path)
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        with pytest.raises(LatchkeyNotInitializedError):
            manager.start_gateway(cg)


def test_plugin_data_dir_is_subdir_of_latchkey_directory(tmp_path: Path) -> None:
    """Plugin metadata always lives in ``<latchkey_directory>/mngr_latchkey/``."""
    manager = Latchkey(latchkey_directory=tmp_path)
    assert manager.plugin_data_dir == tmp_path / "mngr_latchkey"


def test_initialize_raises_when_binary_missing(tmp_path: Path) -> None:
    """``initialize`` is the first thing to touch the binary (via ``--version``).

    A missing binary surfaces immediately rather than waiting for the
    first ``ensure_gateway_started`` call.
    """
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(tmp_path / "definitely-does-not-exist"))
    with pytest.raises(LatchkeyBinaryNotFoundError):
        manager.initialize()


def test_start_gateway_raises_when_binary_disappears_after_initialize(tmp_path: Path) -> None:
    """``initialize`` succeeded but the binary was removed before spawn.

    The spawn-time binary-missing check inside ``start_gateway`` still
    fires; the version check at ``initialize`` is just an earlier line
    of defence.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    fake_binary.unlink()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        with pytest.raises(LatchkeyBinaryNotFoundError):
            manager.start_gateway(cg)


def _make_version_binary(tmp_path: Path, version_output: str, exit_code: int = 0) -> Path:
    """Build a stub ``latchkey`` that responds to ``--version``.

    Sufficient for the ``initialize`` version-gate tests: nothing else
    ``initialize`` does runs the binary.
    """
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        'if sys.argv[1] == "--version":\n'
        f"    print({version_output!r})\n"
        f"    sys.exit({exit_code})\n"
        'raise AssertionError(f"unexpected argv: {sys.argv[1:]!r}")\n'
    )
    script.chmod(0o755)
    return script


def test_initialize_accepts_exactly_minimum_version(tmp_path: Path) -> None:
    binary = _make_version_binary(tmp_path, version_output=LATCHKEY_MIN_VERSION)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    manager.initialize()


def test_initialize_accepts_newer_version(tmp_path: Path) -> None:
    binary = _make_version_binary(tmp_path, version_output="33.0.0")
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    manager.initialize()


def test_initialize_tolerates_leading_v_prefix(tmp_path: Path) -> None:
    """Some CLIs print ``v<version>`` rather than the bare semver string."""
    binary = _make_version_binary(tmp_path, version_output=f"v{LATCHKEY_MIN_VERSION}")
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    manager.initialize()


def test_initialize_rejects_older_version(tmp_path: Path) -> None:
    binary = _make_version_binary(tmp_path, version_output="2.7.5")
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    with pytest.raises(LatchkeyVersionError) as exc_info:
        manager.initialize()
    # The error message must surface both versions so the user knows what
    # they have and what they need.
    assert "2.7.5" in str(exc_info.value)
    assert LATCHKEY_MIN_VERSION in str(exc_info.value)


def test_initialize_raises_when_version_output_unparseable(tmp_path: Path) -> None:
    binary = _make_version_binary(tmp_path, version_output="this is not a version")
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    with pytest.raises(LatchkeyError) as exc_info:
        manager.initialize()
    # Not a LatchkeyVersionError -- this is parsing failure, distinct from
    # "too old".
    assert not isinstance(exc_info.value, LatchkeyVersionError)


def test_initialize_raises_when_version_command_exits_nonzero(tmp_path: Path) -> None:
    binary = _make_version_binary(tmp_path, version_output="broken", exit_code=1)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    with pytest.raises(LatchkeyError):
        manager.initialize()


def test_initialize_registers_additional_services_in_latchkey_config(tmp_path: Path) -> None:
    """``initialize`` registers the bundled additional services in latchkey's own config.json.

    The registration is what lets a gateway resolve a request to a custom
    service and inject its credentials, so it must be in place before anything
    runs the CLI against this directory.
    """
    binary = _make_version_binary(tmp_path, version_output=LATCHKEY_MIN_VERSION)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    manager.initialize()

    config = json.loads((tmp_path / CONFIG_FILENAME).read_text())
    assert config["registeredServices"] == additional_service_registration_entries()
    # ``claude-ai`` is the seed additional service, registered with its bundled
    # base API URL and its browser sign-in.
    assert config["registeredServices"]["claude-ai"]["baseApiUrl"] == "https://claude.ai/"
    assert config["registeredServices"]["claude-ai"]["loginFlow"]["name"] == "cookie-capture"


def test_initialize_preserves_a_users_own_latchkey_config(tmp_path: Path) -> None:
    """Registering minds' services leaves everything else latchkey wrote in place."""
    config_path = tmp_path / CONFIG_FILENAME
    config_path.write_text(
        json.dumps(
            {
                "browser": {"executablePath": "/usr/bin/chrome"},
                "registeredServices": {"my-gitlab": {"baseApiUrl": "https://gitlab.example.com/api/v4/"}},
            }
        )
    )
    binary = _make_version_binary(tmp_path, version_output=LATCHKEY_MIN_VERSION)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    manager.initialize()

    config = json.loads(config_path.read_text())
    assert config["browser"] == {"executablePath": "/usr/bin/chrome"}
    assert config["registeredServices"]["my-gitlab"] == {"baseApiUrl": "https://gitlab.example.com/api/v4/"}
    assert "claude-ai" in config["registeredServices"]


def _make_fake_latchkey_binary(tmp_path: Path) -> Path:
    """Build a shell script that imitates ``latchkey`` for gateway / ensure-browser / create-jwt.

    ``gateway`` binds a TCP socket on the host:port supplied via env vars
    and sleeps until terminated. ``ensure-browser`` exits immediately.
    ``gateway create-jwt`` emits a stable token that depends on the
    requested ``permissions_config_path`` -- enough for the manager to
    verify password-derivation and JWT-minting end to end without
    running a real Latchkey.
    """
    script = tmp_path / "latchkey"
    # signal.pause() blocks indefinitely until a signal arrives, letting the
    # script keep the port bound without busy-looping. SIGTERM triggers the
    # handler and exits cleanly. The binary is named "latchkey" (matching
    # the cmdline tag the manager checks against) and accepts "gateway" as
    # argv[1] so the full command looks like ``latchkey gateway``.
    # Listen backlog is large so repeated probe connects from the test don't
    # fill it up (we never explicitly ``accept`` here -- the kernel ACKs the
    # TCP handshake for queued connections, which is all the liveness probe
    # needs). SIGTERM triggers a clean exit; signal.pause blocks indefinitely.
    #
    # The ``ensure-browser`` short-circuit matters for leak detection: the
    # manager fires ``latchkey ensure-browser`` detached on first gateway
    # spawn and intentionally does not reap it. If that subprocess is still
    # in its Python startup when the session-level leak check scans under
    # CI load, it gets flagged as a leak and attributed to some unrelated
    # test. Exiting before any import keeps the process window tiny.
    #
    # ``gateway create-jwt`` is also handled here so the manager's
    # password-derivation and per-agent JWT-minting paths can be
    # exercised against this fake binary without a full Latchkey
    # install. The ``token`` we emit is just a deterministic function
    # of the requested file path -- it is not a real JWT, but it is
    # all the manager needs (it just hashes the password sentinel and
    # forwards the per-agent value to the agent).
    # ``--version`` is what ``Latchkey.initialize`` runs at startup to
    # gate on the minimum version; emit a string the version-parser is
    # happy with and that satisfies ``LATCHKEY_MIN_VERSION``.
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        'if sys.argv[1] == "--version":\n'
        f"    print('{LATCHKEY_MIN_VERSION}')\n"
        "    sys.exit(0)\n"
        'if sys.argv[1] == "ensure-browser":\n'
        "    sys.exit(0)\n"
        'if sys.argv[1:3] == ["gateway", "create-jwt"]:\n'
        "    args = [a for a in sys.argv[3:] if not a.startswith('--')]\n"
        "    print(f'fake-jwt-for:{args[0]}' if args else 'fake-jwt')\n"
        "    sys.exit(0)\n"
        # ``auth re-encrypt <destination> [service ...]`` writes a fake
        # filtered store as ``credentials.json.enc`` into the <destination>
        # directory, recording the requested services (and that stdin was
        # empty, i.e. the same key is reused). Enough to verify the manager
        # builds the right command and reads the result.
        'if sys.argv[1:3] == ["auth", "re-encrypt"]:\n'
        "    import json as _json, os as _os\n"
        "    destination = sys.argv[3]\n"
        "    rest = sys.argv[4:]\n"
        "    account = None\n"
        "    if '--account' in rest:\n"
        "        account = rest[rest.index('--account') + 1]\n"
        "        rest = rest[: rest.index('--account')]\n"
        "    services = rest[1:] if rest[:1] == ['--services'] else []\n"
        "    stdin_key = sys.stdin.read()\n"
        "    payload = {'services': services, 'account': account, 'reused_key': stdin_key == ''}\n"
        "    out = _os.path.join(destination, 'credentials.json.enc')\n"
        "    open(out, 'w').write(_json.dumps(payload))\n"
        "    sys.exit(0)\n"
        # ``auth import-chrome`` succeeds with latchkey's own summary unless a
        # marker sits in the latchkey directory: ``no-chrome`` makes it fail
        # the way a computer without Chrome does, ``chrome-unreadable`` the
        # way a Mac without Full Disk Access does (one coded JSON line).
        'if sys.argv[1:3] == ["auth", "import-chrome"]:\n'
        "    import json as _json, os as _os\n"
        "    directory = _os.environ['LATCHKEY_DIRECTORY']\n"
        "    if _os.path.exists(_os.path.join(directory, 'no-chrome')):\n"
        "        print('Error: Google Chrome is not installed in any of the standard locations.', file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    if _os.path.exists(_os.path.join(directory, 'chrome-unreadable')):\n"
        "        print(_json.dumps({'errorCode': 'CHROME_PROFILE_NOT_READABLE', 'errorMessage': "
        "'The Google Chrome profile at /Users/me/Chrome/Default could not be read: EPERM.'}), file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    print('Imported 12 cookie(s) and the localStorage of 2 origin(s) into ' + directory + '/browser_state.json.enc.')\n"
        "    print('  https://slack.com')\n"
        "    print('  https://github.com')\n"
        "    sys.exit(0)\n"
        "import os, socket, signal\n"
        'assert sys.argv[1] == "gateway"\n'
        "host = os.environ['LATCHKEY_GATEWAY_LISTEN_HOST']\n"
        "port = int(os.environ['LATCHKEY_GATEWAY_LISTEN_PORT'])\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "sock.bind((host, port))\n"
        "sock.listen(128)\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "signal.pause()\n"
    )
    script.chmod(0o755)
    return script


def _wait_for_listening(host: str, port: int, timeout: float = 5.0) -> bool:
    """Poll until something accepts TCP connections on host:port."""
    poll_event = threading.Event()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.1)
            try:
                sock.connect((host, port))
                return True
            except OSError:
                poll_event.wait(timeout=_POLL_INTERVAL_SECONDS)
    return False


def test_start_gateway_spawns_subprocess(tmp_path: Path) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        port = manager.start_gateway(cg)
        assert manager.is_gateway_running
        assert port > 0
        assert _wait_for_listening("127.0.0.1", port), "gateway did not start listening"

        # In-process idempotent: a second call is a no-op; the port
        # stays the same. Cross-process adoption was removed along
        # with the on-disk gateway record.
        assert manager.start_gateway(cg) == port

        # ``stop_gateway`` must run inside the CG so the long-running
        # gateway subprocess is gone before the CG waits for strands
        # to finish at ``__exit__``.
        manager.stop_gateway()


def test_start_gateway_materializes_deny_all_default_permissions(tmp_path: Path) -> None:
    """The default permissions file must exist with empty rules before the gateway starts.

    Latchkey treats a missing permissions file as ``allow all``, so we
    materialize a deny-all baseline up front. This file is what the
    gateway consults when an incoming request does not present a valid
    permissions-override JWT, so it must not be permissive.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    perms_path = default_permissions_path(manager.plugin_data_dir)
    assert not perms_path.exists()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        port = manager.start_gateway(cg)
        assert _wait_for_listening("127.0.0.1", port)
        assert perms_path.is_file()
        assert json.loads(perms_path.read_text()) == {"rules": []}
        manager.stop_gateway()


def test_start_gateway_drops_bundled_extensions(tmp_path: Path) -> None:
    """The gateway spawn step must materialize the bundled .mjs files under LATCHKEY_DIRECTORY/extensions/."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    extensions_dir = tmp_path / "extensions"
    extensions_dir.mkdir()
    stale_remote_proxy = extensions_dir / "desktop_gateway_proxy.mjs"
    stale_remote_proxy.write_text("// must not load on desktop\n")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        port = manager.start_gateway(cg)
        assert _wait_for_listening("127.0.0.1", port)
        mjs_files = sorted(p.name for p in extensions_dir.iterdir() if p.suffix == ".mjs")
        assert mjs_files == ["device_list.mjs", "minds_api_proxy.mjs", "permission_requests.mjs", "permissions.mjs"]
        assert not stale_remote_proxy.exists()
        # The destination files must be non-empty -- ``importlib.resources``
        # silently produces empty reads if the wheel does not actually
        # ship the .mjs payloads.
        for name in mjs_files:
            assert (extensions_dir / name).read_text().startswith("/**")
        # ``services.json`` ships alongside the .mjs files and must also
        # be materialized so the permissions extension can read it at
        # request time.
        services_json_path = extensions_dir / "services.json"
        assert services_json_path.is_file()
        services_catalog = json.loads(services_json_path.read_text())
        assert isinstance(services_catalog, dict) and len(services_catalog) > 0
        for service_name, entries in services_catalog.items():
            assert isinstance(service_name, str) and len(service_name) > 0
            # Each service maps to a list of scope entries (a service may
            # expose more than one detent scope).
            assert isinstance(entries, list) and len(entries) > 0
            for entry in entries:
                assert {"scope", "display_name", "permissions"} <= set(entry.keys())
                assert isinstance(entry["scope"], str) and len(entry["scope"]) > 0
                assert isinstance(entry["display_name"], str) and len(entry["display_name"]) > 0
                # The scope-level ``description`` carries detent's ``$comment``
                # summary. It is optional -- consumers must not depend on it --
                # so only assert its type when present.
                assert isinstance(entry.get("description", ""), str)
                # Each permission is an object whose ``name`` is required; the
                # ``description`` (detent's ``$comment``) is colocated with it
                # but optional.
                assert isinstance(entry["permissions"], list)
                for permission in entry["permissions"]:
                    assert isinstance(permission["name"], str) and len(permission["name"]) > 0
                    assert isinstance(permission.get("description", ""), str)
        # ``workspace_permissions.json`` (the shared minds-workspaces verb
        # catalog) ships alongside the .mjs files and must also be materialized
        # so ``permission_requests.mjs`` can read it at load time.
        workspace_permissions_path = extensions_dir / "workspace_permissions.json"
        assert workspace_permissions_path.is_file()
        workspace_permissions = json.loads(workspace_permissions_path.read_text())
        assert workspace_permissions["path_prefix"] == "/minds-api-proxy/api/v1/workspaces"
        assert isinstance(workspace_permissions["verbs"], list) and len(workspace_permissions["verbs"]) > 0
        manager.stop_gateway()


def test_merge_minds_latchkey_config_creates_config_when_absent() -> None:
    merged = json.loads(merge_minds_latchkey_config(None))
    assert merged["settings"]["hideBuiltinServices"] == list(HIDDEN_BUILTIN_SERVICES)
    assert "notion" in merged["settings"]["hideBuiltinServices"]
    # Every bundled additional service is registered with latchkey by this merge.
    assert merged["registeredServices"] == additional_service_registration_entries()


def test_merge_minds_latchkey_config_registers_claude_ai_with_its_browser_login() -> None:
    """claude.ai is registered with the cookie-capture sign-in latchkey runs for it."""
    merged = json.loads(merge_minds_latchkey_config(None))
    claude = merged["registeredServices"]["claude-ai"]
    assert claude["baseApiUrl"] == "https://claude.ai/"
    assert claude["loginUrl"] == "https://claude.ai/login"
    assert claude["loginFlow"] == {
        "name": "cookie-capture",
        "params": {"cookieKeys": ["sessionKey"], "cookieUrl": "https://claude.ai/"},
    }


def test_merge_minds_latchkey_config_preserves_other_settings_and_keys() -> None:
    existing = json.dumps(
        {
            "version": 3,
            "settings": {"someOtherSetting": True, "hideBuiltinServices": ["already-hidden"]},
            "registeredServices": {"my-gitlab": {"baseApiUrl": "https://gitlab.example.com/api/v4/"}},
        }
    )
    merged = json.loads(merge_minds_latchkey_config(existing))
    # Unrelated top-level keys and unrelated settings are preserved verbatim.
    assert merged["version"] == 3
    assert merged["settings"]["someOtherSetting"] is True
    # Existing hidden entries are kept (in order) and the new ones appended.
    assert merged["settings"]["hideBuiltinServices"] == ["already-hidden", "notion", "google-chat"]
    # A service the user registered themselves survives alongside minds' own.
    assert merged["registeredServices"]["my-gitlab"] == {"baseApiUrl": "https://gitlab.example.com/api/v4/"}
    assert "claude-ai" in merged["registeredServices"]


def test_merge_minds_latchkey_config_rewrites_a_stale_registration() -> None:
    """An install carrying an older definition of a minds service is updated, not left alone."""
    existing = json.dumps({"registeredServices": {"claude-ai": {"baseApiUrl": "https://claude.ai/"}}})
    merged = json.loads(merge_minds_latchkey_config(existing))
    # The browser sign-in the older definition lacked is now present.
    assert merged["registeredServices"]["claude-ai"]["loginFlow"]["name"] == "cookie-capture"


def test_merge_minds_latchkey_config_is_idempotent() -> None:
    once = merge_minds_latchkey_config(None)
    twice = merge_minds_latchkey_config(once)
    assert json.loads(once) == json.loads(twice)
    # Applying it again does not duplicate the hidden entry.
    assert json.loads(twice)["settings"]["hideBuiltinServices"] == list(HIDDEN_BUILTIN_SERVICES)


def test_merge_minds_latchkey_config_rejects_invalid_json() -> None:
    with pytest.raises(LatchkeyError, match="not valid JSON"):
        merge_minds_latchkey_config("{not json")


def test_merge_minds_latchkey_config_rejects_non_object_json() -> None:
    with pytest.raises(LatchkeyError, match="must be a JSON object"):
        merge_minds_latchkey_config("[1, 2, 3]")


def test_start_gateway_hides_builtin_services_in_config(tmp_path: Path) -> None:
    """The gateway spawn step must merge minds' config.json state in again.

    ``initialize`` already wrote it; re-applying at spawn is what keeps a
    directory current when the bundled definitions change under a long-lived
    latchkey directory.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    config_path = tmp_path / CONFIG_FILENAME
    config_path.unlink()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        port = manager.start_gateway(cg)
        assert _wait_for_listening("127.0.0.1", port)
        assert config_path.is_file()
        config = json.loads(config_path.read_text())
        assert "notion" in config["settings"]["hideBuiltinServices"]
        assert "claude-ai" in config["registeredServices"]
        manager.stop_gateway()


def test_start_gateway_preserves_existing_config_when_hiding_services(tmp_path: Path) -> None:
    """Spawning the gateway must not clobber pre-existing latchkey config content."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    config_path = tmp_path / CONFIG_FILENAME
    config_path.write_text(json.dumps({"settings": {"theme": "dark"}, "accounts": {"slack": {}}}))
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        port = manager.start_gateway(cg)
        assert _wait_for_listening("127.0.0.1", port)
        config = json.loads(config_path.read_text())
        assert config["settings"]["theme"] == "dark"
        assert config["accounts"] == {"slack": {}}
        assert "notion" in config["settings"]["hideBuiltinServices"]
        manager.stop_gateway()


def test_start_gateway_overwrites_existing_extensions(tmp_path: Path) -> None:
    """Stale extension content from a prior install must be overwritten on every spawn."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    extensions_dir = tmp_path / "extensions"
    extensions_dir.mkdir(parents=True, exist_ok=True)
    stale_file = extensions_dir / "permissions.mjs"
    stale_file.write_text("// stale\n")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        port = manager.start_gateway(cg)
        assert _wait_for_listening("127.0.0.1", port)
        assert stale_file.read_text() != "// stale\n"
        manager.stop_gateway()


def test_create_admin_permissions_jwt_materializes_admin_file(tmp_path: Path) -> None:
    """Calling ``create_admin_permissions_jwt`` materializes the admin file with wildcard rules."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    admin_path = admin_permissions_path(manager.plugin_data_dir)
    assert not admin_path.exists()
    jwt = manager.create_admin_permissions_jwt()
    assert jwt == f"fake-jwt-for:{admin_path}"
    on_disk = json.loads(admin_path.read_text())
    assert on_disk == {"rules": [{"any": ["any"]}]}


def test_create_admin_permissions_jwt_caches_token(tmp_path: Path) -> None:
    """Repeated calls return the cached JWT without re-shelling out."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    first = manager.create_admin_permissions_jwt()
    # Replace the fake binary's create-jwt output mid-run so a second
    # shell-out would be observable; the cache must absorb the call.
    fake_binary.write_text(fake_binary.read_text().replace("fake-jwt-for:", "DIFFERENT:"))
    second = manager.create_admin_permissions_jwt()
    assert first == second


def test_create_admin_permissions_jwt_preserves_existing_admin_file(tmp_path: Path) -> None:
    """A pre-existing admin permissions file is not overwritten -- the user's edits survive."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    admin_path = admin_permissions_path(manager.plugin_data_dir)
    admin_path.parent.mkdir(parents=True, exist_ok=True)
    custom = '{"rules": [{"custom-scope": ["custom-perm"]}]}'
    admin_path.write_text(custom)
    manager.create_admin_permissions_jwt()
    assert admin_path.read_text() == custom


def test_start_gateway_sets_extension_permissions_root_env_var(tmp_path: Path) -> None:
    """The spawned gateway must see LATCHKEY_EXTENSION_PERMISSIONS_ROOT pointing at the plugin data dir."""
    script = tmp_path / "latchkey"
    env_dump_path = tmp_path / "env_dump"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, socket, signal, sys\n"
        'if sys.argv[1] == "--version":\n'
        f"    print('{LATCHKEY_MIN_VERSION}')\n"
        "    sys.exit(0)\n"
        'if sys.argv[1] == "ensure-browser":\n'
        "    sys.exit(0)\n"
        'if sys.argv[1:3] == ["gateway", "create-jwt"]:\n'
        "    print('fake-jwt')\n"
        "    sys.exit(0)\n"
        "with open(" + repr(str(env_dump_path)) + ", 'w') as fh:\n"
        "    fh.write(os.environ.get('LATCHKEY_EXTENSION_PERMISSIONS_ROOT', ''))\n"
        "host = os.environ['LATCHKEY_GATEWAY_LISTEN_HOST']\n"
        "port = int(os.environ['LATCHKEY_GATEWAY_LISTEN_PORT'])\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "sock.bind((host, port))\n"
        "sock.listen(128)\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "signal.pause()\n"
    )
    script.chmod(0o755)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    manager.initialize()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        port = manager.start_gateway(cg)
        assert _wait_for_listening("127.0.0.1", port)
        # The child process writes the env value to env_dump_path as
        # one of its first acts; poll briefly for the file.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not env_dump_path.is_file():
            threading.Event().wait(timeout=_POLL_INTERVAL_SECONDS)
        assert env_dump_path.is_file()
        assert env_dump_path.read_text() == str(manager.plugin_data_dir)
        manager.stop_gateway()


def test_start_gateway_preserves_existing_default_permissions_file(tmp_path: Path) -> None:
    """An existing default permissions file must not be overwritten on spawn."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    perms_path = default_permissions_path(manager.plugin_data_dir)
    perms_path.parent.mkdir(parents=True, exist_ok=True)
    existing = '{"rules": [{"some-scope": ["any"]}]}'
    perms_path.write_text(existing)
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        port = manager.start_gateway(cg)
        assert _wait_for_listening("127.0.0.1", port)
        assert perms_path.read_text() == existing
        manager.stop_gateway()


def test_concurrent_start_gateway_spawns_at_most_one_subprocess(tmp_path: Path) -> None:
    """Two threads racing through ``start_gateway`` must not both spawn.

    Without the spawn lock, both callers would observe the in-memory
    "not running" flag, both would proceed to spawn a real
    subprocess, and the second write would leak the loser's process.
    We detect that by counting how many ``latchkey`` invocations
    reached the binary across many concurrent callers.
    """
    invocation_counter = tmp_path / "gateway_invocations"
    script = tmp_path / "latchkey"
    # The fake binary records every invocation that hits the
    # ``gateway`` subcommand (not ``ensure-browser`` / ``create-jwt``,
    # which are unrelated bookkeeping) and then sleeps briefly before
    # binding its port. The artificial delay widens the race window
    # so the test reliably catches a regression to the no-lock
    # behaviour.
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, socket, signal, sys, time\n"
        'if sys.argv[1] == "--version":\n'
        f"    print('{LATCHKEY_MIN_VERSION}')\n"
        "    sys.exit(0)\n"
        'if sys.argv[1] == "ensure-browser":\n'
        "    sys.exit(0)\n"
        'if sys.argv[1:3] == ["gateway", "create-jwt"]:\n'
        "    args = [a for a in sys.argv[3:] if not a.startswith('--')]\n"
        "    print(f'fake-jwt-for:{args[0]}')\n"
        "    sys.exit(0)\n"
        'assert sys.argv[1] == "gateway"\n'
        f"open({str(invocation_counter)!r}, 'a').write(f'{{os.getpid()}}\\n')\n"
        "time.sleep(0.5)\n"
        "host = os.environ['LATCHKEY_GATEWAY_LISTEN_HOST']\n"
        "port = int(os.environ['LATCHKEY_GATEWAY_LISTEN_PORT'])\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "sock.bind((host, port))\n"
        "sock.listen(128)\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "signal.pause()\n"
    )
    script.chmod(0o755)

    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    manager.initialize()

    barrier = threading.Barrier(8)
    observed_ports: list[int] = []
    observed_lock = threading.Lock()

    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:

        def worker() -> None:
            # Sync all workers so they all attempt the spawn at roughly
            # the same instant. This maximises the chance of catching a
            # regression to the no-lock behaviour.
            barrier.wait()
            port = manager.start_gateway(cg)
            with observed_lock:
                observed_ports.append(port)

        threads = [threading.Thread(target=worker, name=f"spawn-race-{i}") for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
        # All callers must agree on a single gateway port.
        assert len(set(observed_ports)) == 1, observed_ports
        # And the fake binary must have been invoked exactly once for
        # the ``gateway`` subcommand. (``ensure-browser`` and
        # ``create-jwt`` invocations are short-circuited above and do
        # not write to this file.)
        assert invocation_counter.is_file()
        invocations = invocation_counter.read_text().splitlines()
        assert len(invocations) == 1, f"expected one gateway spawn, got {invocations}"
        manager.stop_gateway()


def test_stop_gateway_clears_in_memory_state(tmp_path: Path) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        port = manager.start_gateway(cg)
        assert manager.is_gateway_running
        assert _wait_for_listening("127.0.0.1", port)

        manager.stop_gateway()
        assert not manager.is_gateway_running
        # Idempotent no-op so the CG has nothing left to wait for when it exits.
        manager.stop_gateway()


def test_is_gateway_running_reflects_subprocess_liveness(tmp_path: Path) -> None:
    """``is_gateway_running`` must track actual subprocess liveness, not just a tracked record.

    A gateway whose subprocess exited unexpectedly (a crash, with no
    ``stop_gateway`` to clear the record) must read as not-running so the
    supervisor's gateway health check knows to respawn it.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        port = manager.start_gateway(cg)
        assert manager.is_gateway_running
        assert _wait_for_listening("127.0.0.1", port)

        # Simulate an unexpected gateway death: kill the subprocess directly,
        # leaving the tracked record in place (unlike ``stop_gateway``).
        running = manager._running_gateway
        assert running is not None
        running.process.terminate()

        assert not manager.is_gateway_running
        manager.stop_gateway()


def test_start_gateway_respawns_dead_gateway_on_same_port(tmp_path: Path) -> None:
    """A crashed gateway is respawned on its original port so agent reverse tunnels stay valid."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        original_port = manager.start_gateway(cg)
        assert _wait_for_listening("127.0.0.1", original_port)
        running_before = manager._running_gateway
        assert running_before is not None
        first_process = running_before.process

        # Kill the subprocess to simulate a crash, then re-ensure the gateway.
        first_process.terminate()
        assert not manager.is_gateway_running

        with _captured_log_records() as captured:
            respawned_port = manager.start_gateway(cg)
        assert respawned_port == original_port
        assert manager.is_gateway_running
        assert (
            "INFO",
            f"Respawning shared Latchkey gateway on its previous port 127.0.0.1:{original_port} "
            "(last running gateway exit code 0; 0 consecutive failed spawn(s) before this attempt)",
        ) in captured
        assert any(
            level == "INFO" and message.startswith(f"Latchkey gateway bound 127.0.0.1:{original_port} ")
            for level, message in captured
        )
        running_after = manager._running_gateway
        assert running_after is not None
        assert running_after.process is not first_process
        assert _wait_for_listening("127.0.0.1", respawned_port)
        manager.stop_gateway()


def test_gateway_health_check_loop_respawns_dead_gateway(tmp_path: Path) -> None:
    """The supervisor's gateway health-check loop respawns a crashed gateway on its original port."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        original_port = manager.start_gateway(cg)
        assert _wait_for_listening("127.0.0.1", original_port)

        # Run the health-check loop in the background on a fast cadence.
        shutdown_event = threading.Event()
        loop_thread = threading.Thread(
            target=_run_gateway_health_check_loop,
            args=(shutdown_event, manager, cg, 0.05),
            name="test-gateway-health-check",
            daemon=True,
        )
        loop_thread.start()
        try:
            # Simulate a crash: kill the subprocess, leaving the tracked record in place.
            running = manager._running_gateway
            assert running is not None
            running.process.terminate()

            # The loop must notice and respawn the gateway on the same port.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not manager.is_gateway_running:
                threading.Event().wait(timeout=_POLL_INTERVAL_SECONDS)
            assert manager.is_gateway_running
            assert _wait_for_listening("127.0.0.1", original_port)
        finally:
            shutdown_event.set()
            loop_thread.join(timeout=5.0)
        assert not loop_thread.is_alive()
        manager.stop_gateway()


def test_stop_gateway_is_no_op_when_not_running(tmp_path: Path) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    manager.stop_gateway()


def test_derive_gateway_password_returns_sha256_of_sentinel_jwt(tmp_path: Path) -> None:
    """The password is the SHA-256 hex of the sentinel-path JWT."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()

    # The fake binary emits ``fake-jwt-for:<path>``; we don't care
    # about the exact path here, only that we got a stable hex digest
    # of it.
    password = manager.derive_gateway_password()
    # SHA-256 hex digest is 64 hex characters.
    assert len(password) == 64
    # Must parse as hexadecimal -- raises ValueError otherwise.
    int(password, 16)

    # Cached: a second call returns the same value without re-running.
    assert manager.derive_gateway_password() == password
    # And the digest matches what we'd get by hashing the JWT directly.
    expected = hashlib.sha256(b"fake-jwt-for:/__minds_gateway_password__/sentinel").hexdigest()
    assert expected == password


def test_derive_gateway_password_propagates_failure(tmp_path: Path) -> None:
    """A failed ``gateway create-jwt`` must surface as ``LatchkeyJwtMintError``."""
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        'if sys.argv[1] == "--version":\n'
        f"    print('{LATCHKEY_MIN_VERSION}')\n"
        "    sys.exit(0)\n"
        "sys.stderr.write('No encryption key available.\\n')\n"
        "sys.exit(1)\n"
    )
    script.chmod(0o755)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    manager.initialize()
    with pytest.raises(LatchkeyJwtMintError):
        manager.derive_gateway_password()


def test_export_credentials_subset_passes_sorted_services_and_reuses_key(tmp_path: Path) -> None:
    """The filtered export lists the services (sorted) and reuses the key (empty stdin)."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    destination = tmp_path / "subset"
    destination.mkdir()

    manager.export_credentials_subset(destination, {"slack", "github", "discord"})

    payload = json.loads((destination / "credentials.json.enc").read_text())
    # Sorted for a deterministic command line.
    assert payload["services"] == ["discord", "github", "slack"]
    # No account filter unless one is asked for.
    assert payload["account"] is None
    # Empty stdin (DEVNULL) means the same encryption key is reused.
    assert payload["reused_key"] is True


def test_export_credentials_subset_narrows_to_one_account_when_asked(tmp_path: Path) -> None:
    """``account`` scopes the bundle to one account of the selected services (``--account``)."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    destination = tmp_path / "subset"
    destination.mkdir()

    manager.export_credentials_subset(destination, {"slack"}, account="me@example.com")

    payload = json.loads((destination / "credentials.json.enc").read_text())
    assert payload["services"] == ["slack"]
    assert payload["account"] == "me@example.com"


def test_export_credentials_subset_rejects_empty_service_set(tmp_path: Path) -> None:
    """``--services`` requires at least one service, so an empty set is refused."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    destination = tmp_path / "subset.json.enc"

    with pytest.raises(LatchkeyError, match="at least one service"):
        manager.export_credentials_subset(destination, frozenset())
    # Nothing was written: we never invoked the binary.
    assert not destination.exists()


def test_export_credentials_subset_raises_on_failure(tmp_path: Path) -> None:
    """A non-zero ``auth re-encrypt`` exit must surface as ``LatchkeyError``."""
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        'if sys.argv[1] == "--version":\n'
        f"    print('{LATCHKEY_MIN_VERSION}')\n"
        "    sys.exit(0)\n"
        "sys.stderr.write('boom\\n')\n"
        "sys.exit(1)\n"
    )
    script.chmod(0o755)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    manager.initialize()
    with pytest.raises(LatchkeyError, match="re-encrypt") as exc_info:
        manager.export_credentials_subset(tmp_path / "out.enc", {"slack"})
    message = str(exc_info.value)
    assert "exited 1 " in message
    assert "timed_out=False, " in message
    assert "services=1, has_destination_key=False, has_account=False" in message
    assert message.endswith(": boom")


def test_export_credentials_subset_failure_tells_an_outside_kill_from_a_timeout(tmp_path: Path) -> None:
    """A child SIGTERMed by something other than our timeout reports ``timed_out=False`` and its short run time.

    The exit code alone (-15) is the same for both, so the message must carry
    what separates them -- and must never name the services or the account.
    """
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, signal, sys\n"
        'if sys.argv[1] == "--version":\n'
        f"    print('{LATCHKEY_MIN_VERSION}')\n"
        "    sys.exit(0)\n"
        "os.kill(os.getpid(), signal.SIGTERM)\n"
    )
    script.chmod(0o755)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    manager.initialize()
    with pytest.raises(LatchkeyError) as exc_info:
        manager.export_credentials_subset(
            tmp_path / "out.enc",
            {"slack", "github"},
            destination_key=SecretStr("synthetic-destination-key"),
            account="user@example.com",
        )
    message = str(exc_info.value)
    assert f"exited {-signal.SIGTERM} " in message
    assert "timed_out=False, " in message
    assert f"of {_REENCRYPT_TIMEOUT_SECONDS:.0f}s timeout" in message
    assert "services=2, has_destination_key=True, has_account=True" in message
    assert "slack" not in message
    assert "user@example.com" not in message


def test_create_permissions_override_jwt_returns_stripped_stdout(tmp_path: Path) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()

    permissions_path = tmp_path / "agents" / str(AgentId()) / "latchkey_permissions.json"
    jwt = manager.create_permissions_override_jwt(permissions_path)
    assert jwt == f"fake-jwt-for:{permissions_path}"


def test_create_permissions_override_jwt_propagates_failure(tmp_path: Path) -> None:
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        'if sys.argv[1] == "--version":\n'
        f"    print('{LATCHKEY_MIN_VERSION}')\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    script.chmod(0o755)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    manager.initialize()
    with pytest.raises(LatchkeyJwtMintError):
        manager.create_permissions_override_jwt(tmp_path / "perms.json")


def test_create_permissions_override_jwt_clears_latchkey_gateway_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI refuses ``gateway create-jwt`` when ``LATCHKEY_GATEWAY`` is set.

    The desktop client must scrub the env var from any process it
    spawns for create-jwt so the command works regardless of how the
    user's shell is configured.
    """
    monkeypatch.setenv("LATCHKEY_GATEWAY", "http://127.0.0.1:1989")
    report_path = tmp_path / "report"
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        'if sys.argv[1] == "--version":\n'
        f"    print('{LATCHKEY_MIN_VERSION}')\n"
        "    sys.exit(0)\n"
        f"open({str(report_path)!r}, 'w').write(os.environ.get('LATCHKEY_GATEWAY', '<unset>'))\n"
        "print('jwt')\n"
    )
    script.chmod(0o755)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    manager.initialize()
    manager.create_permissions_override_jwt(tmp_path / "perms.json")
    assert report_path.read_text() == "<unset>"


def test_start_gateway_passes_password_and_uninjected_forwarding_to_subprocess(tmp_path: Path) -> None:
    """The spawned gateway gets the derived listen password, and forwards requests it injects nothing into."""
    report_path = tmp_path / "gateway_env_report"
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, socket, signal, sys\n"
        'if sys.argv[1] == "--version":\n'
        f"    print('{LATCHKEY_MIN_VERSION}')\n"
        "    sys.exit(0)\n"
        'if sys.argv[1] == "ensure-browser":\n'
        "    sys.exit(0)\n"
        'if sys.argv[1:3] == ["gateway", "create-jwt"]:\n'
        "    args = [a for a in sys.argv[3:] if not a.startswith('--')]\n"
        "    print(f'fake-jwt-for:{args[0]}')\n"
        "    sys.exit(0)\n"
        'assert sys.argv[1] == "gateway"\n'
        "host = os.environ['LATCHKEY_GATEWAY_LISTEN_HOST']\n"
        "port = int(os.environ['LATCHKEY_GATEWAY_LISTEN_PORT'])\n"
        "names = ('LATCHKEY_GATEWAY_LISTEN_PASSWORD', 'LATCHKEY_PASSTHROUGH_UNKNOWN')\n"
        "report = '\\n'.join(os.environ.get(name, '<unset>') for name in names)\n"
        f"open({str(report_path)!r} + '.tmp', 'w').write(report)\n"
        f"os.replace({str(report_path)!r} + '.tmp', {str(report_path)!r})\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "sock.bind((host, port))\n"
        "sock.listen(128)\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "signal.pause()\n"
    )
    script.chmod(0o755)

    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    manager.initialize()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        port = manager.start_gateway(cg)
        assert _wait_for_listening("127.0.0.1", port)
        # Wait for the report file to be written.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not report_path.is_file():
            threading.Event().wait(timeout=_POLL_INTERVAL_SECONDS)
        assert report_path.is_file()
        # Latchkey reads any non-empty value of the second variable as "on".
        assert report_path.read_text().split("\n") == [manager.derive_gateway_password(), "1"]
        manager.stop_gateway()


def test_discovery_handler_spawns_shared_gateway_for_every_provider(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Every provider triggers the shared gateway to start; a second call is a no-op."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = SSHTunnelManager()
    # The CG owns the gateway subprocess: it must see the gateway
    # already-stopped before its ``__exit__`` runs, otherwise the CG
    # will time out waiting for the long-running gateway to exit
    # naturally. We call ``stop_gateway`` + ``tunnel_manager.cleanup()``
    # inside the ``with`` block.
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        try:
            handler = LatchkeyDiscoveryHandler(
                latchkey=manager,
                tunnel_manager=tunnel_manager,
                concurrency_group=cg,
                mngr_ctx=temp_mngr_ctx,
                device=_DEVICE,
            )
            for provider_name in ("local", "docker", "lima", "vultr", "modal"):
                # ssh_info=None is fine here -- it keeps the test off the SSH path.
                handler(AgentId(), HostId(), None, provider_name, HostState.RUNNING)
            assert manager.is_gateway_running
            # Same shared gateway across all five callbacks; ensure it actually came up.
            # ``start_gateway`` is idempotent and returns the bound port even
            # when the gateway is already running, so the test can use it as
            # the supported way to read the live port.
            assert _wait_for_listening("127.0.0.1", manager.start_gateway(cg))
        finally:
            manager.stop_gateway()
            tunnel_manager.cleanup()


def _instance_tag(agent_id: AgentId, host_id: HostId) -> str:
    """The instance key string (reverse-tunnel tag / pending key) for one agent instance.

    Deliberately not ``AgentInstanceKey.build``: the tests spell out the
    serialized ``<agent_id>@<host_id>`` form independently of the production
    helper.
    """
    return f"{agent_id}@{host_id}"


class _RecordingTunnelManager(SSHTunnelManager):
    """SSHTunnelManager that records setup/remove calls instead of doing SSH."""

    _calls: list[tuple[RemoteSSHInfo, int, int, str | None]] = PrivateAttr(default_factory=list)
    _removed_agent_ids: list[str] = PrivateAttr(default_factory=list)
    _removed_endpoints: list[tuple[RemoteSSHInfo, int]] = PrivateAttr(default_factory=list)

    def setup_reverse_tunnel(
        self,
        ssh_info: RemoteSSHInfo,
        local_port: int,
        remote_port: int = 0,
        agent_id: str | None = None,
    ) -> int:
        self._calls.append((ssh_info, local_port, remote_port, agent_id))
        return remote_port if remote_port != 0 else _ASSIGNED_DEVICE_PORT

    def remove_reverse_tunnels_for_agent(self, agent_id: str) -> int:
        self._removed_agent_ids.append(agent_id)
        return 0

    def remove_reverse_tunnel(self, ssh_info: RemoteSSHInfo, local_port: int) -> bool:
        self._removed_endpoints.append((ssh_info, local_port))
        return False


class _ConfigurableFailureTunnelManager(_RecordingTunnelManager):
    """Recording tunnel manager whose setups raise whatever error the test sets, and succeed otherwise."""

    _error_to_raise: BaseException | None = PrivateAttr(default=None)

    def setup_reverse_tunnel(
        self,
        ssh_info: RemoteSSHInfo,
        local_port: int,
        remote_port: int = 0,
        agent_id: str | None = None,
    ) -> int:
        if self._error_to_raise is not None:
            raise self._error_to_raise
        return super().setup_reverse_tunnel(ssh_info, local_port, remote_port, agent_id)


def test_discovery_handler_sets_up_reverse_tunnel_when_ssh_info_given(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _RecordingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    # The ``local`` provider has no outer host, so the handler falls back to the
    # desktop-side reverse tunnel (rather than the VPS-resident gateway path).
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=22, key_path=tmp_path / "k")
    # The handler dispatches tunnel setup onto a CG worker thread, so
    # exit the CG (joining its threads) before asserting on the
    # recording tunnel manager's calls -- otherwise the assertion races
    # the worker. ``stop_gateway`` must run before the CG exits so the
    # long-running gateway subprocess isn't a strand the CG times out on.
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler(agent_id, host_id, ssh_info, "local", HostState.RUNNING)

        assert manager.is_gateway_running
        # ``start_gateway`` is idempotent and returns the bound port even
        # when the gateway is already running, so the test can use it as
        # the supported way to read the live port.
        host_side_port = manager.start_gateway(cg)

        # Tunnel setup runs on a CG worker thread (now behind a provider-lookup
        # that resolves the local provider has no outer host), so poll until it
        # records before asserting rather than racing the worker.
        _poll_event = threading.Event()
        _deadline = time.monotonic() + 5.0
        while time.monotonic() < _deadline and not tunnel_manager._calls:
            _poll_event.wait(timeout=_POLL_INTERVAL_SECONDS)

        # Exactly one reverse tunnel, bridging the dynamic host-side gateway port
        # to the fixed agent-side port on the container's loopback. The tunnel
        # must also be tagged with the owning agent instance, so the destruction
        # handler can find and tear it down via remove_reverse_tunnels_for_agent;
        # without that tag the original CPU leak would re-surface.
        assert tunnel_manager._calls == [
            (ssh_info, host_side_port, AGENT_SIDE_LATCHKEY_PORT, _instance_tag(agent_id, host_id))
        ]

        manager.stop_gateway()


def test_discovery_handler_skips_reverse_tunnel_when_ssh_info_missing(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Agents discovered without SSH info skip reverse-tunnel setup.

    Without an SSH route the handler cannot forward the host-side gateway
    into the agent, so it just ensures the gateway is up and returns.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _RecordingTunnelManager()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler(AgentId(), HostId(), None, "local", HostState.RUNNING)

        assert manager.is_gateway_running
        assert tunnel_manager._calls == []
        manager.stop_gateway()


def test_discovery_handler_swallows_gateway_errors(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """A missing binary must not crash the discovery callback -- just log a warning."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    # Remove the binary so the discovery handler's call to
    # ``start_gateway`` fails with ``LatchkeyBinaryNotFoundError`` at
    # spawn time, exercising the handler's swallow-and-warn path.
    fake_binary.unlink()
    tunnel_manager = _RecordingTunnelManager()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler(AgentId(), HostId(), None, "local", HostState.RUNNING)
    assert not manager.is_gateway_running
    assert tunnel_manager._calls == []


# The port a test's doorway has its signed listener on, on this computer.
_SIGNED_LISTENER_PORT = 41878


def test_an_agent_that_reaches_this_computers_gateway_gets_a_second_tunnel_to_its_signed_listener(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Both tunnels carry the agent's tag, so stopping or destroying the agent removes the two together."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _RecordingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=22, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
            signed_listener_port=_SIGNED_LISTENER_PORT,
        )
        host_side_port = manager.start_gateway(cg)

        handler._run_remote_setup(agent_id, host_id, ssh_info, "local", host_side_port)

        tag = _instance_tag(agent_id, host_id)
        assert tunnel_manager._calls == [
            (ssh_info, host_side_port, AGENT_SIDE_LATCHKEY_PORT, tag),
            (ssh_info, _SIGNED_LISTENER_PORT, AGENT_SIDE_SIGNED_LISTENER_PORT, tag),
        ]
        with handler._remote_hosts_lock:
            succeeded_steps = {key.step for key in handler._last_success_at_by_key if key.host_id == host_id}
        assert succeeded_steps == {_RemoteWiringStep.DESKTOP_GATEWAY_TUNNEL, _RemoteWiringStep.SIGNED_LISTENER_TUNNEL}

        # A stopped host has both removed by the tag they share, and gets neither back.
        handler(agent_id, host_id, ssh_info, "local", HostState.STOPPED)
        assert tunnel_manager._removed_agent_ids == [tag]
        assert len(tunnel_manager._calls) == 2
        manager.stop_gateway()


class _SignedListenerRefusingTunnelManager(_RecordingTunnelManager):
    """Recording tunnel manager on whose hosts the signed listener's port cannot be forwarded."""

    def setup_reverse_tunnel(
        self,
        ssh_info: RemoteSSHInfo,
        local_port: int,
        remote_port: int = 0,
        agent_id: str | None = None,
    ) -> int:
        if remote_port == AGENT_SIDE_SIGNED_LISTENER_PORT:
            raise SSHTunnelError("Unable to connect to port 22", SSHTunnelPhase.HOST_CONNECT)
        return super().setup_reverse_tunnel(ssh_info, local_port, remote_port, agent_id)


def test_a_signed_listener_tunnel_that_cannot_be_set_up_leaves_the_gateways_tunnel_and_is_a_step_of_its_own(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _SignedListenerRefusingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=22, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
            signed_listener_port=_SIGNED_LISTENER_PORT,
        )
        host_side_port = manager.start_gateway(cg)

        handler._run_remote_setup(agent_id, host_id, ssh_info, "local", host_side_port)

        assert tunnel_manager._calls == [
            (ssh_info, host_side_port, AGENT_SIDE_LATCHKEY_PORT, _instance_tag(agent_id, host_id))
        ]
        with handler._remote_hosts_lock:
            failing_steps = {key.step for key in handler._transient_failure_streak_by_key if key.host_id == host_id}
            succeeded_steps = {key.step for key in handler._last_success_at_by_key if key.host_id == host_id}
        assert failing_steps == {_RemoteWiringStep.SIGNED_LISTENER_TUNNEL}
        assert succeeded_steps == {_RemoteWiringStep.DESKTOP_GATEWAY_TUNNEL}
        manager.stop_gateway()


def test_a_host_with_a_machine_of_its_own_gets_no_signed_listener_tunnel_and_loses_a_stale_one(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Its machine's doorway has a signed listener of its own; one a cycle wired to this computer's goes with the first."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _RecordingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _FixedVpsRouteHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
            signed_listener_port=_SIGNED_LISTENER_PORT,
        )
        host_side_port = manager.start_gateway(cg)

        handler._run_remote_setup(agent_id, host_id, ssh_info, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)

        assert tunnel_manager._calls == [(_VPS_OUTER_SSH_INFO, host_side_port, 0, _instance_tag(agent_id, host_id))]
        assert tunnel_manager._removed_agent_ids == []
        assert tunnel_manager._removed_endpoints == [(ssh_info, host_side_port), (ssh_info, _SIGNED_LISTENER_PORT)]
        manager.stop_gateway()


# The VPS endpoint the stub handlers below resolve every host to.
_VPS_OUTER_SSH_INFO = RemoteSSHInfo(user="root", host="vps.example.test", port=22, key_path=Path("/tmp/vps-key"))
# The container endpoint discovery reports for a host in the route-resolution tests below.
_CONTAINER_SSH_INFO = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=Path("/tmp/k"))


class _ProvisionRecordingHandler(LatchkeyDiscoveryHandler):
    """Handler stub that records VPS gateway provisioning passes and announcements instead of running them."""

    _provisioned: list[tuple[AgentId, HostId]] = PrivateAttr(default_factory=list)
    # The tunnels each recorded pass was handed, for the announcement it ends with.
    _provisioning_ports: list[int | None] = PrivateAttr(default_factory=list)
    _announcements: list[tuple[HostId, int]] = PrivateAttr(default_factory=list)

    def _provision_remote_gateway_for_agent(
        self,
        agent_id: AgentId,
        host_id: HostId,
        ssh_info: RemoteSSHInfo,
        provider_name: str,
        device_port: int | None,
    ) -> None:
        del ssh_info, provider_name
        self._provisioned.append((agent_id, host_id))
        self._provisioning_ports.append(device_port)
        with self._remote_hosts_lock:
            self._provisioned_hosts.add(str(host_id))
        self._record_wiring_step_success(host_id, _RemoteWiringStep.VPS_GATEWAY_PROVISIONING)

    def _announce_device_if_due(self, host_id: HostId, provider_name: str, device_port: int) -> None:
        del provider_name
        self._announcements.append((host_id, device_port))


class _FixedVpsRouteHandler(_ProvisionRecordingHandler):
    """Recording handler that resolves every host to the same VPS outer endpoint, forcing the VPS branch."""

    def _resolve_gateway_route(
        self, host_id: HostId, provider_name: str, ssh_info: RemoteSSHInfo
    ) -> _GatewayRoute | None:
        del host_id, provider_name
        return _GatewayRoute(
            outer_ssh_info=_VPS_OUTER_SSH_INFO, container_endpoint=_ContainerEndpoint.from_ssh_info(ssh_info)
        )


def test_discovery_does_not_cache_an_unresolvable_gateway_route(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """An unresolvable route must be retried, never remembered as "use the desktop gateway".

    A provider the supervisor cannot resolve (e.g. registered in settings after
    it started) previously pinned the workspace to the desktop gateway for the
    supervisor's whole lifetime, so its VPS gateway was never provisioned.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    host_id = HostId()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )

        assert handler._resolve_gateway_route(host_id, "not-a-configured-provider", _CONTAINER_SSH_INFO) is None
        assert handler._gateway_route_by_host_id == {}
        # Still unresolved (and still not cached) on the next cycle.
        assert handler._resolve_gateway_route(host_id, "not-a-configured-provider", _CONTAINER_SSH_INFO) is None
        assert handler._gateway_route_by_host_id == {}


class _StubProvider(MutableModel):
    """Provider stub whose host lives at whatever outer endpoint the test currently says.

    Assigning ``outer_ssh_info`` models a workspace restored onto new coordinates
    by someone other than this client: the outer endpoint changes under a host id
    that stays the same. Counts how often its listing is reset and its outer host
    opened, so a test can tell one re-resolution from a re-resolution on every
    cycle.
    """

    outer_ssh_info: RemoteSSHInfo = Field(description="The outer endpoint the host is currently reached at")
    _reset_count: int = PrivateAttr(default=0)
    _outer_host_open_count: int = PrivateAttr(default=0)
    # Called on every reset, so a test can observe the handler's state at that moment.
    _on_reset: Callable[[], None] | None = PrivateAttr(default=None)

    def reset_caches(self) -> None:
        self._reset_count += 1
        if self._on_reset is not None:
            self._on_reset()

    @contextmanager
    def outer_host_for(self, host_id: HostId) -> Generator[OuterHostInterface | None, None, None]:
        del host_id
        self._outer_host_open_count += 1
        yield cast(OuterHostInterface, _StubOuterHost(ssh_connection_info=self.outer_ssh_info))


class _StaleListingProvider(_StubProvider):
    """Stub provider whose host listing is stale until ``reset_caches`` is called.

    Models the shape of ``imbue_cloud``'s ``_leased_hosts_cache``: a whole-listing
    cache with no expiry, so a host leased after the listing was taken is
    invisible (``HostNotFoundError``) until the cache is dropped.
    """

    _is_listing_fresh: bool = PrivateAttr(default=False)

    def reset_caches(self) -> None:
        super().reset_caches()
        self._is_listing_fresh = True

    @contextmanager
    def outer_host_for(self, host_id: HostId) -> Generator[OuterHostInterface | None, None, None]:
        if not self._is_listing_fresh:
            raise HostNotFoundError(ProviderInstanceName("stale"), host_id)
        with super().outer_host_for(host_id) as outer:
            yield outer


class _StubOuterHost(MutableModel):
    """Minimal non-local outer host exposing only what route resolution reads."""

    ssh_connection_info: RemoteSSHInfo = Field(description="Endpoint returned by get_ssh_connection_info")

    @property
    def is_local(self) -> bool:
        return False

    def get_ssh_connection_info(self) -> tuple[str, str, int, Path]:
        info = self.ssh_connection_info
        return info.user, info.host, info.port, info.key_path

    def get_ssh_known_hosts_path(self) -> Path | None:
        return self.ssh_connection_info.known_hosts_path


class _StubProviderHandler(_ProvisionRecordingHandler):
    """Recording handler that resolves routes through a single stub provider.

    Counts the workers that have asked for a host's route-resolution lock, so a
    test can wait until every worker it fired is at the lock.
    """

    provider: _StubProvider = Field(description="The stub provider every lookup returns")
    _route_lock_request_count: int = PrivateAttr(default=0)
    _route_lock_request_count_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def _provider_for_route(self, provider_name: str) -> ProviderInstanceInterface:
        del provider_name
        return cast(ProviderInstanceInterface, self.provider)

    def _route_resolution_lock(self, host_id_str: str) -> threading.Lock:
        with self._route_lock_request_count_lock:
            self._route_lock_request_count += 1
        return super()._route_resolution_lock(host_id_str)


def test_discovery_refreshes_a_stale_provider_listing_before_giving_up(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A host missing from the provider's cached listing must trigger a refresh, not a fallback.

    The supervisor keeps one long-lived provider instance, and some providers
    cache their entire host listing on it with no expiry. Every workspace created
    after that listing was taken then looked non-existent, so it was served by
    the desktop gateway and never got a VPS gateway at all -- until the app was
    restarted.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    host_id = HostId()
    outer_ssh_info = RemoteSSHInfo(user="root", host="vps.example.test", port=22, key_path=tmp_path / "vps-key")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _StubProviderHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
            provider=_StaleListingProvider(outer_ssh_info=outer_ssh_info),
        )

        route = handler._resolve_gateway_route(host_id, "imbue_cloud", _CONTAINER_SSH_INFO)

        assert route is not None
        assert route.outer_ssh_info == outer_ssh_info
        assert handler.provider._reset_count == 1
        # The now-known VPS route is cached, so the refresh happens once.
        assert handler._gateway_route_by_host_id == {str(host_id): route}


def test_discovery_caches_the_desktop_route_for_a_provider_without_an_outer_host(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A provider with no outer host at all is a static answer, so it is cached."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    host_id = HostId()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )

        route = handler._resolve_gateway_route(host_id, "local", _CONTAINER_SSH_INFO)
        assert route is not None
        assert route.outer_ssh_info is None
        assert handler._gateway_route_by_host_id == {str(host_id): route}


def test_discovery_warns_once_per_host_and_rearms_after_a_resolution(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The unresolved-route warning is per host, and re-arms once the route resolves.

    A workspace served by the desktop gateway without a permissions override is
    denied everything, so this must be visible -- but not once per discovery
    cycle forever.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    host_id = HostId()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )

        handler._warn_unresolved_gateway_route(host_id, "not-a-configured-provider")
        handler._warn_unresolved_gateway_route(host_id, "not-a-configured-provider")
        assert handler._unresolved_route_hosts == {str(host_id)}

        # A successful resolution re-arms the warning for a later failure.
        assert handler._resolve_gateway_route(host_id, "local", _CONTAINER_SSH_INFO) is not None
        assert handler._unresolved_route_hosts == set()


class _ReloadingHandler(LatchkeyDiscoveryHandler):
    """Handler whose provider-config reload returns a fixed synthetic provider set."""

    def _load_provider_instance_configs(self) -> dict[ProviderInstanceName, ProviderInstanceConfig] | None:
        return {
            ProviderInstanceName("vultr-added-later"): ProviderInstanceConfig(backend=ProviderBackendName("vultr"))
        }


def test_reload_provider_config_picks_up_a_new_provider_and_drops_what_it_replaced(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """SIGHUP must refresh the supervisor's own provider view, not just the observe child.

    Otherwise a workspace on a provider the desktop client registered mid-session
    is unresolvable until the whole app restarts. What the reload replaces has to
    go with it: this supervisor runs for the whole session, and the desktop client
    SIGHUPs it on every provider-set change.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    host_id = HostId()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _ReloadingHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        # A route resolved against the previous provider set, which caches that
        # set's provider instance against the context it was resolved through.
        assert handler._resolve_gateway_route(host_id, "local", _CONTAINER_SSH_INFO) is not None
        original_host_dir = handler.mngr_ctx.config.default_host_dir
        retired_ctx = handler.mngr_ctx
        assert (ProviderInstanceName("local"), id(retired_ctx)) in _instance_cache

        handler.reload_provider_config()

        assert ProviderInstanceName("vultr-added-later") in handler.mngr_ctx.config.providers
        # Stale route verdicts are dropped so the new provider set is consulted.
        assert handler._gateway_route_by_host_id == {}
        # And the set they were resolved through is closed, not left cached
        # against a context nothing reads any more.
        assert (ProviderInstanceName("local"), id(retired_ctx)) not in _instance_cache
        # Only the provider mapping is replaced; the rest of the config survives.
        assert handler.mngr_ctx.config.default_host_dir == original_host_dir


def test_reload_provider_config_reads_a_provider_added_alongside_a_disable_for_an_absent_plugin(
    tmp_path: Path,
    temp_host_dir: Path,
    temp_git_repo: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reload sees a new provider even when the same write disables a plugin this install lacks.

    The disable is written after the supervisor's plugin manager was built, so
    that manager has neither registered nor pre-blocked the plugin.
    """
    monkeypatch.chdir(temp_git_repo)
    added_provider = f"added-later-{uuid4().hex}"
    (get_or_create_profile_dir(temp_host_dir) / "settings.toml").write_text(
        "is_allowed_in_pytest = true\n"
        f'[providers."{added_provider}"]\nbackend = "local"\n'
        f'[plugins."absent-plugin-{uuid4().hex}"]\nenabled = false\n'
    )
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )

        handler.reload_provider_config()

        assert ProviderInstanceName(added_provider) in handler.mngr_ctx.config.providers


@contextmanager
def _exiting_concurrency_group() -> Generator[ConcurrencyGroup, None, None]:
    """Yield a real concurrency group held in EXITING, as the forward's is while it tears down.

    ``__exit__`` runs on a thread of its own and waits on a strand that blocks
    until the block ends, which is exactly how a still-running discovery worker
    keeps the forward's group in EXITING in production.
    """
    release_strand = threading.Event()
    cg = ConcurrencyGroup(name=f"test-exiting-{uuid4().hex}")
    cg.__enter__()
    cg.start_new_thread(target=release_strand.wait, name="test-blocking-strand")
    with ConcurrencyGroup(name=f"test-exiter-{uuid4().hex}") as exiter_cg:
        exiter_cg.start_new_thread(target=cg.__exit__, args=(None, None, None), name="test-cg-exiter")
        try:
            wait_for(lambda: cg.state == ConcurrencyGroupState.EXITING, error_message="group never began exiting")
            yield cg
        finally:
            release_strand.set()


def _wait_for_provisioning_passes(handler: _ProvisionRecordingHandler, expected_count: int) -> None:
    """Wait for ``expected_count`` provisioning passes to have run *and* released the in-flight guard."""

    def is_done() -> bool:
        with handler._remote_hosts_lock:
            is_idle = not handler._provisioning_hosts
        return len(handler._provisioned) >= expected_count and is_idle

    wait_for(
        is_done, poll_interval=_POLL_INTERVAL_SECONDS, error_message="the handler's worker did not finish in time"
    )


@contextmanager
def _relocatable_handler(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    tunnel_manager: SSHTunnelManager,
    # The port of this computer's signed listener, or None for a handler that sets up no tunnel to one.
    signed_listener_port: int | None,
) -> Generator[tuple[_StubProviderHandler, _StubProvider, int], None, None]:
    """A running gateway plus a handler whose host starts at ``_VPS_OUTER_SSH_INFO``; yields the host-side port too.

    Workers are awaited by the test inside the block, so the gateway is stopped
    before the CG exits and joins them.
    """
    provider = _StubProvider(outer_ssh_info=_VPS_OUTER_SSH_INFO)
    with _running_stub_provider_handler(
        tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=signed_listener_port, provider=provider
    ) as (handler, host_side_port):
        yield handler, provider, host_side_port


@contextmanager
def _running_stub_provider_handler(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    tunnel_manager: SSHTunnelManager,
    signed_listener_port: int | None,
    provider: _StubProvider,
) -> Generator[tuple[_StubProviderHandler, int], None, None]:
    """A running gateway plus a handler resolving through ``provider``; yields the host-side port too."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _StubProviderHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
            provider=provider,
            signed_listener_port=signed_listener_port,
        )
        try:
            yield handler, manager.start_gateway(cg)
        finally:
            manager.stop_gateway()


# Where the host in the relocation tests is restored to: a new box, so a new
# address and freshly picked ports for both the VM-root and the container sshd.
_MOVED_VPS_OUTER_SSH_INFO = RemoteSSHInfo(
    user="root", host="vps-2.example.test", port=22004, key_path=Path("/tmp/vps-key")
)
_MOVED_CONTAINER_SSH_INFO = RemoteSSHInfo(user="root", host="vps-2.example.test", port=22005, key_path=Path("/tmp/k"))


def test_discovery_follows_a_host_restored_onto_new_coordinates(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """A host whose container endpoint moves is re-resolved, re-tunneled and re-provisioned on that same cycle.

    An operator migration or a start from another device recreates the VM at a
    new address and ports under the same host id. Every cached decision -- the
    gateway route, the provider's lease listing, the desktop-to-VPS tunnel and
    the provisioned marker -- still describes the old VM, so latchkey stayed
    broken until the app was restarted. The container endpoint discovery reports
    each cycle is already correct after the move, so it is what invalidates them.
    """
    tunnel_manager = _RecordingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        provider,
        host_side_port,
    ):
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        calls_before_move = list(tunnel_manager._calls)

        # The workspace is restored elsewhere: the provider now answers with the
        # new outer endpoint, and discovery reports the new container endpoint.
        provider.outer_ssh_info = _MOVED_VPS_OUTER_SSH_INFO
        handler._run_remote_setup(agent_id, host_id, _MOVED_CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 2)

    tag = _instance_tag(agent_id, host_id)
    assert calls_before_move == [(_VPS_OUTER_SSH_INFO, host_side_port, 0, tag)]
    # Exactly one re-resolution, on fresh provider data.
    assert provider._reset_count == 1
    assert provider._outer_host_open_count == 2
    # The new desktop->VPS tunnel targets the new outer endpoint, and the tunnel
    # to the old one is removed by its exact key rather than by agent tag.
    assert tunnel_manager._calls == [
        *calls_before_move,
        (_MOVED_VPS_OUTER_SSH_INFO, host_side_port, 0, tag),
    ]
    assert (_VPS_OUTER_SSH_INFO, host_side_port) in tunnel_manager._removed_endpoints
    assert tunnel_manager._removed_agent_ids == []
    # One fresh provisioning pass restores the recreated VM's gateway.
    assert handler._provisioned == [(agent_id, host_id), (agent_id, host_id)]
    cached_route = handler._gateway_route_by_host_id[str(host_id)]
    assert cached_route.outer_ssh_info == _MOVED_VPS_OUTER_SSH_INFO
    assert cached_route.container_endpoint == _ContainerEndpoint.from_ssh_info(_MOVED_CONTAINER_SSH_INFO)


def test_discovery_keeps_the_cached_route_while_the_host_stays_put(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """A host discovered again at the same container endpoint costs no provider call and no re-provisioning."""
    tunnel_manager = _RecordingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        provider,
        host_side_port,
    ):
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        # The second cycle dispatches nothing new, so there is no worker to wait
        # on; the assertions below are on the synchronous part of the cycle.
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)

    tag = _instance_tag(agent_id, host_id)
    assert provider._reset_count == 0
    assert provider._outer_host_open_count == 1
    # The desktop->VPS tunnel is (idempotently) ensured on every cycle, always
    # against the same outer endpoint; nothing is torn down by outer endpoint.
    assert tunnel_manager._calls == [(_VPS_OUTER_SSH_INFO, host_side_port, 0, tag)] * 2
    assert (_VPS_OUTER_SSH_INFO, host_side_port) not in tunnel_manager._removed_endpoints
    assert handler._provisioned == [(agent_id, host_id)]


def test_outer_tunnel_failure_marks_the_cached_route_stale_so_the_next_cycle_re_resolves(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Failing to reach the cached outer endpoint stops the route being reused instead of retrying it forever.

    Guards the case the endpoint comparison cannot see: the next cycle asks the
    provider (on refreshed data) where the host is now, rather than streaking
    against an endpoint that may no longer exist.
    """
    tunnel_manager = _ConfigurableFailureTunnelManager()
    tunnel_manager._error_to_raise = SSHTunnelError("Unable to connect to port 22002", SSHTunnelPhase.HOST_CONNECT)
    agent_id = AgentId()
    host_id = HostId()
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        provider,
        host_side_port,
    ):
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        with handler._remote_hosts_lock:
            routes_after_failure = dict(handler._gateway_route_by_host_id)
        reset_count_after_failure = provider._reset_count

        tunnel_manager._error_to_raise = None
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)

    # The failed cycle marked the route stale and refreshed the provider's listing.
    assert routes_after_failure[str(host_id)].standing is _RouteStanding.STALE
    assert reset_count_after_failure == 1
    # The next cycle re-resolved (one more outer open), cached the fresh route
    # and wired the tunnel.
    assert provider._outer_host_open_count == 2
    assert len(tunnel_manager._calls) == 1
    assert handler._gateway_route_by_host_id[str(host_id)] == _GatewayRoute(
        outer_ssh_info=_VPS_OUTER_SSH_INFO, container_endpoint=_ContainerEndpoint.from_ssh_info(_CONTAINER_SSH_INFO)
    )


def test_outer_tunnel_failure_of_this_devices_own_end_keeps_the_cached_route(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A LOCAL_SETUP tunnel failure says nothing about where the host is, so the route (and listing) stay.

    Such a failure (trust material missing on this device) persists, so
    forgetting the route would re-list the provider's hosts on every cycle.
    """
    tunnel_manager = _ConfigurableFailureTunnelManager()
    tunnel_manager._error_to_raise = SSHTunnelError("No known_hosts file at /tmp/kh", SSHTunnelPhase.LOCAL_SETUP)
    agent_id = AgentId()
    host_id = HostId()
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        provider,
        host_side_port,
    ):
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)

    assert provider._reset_count == 0
    assert provider._outer_host_open_count == 1
    assert handler._gateway_route_by_host_id[str(host_id)] == _GatewayRoute(
        outer_ssh_info=_VPS_OUTER_SSH_INFO, container_endpoint=_ContainerEndpoint.from_ssh_info(_CONTAINER_SSH_INFO)
    )


def test_retiring_a_route_refreshes_the_provider_listing_before_it_stops_being_reused(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The retired route is still cached, and still fresh, when the provider's caches are reset, on both paths.

    The other agents on a host run their own workers in the same cycle; one that
    re-resolves the instant the entry is gone must already find fresh data, or
    it re-caches the old outer endpoint under the new container endpoint and the
    move becomes invisible to the endpoint comparison.
    """
    tunnel_manager = _ConfigurableFailureTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    routes_at_reset: list[dict[str, _GatewayRoute]] = []
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        provider,
        host_side_port,
    ):

        def snapshot_routes() -> None:
            with handler._remote_hosts_lock:
                routes_at_reset.append(dict(handler._gateway_route_by_host_id))

        provider._on_reset = snapshot_routes
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        route_before_move = handler._gateway_route_by_host_id[str(host_id)]

        # Retire path 1: the host moved.
        provider.outer_ssh_info = _MOVED_VPS_OUTER_SSH_INFO
        handler._run_remote_setup(agent_id, host_id, _MOVED_CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 2)
        route_after_move = handler._gateway_route_by_host_id[str(host_id)]

        # Retire path 2: the tunnel to the (re-resolved) outer endpoint fails.
        tunnel_manager._error_to_raise = SSHTunnelError("Unable to connect to port 22004", SSHTunnelPhase.HOST_CONNECT)
        handler._run_remote_setup(agent_id, host_id, _MOVED_CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)

    assert routes_at_reset == [{str(host_id): route_before_move}, {str(host_id): route_after_move}]
    assert route_before_move != route_after_move


def test_a_host_that_moved_has_only_the_gateways_tunnel_to_its_previous_outer_endpoint_removed(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    tunnel_manager = _RecordingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=_SIGNED_LISTENER_PORT) as (
        handler,
        provider,
        host_side_port,
    ):
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        removed_before_the_move = list(tunnel_manager._removed_endpoints)

        provider.outer_ssh_info = _MOVED_VPS_OUTER_SSH_INFO
        handler._run_remote_setup(agent_id, host_id, _MOVED_CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 2)

    removed_by_the_move = tunnel_manager._removed_endpoints[len(removed_before_the_move) :]
    # The previous outer endpoint first, by exact key, then the stale-tunnel sweep of the new container endpoint,
    # which is the only kind of endpoint a tunnel to the signed listener is made to.
    assert removed_by_the_move == [
        (_VPS_OUTER_SSH_INFO, host_side_port),
        (_MOVED_CONTAINER_SSH_INFO, host_side_port),
        (_MOVED_CONTAINER_SSH_INFO, _SIGNED_LISTENER_PORT),
    ]
    assert tunnel_manager._removed_agent_ids == []


def test_a_move_reported_after_an_outer_tunnel_failure_is_still_followed(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The route a tunnel failure marks stale still identifies the move discovery reports on a later cycle.

    A migration takes the old VM down before the connector reports the new
    coordinates, so the desktop-to-VPS tunnel fails first. The stale route must
    stay cached as the comparison's baseline: without it, the cycle that reports
    the new coordinates would resolve them as if the host had always been
    there, so the recreated VM's gateway would never be provisioned and the
    tunnel to the old VM never removed.
    """
    tunnel_manager = _ConfigurableFailureTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        provider,
        host_side_port,
    ):
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)

        # The old VM is gone, but discovery still reports its coordinates.
        tunnel_manager._error_to_raise = SSHTunnelError("Unable to connect to port 22", SSHTunnelPhase.HOST_CONNECT)
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        with handler._remote_hosts_lock:
            route_after_failure = handler._gateway_route_by_host_id[str(host_id)]

        # The workspace is restored elsewhere and discovery catches up.
        tunnel_manager._error_to_raise = None
        provider.outer_ssh_info = _MOVED_VPS_OUTER_SSH_INFO
        handler._run_remote_setup(agent_id, host_id, _MOVED_CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 2)

    tag = _instance_tag(agent_id, host_id)
    assert route_after_failure == _GatewayRoute(
        outer_ssh_info=_VPS_OUTER_SSH_INFO,
        container_endpoint=_ContainerEndpoint.from_ssh_info(_CONTAINER_SSH_INFO),
        standing=_RouteStanding.STALE,
    )
    # The move was recognized against the stale route: one fresh provisioning
    # pass, and the tunnel to the old outer endpoint removed by its exact key.
    assert handler._provisioned == [(agent_id, host_id), (agent_id, host_id)]
    assert (_VPS_OUTER_SSH_INFO, host_side_port) in tunnel_manager._removed_endpoints
    assert tunnel_manager._calls[-1] == (_MOVED_VPS_OUTER_SSH_INFO, host_side_port, 0, tag)
    assert handler._gateway_route_by_host_id[str(host_id)] == _GatewayRoute(
        outer_ssh_info=_MOVED_VPS_OUTER_SSH_INFO,
        container_endpoint=_ContainerEndpoint.from_ssh_info(_MOVED_CONTAINER_SSH_INFO),
    )


# this tests: IF a host whose route was re-resolved after a tunnel failure moves, and another agent's tunnel
# to the old outer endpoint succeeds while the move refreshes the provider's listing
# THEN: the move is still followed on that cycle (route retired and re-resolved, old tunnel removed)
def test_a_move_is_followed_when_a_tunnel_succeeds_while_the_listing_is_refreshed(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    tunnel_manager = _ConfigurableFailureTunnelManager()
    agent_id = AgentId()
    other_agent_id = AgentId()
    host_id = HostId()
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        provider,
        host_side_port,
    ):
        tunnel_manager._error_to_raise = SSHTunnelError("Unable to connect to port 22", SSHTunnelPhase.HOST_CONNECT)
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        standing_before_move = handler._gateway_route_by_host_id[str(host_id)].standing
        tunnel_manager._error_to_raise = None

        def succeed_other_agents_tunnel() -> None:
            handler._setup_desktop_gateway_reachability_on_vps(
                other_agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "imbue_cloud"
            )

        provider._on_reset = succeed_other_agents_tunnel
        provider.outer_ssh_info = _MOVED_VPS_OUTER_SSH_INFO
        handler._run_remote_setup(agent_id, host_id, _MOVED_CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 2)

    assert standing_before_move is _RouteStanding.REFRESHED_AFTER_FAILURE
    assert (_VPS_OUTER_SSH_INFO, host_side_port) in tunnel_manager._removed_endpoints
    assert handler._gateway_route_by_host_id[str(host_id)] == _GatewayRoute(
        outer_ssh_info=_MOVED_VPS_OUTER_SSH_INFO,
        container_endpoint=_ContainerEndpoint.from_ssh_info(_MOVED_CONTAINER_SSH_INFO),
    )


# this tests: IF a host's desktop->VPS tunnel fails for every one of its 5 agents, two cycles running
# THEN: the provider's listing is refreshed once for the whole failure episode, not once per agent,
# and a tunnel that succeeds again lets the next failure refresh it once more
def test_a_failing_outer_tunnel_refreshes_the_provider_listing_once_per_failure_episode(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    tunnel_manager = _ConfigurableFailureTunnelManager()
    tunnel_failure = SSHTunnelError("Error reading SSH protocol banner", SSHTunnelPhase.HOST_CONNECT)
    tunnel_manager._error_to_raise = tunnel_failure
    host_id = HostId()
    agent_ids = [AgentId() for _ in range(5)]
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        provider,
        host_side_port,
    ):
        handler._run_remote_setup(agent_ids[0], host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        for _cycle in range(2):
            for agent_id in agent_ids:
                handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        reset_count_during_the_episode = provider._reset_count

        tunnel_manager._error_to_raise = None
        handler._run_remote_setup(agent_ids[0], host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        tunnel_manager._error_to_raise = tunnel_failure
        handler._run_remote_setup(agent_ids[0], host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)

    assert reset_count_during_the_episode == 1
    assert provider._reset_count == 2
    assert handler._gateway_route_by_host_id[str(host_id)].standing is _RouteStanding.STALE


# this tests: IF a host's route was re-resolved after a tunnel failure, and a worker still holding an older
# route succeeds a tunnel to an outer endpoint other than the re-resolved route's
# THEN: the failure episode does not end; only a tunnel to the route's own outer endpoint ends it
def test_only_a_tunnel_to_the_routes_own_outer_endpoint_ends_its_failure_episode(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    tunnel_manager = _ConfigurableFailureTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        _provider,
        host_side_port,
    ):
        tunnel_manager._error_to_raise = SSHTunnelError("Unable to connect to port 22", SSHTunnelPhase.HOST_CONNECT)
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        tunnel_manager._error_to_raise = None

        handler._setup_desktop_gateway_reachability_on_vps(
            agent_id, host_id, _MOVED_VPS_OUTER_SSH_INFO, host_side_port, "imbue_cloud"
        )
        standing_after_other_endpoint = handler._gateway_route_by_host_id[str(host_id)].standing
        handler._setup_desktop_gateway_reachability_on_vps(
            agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "imbue_cloud"
        )

    assert standing_after_other_endpoint is _RouteStanding.REFRESHED_AFTER_FAILURE
    assert handler._gateway_route_by_host_id[str(host_id)].standing is _RouteStanding.FRESH


# this tests: IF a worker still holding an older route fails a tunnel to an outer endpoint other than the
# cached route's
# THEN: the cached route stays in use and the provider's listing is not refreshed; only a failure to reach
# the route's own outer endpoint marks it stale
def test_only_a_tunnel_failure_at_the_routes_own_outer_endpoint_marks_it_stale(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    tunnel_manager = _ConfigurableFailureTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        provider,
        host_side_port,
    ):
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        tunnel_manager._error_to_raise = SSHTunnelError("Unable to connect to port 22", SSHTunnelPhase.HOST_CONNECT)

        handler._setup_desktop_gateway_reachability_on_vps(
            agent_id, host_id, _MOVED_VPS_OUTER_SSH_INFO, host_side_port, "imbue_cloud"
        )
        standing_after_other_endpoint = handler._gateway_route_by_host_id[str(host_id)].standing
        reset_count_after_other_endpoint = provider._reset_count
        handler._setup_desktop_gateway_reachability_on_vps(
            agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "imbue_cloud"
        )

    assert standing_after_other_endpoint is _RouteStanding.FRESH
    assert reset_count_after_other_endpoint == 0
    assert handler._gateway_route_by_host_id[str(host_id)].standing is _RouteStanding.STALE
    assert provider._reset_count == 1


def _wait_for_route_lock_requests(handler: _StubProviderHandler, expected_count: int) -> None:
    wait_for(
        lambda: handler._route_lock_request_count >= expected_count,
        error_message=f"fewer than {expected_count} workers reached the host's route-resolution lock",
    )


@contextmanager
def _first_listing_reset_held(handler: _StubProviderHandler, worker_count: int) -> Generator[None, None, None]:
    """Hold the provider's first listing reset until the ``worker_count`` workers the block fires are at the host's lock."""
    is_first_reset_in = threading.Event()
    release_reset = threading.Event()

    def hold_reset() -> None:
        is_first_reset_in.set()
        release_reset.wait(timeout=10.0)

    route_lock_requests_before = handler._route_lock_request_count
    handler.provider._on_reset = hold_reset
    try:
        yield
        assert is_first_reset_in.wait(timeout=10.0)
        _wait_for_route_lock_requests(handler, route_lock_requests_before + worker_count)
    finally:
        release_reset.set()


# this tests: IF every agent of a host fails its desktop->VPS tunnel at once (each on a worker thread of its own)
# THEN: the provider's listing is refreshed once, not once per agent
def test_agents_of_one_host_failing_their_outer_tunnel_at_once_refresh_the_provider_listing_once(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    tunnel_manager = _ConfigurableFailureTunnelManager()
    host_id = HostId()
    agent_ids = [AgentId() for _ in range(5)]
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        provider,
        host_side_port,
    ):
        handler._run_remote_setup(agent_ids[0], host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        tunnel_manager._error_to_raise = SSHTunnelError(
            "Error reading SSH protocol banner", SSHTunnelPhase.HOST_CONNECT
        )
        with _first_listing_reset_held(handler, len(agent_ids)):
            for agent_id in agent_ids:
                handler(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", HostState.RUNNING)
        wait_for(lambda: not handler._pending_remote_agents, error_message="agent setups never finished")

    assert provider._reset_count == 1
    assert handler._gateway_route_by_host_id[str(host_id)].standing is _RouteStanding.STALE


# this tests: IF every agent of a host reports the host's new container endpoint at once (each on a worker
# thread of its own) after the host moved
# THEN: the provider's listing is refreshed once, not once per agent, and the route follows the move
def test_agents_of_one_host_reporting_its_move_at_once_refresh_the_provider_listing_once(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    tunnel_manager = _RecordingTunnelManager()
    host_id = HostId()
    agent_ids = [AgentId() for _ in range(5)]
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        provider,
        host_side_port,
    ):
        handler._run_remote_setup(agent_ids[0], host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        provider.outer_ssh_info = _MOVED_VPS_OUTER_SSH_INFO
        with _first_listing_reset_held(handler, len(agent_ids)):
            for agent_id in agent_ids:
                handler(agent_id, host_id, _MOVED_CONTAINER_SSH_INFO, "imbue_cloud", HostState.RUNNING)
        _wait_for_provisioning_passes(handler, 2)
        wait_for(lambda: not handler._pending_remote_agents, error_message="agent setups never finished")

    assert provider._reset_count == 1
    assert handler._gateway_route_by_host_id[str(host_id)].outer_ssh_info == _MOVED_VPS_OUTER_SSH_INFO


class _GatedListingProvider(_StubProvider):
    """Stub provider whose outer lookups wait until the test opens the gate, as lookups on an unloaded listing wait."""

    _gate: threading.Event = PrivateAttr(default_factory=threading.Event)
    _open_count_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    @contextmanager
    def outer_host_for(self, host_id: HostId) -> Generator[OuterHostInterface | None, None, None]:
        del host_id
        with self._open_count_lock:
            self._outer_host_open_count += 1
        self._gate.wait(timeout=10.0)
        yield cast(OuterHostInterface, _StubOuterHost(ssh_connection_info=self.outer_ssh_info))


# this tests: IF 26 agents of one host are discovered at once with no route cached for it
# (each set up on a worker thread of its own, as after a provider reload)
# THEN: the provider is asked for the host's route once, and every agent's worker reuses it
def test_agents_of_one_host_discovered_at_once_share_one_route_resolution(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    provider = _GatedListingProvider(outer_ssh_info=_VPS_OUTER_SSH_INFO)
    host_id = HostId()
    agent_ids = [AgentId() for _ in range(26)]
    with _running_stub_provider_handler(
        tmp_path, temp_mngr_ctx, _RecordingTunnelManager(), signed_listener_port=None, provider=provider
    ) as (handler, _host_side_port):
        for agent_id in agent_ids:
            handler(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", HostState.RUNNING)
        _wait_for_route_lock_requests(handler, len(agent_ids))
        provider._gate.set()
        _wait_for_provisioning_passes(handler, 1)
        wait_for(lambda: not handler._pending_remote_agents, error_message="agent setups never finished")

    assert provider._outer_host_open_count == 1
    assert handler._gateway_route_by_host_id[str(host_id)].outer_ssh_info == _VPS_OUTER_SSH_INFO


def test_reload_provider_config_keeps_the_providers_and_routes_when_the_provider_set_is_unchanged(
    tmp_path: Path,
    temp_host_dir: Path,
    temp_git_repo: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refresh that changes no provider (a session refreshed, SSH material synced) costs no re-resolution.

    Replacing the providers would empty their listings and every cached route,
    so the next snapshot would ask the connector again for every host.
    """
    monkeypatch.chdir(temp_git_repo)
    (get_or_create_profile_dir(temp_host_dir) / "settings.toml").write_text(
        f'is_allowed_in_pytest = true\n[providers."cloud-{uuid4().hex}"]\nbackend = "local"\n'
    )
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    provider = _StubProvider(outer_ssh_info=_VPS_OUTER_SSH_INFO)
    host_id = HostId()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _StubProviderHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
            provider=provider,
        )
        # The first reload adopts the provider set settings hold, as the forward's startup load did.
        handler.reload_provider_config()
        route = handler._resolve_gateway_route(host_id, "imbue_cloud", _CONTAINER_SSH_INFO)
        ctx_before_reload = handler.mngr_ctx

        handler.reload_provider_config()

        assert handler._resolve_gateway_route(host_id, "imbue_cloud", _CONTAINER_SSH_INFO) == route
    assert handler.mngr_ctx is ctx_before_reload
    assert provider._outer_host_open_count == 1


class _RetryingProvisionRecordingHandler(_FixedVpsRouteHandler):
    """Handler whose first route lookup fails and whose second resolves remote."""

    _resolve_calls: int = PrivateAttr(default=0)

    def _resolve_gateway_route(
        self, host_id: HostId, provider_name: str, ssh_info: RemoteSSHInfo
    ) -> _GatewayRoute | None:
        self._resolve_calls += 1
        if self._resolve_calls == 1:
            return None
        return super()._resolve_gateway_route(host_id, provider_name, ssh_info)


def test_discovery_route_resolution_failure_wires_nothing_then_retries(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """An unresolved route wires no gateway at all, and the next cycle still resolves.

    Guessing the desktop gateway would half-work (only its unchecked
    ``/latchkey/`` RPC succeeds without a permissions override), expose it to a
    workspace not entitled to it, and squat the container port the VPS tunnel
    needs.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _RecordingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    agent_ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _RetryingProvisionRecordingHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        host_side_port = manager.start_gateway(cg)

        handler._run_remote_setup(agent_id, host_id, agent_ssh_info, "imbue_cloud", host_side_port)
        assert tunnel_manager._calls == []

        handler._run_remote_setup(agent_id, host_id, agent_ssh_info, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)

        assert handler._resolve_calls == 2
        # The stale-tunnel cleanup is keyed by the container endpoint, never by
        # the agent tag: an agent-keyed removal would also drop the
        # desktop->VPS tunnel set up on the same cycle.
        assert tunnel_manager._removed_agent_ids == []
        assert tunnel_manager._removed_endpoints == [(agent_ssh_info, host_side_port)]
        # The only tunnel ever opened is the desktop->VPS one, once the route resolved.
        assert tunnel_manager._calls == [(_VPS_OUTER_SSH_INFO, host_side_port, 0, _instance_tag(agent_id, host_id))]
        assert handler._provisioned == [(agent_id, host_id)]
        manager.stop_gateway()


def test_discovery_handler_routes_remote_workspace_only_through_vps_gateway(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A VPS agent gets the remote gateway plus a desktop-to-VPS extension tunnel."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _RecordingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _FixedVpsRouteHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler(agent_id, host_id, ssh_info, "imbue_cloud", HostState.RUNNING)
        host_side_port = manager.start_gateway(cg)

        _wait_for_provisioning_passes(handler, 1)

        # No desktop->container tunnel is opened. The only desktop tunnel lands
        # on the VPS loopback where the remote extension can reach it, on a
        # port of this computer's own, and is tagged with the agent id so
        # normal stop/destruction cleanup removes it.
        assert tunnel_manager._calls == [(_VPS_OUTER_SSH_INFO, host_side_port, 0, _instance_tag(agent_id, host_id))]
        # Any stale desktop->container tunnel is cleared by endpoint, not by
        # agent tag -- the agent-keyed removal would take the desktop->VPS
        # tunnel above down with it on every discovery cycle.
        assert tunnel_manager._removed_agent_ids == []
        assert tunnel_manager._removed_endpoints == [(ssh_info, host_side_port)]
        assert handler._provisioned == [(agent_id, host_id)]
        manager.stop_gateway()


def test_discovery_handler_dispatches_vps_provisioning_when_desktop_to_vps_tunnel_fails(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A desktop-to-VPS tunnel failure must not prevent third-party gateway provisioning."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _ConfigurableFailureTunnelManager()
    tunnel_manager._error_to_raise = SSHTunnelError("simulated reverse-tunnel failure", SSHTunnelPhase.HOST_CONNECT)
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _FixedVpsRouteHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler(agent_id, host_id, ssh_info, "imbue_cloud", HostState.RUNNING)

        _wait_for_provisioning_passes(handler, 1)

        # The desktop tunnel raised, yet the VPS provisioning was still dispatched.
        assert handler._provisioned == [(agent_id, host_id)]
        manager.stop_gateway()


def test_a_vps_cycle_hands_provisioning_the_tunnel_port_and_later_cycles_announce_it(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The pass that stands the machine up announces this computer itself; every cycle after refreshes the record.

    The record's age is what the machine reads as whether this computer is
    still connected, so a provisioned host is announced to on each cycle, with
    the port this computer's tunnel currently holds.
    """
    tunnel_manager = _RecordingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    with _relocatable_handler(tmp_path, temp_mngr_ctx, tunnel_manager, signed_listener_port=None) as (
        handler,
        _provider,
        host_side_port,
    ):
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)
        _wait_for_provisioning_passes(handler, 1)
        announcements_before_provisioned = list(handler._announcements)
        handler._run_remote_setup(agent_id, host_id, _CONTAINER_SSH_INFO, "imbue_cloud", host_side_port)

    assert handler._provisioning_ports == [_ASSIGNED_DEVICE_PORT]
    assert announcements_before_provisioned == []
    assert handler._announcements == [(host_id, _ASSIGNED_DEVICE_PORT)]


class _AnnouncementRecordingHandler(_StubProviderHandler):
    """Stub-provider handler that runs the real announcement scheduling and records what it would announce."""

    _announced: list[tuple[HostId, int]] = PrivateAttr(default_factory=list)
    _announcement_error: BaseException | None = PrivateAttr(default=None)

    def _announce_device_if_due(self, host_id: HostId, provider_name: str, device_port: int) -> None:
        LatchkeyDiscoveryHandler._announce_device_if_due(self, host_id, provider_name, device_port)

    def _announce_device(self, outer: OuterHostInterface, host_id: HostId, device_port: int) -> None:
        del outer
        if self._announcement_error is not None:
            raise self._announcement_error
        self._announced.append((host_id, device_port))
        with self._remote_hosts_lock:
            self._last_announcement_at_by_host_id[str(host_id)] = time.monotonic()


def test_announcements_are_made_once_per_cycle_per_host(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """Every agent on a host runs its own setup each cycle; the host's machine hears from this computer once."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    provider = _StubProvider(outer_ssh_info=_VPS_OUTER_SSH_INFO)
    host_id = HostId()
    other_host_id = HostId()
    port = _ASSIGNED_DEVICE_PORT
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _AnnouncementRecordingHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
            provider=provider,
        )
        handler._announce_device_if_due(host_id, "imbue_cloud", port)
        handler._announce_device_if_due(host_id, "imbue_cloud", port)
        handler._announce_device_if_due(other_host_id, "imbue_cloud", port)
        announced_within_the_cycle = list(handler._announced)
        # The next cycle comes around.
        with handler._remote_hosts_lock:
            handler._last_announcement_at_by_host_id[str(host_id)] -= 60.0
        handler._announce_device_if_due(host_id, "imbue_cloud", port)

    assert announced_within_the_cycle == [(host_id, port), (other_host_id, port)]
    assert handler._announced == [(host_id, port), (other_host_id, port), (host_id, port)]
    # Each announcement opened the machine once; the coalesced repeat did not.
    assert provider._outer_host_open_count == 3


def test_an_announcement_the_machine_refuses_is_reported_and_retried_next_cycle(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    host_id = HostId()
    port = _ASSIGNED_DEVICE_PORT
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _AnnouncementRecordingHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
            provider=_StubProvider(outer_ssh_info=_VPS_OUTER_SSH_INFO),
        )
        handler._announcement_error = RemoteGatewayError("Failed to announce: the machine said no")
        with _captured_log_records() as captured:
            handler._announce_device_if_due(host_id, "imbue_cloud", port)
        with handler._remote_hosts_lock:
            is_announcing = str(host_id) in handler._announcing_hosts
            last_announced_at = handler._last_announcement_at_by_host_id.get(str(host_id))
        handler._announcement_error = None
        handler._announce_device_if_due(host_id, "imbue_cloud", port)

    # A refusal is not transient, so it is an error at once; nothing about it
    # stops the next cycle from trying again.
    assert len(_error_messages_mentioning(captured, host_id)) == 1
    assert not is_announcing
    assert last_announced_at is None
    assert handler._announced == [(host_id, port)]


def _announcement_document(command: str) -> dict[str, bytes]:
    lines = machine_command_lines(command)
    assert lines[0].startswith(f"{REMOTE_COMMAND_NAME} {_ANNOUNCE_DEVICE_SUBCOMMAND}")
    return machine_command_document(lines)


def test_announcing_hands_the_machine_this_computers_record(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """The record names this computer, its tunnel port, and the secrets for the hop back to its gateway."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    outer = ScriptedOuter()
    host_id = HostId()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler._announce_device(cast(OuterHostInterface, outer), host_id, _ASSIGNED_DEVICE_PORT)
        handler._announce_device(cast(OuterHostInterface, outer), host_id, _ASSIGNED_DEVICE_PORT + 1)
        with handler._remote_hosts_lock:
            last_announced_at = handler._last_announcement_at_by_host_id.get(str(host_id))

    first, second = (_announcement_document(command) for command in outer.recorded_commands())
    first_record = json.loads(first["device_record_json"])
    second_record = json.loads(second["device_record_json"])
    assert first["device_id"] == b"desktop-test"
    assert first_record["device_id"] == "desktop-test"
    assert first_record["hostname"] == "test-laptop"
    assert first_record["port"] == _ASSIGNED_DEVICE_PORT
    assert first_record["gateway_password"] == manager.derive_gateway_password()
    assert first_record["permissions_override"]
    assert set(first) == {"device_id", "device_record_json"}
    # A repaired tunnel's new port travels the same way; the JWT is minted
    # once per host and reused.
    assert second_record["port"] == _ASSIGNED_DEVICE_PORT + 1
    assert second_record["permissions_override"] == first_record["permissions_override"]
    assert all(entry.is_kept_out_of_logs for entry in outer.recorded)
    assert last_announced_at is not None


# What a command that carries the doorway's ``devices/announce`` operation names, and no document's command does.
_ANNOUNCE_OPERATION_PATH = "doorway/v1/devices/announce"


def _record_announced_by_operation(command: str) -> dict[str, JsonValue]:
    """The record a command that carries the ``devices/announce`` operation sends as its body."""
    assert _ANNOUNCE_OPERATION_PATH in command
    lines = command.splitlines()
    return json.loads(base64.b64decode(lines[lines.index("MNGR_LATCHKEY_BODY_END") - 1]))


def _machine_answering_the_announce_operation(stdout: str) -> ScriptedOuter:
    return ScriptedOuter(
        result_by_substring={_ANNOUNCE_OPERATION_PATH: CommandResult(stdout=stdout, stderr="", success=True)}
    )


def test_announcing_uses_the_doorways_operation_for_a_machine_whose_last_read_named_it(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    host_id = HostId()
    record_operations_named_by_machine(manager.plugin_data_dir, host_id, frozenset({"devices.announce", "devices"}))
    outer = _machine_answering_the_announce_operation(doorway_owner_answer_stdout(200, "application/json", b"{}"))
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler._announce_device(cast(OuterHostInterface, outer), host_id, _ASSIGNED_DEVICE_PORT)
        with handler._remote_hosts_lock:
            last_announced_at = handler._last_announcement_at_by_host_id.get(str(host_id))

    (command,) = outer.recorded_commands()
    assert machine_command_lines(command) == []
    record = _record_announced_by_operation(command)
    assert set(record) == {"device_id", "hostname", "port", "gateway_password", "permissions_override"}
    assert (record["device_id"], record["hostname"], record["port"]) == (
        "desktop-test",
        "test-laptop",
        _ASSIGNED_DEVICE_PORT,
    )
    assert record["gateway_password"] == manager.derive_gateway_password()
    assert record["permissions_override"]
    assert all(entry.is_kept_out_of_logs for entry in outer.recorded)
    assert last_announced_at is not None


def test_announcing_uses_the_document_for_a_machine_whose_last_read_did_not_name_the_operation(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A doorway that serves other operations and not this one is announced to as a machine with none is."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    host_id = HostId()
    record_operations_named_by_machine(manager.plugin_data_dir, host_id, frozenset({"snapshot", "credentials.add"}))
    outer = ScriptedOuter()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler._announce_device(cast(OuterHostInterface, outer), host_id, _ASSIGNED_DEVICE_PORT)

    (command,) = outer.recorded_commands()
    assert _ANNOUNCE_OPERATION_PATH not in command
    assert _announcement_document(command)["device_id"] == b"desktop-test"


def test_announcing_follows_a_machine_taken_back_to_the_package_since_it_named_the_operation(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The operation finds no doorway, so the record goes by the document and the machine is recorded as naming nothing."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    host_id = HostId()
    record_operations_named_by_machine(manager.plugin_data_dir, host_id, frozenset({"devices.announce"}))
    outer = _machine_answering_the_announce_operation(f"{OUTCOME_NO_DOORWAY_MARKER}\n")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler._announce_device(cast(OuterHostInterface, outer), host_id, _ASSIGNED_DEVICE_PORT)
        handler._announce_device(cast(OuterHostInterface, outer), host_id, _ASSIGNED_DEVICE_PORT)
        with handler._remote_hosts_lock:
            last_announced_at = handler._last_announcement_at_by_host_id.get(str(host_id))

    refused_operation, first_document, second_document = outer.recorded_commands()
    assert _ANNOUNCE_OPERATION_PATH in refused_operation
    assert json.loads(_announcement_document(first_document)["device_record_json"])["port"] == _ASSIGNED_DEVICE_PORT
    assert _ANNOUNCE_OPERATION_PATH not in second_document
    assert operations_named_by_machine(manager.plugin_data_dir, host_id) == frozenset()
    assert last_announced_at is not None


def test_announcing_follows_a_doorway_that_stopped_serving_the_operation_since_it_named_it(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The doorway serves nothing at the operation's path, so the record goes by the document, and only that operation is forgotten."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    host_id = HostId()
    record_operations_named_by_machine(
        manager.plugin_data_dir, host_id, frozenset({"devices.announce", "credentials.add", "policy.route"})
    )
    not_served = json.dumps({"code": "NOT_FOUND", "error": "The doorway serves nothing at that path.", "detail": None})
    outer = _machine_answering_the_announce_operation(
        doorway_owner_answer_stdout(404, "application/json", not_served.encode())
    )
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        with _captured_log_records() as captured:
            handler._try_announce_device(cast(OuterHostInterface, outer), host_id, _ASSIGNED_DEVICE_PORT)
        with handler._remote_hosts_lock:
            last_announced_at = handler._last_announcement_at_by_host_id.get(str(host_id))
        handler._announce_device(cast(OuterHostInterface, outer), host_id, _ASSIGNED_DEVICE_PORT + 1)

    unserved_operation, first_document, second_document = outer.recorded_commands()
    assert _ANNOUNCE_OPERATION_PATH in unserved_operation
    assert json.loads(_announcement_document(first_document)["device_record_json"])["port"] == _ASSIGNED_DEVICE_PORT
    assert _error_messages_mentioning(captured, host_id) == []
    assert last_announced_at is not None
    assert _ANNOUNCE_OPERATION_PATH not in second_document
    assert operations_named_by_machine(manager.plugin_data_dir, host_id) == frozenset(
        {"credentials.add", "policy.route"}
    )


def test_an_announcement_the_doorway_refuses_is_this_steps_failure_and_not_raised(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    host_id = HostId()
    record_operations_named_by_machine(manager.plugin_data_dir, host_id, frozenset({"devices.announce"}))
    outer = _machine_answering_the_announce_operation(doorway_owner_answer_stdout(500, "application/json", b"{}"))
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        with _captured_log_records() as captured:
            handler._try_announce_device(cast(OuterHostInterface, outer), host_id, _ASSIGNED_DEVICE_PORT)
        with handler._remote_hosts_lock:
            last_announced_at = handler._last_announcement_at_by_host_id.get(str(host_id))

    (error_message,) = _error_messages_mentioning(captured, host_id)
    assert "status 500" in error_message
    assert manager.derive_gateway_password() not in error_message
    assert len(outer.recorded) == 1
    assert last_announced_at is None


def test_an_announcement_to_a_doorway_that_is_not_running_reports_what_the_machine_said_of_it(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The report names the unit's state, how it last ended, and the updater's activity, which tell a kill, a crash and an update apart."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    host_id = HostId()
    record_operations_named_by_machine(manager.plugin_data_dir, host_id, frozenset({"devices.announce"}))
    not_running = "\n".join(
        (
            "MNGR_LATCHKEY_DOWN_UNIT=ActiveState=activating SubState=auto-restart Result=success ExecMainCode=1 "
            "ExecMainStatus=0 NRestarts=0 ActiveEnterTimestampMonotonic=0 InactiveEnterTimestampMonotonic=5000000",
            "MNGR_LATCHKEY_DOWN_UPTIME=7.00",
            "MNGR_LATCHKEY_DOWN_NOW=1700000000",
            "MNGR_LATCHKEY_DOWN_UPDATER_UNIT=ActiveState=activating Result=success ",
            "MNGR_LATCHKEY_DOWN_UPDATE_UNFINISHED=yes",
            "MNGR_LATCHKEY_DOWN_UPDATE_STATE_WRITTEN_AT=1699999996.0000000000",
            "MNGR_LATCHKEY_DOWN_STARTED_VERSION=",
            "MNGR_LATCHKEY_DOWN_INSTALLED_VERSION=0.11.3",
            OUTCOME_DOORWAY_NOT_RUNNING_MARKER,
        )
    )
    outer = _machine_answering_the_announce_operation(not_running)
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        with _captured_log_records() as captured:
            handler._try_announce_device(cast(OuterHostInterface, outer), host_id, _ASSIGNED_DEVICE_PORT)
        with handler._remote_hosts_lock:
            last_announced_at = handler._last_announcement_at_by_host_id.get(str(host_id))

    (error_message,) = _error_messages_mentioning(captured, host_id)
    assert "step DEVICE_ANNOUNCEMENT" in error_message
    assert (
        "is not running (unit activating/auto-restart, result success, main process code 1 status 0" in error_message
    )
    assert "became inactive 2s ago" in error_message
    assert (
        "updater unit activating result success, update run unfinished True, updater state written 4s ago"
        in error_message
    )
    assert "started package version unknown, installed package version 0.11.3" in error_message
    assert manager.derive_gateway_password() not in error_message
    assert last_announced_at is None


def test_discovery_handler_tears_down_tunnel_for_stopped_host(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """A host discovered as STOPPED has its reverse tunnel torn down and no new one set up.

    A stopped container has no live sshd, so keeping the reverse tunnel would
    leave the tunnel manager's health-check loop re-dialing a dead endpoint
    forever. The shared desktop gateway still stays up (it outlives any single
    agent).
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _RecordingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=22, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler(agent_id, host_id, ssh_info, "local", HostState.STOPPED)

        assert manager.is_gateway_running
        assert tunnel_manager._calls == []
        assert tunnel_manager._removed_agent_ids == [_instance_tag(agent_id, host_id)]
        manager.stop_gateway()


def test_stopped_host_skips_provisioning_and_clears_provisioned_marker(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A STOPPED VPS host skips provisioning and is dropped from the provisioned set.

    Dispatching provisioning against a stopped container is exactly what raised
    the ``container ... is not running`` error; gating on the host state prevents
    it. Clearing the provisioned marker means a later restart re-runs the
    idempotent provisioning (the container may be recreated while stopped).
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _RecordingTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _FixedVpsRouteHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        # The host was provisioned earlier this session, while it was running.
        with handler._remote_hosts_lock:
            handler._provisioned_hosts.add(str(host_id))

        handler(agent_id, host_id, ssh_info, "imbue_cloud", HostState.STOPPED)

        assert handler._provisioned == []
        assert tunnel_manager._removed_agent_ids == [_instance_tag(agent_id, host_id)]
        with handler._remote_hosts_lock:
            assert str(host_id) not in handler._provisioned_hosts
        manager.stop_gateway()


def test_unauthenticated_host_warns_once_instead_of_skipping_silently(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """An UNAUTHENTICATED host skips provisioning *loudly*, and only once per episode.

    UNAUTHENTICATED means the machine is up and its container is very likely
    serving the workspace normally -- only the outer sshd rejected our key. So the
    skip is correct, but it used to be silent, and nothing else reports it: the
    workspace kept loading while every latchkey call from that host's agents failed
    with connection-refused, with no log line anywhere tying the two together.
    Repeating the warning on every discovery cycle would flood the log, so later
    cycles drop to debug -- but a host that authenticates again and is then
    rejected again is a fresh outage and warns afresh (e.g. a repair restored the
    key and a slice VM carved before the lima fix wiped it again on its next
    restart).
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _RecordingTunnelManager()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _FixedVpsRouteHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        # Provisioned earlier this session, back when the key still worked.
        with handler._remote_hosts_lock:
            handler._provisioned_hosts.add(str(host_id))

        with _captured_log_records() as captured:
            handler(AgentId(), host_id, ssh_info, "imbue_cloud", HostState.UNAUTHENTICATED)
            handler(AgentId(), host_id, ssh_info, "imbue_cloud", HostState.UNAUTHENTICATED)
            repeat_warnings = [
                message for level, message in captured if level == "WARNING" and str(host_id) in message
            ]
            # The key is repaired (RUNNING is only reachable over outer SSH for
            # imbue_cloud), then the next VM restart wipes it again.
            handler(AgentId(), host_id, None, "imbue_cloud", HostState.RUNNING)
            handler(AgentId(), host_id, ssh_info, "imbue_cloud", HostState.UNAUTHENTICATED)

        assert len(repeat_warnings) == 1, f"expected exactly one warning for {host_id}, got {repeat_warnings}"
        assert "UNAUTHENTICATED" in repeat_warnings[0]
        warnings = [message for level, message in captured if level == "WARNING" and str(host_id) in message]
        assert len(warnings) == 2, f"expected the second episode to warn again for {host_id}, got {warnings}"
        # Nothing is wired against a host we cannot reach over its outer sshd, and
        # the marker is cleared so a repaired key re-provisions on a later cycle.
        assert handler._provisioned == []
        with handler._remote_hosts_lock:
            assert str(host_id) not in handler._provisioned_hosts
        manager.stop_gateway()


def test_provisioning_coalesces_when_host_pass_already_in_flight(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """A second agent on a host whose provisioning is already in flight is coalesced.

    Provisioning is host-scoped (one container, one gateway, one tunnel), so a
    concurrent second pass for another agent on the same host would be redundant
    and race the first on the same VPS files; the per-host in-flight guard
    coalesces it away instead.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _RecordingTunnelManager()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _FixedVpsRouteHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        # Simulate a provisioning pass already in flight for this host.
        with handler._remote_hosts_lock:
            handler._provisioning_hosts.add(str(host_id))

        dispatched = handler._maybe_dispatch_remote_gateway_provisioning(
            AgentId(), host_id, ssh_info, "imbue_cloud", None
        )

        # Coalesced: no second pass was dispatched, and the in-flight guard is
        # left intact for the pass that is already running.
        assert dispatched is False
        assert handler._provisioned == []
        with handler._remote_hosts_lock:
            assert handler._provisioning_hosts == {str(host_id)}


@pytest.mark.flaky
def test_provisioning_skips_host_already_provisioned_this_session(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """A host already provisioned this supervisor lifetime is not re-provisioned.

    Marked flaky: seen failing once under a full parallel run and not reproduced
    since (passing alone, in file order, and across five parallel runs of this
    file). The state it asserts on is per-handler, so it is not cross-test
    leakage; the cause is still unidentified rather than understood-and-accepted.

    The discovery stream re-emits the full agent set every cycle; re-running the
    expensive idempotent provisioning each time is wasteful, so an
    already-provisioned host is skipped (a supervisor restart re-provisions).
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    tunnel_manager = _RecordingTunnelManager()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _FixedVpsRouteHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        # Mark the host as already provisioned this session.
        with handler._remote_hosts_lock:
            handler._provisioned_hosts.add(str(host_id))

        dispatched = handler._maybe_dispatch_remote_gateway_provisioning(
            AgentId(), host_id, ssh_info, "imbue_cloud", None
        )

        # Skipped: no new pass dispatched and nothing marked in flight.
        assert dispatched is False
        assert handler._provisioned == []
        with handler._remote_hosts_lock:
            assert handler._provisioning_hosts == set()


def test_provisioning_dispatch_into_an_exiting_group_is_skipped_quietly(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A worker that reaches provisioning while the forward is tearing down skips it without an error.

    The forward's group only enters EXITING once the supervisor has returned, so
    a refused dispatch there is an expected shutdown race, not a fault: it must
    not reach Sentry, and the in-flight flag must still be rolled back.
    """
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(_make_fake_latchkey_binary(tmp_path)))
    host_id = HostId()
    with _exiting_concurrency_group() as cg:
        handler = _FixedVpsRouteHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        with _captured_log_records() as captured:
            dispatched = handler._maybe_dispatch_remote_gateway_provisioning(
                AgentId(), host_id, _CONTAINER_SSH_INFO, "imbue_cloud", None
            )

    assert dispatched is False
    assert [message for level, message in captured if level == "ERROR"] == []
    assert any(level == "DEBUG" and "shutting down" in message for level, message in captured)
    with handler._remote_hosts_lock:
        assert handler._provisioning_hosts == set()


def test_provisioning_dispatch_into_a_never_entered_group_is_still_an_error(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Only a group that is exiting is a shutdown; a group that was never entered is a real lifecycle bug."""
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(_make_fake_latchkey_binary(tmp_path)))
    handler = _FixedVpsRouteHandler(
        latchkey=manager,
        tunnel_manager=_RecordingTunnelManager(),
        concurrency_group=ConcurrencyGroup(name=f"test-never-entered-{uuid4().hex}"),
        mngr_ctx=temp_mngr_ctx,
        device=_DEVICE,
    )
    with _captured_log_records() as captured:
        dispatched = handler._maybe_dispatch_remote_gateway_provisioning(
            AgentId(), HostId(), _CONTAINER_SSH_INFO, "imbue_cloud", None
        )

    assert dispatched is False
    assert any(level == "ERROR" for level, _ in captured)
    with handler._remote_hosts_lock:
        assert handler._provisioning_hosts == set()


def test_reload_provider_config_during_teardown_keeps_the_provider_set_quietly(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A SIGHUP reload that lands while the forward is exiting keeps the current providers without an error.

    The reload reads settings through a git subprocess on the forward's group,
    which refuses new processes once it is exiting.
    """
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(_make_fake_latchkey_binary(tmp_path)))
    with _exiting_concurrency_group() as cg:
        mngr_ctx = temp_mngr_ctx.model_copy_update(to_update(temp_mngr_ctx.field_ref().concurrency_group, cg))
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=mngr_ctx,
            device=_DEVICE,
        )
        with _captured_log_records() as captured:
            handler.reload_provider_config()

    assert handler.mngr_ctx is mngr_ctx
    assert [message for level, message in captured if level in ("ERROR", "WARNING")] == []
    assert any(level == "DEBUG" and "shutting down" in message for level, message in captured)


def _raised_from(error: BaseException, cause: BaseException) -> BaseException:
    """Return ``error`` chained as if it had been ``raise``d ``from cause``."""
    error.__cause__ = cause
    return error


def _raised_while_handling(error: BaseException, handled: BaseException) -> BaseException:
    """Return ``error`` chained as if it had been ``raise``d inside the ``except`` block that caught ``handled``."""
    error.__context__ = handled
    return error


def _outer_host_auth_error(paramiko_error: paramiko.AuthenticationException) -> BaseException:
    """The shape the outer host raises for a paramiko auth failure: pyinfra wraps it implicitly, the host explicitly."""
    message = f"Authentication error (username=root, key=/tmp/id_ed25519) ({paramiko_error})"
    connect_error = _raised_while_handling(ConnectError(message), paramiko_error)
    return _raised_from(
        HostAuthenticationError(f"Authentication failed when connecting to host: {message}"), connect_error
    )


@pytest.mark.parametrize(
    ("error", "is_transient"),
    [
        pytest.param(ConnectionResetError(54, "Connection reset by peer"), True, id="connection-reset"),
        pytest.param(OSError(errno.EADDRNOTAVAIL, "Can't assign requested address"), True, id="local-address-lost"),
        pytest.param(paramiko.SSHException("No existing session"), True, id="no-existing-session"),
        pytest.param(paramiko.AuthenticationException("Authentication timeout."), True, id="auth-timeout"),
        pytest.param(EOFError(), True, id="eof"),
        pytest.param(TimeoutError("timed out"), True, id="timeout"),
        pytest.param(HostConnectionError("Failed to connect to host"), True, id="host-connection-error"),
        pytest.param(
            _raised_from(RemoteGatewayError("Failed to read the permissions"), HostConnectionError("closed")),
            True,
            id="wrapped-host-connection-error",
        ),
        pytest.param(
            _raised_from(RemoteGatewayError("Failed to push"), ConnectionResetError(54, "Connection reset by peer")),
            True,
            id="wrapped-connection-reset",
        ),
        pytest.param(
            SSHTunnelError("SSH transport is not active", SSHTunnelPhase.HOST_CONNECT), True, id="tunnel-host-connect"
        ),
        pytest.param(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"), True, id="connection-refused"),
        pytest.param(
            NoValidConnectionsError({("203.0.113.9", 22002): ConnectionRefusedError()}),
            True,
            id="no-valid-connections",
        ),
        pytest.param(OSError(errno.ENETUNREACH, "Network is unreachable"), True, id="network-unreachable"),
        pytest.param(
            _raised_from(
                RemoteGatewayError("Failed to reach the gateway"),
                NoValidConnectionsError({("203.0.113.9", 22002): ConnectionRefusedError()}),
            ),
            True,
            id="wrapped-no-valid-connections",
        ),
        pytest.param(
            ProviderUnavailableError(ProviderInstanceName("imbue_cloud"), "could not reach Imbue Cloud"),
            True,
            id="provider-unavailable",
        ),
        pytest.param(
            _raised_from(
                ProviderUnavailableError(ProviderInstanceName("imbue_cloud"), "could not reach Imbue Cloud"),
                socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided, or not known"),
            ),
            True,
            id="provider-unavailable-from-dns-failure",
        ),
        pytest.param(
            _raised_from(
                RemoteGatewayError("Failed to reach the machine"),
                ProviderUnavailableError(ProviderInstanceName("imbue_cloud"), "could not reach Imbue Cloud"),
            ),
            True,
            id="wrapped-provider-unavailable",
        ),
        pytest.param(
            _outer_host_auth_error(paramiko.AuthenticationException("Authentication timeout.")),
            True,
            id="host-authentication-error-from-auth-timeout",
        ),
        pytest.param(HostAuthenticationError("Authentication failed"), False, id="host-authentication-error"),
        pytest.param(
            _raised_from(
                LocalFileDescriptorsExhaustedError("Failed to connect to host: out of file descriptors"),
                _raised_while_handling(
                    ConnectError(
                        "SSH error (Error reading SSH protocol bannerfiledescriptor out of range in select())"
                    ),
                    paramiko.SSHException("Error reading SSH protocol bannerfiledescriptor out of range in select()"),
                ),
            ),
            False,
            id="local-file-descriptors-exhausted",
        ),
        pytest.param(
            _outer_host_auth_error(paramiko.AuthenticationException("Authentication failed.")),
            False,
            id="host-authentication-error-from-rejected-key",
        ),
        pytest.param(
            _outer_host_auth_error(paramiko.BadAuthenticationType("Bad authentication type", ["password"])),
            False,
            id="host-authentication-error-from-bad-auth-type",
        ),
        pytest.param(
            _raised_from(
                HostAuthenticationError("Authentication failed"),
                _raised_from(
                    ConnectError("Authentication error (username=root) (Authentication timeout.)"),
                    paramiko.AuthenticationException("Authentication timeout."),
                ),
            ),
            True,
            id="host-authentication-error-from-explicitly-chained-auth-timeout",
        ),
        pytest.param(SSHTunnelError("No SSH key file", SSHTunnelPhase.LOCAL_SETUP), False, id="tunnel-local-setup"),
        pytest.param(RemoteGatewayError("Malformed permissions file"), False, id="remote-gateway-error-alone"),
        pytest.param(
            DoorwayRepositoryNotReadError("Failed to install doorway from the release repository's stable channel"),
            True,
            id="doorway-repository-not-read",
        ),
        pytest.param(HostNotFoundError(ProviderInstanceName("p"), HostId()), False, id="host-not-found"),
        pytest.param(ProviderNotAuthorizedError(ProviderInstanceName("aws")), False, id="provider-not-authorized"),
        pytest.param(
            _raised_from(
                RemoteGatewayError("Failed to reach the machine"),
                ProviderNotAuthorizedError(ProviderInstanceName("aws")),
            ),
            False,
            id="wrapped-provider-not-authorized",
        ),
    ],
)
def test_is_transient_remote_wiring_error_classifies_by_error_and_cause_chain(
    error: BaseException, is_transient: bool
) -> None:
    """Transient shapes are recognized wherever they sit in the chain; misconfiguration is not."""
    assert is_transient_remote_wiring_error(error) is is_transient


def _error_messages_mentioning(captured: list[tuple[str, str]], host_id: HostId) -> list[str]:
    return [message for level, message in captured if level == "ERROR" and str(host_id) in message]


def test_transient_tunnel_failures_report_an_error_only_once_the_streak_reaches_the_threshold(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A transient tunnel failure is noted at info, then debug, and escalated to one error at the threshold.

    Every discovery cycle retries the desktop-to-VPS tunnel, so a blip heals by
    itself and must not be reported as an error. A host that keeps failing while
    it reports as running is a misconfiguration we still want to learn about, so
    the streak is reported exactly once when it reaches the threshold. A success
    forgets the streak, so a later outage reports afresh.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    tunnel_manager = _ConfigurableFailureTunnelManager()
    tunnel_manager._error_to_raise = paramiko.SSHException("No existing session")
    agent_id = AgentId()
    host_id = HostId()
    host_side_port = 41989
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        with _captured_log_records() as captured:
            for _ in range(TRANSIENT_FAILURE_REPORT_THRESHOLD - 1):
                handler._setup_desktop_gateway_reachability_on_vps(
                    agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "local"
                )
            levels_before_threshold = [level for level, message in captured if str(host_id) in message]
            handler._setup_desktop_gateway_reachability_on_vps(
                agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "local"
            )
            errors_at_threshold = _error_messages_mentioning(captured, host_id)
            handler._setup_desktop_gateway_reachability_on_vps(
                agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "local"
            )
            errors_past_threshold = _error_messages_mentioning(captured, host_id)

            tunnel_manager._error_to_raise = None
            handler._setup_desktop_gateway_reachability_on_vps(
                agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "local"
            )
            with handler._remote_hosts_lock:
                streaks_after_success = dict(handler._transient_failure_streak_by_key)

            tunnel_manager._error_to_raise = paramiko.SSHException("No existing session")
            handler._setup_desktop_gateway_reachability_on_vps(
                agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "local"
            )

    # Below the threshold: the first failure of the streak is noted at info and
    # the rest at debug, and nothing is reported as an error.
    assert levels_before_threshold.count("INFO") == 1
    assert levels_before_threshold.count("DEBUG") == TRANSIENT_FAILURE_REPORT_THRESHOLD - 2
    assert "ERROR" not in levels_before_threshold
    assert "WARNING" not in levels_before_threshold
    # At the threshold: exactly one error, naming the streak length; past it: no more.
    assert len(errors_at_threshold) == 1, errors_at_threshold
    assert f"{TRANSIENT_FAILURE_REPORT_THRESHOLD} consecutive discovery cycles" in errors_at_threshold[0]
    assert errors_past_threshold == errors_at_threshold
    # A success forgets the streak, and the next failure starts a new one at info.
    assert len(tunnel_manager._calls) == 1
    assert streaks_after_success == {}
    info_messages = [message for level, message in captured if level == "INFO" and str(host_id) in message]
    assert len(info_messages) == 2, info_messages
    assert _error_messages_mentioning(captured, host_id) == errors_at_threshold


def _desktop_tunnel_streak_logs(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    error: BaseException,
    observed_host_states: tuple[HostState, ...],
    ssh_info_per_attempt: tuple[RemoteSSHInfo, ...],
    seeded_streak_start: ClockReading | None = None,
) -> tuple[str, list[tuple[str, str]]]:
    """Fail a docker host's desktop gateway tunnel with ``error`` once per SSH info; return the agent id and logs.

    ``seeded_streak_start``, when given, seeds a streak one attempt short of
    the threshold that began at that reading, so the next attempt reports it.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    tunnel_manager = _ConfigurableFailureTunnelManager()
    tunnel_manager._error_to_raise = error
    agent_id = AgentId()
    host_id = HostId()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        for host_state in observed_host_states:
            handler._observe_host_state(host_id, host_state, "docker")
        if seeded_streak_start is not None:
            key = _TransientFailureStreakKey(host_id=host_id, step=_RemoteWiringStep.DESKTOP_GATEWAY_TUNNEL)
            with handler._remote_hosts_lock:
                handler._transient_failure_streak_by_key[key] = _TransientFailureStreak(
                    length=PositiveInt(TRANSIENT_FAILURE_REPORT_THRESHOLD - 1),
                    started_at=datetime.fromtimestamp(seeded_streak_start.wall_seconds, timezone.utc),
                    started_clocks=seeded_streak_start,
                    first_ssh_info=ssh_info_per_attempt[0],
                    changed_ssh_info_fields=frozenset(),
                )
        with _captured_log_records() as captured:
            for ssh_info in ssh_info_per_attempt:
                handler._setup_desktop_gateway_reachability(agent_id, host_id, ssh_info, 41989)
    return str(agent_id), captured


def _desktop_tunnel_streak_report(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    observed_host_states: tuple[HostState, ...],
    ssh_info_per_attempt: tuple[RemoteSSHInfo, ...],
) -> str:
    """Fail the desktop gateway tunnel once per given SSH info, and return the error the streak is reported with."""
    agent_id, captured = _desktop_tunnel_streak_logs(
        tmp_path,
        temp_mngr_ctx,
        paramiko.AuthenticationException("Authentication timeout."),
        observed_host_states,
        ssh_info_per_attempt,
    )
    errors = [message for level, message in captured if level == "ERROR" and agent_id in message]
    assert len(errors) == 1, captured
    return errors[0]


def test_a_reported_streak_names_the_ssh_info_fields_that_changed_and_the_host_state_change(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A streak whose endpoint moved under it, on a host seen restarting, says both, by field name only."""
    first_ssh_info = RemoteSSHInfo(user="root", host="agent-host.example", port=2222, key_path=tmp_path / "k")
    moved_ssh_info = first_ssh_info.model_copy_update(to_update(first_ssh_info.field_ref().port, 2223))

    report = _desktop_tunnel_streak_report(
        tmp_path,
        temp_mngr_ctx,
        (HostState.STOPPED, HostState.RUNNING),
        (first_ssh_info,) + (moved_ssh_info,) * (TRANSIENT_FAILURE_REPORT_THRESHOLD - 1),
    )

    assert "Streak started at 20" in report
    assert "SSH info changed during the streak: yes (port)" in report
    assert "host state RUNNING since 20" in report
    assert "(a change this process saw)" in report
    assert "agent-host.example" not in report


def test_a_reported_streak_on_unchanged_ssh_info_says_so(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    ssh_info = RemoteSSHInfo(user="root", host="agent-host.example", port=2222, key_path=tmp_path / "k")

    report = _desktop_tunnel_streak_report(
        tmp_path, temp_mngr_ctx, (HostState.RUNNING,), (ssh_info,) * TRANSIENT_FAILURE_REPORT_THRESHOLD
    )

    assert "SSH info changed during the streak: no" in report
    assert "(the first report this process saw)" in report


# A loopback endpoint refused outright, beside an address the network cannot route to.
_REFUSED_LOOPBACK_CONNECT_ERROR = NoValidConnectionsError(
    {
        ("127.0.0.1", 50161): ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
        ("127.0.0.2", 50161): OSError(errno.EHOSTUNREACH, "No route to host"),
    }
)


def _refused_loopback_ssh_info(tmp_path: Path) -> RemoteSSHInfo:
    return RemoteSSHInfo(user="root", host="127.0.0.1", port=50161, key_path=tmp_path / "k")


def test_a_reported_refused_connect_streak_names_the_provider_and_each_address_errno(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The streak's first line and its report both say which provider owns the host and how each address failed.

    ``NoValidConnectionsError`` prints as ``[Errno None]``; the per-address
    errnos are what tell an absent listener from an unroutable address.
    """
    agent_id, captured = _desktop_tunnel_streak_logs(
        tmp_path,
        temp_mngr_ctx,
        _REFUSED_LOOPBACK_CONNECT_ERROR,
        (HostState.RUNNING,),
        (_refused_loopback_ssh_info(tmp_path),) * TRANSIENT_FAILURE_REPORT_THRESHOLD,
    )

    infos = [message for level, message in captured if level == "INFO" and agent_id in message]
    errors = [message for level, message in captured if level == "ERROR" and agent_id in message]
    assert len(infos) == 1, captured
    assert len(errors) == 1, captured
    for message in (infos[0], errors[0]):
        assert "provider docker (backend docker)" in message
        assert "connect errors: 127.0.0.1:50161 ECONNREFUSED, 127.0.0.2:50161 EHOSTUNREACH" in message
    assert "machine suspended during the streak: no" in errors[0]


def test_a_reported_streak_says_when_the_machine_slept_during_it(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    now = read_clocks()
    # The wall clock ran an hour further than the monotonic one since the streak began: a sleep.
    started_before_a_sleep = ClockReading(
        wall_seconds=now.wall_seconds - 3900.0, monotonic_seconds=now.monotonic_seconds - 300.0
    )

    agent_id, captured = _desktop_tunnel_streak_logs(
        tmp_path,
        temp_mngr_ctx,
        _REFUSED_LOOPBACK_CONNECT_ERROR,
        (HostState.RUNNING,),
        (_refused_loopback_ssh_info(tmp_path),),
        seeded_streak_start=started_before_a_sleep,
    )

    errors = [message for level, message in captured if level == "ERROR" and agent_id in message]
    assert len(errors) == 1, captured
    assert "machine suspended during the streak: yes" in errors[0]


def test_describe_provider_names_the_configured_backend_of_a_provider_instance(temp_mngr_ctx: MngrContext) -> None:
    observed = _ObservedHostState(
        state=HostState.RUNNING,
        since=datetime.now(timezone.utc),
        is_after_change=False,
        provider_name="my-docker",
    )
    config = temp_mngr_ctx.config.model_copy_update(
        to_update(
            temp_mngr_ctx.config.field_ref().providers,
            {ProviderInstanceName("my-docker"): ProviderInstanceConfig(backend=ProviderBackendName("docker"))},
        )
    )
    configured_ctx = temp_mngr_ctx.model_copy_update(to_update(temp_mngr_ctx.field_ref().config, config))
    unconfigured_ctx = temp_mngr_ctx.model_copy_update(
        to_update(
            temp_mngr_ctx.field_ref().config,
            temp_mngr_ctx.config.model_copy_update(to_update(temp_mngr_ctx.config.field_ref().providers, {})),
        )
    )

    assert _describe_provider(observed, configured_ctx) == "provider my-docker (backend docker)"
    assert _describe_provider(observed, unconfigured_ctx) == "provider my-docker (backend my-docker)"
    assert _describe_provider(None, configured_ctx) == "provider never reported to this process"


def test_describe_connect_errors_finds_a_wrapped_refusal_and_says_when_there_is_none() -> None:
    wrapped = _raised_from(
        RemoteGatewayError("Failed to reach the gateway"),
        NoValidConnectionsError({("127.0.0.3", 22002): ConnectionRefusedError(errno.ECONNREFUSED, "refused")}),
    )
    without_errno = NoValidConnectionsError({("127.0.0.3", 22002): ConnectionRefusedError()})

    assert _describe_connect_errors(wrapped) == "127.0.0.3:22002 ECONNREFUSED"
    assert _describe_connect_errors(without_errno) == "127.0.0.3:22002 ConnectionRefusedError"
    assert _describe_connect_errors(paramiko.SSHException("No existing session")) == (
        "n/a (not a refused or unreachable connect)"
    )


def test_an_unreachable_outer_host_is_reported_only_once_the_streak_reaches_the_threshold(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A refused connect counts toward the streak, like the timeout shape beside it.

    It arrives as a ``NoValidConnectionsError``, which is an ``OSError`` rather
    than an ``SSHException``.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    tunnel_manager = _ConfigurableFailureTunnelManager()
    tunnel_manager._error_to_raise = NoValidConnectionsError(
        {("127.0.0.3", 22002): ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")}
    )
    agent_id = AgentId()
    host_id = HostId()
    host_side_port = 41989
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        with _captured_log_records() as captured:
            for _ in range(TRANSIENT_FAILURE_REPORT_THRESHOLD - 1):
                handler._setup_desktop_gateway_reachability_on_vps(
                    agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "local"
                )
            errors_before_threshold = _error_messages_mentioning(captured, host_id)
            for _ in range(TRANSIENT_FAILURE_REPORT_THRESHOLD):
                handler._setup_desktop_gateway_reachability_on_vps(
                    agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "local"
                )
            errors_past_threshold = _error_messages_mentioning(captured, host_id)

    assert errors_before_threshold == []
    assert len(errors_past_threshold) == 1, errors_past_threshold
    assert f"{TRANSIENT_FAILURE_REPORT_THRESHOLD} consecutive discovery cycles" in errors_past_threshold[0]


def test_non_transient_tunnel_failure_is_reported_as_an_error_at_once(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Trust material missing on this device cannot be fixed by retrying, so it is an error immediately."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    tunnel_manager = _ConfigurableFailureTunnelManager()
    tunnel_manager._error_to_raise = SSHTunnelError("No SSH key file at /nowhere", SSHTunnelPhase.LOCAL_SETUP)
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        with _captured_log_records() as captured:
            handler._setup_desktop_gateway_reachability(agent_id, host_id, ssh_info, 41989)
        with handler._remote_hosts_lock:
            streaks = dict(handler._transient_failure_streak_by_key)

    error_messages = [message for level, message in captured if level == "ERROR" and str(agent_id) in message]
    assert len(error_messages) == 1, captured
    assert "No SSH key file at /nowhere" in error_messages[0]
    assert streaks == {}


def test_non_transient_failure_says_when_the_step_last_succeeded(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """A refusal right after a success reads differently from one on a step that never worked, so the report says which."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    tunnel_manager = _ConfigurableFailureTunnelManager()
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="agent-host.example", port=2222, key_path=tmp_path / "k")
    non_transient_error = SSHTunnelError("No SSH key file at /nowhere", SSHTunnelPhase.LOCAL_SETUP)
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        with _captured_log_records() as captured:
            tunnel_manager._error_to_raise = non_transient_error
            handler._setup_desktop_gateway_reachability(agent_id, host_id, ssh_info, 41989)
            tunnel_manager._error_to_raise = None
            handler._setup_desktop_gateway_reachability(agent_id, host_id, ssh_info, 41989)
            tunnel_manager._error_to_raise = non_transient_error
            handler._setup_desktop_gateway_reachability(agent_id, host_id, ssh_info, 41989)

    error_messages = [message for level, message in captured if level == "ERROR" and str(agent_id) in message]
    assert len(error_messages) == 2, captured
    assert "step DESKTOP_GATEWAY_TUNNEL" in error_messages[0]
    assert "has not succeeded since this process started" in error_messages[0]
    assert "step DESKTOP_GATEWAY_TUNNEL" in error_messages[1]
    assert "last succeeded at 20" in error_messages[1]


def test_stopping_a_host_forgets_its_transient_failure_streaks(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """A streak counts consecutive cycles while the host runs, so a stop ends it and a restart starts afresh.

    Only the stopped host's streaks are forgotten; another host mid-streak keeps
    counting.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    tunnel_manager = _ConfigurableFailureTunnelManager()
    tunnel_manager._error_to_raise = paramiko.SSHException("No existing session")
    agent_id = AgentId()
    host_id = HostId()
    other_agent_id = AgentId()
    other_host_id = HostId()
    host_side_port = 41989
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=tunnel_manager,
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        for _ in range(TRANSIENT_FAILURE_REPORT_THRESHOLD - 1):
            handler._setup_desktop_gateway_reachability_on_vps(
                agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "local"
            )
        handler._setup_desktop_gateway_reachability_on_vps(
            other_agent_id, other_host_id, _VPS_OUTER_SSH_INFO, host_side_port, "local"
        )
        handler._tear_down_stopped_agent(agent_id, host_id)
        with handler._remote_hosts_lock:
            streaks_after_stop = dict(handler._transient_failure_streak_by_key)
        with _captured_log_records() as captured:
            handler._setup_desktop_gateway_reachability_on_vps(
                agent_id, host_id, _VPS_OUTER_SSH_INFO, host_side_port, "local"
            )

    assert {key.host_id for key in streaks_after_stop} == {other_host_id}
    levels_after_restart = [level for level, message in captured if str(host_id) in message]
    assert levels_after_restart == ["INFO"], captured


class _ProvisionFailureHandler(_FixedVpsRouteHandler):
    """Recording handler whose provisioning pass raises whatever error the test sets, and succeeds otherwise."""

    _error_to_raise: BaseException | None = PrivateAttr(default=None)

    def _provision_remote_gateway_for_agent(
        self,
        agent_id: AgentId,
        host_id: HostId,
        ssh_info: RemoteSSHInfo,
        provider_name: str,
        device_port: int | None,
    ) -> None:
        if self._error_to_raise is not None:
            raise self._error_to_raise
        super()._provision_remote_gateway_for_agent(agent_id, host_id, ssh_info, provider_name, device_port)


def _mark_provisioning_in_flight(handler: LatchkeyDiscoveryHandler, agent_id: AgentId, host_id: HostId) -> None:
    """Set the flags ``_maybe_dispatch_remote_gateway_provisioning`` sets before handing off to the worker."""
    with handler._remote_hosts_lock:
        handler._provisioning_hosts.add(str(host_id))
    with handler._pending_lock:
        handler._pending_remote_agents.add(_instance_tag(agent_id, host_id))


@pytest.mark.parametrize(
    ("error", "expected_reported_text"),
    [
        pytest.param(
            _raised_from(
                RemoteGatewayError("Failed to hand the machine its permissions"),
                HostConnectionError("Connection was closed while running command"),
            ),
            "Failed to hand the machine its permissions",
            id="wrapped-host-connection-error",
        ),
        pytest.param(
            _raised_from(
                ProviderUnavailableError(ProviderInstanceName("imbue_cloud"), "could not reach Imbue Cloud"),
                socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided, or not known"),
            ),
            "could not reach Imbue Cloud",
            id="provider-unavailable-from-dns-failure",
        ),
    ],
)
def test_transient_provisioning_failure_is_retried_by_the_next_cycle_and_reported_at_the_threshold(
    tmp_path: Path, temp_mngr_ctx: MngrContext, error: BaseException, expected_reported_text: str
) -> None:
    """A transient provisioning failure does not escape the worker, leaves the host retryable, and escalates late.

    An exception escaping the unchecked worker is logged by the concurrency
    group at error level. A transient failure is instead noted and the pass
    left for the next discovery cycle: the in-flight and pending flags are
    cleared, and the host is not recorded as provisioned. Only a streak as long
    as the threshold is reported as an error. Opening the outer host lists the
    provider's hosts first, so a provider that cannot reach its own backend
    fails this way before any SSH happens.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _ProvisionFailureHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler._error_to_raise = error
        with _captured_log_records() as captured:
            _mark_provisioning_in_flight(handler, agent_id, host_id)
            handler._run_remote_gateway_provisioning(agent_id, host_id, ssh_info, "imbue_cloud", None)
            with handler._remote_hosts_lock:
                provisioning_hosts_after_failure = set(handler._provisioning_hosts)
                provisioned_hosts_after_failure = set(handler._provisioned_hosts)
            with handler._pending_lock:
                pending_after_failure = set(handler._pending_remote_agents)
            errors_after_first_failure = _error_messages_mentioning(captured, host_id)

            for _ in range(TRANSIENT_FAILURE_REPORT_THRESHOLD - 1):
                _mark_provisioning_in_flight(handler, agent_id, host_id)
                handler._run_remote_gateway_provisioning(agent_id, host_id, ssh_info, "imbue_cloud", None)
            errors_at_threshold = _error_messages_mentioning(captured, host_id)

            handler._error_to_raise = None
            _mark_provisioning_in_flight(handler, agent_id, host_id)
            handler._run_remote_gateway_provisioning(agent_id, host_id, ssh_info, "imbue_cloud", None)
            with handler._remote_hosts_lock:
                streaks_after_success = dict(handler._transient_failure_streak_by_key)
                provisioned_hosts_after_success = set(handler._provisioned_hosts)

    # The first failure is noted at info, not error, and leaves the host retryable.
    assert errors_after_first_failure == []
    assert any(level == "INFO" and str(host_id) in message for level, message in captured)
    assert provisioning_hosts_after_failure == set()
    assert pending_after_failure == set()
    assert provisioned_hosts_after_failure == set()
    # The streak is reported exactly once, at the threshold, with the wrapped error's text.
    assert len(errors_at_threshold) == 1, errors_at_threshold
    assert expected_reported_text in errors_at_threshold[0]
    # A later success provisions normally and forgets the streak.
    assert handler._provisioned == [(agent_id, host_id)]
    assert provisioned_hosts_after_success == {str(host_id)}
    assert streaks_after_success == {}


def test_non_transient_provisioning_failure_still_escapes_the_worker(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A failure retrying cannot fix propagates out of the worker (so the CG reports it), flags still cleared."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _ProvisionFailureHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler._error_to_raise = RemoteGatewayError("Malformed permissions file")
        _mark_provisioning_in_flight(handler, agent_id, host_id)
        with pytest.raises(RemoteGatewayError, match="Malformed permissions file"):
            handler._run_remote_gateway_provisioning(agent_id, host_id, ssh_info, "imbue_cloud", None)
        with handler._remote_hosts_lock:
            provisioning_hosts = set(handler._provisioning_hosts)
            streaks = dict(handler._transient_failure_streak_by_key)
        with handler._pending_lock:
            pending = set(handler._pending_remote_agents)

    assert provisioning_hosts == set()
    assert pending == set()
    assert streaks == {}


def _newer_machine_notices(captured: list[tuple[str, str]], host_id: HostId) -> list[str]:
    return [
        message
        for level, message in captured
        if level == "INFO" and str(host_id) in message and "Leaving the machine" in message
    ]


def test_a_pass_that_meets_a_newer_machine_records_it_and_is_not_run_again(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A machine of a newer generation is no failure: it is recorded for the app, said once, and left alone.

    Nothing a retry fixes, so no wiring failure is recorded and no later cycle
    runs the pass; the host stopping and starting is what looks again.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _ProvisionFailureHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler._error_to_raise = MachineNewerError("vps.example.test")
        with _captured_log_records() as captured:
            _mark_provisioning_in_flight(handler, agent_id, host_id)
            handler._run_remote_gateway_provisioning(agent_id, host_id, ssh_info, "imbue_cloud", _ASSIGNED_DEVICE_PORT)
            is_dispatched_next_cycle = handler._maybe_dispatch_remote_gateway_provisioning(
                agent_id, host_id, ssh_info, "imbue_cloud", _ASSIGNED_DEVICE_PORT
            )
        with handler._remote_hosts_lock:
            provisioning_hosts = set(handler._provisioning_hosts)
            streaks = dict(handler._transient_failure_streak_by_key)
        with handler._pending_lock:
            pending = set(handler._pending_remote_agents)
        is_provisioned = handler._is_provisioned(host_id)
        # The host stops and starts, which is what makes a pass look again.
        handler._error_to_raise = None
        handler._tear_down_stopped_agent(agent_id, host_id)
        is_dispatched_after_a_restart = handler._maybe_dispatch_remote_gateway_provisioning(
            agent_id, host_id, ssh_info, "imbue_cloud", _ASSIGNED_DEVICE_PORT
        )
        _wait_for_provisioning_passes(handler, 1)

    assert is_machine_recorded_as_newer(manager.plugin_data_dir, host_id)
    assert len(_newer_machine_notices(captured, host_id)) == 1
    assert _error_messages_mentioning(captured, host_id) == []
    assert not any(level == "WARNING" for level, _ in captured)
    assert streaks == {}
    assert provisioning_hosts == set()
    assert pending == set()
    # Not provisioned, so no cycle announces this computer to the machine.
    assert not is_provisioned
    assert handler._announcements == []
    assert not is_dispatched_next_cycle
    assert is_dispatched_after_a_restart
    assert handler._provisioned == [(agent_id, host_id)]


def _gateway_kept_notices(captured: list[tuple[str, str]], host_id: HostId) -> list[str]:
    return [
        message
        for level, message in captured
        if level == "INFO" and str(host_id) in message and "on its gateway" in message
    ]


def test_a_pass_that_leaves_a_machine_on_its_gateway_records_it_once_and_a_doorway_pass_forgets_it(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The refusal is recorded for the app and said once per host, naming the host and the VPS; a pass that finds the doorway drops it."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    host_id = HostId()
    outer, _machine = scripted_outer(name="vps-tunnelled-6174")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        with _captured_log_records() as captured:
            handler._record_machine_software(outer, host_id, MachinePassOutcome.GATEWAY_FOR_TUNNEL)
            is_recorded_after_refusal = is_machine_recorded_as_keeping_gateway(manager.plugin_data_dir, host_id)
            handler._record_machine_software(outer, host_id, MachinePassOutcome.GATEWAY_FOR_TUNNEL)
            # A pass without the installer says nothing of the machine either way.
            handler._record_machine_software(outer, host_id, MachinePassOutcome.GATEWAY_WITHOUT_INSTALLER)
            is_recorded_without_installer = is_machine_recorded_as_keeping_gateway(manager.plugin_data_dir, host_id)
            handler._record_machine_software(outer, host_id, MachinePassOutcome.DOORWAY)
            is_recorded_after_doorway = is_machine_recorded_as_keeping_gateway(manager.plugin_data_dir, host_id)
            # The machine was taken back by hand: the refusal is said again.
            handler._record_machine_software(outer, host_id, MachinePassOutcome.GATEWAY_FOR_TUNNEL)

    assert is_recorded_after_refusal
    assert is_recorded_without_installer
    assert not is_recorded_after_doorway
    assert is_machine_recorded_as_keeping_gateway(manager.plugin_data_dir, host_id)
    notices = _gateway_kept_notices(captured, host_id)
    assert len(notices) == 2
    assert all("vps-tunnelled-6174" in notice for notice in notices)
    assert not any(level in ("WARNING", "ERROR") for level, _ in captured)


@pytest.mark.parametrize(
    ("outcome", "is_gateway_record_stuck", "is_finished_expected", "is_kept_expected"),
    [
        (MachinePassOutcome.GATEWAY_FOR_TUNNEL, False, True, True),
        (MachinePassOutcome.DOORWAY, False, True, False),
        (MachinePassOutcome.GATEWAY_WITHOUT_INSTALLER, False, True, False),
        (None, False, False, False),
        (MachinePassOutcome.DOORWAY, True, False, False),
    ],
    ids=["kept-gateway", "doorway", "no-installer", "local-host", "gateway-record-not-dropped"],
)
def test_a_pass_is_recorded_as_finished_only_once_its_gateway_record_stands(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    outcome: MachinePassOutcome | None,
    is_gateway_record_stuck: bool,
    is_finished_expected: bool,
    is_kept_expected: bool,
) -> None:
    """The app holds a workspace's automatic updates until this record says the gateway record can be read."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    host_id = HostId()
    outer, _machine = scripted_outer(name="vps-finished-pass-5813")
    if is_gateway_record_stuck:
        # A directory where the gateway marker belongs cannot be unlinked, so a doorway pass cannot drop it.
        (machine_store_dir(manager.plugin_data_dir, host_id) / "machine_keeps_gateway" / "held").mkdir(parents=True)
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = LatchkeyDiscoveryHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        is_finished_before = is_machine_pass_recorded_as_finished(manager.plugin_data_dir, host_id)
        handler._record_machine_software(outer, host_id, outcome)

    assert not is_finished_before
    assert is_machine_pass_recorded_as_finished(manager.plugin_data_dir, host_id) is is_finished_expected
    assert is_machine_recorded_as_keeping_gateway(manager.plugin_data_dir, host_id) is is_kept_expected


def test_an_announcement_that_meets_a_newer_machine_stops_announcing_to_it(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A machine another of the user's computers upgraded while this one runs is found by the next announcement.

    It is handled as a pass that meets one is: recorded, said once, no wiring
    failure, and no longer counted as provisioned, which is what stops the
    announcements every later cycle would send.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _AnnouncementRecordingHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
            provider=_StubProvider(outer_ssh_info=_VPS_OUTER_SSH_INFO),
        )
        with handler._remote_hosts_lock:
            handler._provisioned_hosts.add(str(host_id))
        handler._announcement_error = MachineNewerError("vps.example.test")
        with _captured_log_records() as captured:
            handler._announce_device_if_due(host_id, "imbue_cloud", _ASSIGNED_DEVICE_PORT)
        with handler._remote_hosts_lock:
            is_announcing = str(host_id) in handler._announcing_hosts
            streaks = dict(handler._transient_failure_streak_by_key)
        is_provisioned = handler._is_provisioned(host_id)
        is_dispatched_next_cycle = handler._maybe_dispatch_remote_gateway_provisioning(
            agent_id, host_id, ssh_info, "imbue_cloud", _ASSIGNED_DEVICE_PORT
        )

    assert is_machine_recorded_as_newer(manager.plugin_data_dir, host_id)
    assert len(_newer_machine_notices(captured, host_id)) == 1
    assert _error_messages_mentioning(captured, host_id) == []
    assert streaks == {}
    assert not is_announcing
    assert handler._announced == []
    assert not is_provisioned
    assert not is_dispatched_next_cycle
    assert handler._provisioned == []


class _ScriptedMachineProvider(MutableModel):
    """Provider stub whose one host's machine is a scripted outer host, for a pass that runs for real."""

    outer: ScriptedOuter = Field(description="The machine every host lookup opens")

    @contextmanager
    def outer_host_for(self, host_id: HostId) -> Generator[OuterHostInterface | None, None, None]:
        del host_id
        yield cast(OuterHostInterface, self.outer)

    def get_container_loopback_ssh_port(self, host_id: HostId) -> int | None:
        del host_id
        return None


class _ScriptedMachineHandler(LatchkeyDiscoveryHandler):
    """Handler whose provisioning passes run for real, against a scripted outer host."""

    provider: _ScriptedMachineProvider = Field(description="The stub provider every lookup returns")

    def _provider_for_route(self, provider_name: str) -> ProviderInstanceInterface:
        del provider_name
        return cast(ProviderInstanceInterface, self.provider)


@contextmanager
def _handler_over_scripted_machine(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    machine: ScriptedOuter,
    doorway_package_directory: Path | None = None,
    doorway_source: DoorwaySource = DEFAULT_DOORWAY_SOURCE,
) -> Generator[_ScriptedMachineHandler, None, None]:
    """A handler over a new desktop latchkey directory, whose every host's machine is ``machine``."""
    latchkey_directory = tmp_path / "desktop-latchkey"
    latchkey_directory.mkdir()
    manager = Latchkey(
        latchkey_directory=latchkey_directory, latchkey_binary=str(_make_fake_latchkey_binary(tmp_path))
    )
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        yield _ScriptedMachineHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
            provider=_ScriptedMachineProvider(outer=machine),
            doorway_package_directory=doorway_package_directory,
            doorway_source=doorway_source,
        )


def _run_provisioning_pass(
    handler: _ScriptedMachineHandler, tmp_path: Path, agent_id: AgentId, host_id: HostId
) -> None:
    """One provisioning pass for the agent's host, as discovery dispatches it."""
    ssh_info = RemoteSSHInfo(user="root", host="192.0.2.1", port=2222, key_path=tmp_path / "k")
    _mark_provisioning_in_flight(handler, agent_id, host_id)
    handler._run_remote_gateway_provisioning(agent_id, host_id, ssh_info, "imbue_cloud", None)


def test_a_pass_that_provisions_a_machine_drops_the_record_that_it_was_newer(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A machine taken back to this build's generation returns to normal with the next pass that reaches it."""
    newer_answer = CommandResult(stdout=f"{OUTCOME_MACHINE_NEWER_MARKER}\n", stderr="", success=True)
    machine = ScriptedOuter(
        result_by_substring={"addr show docker0": newer_answer}, container_extra_hosts=(OUTER_HOST_EXTRA_HOST,)
    )
    agent_id = AgentId()
    host_id = HostId()
    with _handler_over_scripted_machine(tmp_path, temp_mngr_ctx, machine) as handler:
        plugin_data_dir = handler.latchkey.plugin_data_dir
        _run_provisioning_pass(handler, tmp_path, agent_id, host_id)
        is_recorded_while_newer = is_machine_recorded_as_newer(plugin_data_dir, host_id)
        commands_while_newer = list(machine.recorded_commands())
        uploads_while_newer = list(machine.written)
        is_provisioned_while_newer = handler._is_provisioned(host_id)

        # The machine is taken back to this build's generation, and its host stops and starts.
        machine.result_by_substring = {}
        handler._tear_down_stopped_agent(agent_id, host_id)
        _run_provisioning_pass(handler, tmp_path, agent_id, host_id)

    assert is_recorded_while_newer
    # The one command that found out, and nothing uploaded.
    assert len(commands_while_newer) == 1
    assert uploads_while_newer == []
    assert not is_provisioned_while_newer
    assert not is_machine_recorded_as_newer(plugin_data_dir, host_id)
    assert any("apply-state" in command for command in machine.recorded_commands())
    assert handler._is_provisioned(host_id)


def test_a_pass_installs_the_doorway_from_the_directory_the_handler_was_given(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A machine of an env that follows the dev repository gets the package the directory holds for it, read at each pass."""
    machine = ScriptedOuter(machine_generation=2)
    host_id = HostId()
    package_directory = write_doorway_package_directory(tmp_path / "doorway-package")
    source = DoorwaySource(repository=DoorwayRepository.DEV, channel=DoorwayChannel.ALPHA)
    with _handler_over_scripted_machine(tmp_path, temp_mngr_ctx, machine, package_directory, source) as handler:
        _run_provisioning_pass(handler, tmp_path, AgentId(), host_id)

    uploaded_path = f"/tmp/{doorway_test_package_filename('amd64')}"
    assert [(entry.path, entry.content) for entry in machine.written] == [
        (uploaded_path, DOORWAY_TEST_PACKAGE_CONTENT)
    ]
    assert any(
        command.startswith(
            f"_dw_repository=dev\n_dw_channel=alpha\n_dw_local_package='{uploaded_path}'\n"
            f"_dw_local_package_version='{DOORWAY_TEST_PACKAGE_VERSION}'\n"
        )
        for command in machine.recorded_commands()
    )
    assert handler._is_provisioned(host_id)
    assert not is_machine_recorded_as_newer(handler.latchkey.plugin_data_dir, host_id)


def test_a_pass_leaves_the_directorys_package_off_a_machine_that_follows_the_release_repository(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A package a checkout holds is a development build: a release tier's machine installs from the repository."""
    machine = ScriptedOuter(machine_generation=2)
    first_host_id = HostId()
    second_host_id = HostId()
    package_directory = write_doorway_package_directory(tmp_path / "doorway-package")
    with _captured_log_records() as records:
        with _handler_over_scripted_machine(tmp_path, temp_mngr_ctx, machine, package_directory) as handler:
            _run_provisioning_pass(handler, tmp_path, AgentId(), first_host_id)
            _run_provisioning_pass(handler, tmp_path, AgentId(), second_host_id)

    assert machine.written == []
    install_commands = [command for command in machine.recorded_commands() if command.startswith("_dw_repository=")]
    assert len(install_commands) == 2
    for command in install_commands:
        assert command.startswith(
            "_dw_repository=release\n_dw_channel=stable\n_dw_local_package=''\n_dw_local_package_version=''\n"
        )
    assert handler._is_provisioned(first_host_id)
    assert handler._is_provisioned(second_host_id)
    # Said once for as long as the process runs, and never once a machine.
    left_off = [(level, message) for level, message in records if "Left the doorway packages" in message]
    assert len(left_off) == 1
    level, message = left_off[0]
    assert level == "WARNING"
    assert f"amd64 {DOORWAY_TEST_PACKAGE_VERSION}" in message


def test_a_pass_has_the_installer_follow_the_repository_and_channel_the_handler_was_given(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A directory with no package, as a packaged app ships: the machine takes the doorway from the handler's source."""
    machine = ScriptedOuter(machine_generation=2)
    host_id = HostId()
    package_directory = write_doorway_package_directory(tmp_path / "machine-package", package_architectures=())
    source = DoorwaySource(repository=DoorwayRepository.DEV, channel=DoorwayChannel.ALPHA)
    with _handler_over_scripted_machine(tmp_path, temp_mngr_ctx, machine, package_directory, source) as handler:
        _run_provisioning_pass(handler, tmp_path, AgentId(), host_id)

    assert machine.written == []
    assert any(
        command.startswith("_dw_repository=dev\n_dw_channel=alpha\n_dw_local_package=''\n")
        for command in machine.recorded_commands()
    )
    assert handler._is_provisioned(host_id)


def test_a_pass_without_the_doorways_package_leaves_a_doorway_machine_alone_as_a_newer_one(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A forward that was given no package cannot install the doorway, so it records the machine and sends it nothing more."""
    machine = ScriptedOuter(machine_generation=2)
    host_id = HostId()
    with _handler_over_scripted_machine(tmp_path, temp_mngr_ctx, machine) as handler:
        _run_provisioning_pass(handler, tmp_path, AgentId(), host_id)

    assert is_machine_recorded_as_newer(handler.latchkey.plugin_data_dir, host_id)
    assert len(machine.recorded_commands()) == 1
    assert machine.written == []
    assert not handler._is_provisioned(host_id)


def test_a_pass_fails_when_the_doorways_package_directory_holds_no_package(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    machine = ScriptedOuter(machine_generation=2)
    host_id = HostId()
    (tmp_path / "empty-directory").mkdir()
    with _handler_over_scripted_machine(tmp_path, temp_mngr_ctx, machine, tmp_path / "empty-directory") as handler:
        with pytest.raises(DoorwayPackageError, match="Cannot read the doorway package's manifest"):
            _run_provisioning_pass(handler, tmp_path, AgentId(), host_id)

    assert machine.written == []
    assert not is_machine_recorded_as_newer(handler.latchkey.plugin_data_dir, host_id)


# A gateway this object's creator runs.


def test_a_latchkey_whose_creator_runs_the_gateway_answers_that_port_and_spawns_nothing(tmp_path: Path) -> None:
    """The doorway is its embedder's to start: this object reports its port and neither spawns nor prepares anything."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    port = allocate_free_port("127.0.0.1")
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary), external_gateway_port=port)
    manager.initialize()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        answered_port = manager.start_gateway(cg)
        is_running = manager.is_gateway_running
        manager.stop_gateway()

    assert answered_port == port
    assert is_running
    # A spawn writes both before it starts anything.
    assert not default_permissions_path(manager.plugin_data_dir).exists()
    assert not (tmp_path / "extensions").exists()


def test_a_latchkey_whose_creator_runs_the_gateway_still_requires_initialize(tmp_path: Path) -> None:
    manager = Latchkey(
        latchkey_directory=tmp_path, latchkey_binary="/nonexistent/latchkey", external_gateway_port=1989
    )
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        with pytest.raises(LatchkeyNotInitializedError):
            manager.start_gateway(cg)


def test_prepare_gateway_directory_writes_what_a_gateway_reads_as_it_starts(tmp_path: Path) -> None:
    """Whoever starts the gateway calls this first, the doorway's starter included."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary), external_gateway_port=1989)
    manager.initialize()

    default_permissions = manager.prepare_gateway_directory()

    assert default_permissions == default_permissions_path(manager.plugin_data_dir)
    assert json.loads(default_permissions.read_text()) == {"rules": []}
    extensions_dir = tmp_path / "extensions"
    assert (extensions_dir / "services.json").is_file()
    assert (extensions_dir / "workspace_permissions.json").is_file()
    assert json.loads((tmp_path / "config.json").read_text())["settings"]["hideBuiltinServices"] == list(
        HIDDEN_BUILTIN_SERVICES
    )


def test_prepare_gateway_directory_leaves_an_existing_default_permissions_file_alone(tmp_path: Path) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    default_permissions = default_permissions_path(manager.plugin_data_dir)
    default_permissions.parent.mkdir(parents=True, exist_ok=True)
    default_permissions.write_text('{"rules": [{"custom-scope": ["custom-perm"]}]}')

    manager.prepare_gateway_directory()

    assert default_permissions.read_text() == '{"rules": [{"custom-scope": ["custom-perm"]}]}'


def test_build_gateway_environment_names_what_a_gateway_over_the_directory_is_started_with(tmp_path: Path) -> None:
    """The doorway reads the values the gateway reads, from the same names."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary), device=_DEVICE)
    manager.initialize()
    manager.prepare_gateway_directory()

    environment = manager.build_gateway_environment(41877)

    assert environment["LATCHKEY_GATEWAY_LISTEN_HOST"] == "127.0.0.1"
    assert environment["LATCHKEY_GATEWAY_LISTEN_PORT"] == "41877"
    assert environment["LATCHKEY_DIRECTORY"] == str(tmp_path)
    assert environment["LATCHKEY_PERMISSIONS_CONFIG"] == str(default_permissions_path(manager.plugin_data_dir))
    assert environment["LATCHKEY_GATEWAY_LISTEN_PASSWORD"] == manager.derive_gateway_password()
    assert environment["LATCHKEY_EXTENSION_PERMISSIONS_ROOT"] == str(manager.plugin_data_dir)
    assert environment["LATCHKEY_EXTENSION_LOCAL_DEVICE_ID"] == str(_DEVICE.device_id)
    assert environment["LATCHKEY_ENCRYPTION_KEY"] == load_or_create_encryption_key(tmp_path).get_secret_value()


def test_the_secrets_in_a_gateways_environment_are_its_password_and_its_key(tmp_path: Path) -> None:
    """What is reported of a gateway that failed to start is redacted of both."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    manager.prepare_gateway_directory()

    environment = manager.build_gateway_environment(41877)

    assert set(secrets_in_gateway_environment(environment)) == {
        environment["LATCHKEY_GATEWAY_LISTEN_PASSWORD"],
        environment["LATCHKEY_ENCRYPTION_KEY"],
    }
    assert manager.derive_gateway_password() in secrets_in_gateway_environment(environment)
    assert secrets_in_gateway_environment({"PATH": "/usr/bin"}) == ()


def test_provisioning_pass_logs_how_many_hosts_are_provisioning_concurrently(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Each pass records how many hosts are provisioning at once, to tell concurrent failures from lone ones."""
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    agent_id = AgentId()
    host_id = HostId()
    ssh_info = RemoteSSHInfo(user="root", host="vps.example.test", port=2222, key_path=tmp_path / "k")
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        handler = _ProvisionFailureHandler(
            latchkey=manager,
            tunnel_manager=_RecordingTunnelManager(),
            concurrency_group=cg,
            mngr_ctx=temp_mngr_ctx,
            device=_DEVICE,
        )
        handler._error_to_raise = RemoteGatewayError("Malformed permissions file")
        _mark_provisioning_in_flight(handler, AgentId(), HostId())
        _mark_provisioning_in_flight(handler, agent_id, host_id)
        with _captured_log_records() as captured:
            with pytest.raises(RemoteGatewayError):
                handler._run_remote_gateway_provisioning(agent_id, host_id, ssh_info, "imbue_cloud", None)

    entry_logs = [
        message for level, message in captured if level == "DEBUG" and "Provisioning the VPS-resident" in message
    ]
    assert len(entry_logs) == 1, captured
    assert str(host_id) in entry_logs[0]
    assert "2 host(s) provisioning in this process" in entry_logs[0]


def _make_fake_latchkey_binary_with_ensure_browser_counter(tmp_path: Path, counter_path: Path) -> Path:
    """Build a fake ``latchkey`` that handles ``gateway`` (blocking),
    ``gateway create-jwt`` (deterministic stub), and ``ensure-browser``
    (increments ``counter_path``).

    Lets us verify that the manager calls ``ensure-browser`` exactly once per
    session regardless of how many times the gateway gets spawned.
    """
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, socket, signal, sys\n"
        'if sys.argv[1] == "--version":\n'
        f"    print('{LATCHKEY_MIN_VERSION}')\n"
        "    sys.exit(0)\n"
        'if sys.argv[1] == "ensure-browser":\n'
        "    counter_path = os.environ['FAKE_LATCHKEY_COUNTER']\n"
        # Record the encryption key the child was spawned with so the test can
        # confirm it was injected (otherwise Latchkey would consult the keychain).
        "    open(counter_path, 'a').write(os.environ.get('LATCHKEY_ENCRYPTION_KEY', '') + '\\n')\n"
        "    sys.exit(0)\n"
        'if sys.argv[1:3] == ["gateway", "create-jwt"]:\n'
        "    args = [a for a in sys.argv[3:] if not a.startswith('--')]\n"
        "    print(f'fake-jwt-for:{args[0]}')\n"
        "    sys.exit(0)\n"
        'assert sys.argv[1] == "gateway"\n'
        "host = os.environ['LATCHKEY_GATEWAY_LISTEN_HOST']\n"
        "port = int(os.environ['LATCHKEY_GATEWAY_LISTEN_PORT'])\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "sock.bind((host, port))\n"
        "sock.listen(128)\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "signal.pause()\n"
    )
    script.chmod(0o755)
    return script


def _wait_for_counter(counter_path: Path, expected: int, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    last = 0
    while time.monotonic() < deadline:
        if counter_path.is_file():
            last = len(counter_path.read_text().splitlines())
            if last >= expected:
                return last
        threading.Event().wait(timeout=_POLL_INTERVAL_SECONDS)
    return last


def test_ensure_browser_runs_once_on_first_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    counter_path = tmp_path / "ensure_browser_counter"
    monkeypatch.setenv("FAKE_LATCHKEY_COUNTER", str(counter_path))
    # Clear any operator-set key so the per-directory key is the one injected.
    monkeypatch.delenv("LATCHKEY_ENCRYPTION_KEY", raising=False)
    fake_binary = _make_fake_latchkey_binary_with_ensure_browser_counter(tmp_path, counter_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        # Multiple start_gateway calls -- the gateway is shared.
        for _ in range(3):
            manager.start_gateway(cg)

        # ensure-browser must have run exactly once.
        assert _wait_for_counter(counter_path, expected=1) == 1
        # And a log file for ensure-browser got written in the minds data dir.
        assert ensure_browser_log_path(manager.plugin_data_dir).is_file()
        # The ensure-browser child must have been handed the per-directory
        # encryption key, so Latchkey never falls through to the system
        # keychain (which on macOS pops a keychain access dialog).
        ensure_browser_keys = counter_path.read_text().splitlines()
        assert ensure_browser_keys == [load_or_create_encryption_key(tmp_path).get_secret_value()]
        manager.stop_gateway()


def test_ensure_browser_not_called_when_binary_missing(tmp_path: Path) -> None:
    """If the binary is missing at spawn time, the manager must raise
    without trying to spawn ``ensure-browser`` (there's nothing to run).

    Initialize against a working fake first so we pass the version
    check, then remove the binary so the spawn-time check fires.
    """
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()
    fake_binary.unlink()
    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as cg:
        with pytest.raises(LatchkeyBinaryNotFoundError):
            manager.start_gateway(cg)
    assert not ensure_browser_log_path(manager.plugin_data_dir).exists()


def test_destruction_handler_removes_reverse_tunnels_for_destroyed_agent() -> None:
    """The handler must ask the tunnel manager to drop the destroyed agent's
    reverse tunnels. The shared gateway must NOT be touched -- it serves
    other agents.
    """
    tunnel_manager = _RecordingTunnelManager()
    handler = LatchkeyDestructionHandler(tunnel_manager=tunnel_manager)
    agent_id = AgentId()
    host_id = HostId()
    handler(agent_id, host_id)
    assert tunnel_manager._removed_agent_ids == [_instance_tag(agent_id, host_id)]


def _make_services_info_binary(
    tmp_path: Path,
    *,
    credential_status: str = "valid",
    capabilities_literal: str | None = None,
    exit_code: int = 0,
) -> Path:
    """Build a fake latchkey CLI that emits a services-info JSON payload.

    Emits the latchkey 3.0.0 shape: a ``credentials`` object keyed by account
    (the default account keyed by the empty string) carrying the requested
    ``credentialStatus``. An empty ``credential_status`` string models a service
    with no stored credentials (``credentials == {}``). ``capabilities_literal``
    is the Python literal of the ``capabilities`` entry (latchkey >= 3.23.0);
    ``None`` leaves the entry out, the way an older latchkey does.
    """
    if credential_status == "":
        credentials_literal = "{}"
    else:
        credentials_literal = json.dumps({"": {"credentialType": "rawCurl", "credentialStatus": credential_status}})
    capabilities_line = "" if capabilities_literal is None else f'    "capabilities": {capabilities_literal},\n'
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"if sys.argv[1:3] != ['services', 'info']:\n"
        f"    print('unexpected args:', sys.argv, file=sys.stderr)\n"
        f"    sys.exit(99)\n"
        f"payload = {{\n"
        f'    "type": "built-in",\n'
        f'    "baseApiUrls": ["https://api.example.com"],\n'
        f'    "authOptions": ["browser", "set"],\n'
        f'    "credentials": {credentials_literal},\n'
        f'    "setCredentialsExample": "...",\n'
        f'    "developerNotes": "...",\n'
        f"{capabilities_line}"
        f"}}\n"
        f"print(json.dumps(payload, indent=2))\n"
        f"sys.exit({exit_code})\n"
    )
    script.chmod(0o755)
    return script


def _make_recording_binary(tmp_path: Path, *, exit_code: int = 0, stderr: str = "") -> Path:
    """Build a fake latchkey CLI that records its argv and the LATCHKEY_DIRECTORY env var."""
    script = tmp_path / "latchkey"
    report_path = tmp_path / "latchkey_report.jsonl"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"with open({str(report_path)!r}, 'a') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], 'env_LATCHKEY_DIRECTORY': os.environ.get('LATCHKEY_DIRECTORY', '')}) + '\\n')\n"
        f"if {stderr!r}:\n"
        f"    sys.stderr.write({stderr!r})\n"
        f"sys.exit({exit_code})\n"
    )
    script.chmod(0o755)
    return script


def test_services_info_returns_valid_when_status_is_valid(tmp_path: Path) -> None:
    binary = _make_services_info_binary(tmp_path, credential_status="valid")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    info = latchkey.services_info("slack")
    assert info is not None
    assert info.credential_status == CredentialStatus.VALID
    assert info.auth_options == frozenset({"browser", "set"})
    assert info.is_browser_auth_supported is True
    assert info.set_credentials_example == "..."


def test_services_info_returns_missing_when_no_accounts_are_stored(tmp_path: Path) -> None:
    # latchkey 3.0.0 represents "no stored credentials" as an empty ``credentials``
    # object; there is no per-account ``missing`` status anymore.
    binary = _make_services_info_binary(tmp_path, credential_status="")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    info = latchkey.services_info("slack")
    assert info is not None
    assert info.credential_status == CredentialStatus.MISSING
    assert info.accounts == ()


def test_services_info_parses_multiple_accounts_and_aggregates_status(tmp_path: Path) -> None:
    script = tmp_path / "latchkey"
    payload = {
        "authOptions": ["browser", "set"],
        "credentials": {
            "hynek@imbue-ai": {"credentialType": "oauth", "credentialStatus": "valid"},
            "hynek@glebs-corner": {"credentialType": "oauth", "credentialStatus": "invalid"},
        },
    }
    script.write_text("#!/usr/bin/env python3\nimport json\nprint(json.dumps(" + json.dumps(payload) + "))\n")
    script.chmod(0o755)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    info = latchkey.services_info("slack")
    assert info is not None
    # One VALID account makes the aggregate VALID even though another is INVALID.
    assert info.credential_status == CredentialStatus.VALID
    assert {account.account for account in info.accounts} == {"hynek@imbue-ai", "hynek@glebs-corner"}
    by_account = {account.account: account.credential_status for account in info.accounts}
    assert by_account["hynek@imbue-ai"] == CredentialStatus.VALID
    assert by_account["hynek@glebs-corner"] == CredentialStatus.INVALID


def test_services_info_returns_invalid_when_status_is_invalid(tmp_path: Path) -> None:
    binary = _make_services_info_binary(tmp_path, credential_status="invalid")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    info = latchkey.services_info("slack")
    assert info is not None
    assert info.credential_status == CredentialStatus.INVALID


def test_services_info_returns_none_when_process_fails(tmp_path: Path) -> None:
    binary = _make_services_info_binary(tmp_path, exit_code=1)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    assert latchkey.services_info("slack") is None


def test_services_info_returns_none_when_binary_does_not_exist(tmp_path: Path) -> None:
    """A missing latchkey binary must degrade to None, not crash callers (e.g. dialog render)."""
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(tmp_path / "does-not-exist"))
    assert latchkey.services_info("slack") is None


def test_services_info_returns_none_when_output_is_not_json(tmp_path: Path) -> None:
    script = tmp_path / "latchkey"
    script.write_text("#!/usr/bin/env python3\nprint('not json')\n")
    script.chmod(0o755)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    assert latchkey.services_info("slack") is None


def test_services_info_returns_unknown_for_unrecognized_status(tmp_path: Path) -> None:
    binary = _make_services_info_binary(tmp_path, credential_status="totally-new")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    info = latchkey.services_info("slack")
    assert info is not None
    assert info.credential_status == CredentialStatus.UNKNOWN


def test_services_info_returns_empty_auth_options_when_field_is_missing(tmp_path: Path) -> None:
    script = tmp_path / "latchkey"
    script.write_text("#!/usr/bin/env python3\nimport json\nprint(json.dumps({'credentialStatus': 'missing'}))\n")
    script.chmod(0o755)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    info = latchkey.services_info("coolify")
    assert info is not None
    assert info.credential_status == CredentialStatus.MISSING
    assert info.auth_options == frozenset()
    assert info.set_credentials_example is None
    # No auth options at all means "we don't know": keep offering the browser flow.
    assert info.is_browser_auth_supported is True


@pytest.mark.parametrize(
    ("capabilities_literal", "is_supported"),
    [
        pytest.param("{'detectsLoginAccount': True, 'systemBrowserLogin': True}", True, id="advertised"),
        pytest.param("{'detectsLoginAccount': True, 'systemBrowserLogin': False}", False, id="declined"),
        # A latchkey older than 3.23.0 reports no ``capabilities`` at all.
        pytest.param(None, False, id="missing"),
        pytest.param("'browser'", False, id="not-an-object"),
        pytest.param("{'systemBrowserLogin': 'yes'}", False, id="not-a-boolean"),
        pytest.param("{}", False, id="empty"),
    ],
)
def test_services_info_reads_the_system_browser_login_capability(
    tmp_path: Path, capabilities_literal: str | None, is_supported: bool
) -> None:
    """Only an explicit ``systemBrowserLogin: true`` reads as supported; anything missing or malformed does not."""
    binary = _make_services_info_binary(tmp_path, credential_status="", capabilities_literal=capabilities_literal)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    info = latchkey.services_info("slack")
    assert info is not None
    assert info.is_system_browser_login_supported is is_supported


def test_services_info_returns_set_only_auth_options_for_set_only_service(tmp_path: Path) -> None:
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({\n"
        "    'credentialStatus': 'missing',\n"
        "    'authOptions': ['set'],\n"
        "    'setCredentialsExample': 'latchkey auth set coolify -H \"Authorization: Bearer <token>\"',\n"
        "}))\n"
    )
    script.chmod(0o755)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    info = latchkey.services_info("coolify")
    assert info is not None
    assert info.credential_status == CredentialStatus.MISSING
    assert info.auth_options == frozenset({"set"})
    assert info.is_browser_auth_supported is False
    assert info.set_credentials_example is not None
    assert "latchkey auth set coolify" in info.set_credentials_example


def test_services_info_skips_malformed_auth_options(tmp_path: Path) -> None:
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({'credentialStatus': 'missing', 'authOptions': 'browser'}))\n"
    )
    script.chmod(0o755)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))
    info = latchkey.services_info("slack")
    assert info is not None
    assert info.credential_status == CredentialStatus.MISSING
    assert info.auth_options == frozenset()


def test_services_info_passes_latchkey_directory_through(tmp_path: Path) -> None:
    script = tmp_path / "latchkey"
    report_path = tmp_path / "report"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os\n"
        f"with open({str(report_path)!r}, 'w') as f:\n"
        "    f.write(os.environ.get('LATCHKEY_DIRECTORY', ''))\n"
        "print(json.dumps({'credentialStatus': 'valid'}))\n"
    )
    script.chmod(0o755)
    latchkey_dir = tmp_path / "shared_latchkey"

    latchkey = Latchkey(latchkey_directory=latchkey_dir, latchkey_binary=str(script))
    latchkey.services_info("slack")

    assert report_path.read_text() == str(latchkey_dir)


def test_services_info_offline_passes_offline_flag(tmp_path: Path) -> None:
    report_path = tmp_path / "argv_report"
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"open({str(report_path)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
        "print(json.dumps({'credentialStatus': 'valid'}))\n"
    )
    script.chmod(0o755)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(script))

    latchkey.services_info("slack", is_offline=True)
    assert json.loads(report_path.read_text()) == ["services", "info", "slack", "--offline"]

    # Without the flag, ``--offline`` is absent.
    latchkey.services_info("slack")
    assert json.loads(report_path.read_text()) == ["services", "info", "slack"]


def _make_auth_list_binary(tmp_path: Path, *, payload_json: str, exit_code: int = 0) -> Path:
    """Build a fake latchkey CLI that emits an ``auth list`` JSON payload and records argv."""
    report_path = tmp_path / "argv_report"
    script = tmp_path / "latchkey"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys, json\n"
        f"open({str(report_path)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
        f"print({payload_json!r})\n"
        f"sys.exit({exit_code})\n"
    )
    script.chmod(0o755)
    return script


def test_auth_list_parses_accounts_keyed_by_service(tmp_path: Path) -> None:
    payload = json.dumps(
        {
            "slack": {
                "hynek@imbue-ai": {"credentialType": "rawCurl", "credentialStatus": "unknown"},
                "hynek@glebs-corner": {"credentialType": "rawCurl", "credentialStatus": "valid"},
            },
            "github": {"": {"credentialType": "rawCurl", "credentialStatus": "unknown"}},
        }
    )
    binary = _make_auth_list_binary(tmp_path, payload_json=payload)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    result = latchkey.auth_list(is_offline=True)

    assert set(result) == {"slack", "github"}
    assert {a.account: a.credential_status for a in result["slack"]} == {
        "hynek@imbue-ai": CredentialStatus.UNKNOWN,
        "hynek@glebs-corner": CredentialStatus.VALID,
    }
    assert [a.account for a in result["github"]] == [""]
    # ``--offline`` is forwarded (and omitted when not requested).
    assert json.loads((tmp_path / "argv_report").read_text()) == ["auth", "list", "--offline"]


def test_auth_list_reports_the_credential_kind_so_callers_can_find_expiring_ones(tmp_path: Path) -> None:
    """Only an OAuth credential can expire, so the kind has to survive parsing."""
    payload = json.dumps(
        {
            "google-gmail": {"someone@example.com": {"credentialType": "oauth", "credentialStatus": "unknown"}},
            "github": {"": {"credentialType": "authorizationBearer", "credentialStatus": "unknown"}},
            # A kind this parser has never heard of, and one latchkey omitted entirely.
            "newthing": {"": {"credentialType": "somethingNew", "credentialStatus": "unknown"}},
            "typeless": {"": {"credentialStatus": "unknown"}},
        }
    )
    binary = _make_auth_list_binary(tmp_path, payload_json=payload)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    result = latchkey.auth_list(is_offline=True)

    assert result["google-gmail"][0].credential_type == LATCHKEY_CREDENTIAL_TYPE_OAUTH
    assert result["github"][0].credential_type == "authorizationBearer"
    # An unrecognized kind reads through unchanged rather than being flattened,
    # so it is simply "not OAuth" instead of needing a parser update first.
    assert result["newthing"][0].credential_type == "somethingNew"
    assert result["typeless"][0].credential_type is None


def test_auth_list_without_offline_omits_flag(tmp_path: Path) -> None:
    binary = _make_auth_list_binary(tmp_path, payload_json="{}")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    assert latchkey.auth_list() == {}
    assert json.loads((tmp_path / "argv_report").read_text()) == ["auth", "list"]


def test_auth_list_degrades_to_empty_mapping_on_failure(tmp_path: Path) -> None:
    binary = _make_auth_list_binary(tmp_path, payload_json="{}", exit_code=1)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    assert latchkey.auth_list(is_offline=True) == {}


def test_auth_list_degrades_to_empty_mapping_when_binary_missing(tmp_path: Path) -> None:
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(tmp_path / "does-not-exist"))
    assert latchkey.auth_list(is_offline=True) == {}


def test_read_auth_list_tells_a_list_that_could_not_be_read_from_an_empty_one(tmp_path: Path) -> None:
    failing = Latchkey(
        latchkey_directory=tmp_path,
        latchkey_binary=str(_make_auth_list_binary(tmp_path, payload_json="{}", exit_code=1)),
    )
    missing = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(tmp_path / "does-not-exist"))

    for unreadable in (failing, missing):
        with pytest.raises(LatchkeyAuthListError):
            unreadable.read_auth_list(is_offline=True)


def test_auth_browser_reports_success_on_zero_exit(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("slack")

    assert is_success is True
    assert detail == ""


def test_auth_browser_reports_failure_on_non_zero_exit(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=1, stderr="user cancelled")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("slack")

    assert is_success is False
    assert detail == "user cancelled"


def test_auth_browser_is_ended_when_the_shutdown_event_it_was_given_is_set(tmp_path: Path) -> None:
    """How an embedder ends a sign-in its user abandoned: latchkey itself waits on the user."""
    started_path = tmp_path / "started"
    binary = tmp_path / "waiting-latchkey"
    binary.write_text(f"#!/bin/sh\ntouch {started_path}\nexec sleep 600\n")
    binary.chmod(0o755)
    shutdown_event = ShutdownEvent.build_root()
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary), shutdown_event=shutdown_event)
    outcomes: list[tuple[bool, str]] = []

    with ConcurrencyGroup(name="ended-sign-in") as group:
        thread = group.start_new_thread(target=lambda: outcomes.append(latchkey.auth_browser("slack")), name="sign-in")
        wait_for(started_path.exists, timeout=20.0)
        shutdown_event.set()
        thread.join(timeout=20.0)

    ((is_success, _detail),) = outcomes
    assert is_success is False


def test_auth_browser_uses_auth_browser_subcommand(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    latchkey.auth_browser("slack")

    report_path = tmp_path / "latchkey_report.jsonl"
    line = report_path.read_text().strip()
    record = json.loads(line)
    assert record == {"argv": ["auth", "browser", "slack", "--strict"], "env_LATCHKEY_DIRECTORY": str(tmp_path)}


def test_auth_browser_with_system_browser_passes_the_system_flag(tmp_path: Path) -> None:
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("google-gmail", account="alice@x", is_system_browser=True)

    assert is_success is True
    assert detail == ""
    assert _read_recording_report(tmp_path) == [
        {
            "argv": ["auth", "browser", "google-gmail", "--strict", "--account", "alice@x", "--system"],
            "env_ephemeral": "",
        }
    ]


def _make_prepare_required_binary(
    tmp_path: Path,
    *,
    prepare_exit_code: int = 0,
    prepare_stderr: str = "",
) -> Path:
    """Build a fake latchkey CLI that mimics the 'requires preparation first' workflow.

    ``auth browser <service>`` exits 1 with latchkey's actual error
    message until ``auth browser-prepare <service>`` has been run; the
    prepare step writes a sentinel file that subsequent ``auth browser``
    calls look for. ``prepare_exit_code`` / ``prepare_stderr`` let tests
    force the prepare step itself to fail.
    """
    script = tmp_path / "latchkey"
    report_path = tmp_path / "latchkey_report.jsonl"
    prepared_marker = tmp_path / "prepared_marker"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "argv = sys.argv[1:]\n"
        f"with open({str(report_path)!r}, 'a') as f:\n"
        "    f.write(json.dumps({'argv': argv, 'env_LATCHKEY_DIRECTORY': os.environ.get('LATCHKEY_DIRECTORY', '')}) + '\\n')\n"
        f"prepared_marker = {str(prepared_marker)!r}\n"
        "if argv[:2] == ['auth', 'browser-prepare']:\n"
        f"    if {prepare_exit_code} == 0:\n"
        "        open(prepared_marker, 'w').close()\n"
        f"    if {prepare_stderr!r}:\n"
        f"        sys.stderr.write({prepare_stderr!r})\n"
        f"    sys.exit({prepare_exit_code})\n"
        "if argv[:2] == ['auth', 'browser']:\n"
        "    if not os.path.exists(prepared_marker):\n"
        "        service = argv[2] if len(argv) > 2 else '<svc>'\n"
        "        sys.stderr.write(\n"
        "            'Error: Service ' + service + ' requires preparation first. '\n"
        '            "Run \'latchkey auth browser-prepare " + service + "\' before logging in.\\n"\n'
        "        )\n"
        "        sys.exit(1)\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    script.chmod(0o755)
    return script


def _read_recording_report(tmp_path: Path) -> list[dict[str, object]]:
    report_path = tmp_path / "latchkey_report.jsonl"
    return [json.loads(line) for line in report_path.read_text().splitlines() if line.strip()]


def _read_single_prepare_payload(tmp_path: Path, service_name: str) -> object:
    """The decoded JSON payload of the one ``auth prepare <service>`` call the recording binary saw."""
    records = _read_recording_report(tmp_path)
    assert len(records) == 1
    argv = records[0]["argv"]
    assert isinstance(argv, list)
    assert argv[:3] == ["auth", "prepare", service_name]
    payload_arg = argv[3]
    assert isinstance(payload_arg, str)
    return json.loads(payload_arg)


@pytest.mark.parametrize(
    ("is_system_browser", "sign_in_argv"),
    [
        pytest.param(False, ["auth", "browser", "slack", "--strict"], id="latchkey-browser"),
        pytest.param(True, ["auth", "browser", "slack", "--strict", "--system"], id="system-browser"),
    ],
)
def test_auth_browser_runs_browser_prepare_and_retries_when_preparation_required(
    tmp_path: Path, is_system_browser: bool, sign_in_argv: list[str]
) -> None:
    """Auto-recovery path: latchkey signals preparation-required, we prepare and retry with the same options."""
    binary = _make_prepare_required_binary(tmp_path)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("slack", is_system_browser=is_system_browser)

    assert is_success is True
    assert detail == ""
    records = _read_recording_report(tmp_path)
    argv_calls = [record["argv"] for record in records]
    assert argv_calls == [
        sign_in_argv,
        ["auth", "browser-prepare", "slack"],
        sign_in_argv,
    ]


def test_auth_browser_reports_failure_when_browser_prepare_fails(tmp_path: Path) -> None:
    """If the prepare step itself fails, surface that failure and do not retry the browser flow."""
    binary = _make_prepare_required_binary(
        tmp_path,
        prepare_exit_code=1,
        prepare_stderr="prepare blew up",
    )
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("slack")

    assert is_success is False
    assert detail == "prepare blew up"
    argv_calls = [record["argv"] for record in _read_recording_report(tmp_path)]
    assert argv_calls == [
        ["auth", "browser", "slack", "--strict"],
        ["auth", "browser-prepare", "slack"],
    ]


def test_auth_browser_does_not_retry_on_unrelated_failure(tmp_path: Path) -> None:
    """A failure without the preparation-required marker is returned as-is, with no extra calls."""
    binary = _make_recording_binary(tmp_path, exit_code=1, stderr="user cancelled")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("slack")

    assert is_success is False
    assert detail == "user cancelled"
    argv_calls = [record["argv"] for record in _read_recording_report(tmp_path)]
    assert argv_calls == [["auth", "browser", "slack", "--strict"]]


def test_auth_browser_login_reports_success_on_zero_exit(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser_login("slack")

    assert is_success is True
    assert detail == ""
    argv_calls = [record["argv"] for record in _read_recording_report(tmp_path)]
    assert argv_calls == [["auth", "browser", "slack", "--strict"]]


def test_auth_browser_login_does_not_run_browser_prepare_on_failure(tmp_path: Path) -> None:
    """Unlike ``auth_browser``, the bare login never auto-runs ``browser-prepare``."""
    binary = _make_prepare_required_binary(tmp_path)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser_login("slack")

    assert is_success is False
    assert "browser-prepare" in detail.lower()
    # Only the single bare ``auth browser`` call; no ``browser-prepare``, no retry.
    argv_calls = [record["argv"] for record in _read_recording_report(tmp_path)]
    assert argv_calls == [["auth", "browser", "slack", "--strict"]]


def test_auth_prepare_invokes_prepare_with_json_payload(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_prepare("google-gmail", "client-id-123", "secret-xyz")

    assert is_success is True
    assert detail == ""
    assert _read_single_prepare_payload(tmp_path, "google-gmail") == {
        "clientId": "client-id-123",
        "clientSecret": "secret-xyz",
    }


def test_auth_prepare_reports_failure_on_non_zero_exit(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=1, stderr="prepare failed")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_prepare("google-gmail", "id", "secret")

    assert is_success is False
    assert detail == "prepare failed"


def test_minds_google_oauth_services_excludes_directions() -> None:
    # google-directions authenticates with an API key (latchkey ``set`` auth),
    # not OAuth, so it must never be routed through the Imbue Studio OAuth client.
    assert "google-directions" not in MINDS_GOOGLE_OAUTH_SERVICES
    assert "google-gmail" in MINDS_GOOGLE_OAUTH_SERVICES


def test_auth_clear_invokes_clear_with_yes_flag(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_clear("google-sheets")

    assert is_success is True
    assert detail == ""
    argv_calls = [record["argv"] for record in _read_recording_report(tmp_path)]
    assert argv_calls == [["auth", "clear", "-y", "google-sheets"]]


def test_auth_clear_all_passes_all_flag(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    latchkey.auth_clear("google-sheets", is_all=True)

    argv_calls = [record["argv"] for record in _read_recording_report(tmp_path)]
    assert argv_calls == [["auth", "clear", "-y", "google-sheets", "--all"]]


def test_auth_clear_account_passes_account_flag(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    latchkey.auth_clear("slack", account="hynek@imbue-ai")

    argv_calls = [record["argv"] for record in _read_recording_report(tmp_path)]
    assert argv_calls == [["auth", "clear", "-y", "slack", "--account", "hynek@imbue-ai"]]


def test_auth_set_credentials_passes_the_argv_through_verbatim(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_set_credentials(
        "aws",
        ("--account", "alice@x", "auth", "set-nocurl", "aws", "AKIA-6612", "shh-4093"),
    )

    assert is_success is True
    assert detail == ""
    assert [record["argv"] for record in _read_recording_report(tmp_path)] == [
        ["--account", "alice@x", "auth", "set-nocurl", "aws", "AKIA-6612", "shh-4093"]
    ]
    # The credential command must run against the pinned credential store.
    assert _read_recording_report(tmp_path)[0]["env_LATCHKEY_DIRECTORY"] == str(tmp_path)


def test_auth_set_credentials_reports_the_failure_detail(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=1, stderr="Error: Unknown service: aws")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_set_credentials("aws", ("auth", "set-nocurl", "aws", "x", "y"))

    assert is_success is False
    assert detail == "Error: Unknown service: aws"


def _make_env_recording_binary(tmp_path: Path, *, exit_code: int = 0, stderr: str = "") -> Path:
    """Fake latchkey CLI that records argv and the LATCHKEY_EPHEMERAL_BROWSER env var per call."""
    script = tmp_path / "latchkey"
    report_path = tmp_path / "latchkey_report.jsonl"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"with open({str(report_path)!r}, 'a') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], "
        "'env_ephemeral': os.environ.get('LATCHKEY_EPHEMERAL_BROWSER', '')}) + '\\n')\n"
        f"if {stderr!r}:\n"
        f"    sys.stderr.write({stderr!r})\n"
        f"sys.exit({exit_code})\n"
    )
    script.chmod(0o755)
    return script


def test_add_account_runs_ephemeral_auth_browser(tmp_path: Path) -> None:
    """Where the sign-in takes the account logged in, adding one needs latchkey's own browser, started fresh."""
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.add_account("slack")

    assert is_success is True
    assert detail == ""
    records = _read_recording_report(tmp_path)
    # In ephemeral mode add_account (re-)prepares before signing in, so a new
    # account is never bound to a client/session left by an earlier one.
    assert [record["argv"] for record in records] == [
        ["auth", "browser-prepare", "slack"],
        ["auth", "browser", "slack", "--strict"],
    ]
    # The ephemeral-browser env var is set on every call so the sign-in starts
    # from a fresh session.
    assert all(record["env_ephemeral"] == "1" for record in records)


def test_add_account_in_the_system_browser_signs_in_to_google_against_a_renewed_minds_client(tmp_path: Path) -> None:
    """Google asks which account to use, so its new account is signed in where the user's accounts already are."""
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.add_account("google-gmail", is_system_browser=True)

    assert is_success is True
    assert detail == ""
    records = _read_recording_report(tmp_path)
    assert [record["argv"] for record in records] == [
        _MINDS_PREPARE_ARGV,
        ["auth", "browser", "google-gmail", "--strict", "--system"],
    ]
    # Latchkey refuses the system browser together with the ephemeral mode.
    assert all(record["env_ephemeral"] == "" for record in records)


def test_add_account_in_the_system_browser_surfaces_a_failed_google_sign_in(tmp_path: Path) -> None:
    binary = _make_google_oauth_binary(tmp_path, does_minds_login_succeed=False)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.add_account("google-gmail", is_system_browser=True)

    assert is_success is False
    assert detail == "minds consent declined"
    assert _read_argv_calls(tmp_path) == [
        _MINDS_PREPARE_ARGV,
        ["auth", "browser", "google-gmail", "--strict", "--system"],
    ]


def test_add_account_refuses_the_system_browser_where_the_sign_in_takes_the_account_logged_in(tmp_path: Path) -> None:
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    with pytest.raises(LatchkeyError, match="cannot be added to 'notion-mcp' in the system browser"):
        latchkey.add_account("notion-mcp", is_system_browser=True)
    assert not (tmp_path / "latchkey_report.jsonl").exists()


_GITHUB_SIGN_IN_ARGV = ["auth", "browser", "github", "--strict"]
# The sign-in through the GitHub app: the app rides the command, as the preparation of that one sign-in.
_GITHUB_APP_SIGN_IN_ARGV = [
    *_GITHUB_SIGN_IN_ARGV,
    LATCHKEY_WITH_PREPARATION_FLAG,
    json.dumps(
        {
            "clientId": STUDIO_GITHUB_APP_CLIENT_ID,
            "clientSecret": STUDIO_GITHUB_APP_CLIENT_SECRET,
            "redirectUri": MINDS_OAUTH_REDIRECT_URI,
        }
    ),
]


@pytest.mark.parametrize(
    ("is_ephemeral", "is_system_browser", "sign_in_argv"),
    [
        pytest.param(False, False, _GITHUB_APP_SIGN_IN_ARGV, id="browser-latchkey-drives"),
        pytest.param(False, True, [*_GITHUB_APP_SIGN_IN_ARGV, "--system"], id="system-browser"),
        pytest.param(True, False, _GITHUB_APP_SIGN_IN_ARGV, id="empty-browser"),
    ],
)
def test_a_github_app_sign_in_hands_the_app_to_that_one_sign_in_in_the_browser_asked_for(
    tmp_path: Path, is_ephemeral: bool, is_system_browser: bool, sign_in_argv: list[str]
) -> None:
    """The app is never registered with ``auth prepare``, which would leave it in the store for every later sign-in."""
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser_github_app(
        is_ephemeral=is_ephemeral, is_system_browser=is_system_browser
    )

    assert is_success is True
    assert detail == ""
    (sign_in_record,) = _read_recording_report(tmp_path)
    assert sign_in_record["argv"] == sign_in_argv
    assert sign_in_record["env_ephemeral"] == ("1" if is_ephemeral else "")


def test_a_github_app_sign_in_that_fails_reports_what_latchkey_said(tmp_path: Path) -> None:
    binary = _make_env_recording_binary(tmp_path, exit_code=1, stderr="the window was closed")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser_github_app(is_ephemeral=False, is_system_browser=True)

    assert is_success is False
    assert detail == "the window was closed"


def test_a_github_app_sign_in_refuses_an_ephemeral_system_browser_before_running_anything(tmp_path: Path) -> None:
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    with pytest.raises(LatchkeyError, match="cannot be both ephemeral and run in the system browser"):
        latchkey.auth_browser_github_app(is_ephemeral=True, is_system_browser=True)

    assert not (tmp_path / "latchkey_report.jsonl").exists()


def test_githubs_app_method_runs_the_sign_in_through_the_github_app(tmp_path: Path) -> None:
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, _detail = latchkey.auth_browser_by_method(
        "github", SignInMethod.APP, is_ephemeral=False, is_system_browser=True
    )

    assert is_success is True
    assert _read_argv_calls(tmp_path) == [[*_GITHUB_APP_SIGN_IN_ARGV, "--system"]]


def test_every_method_a_service_is_listed_with_has_a_sign_in(tmp_path: Path) -> None:
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    for service_name, methods in SIGN_IN_METHODS_BY_SERVICE.items():
        for method in methods:
            is_success, _detail = latchkey.auth_browser_by_method(
                service_name, method, is_ephemeral=False, is_system_browser=False
            )
            assert is_success is True


def test_a_method_the_service_does_not_have_is_refused_before_anything_runs(tmp_path: Path) -> None:
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    with pytest.raises(LatchkeyError, match="'slack' is not signed in to by the method APP"):
        latchkey.auth_browser_by_method("slack", SignInMethod.APP, is_ephemeral=False, is_system_browser=False)

    assert not (tmp_path / "latchkey_report.jsonl").exists()


@pytest.mark.parametrize(
    ("service_name", "is_account_chosen"),
    [
        ("google-gmail", True),
        ("google-calendar", True),
        # An API-key service: it has no browser sign-in at all.
        ("google-directions", False),
        ("notion-mcp", False),
        ("ramp", False),
        ("slack", False),
    ],
)
def test_is_account_chosen_in_system_browser_login_holds_for_google_oauth_services_only(
    service_name: str, is_account_chosen: bool
) -> None:
    assert is_account_chosen_in_system_browser_login(service_name) is is_account_chosen


@pytest.mark.parametrize(
    ("sign_in", "expected_calls"),
    [
        pytest.param(lambda latchkey: latchkey.auth_browser("github"), [_GITHUB_SIGN_IN_ARGV], id="first-account"),
        pytest.param(
            # An account that holds the app's tokens carries the app, so naming it would authorize the app again.
            lambda latchkey: latchkey.auth_browser("github", account="octocat"),
            [_GITHUB_SIGN_IN_ARGV],
            id="stored-account",
        ),
        pytest.param(
            lambda latchkey: latchkey.add_account("github"),
            [["auth", "browser-prepare", "github"], _GITHUB_SIGN_IN_ARGV],
            id="new-account",
        ),
    ],
)
def test_a_github_sign_in_names_no_app_and_no_account_unless_asked_for_the_app(
    tmp_path: Path, sign_in: Callable[[Latchkey], tuple[bool, str]], expected_calls: list[list[str]]
) -> None:
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, _detail = sign_in(latchkey)

    assert is_success is True
    assert _read_argv_calls(tmp_path) == expected_calls


def test_auth_browser_refuses_an_ephemeral_system_browser_sign_in(tmp_path: Path) -> None:
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    with pytest.raises(LatchkeyError, match="cannot be both ephemeral"):
        latchkey.auth_browser("google-gmail", is_ephemeral=True, is_system_browser=True)
    with pytest.raises(LatchkeyError, match="cannot be both ephemeral"):
        latchkey.auth_browser_login("google-gmail", is_ephemeral=True, is_system_browser=True)
    assert not (tmp_path / "latchkey_report.jsonl").exists()


def test_add_account_non_google_failure_surfaces_error(tmp_path: Path) -> None:
    # Every call fails; the browser-prepare step fails first, so its error is
    # surfaced as-is.
    binary = _make_env_recording_binary(tmp_path, exit_code=1, stderr="user cancelled")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.add_account("slack")

    assert is_success is False
    assert detail == "user cancelled"
    # The prepare step fails, so the sign-in is never attempted, and a
    # non-Google service never gets the Imbue Studio Google OAuth client registered.
    assert [record["argv"] for record in _read_recording_report(tmp_path)] == [["auth", "browser-prepare", "slack"]]


def test_add_account_failure_detail_is_condensed_to_the_error_line(tmp_path: Path) -> None:
    """A latchkey CLI crash dump is condensed to its meaningful line for the UI.

    The detail travels verbatim into the settings page / permission dialogs,
    so a raw Node.js uncaught-exception dump (internal frames, ``Call log:``,
    the stack) must not surface there -- only the error message itself.
    """
    crash_dump = (
        "node:internal/process/promises:394\n"
        "          triggerUncaughtException(err, true /* fromPromise */);\n"
        "          ^\n"
        'page.goto: Navigation to "https://app.todoist.com/x" is interrupted\n'
        "Call log:\n"
        '- navigating to "https://app.todoist.com/x", waiting until "load"\n'
        "    at TodoistServiceSession.performBrowserFollowup (/x/todoist.js:43:20)\n"
        " { name: 'Error' }\n"
        "Node.js v24.15.0"
    )
    binary = _make_env_recording_binary(tmp_path, exit_code=1, stderr=crash_dump)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.add_account("todoist")

    assert is_success is False
    assert detail == 'page.goto: Navigation to "https://app.todoist.com/x" is interrupted'


def test_summarize_latchkey_failure_prefers_explicit_error_lines() -> None:
    dump = "some noise line\nError: No credentials found for todoist\nmore noise"
    assert summarize_latchkey_failure(dump, fallback="f") == "Error: No credentials found for todoist"


def test_summarize_latchkey_failure_falls_back_when_only_noise() -> None:
    dump = "node:internal/process/promises:394\n    at foo (/x.js:1:1)\n^\nNode.js v24.15.0"
    assert summarize_latchkey_failure(dump, fallback="latchkey auth browser failed") == "latchkey auth browser failed"


def test_summarize_latchkey_failure_caps_the_summary_length() -> None:
    long_line = "Error: " + "x" * 500
    summary = summarize_latchkey_failure(long_line, fallback="f")
    assert len(summary) <= 300
    assert summary.endswith("…")


def test_add_account_google_failure_with_minds_client_is_surfaced(tmp_path: Path) -> None:
    """Ephemeral add-account signs in with the Imbue Studio client only: a failure there ends the flow."""
    binary = _make_google_oauth_binary(tmp_path, does_minds_login_succeed=False)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.add_account("google-gmail")

    assert is_success is False
    assert detail == "minds consent declined"
    argv_calls = _read_argv_calls(tmp_path)
    assert argv_calls == [
        _MINDS_PREPARE_ARGV,
        ["auth", "browser", "google-gmail", "--strict"],
    ]
    # The failed Imbue Studio preparation is left in place; it is not cleared (which
    # would wipe other accounts' credentials).
    assert ["auth", "clear", "-y", "google-gmail", "--all"] not in argv_calls


def _make_google_oauth_binary(
    tmp_path: Path,
    *,
    is_client_preregistered: bool = False,
    does_minds_prepare_succeed: bool = True,
    does_minds_login_succeed: bool = True,
    does_preregistered_login_succeed: bool = True,
) -> Path:
    """Build a fake latchkey CLI that models the google OAuth client lifecycle.

    A marker file records which client is registered: ``auth prepare`` writes
    ``minds``, ``auth clear`` removes it, and an optional pre-existing client
    starts as ``preregistered``. ``auth browser`` fails asking for
    ``browser-prepare`` when nothing is registered, and otherwise succeeds or
    fails per the registered client's configured outcome. A Google service is
    never self-set-up, so ``auth browser-prepare`` is unexpected and exits 2
    like any other unknown command. Every invocation appends its argv to the
    shared recording report.
    """
    script = tmp_path / "latchkey"
    report_path = tmp_path / "latchkey_report.jsonl"
    marker_path = tmp_path / "client_marker"
    if is_client_preregistered:
        marker_path.write_text("preregistered")
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "argv = sys.argv[1:]\n"
        f"report_path = {str(report_path)!r}\n"
        f"marker_path = {str(marker_path)!r}\n"
        "with open(report_path, 'a') as handle:\n"
        "    handle.write(json.dumps({'argv': argv}) + '\\n')\n"
        "marker = open(marker_path).read() if os.path.exists(marker_path) else ''\n"
        "if argv[:2] == ['auth', 'prepare']:\n"
        f"    if {does_minds_prepare_succeed}:\n"
        "        open(marker_path, 'w').write('minds')\n"
        "        sys.exit(0)\n"
        "    sys.stderr.write('minds prepare failed')\n"
        "    sys.exit(1)\n"
        "if argv[:2] == ['auth', 'clear']:\n"
        "    if os.path.exists(marker_path):\n"
        "        os.remove(marker_path)\n"
        "    sys.exit(0)\n"
        "if argv[:2] == ['auth', 'browser']:\n"
        "    service = argv[2] if len(argv) > 2 else '<svc>'\n"
        "    if marker == '':\n"
        "        sys.stderr.write(\n"
        "            'Error: Service ' + service + ' requires preparation first. '\n"
        '            "Run \'latchkey auth browser-prepare " + service + "\' before logging in.\\n"\n'
        "        )\n"
        "        sys.exit(1)\n"
        f"    if marker == 'minds' and not {does_minds_login_succeed}:\n"
        "        sys.stderr.write('minds consent declined')\n"
        "        sys.exit(1)\n"
        f"    if marker == 'preregistered' and not {does_preregistered_login_succeed}:\n"
        "        sys.stderr.write('token expired')\n"
        "        sys.exit(1)\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    script.chmod(0o755)
    return script


def _read_argv_calls(tmp_path: Path) -> list[object]:
    return [record["argv"] for record in _read_recording_report(tmp_path)]


# The exact ``auth prepare`` invocation we expect for the client Imbue Studio provides.
_MINDS_PREPARE_ARGV = [
    "auth",
    "prepare",
    "google-gmail",
    json.dumps({"clientId": MINDS_GOOGLE_OAUTH_CLIENT_ID, "clientSecret": MINDS_GOOGLE_OAUTH_CLIENT_SECRET}),
]


def test_auth_browser_google_registers_minds_client_then_signs_in(tmp_path: Path) -> None:
    """No client registered: register the Imbue Studio client and sign in; no clear, no self-setup."""
    binary = _make_google_oauth_binary(tmp_path)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("google-gmail")

    assert is_success is True
    assert detail == ""
    assert _read_argv_calls(tmp_path) == [
        ["auth", "browser", "google-gmail", "--strict"],
        _MINDS_PREPARE_ARGV,
        ["auth", "browser", "google-gmail", "--strict"],
    ]


def test_auth_browser_google_minds_sign_in_failure_is_surfaced_without_self_setup(tmp_path: Path) -> None:
    """The Imbue Studio client registers but its sign-in fails: the failure is returned; no second browser flow."""
    binary = _make_google_oauth_binary(tmp_path, does_minds_login_succeed=False)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("google-gmail")

    assert is_success is False
    assert detail == "minds consent declined"
    argv_calls = _read_argv_calls(tmp_path)
    assert argv_calls == [
        ["auth", "browser", "google-gmail", "--strict"],
        _MINDS_PREPARE_ARGV,
        ["auth", "browser", "google-gmail", "--strict"],
    ]
    # The Imbue Studio preparation is left in place for the next attempt to sign in
    # against; clearing it would also wipe other accounts' credentials.
    assert ["auth", "clear", "-y", "google-gmail", "--all"] not in argv_calls


def test_auth_browser_google_minds_prepare_failure_is_surfaced_without_sign_in(tmp_path: Path) -> None:
    """If registering the Imbue Studio client fails, no sign-in is attempted and the failure is returned."""
    binary = _make_google_oauth_binary(tmp_path, does_minds_prepare_succeed=False)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("google-gmail")

    assert is_success is False
    assert detail == "minds prepare failed"
    argv_calls = _read_argv_calls(tmp_path)
    assert argv_calls == [
        ["auth", "browser", "google-gmail", "--strict"],
        _MINDS_PREPARE_ARGV,
    ]
    # We never registered our client, so nothing of ours is cleared.
    assert ["auth", "clear", "-y", "google-gmail", "--all"] not in argv_calls


def test_auth_browser_google_already_registered_signs_in_with_one_call(tmp_path: Path) -> None:
    """A pre-existing working client signs in with a single call: no prepare, no clear."""
    binary = _make_google_oauth_binary(tmp_path, is_client_preregistered=True)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("google-gmail")

    assert is_success is True
    assert detail == ""
    assert _read_argv_calls(tmp_path) == [["auth", "browser", "google-gmail", "--strict"]]


def test_auth_browser_google_existing_client_failure_is_never_cleared(tmp_path: Path) -> None:
    """A registered client that is not ours, whose sign-in fails, is returned as-is and never cleared."""
    binary = _make_google_oauth_binary(
        tmp_path,
        is_client_preregistered=True,
        does_preregistered_login_succeed=False,
    )
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("google-gmail")

    assert is_success is False
    assert detail == "token expired"
    argv_calls = _read_argv_calls(tmp_path)
    # The pre-existing client is preserved: no prepare and no clear, because we
    # only ever touch a client we registered ourselves.
    assert argv_calls == [["auth", "browser", "google-gmail", "--strict"]]
    assert ["auth", "clear", "-y", "google-gmail", "--all"] not in argv_calls


def _redirect_prepare_argv(service_name: str) -> list[str]:
    """The exact ``auth prepare`` invocation that pins the redirect URI Imbue Studio hosts for a service."""
    return ["auth", "prepare", service_name, json.dumps({"redirectUri": MINDS_OAUTH_REDIRECT_URI})]


_NOTION_MCP_REDIRECT_PREPARE_ARGV = _redirect_prepare_argv("notion-mcp")

_CUSTOM_SERVICE_NAME = custom_service_name("mcp.example.com", "https")

_MCP_LOGIN_FLOW_PARAMS: dict[str, JsonValue] = {
    "mcpEndpoint": "https://mcp.example.com/mcp",
    "tokenEndpoint": "https://mcp.example.com/token",
    "registrationEndpoint": "https://mcp.example.com/register",
}

_COOKIE_CAPTURE_LOGIN_FLOW_PARAMS: dict[str, JsonValue] = {"cookieKeys": ["session"]}


def _build_custom_service_registration_with_login(
    login_flow: LoginFlow, params: dict[str, JsonValue]
) -> dict[str, JsonValue]:
    """The registration of a custom service on ``mcp.example.com`` that signs in through ``login_flow``."""
    return build_custom_service_registration(
        "mcp.example.com",
        "https",
        login_url="https://mcp.example.com/authorize",
        login_flow=login_flow,
        login_flow_params=params,
    )


def _register_custom_service_with_login(tmp_path: Path, login_flow: LoginFlow, params: dict[str, JsonValue]) -> str:
    """Register a custom service on ``mcp.example.com`` that signs in through ``login_flow``, and return its name."""
    registration = _build_custom_service_registration_with_login(login_flow, params)
    write_custom_service_registration(tmp_path, _CUSTOM_SERVICE_NAME, registration)
    return _CUSTOM_SERVICE_NAME


@pytest.mark.parametrize(
    "service_name,is_expected_mcp",
    [
        ("notion-mcp", True),
        ("airtable-mcp", True),
        ("notion", False),
        ("slack", False),
        ("google-gmail", False),
        ("dropbox", False),
    ],
)
def test_is_mcp_oauth_service_recognizes_a_builtin_mcp_service_by_its_name(
    service_name: str, is_expected_mcp: bool
) -> None:
    assert is_mcp_oauth_service(service_name, {}) is is_expected_mcp


def test_is_mcp_oauth_service_goes_by_the_login_flow_of_a_registered_service() -> None:
    token_service_name = custom_service_name("token.example.com", "https")
    registered_services: dict[str, JsonValue] = {
        _CUSTOM_SERVICE_NAME: _build_custom_service_registration_with_login(LoginFlow.MCP, _MCP_LOGIN_FLOW_PARAMS),
        # Named like a builtin MCP service, but its own login flow is what counts.
        "my-mcp": _build_custom_service_registration_with_login(
            LoginFlow.COOKIE_CAPTURE, _COOKIE_CAPTURE_LOGIN_FLOW_PARAMS
        ),
        token_service_name: build_custom_service_registration("token.example.com", "https"),
    }

    assert is_mcp_oauth_service(_CUSTOM_SERVICE_NAME, registered_services) is True
    assert is_mcp_oauth_service("my-mcp", registered_services) is False
    assert is_mcp_oauth_service(token_service_name, registered_services) is False
    assert is_mcp_oauth_service("notion-mcp", registered_services) is True


def test_auth_prepare_redirect_uri_invokes_prepare_with_redirect_payload(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_prepare_redirect_uri("notion-mcp", "https://example.test/callback/")

    assert is_success is True
    assert detail == ""
    assert _read_single_prepare_payload(tmp_path, "notion-mcp") == {"redirectUri": "https://example.test/callback/"}


def test_auth_browser_notion_mcp_pins_minds_redirect_uri_before_first_sign_in(tmp_path: Path) -> None:
    """Notion MCP registers its client at sign-in, so the redirect URI is pinned before the bare sign-in."""
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("notion-mcp")

    assert is_success is True
    assert detail == ""
    assert _read_argv_calls(tmp_path) == [
        _NOTION_MCP_REDIRECT_PREPARE_ARGV,
        ["auth", "browser", "notion-mcp", "--strict"],
    ]


def test_auth_browser_notion_mcp_failed_redirect_pin_fails_without_signing_in(tmp_path: Path) -> None:
    """A loopback sign-in is what the pin exists to avoid, so a failed pin is a failed sign-in."""
    binary = _make_recording_binary(tmp_path, exit_code=1, stderr="Error: notion-mcp: redirectUri: Unrecognized key")
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("notion-mcp")

    assert is_success is False
    assert detail == "Error: notion-mcp: redirectUri: Unrecognized key"
    assert _read_argv_calls(tmp_path) == [_NOTION_MCP_REDIRECT_PREPARE_ARGV]


def test_auth_browser_notion_mcp_re_sign_in_of_stored_account_does_not_re_pin(tmp_path: Path) -> None:
    """With ``--account`` latchkey reuses that account's stored client and redirect URI, not the preparation."""
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, _detail = latchkey.auth_browser("notion-mcp", account="jane@example.com:Acme")

    assert is_success is True
    assert _read_argv_calls(tmp_path) == [
        ["auth", "browser", "notion-mcp", "--strict", "--account", "jane@example.com:Acme"]
    ]


def test_add_account_notion_mcp_pins_redirect_uri_before_ephemeral_sign_in(tmp_path: Path) -> None:
    binary = _make_env_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.add_account("notion-mcp")

    assert is_success is True
    assert detail == ""
    records = _read_recording_report(tmp_path)
    assert [record["argv"] for record in records] == [
        _NOTION_MCP_REDIRECT_PREPARE_ARGV,
        ["auth", "browser-prepare", "notion-mcp"],
        ["auth", "browser", "notion-mcp", "--strict"],
    ]
    # Only the browser flows run from a fresh session; pinning the redirect
    # URI opens no browser.
    assert [record["env_ephemeral"] for record in records] == ["", "1", "1"]


def test_auth_browser_pins_minds_redirect_uri_for_any_builtin_mcp_service(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))

    is_success, detail = latchkey.auth_browser("airtable-mcp", is_system_browser=True)

    assert is_success is True
    assert detail == ""
    assert _read_argv_calls(tmp_path) == [
        _redirect_prepare_argv("airtable-mcp"),
        ["auth", "browser", "airtable-mcp", "--strict", "--system"],
    ]


def test_auth_browser_pins_minds_redirect_uri_for_a_custom_service_with_the_mcp_login_flow(tmp_path: Path) -> None:
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    service_name = _register_custom_service_with_login(tmp_path, LoginFlow.MCP, _MCP_LOGIN_FLOW_PARAMS)

    is_success, detail = latchkey.auth_browser(service_name, is_system_browser=True)

    assert is_success is True
    assert detail == ""
    assert _read_argv_calls(tmp_path) == [
        _redirect_prepare_argv(service_name),
        ["auth", "browser", service_name, "--strict", "--system"],
    ]


def test_auth_browser_does_not_pin_a_redirect_uri_for_a_custom_service_with_a_capture_login_flow(
    tmp_path: Path,
) -> None:
    """Latchkey refuses a preparation for the capture flows, which involve no OAuth redirect at all."""
    binary = _make_recording_binary(tmp_path, exit_code=0)
    latchkey = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(binary))
    service_name = _register_custom_service_with_login(
        tmp_path, LoginFlow.COOKIE_CAPTURE, _COOKIE_CAPTURE_LOGIN_FLOW_PARAMS
    )

    is_success, _detail = latchkey.auth_browser(service_name)

    assert is_success is True
    assert _read_argv_calls(tmp_path) == [["auth", "browser", service_name, "--strict"]]


def test_import_chrome_browser_state_reports_a_clean_exit_as_success(tmp_path: Path) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()

    assert manager.import_chrome_browser_state() == ChromeImportOutcome(is_success=True, detail="")


def test_import_chrome_browser_state_surfaces_latchkeys_reason_on_failure(tmp_path: Path) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    (tmp_path / "no-chrome").write_text("")
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()

    outcome = manager.import_chrome_browser_state()

    assert outcome.is_success is False
    assert outcome.error_code is None
    assert "Google Chrome is not installed" in outcome.detail


def test_import_chrome_browser_state_carries_the_code_of_an_unreadable_profile(tmp_path: Path) -> None:
    fake_binary = _make_fake_latchkey_binary(tmp_path)
    (tmp_path / "chrome-unreadable").write_text("")
    manager = Latchkey(latchkey_directory=tmp_path, latchkey_binary=str(fake_binary))
    manager.initialize()

    outcome = manager.import_chrome_browser_state()

    assert outcome.is_success is False
    assert outcome.error_code is LatchkeyErrorCode.CHROME_PROFILE_NOT_READABLE
    # The sentence, not the JSON line it arrived in.
    assert outcome.detail == "The Google Chrome profile at /Users/me/Chrome/Default could not be read: EPERM."


def test_parse_coded_latchkey_failure_reads_the_json_line_among_other_output() -> None:
    raw = (
        "(node:123) Warning: something\n"
        '{"errorCode":"CHROME_PROFILE_NOT_READABLE","errorMessage":"The profile could not be read."}\n'
    )
    failure = parse_coded_latchkey_failure(raw)
    assert failure is not None
    assert failure == CodedLatchkeyFailure(
        code="CHROME_PROFILE_NOT_READABLE", message="The profile could not be read."
    )
    assert failure.known_code is LatchkeyErrorCode.CHROME_PROFILE_NOT_READABLE


def test_parse_coded_latchkey_failure_does_not_depend_on_the_object_fitting_one_line() -> None:
    raw = (
        "(node:123) ExperimentalWarning: something\n"
        "{\n"
        '  "errorCode": "CHROME_PROFILE_NOT_READABLE",\n'
        '  "errorMessage": "The profile could not be read: EPERM,\\n  operation not permitted."\n'
        "}\n"
        "trailing output\n"
    )
    assert parse_coded_latchkey_failure(raw) == CodedLatchkeyFailure(
        code="CHROME_PROFILE_NOT_READABLE", message="The profile could not be read: EPERM,\n  operation not permitted."
    )


def test_parse_coded_latchkey_failure_ignores_output_that_is_not_a_coded_failure() -> None:
    assert parse_coded_latchkey_failure("Error: Google Chrome is not installed.") is None
    assert parse_coded_latchkey_failure("{ not json\n{}\n") is None
    assert parse_coded_latchkey_failure('{"errorCode": 5, "errorMessage": "x"}') is None
    # Names the key but is no JSON object: a crash dump quoting the source.
    assert parse_coded_latchkey_failure('throw new CodedError({ "errorCode": code })') is None


def test_parse_coded_latchkey_failure_keeps_a_code_this_package_does_not_know() -> None:
    failure = parse_coded_latchkey_failure('{"errorCode":"SOMETHING_NEW","errorMessage":"A newer latchkey said so."}')
    assert failure is not None
    assert failure == CodedLatchkeyFailure(code="SOMETHING_NEW", message="A newer latchkey said so.")
    assert failure.known_code is None


def test_foreign_store_directory_shares_the_desktops_plugins_so_their_credential_types_can_be_read(
    tmp_path: Path,
) -> None:
    """A credential whose type a plugin defines is readable only beside that plugin, so the scratch store links them in."""
    latchkey_directory = tmp_path / "latchkey"
    (plugins_dir(latchkey_directory) / "strava").mkdir(parents=True)
    store = EncryptedCredentialStore(content=b"encrypted", data_format_version="7")

    with _foreign_store_directory(store, latchkey_directory) as store_directory:
        assert (store_directory / CREDENTIALS_STORE_FILENAME).read_bytes() == b"encrypted"
        assert (store_directory / UPSTREAM_DATA_FORMAT_VERSION_FILENAME).read_text() == "7"
        link = plugins_dir(store_directory)
        assert link.is_symlink()
        assert link.resolve() == plugins_dir(latchkey_directory).resolve()
        assert (link / "strava").is_dir()

    assert not store_directory.exists()
    assert (plugins_dir(latchkey_directory) / "strava").is_dir()


def test_foreign_store_directory_links_no_plugins_when_the_desktop_has_none(tmp_path: Path) -> None:
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    store = EncryptedCredentialStore(content=b"encrypted", data_format_version="7")

    with _foreign_store_directory(store, latchkey_directory) as store_directory:
        assert sorted(path.name for path in store_directory.iterdir()) == sorted(
            [CREDENTIALS_STORE_FILENAME, UPSTREAM_DATA_FORMAT_VERSION_FILENAME]
        )


def test_foreign_store_directory_reaches_the_plugins_of_a_latchkey_directory_given_relatively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scratch store lives elsewhere, so a target relative to the working directory would point at nothing from it."""
    (plugins_dir(tmp_path / "latchkey") / "strava").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    store = EncryptedCredentialStore(content=b"encrypted", data_format_version="7")

    with _foreign_store_directory(store, Path("latchkey")) as store_directory:
        assert (plugins_dir(store_directory) / "strava").is_dir()
