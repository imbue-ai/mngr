import json
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2
import pytest
from flask.testing import FlaskClient

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.model_update import to_update
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.agent_creator import AgentCreator
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import add_modal_connection_for_test
from imbue.minds.desktop_client.conftest import associate_hosted_workspace
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import build_desktop_client_with_accounts
from imbue.minds.desktop_client.conftest import lock_account_for_test
from imbue.minds.desktop_client.conftest import make_connection_store_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_resolver_with_data
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.conftest import push_remote_workspace_record
from imbue.minds.desktop_client.conftest import unlock_account_with_master_password_for_test
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.primitives import ConnectionBackend
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.connections.primitives import provider_instance_name_for_connection
from imbue.minds.desktop_client.local_prerequisites import CommandProbeResult
from imbue.minds.desktop_client.mock_local_prerequisites_test import FakeHostProbe
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRecord
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRequest
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptState
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptStore
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.testing import DOORWAY_DEFAULT_CLIENT_ENV_CONFIG
from imbue.minds.desktop_client.testing import DOORWAY_OFFERING_CLIENT_ENV_CONFIG
from imbue.minds.desktop_client.testing import FIXED_WELCOME_CHAT_SEED_BODY
from imbue.minds.desktop_client.testing import answering_forward
from imbue.minds.desktop_client.testing import forward_supervisor_holding_the_doorway_package
from imbue.minds.desktop_client.testing import install_stub_mngr_on_path
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import make_fake_workspace_service_forward_route
from imbue.minds.desktop_client.testing import mngr_create_stub_body
from imbue.minds.desktop_client.testing import scripted_workspace_probe_server
from imbue.minds.desktop_client.testing import too_new_workspace_forward
from imbue.minds.desktop_client.testing import welcome_chat_seed_body_sent_through_mngr_exec
from imbue.minds.desktop_client.testing import write_dead_destroy_marker
from imbue.minds.desktop_client.ui_api_create import RETRY_CONNECTION_REMOVED_REASON
from imbue.minds.desktop_client.ui_models import ErrorRemedy
from imbue.minds.desktop_client.welcome_chat import WelcomeChatSeeder
from imbue.minds.desktop_client.workspace_defaults import DEFAULT_WORKSPACE_TEMPLATE_GIT_URL
from imbue.minds.desktop_client.workspace_defaults import FALLBACK_BRANCH
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_CODE
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_PATH
from imbue.minds.primitives import CreateAttemptId
from imbue.minds.primitives import LaunchMode
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.testing import capture_loguru


def test_create_area_routes_require_a_session_cookie(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=False)
    for path in (
        "/ui/api/create/form-defaults",
        "/ui/api/create/landing-extras",
        f"/ui/api/create/attempts/{CreateAttemptId.generate()}",
    ):
        response = client.get(path)
        assert response.status_code == 401, path
    seeded = client.post(f"/ui/api/create/attempts/{CreateAttemptId.generate()}/welcome-chat")
    assert seeded.status_code == 401
    landed = client.post(
        f"/ui/api/create/attempts/{CreateAttemptId.generate()}/welcome-chat/landing",
        json={"landing": "ON_SCREEN", "waited_ms": 1},
    )
    assert landed.status_code == 401


def test_form_defaults_exclude_connection_only_launch_modes_and_carry_region_context(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get("/ui/api/create/form-defaults")

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    assert "IMBUE_CLOUD" in payload["launch_modes"]
    assert "AWS" not in payload["launch_modes"]
    assert "GCP" not in payload["launch_modes"]
    assert "AZURE" not in payload["launch_modes"]
    assert "MODAL" not in payload["launch_modes"]
    assert payload["selected_launch_mode"] == "IMBUE_CLOUD"
    assert len(payload["docker_runtimes"]) > 0
    assert payload["selected_docker_runtime"] in payload["docker_runtimes"]
    # The connection backends merge into the same region machinery the form JS reads.
    assert set(payload["region_options_by_launch_mode"]) >= {"IMBUE_CLOUD", "VULTR", "MODAL", "AWS", "GCP", "AZURE"}
    assert payload["region_selected_by_launch_mode"]["AWS"] in payload["region_options_by_launch_mode"]["AWS"]
    # Modal places per create, so its connection rows read a region picker from the same tables,
    # led by the two placement choices and defaulting to no constraint at all.
    assert payload["region_options_by_launch_mode"]["MODAL"][:2] == ["any", "nearest"]
    assert payload["region_selected_by_launch_mode"]["MODAL"] == "any"
    assert payload["default_instance_type_by_backend"]["AWS"]
    # The modes sized by numbers each offer a default size (the clouds their root disk alone); the others offer none.
    assert set(payload["machine_size_defaults_by_launch_mode"]) == {"DOCKER", "LIMA", "MODAL", "AWS", "GCP", "AZURE"}
    assert payload["machine_size_defaults_by_launch_mode"]["AWS"] == {
        "cpu_count": None,
        "memory_gb": None,
        "disk_gb": 50,
    }
    assert payload["machine_size_defaults_by_launch_mode"]["DOCKER"] == {
        "cpu_count": 4,
        "memory_gb": 8,
        "disk_gb": None,
    }
    assert payload["machine_size_defaults_by_launch_mode"]["LIMA"]["disk_gb"] == 100
    assert payload["color"].startswith("#")
    assert payload["prefill"] is None
    assert payload["account"] is None


def _two_cpu_docker_host() -> FakeHostProbe:
    """A Linux machine whose Docker daemon answers, with runc only and two CPUs."""
    return FakeHostProbe(
        system="Linux",
        executables=frozenset({"docker"}),
        result_by_command={
            "docker version --format {{.Server.Version}}": CommandProbeResult(returncode=0, stdout="28.1.0\n"),
            "docker info --format {{json .Runtimes}}": CommandProbeResult(returncode=0, stdout='{"runc":{}}\n'),
            "docker info --format {{.NCPU}}": CommandProbeResult(returncode=0, stdout="2\n"),
        },
    )


def test_form_defaults_offer_the_doorway_for_the_modes_with_a_machine_only_where_it_can_be_asked_for(
    tmp_path: Path,
) -> None:
    """The env has to offer it, and the app has to hold the package its forward installs on the machine."""
    offering_client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "offering",
        is_authenticated=True,
        client_env_config=DOORWAY_OFFERING_CLIENT_ENV_CONFIG,
        latchkey_forward_supervisor=forward_supervisor_holding_the_doorway_package(tmp_path),
    )
    plain_env_client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "plain",
        is_authenticated=True,
        latchkey_forward_supervisor=forward_supervisor_holding_the_doorway_package(tmp_path),
    )
    no_package_client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "no-package", is_authenticated=True, client_env_config=DOORWAY_OFFERING_CLIENT_ENV_CONFIG
    )

    offered = json.loads(offering_client.get("/ui/api/create/form-defaults").get_data(as_text=True))
    plain_env = json.loads(plain_env_client.get("/ui/api/create/form-defaults").get_data(as_text=True))
    no_package = json.loads(no_package_client.get("/ui/api/create/form-defaults").get_data(as_text=True))

    assert set(offered["doorway_launch_modes"]) == {"VULTR", "IMBUE_CLOUD", "AWS", "GCP", "AZURE"}
    assert offered["is_doorway_on_by_default"] is False
    assert plain_env["doorway_launch_modes"] == []
    assert no_package["doorway_launch_modes"] == []


