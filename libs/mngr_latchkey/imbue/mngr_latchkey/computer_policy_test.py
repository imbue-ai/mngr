import threading
from pathlib import Path
from uuid import uuid4

import pytest

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.agent_setup import list_registered_agent_ids_for_host
from imbue.mngr_latchkey.agent_setup import register_agent_for_host
from imbue.mngr_latchkey.agent_setup import set_registered_agents_for_host
from imbue.mngr_latchkey.baseline_permissions import AGENT_BASELINE_PERMISSIONS
from imbue.mngr_latchkey.baseline_permissions import COMPUTER_BASELINE_PERMISSIONS
from imbue.mngr_latchkey.baseline_permissions import PERM_PERMISSION_REQUESTS_CHANGED
from imbue.mngr_latchkey.baseline_permissions import SCOPE_LATCHKEY_SELF
from imbue.mngr_latchkey.computer_policy import HostPolicyNotComputersOwnError
from imbue.mngr_latchkey.computer_policy import build_computer_policy
from imbue.mngr_latchkey.computer_policy import has_taken_over_computer_policy
from imbue.mngr_latchkey.computer_policy import is_computer_own_permission
from imbue.mngr_latchkey.computer_policy import select_computer_grants
from imbue.mngr_latchkey.computer_policy import take_over_computer_policy
from imbue.mngr_latchkey.desktop_egress import build_desktop_egress_grant
from imbue.mngr_latchkey.desktop_egress import list_desktop_egress_grants
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.migrations.runner import CURRENT_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import computer_policy_record_path
from imbue.mngr_latchkey.store import host_policy_lock
from imbue.mngr_latchkey.store import load_permissions
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import read_permissions_format_version
from imbue.mngr_latchkey.store import save_permissions

_THIS_DEVICE = DesktopDeviceId("device-5d1e07")
_OTHER_DEVICE = DesktopDeviceId("device-93b2c4")

_SHARED_HERE = f"minds-file-server-read-{_THIS_DEVICE}:/home/me/notes"
_SHARED_ELSEWHERE = f"minds-file-server-read-{_OTHER_DEVICE}:/home/them/notes"
_SHARED_HERE_AND_TURNED_OFF = f"minds-file-server-write-{_THIS_DEVICE}:/home/me/drafts"
_COMMANDS_HERE = f"remote-execution-{_THIS_DEVICE}:git"
_COMMANDS_ELSEWHERE = f"remote-execution-{_OTHER_DEVICE}"
_WORKSPACES_READ = "minds-workspaces-read"
_ACCOUNTS_READ = "minds-accounts-read"
_API_PREFIXES = ("minds-workspaces-", "minds-accounts-")
_SLACK_ACCOUNT_RULE = "slack-api:alice@example.com"


def _baseline_self_permissions() -> list[str]:
    return [name for rule in AGENT_BASELINE_PERMISSIONS.rules for name in rule.get(SCOPE_LATCHKEY_SELF, [])]


def _self_permissions(config: LatchkeyPermissionsConfig) -> list[str]:
    return [name for rule in config.rules for name in rule.get(SCOPE_LATCHKEY_SELF, [])]


