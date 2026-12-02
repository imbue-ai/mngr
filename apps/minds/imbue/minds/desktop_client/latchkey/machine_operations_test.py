import json
import threading
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import pytest
from pydantic import Field
from pydantic import JsonValue
from pydantic import SecretStr
from pydantic import SkipValidation

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.desktop_client.host_access_material import derive_openssh_public_key_line
from imbue.minds.desktop_client.host_access_material import host_access_paths
from imbue.minds.desktop_client.latchkey.machine_access import MACHINE_NEWER_FAILURE
from imbue.minds.desktop_client.latchkey.machine_access import MachineAccess
from imbue.minds.desktop_client.latchkey.machine_access import MachineUnreachableError
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperationError
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_operations import MachinePolicyChangedOperationError
from imbue.minds.desktop_client.latchkey.machine_operations import PERMISSIONS_FORMAT_NEWER_FAILURE
from imbue.minds.desktop_client.latchkey.machine_operations import WebAccessOutcome
from imbue.minds.desktop_client.latchkey.machine_operations import describe_machine_failure
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import DoorwayAnswer
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import DoorwayMachine
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import ReceivedDoorwayRequest
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import build_operator_over_one_machine
from imbue.minds.desktop_client.latchkey.mock_local_doorway_test import ReceivedWebAccess
from imbue.minds.desktop_client.latchkey.mock_local_doorway_test import running_local_doorway_stand_in
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.latchkey.testing import OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.minds.desktop_client.testing import generate_test_ssh_private_key
from imbue.minds.desktop_client.testing import generate_test_ssh_public_key_line
from imbue.minds.desktop_client.user_facing_failure import UserFacingFailure
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_latchkey.baseline_permissions import SCOPE_LATCHKEY_SELF
from imbue.mngr_latchkey.computer_policy import has_taken_over_computer_policy
from imbue.mngr_latchkey.migrations.interface import PermissionsFormatNewerError
from imbue.mngr_latchkey.migrations.interface import PermissionsMigrationContext
from imbue.mngr_latchkey.primitives import MachinePolicyFingerprint
from imbue.mngr_latchkey.primitives import PermissionsFormatVersion
from imbue.mngr_latchkey.remote._mirror import record_machine_as_newer
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote.credentials import FetchedMachineState
from imbue.mngr_latchkey.remote.credentials import MachineCredentials
from imbue.mngr_latchkey.remote.credentials import _write_machine_policy_record
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.remote.doorway_owner import DoorwayOwnerRequest
from imbue.mngr_latchkey.remote.errors import MachineNewerError
from imbue.mngr_latchkey.remote.errors import MachinePolicyChangedError
from imbue.mngr_latchkey.remote.errors import MachineTransferError
from imbue.mngr_latchkey.remote.errors import RemoteGatewayError
from imbue.mngr_latchkey.remote.errors import SentToMachine
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import desktop_egress_rules_path_for_host
from imbue.mngr_latchkey.store import load_permissions
from imbue.mngr_latchkey.store import permissions_path_for_host

_EMPTY_POLICY = '{"rules": []}'
_SLACK_POLICY = '{"rules": [{"slack-api:a@example.com": ["slack-read-all"]}]}'
_SLACK_WRITE_POLICY = '{"rules": [{"slack-api:a@example.com": ["slack-read-all", "slack-write"]}]}'
_SLACK_DESKTOP_EGRESS_RULES = '{"slack": ["device-1"]}'
_MACHINE_FINGERPRINT = MachinePolicyFingerprint("fingerprint-3307")
_READ_AS_THIS_INSTALL = f"refresh as {device_id_for_test('machine-operations')}"


class _RecordingMachine(MachineCredentials):
    """A machine that records what it was asked to do instead of exchanging anything with a VPS."""

    calls: list[str] = Field(default_factory=list, description="Each exchange this machine was asked for, in order.")
    refusal: str = Field(
        default="", description="When set, the reason every exchange is refused with, as a failed policy push."
    )
    store_failure: str = Field(
        default="", description="When set, the reason this computer's own copies cannot be read or written."
    )
    raised: SkipValidation[Exception | None] = Field(
        default=None, description="When set, the error every exchange raises, as it reaches the operator."
    )
    changes_from_another_computer: list[str] = Field(
        default_factory=list,
        description="Each one has the next push find the machine holding another policy than it was made from.",
    )
    policy_adopted_on_refresh: str | None = Field(
        default=None,
        description="When set, the policy a read puts over this computer's copy, as adopting the machine's does.",
    )

    def refresh(self, migration_context: PermissionsMigrationContext | None) -> FetchedMachineState:
        self._note("read" if migration_context is None else f"refresh as {migration_context.device_id}")
        data_dir = self.latchkey.plugin_data_dir
        if self.policy_adopted_on_refresh is not None:
            permissions_path_for_host(data_dir, self.host_id).write_text(self.policy_adopted_on_refresh)
        _write_machine_policy_record(data_dir, self.host_id, _MACHINE_FINGERPRINT)
        return FetchedMachineState(
            credentials=None,
            permissions_json=None,
            desktop_egress_rules_json=None,
            permissions_format_version=PermissionsFormatVersion(0),
            policy_fingerprint=_MACHINE_FINGERPRINT,
            custom_service_registrations={},
        )

    def connect_service(self, service_name: str, account: str) -> None:
        self._note(f"connect {service_name} {account}")

    def disconnect_account(self, service_name: str, account: str, is_service_deregistered: bool) -> None:
        self._note(f"disconnect {service_name} {account}" + (" and deregister" if is_service_deregistered else ""))

    def set_permissions(self, permissions_json: str) -> None:
        if self.changes_from_another_computer:
            self.changes_from_another_computer.pop(0)
            raise MachinePolicyChangedError(self.host_id, "VPS vps-test holds another policy")
        self._note(f"set_permissions {permissions_json}")
        _write_machine_policy_record(self.latchkey.plugin_data_dir, self.host_id, _MACHINE_FINGERPRINT)

    def set_permissions_and_desktop_egress_rules(self, permissions_json: str, desktop_egress_rules_json: str) -> None:
        self._note(f"set_permissions_and_desktop_egress_rules {permissions_json} {desktop_egress_rules_json}")

    def register_service(self, service_name: str) -> None:
        self._note(f"register {service_name}")

    def deregister_service(self, service_name: str) -> None:
        self._note(f"deregister {service_name}")

    def _note(self, call: str) -> None:
        if self.raised is not None:
            raise self.raised
        if self.refusal:
            raise MachineTransferError(
                host_id=self.host_id,
                vps_name="vps-test",
                sent=frozenset({SentToMachine.PERMISSIONS}),
                expected=frozenset(),
                reason=self.refusal,
            )
        if self.store_failure:
            raise LatchkeyStoreError(self.store_failure)
        self.calls.append(call)


