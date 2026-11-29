import json
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest
from pydantic import JsonValue
from pydantic import SecretStr

from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.agent_setup import register_agent_for_host
from imbue.mngr_latchkey.baseline_permissions import SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED
from imbue.mngr_latchkey.computer_policy import take_over_computer_policy
from imbue.mngr_latchkey.core import CONFIG_FILENAME
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import SERVICES_CATALOG_FILENAME
from imbue.mngr_latchkey.core import custom_service_registration_entries
from imbue.mngr_latchkey.core import write_custom_service_registration
from imbue.mngr_latchkey.custom_services import build_custom_service_registration
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.migrations.interface import PermissionsFormatNewerError
from imbue.mngr_latchkey.migrations.mock_permissions_migration_test import RuleAppendingMigration
from imbue.mngr_latchkey.migrations.runner import CURRENT_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.primitives import PermissionsFormatVersion
from imbue.mngr_latchkey.remote._machine import MACHINE_ENCRYPTION_KEY_FILENAME
from imbue.mngr_latchkey.remote._machine import OUTCOME_DONE_MARKER
from imbue.mngr_latchkey.remote._machine import RemoteStateRequest
from imbue.mngr_latchkey.remote._machine import read_remote_state
from imbue.mngr_latchkey.remote._machine_policy import project_policy_for_machine
from imbue.mngr_latchkey.remote._mirror import machine_credentials_path
from imbue.mngr_latchkey.remote._mirror import machine_store_dir
from imbue.mngr_latchkey.remote._mirror import materialize_machine_store
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import stored_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import write_machine_credentials
from imbue.mngr_latchkey.remote.credentials import MachineCredentials
from imbue.mngr_latchkey.remote.credentials import MachineCredentialsError
from imbue.mngr_latchkey.remote.credentials import _write_machine_policy_record
from imbue.mngr_latchkey.remote.credentials import can_edit_host_policy_without_reading
from imbue.mngr_latchkey.remote.credentials import host_policy_path_to_show
from imbue.mngr_latchkey.remote.credentials import is_host_policy_this_computers_own
from imbue.mngr_latchkey.remote.credentials import migrate_permissions_and_push
from imbue.mngr_latchkey.remote.credentials import operations_named_by_machine
from imbue.mngr_latchkey.remote.credentials import read_host_desktop_egress_rules
from imbue.mngr_latchkey.remote.credentials import read_host_permissions
from imbue.mngr_latchkey.remote.credentials import read_host_policy_format_version
from imbue.mngr_latchkey.remote.errors import MachineOperationOwnedError
from imbue.mngr_latchkey.remote.errors import MachinePolicyChangedError
from imbue.mngr_latchkey.remote.errors import RemoteGatewayError
from imbue.mngr_latchkey.remote.mock_outer_host_test import AnsweringVps
from imbue.mngr_latchkey.remote.mock_outer_host_test import MACHINE_KEY
from imbue.mngr_latchkey.remote.mock_outer_host_test import SLACK_GRANTED
from imbue.mngr_latchkey.remote.mock_outer_host_test import UnreachableVps
from imbue.mngr_latchkey.remote.mock_outer_host_test import as_vps
from imbue.mngr_latchkey.remote.mock_outer_host_test import desktop_latchkey
from imbue.mngr_latchkey.remote.mock_outer_host_test import documents_sent
from imbue.mngr_latchkey.remote.mock_outer_host_test import fake_latchkey_binary
from imbue.mngr_latchkey.remote.mock_outer_host_test import fake_vps
from imbue.mngr_latchkey.remote.mock_outer_host_test import grant_host_permissions
from imbue.mngr_latchkey.remote.mock_outer_host_test import store_accounts
from imbue.mngr_latchkey.remote.mock_outer_host_test import store_document
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import desktop_egress_rules_path_for_host
from imbue.mngr_latchkey.store import dump_permissions_text
from imbue.mngr_latchkey.store import machine_operations_record_path
from imbue.mngr_latchkey.store import newer_machine_permissions_path
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import plugin_data_dir
from imbue.mngr_latchkey.store import read_permissions_format_version
from imbue.mngr_latchkey.store import write_permissions_format_version
from imbue.mngr_latchkey.testing import MIGRATING_DEVICE_ID
from imbue.mngr_latchkey.testing import MIGRATION_CONTEXT
from imbue.mngr_latchkey.testing import rule_keys_of_permissions_json

_SLACK_ROUTED = '{\n  "slack": true\n}\n'
_EMPTY_POLICY = '{"rules": []}'
_SLACK_WRITE_GRANTED = dump_permissions_text(
    LatchkeyPermissionsConfig(rules=({"slack-api": ["slack-read-all", "slack-write"]},))
)


def _credentials_of(
    tmp_path: Path,
    host_id: HostId,
    outer: OuterHostInterface,
    machine_accounts: Mapping[str, Sequence[str]] | None = None,
) -> MachineCredentials:
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts=machine_accounts)
    return MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id)


def _having_read_the_machine(credentials: MachineCredentials) -> MachineCredentials:
    """``credentials`` with what its machine holds on record here, as a read leaves it, and nothing adopted.

    A push is made on that record, so a test of a push alone starts from here.
    The command that read the machine is taken off the recording, which is
    then of the push.
    """
    fingerprint = read_remote_state(credentials.host, RemoteStateRequest(), credentials.host_id).policy_fingerprint
    _write_machine_policy_record(
        plugin_data_dir(credentials.latchkey.latchkey_directory), credentials.host_id, fingerprint
    )
    as_vps(credentials.host).recorded.clear()
    return credentials


def _merge_call(outer: OuterHostInterface) -> str:
    """What the machine's CLI was told to take out of the bundle the last push carried."""
    merges = [call for call in as_vps(outer).latchkey_calls() if call.startswith("auth re-encrypt")]
    assert len(merges) == 1, merges
    return merges[0]


def test_connecting_a_service_carries_it_to_the_machine(tmp_path: Path) -> None:
    """A sign-in that happened here is not a connection until the machine has it."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"slack": ["a@example.com"]})

    credentials.connect_service("slack", "a@example.com")

    assert as_vps(outer).machine_accounts() == {"slack": ["a@example.com"]}


def test_connecting_a_service_keeps_what_the_machine_already_had(tmp_path: Path) -> None:
    """The machine's other accounts -- and whatever it refreshed -- survive the handover.

    The handover is scoped to the one account that was connected: the merge on
    the machine overwrites only that account, so a sibling account the machine
    holds (and may have refreshed since this computer last read it) is never
    written over with this computer's copy of it.
    """
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["already@example.com"]})
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"slack": ["new@example.com"]})

    credentials.connect_service("slack", "new@example.com")

    assert as_vps(outer).machine_accounts() == {"slack": ["already@example.com", "new@example.com"]}


def test_connecting_a_second_account_leaves_the_machines_first_alone(tmp_path: Path) -> None:
    """Signing in to a second account must not write over the machine's copy of the first.

    The machine store here holds a *stale* copy of the first account beside the
    fresh second one; an unscoped handover would ship both and replace the
    machine's own (fresher) first account with the stale copy.
    """
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["first@example.com"]})
    credentials = _credentials_of(
        tmp_path, host_id, outer, machine_accounts={"slack": ["first@example.com", "second@example.com"]}
    )

    credentials.connect_service("slack", "second@example.com")

    assert _merge_call(outer).endswith("--services slack --account second@example.com")
    assert as_vps(outer).machine_accounts() == {"slack": ["first@example.com", "second@example.com"]}


def test_connecting_without_an_account_hands_over_every_stored_account(tmp_path: Path) -> None:
    """The empty account means "the whole service": what pre-account-scoping requests ask for."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["old@example.com"]})
    credentials = _credentials_of(
        tmp_path, host_id, outer, machine_accounts={"slack": ["a@example.com", "b@example.com"]}
    )

    credentials.connect_service("slack", "")

    assert "--account" not in _merge_call(outer)
    assert as_vps(outer).machine_accounts() == {"slack": ["a@example.com", "b@example.com"]}


def test_connecting_a_service_costs_one_round_trip_and_no_read_back(tmp_path: Path) -> None:
    """A push pushes only; the read-back belongs to the read that comes next.

    A read-back per push would re-run the machine-side re-encrypt (a Node
    startup) once more for every change made.
    """
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["already@example.com"]})
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"slack": ["new@example.com"]})
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)

    credentials.connect_service("slack", "new@example.com")

    # The push itself did not read the machine back...
    assert len(as_vps(outer).recorded) == 1
    assert store_accounts(machine_credentials_path(data_dir, host_id).read_bytes()) == {"slack": ["new@example.com"]}

    # ... the next read is what makes this computer's copy current.
    credentials.refresh(MIGRATION_CONTEXT)
    assert store_accounts(machine_credentials_path(data_dir, host_id).read_bytes()) == {
        "slack": ["already@example.com", "new@example.com"]
    }


def test_disconnecting_an_account_clears_it_on_the_machine(tmp_path: Path) -> None:
    """Clearing the cache instead would leave the machine's agents still able to use it."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["gone@example.com", "kept@example.com"]})
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})

    credentials.disconnect_account("slack", "gone@example.com", is_service_deregistered=False)

    assert as_vps(outer).machine_accounts() == {"slack": ["kept@example.com"]}


def test_disconnecting_an_account_is_visible_on_the_next_read(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["gone@example.com", "kept@example.com"]})
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})

    credentials.disconnect_account("slack", "gone@example.com", is_service_deregistered=False)
    credentials.refresh(MIGRATION_CONTEXT)

    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    assert store_accounts(machine_credentials_path(data_dir, host_id).read_bytes()) == {"slack": ["kept@example.com"]}


def test_disconnecting_the_last_account_leaves_a_machine_holding_nothing(tmp_path: Path) -> None:
    """A machine emptied of its last account reads as one holding nothing, not as one that cannot be read."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["gone@example.com"]})
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"slack": ["gone@example.com"]})

    credentials.disconnect_account("slack", "gone@example.com", is_service_deregistered=False)
    fetched = credentials.refresh(MIGRATION_CONTEXT)

    assert fetched.credentials is None
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    assert not machine_credentials_path(data_dir, host_id).exists()