def test_form_defaults_start_the_doorway_on_where_the_env_says_so_and_the_app_can_install_it(tmp_path: Path) -> None:
    default_client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "default",
        is_authenticated=True,
        client_env_config=DOORWAY_DEFAULT_CLIENT_ENV_CONFIG,
        latchkey_forward_supervisor=forward_supervisor_holding_the_doorway_package(tmp_path),
    )
    no_package_client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "no-package", is_authenticated=True, client_env_config=DOORWAY_DEFAULT_CLIENT_ENV_CONFIG
    )

    by_default = json.loads(default_client.get("/ui/api/create/form-defaults").get_data(as_text=True))
    no_package = json.loads(no_package_client.get("/ui/api/create/form-defaults").get_data(as_text=True))

    assert by_default["is_doorway_on_by_default"] is True
    # A default is never one the app cannot follow: with no package the switch is not offered at all.
    assert no_package["is_doorway_on_by_default"] is False
    assert no_package["doorway_launch_modes"] == []


def test_form_defaults_lower_the_docker_cpu_default_to_what_the_local_daemon_can_give(tmp_path: Path) -> None:
    """The form submits the default it shows as an explicit CPU cap, which the daemon refuses above its CPU count."""
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, host_probe=_two_cpu_docker_host()
    )

    response = client.get("/ui/api/create/form-defaults")

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    assert payload["machine_size_defaults_by_launch_mode"]["DOCKER"] == {
        "cpu_count": 2,
        "memory_gb": 8,
        "disk_gb": None,
    }
    # The other modes are not sized by this machine.
    assert payload["machine_size_defaults_by_launch_mode"]["LIMA"]["cpu_count"] == 2
    assert payload["machine_size_defaults_by_launch_mode"]["MODAL"]["cpu_count"] == 2


def test_form_defaults_can_leave_out_the_local_probes_without_changing_the_imbue_cloud_defaults(
    tmp_path: Path,
) -> None:
    docker_host = _two_cpu_docker_host()
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id="user-7713", email="alice@example.com")
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        imbue_cloud_cli=cli,
        session_store=make_session_store_for_test(tmp_path / "session-store", cli),
        host_probe=docker_host,
    )
    probed = json.loads(client.get("/ui/api/create/form-defaults?account=user-7713").get_data(as_text=True))
    commands_run_by_probed_request = list(docker_host.commands_run)

    unprobed = json.loads(
        client.get("/ui/api/create/form-defaults?account=user-7713&skip_local_probes=1").get_data(as_text=True)
    )

    assert commands_run_by_probed_request != []
    assert docker_host.commands_run == commands_run_by_probed_request
    assert [entry["key"] for entry in probed["local_prerequisites"]] == ["DOCKER", "RUNSC", "LIMA"]
    assert unprobed["local_prerequisites"] == []
    assert unprobed["account"]["email"] == "alice@example.com"
    for field in (
        "account",
        "selected_launch_mode",
        "git_url",
        "branch",
        "selected_backup_provider",
        "region_selected_by_launch_mode",
    ):
        assert unprobed[field] == probed[field], field


def test_form_defaults_keep_the_docker_cpu_default_when_the_daemon_is_not_answering(tmp_path: Path) -> None:
    """A bare machine (the test app's default probe) runs no CPU probe and offers the shipped default."""
    bare_host = FakeHostProbe(system="Linux")
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True, host_probe=bare_host)

    response = client.get("/ui/api/create/form-defaults")

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    assert payload["machine_size_defaults_by_launch_mode"]["DOCKER"]["cpu_count"] == 4
    assert "docker info --format {{.NCPU}}" not in bare_host.commands_run


def test_form_defaults_name_the_windows_account_when_it_is_signed_in(tmp_path: Path) -> None:
    """The form creates under the window's account alone, which the route takes as ``?account=``."""
    client, _minds_config = build_desktop_client_with_accounts(tmp_path, ("user-a", "user-b"))

    response = client.get("/ui/api/create/form-defaults?account=user-b")

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    assert payload["account"]["user_id"] == "user-b"
    assert payload["account"]["email"] == "user-b@example.com"


@pytest.mark.parametrize("account_id", ["local", "user-signed-out"])
def test_form_defaults_name_no_account_for_the_device_or_a_signed_out_account(tmp_path: Path, account_id: str) -> None:
    client, _minds_config = build_desktop_client_with_accounts(tmp_path, ("user-a",))

    response = client.get(f"/ui/api/create/form-defaults?account={account_id}")

    assert response.status_code == 200
    assert json.loads(response.get_data(as_text=True))["account"] is None


def test_form_defaults_report_what_each_local_backend_needs_from_this_machine(tmp_path: Path) -> None:
    """The form annotates the local backends from these, so every one must be described.

    The test app's FakeHostProbe describes a bare Linux machine (nothing on
    PATH, no devices), so every backend is missing and the local preset falls
    back to Linux's first choice, Docker.
    """
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get("/ui/api/create/form-defaults")

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    by_key = {entry["key"]: entry for entry in payload["local_prerequisites"]}
    assert set(by_key) == {"DOCKER", "RUNSC", "LIMA"}
    for entry in by_key.values():
        assert not entry["is_available"]
        assert entry["summary"]
        assert entry["docs_url"].startswith("https://")
    assert payload["local_launch_mode"] == "DOCKER"
    assert payload["local_launch_mode"] in payload["launch_modes"]


def test_form_defaults_describe_no_local_backend_when_the_app_has_no_probe(tmp_path: Path) -> None:
    """An app built without a probe (no concurrency group to run one under) still answers.

    It reports no prerequisites rather than reaching for docker, and the local
    preset's launch mode still has to be one the form offers.
    """
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True, host_probe=None)

    response = client.get("/ui/api/create/form-defaults")

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    assert payload["local_prerequisites"] == []
    assert payload["local_launch_mode"] in payload["launch_modes"]