class _RecordedAccess(MachineAccess):
    """Access that opens a recording machine, so the operator's own decisions are what is under test.

    Whether a workspace *has* a machine still goes through the real
    :meth:`MachineAccess.machine_host_for`, which is the decision the rest of
    the pane depends on.
    """

    machine: _RecordingMachine = Field(description="The machine every workspace with one resolves to.")
    opening_refusal: str = Field(default="", description="When set, the reason the machine cannot be opened at all.")

    @contextmanager
    def open_machine(self, workspace_agent_id: str, host_id: HostId) -> Generator[MachineCredentials, None, None]:
        del workspace_agent_id, host_id
        if self.opening_refusal:
            raise MachineUnreachableError(
                self.opening_refusal, UserFacingFailure(message="The machine can't be reached.", remedy=None)
            )
        yield self.machine


def _operator(
    tmp_path: Path,
    *,
    is_machine_of_its_own: bool,
    policy: str | None = None,
    desktop_egress_rules: str | None = None,
    refusal: str = "",
    store_failure: str = "",
    opening_refusal: str = "",
    raised: Exception | None = None,
    changes_from_another_computer: Sequence[str] = (),
    policy_adopted_on_refresh: str | None = None,
) -> tuple[MachineOperator, _RecordingMachine, str]:
    """An operator over one workspace, and the machine (if any) that workspace resolves to."""
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir(parents=True)
    latchkey = FakeAccountsLatchkey(latchkey_directory=latchkey_directory, latchkey_binary="/nonexistent")
    agent_id = AgentId()
    host_id = HostId.generate()
    if is_machine_of_its_own:
        store_machine_encryption_key(latchkey.plugin_data_dir, host_id, SecretStr("machine-key-4471"))
    if policy is not None:
        permissions_path = permissions_path_for_host(latchkey.plugin_data_dir, host_id)
        permissions_path.parent.mkdir(parents=True, exist_ok=True)
        permissions_path.write_text(policy)
    if desktop_egress_rules is not None:
        rules_path = desktop_egress_rules_path_for_host(latchkey.plugin_data_dir, host_id)
        rules_path.parent.mkdir(parents=True, exist_ok=True)
        rules_path.write_text(desktop_egress_rules)
    machine = _RecordingMachine(
        host=cast(OuterHostInterface, object()),
        latchkey=latchkey,
        host_id=host_id,
        refusal=refusal,
        store_failure=store_failure,
        raised=raised,
        changes_from_another_computer=list(changes_from_another_computer),
        policy_adopted_on_refresh=policy_adopted_on_refresh,
    )
    access = _RecordedAccess(
        latchkey=latchkey,
        device_id=device_id_for_test("machine-operations"),
        concurrency_group=ConcurrencyGroup(name="machine-operations-test"),
        backend_resolver=FixedHostBackendResolver(
            url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
        ),
        machine=machine,
        opening_refusal=opening_refusal,
    )
    return MachineOperator(access=access), machine, str(agent_id)


def test_a_local_workspaces_state_is_already_where_its_gateway_reads_it(tmp_path: Path) -> None:
    """A workspace with no machine of its own has nothing to carry: the local edit is the whole change."""
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=False, policy=_EMPTY_POLICY)

    operator.push_permissions(agent_id)
    operator.push_permissions_and_desktop_egress_rules(agent_id)
    operator.connect_service(agent_id, "slack", "a@example.com")
    operator.refresh(agent_id)

    assert machine.calls == []


def test_a_permissions_edit_travels_to_the_machine_as_a_whole_snapshot(tmp_path: Path) -> None:
    """The machine's gateway enforces the whole file, so the whole file is what is pushed."""
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True, policy=_SLACK_POLICY)

    operator.push_permissions(agent_id)

    assert machine.calls == [f"set_permissions {_SLACK_POLICY}"]


def test_a_permissions_edit_with_no_canonical_file_pushes_nothing(tmp_path: Path) -> None:
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True)

    operator.push_permissions(agent_id)

    assert machine.calls == []


def test_a_desktop_egress_edit_travels_as_both_snapshots_in_one_exchange(tmp_path: Path) -> None:
    operator, machine, agent_id = _operator(
        tmp_path,
        is_machine_of_its_own=True,
        policy=_SLACK_POLICY,
        desktop_egress_rules=_SLACK_DESKTOP_EGRESS_RULES,
    )

    operator.push_permissions_and_desktop_egress_rules(agent_id)

    assert machine.calls == [f"set_permissions_and_desktop_egress_rules {_SLACK_POLICY} {_SLACK_DESKTOP_EGRESS_RULES}"]


def test_a_desktop_egress_edit_with_no_rules_copy_to_push_fails(tmp_path: Path) -> None:
    """The caller writes the copy right before the push, so a missing one is a failed write, not an empty file."""
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True, policy=_SLACK_POLICY)

    with pytest.raises(MachineOperationError, match="no copy of the desktop egress rules") as failure:
        operator.push_permissions_and_desktop_egress_rules(agent_id)

    assert failure.value.transfer is None
    assert machine.calls == []


def test_a_desktop_egress_edit_with_no_canonical_policy_pushes_nothing(tmp_path: Path) -> None:
    operator, machine, agent_id = _operator(
        tmp_path, is_machine_of_its_own=True, desktop_egress_rules=_SLACK_DESKTOP_EGRESS_RULES
    )

    operator.push_permissions_and_desktop_egress_rules(agent_id)

    assert machine.calls == []


def test_a_machine_that_refuses_a_desktop_egress_edit_fails_the_call_that_asked_for_it(tmp_path: Path) -> None:
    operator, _machine, agent_id = _operator(
        tmp_path,
        is_machine_of_its_own=True,
        policy=_SLACK_POLICY,
        desktop_egress_rules=_SLACK_DESKTOP_EGRESS_RULES,
        refusal="the VPS said no",
    )

    with pytest.raises(MachineOperationError, match="the VPS said no"):
        operator.push_permissions_and_desktop_egress_rules(agent_id)


def _edit_making_the_policy(
    operator: MachineOperator,
    machine: _RecordingMachine,
    agent_id: str,
    policy: str,
    # Gains what the copy here said each time the edit ran.
    copies_edited_out: list[str],
) -> Callable[[], None]:
    """An edit that makes this computer's copy say ``policy`` and pushes it."""
    permissions_path = permissions_path_for_host(machine.latchkey.plugin_data_dir, machine.host_id)

    def edit() -> None:
        copies_edited_out.append(permissions_path.read_text())
        permissions_path.write_text(policy)
        operator.push_permissions(agent_id)

    return edit


def test_an_edit_of_the_policy_just_read_costs_the_one_exchange_of_its_push(tmp_path: Path) -> None:
    """The read the Permissions tab opened with is the read the edit is made on, and each push stands in for the next."""
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True, policy=_SLACK_POLICY)
    copies_edited: list[str] = []
    operator.refresh(agent_id)

    operator.carry_policy_edit(
        agent_id, _edit_making_the_policy(operator, machine, agent_id, _SLACK_WRITE_POLICY, copies_edited)
    )
    operator.carry_policy_edit(
        agent_id, _edit_making_the_policy(operator, machine, agent_id, _EMPTY_POLICY, copies_edited)
    )

    assert machine.calls == [
        _READ_AS_THIS_INSTALL,
        f"set_permissions {_SLACK_WRITE_POLICY}",
        f"set_permissions {_EMPTY_POLICY}",
    ]
    assert copies_edited == [_SLACK_POLICY, _SLACK_WRITE_POLICY]