def test_a_sign_out_needs_no_key_recorded_here(tmp_path: Path) -> None:
    """The clear runs under the machine's own key, so a computer that never provisioned the machine can still sign out."""
    latchkey = desktop_latchkey(tmp_path, host_id=HostId.generate(), machine_accounts={})
    outer = fake_vps(tmp_path, {"slack": ["gone@example.com", "kept@example.com"]})
    credentials = MachineCredentials(host=outer, latchkey=latchkey, host_id=HostId.generate())

    credentials.disconnect_account("slack", "gone@example.com", is_service_deregistered=False)

    assert as_vps(outer).machine_accounts() == {"slack": ["kept@example.com"]}


def test_a_read_adopts_what_a_machine_from_an_earlier_build_holds(tmp_path: Path) -> None:
    """No migration: such a machine is already holding what was synced to it."""
    host_id = HostId.generate()
    latchkey = desktop_latchkey(
        tmp_path, host_id=host_id, desktop_accounts={"slack": ["a@example.com"]}, machine_accounts=None
    )
    grant_host_permissions(latchkey, host_id, SLACK_GRANTED)
    outer = fake_vps(tmp_path, {"slack": ["synced-before@example.com"]})

    MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    assert store_accounts(machine_credentials_path(data_dir, host_id).read_bytes()) == {
        "slack": ["synced-before@example.com"]
    }


def test_a_machine_store_written_here_is_not_lost_by_a_later_operation(tmp_path: Path) -> None:
    """The cache is replaced by what the machine holds, so an operation must land first."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    materialize_machine_store(credentials.latchkey.latchkey_directory, data_dir, host_id)
    store_machine_encryption_key(data_dir, host_id, SecretStr(MACHINE_KEY))
    write_machine_credentials(
        machine_credentials_path(data_dir, host_id).parent, store_document({"slack": ["fresh@example.com"]}), "2"
    )

    credentials.connect_service("slack", "fresh@example.com")

    assert as_vps(outer).machine_accounts() == {"slack": ["fresh@example.com"]}


def test_a_push_refuses_a_machine_rekeyed_out_from_under_this_computer(tmp_path: Path) -> None:
    """A different key on the machine means another install re-keyed it; ours must not clobber it.

    A bundle is encrypted with the key this computer recorded, so merging it
    into such a machine would leave its gateway a store it cannot read. The
    push fails (and keeps failing) until the next provisioning pass adopts the
    machine's key into this computer's record. Reading is unaffected: the
    machine re-encrypts with whatever key it is actually running under.
    """
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    as_vps(outer).hold({"slack": ["a@example.com"]}, key="another-installs-key")
    as_vps(outer).run_under_key("another-installs-key")
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"slack": ["a@example.com"]})

    with pytest.raises(RemoteGatewayError, match="different key"):
        credentials.connect_service("slack", "a@example.com")

    fetched = credentials.refresh(MIGRATION_CONTEXT)
    assert fetched.credentials is not None


def test_a_read_never_gives_a_machine_that_lost_its_key_the_one_recorded_here(tmp_path: Path) -> None:
    """A read carries no key, so it has none to hand a machine that lost its own; it just fails."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["a@example.com"]})
    as_vps(outer).lose_key()
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})

    with pytest.raises(RemoteGatewayError, match="not with the key it is written under"):
        credentials.refresh(MIGRATION_CONTEXT)

    assert as_vps(outer).secret(MACHINE_ENCRYPTION_KEY_FILENAME) is None
    assert not as_vps(outer).has_received(MACHINE_KEY)


def test_refreshing_adopts_what_the_machine_holds(tmp_path: Path) -> None:
    """Including an account connected from another of the user's computers."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["elsewhere@example.com"]})
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})

    credentials.refresh(MIGRATION_CONTEXT)

    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    assert store_accounts(machine_credentials_path(data_dir, host_id).read_bytes()) == {
        "slack": ["elsewhere@example.com"]
    }


def test_refreshing_pushes_nothing_of_its_own(tmp_path: Path) -> None:
    """A change made here reaches the machine when it is made, not when a pass notices it."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"slack": ["a@example.com"]})

    credentials.refresh(MIGRATION_CONTEXT)

    assert as_vps(outer).machine_accounts() == {}


def test_refreshing_keeps_a_credential_no_permission_stands_behind(tmp_path: Path) -> None:
    """Dropping a machine's grants and signing an account out of it are separate asks.

    An account with no grants is one the user connected and has not signed out
    of; taking the credential away would make re-granting it a fresh sign-in,
    and nothing arrives on a machine that was not connected for it, so there is
    no leak to clean up either.
    """
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["a@example.com"]}, machine_permissions='{"rules": []}')
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})

    credentials.refresh(MIGRATION_CONTEXT)

    assert as_vps(outer).machine_accounts() == {"slack": ["a@example.com"]}


def test_connecting_a_service_leaves_the_machines_other_services_alone(tmp_path: Path) -> None:
    """The merge takes what it was told to take, not everything this computer happens to hold.

    This computer's copy is only as fresh as the last time it read the machine,
    and the machine has been refreshing its own tokens since. Handing back a
    stale copy of a service nobody touched would give the machine a refresh
    token it had already rotated away.
    """
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"github": ["kept@example.com"]})
    credentials = _credentials_of(
        tmp_path,
        host_id,
        outer,
        machine_accounts={"slack": ["new@example.com"], "github": ["stale@example.com"]},
    )

    credentials.connect_service("slack", "new@example.com")

    assert as_vps(outer).machine_accounts() == {
        "github": ["kept@example.com"],
        "slack": ["new@example.com"],
    }


def test_connecting_a_service_tells_the_machine_exactly_what_to_take(tmp_path: Path) -> None:
    """Scoped where the write happens, so a wider bundle could not widen the write."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"slack": ["a@example.com"]})

    credentials.connect_service("slack", "a@example.com")

    assert _merge_call(outer).endswith("--services slack --account a@example.com")


def test_a_read_adopts_an_account_this_computer_has_never_seen(tmp_path: Path) -> None:
    """The machine owns its credentials: an account connected on the user's other computer, or on the machine itself, is not ours to delete."""
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    grant_host_permissions(latchkey, host_id, SLACK_GRANTED)
    outer = fake_vps(tmp_path, {"slack": ["elsewhere@example.com"]}, machine_permissions=SLACK_GRANTED)

    MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert as_vps(outer).machine_accounts() == {"slack": ["elsewhere@example.com"]}
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    assert store_accounts(machine_credentials_path(data_dir, host_id).read_bytes()) == {
        "slack": ["elsewhere@example.com"]
    }


def test_a_read_needs_no_key_recorded_here(tmp_path: Path) -> None:
    """The machine answers with the key its store is under, so a computer that never provisioned it can still read it.

    Reading does not record that key: the record stays what says a
    provisioning pass from this computer has reached the machine.
    """
    host_id = HostId.generate()
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    latchkey = Latchkey(latchkey_directory=latchkey_directory, latchkey_binary=str(fake_latchkey_binary(tmp_path)))
    outer = fake_vps(tmp_path, {"slack": ["a@example.com"]})

    fetched = MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert fetched.credentials is not None
    data_dir = plugin_data_dir(latchkey_directory)
    assert store_accounts(machine_credentials_path(data_dir, host_id).read_bytes()) == {"slack": ["a@example.com"]}
    assert stored_machine_encryption_key(data_dir, host_id) is None


def test_a_read_adopts_a_policy_this_computer_disagrees_with(tmp_path: Path) -> None:
    """The machine owns the policy, because the user's other computer can push one too.

    A desktop that kept its own copy would revert what the other one granted,
    every time the Permissions tab was opened.
    """
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    grant_host_permissions(latchkey, host_id, '{"rules": []}')
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)

    MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert permissions_path_for_host(plugin_data_dir(latchkey.latchkey_directory), host_id).read_text() == (
        SLACK_GRANTED
    )
    assert as_vps(outer).machine_permissions() == SLACK_GRANTED


def test_a_read_keeps_the_gate_this_computer_runs_while_the_machine_holds_none(tmp_path: Path) -> None:
    """Adopting the machine's copy must not strip the per-agent gate here: the machine's copy is a projection."""
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    register_agent_for_host(data_dir, host_id, AgentId.generate())
    write_permissions_format_version(data_dir, host_id, CURRENT_PERMISSIONS_FORMAT_VERSION)
    policy = permissions_path_for_host(data_dir, host_id).read_text()
    outer = fake_vps(tmp_path, machine_permissions=project_policy_for_machine(policy))
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)

    fetched = MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert fetched.permissions_json == policy
    assert permissions_path_for_host(data_dir, host_id).read_text() == policy
    assert SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED not in rule_keys_of_permissions_json(
        as_vps(outer).machine_permissions()
    )


def test_a_read_adopts_the_policy_of_a_host_this_computer_has_none_for(tmp_path: Path) -> None:
    """How a second computer picks up what the first one granted."""
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)

    MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert permissions_path_for_host(plugin_data_dir(latchkey.latchkey_directory), host_id).read_text() == (
        SLACK_GRANTED
    )


