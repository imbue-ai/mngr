"""Runs the operation vectors against the routes that answer the owner's operations for a machine with no doorway.

The cases under ``libs/doorway/tests/vectors/operations`` hold the doorway, these
routes and the front end to the same answers. Here each case runs against a
desktop that keeps a copy of one remote machine: the machine's files before
are what its ``read-state`` answers, and its files after are what the desktop
pushed.

A case marked ``"only": "doorway"`` is of what only a doorway serves. No route
here answers it, so it is not run here, and is left as it is.

Run with ``UPDATE_OPERATION_VECTORS=1`` this writes each other case's expected
``status``, ``answer``, ``files_after`` and ``accounts_after`` from what these
routes do; a case's inputs are written by hand.
"""

import json
import os
from pathlib import Path
from typing import Any
from typing import Final
from typing import cast

import pytest

from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_shared_with_me_store_for_test
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import build_operator_over_one_machine
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import build_stand_in_desktop_latchkey
from imbue.minds.desktop_client.latchkey.testing import FakeLatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.testing import build_latchkey_access
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.core import CONFIG_FILENAME
from imbue.mngr_latchkey.core import PERMISSIONS_CONFIG_FILENAME
from imbue.mngr_latchkey.remote.mock_outer_host_test import FakeVps
from imbue.mngr_latchkey.remote.mock_outer_host_test import MACHINE_KEY
from imbue.mngr_latchkey.services_catalog import ServicesCatalog
from imbue.mngr_latchkey.store import DESKTOP_EGRESS_RULES_FILENAME
from imbue.mngr_latchkey.store import PERMISSIONS_FORMAT_VERSION_FILENAME

_VECTORS_DIRECTORY: Final[Path] = Path(__file__).resolve().parents[5] / "libs/doorway/tests/vectors/operations"
_UPDATE_ENV_VAR: Final[str] = "UPDATE_OPERATION_VECTORS"
# Stands for a value a case does not hold an implementation to.
_ANY: Final[str] = "<any>"
# The files a case may name, by their names in a machine's latchkey directory.
_MACHINE_FILENAMES: Final[tuple[str, ...]] = (
    PERMISSIONS_CONFIG_FILENAME,
    PERMISSIONS_FORMAT_VERSION_FILENAME,
    CONFIG_FILENAME,
    DESKTOP_EGRESS_RULES_FILENAME,
)
_READ_OPERATIONS: Final[frozenset[str]] = frozenset({"snapshot", "catalog", "devices", "requests"})
_CASE_FILENAMES: Final[tuple[str, ...]] = (
    "browser_state.json",
    "catalog.json",
    "credentials.json",
    "devices.json",
    "policy.json",
    "requests.json",
    "services.json",
    "snapshot.json",
    "update.json",
)
# The files whose every case is of what only a doorway serves.
_DOORWAY_CASE_FILENAMES: Final[frozenset[str]] = frozenset(
    {"browser_state.json", "devices.json", "requests.json", "update.json"}
)
_ONLY_KEY: Final[str] = "only"
_DOORWAY_ONLY: Final[str] = "doorway"
_REGISTERED_KIND: Final[str] = "REGISTERED"
# Built-in services the stand-in for latchkey describes as the latchkey a doorway embeds does: one that takes
# typed values alone, and some that sign in through a browser and take a bearer token.
_BUILT_IN_SERVICES_HELD_TO_THEIR_SIGN_IN: Final[frozenset[str]] = frozenset(
    {"aws", "slack", "github", "asana", "dropbox"}
)


def _case_files() -> list[Path]:
    return sorted(_VECTORS_DIRECTORY.glob("*.json"))


def _case_ids() -> list[tuple[str, int]]:
    """Each case these routes are run against, by its file and its place among the file's cases."""
    return [
        (case_file.name, index)
        for case_file in _case_files()
        for index, case in enumerate(json.loads(case_file.read_text())["cases"])
        if case.get(_ONLY_KEY) != _DOORWAY_ONLY
    ]


def _write_machine_file(machine: FakeVps, filename: str, content: Any) -> None:
    machine.latchkey_dir.mkdir(parents=True, exist_ok=True)
    text = content if isinstance(content, str) else json.dumps(content)
    (machine.latchkey_dir / filename).write_text(text)


def _read_machine_file(machine: FakeVps, filename: str) -> Any:
    """A machine's file as a case writes it: the JSON it parses to, the text of one that is not JSON, null for none."""
    path = machine.latchkey_dir / filename
    if not path.is_file():
        return None
    text = path.read_text()
    if filename == PERMISSIONS_FORMAT_VERSION_FILENAME:
        return text.strip()
    return json.loads(text)


def _accounts_by_service(accounts: list[dict[str, str]]) -> dict[str, list[str]]:
    by_service: dict[str, list[str]] = {}
    for entry in accounts:
        by_service.setdefault(entry["service"], []).append(entry["account"])
    return by_service