def test_an_edit_of_a_policy_never_read_from_the_machine_is_made_on_a_fresh_read(tmp_path: Path) -> None:
    """Nothing says the copy here is the machine's, so it is not edited as it stands."""
    operator, machine, agent_id = _operator(
        tmp_path, is_machine_of_its_own=True, policy=_EMPTY_POLICY, policy_adopted_on_refresh=_SLACK_POLICY
    )
    copies_edited: list[str] = []

    operator.carry_policy_edit(
        agent_id, _edit_making_the_policy(operator, machine, agent_id, _SLACK_WRITE_POLICY, copies_edited)
    )

    assert machine.calls == [_READ_AS_THIS_INSTALL, f"set_permissions {_SLACK_WRITE_POLICY}"]
    assert copies_edited == [_SLACK_POLICY]


def test_an_edit_the_machine_has_moved_on_from_is_made_again_on_the_policy_it_holds(tmp_path: Path) -> None:
    """A grant made from another computer since the last read refuses the push, is read, and survives the edit."""
    operator, machine, agent_id = _operator(
        tmp_path,
        is_machine_of_its_own=True,
        policy=_SLACK_POLICY,
        changes_from_another_computer=("a grant",),
    )
    copies_edited: list[str] = []
    operator.refresh(agent_id)
    machine_calls_before_the_edit = list(machine.calls)
    permissions_path = permissions_path_for_host(machine.latchkey.plugin_data_dir, machine.host_id)

    def adopt_the_other_computers_grant_then_edit() -> None:
        # The second run follows a read, which this machine answers by leaving the other computer's grant here.
        if copies_edited:
            permissions_path.write_text(_SLACK_WRITE_POLICY)
        _edit_making_the_policy(operator, machine, agent_id, _EMPTY_POLICY, copies_edited)()

    operator.carry_policy_edit(agent_id, adopt_the_other_computers_grant_then_edit)

    assert machine.calls == [*machine_calls_before_the_edit, _READ_AS_THIS_INSTALL, f"set_permissions {_EMPTY_POLICY}"]
    assert copies_edited == [_SLACK_POLICY, _SLACK_WRITE_POLICY]


def test_a_push_the_machine_refuses_as_made_from_another_policy_says_so(tmp_path: Path) -> None:
    """Told apart from every other failure, so a caller can read the machine and make its edit again."""
    operator, machine, agent_id = _operator(
        tmp_path, is_machine_of_its_own=True, policy=_SLACK_POLICY, changes_from_another_computer=("a grant",)
    )

    with pytest.raises(MachinePolicyChangedOperationError, match="holds another policy") as failure:
        operator.push_permissions(agent_id)

    assert failure.value.explained_failure is None
    assert machine.calls == []


def test_an_edit_is_not_made_on_top_of_one_the_machine_never_took(tmp_path: Path) -> None:
    """A failed push leaves its edit in the copy here, which the machine never held: the next edit reads first."""
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True, policy=_SLACK_POLICY)
    operator.refresh(agent_id)
    permissions_path_for_host(machine.latchkey.plugin_data_dir, machine.host_id).write_text(_SLACK_WRITE_POLICY)

    operator.carry_policy_edit(agent_id, _edit_making_the_policy(operator, machine, agent_id, _EMPTY_POLICY, []))

    assert machine.calls == [_READ_AS_THIS_INSTALL, _READ_AS_THIS_INSTALL, f"set_permissions {_EMPTY_POLICY}"]


def test_an_edit_that_finds_nothing_to_change_exchanges_nothing(tmp_path: Path) -> None:
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True, policy=_SLACK_POLICY)
    operator.refresh(agent_id)

    operator.carry_policy_edit(agent_id, lambda: None)

    assert machine.calls == [_READ_AS_THIS_INSTALL]


def test_an_edit_of_a_local_workspaces_policy_is_the_whole_change(tmp_path: Path) -> None:
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=False, policy=_SLACK_POLICY)
    copies_edited: list[str] = []

    operator.carry_policy_edit(
        agent_id, _edit_making_the_policy(operator, machine, agent_id, _SLACK_WRITE_POLICY, copies_edited)
    )

    assert machine.calls == []
    assert copies_edited == [_SLACK_POLICY]


def test_an_edit_is_not_made_for_a_machine_this_build_leaves_alone(tmp_path: Path) -> None:
    """Found out before anything is edited, so the copy here is not left saying what the machine never will."""
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True, policy=_SLACK_POLICY)
    record_machine_as_newer(machine.latchkey.plugin_data_dir, machine.host_id)
    copies_edited: list[str] = []

    with pytest.raises(MachineOperationError) as failure:
        operator.carry_policy_edit(
            agent_id, _edit_making_the_policy(operator, machine, agent_id, _SLACK_WRITE_POLICY, copies_edited)
        )

    assert failure.value.explained_failure == MACHINE_NEWER_FAILURE
    assert copies_edited == []
    assert machine.calls == []


def test_a_sign_out_clears_the_account_on_the_machine_itself(tmp_path: Path) -> None:
    """Clearing only the copy here would leave the machine's agents still able to use the credential."""
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True)

    operator.disconnect_account(agent_id, "slack", "a@example.com", is_service_deregistered=False)

    assert machine.calls == ["disconnect slack a@example.com"]


def test_a_sign_out_of_a_custom_services_last_account_deregisters_it_on_the_machine(tmp_path: Path) -> None:
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True)

    operator.disconnect_account(agent_id, "custom_https_example_com", "me@example.com", is_service_deregistered=True)

    assert machine.calls == ["disconnect custom_https_example_com me@example.com and deregister"]


def test_a_read_asks_the_machine_what_it_holds_as_this_install(tmp_path: Path) -> None:
    """The device a read names is the one a migrated file-sharing grant is scoped to."""
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True)

    operator.refresh(agent_id)

    assert machine.calls == [f"refresh as {device_id_for_test('machine-operations')}"]


def test_a_machine_that_refuses_a_change_fails_the_call_that_asked_for_it(tmp_path: Path) -> None:
    """Nothing retries behind the user's back, so the caller has to hear it while it can still say so."""
    operator, _machine, agent_id = _operator(
        tmp_path, is_machine_of_its_own=True, policy=_EMPTY_POLICY, refusal="the VPS said no"
    )

    with pytest.raises(MachineOperationError, match="the VPS said no") as failure:
        operator.push_permissions(agent_id)

    transfer = failure.value.transfer
    assert transfer is not None
    assert (transfer.sent, transfer.expected) == ({SentToMachine.PERMISSIONS}, frozenset())