def test_a_read_seeds_a_machine_that_has_no_policy_of_its_own(tmp_path: Path) -> None:
    """A gateway with no permissions file permits everything, so it is not left with none."""
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    grant_host_permissions(latchkey, host_id, SLACK_GRANTED)
    write_permissions_format_version(
        plugin_data_dir(latchkey.latchkey_directory), host_id, CURRENT_PERMISSIONS_FORMAT_VERSION
    )
    outer = fake_vps(tmp_path, machine_permissions=None)

    MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(SLACK_GRANTED)


def test_a_read_seeds_a_machine_holding_only_the_rule_less_default_from_this_computers_copy(tmp_path: Path) -> None:
    """A policy with no rules is what provisioning hands a machine before this computer has one for it.

    It denies everything, the workspace's own agent included, so it is no more
    the machine's policy than no file is: the copy here goes over it, and is
    not erased by it the way the one grant handler read of the Permissions tab
    used to.
    """
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    register_agent_for_host(data_dir, host_id, AgentId.generate())
    policy = permissions_path_for_host(data_dir, host_id).read_text()
    outer = fake_vps(tmp_path, machine_permissions=_EMPTY_POLICY)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)

    fetched = MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(policy)
    assert permissions_path_for_host(data_dir, host_id).read_text() == policy
    assert fetched.permissions_json == policy
    assert len(as_vps(outer).recorded) == 2


def test_a_seed_carries_this_computers_desktop_egress_rules_when_it_has_them(tmp_path: Path) -> None:
    """A policy that allows forwarding must land with the rules that route to it, so both go in one push."""
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    grant_host_permissions(latchkey, host_id, SLACK_GRANTED)
    write_permissions_format_version(data_dir, host_id, CURRENT_PERMISSIONS_FORMAT_VERSION)
    desktop_egress_rules_path_for_host(data_dir, host_id).write_text(_SLACK_ROUTED)
    outer = fake_vps(tmp_path, machine_permissions=_EMPTY_POLICY)
    as_vps(outer).hold_desktop_egress_rules("{}")

    fetched = MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(SLACK_GRANTED)
    assert as_vps(outer).machine_desktop_egress_rules() == _SLACK_ROUTED
    assert read_host_desktop_egress_rules(data_dir, host_id) == _SLACK_ROUTED
    assert fetched.desktop_egress_rules_json == _SLACK_ROUTED
    assert len(as_vps(outer).recorded) == 2


def test_a_read_leaves_a_rule_less_machine_alone_when_this_computer_has_nothing_to_seed_it_with(
    tmp_path: Path,
) -> None:
    """Neither side has a policy: nothing is pushed, and the rule-less default is not taken as a copy here either."""
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    outer = fake_vps(tmp_path, machine_permissions=_EMPTY_POLICY)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)

    MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert as_vps(outer).machine_permissions() == _EMPTY_POLICY
    assert not permissions_path_for_host(data_dir, host_id).exists()
    assert len(as_vps(outer).recorded) == 1


def test_a_read_of_a_machine_at_this_builds_format_pushes_nothing_back(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})

    fetched = credentials.refresh(MIGRATION_CONTEXT)

    assert fetched.permissions_format_version == CURRENT_PERMISSIONS_FORMAT_VERSION
    assert len(as_vps(outer).recorded) == 1


def _a_copy_here_of_a_machine_whose_policy_a_newer_build_wrote(tmp_path: Path) -> MachineCredentials:
    """A machine holding a policy stamped newer than this build reads, and a copy here from before it was."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION + 1)
    as_vps(outer).hold_desktop_egress_rules(_SLACK_ROUTED)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    grant_host_permissions(credentials.latchkey, host_id, _SLACK_WRITE_GRANTED)
    write_permissions_format_version(
        plugin_data_dir(credentials.latchkey.latchkey_directory), host_id, CURRENT_PERMISSIONS_FORMAT_VERSION
    )
    return credentials


def test_a_read_refuses_a_policy_a_newer_build_wrote_and_leaves_the_copy_here_as_it_was(tmp_path: Path) -> None:
    """A build that does not know the format stops before the policy becomes what its own gateway enforces."""
    credentials = _a_copy_here_of_a_machine_whose_policy_a_newer_build_wrote(tmp_path)
    host_id, outer = credentials.host_id, credentials.host
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)

    with pytest.raises(PermissionsFormatNewerError, match=f"format version {CURRENT_PERMISSIONS_FORMAT_VERSION + 1}"):
        credentials.refresh(MIGRATION_CONTEXT)

    assert permissions_path_for_host(data_dir, host_id).read_text() == _SLACK_WRITE_GRANTED
    assert read_permissions_format_version(data_dir, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION
    assert read_host_policy_format_version(data_dir, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION + 1
    assert as_vps(outer).machine_permissions() == SLACK_GRANTED
    assert len(as_vps(outer).recorded) == 1


def _migration_to_version_one() -> RuleAppendingMigration:
    return RuleAppendingMigration(version=PermissionsFormatVersion(1), rule_key="migrated-6231")


def test_migrating_a_machines_older_policy_hands_it_back_with_its_stamp(tmp_path: Path) -> None:
    """What a read adopted is brought up to date here, and the machine is left holding what this build reads."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    grant_host_permissions(latchkey, host_id, SLACK_GRANTED)
    migration = _migration_to_version_one()

    migrated = migrate_permissions_and_push(outer, latchkey, host_id, MIGRATION_CONTEXT, None, (migration,))

    assert migrated is not None
    assert rule_keys_of_permissions_json(migrated.permissions_json) == ["slack-api", "migrated-6231"]
    assert migrated.permissions_format_version == 1
    assert as_vps(outer).machine_permissions() == project_policy_for_machine(migrated.permissions_json)
    assert as_vps(outer).machine_permissions_format_version() == 1
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    assert permissions_path_for_host(data_dir, host_id).read_text() == migrated.permissions_json
    assert read_permissions_format_version(data_dir, host_id) == 1
    assert len(as_vps(outer).recorded) == 1


def test_migrating_a_policy_already_in_this_builds_format_pushes_nothing(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    grant_host_permissions(latchkey, host_id, SLACK_GRANTED)
    write_permissions_format_version(
        plugin_data_dir(latchkey.latchkey_directory), host_id, PermissionsFormatVersion(1)
    )
    migration = _migration_to_version_one()

    assert migrate_permissions_and_push(outer, latchkey, host_id, MIGRATION_CONTEXT, None, (migration,)) is None

    assert migration.applied_to == []
    assert as_vps(outer).recorded == []


def test_migrating_a_policy_leaves_the_machines_rules_alone(tmp_path: Path) -> None:
    """Only the policy has a format to migrate, so only the policy and its stamp travel back."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_desktop_egress_rules(_SLACK_ROUTED)
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    grant_host_permissions(latchkey, host_id, SLACK_GRANTED)

    migrate_permissions_and_push(outer, latchkey, host_id, MIGRATION_CONTEXT, None, (_migration_to_version_one(),))

    assert as_vps(outer).machine_desktop_egress_rules() == _SLACK_ROUTED
    assert as_vps(outer).machine_permissions_format_version() == 1
    assert as_vps(outer).written == []


def test_a_push_carries_the_format_stamp_of_this_computers_copy(tmp_path: Path) -> None:
    """What travels is a snapshot of the copy here, so the machine is stamped as that copy is."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _having_read_the_machine(_credentials_of(tmp_path, host_id, outer, machine_accounts={}))
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)

    credentials.set_permissions(SLACK_GRANTED)
    assert as_vps(outer).machine_permissions_format_version() == 0

    write_permissions_format_version(data_dir, host_id, PermissionsFormatVersion(1))
    credentials.set_permissions(SLACK_GRANTED)
    assert as_vps(outer).machine_permissions_format_version() == 1


def _edit_the_copy_here(credentials: MachineCredentials, permissions_json: str) -> None:
    grant_host_permissions(credentials.latchkey, credentials.host_id, permissions_json)


def test_a_read_leaves_the_policy_editable_without_another_and_each_push_keeps_it_so(tmp_path: Path) -> None:
    """A read and every push are answered with the machine's fingerprint, so a run of edits costs one command each."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    is_editable_before_the_read = can_edit_host_policy_without_reading(data_dir, host_id)
    credentials.refresh(MIGRATION_CONTEXT)
    command_count_after_the_read = len(as_vps(outer).recorded)

    for edited in (_SLACK_WRITE_GRANTED, _EMPTY_POLICY):
        assert can_edit_host_policy_without_reading(data_dir, host_id)
        _edit_the_copy_here(credentials, edited)
        assert not can_edit_host_policy_without_reading(data_dir, host_id)
        credentials.set_permissions(edited)

    assert not is_editable_before_the_read
    assert can_edit_host_policy_without_reading(data_dir, host_id)
    assert as_vps(outer).machine_permissions() == project_policy_for_machine(_EMPTY_POLICY)
    assert len(as_vps(outer).recorded) == command_count_after_the_read + 2


def test_a_push_this_computer_has_no_record_to_make_on_never_reaches_the_machine(tmp_path: Path) -> None:
    """Nothing says which policy the copy here was edited from, so it is not sent to replace the machine's."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})

    with pytest.raises(MachinePolicyChangedError, match="has not read the machine"):
        credentials.set_permissions(_EMPTY_POLICY)

    assert as_vps(outer).recorded == []
    assert as_vps(outer).machine_permissions() == SLACK_GRANTED