def test_form_defaults_seed_the_shipped_template_repo_and_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Scrub any operator dev-loop vars left in the shell (`just minds-start`
    # sets them) so this test always sees the end-user defaults.
    monkeypatch.delenv("MINDS_USE_LOCAL_WORKSPACE_DEFAULTS", raising=False)
    monkeypatch.delenv("MINDS_WORKSPACE_GIT_URL", raising=False)
    monkeypatch.delenv("MINDS_WORKSPACE_BRANCH", raising=False)
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get("/ui/api/create/form-defaults")

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    assert payload["git_url"] == DEFAULT_WORKSPACE_TEMPLATE_GIT_URL
    assert payload["branch"] == FALLBACK_BRANCH


# Observed once hanging for ~33 minutes on a leaked forked child blocked in read,
# with the test itself long finished; killing the child let the run continue, and
# it has not recurred. Retried rather than diagnosed: the leak is in the fork, not
# in what this test asserts, and a hang has no failure to read.
@pytest.mark.flaky
def test_form_defaults_honor_the_operator_worktree_only_when_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)
    monkeypatch.delenv("MINDS_USE_LOCAL_WORKSPACE_DEFAULTS", raising=False)
    monkeypatch.setenv("MINDS_WORKSPACE_GIT_URL", "/home/operator/default-workspace-template")
    monkeypatch.setenv("MINDS_WORKSPACE_BRANCH", "mngr/dev-branch")

    # Stray MINDS_WORKSPACE_* vars without the explicit opt-in are ignored.
    unopted = json.loads(client.get("/ui/api/create/form-defaults").get_data(as_text=True))
    assert unopted["git_url"] == DEFAULT_WORKSPACE_TEMPLATE_GIT_URL
    assert unopted["branch"] == FALLBACK_BRANCH

    monkeypatch.setenv("MINDS_USE_LOCAL_WORKSPACE_DEFAULTS", "1")
    opted = json.loads(client.get("/ui/api/create/form-defaults").get_data(as_text=True))
    assert opted["git_url"] == "/home/operator/default-workspace-template"
    assert opted["branch"] == "mngr/dev-branch"


def test_form_defaults_list_the_connection_backends_with_their_labels_and_region_rule(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get("/ui/api/create/form-defaults")

    assert response.status_code == 200
    backends = json.loads(response.get_data(as_text=True))["connection_backends"]
    assert backends == [
        {"name": "aws", "label": "AWS", "is_region_pinned": True, "is_local_profile_supported": True},
        {"name": "gcp", "label": "GCP", "is_region_pinned": True, "is_local_profile_supported": False},
        {"name": "azure", "label": "Azure", "is_region_pinned": True, "is_local_profile_supported": True},
        {"name": "modal", "label": "Modal", "is_region_pinned": False, "is_local_profile_supported": True},
    ]


def test_form_defaults_report_each_accounts_state_and_whether_it_can_own_a_connection(tmp_path: Path) -> None:
    """The form explains a locked account's missing connections and the modal keeps only an eligible owner."""
    cli = make_fake_imbue_cloud_cli()
    eligible_user_id, locked_user_id, bare_user_id = (str(uuid4()) for _ in range(3))
    for user_id in (eligible_user_id, locked_user_id, bare_user_id):
        cli.add_account(user_id=user_id, email=f"{user_id[:8]}@example.com")
    data_dir = tmp_path / "minds"
    connection_store = make_connection_store_for_test(data_dir, cli)
    session_store = make_session_store_for_test(data_dir, cli, connection_store=connection_store)
    unlock_account_with_master_password_for_test(connection_store.paths, eligible_user_id)
    lock_account_for_test(connection_store, locked_user_id)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, session_store=session_store, connection_store=connection_store
    )

    by_user_id = {
        user_id: json.loads(client.get(f"/ui/api/create/form-defaults?account={user_id}").get_data(as_text=True))[
            "account"
        ]
        for user_id in (eligible_user_id, locked_user_id, bare_user_id)
    }

    assert by_user_id[eligible_user_id]["state"] == "SIGNED_IN"
    assert by_user_id[eligible_user_id]["is_connection_owner_eligible"] is True
    assert by_user_id[locked_user_id]["state"] == "LOCKED"
    assert by_user_id[locked_user_id]["is_connection_owner_eligible"] is False
    assert by_user_id[bare_user_id]["state"] == "SIGNED_IN"
    assert by_user_id[bare_user_id]["is_connection_owner_eligible"] is False


def test_form_defaults_ignore_an_unknown_retry_id(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get(f"/ui/api/create/form-defaults?retry={CreateAttemptId.generate()}")

    assert response.status_code == 200
    assert json.loads(response.get_data(as_text=True))["prefill"] is None


def test_landing_extras_render_empty_state_for_a_minimal_app(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get("/ui/api/create/landing-extras")

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    assert payload["destroying_status_by_agent_id"] == {}
    assert payload["locked_account_emails"] == []
    assert isinstance(payload["is_discovery_complete"], bool)
    assert isinstance(payload["has_restorable_workspaces"], bool)


def test_landing_extras_report_only_the_asked_accounts_locked_state(tmp_path: Path) -> None:
    """The sync-unlock banner is the window's: another account's locked state and the device answer nothing."""
    cli = make_fake_imbue_cloud_cli()
    locked_user_id, other_user_id = (str(uuid4()) for _ in range(2))
    for user_id in (locked_user_id, other_user_id):
        cli.add_account(user_id=user_id, email=f"{user_id[:8]}@example.com")
    data_dir = tmp_path / "minds"
    connection_store = make_connection_store_for_test(data_dir, cli)
    session_store = make_session_store_for_test(data_dir, cli, connection_store=connection_store)
    lock_account_for_test(connection_store, locked_user_id)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        session_store=session_store,
        connection_store=connection_store,
        paths=connection_store.paths,
    )

    locked_emails_by_asked_account = {
        asked: json.loads(client.get(f"/ui/api/create/landing-extras?account={asked}").get_data(as_text=True))[
            "locked_account_emails"
        ]
        for asked in (locked_user_id, other_user_id, LOCAL_PROFILE_USER_ID)
    }
    no_param_payload = json.loads(client.get("/ui/api/create/landing-extras").get_data(as_text=True))

    assert locked_emails_by_asked_account[locked_user_id] == [f"{locked_user_id[:8]}@example.com"]
    assert locked_emails_by_asked_account[other_user_id] == []
    assert locked_emails_by_asked_account[LOCAL_PROFILE_USER_ID] == []
    # No account parameter reads as the device, which has nothing to unlock.
    assert no_param_payload["locked_account_emails"] == []


def _landing_extras_with_finished_destroy(
    tmp_path: Path, is_workspace_still_active: bool, exit_code: int, is_record_kept: bool
) -> tuple[str, dict]:
    """Landing extras for one workspace whose destroy exited with ``exit_code``; returns (agent id, payload)."""
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId.generate()
    write_dead_destroy_marker(paths, agent_id, HostId.generate(), exit_code=exit_code)
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id="user-1", email="a@b.com")
    session_store = make_session_store_for_test(tmp_path, cli=cli)
    if is_record_kept:
        session_store.associate_created_workspace(
            user_id="user-1",
            agent_id=str(agent_id),
            host_id=str(HostId.generate()),
            display_name="half-destroyed",
            color="#3c3d06",
            is_cloud_row=False,
        )
    if is_record_kept and not is_workspace_still_active:
        # This device's record reconcile tombstones a record once discovery stops
        # listing its host, which can happen before anyone looks at the failure.
        assert session_store.record_store is not None
        session_store.record_store.tombstone_record("user-1", "a@b.com", str(agent_id))
    active_agents: dict[str, dict[str, str]] = {str(agent_id): {}} if is_workspace_still_active else {}
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=StaticBackendResolver(url_by_agent_and_service=active_agents),
        paths=paths,
        session_store=session_store,
        imbue_cloud_cli=cli,
    )

    response = client.get("/ui/api/create/landing-extras")

    assert response.status_code == 200
    return str(agent_id), json.loads(response.get_data(as_text=True))