def test_a_local_copy_that_cannot_be_read_fails_the_call_the_same_way(tmp_path: Path) -> None:
    """An unusable machine store or policy file fails the same action for the same user.

    The exchange reads and writes this computer's copies as well as the
    machine's, so those failures have to reach the caller as one kind of thing
    rather than escaping as an unhandled error.
    """
    operator, _machine, agent_id = _operator(
        tmp_path, is_machine_of_its_own=True, store_failure="the machine store is unreadable"
    )

    with pytest.raises(MachineOperationError, match="the machine store is unreadable"):
        operator.refresh(agent_id)


def test_a_machine_that_cannot_be_opened_fails_the_call_that_asked_for_it(tmp_path: Path) -> None:
    """A sleeping workspace, or an unreachable one, reads the same as one that refused."""
    operator, _machine, agent_id = _operator(
        tmp_path, is_machine_of_its_own=True, policy=_EMPTY_POLICY, opening_refusal="that workspace is asleep"
    )

    with pytest.raises(MachineOperationError, match="that workspace is asleep") as failure:
        operator.connect_service(agent_id, "slack", "a@example.com")

    assert failure.value.transfer is None


def test_a_workspace_this_app_does_not_know_cannot_be_carried_to(tmp_path: Path) -> None:
    """An unresolvable workspace is not a local one: guessing would edit the wrong machine's policy."""
    operator, machine, _agent_id = _operator(tmp_path, is_machine_of_its_own=True, policy=_EMPTY_POLICY)

    operator.push_permissions(str(AgentId()))

    assert machine.calls == []


def _raised_from(error: Exception, cause: Exception) -> Exception:
    """``error`` as it looks once raised from ``cause``."""
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("raised", "expected_failure"),
    [
        pytest.param(MachineNewerError("vps-test"), MACHINE_NEWER_FAILURE, id="the-machine-is-newer"),
        pytest.param(
            _raised_from(RemoteGatewayError("Could not read the machine"), MachineNewerError("vps-test")),
            MACHINE_NEWER_FAILURE,
            id="the-machine-is-newer-under-another-error",
        ),
        pytest.param(
            _raised_from(
                RemoteGatewayError("Could not migrate the policy"),
                PermissionsFormatNewerError("the policy is in format 9"),
            ),
            PERMISSIONS_FORMAT_NEWER_FAILURE,
            id="the-policy-format-is-newer-under-another-error",
        ),
    ],
)
def test_a_failure_is_explained_by_whichever_of_its_causes_explains_itself(
    tmp_path: Path, raised: Exception, expected_failure: UserFacingFailure
) -> None:
    """A cause that explains itself is routinely wrapped on its way to the operator, so the whole chain is read."""
    operator, _machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True, raised=raised)

    with pytest.raises(MachineOperationError) as failure:
        operator.refresh(agent_id)

    assert failure.value.explained_failure == expected_failure
    assert describe_machine_failure(failure.value, "The caller's own sentence.") == expected_failure


def test_a_failure_none_of_whose_causes_explains_itself_is_told_in_the_callers_sentence(tmp_path: Path) -> None:
    operator, _machine, agent_id = _operator(
        tmp_path,
        is_machine_of_its_own=True,
        raised=_raised_from(RemoteGatewayError("Could not read the machine"), OSError("connection reset")),
    )

    with pytest.raises(MachineOperationError) as failure:
        operator.refresh(agent_id)

    assert failure.value.explained_failure is None
    assert describe_machine_failure(failure.value, "The caller's own sentence.") == UserFacingFailure(
        message="The caller's own sentence.", remedy=None
    )


def test_a_read_for_a_page_reads_the_machine_without_bringing_its_policy_up_to_date(tmp_path: Path) -> None:
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True, policy=_SLACK_POLICY)

    operator.read(agent_id)

    assert machine.calls == ["read"]


def test_the_machine_is_read_only_when_the_copies_are_not_what_it_last_answered_for(tmp_path: Path) -> None:
    operator, machine, agent_id = _operator(tmp_path, is_machine_of_its_own=True, policy=_SLACK_POLICY)

    operator.read_unless_copies_are_current(agent_id)
    operator.read_unless_copies_are_current(agent_id)

    assert machine.calls == ["read"]


def test_a_registration_is_carried_to_the_machine_and_a_local_workspace_has_none_to_carry(tmp_path: Path) -> None:
    operator, machine, agent_id = _operator(tmp_path / "remote", is_machine_of_its_own=True)
    local_operator, local_machine, local_agent_id = _operator(tmp_path / "local", is_machine_of_its_own=False)

    operator.register_service(agent_id, "custom_https_api_example_com")
    operator.deregister_service(agent_id, "custom_https_api_example_com")
    local_operator.register_service(local_agent_id, "custom_https_api_example_com")
    local_operator.deregister_service(local_agent_id, "custom_https_api_example_com")

    assert machine.calls == ["register custom_https_api_example_com", "deregister custom_https_api_example_com"]
    assert local_machine.calls == []


def _operator_over_a_doorway(tmp_path: Path, machine: DoorwayMachine) -> tuple[MachineOperator, str]:
    host_id, agent_id = HostId.generate(), AgentId()
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir(parents=True)
    latchkey = FakeAccountsLatchkey(latchkey_directory=latchkey_directory, latchkey_binary="/nonexistent")
    store_machine_encryption_key(latchkey.plugin_data_dir, host_id, SecretStr("machine-key-4471"))
    operator, _resolver = build_operator_over_one_machine(
        latchkey, host_id, agent_id, cast(OuterHostInterface, machine)
    )
    return operator, str(agent_id)


def test_the_operations_a_doorway_names_are_read_from_its_status(tmp_path: Path) -> None:
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/status": DoorwayAnswer(
                status_code=200, body={"operations": ["snapshot", "credentials.add", 7]}
            )
        }
    )
    operator, agent_id = _operator_over_a_doorway(tmp_path, machine)

    assert operator.read_doorway_operations(agent_id) == frozenset({"snapshot", "credentials.add"})


def test_a_machine_that_runs_no_doorway_and_a_local_workspace_name_no_operation(tmp_path: Path) -> None:
    operator, agent_id = _operator_over_a_doorway(
        tmp_path / "remote", DoorwayMachine(answer_by_path={}, is_running_a_doorway=False)
    )
    local_operator, _machine, local_agent_id = _operator(tmp_path / "local", is_machine_of_its_own=False)

    assert operator.read_doorway_operations(agent_id) == frozenset()
    assert local_operator.read_doorway_operations(local_agent_id) == frozenset()


def test_a_doorway_whose_status_is_not_one_names_no_operation(tmp_path: Path) -> None:
    operator, agent_id = _operator_over_a_doorway(
        tmp_path, DoorwayMachine(answer_by_path={"doorway/v1/status": DoorwayAnswer(status_code=500, body={})})
    )

    assert operator.read_doorway_operations(agent_id) == frozenset()