def test_a_push_the_machine_has_moved_on_from_changes_nothing_there_and_waits_for_a_read(tmp_path: Path) -> None:
    """A grant another of the user's computers made since the read is not erased by a push that never saw it."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    credentials.refresh(MIGRATION_CONTEXT)
    granted_elsewhere = project_policy_for_machine(_SLACK_WRITE_GRANTED)
    as_vps(outer).hold_permissions(granted_elsewhere)

    with pytest.raises(MachinePolicyChangedError, match="holds another policy"):
        credentials.set_permissions(_EMPTY_POLICY)
    command_count_after_the_refusal = len(as_vps(outer).recorded)
    with pytest.raises(MachinePolicyChangedError, match="has not read the machine"):
        credentials.set_permissions(_EMPTY_POLICY)

    assert as_vps(outer).machine_permissions() == granted_elsewhere
    assert len(as_vps(outer).recorded) == command_count_after_the_refusal
    assert not can_edit_host_policy_without_reading(data_dir, host_id)


def test_a_grant_the_machine_has_moved_on_from_leaves_the_credential_off_it_too(tmp_path: Path) -> None:
    """The account and the policy that grants it are one change, so a refused policy takes the account with it."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"github": ["kept@example.com"]}, machine_permissions=SLACK_GRANTED)
    credentials = _having_read_the_machine(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={"slack": ["a@example.com"]})
    )
    as_vps(outer).hold_permissions(project_policy_for_machine(_SLACK_WRITE_GRANTED))

    with pytest.raises(MachinePolicyChangedError):
        credentials.connect_service_with_permissions("slack", "a@example.com", _EMPTY_POLICY)

    assert as_vps(outer).machine_accounts() == {"github": ["kept@example.com"]}


def test_a_push_that_fails_for_another_reason_leaves_the_record_for_the_next_one(tmp_path: Path) -> None:
    """The machine checks the fingerprint itself, so a push that may or may not have landed costs the record nothing."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    credentials = _having_read_the_machine(_credentials_of(tmp_path, host_id, outer, machine_accounts={}))
    unreachable = MachineCredentials(
        host=cast(OuterHostInterface, UnreachableVps(root=tmp_path / "unreachable", error=OSError("no route"))),
        latchkey=credentials.latchkey,
        host_id=host_id,
    )

    with pytest.raises(RemoteGatewayError, match="no route"):
        unreachable.set_permissions(_EMPTY_POLICY)
    credentials.set_permissions(_EMPTY_POLICY)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(_EMPTY_POLICY)


def test_a_machine_whose_package_gives_no_fingerprint_takes_one_push_for_each_read_of_it(tmp_path: Path) -> None:
    """Such a machine checks nothing, so a push to it goes out only straight after a read, as it always did."""
    host_id = HostId.generate()
    machine = AnsweringVps(
        root=tmp_path / "vps", canned=CommandResult(stdout=f"{OUTCOME_DONE_MARKER}\n", stderr="", success=True)
    )
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    credentials = MachineCredentials(host=cast(OuterHostInterface, machine), latchkey=latchkey, host_id=host_id)
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    _write_machine_policy_record(data_dir, host_id, None)

    is_editable_after_the_read = can_edit_host_policy_without_reading(data_dir, host_id)
    credentials.set_permissions(SLACK_GRANTED)
    with pytest.raises(MachinePolicyChangedError, match="has not read the machine"):
        credentials.set_permissions(_EMPTY_POLICY)

    assert not is_editable_after_the_read
    assert len(machine.recorded) == 1
    assert "expected_policy_fingerprint" not in machine.recorded[0].command


def test_a_read_that_seeds_the_machine_records_the_policy_the_seed_left_on_it(tmp_path: Path) -> None:
    """The copies here are what the read left on the machine, so that is the policy the next push has to name."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    grant_host_permissions(latchkey, host_id, SLACK_GRANTED)
    credentials = MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id)

    credentials.refresh(MIGRATION_CONTEXT)
    credentials.set_permissions(_EMPTY_POLICY)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(_EMPTY_POLICY)


def test_a_seed_carries_this_computers_stamp(tmp_path: Path) -> None:
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    grant_host_permissions(latchkey, host_id, SLACK_GRANTED)
    write_permissions_format_version(
        plugin_data_dir(latchkey.latchkey_directory), host_id, CURRENT_PERMISSIONS_FORMAT_VERSION
    )
    outer = fake_vps(tmp_path, machine_permissions=None)

    MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(SLACK_GRANTED)
    assert as_vps(outer).machine_permissions_format_version() == CURRENT_PERMISSIONS_FORMAT_VERSION
    assert len(as_vps(outer).recorded) == 2


def test_a_read_adopts_the_desktop_egress_rules_the_machine_holds(tmp_path: Path) -> None:
    """The machine owns the rules for the reason it owns the policy: another computer can change them."""
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    desktop_egress_rules_path_for_host(data_dir, host_id).write_text("{}")
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)
    as_vps(outer).hold_desktop_egress_rules(_SLACK_ROUTED)

    fetched = MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert fetched.desktop_egress_rules_json == _SLACK_ROUTED
    assert read_host_desktop_egress_rules(data_dir, host_id) == _SLACK_ROUTED
    assert len(as_vps(outer).recorded) == 1


def test_a_read_never_seeds_a_machine_that_has_no_desktop_egress_rules(tmp_path: Path) -> None:
    """Unlike the policy: a machine without the file routes nothing, so the copy here is dropped instead."""
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    desktop_egress_rules_path_for_host(data_dir, host_id).write_text(_SLACK_ROUTED)
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)

    MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert read_host_desktop_egress_rules(data_dir, host_id) is None
    assert as_vps(outer).machine_desktop_egress_rules() is None
    assert len(as_vps(outer).recorded) == 1


def test_permissions_and_desktop_egress_rules_reach_the_machine_without_touching_the_copies_here(
    tmp_path: Path,
) -> None:
    """A pure push: the caller edits this computer's copies first, and nothing here writes them."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _having_read_the_machine(_credentials_of(tmp_path, host_id, outer, machine_accounts={}))
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)

    credentials.set_permissions_and_desktop_egress_rules(SLACK_GRANTED, _SLACK_ROUTED)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(SLACK_GRANTED)
    assert as_vps(outer).machine_desktop_egress_rules() == _SLACK_ROUTED
    assert len(as_vps(outer).recorded) == 1
    assert as_vps(outer).written == []
    assert read_host_desktop_egress_rules(data_dir, host_id) is None
    assert not permissions_path_for_host(data_dir, host_id).exists()


def test_a_grant_lands_both_halves_on_the_machine_in_one_round_trip(tmp_path: Path) -> None:
    """The credential and the policy that grants it travel as one remote command."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"github": ["kept@example.com"]})
    credentials = _having_read_the_machine(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={"slack": ["a@example.com"]})
    )

    credentials.connect_service_with_permissions("slack", "a@example.com", SLACK_GRANTED)

    assert as_vps(outer).machine_accounts() == {"github": ["kept@example.com"], "slack": ["a@example.com"]}
    assert as_vps(outer).machine_permissions() == project_policy_for_machine(SLACK_GRANTED)
    assert len(as_vps(outer).recorded) == 1
    assert as_vps(outer).written == []


def test_a_grant_reads_nothing_back_like_every_other_push(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["already@example.com"]})
    credentials = _having_read_the_machine(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={"slack": ["new@example.com"]})
    )
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)

    credentials.connect_service_with_permissions("slack", "new@example.com", SLACK_GRANTED)

    assert store_accounts(machine_credentials_path(data_dir, host_id).read_bytes()) == {"slack": ["new@example.com"]}
    assert as_vps(outer).machine_accounts() == {"slack": ["already@example.com", "new@example.com"]}