def _machine_policy_before_the_split() -> LatchkeyPermissionsConfig:
    """A machine's whole policy as a computer kept a copy of it: every computer's grants, and a third-party one."""
    here_key, here_permissions, here_schemas = build_desktop_egress_grant("slack-api", str(_THIS_DEVICE), None)
    there_key, there_permissions, there_schemas = build_desktop_egress_grant("slack-api", str(_OTHER_DEVICE), None)
    own_names = (
        _SHARED_HERE,
        _SHARED_ELSEWHERE,
        _COMMANDS_HERE,
        _COMMANDS_ELSEWHERE,
        _WORKSPACES_READ,
        _ACCOUNTS_READ,
    )
    return LatchkeyPermissionsConfig(
        rules=(
            *(
                {**rule, SCOPE_LATCHKEY_SELF: [*rule[SCOPE_LATCHKEY_SELF], *own_names]}
                if SCOPE_LATCHKEY_SELF in rule
                else rule
                for rule in AGENT_BASELINE_PERMISSIONS.rules
            ),
            {_SLACK_ACCOUNT_RULE: ["slack-read-all"]},
            {here_key: list(here_permissions)},
            {there_key: list(there_permissions)},
        ),
        schemas={
            **AGENT_BASELINE_PERMISSIONS.schemas,
            **{name: {"description": name} for name in own_names},
            _SHARED_HERE_AND_TURNED_OFF: {"description": _SHARED_HERE_AND_TURNED_OFF},
            _SLACK_ACCOUNT_RULE: {"description": "an account's grant"},
            **here_schemas,
            **there_schemas,
        },
    )


def test_a_computer_keeps_the_grants_that_name_it_and_the_ones_for_an_embedders_api() -> None:
    kept = {
        name: is_computer_own_permission(name, _THIS_DEVICE, _API_PREFIXES)
        for name in (
            _SHARED_HERE,
            _SHARED_ELSEWHERE,
            _COMMANDS_HERE,
            _COMMANDS_ELSEWHERE,
            _WORKSPACES_READ,
            f"minds-workspaces-destroy-{AgentId()}",
            _ACCOUNTS_READ,
            "latchkey-self-read-devices",
            "minds-file-server-read-/home/me/from-before-grants-named-a-computer",
        )
    }

    assert [name for name, is_kept in kept.items() if is_kept] == [
        _SHARED_HERE,
        _COMMANDS_HERE,
        _WORKSPACES_READ,
        next(name for name in kept if name.startswith("minds-workspaces-destroy-")),
        _ACCOUNTS_READ,
    ]


def test_selecting_a_computers_grants_takes_its_permissions_its_route_agreements_and_their_definitions() -> None:
    selected = select_computer_grants(_machine_policy_before_the_split(), _THIS_DEVICE, _API_PREFIXES)

    assert _self_permissions(selected) == [_SHARED_HERE, _COMMANDS_HERE, _WORKSPACES_READ, _ACCOUNTS_READ]
    assert [(grant.scope, grant.device_id) for grant in list_desktop_egress_grants(selected)] == [
        ("slack-api", str(_THIS_DEVICE))
    ]
    # A grant that was turned off keeps its definition, which is what lets it be turned on again.
    assert set(selected.schemas) == {
        _SHARED_HERE,
        _COMMANDS_HERE,
        _WORKSPACES_READ,
        _ACCOUNTS_READ,
        _SHARED_HERE_AND_TURNED_OFF,
        f"desktop-egress:{_THIS_DEVICE}:slack-api",
    }


def test_selecting_from_a_policy_that_holds_nothing_of_the_computers_selects_nothing() -> None:
    selected = select_computer_grants(AGENT_BASELINE_PERMISSIONS, _THIS_DEVICE, _API_PREFIXES)

    assert selected == LatchkeyPermissionsConfig()


def test_a_computers_policy_is_the_baseline_the_hosts_agents_and_its_own_grants() -> None:
    agent_id = AgentId()
    existing_schemas = dict(_machine_policy_before_the_split().schemas)
    existing_schemas["minds-api-proxy-per-agent-unauthorized"] = {"registered": [str(agent_id)]}
    existing = LatchkeyPermissionsConfig(rules=_machine_policy_before_the_split().rules, schemas=existing_schemas)

    policy = build_computer_policy(existing, (existing,), _THIS_DEVICE, _API_PREFIXES)

    assert _self_permissions(policy) == [
        *_baseline_self_permissions(),
        PERM_PERMISSION_REQUESTS_CHANGED,
        _SHARED_HERE,
        _COMMANDS_HERE,
        _WORKSPACES_READ,
        _ACCOUNTS_READ,
    ]
    assert policy.schemas["minds-api-proxy-per-agent-unauthorized"] == {"registered": [str(agent_id)]}
    # Nothing of another computer's, and no grant for a third-party service, which is the machine's to keep.
    rule_keys = [key for rule in policy.rules for key in rule]
    assert _SLACK_ACCOUNT_RULE not in rule_keys
    assert f"desktop-egress:{_OTHER_DEVICE}:slack-api" not in rule_keys
    assert f"desktop-egress:{_THIS_DEVICE}:slack-api" in rule_keys
    assert not {_SHARED_ELSEWHERE, _COMMANDS_ELSEWHERE, _SLACK_ACCOUNT_RULE} & set(policy.schemas)