def test_a_request_to_a_doorway_is_sent_to_the_workspaces_machine_and_a_local_workspace_has_none(
    tmp_path: Path,
) -> None:
    machine = DoorwayMachine(
        answer_by_path={"doorway/v1/catalog": DoorwayAnswer(status_code=200, body={"version": "v", "services": []})}
    )
    operator, agent_id = _operator_over_a_doorway(tmp_path / "remote", machine)
    local_operator, _machine, local_agent_id = _operator(tmp_path / "local", is_machine_of_its_own=False)
    catalog_request = DoorwayOwnerRequest(method="GET", path="doorway/v1/catalog")

    answer = operator.send_doorway_request(agent_id, catalog_request)

    assert (answer.status_code, json.loads(answer.body)) == (200, {"version": "v", "services": []})
    with pytest.raises(MachineOperationError):
        local_operator.send_doorway_request(local_agent_id, catalog_request)


def _host_of(operator: MachineOperator, agent_id: str) -> HostId:
    host_id = operator.access.machine_host_for(agent_id)
    assert host_id is not None
    return host_id


def test_a_workspaces_host_has_a_policy_of_this_computers_own_once_its_machine_keeps_one(tmp_path: Path) -> None:
    operator, agent_id = _operator_over_a_doorway(tmp_path / "remote", DoorwayMachine(answer_by_path={}))
    host_id = _host_of(operator, agent_id)
    data_dir = operator.access.latchkey.plugin_data_dir
    local_operator, _machine, local_agent_id = _operator(tmp_path / "local", is_machine_of_its_own=False)
    host_before_the_machine_was_read = operator.host_with_own_policy(agent_id)

    record_operations_named_by_machine(data_dir, host_id, frozenset({"snapshot", "policy.grant"}))
    host_while_the_machine_takes_whole_policies = operator.host_with_own_policy(agent_id)
    record_operations_named_by_machine(data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY)

    assert host_before_the_machine_was_read is None
    assert host_while_the_machine_takes_whole_policies is None
    assert operator.host_with_own_policy(agent_id) == host_id
    assert local_operator.host_with_own_policy(local_agent_id) is None


def test_a_machine_this_build_leaves_alone_gives_this_computer_no_policy_of_its_own(tmp_path: Path) -> None:
    operator, agent_id = _operator_over_a_doorway(tmp_path, DoorwayMachine(answer_by_path={}))
    host_id = _host_of(operator, agent_id)
    data_dir = operator.access.latchkey.plugin_data_dir
    record_operations_named_by_machine(data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY)
    record_machine_as_newer(data_dir, host_id)

    assert operator.host_with_own_policy(agent_id) is None


def test_taking_over_reads_the_machines_old_grants_once_and_keeps_this_computers(tmp_path: Path) -> None:
    device_id = device_id_for_test("stand-in-desktop")
    shared_here = f"minds-file-server-read-{device_id}:/home/me/notes"
    shared_elsewhere = "minds-file-server-read-device-elsewhere:/home/them/notes"
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(
                status_code=200,
                body={
                    "catalog_version": "v",
                    "grants_before_split": {
                        "rules": [{SCOPE_LATCHKEY_SELF: [shared_here, shared_elsewhere, "minds-accounts-read"]}],
                        "schemas": {
                            shared_here: {"type": "object"},
                            shared_elsewhere: {"type": "object"},
                            "minds-accounts-read": {"type": "object"},
                        },
                    },
                },
            )
        }
    )
    operator, agent_id = _operator_over_a_doorway(tmp_path, machine)
    host_id = _host_of(operator, agent_id)
    data_dir = operator.access.latchkey.plugin_data_dir
    record_operations_named_by_machine(data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY)

    operator.take_over_own_policy(agent_id)
    operator.take_over_own_policy(agent_id)

    policy = load_permissions(permissions_path_for_host(data_dir, host_id))
    own_permissions = [name for rule in policy.rules for name in rule.get(SCOPE_LATCHKEY_SELF, [])]
    assert own_permissions[-2:] == [shared_here, "minds-accounts-read"]
    assert shared_elsewhere not in policy.schemas
    assert has_taken_over_computer_policy(data_dir, host_id)
    assert [(request.method, request.path) for request in machine.received] == [("GET", "doorway/v1/snapshot")]


def test_taking_over_from_a_machine_whose_snapshot_cannot_be_read_fails_and_is_tried_again(tmp_path: Path) -> None:
    machine = DoorwayMachine(
        answer_by_path={"doorway/v1/snapshot": DoorwayAnswer(status_code=503, body={"code": "STORE_UNAVAILABLE"})}
    )
    operator, agent_id = _operator_over_a_doorway(tmp_path, machine)
    host_id = _host_of(operator, agent_id)
    data_dir = operator.access.latchkey.plugin_data_dir
    record_operations_named_by_machine(data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY)

    with pytest.raises(MachineOperationError, match="HTTP 503"):
        operator.take_over_own_policy(agent_id)
    machine.answer_by_path["doorway/v1/snapshot"] = DoorwayAnswer(status_code=200, body={"grants_before_split": None})
    operator.take_over_own_policy(agent_id)

    assert has_taken_over_computer_policy(data_dir, host_id)


def test_taking_over_refuses_grants_it_cannot_read_and_leaves_the_file_alone(tmp_path: Path) -> None:
    machine = DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": {"rules": "all"}})
        }
    )
    operator, agent_id = _operator_over_a_doorway(tmp_path, machine)
    host_id = _host_of(operator, agent_id)
    data_dir = operator.access.latchkey.plugin_data_dir
    record_operations_named_by_machine(data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY)

    with pytest.raises(MachineOperationError, match="does not read"):
        operator.take_over_own_policy(agent_id)

    assert not has_taken_over_computer_policy(data_dir, host_id)
    assert not permissions_path_for_host(data_dir, host_id).exists()


def test_nothing_is_taken_over_for_a_machine_that_takes_whole_policies(tmp_path: Path) -> None:
    machine = DoorwayMachine(answer_by_path={})
    operator, agent_id = _operator_over_a_doorway(tmp_path, machine)
    host_id = _host_of(operator, agent_id)

    operator.take_over_own_policy(agent_id)

    assert machine.received == []
    assert not has_taken_over_computer_policy(operator.access.latchkey.plugin_data_dir, host_id)


_WEB_ACCESS_PATH = "doorway/v1/machine/web-access"
_OPERATIONS_WITH_WEB_ACCESS = frozenset({"status", "machine.web-access"})
# How long a telling waits to see that another of the same doorway does not start while it is under way.
_SECOND_TELLING_WAIT_SECONDS = 0.2


def _answer_naming(answer_key: JsonValue) -> DoorwayAnswer:
    """A doorway's answer to a telling of web access whose signed listener names ``answer_key`` as its answer key."""
    return DoorwayAnswer(
        status_code=200,
        body={"signed_listener": {"state": "OPEN", "reason": None, "host_id": "host-x", "answer_key": answer_key}},
    )


_SIGNED_LISTENER_ANSWER = _answer_naming("ssh-ed25519 AAAA")