def test_a_permissions_snapshot_reaches_a_machine_that_has_lost_its_key(tmp_path: Path) -> None:
    """A policy is not encrypted, so a machine holding no key still gets the rules its gateway will enforce."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _having_read_the_machine(_credentials_of(tmp_path, host_id, outer, machine_accounts={}))

    credentials.set_permissions(SLACK_GRANTED)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(SLACK_GRANTED)
    assert as_vps(outer).secret(MACHINE_ENCRYPTION_KEY_FILENAME) is None
    assert len(as_vps(outer).recorded) == 1
    assert as_vps(outer).written == []


def test_a_grant_to_a_machine_this_computer_never_provisioned_is_refused(tmp_path: Path) -> None:
    latchkey = desktop_latchkey(tmp_path, host_id=HostId.generate(), machine_accounts={})
    outer = fake_vps(tmp_path)
    credentials = MachineCredentials(host=outer, latchkey=latchkey, host_id=HostId.generate())

    with pytest.raises(MachineCredentialsError, match="never been provisioned"):
        credentials.connect_service_with_permissions("slack", "a@example.com", SLACK_GRANTED)

    assert as_vps(outer).recorded == []


def _desktop_config(credentials: MachineCredentials, registered_services: dict[str, object]) -> None:
    (credentials.latchkey.latchkey_directory / CONFIG_FILENAME).write_text(
        json.dumps(
            {
                # What a desktop's file also carries, and a machine must not:
                # the browser this computer signs in with.
                "browser": {"executablePath": "/Applications/Chromium.app", "source": "system"},
                "settings": {"keyringServiceName": "minds-desktop"},
                "registeredServices": registered_services,
            }
        )
    )


def _machine_store_of(credentials: MachineCredentials) -> Path:
    return machine_store_dir(plugin_data_dir(credentials.latchkey.latchkey_directory), credentials.host_id)


def _machine_store_custom_services(credentials: MachineCredentials) -> dict[str, JsonValue]:
    return custom_service_registration_entries(_machine_store_of(credentials))


def _register_in_machine_store(credentials: MachineCredentials, service_name: str, domain: str) -> None:
    """Register a custom service on the machine the way an approval does: in its store, ahead of the connect."""
    write_custom_service_registration(
        _machine_store_of(credentials), service_name, build_custom_service_registration(domain, "https")
    )


def test_connecting_a_custom_service_reads_the_machines_config_and_installs_it_with_the_registration(
    tmp_path: Path,
) -> None:
    """A custom service is registered on the machine it is connected on, by a snapshot of what the machine holds.

    The machine's config is read first and installed again with the one
    registration added -- the one the approval wrote to the machine store --
    ahead of the credential, so the machine's other registrations (another
    computer's custom service, the bundled ones) and its own settings stay,
    while nothing of this computer's own file goes: neither its browser and
    keyring settings nor the custom services registered on this computer's own
    machine. The machine store ends up naming what the machine now holds.
    """
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    as_vps(outer).hold_config(
        '{"settings": {"hideBuiltinServices": ["notion"]}, "registeredServices": '
        '{"claude-ai": {"baseApiUrl": "https://claude.ai/"}, "custom_https_other_test": {"baseApiUrl": "https://other.test/"}}}'
    )
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"custom_https_example_com": [""]})
    _desktop_config(credentials, {"custom_https_local_test": build_custom_service_registration("local.test", "https")})
    _register_in_machine_store(credentials, "custom_https_example_com", "example.com")

    credentials.connect_service("custom_https_example_com", "")

    machine_config = json.loads(as_vps(outer).machine_config() or "")
    assert set(machine_config) == {"settings", "registeredServices"}
    assert machine_config["registeredServices"]["custom_https_example_com"] == {"baseApiUrl": "https://example.com/"}
    assert machine_config["registeredServices"]["custom_https_other_test"] == {"baseApiUrl": "https://other.test/"}
    assert "claude-ai" in machine_config["registeredServices"]
    assert "custom_https_local_test" not in machine_config["registeredServices"]
    assert as_vps(outer).machine_accounts() == {"custom_https_example_com": [""]}
    # One read, then one apply: the window another computer's change could fall into.
    assert len(as_vps(outer).recorded) == 2
    assert set(_machine_store_custom_services(credentials)) == {
        "custom_https_example_com",
        "custom_https_other_test",
    }


def test_connecting_a_builtin_service_carries_no_config_and_reads_nothing(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    as_vps(outer).hold_config('{"settings": {"theme": "dark"}}')
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"slack": ["a@example.com"]})
    _desktop_config(credentials, {"custom_https_local_test": build_custom_service_registration("local.test", "https")})

    credentials.connect_service("slack", "a@example.com")

    assert json.loads(as_vps(outer).machine_config() or "") == {"settings": {"theme": "dark"}}
    assert as_vps(outer).machine_accounts() == {"slack": ["a@example.com"]}
    assert len(as_vps(outer).recorded) == 1


def test_connecting_a_custom_service_the_machine_store_has_not_registered_is_refused(tmp_path: Path) -> None:
    # A credential the machine's gateway could never route a request to is
    # worse than no credential: it reads as connected and is silently unusable.
    # This computer's own registration of the origin does not count: that is a
    # service on this computer's machine, not on the one being connected.
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"custom_https_example_com": [""]})
    _desktop_config(
        credentials, {"custom_https_example_com": build_custom_service_registration("example.com", "https")}
    )

    with pytest.raises(MachineCredentialsError, match="no registration"):
        credentials.connect_service("custom_https_example_com", "")

    assert as_vps(outer).recorded == []


def test_connecting_a_custom_service_refuses_a_machine_config_that_is_not_an_object(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    as_vps(outer).hold_config("[]")
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"custom_https_example_com": [""]})
    _register_in_machine_store(credentials, "custom_https_example_com", "example.com")
    _register_in_machine_store(credentials, "custom_https_other_test", "other.test")

    with pytest.raises(RemoteGatewayError, match="JSON object"):
        credentials.connect_service("custom_https_example_com", "")

    # The read happened; nothing was applied over the file that could not be
    # built on, and the store still names what it did.
    assert len(as_vps(outer).recorded) == 1
    assert as_vps(outer).machine_config() == "[]"
    assert set(_machine_store_custom_services(credentials)) == {
        "custom_https_example_com",
        "custom_https_other_test",
    }


def test_a_read_adopts_the_custom_services_the_machine_registers(tmp_path: Path) -> None:
    """How a second computer learns which custom services the first one created on a machine."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    as_vps(outer).hold_config(
        '{"registeredServices": {"custom_https_example_com": {"baseApiUrl": "https://example.com/", '
        '"mindsCredentialHeader": "X-Api-Key: {token}"}, "claude-ai": {"baseApiUrl": "https://claude.ai/"}}}'
    )
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    _desktop_config(credentials, {"custom_https_local_test": build_custom_service_registration("local.test", "https")})

    fetched = credentials.refresh(MIGRATION_CONTEXT)

    expected = {
        "custom_https_example_com": {
            "baseApiUrl": "https://example.com/",
            "mindsCredentialHeader": "X-Api-Key: {token}",
        }
    }
    assert fetched.custom_service_registrations == expected
    assert _machine_store_custom_services(credentials) == expected
    # The desktop gateway's catalog names what the machine has, so the
    # requests its gateway forwards here validate -- alongside what this
    # computer's own machine has.
    materialized = json.loads(
        (credentials.latchkey.latchkey_directory / "extensions" / SERVICES_CATALOG_FILENAME).read_text()
    )
    assert {"custom_https_example_com", "custom_https_local_test"} <= set(materialized)