def test_a_computers_policy_with_nothing_to_take_from_is_its_baseline() -> None:
    assert build_computer_policy(None, (), _THIS_DEVICE, _API_PREFIXES) == COMPUTER_BASELINE_PERMISSIONS


def _host_whose_machine_keeps_its_own_policy(data_dir: Path) -> HostId:
    """A host whose machine named, at this computer's last read of it, the operation that sets a route."""
    host_id = HostId.generate()
    record_operations_named_by_machine(data_dir, host_id, frozenset({"snapshot", "policy.grant", "policy.route"}))
    return host_id


def test_taking_over_merges_the_machines_old_grants_into_the_file_once(tmp_path: Path) -> None:
    host_id, agent_id = _host_whose_machine_keeps_its_own_policy(tmp_path), AgentId()
    register_agent_for_host(tmp_path, host_id, agent_id)
    path = permissions_path_for_host(tmp_path, host_id)
    was_taken_over_before = has_taken_over_computer_policy(tmp_path, host_id)

    take_over_computer_policy(tmp_path, host_id, _THIS_DEVICE, _machine_policy_before_the_split(), _API_PREFIXES)

    taken_over = load_permissions(path)
    assert not was_taken_over_before
    assert has_taken_over_computer_policy(tmp_path, host_id)
    assert _self_permissions(taken_over)[-4:] == [_SHARED_HERE, _COMMANDS_HERE, _WORKSPACES_READ, _ACCOUNTS_READ]
    assert PERM_PERMISSION_REQUESTS_CHANGED in _self_permissions(taken_over)
    assert list_registered_agent_ids_for_host(tmp_path, host_id) == frozenset({agent_id})
    assert read_permissions_format_version(tmp_path, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION

    # A grant turned off afterwards is not brought back by the machine's fragment.
    save_permissions(path, COMPUTER_BASELINE_PERMISSIONS)
    take_over_computer_policy(tmp_path, host_id, _THIS_DEVICE, _machine_policy_before_the_split(), _API_PREFIXES)
    assert load_permissions(path) == COMPUTER_BASELINE_PERMISSIONS


def test_taking_over_drops_what_a_copy_of_the_machines_policy_held_for_others(tmp_path: Path) -> None:
    host_id = _host_whose_machine_keeps_its_own_policy(tmp_path)
    path = permissions_path_for_host(tmp_path, host_id)
    save_permissions(path, _machine_policy_before_the_split())

    take_over_computer_policy(tmp_path, host_id, _THIS_DEVICE, None, _API_PREFIXES)

    taken_over = load_permissions(path)
    assert _self_permissions(taken_over)[-4:] == [_SHARED_HERE, _COMMANDS_HERE, _WORKSPACES_READ, _ACCOUNTS_READ]
    assert _SLACK_ACCOUNT_RULE not in [key for rule in taken_over.rules for key in rule]
    assert _SHARED_ELSEWHERE not in _self_permissions(taken_over)


def test_taking_over_for_a_host_with_no_file_writes_the_baseline(tmp_path: Path) -> None:
    host_id = _host_whose_machine_keeps_its_own_policy(tmp_path)

    take_over_computer_policy(tmp_path, host_id, _THIS_DEVICE, None, _API_PREFIXES)

    assert load_permissions(permissions_path_for_host(tmp_path, host_id)) == COMPUTER_BASELINE_PERMISSIONS
    assert has_taken_over_computer_policy(tmp_path, host_id)


@pytest.mark.parametrize(
    "operations_named_by_the_machine",
    [
        pytest.param(None, id="never-read"),
        pytest.param(frozenset(), id="names-nothing"),
        pytest.param(frozenset({"snapshot", "policy.grant"}), id="takes-whole-policies"),
    ],
)
def test_taking_over_is_refused_for_a_host_whose_machine_keeps_no_policy_of_its_own(
    tmp_path: Path, operations_named_by_the_machine: frozenset[str] | None
) -> None:
    """The file of such a host is the only place its other grants are, or a copy of where they are."""
    host_id = HostId.generate()
    if operations_named_by_the_machine is not None:
        record_operations_named_by_machine(tmp_path, host_id, operations_named_by_the_machine)
    path = permissions_path_for_host(tmp_path, host_id)
    save_permissions(path, _machine_policy_before_the_split())
    policy_before = path.read_bytes()

    with pytest.raises(HostPolicyNotComputersOwnError, match=r"policy\.route") as refused:
        take_over_computer_policy(tmp_path, host_id, _THIS_DEVICE, None, _API_PREFIXES)

    assert refused.value.host_id == host_id
    assert path.read_bytes() == policy_before
    assert not has_taken_over_computer_policy(tmp_path, host_id)


def test_a_takeover_interrupted_before_its_record_is_written_ends_the_same_when_it_is_run_again(
    tmp_path: Path,
) -> None:
    """The second run reads the file the first one already rewrote, and the machine's fragment once more."""
    host_id = _host_whose_machine_keeps_its_own_policy(tmp_path)
    agent_id = AgentId()
    path = permissions_path_for_host(tmp_path, host_id)
    save_permissions(path, _machine_policy_before_the_split())
    register_agent_for_host(tmp_path, host_id, agent_id)
    # A directory where the record goes is what fails the write of the record.
    record_path = computer_policy_record_path(tmp_path, host_id)
    record_path.mkdir()

    with pytest.raises(LatchkeyStoreError, match="Failed to record this computer's policy"):
        take_over_computer_policy(tmp_path, host_id, _THIS_DEVICE, _machine_policy_before_the_split(), _API_PREFIXES)
    policy_after_the_interrupted_run = path.read_bytes()
    is_recorded_after_the_interrupted_run = has_taken_over_computer_policy(tmp_path, host_id)
    record_path.rmdir()

    take_over_computer_policy(tmp_path, host_id, _THIS_DEVICE, _machine_policy_before_the_split(), _API_PREFIXES)

    assert not is_recorded_after_the_interrupted_run
    assert has_taken_over_computer_policy(tmp_path, host_id)
    assert path.read_bytes() == policy_after_the_interrupted_run
    taken_over = load_permissions(path)
    assert _self_permissions(taken_over)[-4:] == [_SHARED_HERE, _COMMANDS_HERE, _WORKSPACES_READ, _ACCOUNTS_READ]
    assert _SLACK_ACCOUNT_RULE not in [key for rule in taken_over.rules for key in rule]
    assert list_registered_agent_ids_for_host(tmp_path, host_id) == frozenset({agent_id})


# How long the test that holds a host's file waits for a change that must not be made meanwhile.
_WAIT_FOR_WHAT_MUST_NOT_HAPPEN_SECONDS = 0.2


def _set_registered_agents_then_say_so(
    data_dir: Path, host_id: HostId, agent_ids: frozenset[AgentId], finished: threading.Event
) -> None:
    set_registered_agents_for_host(data_dir, host_id, agent_ids)
    finished.set()


def _take_over_then_say_so(data_dir: Path, host_id: HostId, finished: threading.Event) -> None:
    take_over_computer_policy(data_dir, host_id, _THIS_DEVICE, None, _API_PREFIXES)
    finished.set()


def _a_copy_of_the_machines_policy_with_one_agent(data_dir: Path) -> tuple[HostId, AgentId]:
    """A host whose machine now keeps its own policy, with the copy of its whole policy from before it did."""
    host_id, agent_id = _host_whose_machine_keeps_its_own_policy(data_dir), AgentId()
    save_permissions(permissions_path_for_host(data_dir, host_id), _machine_policy_before_the_split())
    register_agent_for_host(data_dir, host_id, agent_id)
    return host_id, agent_id


def test_a_writer_of_a_hosts_agents_waits_for_the_takeover_and_writes_on_what_it_left(tmp_path: Path) -> None:
    """A writer that had read the copy before the takeover's write would put the machine's whole policy back."""
    host_id, first_agent_id = _a_copy_of_the_machines_policy_with_one_agent(tmp_path)
    second_agent_id = AgentId()
    writer_finished = threading.Event()

    with ConcurrencyGroup(name=f"takeover-then-writer-{uuid4().hex}") as group:
        with host_policy_lock(tmp_path, host_id):
            writer = group.start_new_thread(
                target=_set_registered_agents_then_say_so,
                args=(tmp_path, host_id, frozenset({first_agent_id, second_agent_id}), writer_finished),
                name="agent-list-writer",
            )
            is_written_while_the_file_was_held = writer_finished.wait(timeout=_WAIT_FOR_WHAT_MUST_NOT_HAPPEN_SECONDS)
            take_over_computer_policy(tmp_path, host_id, _THIS_DEVICE, None, _API_PREFIXES)
        writer.join()

    policy = load_permissions(permissions_path_for_host(tmp_path, host_id))
    assert not is_written_while_the_file_was_held
    assert list_registered_agent_ids_for_host(tmp_path, host_id) == frozenset({first_agent_id, second_agent_id})
    assert _self_permissions(policy)[-4:] == [_SHARED_HERE, _COMMANDS_HERE, _WORKSPACES_READ, _ACCOUNTS_READ]
    assert _SLACK_ACCOUNT_RULE not in [key for rule in policy.rules for key in rule]
    assert has_taken_over_computer_policy(tmp_path, host_id)


def test_a_takeover_waits_for_a_writer_of_the_hosts_agents_and_keeps_the_agent_it_registered(tmp_path: Path) -> None:
    host_id, first_agent_id = _a_copy_of_the_machines_policy_with_one_agent(tmp_path)
    second_agent_id = AgentId()
    takeover_finished = threading.Event()

    with ConcurrencyGroup(name=f"writer-then-takeover-{uuid4().hex}") as group:
        with host_policy_lock(tmp_path, host_id):
            taker = group.start_new_thread(
                target=_take_over_then_say_so, args=(tmp_path, host_id, takeover_finished), name="takeover"
            )
            is_taken_over_while_the_file_was_held = takeover_finished.wait(
                timeout=_WAIT_FOR_WHAT_MUST_NOT_HAPPEN_SECONDS
            )
            register_agent_for_host(tmp_path, host_id, second_agent_id)
        taker.join()

    policy = load_permissions(permissions_path_for_host(tmp_path, host_id))
    assert not is_taken_over_while_the_file_was_held
    assert list_registered_agent_ids_for_host(tmp_path, host_id) == frozenset({first_agent_id, second_agent_id})
    assert _self_permissions(policy)[-4:] == [_SHARED_HERE, _COMMANDS_HERE, _WORKSPACES_READ, _ACCOUNTS_READ]
    assert _SLACK_ACCOUNT_RULE not in [key for rule in policy.rules for key in rule]
    assert has_taken_over_computer_policy(tmp_path, host_id)