def _operator_over_a_doorway_naming_web_access(
    tmp_path: Path, machine: DoorwayMachine
) -> tuple[MachineOperator, str, HostId]:
    """An operator over ``machine``, its workspace and that workspace's host, which was read to name the operation."""
    operator, agent_id = _operator_over_a_doorway(tmp_path, machine)
    host_id = _host_of(operator, agent_id)
    record_operations_named_by_machine(operator.access.latchkey.plugin_data_dir, host_id, _OPERATIONS_WITH_WEB_ACCESS)
    return operator, agent_id, host_id


@pytest.mark.parametrize("is_open", [True, False])
def test_web_access_is_told_to_a_machine_whose_doorway_names_the_operation(tmp_path: Path, is_open: bool) -> None:
    machine = DoorwayMachine(answer_by_path={_WEB_ACCESS_PATH: _SIGNED_LISTENER_ANSWER})
    operator, agent_id, host_id = _operator_over_a_doorway_naming_web_access(tmp_path, machine)

    outcome = operator.set_web_access(agent_id, is_open)

    assert outcome is WebAccessOutcome.APPLIED
    (request,) = machine.received
    assert (request.method, request.path) == ("POST", _WEB_ACCESS_PATH)
    assert request.body == {"is_open": is_open, "host_id": str(host_id)}


@pytest.mark.parametrize(
    ("is_open", "state", "is_warned"),
    [(True, "NOT_SERVING", True), (True, "OPEN", False), (False, "CLOSED", False)],
)
def test_a_machine_whose_listener_is_not_serving_after_an_open_is_warned_of(
    tmp_path: Path, is_open: bool, state: str, is_warned: bool
) -> None:
    """The machine keeps the open and goes on trying, so the call succeeds, and the log is what says why the web reaches nothing."""
    reason = "ANSWER_KEY_UNREADABLE" if state == "NOT_SERVING" else None
    answer = DoorwayAnswer(
        status_code=200,
        body={"signed_listener": {"state": state, "reason": reason, "host_id": "host-x", "answer_key": None}},
    )
    operator, agent_id, _host_id = _operator_over_a_doorway_naming_web_access(
        tmp_path, DoorwayMachine(answer_by_path={_WEB_ACCESS_PATH: answer})
    )

    with capture_loguru(level="WARNING") as log_output:
        outcome = operator.set_web_access(agent_id, is_open)

    assert outcome is WebAccessOutcome.APPLIED
    warning = f"The machine of workspace {agent_id} took its web access, and its signed listener is not serving"
    assert (f"{warning}: ANSWER_KEY_UNREADABLE" in log_output.getvalue()) is is_warned


@pytest.mark.parametrize("named_operations", [None, frozenset(), frozenset({"status", "policy.route"})])
def test_a_machine_that_was_not_read_to_name_the_operation_is_told_nothing(
    tmp_path: Path, named_operations: frozenset[str] | None
) -> None:
    """Never read, running no doorway, or running one from before the operation: none costs a remote command."""
    machine = DoorwayMachine(answer_by_path={_WEB_ACCESS_PATH: _SIGNED_LISTENER_ANSWER})
    operator, agent_id = _operator_over_a_doorway(tmp_path, machine)
    if named_operations is not None:
        record_operations_named_by_machine(
            operator.access.latchkey.plugin_data_dir, _host_of(operator, agent_id), named_operations
        )

    outcome = operator.set_web_access(agent_id, True)

    assert outcome is WebAccessOutcome.NOT_OFFERED
    assert machine.received == []


@pytest.mark.parametrize(
    "machine",
    [
        DoorwayMachine(answer_by_path={}),
        DoorwayMachine(answer_by_path={}, is_running_a_doorway=False),
    ],
    ids=["doorway-serves-nothing-at-the-path", "runs-no-doorway"],
)
def test_a_machine_that_stopped_serving_the_operation_since_it_named_it_is_not_a_failure(
    tmp_path: Path, machine: DoorwayMachine
) -> None:
    operator, agent_id, _host_id = _operator_over_a_doorway_naming_web_access(tmp_path, machine)

    assert operator.set_web_access(agent_id, True) is WebAccessOutcome.NOT_OFFERED


def _record_answer_keys_in(operator: MachineOperator, is_recorded: bool = True) -> list[tuple[str, str]]:
    """Have ``operator`` hand each key a machine's doorway reports to the list returned, as if to the records."""
    handed_on: list[tuple[str, str]] = []

    def record(agent_id: str, answer_key: str) -> bool:
        handed_on.append((agent_id, answer_key))
        return is_recorded

    operator.record_machine_answer_key = record
    return handed_on


def test_the_key_a_machines_doorway_reports_as_it_takes_an_open_is_handed_on_for_its_record(tmp_path: Path) -> None:
    answer_key = generate_test_ssh_public_key_line()
    machine = DoorwayMachine(answer_by_path={_WEB_ACCESS_PATH: _answer_naming(f"{answer_key} doorway@machine")})
    operator, agent_id, _host_id = _operator_over_a_doorway_naming_web_access(tmp_path, machine)
    handed_on = _record_answer_keys_in(operator)

    operator.set_web_access(agent_id, True)
    handed_on_by_the_open = list(handed_on)
    operator.set_web_access(agent_id, False)
    machine.answer_by_path[_WEB_ACCESS_PATH] = DoorwayAnswer(status_code=500, body={"code": "INTERNAL"})
    with pytest.raises(MachineOperationError):
        operator.set_web_access(agent_id, True)

    # As a record names it: the key's type and its base64, without the comment.
    assert handed_on_by_the_open == [(agent_id, answer_key)]
    # A close's answer reports the key too, and nothing is kept from an earlier answer for an open that fails.
    assert handed_on == handed_on_by_the_open


@pytest.mark.parametrize(
    "answer",
    [
        _answer_naming(None),
        _answer_naming("ssh-ed25519 AAAA"),
        _answer_naming("ssh-ed25519 bm90IGFuIGVkMjU1MTkga2V5"),
        _answer_naming("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAAB"),
        _answer_naming(""),
        DoorwayAnswer(status_code=200, body={}),
    ],
    ids=["no-key", "not-base64-of-a-key", "base64-of-no-key", "another-key-type", "empty", "no-signed-listener"],
)
def test_an_answer_that_names_no_ed25519_key_hands_none_on(tmp_path: Path, answer: DoorwayAnswer) -> None:
    """The record is given only a key the web could check a signature against, so anything else counts as none."""
    machine = DoorwayMachine(answer_by_path={_WEB_ACCESS_PATH: answer})
    operator, agent_id, host_id = _operator_over_a_doorway_naming_web_access(tmp_path, machine)
    handed_on = _record_answer_keys_in(operator)

    outcome = operator.set_web_access(agent_id, True)

    assert outcome is WebAccessOutcome.APPLIED
    assert handed_on == []
    assert operator.is_web_access_asserted(host_id)