def test_a_read_drops_a_custom_service_another_computer_deregistered(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    as_vps(outer).hold_config('{"registeredServices": {}}')
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    _register_in_machine_store(credentials, "custom_https_example_com", "example.com")

    credentials.refresh(MIGRATION_CONTEXT)

    assert _machine_store_custom_services(credentials) == {}


def test_disconnecting_the_last_account_of_a_custom_service_deregisters_it_on_the_machine(tmp_path: Path) -> None:
    """Signing out of a custom service takes its registration away with its credential: a read, then one apply."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"custom_https_example_com": [""], "slack": ["kept@example.com"]})
    as_vps(outer).hold_config(
        '{"registeredServices": {"custom_https_example_com": {"baseApiUrl": "https://example.com/"}, '
        '"custom_https_other_test": {"baseApiUrl": "https://other.test/"}}}'
    )
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})

    credentials.disconnect_account("custom_https_example_com", "", is_service_deregistered=True)

    assert as_vps(outer).machine_accounts() == {"slack": ["kept@example.com"]}
    registered = json.loads(as_vps(outer).machine_config() or "")["registeredServices"]
    assert "custom_https_example_com" not in registered
    assert registered["custom_https_other_test"] == {"baseApiUrl": "https://other.test/"}
    assert "claude-ai" in registered
    # One read, then the clear and the config in one apply.
    assert len(as_vps(outer).recorded) == 2
    assert set(_machine_store_custom_services(credentials)) == {"custom_https_other_test"}


def test_a_deregistering_disconnect_of_a_builtin_service_is_refused_before_the_machine_is_reached(
    tmp_path: Path,
) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["gone@example.com"]})
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})

    with pytest.raises(MachineCredentialsError, match="only a custom service"):
        credentials.disconnect_account("slack", "gone@example.com", is_service_deregistered=True)

    assert as_vps(outer).recorded == []
    assert as_vps(outer).machine_accounts() == {"slack": ["gone@example.com"]}


def test_a_deregistering_disconnect_leaves_the_machine_stores_own_registration_for_the_caller(
    tmp_path: Path,
) -> None:
    """The store keeps naming the service until the caller has stripped the grants that name it.

    Stripping them goes through the catalog read from the store, which would
    refuse a service the store no longer names; the caller deregisters the
    service from the store once they are gone. The machine's other services
    are still adopted.
    """
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"custom_https_example_com": [""]})
    as_vps(outer).hold_config(
        '{"registeredServices": {"custom_https_example_com": {"baseApiUrl": "https://example.com/"}, '
        '"custom_https_other_test": {"baseApiUrl": "https://other.test/"}}}'
    )
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={"custom_https_example_com": [""]})
    _register_in_machine_store(credentials, "custom_https_example_com", "example.com")

    credentials.disconnect_account("custom_https_example_com", "", is_service_deregistered=True)

    assert "custom_https_example_com" not in json.loads(as_vps(outer).machine_config() or "")["registeredServices"]
    assert set(_machine_store_custom_services(credentials)) == {
        "custom_https_example_com",
        "custom_https_other_test",
    }


# The permission requests the machine keeps for the desktops.


_FILED_RECORD = (
    '{"request_id":"req-7a1c","devices":"*","created_at":"2026-10-07T09:00:00.000Z",'
    '"body":{"agent_id":"agent-' + "0" * 32 + '","rationale":"please","type":"accounts","payload":{}}}'
)


def test_listing_filed_requests_reads_every_record_the_machine_keeps(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.hold_filed_request("req-7a1c", _FILED_RECORD + "\n")
    vps.hold_filed_request(
        "req-9b2d",
        '{"request_id":"req-9b2d","devices":["desktop-1"],"created_at":"2026-10-07T09:01:00Z","body":{"x":1}}',
    )
    credentials = _credentials_of(tmp_path, host_id, outer)

    filed = credentials.list_filed_permission_requests()

    assert [(entry.request_id, entry.devices) for entry in filed] == [("req-7a1c", "*"), ("req-9b2d", ("desktop-1",))]
    assert filed[0].body["rationale"] == "please"
    assert filed[0].is_for_desktop(DesktopDeviceId("desktop-anyone"))
    assert filed[1].is_for_desktop(DesktopDeviceId("desktop-1"))
    assert not filed[1].is_for_desktop(DesktopDeviceId("desktop-2"))
    assert filed[0].created_at.year == 2026


def test_listing_filed_requests_of_a_machine_that_keeps_none_is_empty(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)

    assert _credentials_of(tmp_path, host_id, outer).list_filed_permission_requests() == ()


def test_forgetting_a_request_drops_the_machines_copy_and_withdraws_it_from_every_desktop(tmp_path: Path) -> None:
    """The withdrawal is one DELETE through the machine's own gateway, addressed to all desktops."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.hold_filed_request("req-7a1c", _FILED_RECORD)
    kept = vps.hold_filed_request("req-kept", _FILED_RECORD.replace("req-7a1c", "req-kept"))
    vps.run_gateway_at("172.17.0.1", "machine-listen-password-3350")

    _credentials_of(tmp_path, host_id, outer).forget_permission_request("req-7a1c")

    assert list(vps.filed_requests()) == [kept.name]
    (curl_call,) = vps.curl_calls()
    assert "-X DELETE" in curl_call
    assert "X-Latchkey-Gateway-Password: machine-listen-password-3350" in curl_call
    assert "X-Latchkey-Device: *" in curl_call
    assert curl_call.endswith("http://172.17.0.1:1989/permission-requests/req-7a1c")
    # The password rode in the command's environment on the machine, never in the command this computer sent.
    assert not vps.has_received("machine-listen-password-3350")


def test_forgetting_a_request_is_not_failed_by_a_gateway_that_refuses_the_withdrawal(tmp_path: Path) -> None:
    """A desktop the gateway could not reach syncs the request away itself; the machine's copy is gone either way."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.hold_filed_request("req-7a1c", _FILED_RECORD)
    vps.run_gateway_at("172.17.0.1", "machine-listen-password-3350")
    vps.answer_curl_with("503")

    _credentials_of(tmp_path, host_id, outer).forget_permission_request("req-7a1c")

    assert vps.filed_requests() == {}
    assert len(vps.curl_calls()) == 1


def test_forgetting_a_request_on_a_machine_whose_gateway_is_down_drops_the_copy_without_a_withdrawal(
    tmp_path: Path,
) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.hold_filed_request("req-7a1c", _FILED_RECORD)

    _credentials_of(tmp_path, host_id, outer).forget_permission_request("req-7a1c")

    assert vps.filed_requests() == {}
    assert vps.curl_calls() == []


def test_forgetting_a_request_with_an_unsafe_id_is_refused_by_the_machine(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)

    with pytest.raises(RemoteGatewayError, match="refusing a request id with unexpected characters"):
        _credentials_of(tmp_path, host_id, outer).forget_permission_request("../escape")


# Every operation a doorway names (``OPERATION_NAMES`` in ``libs/doorway/src/operations/types.ts``).
_EVERY_OPERATION = (
    "snapshot",
    "catalog",
    "credentials.add",
    "credentials.clear",
    "credentials.check",
    "services.register",
    "services.remove",
    "policy.grant",
    "policy.toggle",
    "policy.revoke",
    "devices.announce",
    "devices",
)
_CUSTOM_SERVICE = "custom_https_example_com"
_CUSTOM_SERVICE_REGISTERED = (
    '{"registeredServices": {"custom_https_example_com": {"baseApiUrl": "https://example.com/"}, '
    '"custom_https_other_test": {"baseApiUrl": "https://other.test/"}}}'
)


def _having_read_a_machine_that_names(
    credentials: MachineCredentials, operations: Sequence[str]
) -> MachineCredentials:
    """``credentials`` after a read of its machine that named ``operations``, with the read taken off the recording."""
    as_vps(credentials.host).name_operations(operations)
    credentials.refresh(MIGRATION_CONTEXT)
    as_vps(credentials.host).recorded.clear()
    return credentials


def _sign_in_here(credentials: MachineCredentials, accounts_by_service: Mapping[str, Sequence[str]]) -> None:
    """Leave accounts in the machine store here, as a sign-in made after the last read of the machine does."""
    write_machine_credentials(_machine_store_of(credentials), store_document(accounts_by_service), "2")


def _custom_services_registered_on_the_machine(outer: OuterHostInterface) -> dict[str, JsonValue]:
    """The custom services the machine's config registers, without the bundled ones every snapshot carries."""
    registered = json.loads(as_vps(outer).machine_config() or "{}").get("registeredServices", {})
    return {name: entry for name, entry in registered.items() if name.startswith("custom_")}


def test_a_read_records_the_operations_the_machine_names(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    as_vps(outer).name_operations(["snapshot", "credentials.add"])
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    named_before_the_read = operations_named_by_machine(data_dir, host_id)

    fetched = credentials.refresh(MIGRATION_CONTEXT)

    assert named_before_the_read == frozenset()
    assert fetched.operations == frozenset({"snapshot", "credentials.add"})
    assert operations_named_by_machine(data_dir, host_id) == frozenset({"snapshot", "credentials.add"})


def test_a_later_read_that_names_no_operation_records_none(tmp_path: Path) -> None:
    """A machine taken back to the package stops being treated as one whose doorway owns anything."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _having_read_a_machine_that_names(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={}), _EVERY_OPERATION
    )
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    named_by_the_first_read = operations_named_by_machine(data_dir, host_id)
    as_vps(outer).name_operations([])

    fetched = credentials.refresh(MIGRATION_CONTEXT)

    assert named_by_the_first_read == frozenset(_EVERY_OPERATION)
    assert fetched.operations == frozenset()
    assert operations_named_by_machine(data_dir, host_id) == frozenset()


def test_the_operations_a_machine_named_stay_on_record_when_its_policy_record_is_dropped(tmp_path: Path) -> None:
    """A push the machine refuses drops what is on record of its policy, which says nothing of what it serves."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)
    credentials = _having_read_a_machine_that_names(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={}), ["credentials.add"]
    )
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    as_vps(outer).hold_permissions(_SLACK_WRITE_GRANTED)

    with pytest.raises(MachinePolicyChangedError, match="holds another policy"):
        credentials.set_permissions(_EMPTY_POLICY)

    assert not can_edit_host_policy_without_reading(data_dir, host_id)
    assert operations_named_by_machine(data_dir, host_id) == frozenset({"credentials.add"})


def test_a_record_of_operations_that_cannot_be_read_is_an_error_rather_than_no_operation(tmp_path: Path) -> None:
    """Reading it as naming nothing would let through the pushes it is there to stop."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["gone@example.com"]})
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    machine_operations_record_path(data_dir, host_id).write_text('{"operations": "credentials.clear"}')

    with pytest.raises(LatchkeyStoreError, match="not one this build can read"):
        operations_named_by_machine(data_dir, host_id)
    with pytest.raises(LatchkeyStoreError, match="not one this build can read"):
        credentials.disconnect_account("slack", "gone@example.com", is_service_deregistered=False)

    assert as_vps(outer).recorded == []


_CONNECTS = [
    pytest.param(lambda credentials: credentials.connect_service("slack", "a@example.com"), id="connect"),
    pytest.param(
        lambda credentials: credentials.connect_service_with_permissions("slack", "a@example.com", SLACK_GRANTED),
        id="grant",
    ),
]


@pytest.mark.parametrize("connect", _CONNECTS)
def test_no_credential_is_pushed_to_a_machine_that_names_the_operation_that_adds_one(
    tmp_path: Path, connect: Callable[[MachineCredentials], None]
) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"github": ["kept@example.com"]})
    credentials = _having_read_a_machine_that_names(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={}), ["credentials.add"]
    )
    _sign_in_here(credentials, {"slack": ["a@example.com"]})

    with pytest.raises(MachineOperationOwnedError, match=r"names the operation credentials\.add") as refused:
        connect(credentials)

    assert (refused.value.host_id, refused.value.operation) == (host_id, "credentials.add")
    assert as_vps(outer).recorded == []
    assert as_vps(outer).machine_accounts() == {"github": ["kept@example.com"]}
    assert as_vps(outer).machine_permissions() is None
    assert as_vps(outer).machine_desktop_egress_rules() is None


@pytest.mark.parametrize("connect", _CONNECTS)
def test_a_credential_is_pushed_to_a_machine_whose_last_read_named_no_operation(
    tmp_path: Path, connect: Callable[[MachineCredentials], None]
) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"github": ["kept@example.com"]})
    credentials = _having_read_a_machine_that_names(_credentials_of(tmp_path, host_id, outer, machine_accounts={}), [])
    _sign_in_here(credentials, {"slack": ["a@example.com"]})

    connect(credentials)

    assert as_vps(outer).machine_accounts() == {"github": ["kept@example.com"], "slack": ["a@example.com"]}
    assert len(as_vps(outer).recorded) == 1


def test_no_custom_service_is_connected_on_a_machine_that_names_the_operation_that_registers_one(
    tmp_path: Path,
) -> None:
    """The config a connect of a custom service installs is a registration, whatever owns the credential."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _having_read_a_machine_that_names(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={}), ["services.register"]
    )
    _sign_in_here(credentials, {_CUSTOM_SERVICE: [""], "slack": ["a@example.com"]})
    _register_in_machine_store(credentials, _CUSTOM_SERVICE, "example.com")

    with pytest.raises(MachineOperationOwnedError, match=r"names the operation services\.register"):
        credentials.connect_service(_CUSTOM_SERVICE, "")
    commands_sent_by_the_refused_connect = list(as_vps(outer).recorded)
    credentials.connect_service("slack", "a@example.com")

    assert commands_sent_by_the_refused_connect == []
    assert as_vps(outer).machine_config() is None
    # A builtin service registers nothing, so its credential is not this operation's to carry.
    assert as_vps(outer).machine_accounts() == {"slack": ["a@example.com"]}