def test_landing_extras_surface_a_failed_destroy_whose_host_is_gone(tmp_path: Path) -> None:
    """A destroy that failed after its host went away has no row of its own, so extras supply one."""
    agent_id, payload = _landing_extras_with_finished_destroy(
        tmp_path, is_workspace_still_active=False, exit_code=137, is_record_kept=True
    )

    assert payload["destroying_status_by_agent_id"] == {agent_id: "failed"}
    assert payload["orphaned_failed_destroys"] == [
        {"agent_id": agent_id, "name": "half-destroyed", "accent": "#3c3d06"}
    ]


def test_landing_extras_name_an_orphaned_failed_destroy_nobody_remembers_without_its_id(tmp_path: Path) -> None:
    agent_id, payload = _landing_extras_with_finished_destroy(
        tmp_path, is_workspace_still_active=False, exit_code=137, is_record_kept=False
    )

    assert [orphan["name"] for orphan in payload["orphaned_failed_destroys"]] == ["Workspace that was being removed"]
    assert payload["orphaned_failed_destroys"][0]["agent_id"] == agent_id


def test_landing_extras_leave_a_failed_destroy_with_a_live_row_to_that_row(tmp_path: Path) -> None:
    agent_id, payload = _landing_extras_with_finished_destroy(
        tmp_path, is_workspace_still_active=True, exit_code=137, is_record_kept=True
    )

    assert payload["destroying_status_by_agent_id"] == {agent_id: "failed"}
    assert payload["orphaned_failed_destroys"] == []


def test_landing_extras_report_a_finished_destroy_awaiting_its_host_as_confirming(tmp_path: Path) -> None:
    agent_id, payload = _landing_extras_with_finished_destroy(
        tmp_path, is_workspace_still_active=True, exit_code=0, is_record_kept=True
    )

    assert payload["destroying_status_by_agent_id"] == {agent_id: "confirming"}
    assert payload["orphaned_failed_destroys"] == []