def test_a_machine_whose_reported_key_could_not_be_recorded_is_left_to_be_asserted_again(tmp_path: Path) -> None:
    """The next open then hears the key from the doorway again, so no key is ever written from memory."""
    first_key, second_key = generate_test_ssh_public_key_line(), generate_test_ssh_public_key_line()
    machine = DoorwayMachine(answer_by_path={_WEB_ACCESS_PATH: _answer_naming(first_key)})
    operator, agent_id, host_id = _operator_over_a_doorway_naming_web_access(tmp_path, machine)
    handed_on = _record_answer_keys_in(operator, is_recorded=False)

    outcome = operator.set_web_access(agent_id, True)
    is_asserted_while_the_key_is_not_recorded = operator.is_web_access_asserted(host_id)
    # The machine's doorway made another key before it is asked again.
    machine.answer_by_path[_WEB_ACCESS_PATH] = _answer_naming(second_key)
    handed_on_once_recorded = _record_answer_keys_in(operator, is_recorded=True)
    operator.set_web_access(agent_id, True)

    assert outcome is WebAccessOutcome.APPLIED
    assert not is_asserted_while_the_key_is_not_recorded
    assert handed_on == [(agent_id, first_key)]
    assert handed_on_once_recorded == [(agent_id, second_key)]
    assert operator.is_web_access_asserted(host_id)


def test_a_machine_that_refuses_to_change_its_web_access_fails_the_call(tmp_path: Path) -> None:
    machine = DoorwayMachine(
        answer_by_path={_WEB_ACCESS_PATH: DoorwayAnswer(status_code=500, body={"code": "INTERNAL"})}
    )
    operator, agent_id, _host_id = _operator_over_a_doorway_naming_web_access(tmp_path, machine)

    with pytest.raises(MachineOperationError, match="machine.web-access operation with status 500"):
        operator.set_web_access(agent_id, True)


def test_a_host_is_asserted_only_while_an_open_its_doorway_took_is_the_last_thing_it_was_told(tmp_path: Path) -> None:
    machine = DoorwayMachine(answer_by_path={_WEB_ACCESS_PATH: _SIGNED_LISTENER_ANSWER})
    operator, agent_id, host_id = _operator_over_a_doorway_naming_web_access(tmp_path, machine)
    data_dir = operator.access.latchkey.plugin_data_dir
    is_asserted_before_anything_was_told = operator.is_web_access_asserted(host_id)

    operator.set_web_access(agent_id, True)
    is_asserted_after_an_open = operator.is_web_access_asserted(host_id)
    operator.set_web_access(agent_id, False)
    is_asserted_after_a_close = operator.is_web_access_asserted(host_id)

    operator.set_web_access(agent_id, True)
    machine.answer_by_path[_WEB_ACCESS_PATH] = DoorwayAnswer(status_code=500, body={"code": "INTERNAL"})
    with pytest.raises(MachineOperationError):
        operator.set_web_access(agent_id, True)
    is_asserted_after_an_open_that_failed = operator.is_web_access_asserted(host_id)

    machine.answer_by_path[_WEB_ACCESS_PATH] = _SIGNED_LISTENER_ANSWER
    operator.set_web_access(agent_id, True)
    record_operations_named_by_machine(data_dir, host_id, frozenset({"status"}))
    outcome_once_the_machine_names_no_such_operation = operator.set_web_access(agent_id, True)

    assert not is_asserted_before_anything_was_told
    assert is_asserted_after_an_open
    assert not is_asserted_after_a_close
    assert not is_asserted_after_an_open_that_failed
    assert outcome_once_the_machine_names_no_such_operation is WebAccessOutcome.NOT_OFFERED
    assert not operator.is_web_access_asserted(host_id)


def test_the_tellings_of_one_doorway_go_one_at_a_time(tmp_path: Path) -> None:
    """So the last telling to be answered is the last the doorway took, which is what a host is asserted on."""
    machine = DoorwayMachine(answer_by_path={_WEB_ACCESS_PATH: _SIGNED_LISTENER_ANSWER})
    operator, agent_id, host_id = _operator_over_a_doorway_naming_web_access(tmp_path, machine)
    is_open_asked = threading.Event()
    is_open_asked_while_the_close_was_under_way: list[bool] = []

    with ConcurrencyGroup(name="web-access-at-once") as concurrency_group:

        def ask_for_an_open_during_the_close(request: ReceivedDoorwayRequest) -> None:
            if request.body == {"is_open": False, "host_id": str(host_id)}:
                # A sync pass on another thread asks for the open while the unpublish's close is unanswered.
                concurrency_group.start_new_thread(
                    target=operator.set_web_access, args=(agent_id, True), name="open-during-the-close"
                )
                is_open_asked_while_the_close_was_under_way.append(
                    is_open_asked.wait(timeout=_SECOND_TELLING_WAIT_SECONDS)
                )
            else:
                is_open_asked.set()

        machine.on_request = ask_for_an_open_during_the_close
        operator.set_web_access(agent_id, False)

    assert is_open_asked_while_the_close_was_under_way == [False]
    assert [request.body for request in machine.received] == [
        {"is_open": False, "host_id": str(host_id)},
        {"is_open": True, "host_id": str(host_id)},
    ]
    assert operator.is_web_access_asserted(host_id)


def _operator_on_this_computer(
    tmp_path: Path,
    provider_name: str | None,
    owner_socket_path: Path | None,
) -> tuple[MachineOperator, str, HostId, Path]:
    """An operator over one workspace with no machine of its own, its host, and where the host's own client key goes."""
    host_id, agent_id = HostId.generate(), AgentId()
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir(parents=True)
    latchkey = FakeAccountsLatchkey(latchkey_directory=latchkey_directory, latchkey_binary="/nonexistent")
    mngr_host_dir = tmp_path / "mngr"
    mngr_host_dir.mkdir()
    (mngr_host_dir / "config.toml").write_text('profile = "profile-7745"\n')
    profile_dir = mngr_host_dir / "profiles" / "profile-7745"
    # A provider with no key layout keeps no key for a host, so where one would go is docker's place.
    own_paths = host_access_paths(profile_dir, provider_name, host_id) if provider_name is not None else None
    paths = own_paths if own_paths is not None else host_access_paths(profile_dir, "docker", host_id)
    assert paths is not None
    operator = MachineOperator(
        access=MachineAccess(
            latchkey=latchkey,
            device_id=device_id_for_test("machine-operations"),
            concurrency_group=ConcurrencyGroup(name="machine-operations-test"),
            backend_resolver=FixedHostBackendResolver(
                url_by_agent_and_service={},
                fixed_host_id=host_id,
                known_agent_ids=(agent_id,),
                provider_name=provider_name,
            ),
        ),
        local_owner_socket_path=owner_socket_path,
        mngr_host_dir=mngr_host_dir,
    )
    return operator, str(agent_id), host_id, paths.per_host_dir / paths.agent_key_file_name