def test_no_account_is_cleared_on_a_machine_that_names_the_operation_that_clears_one(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["gone@example.com"]})
    credentials = _having_read_a_machine_that_names(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={}), ["credentials.clear"]
    )

    with pytest.raises(MachineOperationOwnedError, match=r"names the operation credentials\.clear"):
        credentials.disconnect_account("slack", "gone@example.com", is_service_deregistered=False)

    assert as_vps(outer).recorded == []
    assert as_vps(outer).machine_accounts() == {"slack": ["gone@example.com"]}


def test_no_custom_service_is_deregistered_on_a_machine_that_names_the_operation_that_removes_one(
    tmp_path: Path,
) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {_CUSTOM_SERVICE: [""]})
    as_vps(outer).hold_config(_CUSTOM_SERVICE_REGISTERED)
    credentials = _having_read_a_machine_that_names(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={}), ["services.remove"]
    )

    with pytest.raises(MachineOperationOwnedError, match=r"names the operation services\.remove"):
        credentials.disconnect_account(_CUSTOM_SERVICE, "", is_service_deregistered=True)
    commands_sent_by_the_refused_disconnect = list(as_vps(outer).recorded)
    accounts_after_the_refused_disconnect = as_vps(outer).machine_accounts()
    credentials.disconnect_account(_CUSTOM_SERVICE, "", is_service_deregistered=False)

    assert commands_sent_by_the_refused_disconnect == []
    assert accounts_after_the_refused_disconnect == {_CUSTOM_SERVICE: [""]}
    # A clear that deregisters nothing is not this operation's to carry.
    assert as_vps(outer).machine_accounts() == {}
    assert set(_custom_services_registered_on_the_machine(outer)) == {_CUSTOM_SERVICE, "custom_https_other_test"}


def test_a_connect_stops_at_a_read_of_the_config_that_finds_the_machine_naming_its_operation(tmp_path: Path) -> None:
    """A machine moved to a doorway since this computer last read it says so in the read a connect begins with."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={_CUSTOM_SERVICE: [""]})
    _register_in_machine_store(credentials, _CUSTOM_SERVICE, "example.com")
    as_vps(outer).name_operations(["credentials.add", "services.register"])

    with pytest.raises(MachineOperationOwnedError, match=r"names the operation credentials\.add"):
        credentials.connect_service(_CUSTOM_SERVICE, "")

    assert len(as_vps(outer).recorded) == 1
    assert documents_sent(as_vps(outer).recorded_commands(), "apply-state") == []
    assert as_vps(outer).machine_config() is None
    assert as_vps(outer).machine_accounts() == {}
    assert operations_named_by_machine(plugin_data_dir(credentials.latchkey.latchkey_directory), host_id) == frozenset(
        {"credentials.add", "services.register"}
    )


def test_a_deregistering_disconnect_stops_at_a_read_of_the_config_that_finds_the_machine_naming_its_operation(
    tmp_path: Path,
) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {_CUSTOM_SERVICE: [""]})
    as_vps(outer).hold_config(_CUSTOM_SERVICE_REGISTERED)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    as_vps(outer).name_operations(["services.remove"])

    with pytest.raises(MachineOperationOwnedError, match=r"names the operation services\.remove"):
        credentials.disconnect_account(_CUSTOM_SERVICE, "", is_service_deregistered=True)

    assert len(as_vps(outer).recorded) == 1
    assert documents_sent(as_vps(outer).recorded_commands(), "apply-state") == []
    assert as_vps(outer).machine_accounts() == {_CUSTOM_SERVICE: [""]}
    assert as_vps(outer).machine_config() == _CUSTOM_SERVICE_REGISTERED


def test_a_push_of_the_policy_reaches_a_machine_that_names_every_operation(tmp_path: Path) -> None:
    """The policy, alone or with the desktop egress rules, travels on the fingerprint whatever the machine names."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)
    credentials = _having_read_a_machine_that_names(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={}), _EVERY_OPERATION
    )

    credentials.set_permissions(_SLACK_WRITE_GRANTED)
    policy_after_the_first_push = as_vps(outer).machine_permissions()
    credentials.set_permissions_and_desktop_egress_rules(_EMPTY_POLICY, _SLACK_ROUTED)

    assert policy_after_the_first_push == project_policy_for_machine(_SLACK_WRITE_GRANTED)
    assert as_vps(outer).machine_permissions() == project_policy_for_machine(_EMPTY_POLICY)
    assert as_vps(outer).machine_desktop_egress_rules() == _SLACK_ROUTED
    assert len(as_vps(outer).recorded) == 2


def test_a_read_seeds_a_machine_that_names_every_operation(tmp_path: Path) -> None:
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    grant_host_permissions(latchkey, host_id, SLACK_GRANTED)
    write_permissions_format_version(
        plugin_data_dir(latchkey.latchkey_directory), host_id, CURRENT_PERMISSIONS_FORMAT_VERSION
    )
    outer = fake_vps(tmp_path, machine_permissions=None)
    as_vps(outer).name_operations(_EVERY_OPERATION)

    MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(SLACK_GRANTED)


def test_a_read_hands_a_migrated_policy_back_to_a_machine_that_names_every_operation(tmp_path: Path) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).name_operations(_EVERY_OPERATION)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    stamp_before_the_read = as_vps(outer).machine_permissions_format_version()

    fetched = credentials.refresh(MIGRATION_CONTEXT)

    assert stamp_before_the_read is None
    assert fetched.permissions_format_version == CURRENT_PERMISSIONS_FORMAT_VERSION
    assert as_vps(outer).machine_permissions_format_version() == CURRENT_PERMISSIONS_FORMAT_VERSION
    assert len(as_vps(outer).recorded) == 2


def test_a_read_without_a_migration_context_adopts_an_older_policy_as_the_machine_holds_it(tmp_path: Path) -> None:
    """Nothing is migrated and nothing is pushed: the copy here and what is returned say the format the machine does."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)

    fetched = credentials.refresh(None)

    assert fetched.permissions_format_version == 0
    assert fetched.permissions_json == SLACK_GRANTED
    assert permissions_path_for_host(data_dir, host_id).read_text() == SLACK_GRANTED
    assert read_permissions_format_version(data_dir, host_id) == 0
    assert as_vps(outer).machine_permissions() == SLACK_GRANTED
    assert as_vps(outer).machine_permissions_format_version() is None
    assert len(as_vps(outer).recorded) == 1
    assert can_edit_host_policy_without_reading(data_dir, host_id)


def test_a_read_without_a_migration_context_reports_a_policy_a_newer_build_wrote_and_adopts_none_of_it(
    tmp_path: Path,
) -> None:
    credentials = _a_copy_here_of_a_machine_whose_policy_a_newer_build_wrote(tmp_path)
    host_id, outer = credentials.host_id, credentials.host
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)

    fetched = credentials.refresh(None)

    assert fetched.permissions_format_version == CURRENT_PERMISSIONS_FORMAT_VERSION + 1
    assert fetched.permissions_json == SLACK_GRANTED
    # What a caller shows is the machine's policy, in the machine's format, from a file that is not the copy.
    assert read_host_policy_format_version(data_dir, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION + 1
    assert host_policy_path_to_show(data_dir, host_id) != permissions_path_for_host(data_dir, host_id)
    assert host_policy_path_to_show(data_dir, host_id).read_text() == SLACK_GRANTED
    assert permissions_path_for_host(data_dir, host_id).read_text() == _SLACK_WRITE_GRANTED
    assert read_permissions_format_version(data_dir, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION
    assert read_host_desktop_egress_rules(data_dir, host_id) == _SLACK_ROUTED
    assert as_vps(outer).machine_permissions() == SLACK_GRANTED
    assert as_vps(outer).machine_permissions_format_version() == CURRENT_PERMISSIONS_FORMAT_VERSION + 1
    assert len(as_vps(outer).recorded) == 1


def test_no_policy_is_pushed_on_top_of_one_a_newer_build_wrote(tmp_path: Path) -> None:
    """The copy here is not the machine's, so what was on record of the machine's policy goes with the read."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    credentials.refresh(None)
    was_editable_before_the_newer_build_wrote = can_edit_host_policy_without_reading(data_dir, host_id)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION + 1)
    credentials.refresh(None)
    as_vps(outer).recorded.clear()

    with pytest.raises(MachinePolicyChangedError, match="has not read the machine"):
        credentials.set_permissions(_SLACK_WRITE_GRANTED)

    assert was_editable_before_the_newer_build_wrote
    assert not can_edit_host_policy_without_reading(data_dir, host_id)
    assert as_vps(outer).recorded == []
    assert as_vps(outer).machine_permissions() == SLACK_GRANTED


def test_a_read_of_a_policy_back_in_a_format_this_build_reads_adopts_it_and_forgets_the_newer_format(
    tmp_path: Path,
) -> None:
    credentials = _a_copy_here_of_a_machine_whose_policy_a_newer_build_wrote(tmp_path)
    host_id, outer = credentials.host_id, credentials.host
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    credentials.refresh(None)
    format_while_the_machines_was_newer = read_host_policy_format_version(data_dir, host_id)
    as_vps(outer).hold_permissions_format_version(0)

    credentials.refresh(None)

    assert format_while_the_machines_was_newer == CURRENT_PERMISSIONS_FORMAT_VERSION + 1
    assert read_host_policy_format_version(data_dir, host_id) == 0
    assert read_permissions_format_version(data_dir, host_id) == 0
    assert host_policy_path_to_show(data_dir, host_id) == permissions_path_for_host(data_dir, host_id)
    assert permissions_path_for_host(data_dir, host_id).read_text() == SLACK_GRANTED
    assert not newer_machine_permissions_path(data_dir, host_id).exists()