def test_create_attempt_detail_reports_gone_for_unknown_and_malformed_ids(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    unknown = client.get(f"/ui/api/create/attempts/{CreateAttemptId.generate()}")
    malformed = client.get("/ui/api/create/attempts/not-a-real-id")

    assert unknown.status_code == 200
    assert json.loads(unknown.get_data(as_text=True))["kind"] == "gone"
    assert malformed.status_code == 200
    assert json.loads(malformed.get_data(as_text=True))["kind"] == "gone"


def _record(
    create_attempt_id: str,
    state: PendingCreateAttemptState,
    *,
    launch_mode: LaunchMode = LaunchMode.LIMA,
    error: str | None = None,
    log_tail: tuple[str, ...] = (),
    cloud_account: str = "",
    instance_type: str = "",
    account_id: str = "",
    cpu_count: int | None = None,
    memory_gb: int | None = None,
    disk_gb: int | None = None,
) -> PendingCreateAttemptRecord:
    now = datetime.now(timezone.utc)
    return PendingCreateAttemptRecord(
        create_attempt_id=create_attempt_id,
        state=state,
        provider_instance_name="lima",
        created_at=now,
        updated_at=now,
        error=error,
        log_tail=log_tail,
        request=PendingCreateAttemptRequest(
            repo_source="https://example.com/some-repo.git",
            host_name="row-test-name",
            display_name="Row Test Name",
            branch="feature-branch-7",
            launch_mode=launch_mode,
            account_email="owner@example.com",
            color="#a1b2c3",
            backup_api_key_env="",
            cloud_account=cloud_account,
            instance_type=instance_type,
            account_id=account_id,
            cpu_count=cpu_count,
            memory_gb=memory_gb,
            disk_gb=disk_gb,
        ),
    )


def _make_client_with_store(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    mngr_caller: MngrCaller | None = None,
    session_store: MultiAccountSessionStore | None = None,
    connection_store: ConnectionStore | None = None,
    backend_resolver: BackendResolverInterface | None = None,
    welcome_chat_seeder: WelcomeChatSeeder | None = None,
) -> tuple[FlaskClient, PendingCreateAttemptStore, AgentCreator]:
    """A desktop-client test app whose agent creator carries a pending-create-attempt store.

    ``mngr_caller`` is what the app reaches workspaces through; the default leaves the app on
    the process-wide caller, which the routes here never use unless a test seeds a chat.
    ``session_store`` holds the signed-in accounts; the default has none.
    ``backend_resolver`` is what discovery knows; the default knows no workspace.
    ``welcome_chat_seeder`` seeds a finished attempt's workspace; the default is the app's own, over ``mngr_caller``.
    """
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")
    creator = AgentCreator(
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        pending_create_attempt_store=store,
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        agent_creator=creator,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        root_concurrency_group=root_concurrency_group,
        mngr_caller=mngr_caller,
        session_store=session_store,
        connection_store=connection_store,
        backend_resolver=backend_resolver,
        welcome_chat_seeder=welcome_chat_seeder,
    )
    return client, store, creator


def test_form_defaults_prefill_the_form_from_a_known_retry_record(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """A ?retry naming a pending record restores the stored request into the prefill.

    The record names a connection that no longer exists (this test env has
    none configured), so the prefill says why the attempt cannot be retried
    beside the recorded fields.
    """
    client, store, _creator = _make_client_with_store(tmp_path, root_concurrency_group)
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(
        _record(
            create_attempt_id,
            PendingCreateAttemptState.IN_FLIGHT,
            cloud_account=f"gcp_{uuid4().hex}",
            instance_type="e2-standard-4",
            account_id="user-signed-out",
            cpu_count=6,
            memory_gb=12,
            disk_gb=250,
        )
    )

    response = client.get(f"/ui/api/create/form-defaults?retry={create_attempt_id}")

    assert response.status_code == 200
    prefill = json.loads(response.get_data(as_text=True))["prefill"]
    assert prefill is not None
    assert prefill["git_url"] == "https://example.com/some-repo.git"
    assert prefill["branch"] == "feature-branch-7"
    assert prefill["host_name"] == "Row Test Name"
    assert prefill["launch_mode"] == "LIMA"
    assert prefill["color"] == "#a1b2c3"
    assert prefill["instance_type"] == "e2-standard-4"
    assert (prefill["cpu_count"], prefill["memory_gb"], prefill["disk_gb"]) == (6, 12, 250)
    assert "is_onboarding_driven_by_agent" not in prefill
    assert prefill["cloud_account"].startswith("gcp_")
    assert prefill["unavailable_reason"] == RETRY_CONNECTION_REMOVED_REASON


def test_form_defaults_prefill_is_retryable_while_its_connection_is_still_usable(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    connection_store = make_connection_store_for_test(tmp_path / "minds")
    connection_id = add_modal_connection_for_test(connection_store, LOCAL_PROFILE_USER_ID, "device modal")
    instance_name = provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)
    client, store, _creator = _make_client_with_store(
        tmp_path, root_concurrency_group, connection_store=connection_store
    )
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(
        _record(
            create_attempt_id,
            PendingCreateAttemptState.FAILED,
            launch_mode=LaunchMode.MODAL,
            cloud_account=instance_name,
        )
    )

    response = client.get(f"/ui/api/create/form-defaults?retry={create_attempt_id}")

    assert response.status_code == 200
    prefill = json.loads(response.get_data(as_text=True))["prefill"]
    assert prefill["cloud_account"] == instance_name and prefill["launch_mode"] == "MODAL"
    assert prefill["unavailable_reason"] == ""


def test_create_attempt_detail_carries_error_and_log_tail_for_a_failed_record(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    client, store, _creator = _make_client_with_store(tmp_path, root_concurrency_group)
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(
        _record(
            create_attempt_id,
            PendingCreateAttemptState.FAILED,
            error="clone blew up",
            log_tail=("line one of the tail", "line two of the tail"),
        )
    )

    response = client.get(f"/ui/api/create/attempts/{create_attempt_id}")

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    assert payload["kind"] == "record"
    record = payload["record"]
    assert record["state"] == "failed"
    assert record["workspace_name"] == "Row Test Name"
    assert record["error"] == "clone blew up"
    assert record["log_tail"] == ["line one of the tail", "line two of the tail"]


def test_create_attempt_detail_reports_an_in_flight_record_without_a_live_thread_as_interrupted(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    client, store, _creator = _make_client_with_store(tmp_path, root_concurrency_group)
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(_record(create_attempt_id, PendingCreateAttemptState.IN_FLIGHT))

    response = client.get(f"/ui/api/create/attempts/{create_attempt_id}")

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    assert payload["kind"] == "record"
    assert payload["record"]["state"] == "interrupted"
    assert payload["record"]["error"] is None


# Live-attempt detail: the creation page's facts (is_remote, expected duration,
# and the settings the attempt was submitted with).


def test_create_attempt_detail_carries_the_request_summary_for_a_live_attempt(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """A live (in-flight) attempt's detail restates the settings it was submitted with.

    Pointing at a nonexistent local path (the same pattern agent_creator_test.py
    uses) fails fast in the background thread, but the attempt is genuinely
    live -- tracked by get_create_attempt_info -- for the brief window this
    test reads it in, same as the creation page's own polling would.
    """
    client, _store, creator = _make_client_with_store(tmp_path, root_concurrency_group)
    create_attempt_id = creator.start_create_attempt(
        "file:///nonexistent-repo-for-request-summary-test",
        host_name="request-summary-test",
        display_name="Request Summary Test",
        branch="v9.9.9-summary",
        launch_mode=LaunchMode.DOCKER,
    )

    response = client.get(f"/ui/api/create/attempts/{create_attempt_id}")

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    assert payload["kind"] == "live"
    live = payload["live"]
    assert live["is_remote"] is False
    assert live["workspace_name"] == "Request Summary Test"
    assert live["request"] == {
        "display_name": "Request Summary Test",
        "launch_mode": "DOCKER",
        "cloud_account": "",
        "cloud_account_alias": "",
        "cloud_account_backend_label": "",
        "backup_provider": "CONFIGURE_LATER",
        "region": "",
        "instance_type": "",
        "cpu_count": None,
        "memory_gb": None,
        "disk_gb": None,
        "repository": "file:///nonexistent-repo-for-request-summary-test",
        "branch": "v9.9.9-summary",
    }
    assert live["account_id"] == ""
    assert live["is_first_workspace"] is True


def test_create_attempt_detail_carries_the_request_summary_for_a_record(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    client, store, _creator = _make_client_with_store(tmp_path, root_concurrency_group)
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(
        _record(
            create_attempt_id,
            PendingCreateAttemptState.FAILED,
            error="boom",
            instance_type="t3.large",
            cpu_count=2,
            memory_gb=4,
            disk_gb=100,
        )
    )

    response = client.get(f"/ui/api/create/attempts/{create_attempt_id}")

    payload = json.loads(response.get_data(as_text=True))
    assert payload["record"]["request"] == {
        "display_name": "Row Test Name",
        "launch_mode": "LIMA",
        "cloud_account": "",
        "cloud_account_alias": "",
        "cloud_account_backend_label": "",
        "backup_provider": "CONFIGURE_LATER",
        "region": "",
        "instance_type": "t3.large",
        "cpu_count": 2,
        "memory_gb": 4,
        "disk_gb": 100,
        "repository": "https://example.com/some-repo.git",
        "branch": "feature-branch-7",
    }


def test_create_attempt_detail_names_the_connection_by_alias_and_backend(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """The summary carries the connection's alias and backend, so the page can say 'eval modal (Modal)', not modal_<hex>."""
    connection_store = make_connection_store_for_test(tmp_path / "minds")
    connection_id = add_modal_connection_for_test(connection_store, LOCAL_PROFILE_USER_ID, "eval modal")
    instance_name = provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)
    client, store, _creator = _make_client_with_store(
        tmp_path, root_concurrency_group, connection_store=connection_store
    )
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(
        _record(
            create_attempt_id,
            PendingCreateAttemptState.FAILED,
            launch_mode=LaunchMode.MODAL,
            cloud_account=instance_name,
        )
    )

    payload = json.loads(client.get(f"/ui/api/create/attempts/{create_attempt_id}").get_data(as_text=True))

    request = payload["record"]["request"]
    assert request["cloud_account"] == instance_name
    assert request["cloud_account_alias"] == "eval modal" and request["cloud_account_backend_label"] == "Modal"
    # The connection is still usable here, so the record can be retried as recorded.
    assert payload["record"]["retry_unavailable_reason"] == ""


def test_create_attempt_detail_says_a_record_cannot_be_retried_once_its_connection_is_gone(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """The creation page disables Retry (Discard stays) with the same reason the form's prefill carries."""
    client, store, _creator = _make_client_with_store(tmp_path, root_concurrency_group)
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(
        _record(
            create_attempt_id,
            PendingCreateAttemptState.IN_FLIGHT,
            launch_mode=LaunchMode.GCP,
            cloud_account=f"gcp_{uuid4().hex}",
        )
    )

    payload = json.loads(client.get(f"/ui/api/create/attempts/{create_attempt_id}").get_data(as_text=True))

    assert payload["kind"] == "record"
    assert payload["record"]["state"] == "interrupted"
    assert payload["record"]["retry_unavailable_reason"] == RETRY_CONNECTION_REMOVED_REASON


def _resolver_with_workspace(agent_id: AgentId, provider_name: str, host_name: str) -> MngrCliBackendResolver:
    """Discovery listing one workspace, on ``provider_name`` and a host named ``host_name``."""
    agent = {
        "id": str(agent_id),
        "labels": {"is_primary": "true"},
        "provider": provider_name,
        "host": {"id": str(HostId.generate()), "name": host_name},
    }
    return make_resolver_with_data(agents_json=json.dumps({"agents": [agent]}))


def _record_detail(client: FlaskClient, create_attempt_id: str) -> dict[str, Any]:
    payload = json.loads(client.get(f"/ui/api/create/attempts/{create_attempt_id}").get_data(as_text=True))
    assert payload["kind"] == "record"
    return payload["record"]


def test_create_attempt_detail_calls_a_device_create_the_first_workspace_until_the_device_has_another(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    lone_client, lone_store, _lone_creator = _make_client_with_store(tmp_path / "lone", root_concurrency_group)
    crowded_client, crowded_store, _crowded_creator = _make_client_with_store(
        tmp_path / "crowded",
        root_concurrency_group,
        backend_resolver=_resolver_with_workspace(AgentId.generate(), "docker", "an-earlier-workspace"),
    )
    create_attempt_id = str(CreateAttemptId.generate())
    lone_store.write_record(_record(create_attempt_id, PendingCreateAttemptState.FAILED))
    crowded_store.write_record(_record(create_attempt_id, PendingCreateAttemptState.FAILED))

    lone = _record_detail(lone_client, create_attempt_id)
    crowded = _record_detail(crowded_client, create_attempt_id)

    assert (lone["account_id"], lone["is_first_workspace"]) == ("", True)
    assert (crowded["account_id"], crowded["is_first_workspace"]) == ("", False)


def test_create_attempt_detail_does_not_count_the_host_a_failed_attempt_left_behind(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """The record names no agent yet, so the leftover is known as the attempt's by the host it was building."""
    client, store, _creator = _make_client_with_store(
        tmp_path,
        root_concurrency_group,
        backend_resolver=_resolver_with_workspace(AgentId.generate(), "lima", "Row-Test-Name"),
    )
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(_record(create_attempt_id, PendingCreateAttemptState.FAILED))

    assert _record_detail(client, create_attempt_id)["is_first_workspace"] is True


def test_create_attempt_detail_counts_an_accounts_workspaces_and_not_the_devices(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """The owner is the attempt's account: its synced workspace on another device counts, the device's own does not."""
    cli = make_fake_imbue_cloud_cli()
    new_user_id, seasoned_user_id = f"user-{uuid4().hex}", f"user-{uuid4().hex}"
    cli.add_account(user_id=new_user_id, email=f"{new_user_id}@example.com")
    cli.add_account(user_id=seasoned_user_id, email=f"{seasoned_user_id}@example.com")
    push_remote_workspace_record(tmp_path / "other-devices", cli, seasoned_user_id)
    session_store = make_session_store_for_test(tmp_path / "minds", cli)
    record_store = session_store.record_store
    assert record_store is not None
    record_store.pull(seasoned_user_id, f"{seasoned_user_id}@example.com")
    client, store, _creator = _make_client_with_store(
        tmp_path,
        root_concurrency_group,
        session_store=session_store,
        backend_resolver=_resolver_with_workspace(AgentId.generate(), "docker", "the-devices-own"),
    )
    new_attempt_id, seasoned_attempt_id = str(CreateAttemptId.generate()), str(CreateAttemptId.generate())
    store.write_record(_record(new_attempt_id, PendingCreateAttemptState.FAILED, account_id=new_user_id))
    store.write_record(_record(seasoned_attempt_id, PendingCreateAttemptState.FAILED, account_id=seasoned_user_id))

    new = _record_detail(client, new_attempt_id)
    seasoned = _record_detail(client, seasoned_attempt_id)

    assert (new["account_id"], new["is_first_workspace"]) == (new_user_id, True)
    assert (seasoned["account_id"], seasoned["is_first_workspace"]) == (seasoned_user_id, False)


def test_create_attempt_detail_does_not_count_the_attempts_own_workspace_against_its_account(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    user_id = f"user-{uuid4().hex}"
    cli.add_account(user_id=user_id, email=f"{user_id}@example.com")
    session_store = make_session_store_for_test(tmp_path / "minds", cli)
    own_agent_id = AgentId.generate()
    resolver = _resolver_with_workspace(own_agent_id, "docker", "some-other-name")
    associate_hosted_workspace(session_store, own_agent_id, resolver, user_id)
    client, store, _creator = _make_client_with_store(
        tmp_path, root_concurrency_group, session_store=session_store, backend_resolver=resolver
    )
    own_attempt_id, later_attempt_id = str(CreateAttemptId.generate()), str(CreateAttemptId.generate())
    own_record = _record(own_attempt_id, PendingCreateAttemptState.FAILED, account_id=user_id)
    store.write_record(own_record.model_copy_update(to_update(own_record.field_ref().agent_id, str(own_agent_id))))
    store.write_record(_record(later_attempt_id, PendingCreateAttemptState.FAILED, account_id=user_id))

    assert _record_detail(client, own_attempt_id)["is_first_workspace"] is True
    assert _record_detail(client, later_attempt_id)["is_first_workspace"] is False


def _live_detail(client: FlaskClient, create_attempt_id: CreateAttemptId) -> dict[str, Any]:
    payload = json.loads(client.get(f"/ui/api/create/attempts/{create_attempt_id}").get_data(as_text=True))
    assert payload["kind"] == "live"
    return payload["live"]


def test_create_attempt_detail_knows_the_host_a_live_attempt_is_building_as_its_own(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """Discovery can list a live attempt's host before ``mngr create`` names its agent; another host is another workspace."""
    own_client, _own_store, own_creator = _make_client_with_store(
        tmp_path / "own",
        root_concurrency_group,
        backend_resolver=_resolver_with_workspace(AgentId.generate(), "docker", "Live-Owner-Test"),
    )
    crowded_client, _crowded_store, crowded_creator = _make_client_with_store(
        tmp_path / "crowded",
        root_concurrency_group,
        backend_resolver=_resolver_with_workspace(AgentId.generate(), "docker", "an-earlier-workspace"),
    )
    own_attempt_id, crowded_attempt_id = (
        creator.start_create_attempt(
            "file:///nonexistent-repo-for-live-owner-test", host_name="live-owner-test", launch_mode=LaunchMode.DOCKER
        )
        for creator in (own_creator, crowded_creator)
    )

    own = _live_detail(own_client, own_attempt_id)
    crowded = _live_detail(crowded_client, crowded_attempt_id)

    assert (own["account_id"], own["is_first_workspace"]) == ("", True)
    assert (crowded["account_id"], crowded["is_first_workspace"]) == ("", False)


def test_create_attempt_detail_names_a_live_attempts_account_and_counts_its_workspaces(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    cli = make_fake_imbue_cloud_cli()
    new_user_id, seasoned_user_id = f"user-{uuid4().hex}", f"user-{uuid4().hex}"
    cli.add_account(user_id=new_user_id, email=f"{new_user_id}@example.com")
    cli.add_account(user_id=seasoned_user_id, email=f"{seasoned_user_id}@example.com")
    push_remote_workspace_record(tmp_path / "other-devices", cli, seasoned_user_id)
    session_store = make_session_store_for_test(tmp_path / "minds", cli)
    record_store = session_store.record_store
    assert record_store is not None
    record_store.pull(seasoned_user_id, f"{seasoned_user_id}@example.com")
    client, _store, creator = _make_client_with_store(tmp_path, root_concurrency_group, session_store=session_store)
    new_attempt_id, seasoned_attempt_id = (
        creator.start_create_attempt(
            "file:///nonexistent-repo-for-live-account-test",
            host_name=f"live-account-test-{index}",
            launch_mode=LaunchMode.DOCKER,
            account_id=user_id,
        )
        for index, user_id in enumerate((new_user_id, seasoned_user_id))
    )

    new = _live_detail(client, new_attempt_id)
    seasoned = _live_detail(client, seasoned_attempt_id)

    assert (new["account_id"], new["is_first_workspace"]) == (new_user_id, True)
    assert (seasoned["account_id"], seasoned["is_first_workspace"]) == (seasoned_user_id, False)


_WORKSPACE_AGENT_ID = AgentId("agent-0123456789abcdef0123456789abcdef")


def _done_record(create_attempt_id: str) -> PendingCreateAttemptRecord:
    """A finished attempt's record: DONE, naming the workspace it made."""
    record = _record(create_attempt_id, PendingCreateAttemptState.DONE)
    return record.model_copy_update(
        to_update(record.field_ref().agent_id, str(_WORKSPACE_AGENT_ID)),
        to_update(record.field_ref().host_id, "host-0123456789abcdef0123456789abcdef"),
    )


def _received_welcome_chat_line(create_attempt_id: str) -> str:
    """The route's log line for the creating page's post once the attempt is done."""
    return (
        f"Received the creating page's welcome chat request for finished create attempt {create_attempt_id} "
        f"(workspace {_WORKSPACE_AGENT_ID})"
    )


def test_the_welcome_chat_is_seeded_in_the_finished_attempts_workspace(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """A DONE record names the workspace; the fixed seed goes to it through the template's script, with no body asked of the page."""
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout='{"chat_id": "agent-seeded"}\n'))
    client, store, _creator = _make_client_with_store(tmp_path, root_concurrency_group, mngr_caller=caller)
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(_done_record(create_attempt_id))

    with capture_loguru(level="DEBUG") as log_output:
        response = client.post(f"/ui/api/create/attempts/{create_attempt_id}/welcome-chat")

    assert response.status_code == 200
    assert json.loads(response.get_data(as_text=True)) == {"chat_id": "agent-seeded"}
    (argv,) = caller.calls
    assert argv[:3] == ["exec", "--agent", str(_WORKSPACE_AGENT_ID)]
    assert "system/scripts/seed_welcome_chat.py" in argv[3]
    assert welcome_chat_seed_body_sent_through_mngr_exec(argv) == FIXED_WELCOME_CHAT_SEED_BODY
    # The post is the moment the page saw the attempt done, which the hand-off is measured from.
    lines = log_output.getvalue().splitlines()
    received = _received_welcome_chat_line(create_attempt_id)
    assert received in lines
    assert lines.index(received) < lines.index(
        f"Seeding the welcome chat for create attempt {create_attempt_id} in workspace {_WORKSPACE_AGENT_ID}"
    )


def test_a_landing_with_the_welcome_chat_on_screen_is_logged_with_its_wait(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)
    create_attempt_id = str(CreateAttemptId.generate())

    with capture_loguru(level="DEBUG") as log_output:
        response = client.post(
            f"/ui/api/create/attempts/{create_attempt_id}/welcome-chat/landing",
            json={"landing": "ON_SCREEN", "waited_ms": 4812},
        )

    assert response.status_code == 204
    assert (
        f"Landed in the new workspace of create attempt {create_attempt_id} with its welcome chat on screen after 4812 ms"
        in log_output.getvalue().splitlines()
    )


def test_a_landing_with_the_provider_chooser_on_screen_is_logged_with_its_wait(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)
    create_attempt_id = str(CreateAttemptId.generate())

    with capture_loguru(level="DEBUG") as log_output:
        response = client.post(
            f"/ui/api/create/attempts/{create_attempt_id}/welcome-chat/landing",
            json={"landing": "PROVIDER_CHOOSER_ON_SCREEN", "waited_ms": 1904},
        )

    assert response.status_code == 204
    assert (
        f"Landed in the new workspace of create attempt {create_attempt_id} with its provider chooser on screen after 1904 ms"
        in log_output.getvalue().splitlines()
    )


@pytest.mark.parametrize("landing", ["SEED_FAILED", "NO_CHAT_REPORT", "TIMED_OUT"])
def test_a_landing_without_the_welcome_chat_on_screen_is_a_warning_naming_why(tmp_path: Path, landing: str) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)
    create_attempt_id = str(CreateAttemptId.generate())

    with capture_loguru(level="WARNING") as log_output:
        response = client.post(
            f"/ui/api/create/attempts/{create_attempt_id}/welcome-chat/landing",
            json={"landing": landing, "waited_ms": 45000},
        )

    assert response.status_code == 204
    assert (
        f"Landed in the new workspace of create attempt {create_attempt_id} without seeing its welcome chat "
        f"on screen ({landing}) after 45000 ms"
    ) in log_output.getvalue().splitlines()


def test_a_landing_report_of_the_wrong_shape_is_refused(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)
    path = f"/ui/api/create/attempts/{CreateAttemptId.generate()}/welcome-chat/landing"

    assert client.post(path, json={"landing": "SOMEHOW", "waited_ms": 1}).status_code == 400
    assert client.post(path, json={"landing": "ON_SCREEN", "waited_ms": -1}).status_code == 400
    assert client.post(path, data="not json").status_code == 400
    bad_id = client.post(
        "/ui/api/create/attempts/not-an-id/welcome-chat/landing", json={"landing": "ON_SCREEN", "waited_ms": 1}
    )
    assert bad_id.status_code == 400


def test_the_welcome_chat_is_refused_while_the_attempt_has_no_workspace(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    caller = RecordingMngrCaller()
    client, store, _creator = _make_client_with_store(tmp_path, root_concurrency_group, mngr_caller=caller)
    in_flight = str(CreateAttemptId.generate())
    store.write_record(_record(in_flight, PendingCreateAttemptState.IN_FLIGHT))

    assert client.post(f"/ui/api/create/attempts/{in_flight}/welcome-chat").status_code == 409
    unknown = client.post(f"/ui/api/create/attempts/{CreateAttemptId.generate()}/welcome-chat")
    assert unknown.status_code == 409
    assert client.post("/ui/api/create/attempts/not-an-id/welcome-chat").status_code == 409
    assert caller.calls == []


def test_the_welcome_chat_reports_a_workspace_that_would_not_take_the_seed(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    caller = RecordingMngrCaller(
        result=MngrCallResult(
            returncode=1,
            stderr=(
                "Could not seed the welcome chat: could not connect\n"
                f"ERROR: Command failed on agent {_WORKSPACE_AGENT_ID}\n"
            ),
            is_mngr_output=True,
        )
    )
    client, store, _creator = _make_client_with_store(tmp_path, root_concurrency_group, mngr_caller=caller)
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(_done_record(create_attempt_id))

    refused = client.post(f"/ui/api/create/attempts/{create_attempt_id}/welcome-chat")

    assert refused.status_code == 502
    assert json.loads(refused.get_data(as_text=True)) == {
        "error": "Couldn't open the welcome chat in the workspace.",
        "detail": "Could not seed the welcome chat: could not connect",
    }


@pytest.mark.parametrize(
    "sent_body",
    [
        pytest.param({"data": "not json", "content_type": "application/json"}, id="malformed"),
        pytest.param({"json": {"title": "Mine", "turns": [{"role": "user", "text": "hi"}]}}, id="a-conversation"),
        pytest.param({"json": []}, id="not-an-object"),
    ],
)
def test_a_body_sent_with_the_welcome_chat_request_is_ignored(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, sent_body: dict[str, Any]
) -> None:
    """A page from before the seed was fixed still posts its conversation; the workspace gets the fixed seed."""
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout='{"chat_id": "agent-seeded"}\n'))
    client, store, _creator = _make_client_with_store(tmp_path, root_concurrency_group, mngr_caller=caller)
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(_done_record(create_attempt_id))

    response = client.post(f"/ui/api/create/attempts/{create_attempt_id}/welcome-chat", **sent_body)

    assert response.status_code == 200
    (argv,) = caller.calls
    assert welcome_chat_seed_body_sent_through_mngr_exec(argv) == FIXED_WELCOME_CHAT_SEED_BODY


def test_the_fixed_seed_goes_to_the_chat_app_through_the_forward_when_the_app_has_that_route(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    requests, handler = answering_forward(httpx2.Response(201, json={"chat_id": "agent-over-forward"}))
    caller = RecordingMngrCaller()
    seeder = WelcomeChatSeeder(
        mngr_caller=caller,
        backend_resolver=MngrCliBackendResolver(),
        workspace_service_route=make_fake_workspace_service_forward_route(handler),
    )
    client, store, _creator = _make_client_with_store(tmp_path, root_concurrency_group, welcome_chat_seeder=seeder)
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(_done_record(create_attempt_id))

    response = client.post(f"/ui/api/create/attempts/{create_attempt_id}/welcome-chat")

    assert response.status_code == 200
    assert json.loads(response.get_data(as_text=True)) == {"chat_id": "agent-over-forward"}
    (request,) = requests
    assert json.loads(request.content) == FIXED_WELCOME_CHAT_SEED_BODY
    assert caller.calls == []


def test_a_seed_asked_for_while_the_workspace_is_built_runs_when_it_finishes_without_the_page(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user may leave the creation page and enter the workspace from the list; it must still open on its chat.

    The page asks for the seed while the attempt waits for the workspace (the probe's first request stands in
    for that moment), and nothing asks again: the attempt finishing is what seeds it. A page that does ask
    afterwards is answered the same chat rather than seeding a second one.
    """
    install_stub_mngr_on_path(
        tmp_path / "fake-bin", monkeypatch, mngr_create_stub_body(_WORKSPACE_AGENT_ID, HostId.generate())
    )
    caller = RecordingMngrCaller(
        result=MngrCallResult(returncode=0, stdout='{"chat_id": "agent-seeded"}\n', is_mngr_output=True)
    )
    seeder = WelcomeChatSeeder(mngr_caller=caller, backend_resolver=MngrCliBackendResolver())
    asked_statuses: list[int] = []
    clients: list[FlaskClient] = []

    def ask_for_the_seed_while_waiting_for_the_workspace() -> None:
        path = f"/ui/api/create/attempts/{create_attempt_id}/welcome-chat"
        asked_statuses.append(clients[0].post(path).status_code)

    ca_cert_path = tmp_path / "forward-ca.pem"
    with scripted_workspace_probe_server(
        not_ready_count=0, ca_cert_path=ca_cert_path, on_first_request=ask_for_the_seed_while_waiting_for_the_workspace
    ) as port:
        creator = AgentCreator(
            paths=InstallationPaths(data_dir=tmp_path / "minds"),
            root_concurrency_group=root_concurrency_group,
            system_interface_health_tracker=SystemInterfaceHealthTracker(),
            mngr_forward_port=port,
            mngr_forward_preauth_cookie="any-preauth",
            mngr_forward_ca_cert_path=ca_cert_path,
            on_create_attempt_done=seeder.seed_if_owed,
        )
        client, _app, _auth_store = build_desktop_client_for_test(
            tmp_path,
            is_authenticated=True,
            agent_creator=creator,
            paths=InstallationPaths(data_dir=tmp_path / "minds"),
            root_concurrency_group=root_concurrency_group,
            welcome_chat_seeder=seeder,
        )
        clients.append(client)
        repo = tmp_path / "repo"
        repo.mkdir()
        create_attempt_id = creator.start_create_attempt(
            str(repo), host_name="welcome-held-71003", launch_mode=LaunchMode.DOCKER
        )
        assert caller.called_event.wait(timeout=30.0)
        creator.wait_for_all()

    assert asked_statuses == [202]
    (argv,) = caller.calls
    assert argv[:3] == ["exec", "--agent", str(_WORKSPACE_AGENT_ID)]
    assert welcome_chat_seed_body_sent_through_mngr_exec(argv) == FIXED_WELCOME_CHAT_SEED_BODY

    with capture_loguru(level="DEBUG") as log_output:
        asked_after = client.post(f"/ui/api/create/attempts/{create_attempt_id}/welcome-chat")

    assert asked_after.status_code == 200
    assert json.loads(asked_after.get_data(as_text=True)) == {"chat_id": "agent-seeded"}
    assert len(caller.calls) == 1
    lines = log_output.getvalue().splitlines()
    assert _received_welcome_chat_line(create_attempt_id) in lines
    assert not [line for line in lines if line.startswith("Seeding the welcome chat")]


def test_the_welcome_chat_of_a_workspace_that_is_too_new_is_refused_and_no_seed_is_sent(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    requests, handler = too_new_workspace_forward()
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout='{"chat_id": "agent-seeded"}\n'))
    seeder = WelcomeChatSeeder(
        mngr_caller=caller,
        backend_resolver=MngrCliBackendResolver(),
        workspace_service_route=make_fake_workspace_service_forward_route(handler),
        workspace_routes=make_fake_workspace_routes_client(handler),
    )
    client, store, _creator = _make_client_with_store(tmp_path, root_concurrency_group, welcome_chat_seeder=seeder)
    create_attempt_id = str(CreateAttemptId.generate())
    store.write_record(_done_record(create_attempt_id))

    response = client.post(f"/ui/api/create/attempts/{create_attempt_id}/welcome-chat")

    assert response.status_code == 409
    assert json.loads(response.get_data(as_text=True)) == {
        "error": NEWER_WORKSPACE_SENTENCE,
        "code": NEWER_WORKSPACE_CODE,
        "remedy": str(ErrorRemedy.UPDATE_APP),
    }
    assert [request.url.path for request in requests] == [WORKSPACE_STATUS_PATH]
    assert caller.calls == []