def _write_own_client_key(key_path: Path) -> str:
    """Give a host a client key of its own, and return the public half its owner signs with."""
    private_key_text = generate_test_ssh_private_key()
    key_path.parent.mkdir(parents=True)
    key_path.write_text(private_key_text)
    public_key_line = derive_openssh_public_key_line(private_key_text)
    assert public_key_line is not None
    return public_key_line


@pytest.mark.parametrize("provider_name", ["docker", "lima"])
def test_web_access_of_a_workspace_this_computer_hosts_is_opened_with_its_owners_key(
    tmp_path: Path, provider_name: str
) -> None:
    with running_local_doorway_stand_in(tmp_path / "doorway", ("machine.web-access",), {}) as doorway:
        operator, agent_id, host_id, key_path = _operator_on_this_computer(
            tmp_path, provider_name, doorway.owner_socket_path
        )
        owner_public_key = _write_own_client_key(key_path)

        outcome = operator.set_web_access(agent_id, True)

        assert outcome is WebAccessOutcome.APPLIED
        assert doorway.received_web_access == [
            ReceivedWebAccess(
                doorway_host=str(host_id), body={"is_open": True, "owner_public_keys": [owner_public_key]}
            )
        ]


def test_a_host_reached_with_its_providers_shared_key_gets_no_web_access_and_is_said_so_once(tmp_path: Path) -> None:
    with running_local_doorway_stand_in(tmp_path / "doorway", ("machine.web-access",), {}) as doorway:
        operator, agent_id, host_id, key_path = _operator_on_this_computer(tmp_path, "lima", doorway.owner_socket_path)
        shared_key_path = key_path.parent.parent.parent / key_path.name
        key_path.parent.mkdir(parents=True)
        shared_key_path.write_text(generate_test_ssh_private_key())
        key_path.symlink_to(shared_key_path)

        with capture_loguru(level="INFO") as log_output:
            outcomes = [operator.set_web_access(agent_id, True) for _ in range(3)]

        assert outcomes == [WebAccessOutcome.NO_OWNER_KEY] * 3
        assert doorway.received_web_access == []
        assert log_output.getvalue().count(f"its host {host_id} has no Ed25519 client key") == 1


@pytest.mark.parametrize("provider_name", ["docker", f"modal_{'6' * 32}"])
def test_web_access_of_a_workspace_with_no_machine_is_closed_with_no_key(tmp_path: Path, provider_name: str) -> None:
    """Closing needs no signer, so a host with no key of its own, or one this computer does not host, is closed like any other."""
    with running_local_doorway_stand_in(tmp_path / "doorway", ("machine.web-access",), {}) as doorway:
        operator, agent_id, host_id, _key_path = _operator_on_this_computer(
            tmp_path, provider_name, doorway.owner_socket_path
        )

        outcome = operator.set_web_access(agent_id, False)

        assert outcome is WebAccessOutcome.APPLIED
        assert doorway.received_web_access == [ReceivedWebAccess(doorway_host=str(host_id), body={"is_open": False})]


def test_a_workspace_with_no_machine_that_this_computer_does_not_host_is_never_opened(
    tmp_path: Path,
) -> None:
    """A Modal sandbox is reached from every computer of its account alike, so no computer's doorway serves it to the web."""
    with running_local_doorway_stand_in(tmp_path / "doorway", ("machine.web-access",), {}) as doorway:
        operator, agent_id, host_id, key_path = _operator_on_this_computer(
            tmp_path, f"modal_{'6' * 32}", doorway.owner_socket_path
        )
        _write_own_client_key(key_path)

        with capture_loguru(level="INFO") as log_output:
            outcomes = [operator.set_web_access(agent_id, True) for _ in range(3)]

        assert outcomes == [WebAccessOutcome.NOT_OFFERED] * 3
        assert doorway.received_web_access == []
        assert log_output.getvalue().count(f"its host {host_id} has no machine of its own and does not run on") == 1
        assert not operator.is_web_access_asserted(host_id)


@pytest.mark.parametrize(
    ("provider_name", "expected"),
    [("docker", True), ("lima", True), (f"modal_{'6' * 32}", False), (f"aws_{'8' * 32}", False), (None, False)],
)
def test_a_workspace_is_hosted_on_this_computer_when_its_provider_runs_its_hosts_here(
    tmp_path: Path, provider_name: str | None, expected: bool
) -> None:
    operator, agent_id, _host_id, _key_path = _operator_on_this_computer(tmp_path, provider_name, None)

    assert operator.is_hosted_on_this_computer(agent_id) is expected
    assert not operator.is_hosted_on_this_computer(str(AgentId()))
    assert not operator.is_hosted_on_this_computer("not-an-agent-id")


def test_a_computer_that_runs_no_doorway_has_none_to_tell_of_web_access(tmp_path: Path) -> None:
    operator, agent_id, _host_id, key_path = _operator_on_this_computer(tmp_path, "docker", None)
    _write_own_client_key(key_path)

    assert operator.set_web_access(agent_id, True) is WebAccessOutcome.NOT_OFFERED


@pytest.mark.parametrize("provider_name", [f"imbue_cloud_{'7' * 32}", f"aws_{'8' * 32}", "local", None])
def test_a_host_this_computers_doorway_does_not_serve_is_not_told_to_it(
    tmp_path: Path, provider_name: str | None
) -> None:
    """A host whose provider gives it a machine that no pass has set up yet, and one with no key layout at all."""
    with running_local_doorway_stand_in(tmp_path / "doorway", ("machine.web-access",), {}) as doorway:
        operator, agent_id, _host_id, _key_path = _operator_on_this_computer(
            tmp_path, provider_name, doorway.owner_socket_path
        )

        outcome = operator.set_web_access(agent_id, True)

        assert outcome is WebAccessOutcome.NOT_OFFERED
        assert doorway.received == []


def test_a_doorway_of_this_computer_from_before_the_operation_is_told_nothing_it_keeps(tmp_path: Path) -> None:
    with running_local_doorway_stand_in(tmp_path / "doorway", ("status",), {}) as doorway:
        operator, agent_id, _host_id, key_path = _operator_on_this_computer(
            tmp_path, "docker", doorway.owner_socket_path
        )
        _write_own_client_key(key_path)

        assert operator.set_web_access(agent_id, True) is WebAccessOutcome.NOT_OFFERED


def test_a_doorway_of_this_computer_that_cannot_be_told_fails_the_call(tmp_path: Path) -> None:
    operator, agent_id, _host_id, key_path = _operator_on_this_computer(tmp_path, "docker", tmp_path / "gone.sock")
    _write_own_client_key(key_path)

    with pytest.raises(MachineOperationError, match="could not be told of the web access"):
        operator.set_web_access(agent_id, True)


def test_web_access_cannot_be_told_for_a_workspace_on_no_known_host(tmp_path: Path) -> None:
    operator, _agent_id, _host_id, _key_path = _operator_on_this_computer(tmp_path, "docker", tmp_path / "gone.sock")

    with pytest.raises(MachineOperationError, match="is on no host this app knows yet"):
        operator.set_web_access(str(AgentId()), True)