def _machine_accounts(machine: FakeVps) -> list[dict[str, str]]:
    return sorted(
        (
            {"service": service, "account": account}
            for service, accounts in machine.machine_accounts().items()
            for account in accounts
        ),
        key=lambda entry: (entry["service"], entry["account"]),
    )


def _hold_nothing_to_an_implementation(operation: str, status: int, answer: Any) -> Any:
    """``answer`` with ``<any>`` in place of what no case holds an implementation to.

    A catalog's version is a hash each implementation computes its own way, a
    refusal's sentence and what latchkey said are each implementation's words,
    and how a service that is not a registered one is signed in to is what the
    latchkey of each implementation says of it, but for the few built-in
    services the stand-in describes as latchkey does.
    """
    if not isinstance(answer, dict):
        return answer
    held = dict(answer)
    if status >= 400:
        held["error"] = _ANY
        held["detail"] = _ANY
        return held
    if operation == "catalog":
        held["version"] = _ANY
        held["services"] = [
            service
            if service["kind"] == _REGISTERED_KIND or service["name"] in _BUILT_IN_SERVICES_HELD_TO_THEIR_SIGN_IN
            else {**service, "sign_in": _ANY}
            for service in held["services"]
        ]
        return held
    snapshot = held if operation == "snapshot" else held.get("snapshot")
    if isinstance(snapshot, dict):
        snapshot["catalog_version"] = _ANY
    return held


def _is_held(expected: Any, actual: Any) -> bool:
    """Whether ``actual`` is what ``expected`` holds it to: equal, but for the values ``expected`` leaves open."""
    if expected == _ANY:
        return True
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and expected.keys() == actual.keys()
            and all(_is_held(value, actual[key]) for key, value in expected.items())
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(
                _is_held(expected_item, actual_item)
                for expected_item, actual_item in zip(expected, actual, strict=True)
            )
        )
    return expected == actual and type(expected) is type(actual)


def test_each_file_of_cases_is_there_and_holds_a_case_to_run() -> None:
    assert [case_file.name for case_file in _case_files()] == list(_CASE_FILENAMES)
    filenames_with_case_to_run = {case_filename for case_filename, _case_index in _case_ids()}
    assert filenames_with_case_to_run == set(_CASE_FILENAMES) - _DOORWAY_CASE_FILENAMES


@pytest.mark.parametrize(("case_filename", "case_index"), _case_ids())
def test_operation_vector(tmp_path: Path, case_filename: str, case_index: int) -> None:
    case_file = _VECTORS_DIRECTORY / case_filename
    document = json.loads(case_file.read_text())
    case = document["cases"][case_index]
    operation: str = case["operation"]

    machine = FakeVps(root=tmp_path / "vps")
    machine.setup()
    machine.run_under_key(MACHINE_KEY)
    machine.hold(_accounts_by_service(case.get("accounts_before", [])))
    for filename, content in case.get("files_before", {}).items():
        assert filename in _MACHINE_FILENAMES, f"A case may not name the file {filename}"
        _write_machine_file(machine, filename, content)

    # A desktop that knows one workspace on that machine, and has read it, as a page that sends an operation has.
    host_id = HostId.generate()
    agent_id = AgentId()
    latchkey = build_stand_in_desktop_latchkey(tmp_path, host_id)
    operator, backend_resolver = build_operator_over_one_machine(
        latchkey, host_id, agent_id, cast(OuterHostInterface, machine)
    )
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "app",
        is_authenticated=True,
        backend_resolver=backend_resolver,
        machine_operator=operator,
        # As the app is built: its gate reads every request's body before the handler does.
        shared_with_me_store=make_shared_with_me_store_for_test(tmp_path / "shared", None),
        latchkey_access=build_latchkey_access(
            tmp_path / "data",
            latchkey,
            gateway_client=FakeLatchkeyGatewayClient(),
            services_catalog=ServicesCatalog(
                latchkey_directory=latchkey.latchkey_directory, is_including_every_machine=True
            ),
        ),
    )
    operator.read(str(agent_id))

    route = f"/ui/api/workspaces/{agent_id}/machine/{operation}"
    response = client.get(route) if operation in _READ_OPERATIONS else client.post(route, json=case["body"])
    status = response.status_code
    answer = response.get_json()
    files_after = {filename: _read_machine_file(machine, filename) for filename in _MACHINE_FILENAMES}
    accounts_after = _machine_accounts(machine)

    if os.environ.get(_UPDATE_ENV_VAR) == "1":
        case["status"] = status
        case["answer"] = _hold_nothing_to_an_implementation(operation, status, answer)
        case["files_after"] = files_after
        if operation.startswith("credentials/"):
            case["accounts_after"] = accounts_after
        case_file.write_text(json.dumps(document, indent=2) + "\n")
        return

    assert status == case["status"], answer
    assert _is_held(case["answer"], answer), json.dumps(answer, indent=2)
    for filename, expected in case["files_after"].items():
        assert files_after[filename] == expected, f"{filename} is not what the case holds the machine to"
    if "accounts_after" in case:
        assert accounts_after == case["accounts_after"]