def test_registering_a_service_installs_the_machines_config_with_the_one_entry_added(tmp_path: Path) -> None:
    """The registration another computer made there stays, and nothing but the config travels."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {"slack": ["kept@example.com"]})
    as_vps(outer).hold_config(
        '{"registeredServices": {"custom_https_other_test": {"baseApiUrl": "https://other.test/"}}}'
    )
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={_CUSTOM_SERVICE: [""]})
    _register_in_machine_store(credentials, _CUSTOM_SERVICE, "example.com")

    credentials.register_service(_CUSTOM_SERVICE)

    assert _custom_services_registered_on_the_machine(outer) == {
        "custom_https_other_test": {"baseApiUrl": "https://other.test/"},
        _CUSTOM_SERVICE: {"baseApiUrl": "https://example.com/"},
    }
    assert as_vps(outer).machine_accounts() == {"slack": ["kept@example.com"]}
    # One read, then one apply that carries the config alone.
    assert len(as_vps(outer).recorded) == 2
    assert [set(document) for document in documents_sent(as_vps(outer).recorded_commands(), "apply-state")] == [
        {"config_json"}
    ]
    assert set(_machine_store_custom_services(credentials)) == {_CUSTOM_SERVICE, "custom_https_other_test"}


def test_registering_a_service_that_is_not_a_custom_one_is_refused_before_the_machine_is_reached(
    tmp_path: Path,
) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})

    with pytest.raises(MachineCredentialsError, match="only a custom service"):
        credentials.register_service("slack")

    assert as_vps(outer).recorded == []


def test_deregistering_a_service_installs_the_machines_config_without_the_one_entry(tmp_path: Path) -> None:
    """Only the registration goes: the service's credential and every other registration stay."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, {_CUSTOM_SERVICE: [""]})
    as_vps(outer).hold_config(_CUSTOM_SERVICE_REGISTERED)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})

    credentials.deregister_service(_CUSTOM_SERVICE)

    assert _custom_services_registered_on_the_machine(outer) == {
        "custom_https_other_test": {"baseApiUrl": "https://other.test/"}
    }
    assert as_vps(outer).machine_accounts() == {_CUSTOM_SERVICE: [""]}
    assert len(as_vps(outer).recorded) == 2
    assert [set(document) for document in documents_sent(as_vps(outer).recorded_commands(), "apply-state")] == [
        {"config_json"}
    ]


def test_no_service_is_registered_or_deregistered_alone_on_a_machine_that_names_the_operation_that_does_it(
    tmp_path: Path,
) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    as_vps(outer).hold_config(_CUSTOM_SERVICE_REGISTERED)
    credentials = _having_read_a_machine_that_names(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={}), ["services.register", "services.remove"]
    )
    _register_in_machine_store(credentials, "custom_https_new_test", "new.test")

    with pytest.raises(MachineOperationOwnedError, match=r"names the operation services\.register"):
        credentials.register_service("custom_https_new_test")
    with pytest.raises(MachineOperationOwnedError, match=r"names the operation services\.remove"):
        credentials.deregister_service(_CUSTOM_SERVICE)

    assert as_vps(outer).recorded == []
    assert as_vps(outer).machine_config() == _CUSTOM_SERVICE_REGISTERED


# What a doorway names once it keeps its machine's policy, its routes and its requests itself.
_OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY = (
    *_EVERY_OPERATION,
    "policy.route",
    "requests",
    "requests.resolve",
)


def test_the_policy_this_computer_keeps_is_its_own_once_the_machine_names_the_operation_that_sets_a_route(
    tmp_path: Path,
) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path)
    credentials = _credentials_of(tmp_path, host_id, outer, machine_accounts={})
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    is_own_before_any_read = is_host_policy_this_computers_own(data_dir, host_id)

    _having_read_a_machine_that_names(credentials, _EVERY_OPERATION)
    is_own_for_a_machine_that_takes_whole_policies = is_host_policy_this_computers_own(data_dir, host_id)
    _having_read_a_machine_that_names(credentials, _OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY)

    assert not is_own_before_any_read
    assert not is_own_for_a_machine_that_takes_whole_policies
    assert is_host_policy_this_computers_own(data_dir, host_id)


def test_a_read_of_a_machine_that_keeps_its_own_policy_adopts_its_credentials_and_neither_its_policy_nor_its_rules(
    tmp_path: Path,
) -> None:
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    grant_host_permissions(latchkey, host_id, _SLACK_WRITE_GRANTED)
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    outer = fake_vps(tmp_path, {"slack": ["a@example.com"]}, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_desktop_egress_rules(_SLACK_ROUTED)
    as_vps(outer).hold_permissions_format_version(2)
    as_vps(outer).name_operations(_OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY)

    MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert store_accounts(machine_credentials_path(data_dir, host_id).read_bytes()) == {"slack": ["a@example.com"]}
    assert read_host_permissions(data_dir, host_id) == _SLACK_WRITE_GRANTED
    assert read_host_desktop_egress_rules(data_dir, host_id) is None
    assert read_permissions_format_version(data_dir, host_id) == 0
    assert not can_edit_host_policy_without_reading(data_dir, host_id)
    # One read, and nothing sent: the policy the machine holds is neither migrated nor replaced.
    assert len(as_vps(outer).recorded) == 1
    assert as_vps(outer).machine_permissions() == SLACK_GRANTED
    assert as_vps(outer).machine_permissions_format_version() == 2


def test_a_first_read_of_a_machine_that_answers_the_stamp_of_its_own_policy_and_no_policy_seeds_nothing(
    tmp_path: Path,
) -> None:
    """A doorway answers the stamp of its machine's own policy and none of the policy, which is no machine to seed."""
    host_id = HostId.generate()
    latchkey = desktop_latchkey(tmp_path, host_id=host_id, machine_accounts={})
    grant_host_permissions(latchkey, host_id, SLACK_GRANTED)
    data_dir = plugin_data_dir(latchkey.latchkey_directory)
    write_permissions_format_version(data_dir, host_id, CURRENT_PERMISSIONS_FORMAT_VERSION)
    outer = fake_vps(tmp_path, {"slack": ["a@example.com"]}, machine_permissions=None)
    as_vps(outer).hold_permissions_format_version(2)
    as_vps(outer).name_operations(_OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY)

    fetched = MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id).refresh(MIGRATION_CONTEXT)

    assert (fetched.permissions_json, fetched.permissions_format_version) == (None, 2)
    assert store_accounts(machine_credentials_path(data_dir, host_id).read_bytes()) == {"slack": ["a@example.com"]}
    assert read_host_permissions(data_dir, host_id) == SLACK_GRANTED
    assert read_permissions_format_version(data_dir, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION
    assert host_policy_path_to_show(data_dir, host_id) == permissions_path_for_host(data_dir, host_id)
    # One read, and nothing sent: no seed, no migration.
    assert len(as_vps(outer).recorded) == 1
    assert as_vps(outer).machine_permissions() is None
    assert as_vps(outer).machine_permissions_format_version() == 2


_POLICY_PUSHES = [
    pytest.param(lambda credentials: credentials.set_permissions(_SLACK_WRITE_GRANTED), id="policy"),
    pytest.param(
        lambda credentials: credentials.set_permissions_and_desktop_egress_rules(_SLACK_WRITE_GRANTED, _SLACK_ROUTED),
        id="policy-with-rules",
    ),
    pytest.param(
        lambda credentials: migrate_permissions_and_push(
            credentials.host, credentials.latchkey, credentials.host_id, MIGRATION_CONTEXT, None
        ),
        id="migration",
    ),
]


@pytest.mark.parametrize("push", _POLICY_PUSHES)
def test_no_policy_is_pushed_to_a_machine_that_keeps_its_own(
    tmp_path: Path, push: Callable[[MachineCredentials], object]
) -> None:
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    credentials = _having_read_a_machine_that_names(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={}),
        _OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY,
    )
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    # A copy from before stamps, which a migration would otherwise rewrite and push.
    grant_host_permissions(credentials.latchkey, host_id, _SLACK_WRITE_GRANTED)

    with pytest.raises(MachineOperationOwnedError, match=r"names the operation policy\.route") as refused:
        push(credentials)

    assert (refused.value.host_id, refused.value.operation) == (host_id, "policy.route")
    assert as_vps(outer).recorded == []
    assert as_vps(outer).machine_permissions() == SLACK_GRANTED
    assert as_vps(outer).machine_desktop_egress_rules() is None
    assert read_host_permissions(data_dir, host_id) == _SLACK_WRITE_GRANTED


def test_a_policy_this_computer_took_over_stays_its_own_when_a_later_read_names_no_operation(tmp_path: Path) -> None:
    """What a machine says of itself later cannot make the file a copy of its policy again."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions=SLACK_GRANTED)
    as_vps(outer).hold_permissions_format_version(CURRENT_PERMISSIONS_FORMAT_VERSION)
    credentials = _having_read_a_machine_that_names(
        _credentials_of(tmp_path, host_id, outer, machine_accounts={}),
        _OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY,
    )
    data_dir = plugin_data_dir(credentials.latchkey.latchkey_directory)
    take_over_computer_policy(data_dir, host_id, MIGRATING_DEVICE_ID, None, ())
    policy_path = permissions_path_for_host(data_dir, host_id)
    policy_taken_over = policy_path.read_bytes()
    as_vps(outer).name_operations([])

    credentials.refresh(MIGRATION_CONTEXT)
    with pytest.raises(MachineOperationOwnedError, match=r"policy\.route"):
        credentials.set_permissions(_SLACK_WRITE_GRANTED)

    assert operations_named_by_machine(data_dir, host_id) == frozenset()
    assert is_host_policy_this_computers_own(data_dir, host_id)
    assert policy_path.read_bytes() == policy_taken_over
    # The read alone: nothing was sent to the machine.
    assert len(as_vps(outer).recorded) == 1
    assert as_vps(outer).machine_permissions() == SLACK_GRANTED
