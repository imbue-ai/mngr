"""Verify the backend's client for a workspace's routes matches the routes default-workspace-template serves.

The backend asks a workspace's status for an operation by name and then calls that operation's route, with models
of its own for what it sends and reads (``desktop_client/workspace_routes.py``). The template describes its routes
in a file in its tree (``workspace_routes_api.json``), each with the name of the operation it serves.

A name the two spell differently is never found in a status, so the backend would run the older command in every
workspace without anything failing. A field they spell differently is a request the route refuses, or an answer the
backend reads as absent. This test reads the template's description and holds every route the client calls to it.

The backend reads a few operation names in a workspace's status without calling a route for them, and the
front end's callers name the operation of every route they call. Those names are held to the description too.
So are the two numbers a workspace's status is read by: a template that names a higher compatibility number or
status schema than this build knows has every workspace on it refused as too new.

A field the backend reads as an enum refuses an answer that carries a value the enum lacks. The front end's
reader of the same answer does so too for a member it cannot read around (where a workspace's backups go, what
an update run is doing); of the update state's other members it leaves out an action it does not know and reads
a starter, a verdict or a skip reason it does not know as none. A template that adds such a value has to raise
its compatibility number, so a value the description lists that the backend's enum does not have is a break as
well.

For a workspace on a template from before the routes the backend builds the update state itself and hands it to
the front end in the model it reads the update read's answer with, so that the front end composes every row from
one shape. A member the template's read requires that the model lacks would be missing from what is handed over,
so the model is held to the description in that direction too.

The backend also compares a digest the workspace answers (``credentials_digest``) with one it takes itself of its
copy of the workspace's backup credentials. Two definitions that differed would have it read the credentials on
every pass and never find its copy current, so the two are held to one expression.

A create hands a new workspace its initial data in one document, which the workspace's boot applies. The backend
publishes the documents it builds for one set of inputs (``workspace_initial_data_contract.json``), and the
template vendors that file and applies each of its documents in a test of its own. The two copies are held
equal, so that neither side is tested against documents the other no longer writes or reads.
"""

import ast
import inspect
import json
import re
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import Final

import pytest
from pydantic import BaseModel
from pydantic.json_schema import JsonSchemaMode

from imbue.minds.desktop_client import backup_env_store
from imbue.minds.desktop_client.workspace_routes import READ_BACKUPS
from imbue.minds.desktop_client.workspace_routes import READ_UPDATE
from imbue.minds.desktop_client.workspace_routes import SUPPORTED_WORKSPACE_COMPATIBILITY
from imbue.minds.desktop_client.workspace_routes import UPDATE_SETTINGS_OPERATION_NAME
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_ROUTE_SPECS
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_PATH
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_SCHEMA
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestination
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupSetupState
from imbue.minds.desktop_client.workspace_routes import WorkspaceOperation
from imbue.minds.desktop_client.workspace_routes import WorkspaceStatusDocument
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateAction
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateState
from imbue.minds.desktop_client.workspace_routes import workspace_operation_name
from imbue.minds.testing import DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO
from imbue.minds.testing import fetch_default_workspace_template_file
from imbue.minds.testing import is_default_workspace_template_file_absent

_TEMPLATE_DESCRIPTION_PATH: Final[str] = "system/apps/system_interface/workspace_routes_api.json"
_TEMPLATE_API_MODELS_PATH: Final[str] = "system/apps/system_interface/imbue/system_interface/workspace_api_models.py"
_TEMPLATE_ENV_FILES_PATH: Final[str] = "system/libs/workspace_backup_setup/src/workspace_backup_setup/env_files.py"
_TEMPLATE_DIGEST_FUNCTION: Final[str] = "env_digest"
_INITIAL_DATA_CONTRACT_FILE_NAME: Final[str] = "workspace_initial_data_contract.json"
_TEMPLATE_INITIAL_DATA_CONTRACT_PATH: Final[str] = (
    f"system/libs/workspace_initial_data/src/workspace_initial_data/{_INITIAL_DATA_CONTRACT_FILE_NAME}"
)
_INITIAL_DATA_CONTRACT_PATH: Final[Path] = (
    Path(__file__).resolve().parent / "desktop_client" / _INITIAL_DATA_CONTRACT_FILE_NAME
)
_OPERATION_KEY: Final[str] = "x-workspace-operation"
_JSON_MEDIA_TYPE: Final[str] = "application/json"


def _object_schema(schema: object, definitions: Mapping[str, Any]) -> Mapping[str, Any]:
    """The object schema ``schema`` stands for: a reference followed, a value that may be null read as the value,
    and a list or a map of objects read as the object; an empty schema for anything that is not an object."""
    if not isinstance(schema, Mapping):
        return {}
    reference = schema.get("$ref")
    if isinstance(reference, str):
        return _object_schema(definitions.get(reference.rsplit("/", 1)[-1]), definitions)
    alternatives = schema.get("anyOf")
    if isinstance(alternatives, list):
        objects = [found for found in (_object_schema(member, definitions) for member in alternatives) if found]
        return objects[0] if objects else {}
    for container_key in ("items", "additionalProperties"):
        if isinstance(schema.get(container_key), Mapping):
            return _object_schema(schema[container_key], definitions)
    return schema if "properties" in schema else {}


def _model_schema(model: type[BaseModel], mode: JsonSchemaMode) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """A model's own schema by the names it has on the wire, and the definitions its references name."""
    schema = model.model_json_schema(by_alias=True, mode=mode)
    return schema, schema.get("$defs", {})


def _described_schema(holder: object, definitions: Mapping[str, Any]) -> Mapping[str, Any]:
    """The JSON schema of a described request body or response; empty when it carries none."""
    if not isinstance(holder, Mapping):
        return {}
    media = holder.get("content", {}).get(_JSON_MEDIA_TYPE)
    return _object_schema(media.get("schema"), definitions) if isinstance(media, Mapping) else {}


def _enum_members(schema: object, definitions: Mapping[str, Any]) -> frozenset[object] | None:
    """The values ``schema`` allows when it is an enum, an enum that may be null, or a list of an enum's members;
    None for any other schema."""
    if not isinstance(schema, Mapping):
        return None
    reference = schema.get("$ref")
    if isinstance(reference, str):
        return _enum_members(definitions.get(reference.rsplit("/", 1)[-1]), definitions)
    if isinstance(schema.get("items"), Mapping):
        return _enum_members(schema["items"], definitions)
    alternatives = schema.get("anyOf")
    if isinstance(alternatives, list):
        valued = [
            member for member in alternatives if not (isinstance(member, Mapping) and member.get("type") == "null")
        ]
        members = [_enum_members(member, definitions) for member in valued]
        if not members or any(found is None for found in members):
            return None
        return frozenset().union(*(found for found in members if found is not None))
    if isinstance(schema.get("enum"), list):
        return frozenset(schema["enum"])
    return frozenset({schema["const"]}) if "const" in schema else None


def _answer_breaks(
    read: Mapping[str, Any],
    read_definitions: Mapping[str, Any],
    answered: Mapping[str, Any],
    answered_definitions: Mapping[str, Any],
    where: str,
) -> list[str]:
    """The fields the client reads that the route does not answer, or needs that the route may leave out, and the
    values the route may answer for a field the client reads as an enum that the client's enum does not have.

    The client refuses an answer that carries a value its enum lacks, so a template that adds one changes what a
    client built before it can read: it has to raise the compatibility number, and the client's enum has to
    gain the value before this test passes again."""
    breaks: list[str] = []
    answered_properties = answered.get("properties", {})
    for name, read_property in read.get("properties", {}).items():
        if name not in answered_properties:
            breaks.append(f"{where}: the client reads {name!r}, which the route does not answer")
            continue
        if name in read.get("required", ()) and name not in answered.get("required", ()):
            breaks.append(f"{where}: the client needs {name!r}, which the route may leave out")
        read_members = _enum_members(read_property, read_definitions)
        answered_members = _enum_members(answered_properties[name], answered_definitions)
        if read_members is not None and answered_members is not None:
            breaks.extend(
                f"{where}: the route may answer {name!r} as {member!r}, which the client's enum does not have"
                for member in sorted(answered_members - read_members, key=repr)
            )
        breaks.extend(
            _answer_breaks(
                _object_schema(read_property, read_definitions),
                read_definitions,
                _object_schema(answered_properties[name], answered_definitions),
                answered_definitions,
                f"{where}.{name}",
            )
        )
    return breaks


def _request_breaks(
    sent: Mapping[str, Any],
    sent_definitions: Mapping[str, Any],
    taken: Mapping[str, Any],
    taken_definitions: Mapping[str, Any],
    where: str,
) -> list[str]:
    """The fields the client sends that the route does not take, and the ones the route needs that it never sends.

    The client sends every field of its model, so a field the route needs is sent when the model has it."""
    breaks: list[str] = []
    sent_properties = sent.get("properties", {})
    taken_properties = taken.get("properties", {})
    for name in taken.get("required", ()):
        if name not in sent_properties:
            breaks.append(f"{where}: the route needs {name!r}, which the client never sends")
    for name, sent_property in sent_properties.items():
        if name not in taken_properties:
            breaks.append(f"{where}: the client sends {name!r}, which the route does not take")
            continue
        breaks.extend(
            _request_breaks(
                _object_schema(sent_property, sent_definitions),
                sent_definitions,
                _object_schema(taken_properties[name], taken_definitions),
                taken_definitions,
                f"{where}.{name}",
            )
        )
    return breaks


def _described_operations(description: Mapping[str, Any]) -> set[str]:
    """The name of every operation ``description`` says a route serves."""
    return {
        entry[_OPERATION_KEY]
        for methods in description.get("paths", {}).values()
        if isinstance(methods, Mapping)
        for entry in methods.values()
        if isinstance(entry, Mapping) and isinstance(entry.get(_OPERATION_KEY), str)
    }


def _operations_the_backend_reads_by_name_alone() -> tuple[str, ...]:
    """The operations the backend looks for in a workspace's status and calls no route for.

    A name the template spells otherwise is never found there, and nothing fails: the backend would go on doing
    for the workspace what the workspace, or the front end, has taken over.
    """
    called = {spec.operation for spec in WORKSPACE_ROUTE_SPECS}
    return (
        UPDATE_SETTINGS_OPERATION_NAME,
        *(workspace_operation_name(operation) for operation in WorkspaceOperation if operation not in called),
    )


def workspace_routes_alignment_breaks(description: Mapping[str, Any]) -> list[str]:
    """Every way the client's routes differ from ``description``, the template's description of its own."""
    breaks: list[str] = []
    definitions = description.get("components", {}).get("schemas", {})
    paths = description.get("paths", {})

    status_entry = paths.get(WORKSPACE_STATUS_PATH, {}).get("get")
    if not isinstance(status_entry, Mapping):
        breaks.append(f"GET {WORKSPACE_STATUS_PATH} is not served")
    else:
        status_schema, status_definitions = _model_schema(WorkspaceStatusDocument, "validation")
        breaks.extend(
            _answer_breaks(
                status_schema,
                status_definitions,
                _described_schema(status_entry.get("responses", {}).get("200"), definitions),
                definitions,
                f"GET {WORKSPACE_STATUS_PATH} (200)",
            )
        )

    for spec in WORKSPACE_ROUTE_SPECS:
        where = f"{spec.method} {spec.path}"
        entry = paths.get(spec.path, {}).get(spec.method.lower())
        if not isinstance(entry, Mapping):
            breaks.append(f"{where} is not served")
            continue
        client_name = workspace_operation_name(spec.operation)
        if entry.get(_OPERATION_KEY) != client_name:
            breaks.append(
                f"{where}: the client looks for the operation {client_name!r}, "
                f"and the route serves {entry.get(_OPERATION_KEY)!r}"
            )
        if spec.request_model is not None:
            sent_schema, sent_definitions = _model_schema(spec.request_model, "serialization")
            taken = _described_schema(entry.get("requestBody"), definitions)
            if not taken:
                breaks.append(f"{where}: the client sends a body, and the route takes none")
            else:
                breaks.extend(_request_breaks(sent_schema, sent_definitions, taken, definitions, where))
        read_schema, read_definitions = _model_schema(spec.answer_model, "validation")
        answers = {
            status: _described_schema(response, definitions)
            for status, response in entry.get("responses", {}).items()
            if status.startswith("2")
        }
        if not answers:
            breaks.append(f"{where}: the route describes no answer")
        for status, answered in sorted(answers.items()):
            breaks.extend(_answer_breaks(read_schema, read_definitions, answered, definitions, f"{where} ({status})"))

    described_operations = _described_operations(description)
    for name in _operations_the_backend_reads_by_name_alone():
        if name not in described_operations:
            breaks.append(f"the backend reads the operation {name!r} in a workspace's status, and no route serves it")
    return breaks


# The members of the update state that are objects the front end reads member by member.
_UPDATE_STATE_OBJECT_MEMBERS: Final[tuple[str, ...]] = ("run", "schedule")


def _required_members_left_out(handed: Mapping[str, Any], answered: Mapping[str, Any], where: str) -> list[str]:
    return [
        f"{where}: the template's update read requires {name!r}, which the state the backend hands over leaves out"
        for name in answered.get("required", ())
        if name not in handed.get("properties", {})
    ]


def handed_over_update_state_omissions(description: Mapping[str, Any]) -> list[str]:
    """Every member ``description`` requires of the update read's answer that the state the backend hands the
    front end leaves out, at the top level and inside the run and the schedule."""
    definitions = description.get("components", {}).get("schemas", {})
    where = f"{READ_UPDATE.method} {READ_UPDATE.path}"
    entry = description.get("paths", {}).get(READ_UPDATE.path, {}).get(READ_UPDATE.method.lower())
    if not isinstance(entry, Mapping):
        return [f"{where} is not served"]
    answered = _described_schema(entry.get("responses", {}).get("200"), definitions)
    if not answered:
        return [f"{where}: the route describes no answer"]
    handed, handed_definitions = _model_schema(WorkspaceUpdateState, "serialization")
    omissions = _required_members_left_out(handed, answered, where)
    for member in _UPDATE_STATE_OBJECT_MEMBERS:
        omissions.extend(
            _required_members_left_out(
                _object_schema(handed.get("properties", {}).get(member), handed_definitions),
                _object_schema(answered.get("properties", {}).get(member), definitions),
                f"{where}.{member}",
            )
        )
    return omissions


def _update_read_description(
    *, also_required: Sequence[str] = (), also_required_by_member: Mapping[str, Sequence[str]] | None = None
) -> dict[str, Any]:
    """A description that serves the update read alone, answering what the backend's own model holds and, on top
    of that, requiring the members named."""
    schema = WorkspaceUpdateState.model_json_schema(by_alias=True, mode="serialization")
    definitions = dict(schema.pop("$defs", {}))
    schema["required"] = [*schema["required"], *also_required]
    for member, names in (also_required_by_member or {}).items():
        definition_name = next(
            alternative["$ref"].rsplit("/", 1)[-1]
            for alternative in schema["properties"][member]["anyOf"]
            if "$ref" in alternative
        )
        definition = definitions[definition_name]
        definitions[definition_name] = {**definition, "required": [*definition["required"], *names]}
    return {
        "paths": {
            READ_UPDATE.path: {
                READ_UPDATE.method.lower(): {
                    _OPERATION_KEY: workspace_operation_name(READ_UPDATE.operation),
                    "responses": {"200": {"content": {_JSON_MEDIA_TYPE: {"schema": schema}}}},
                }
            }
        },
        "components": {"schemas": definitions},
    }


def test_a_member_the_templates_update_read_requires_that_the_handed_over_state_lacks_is_an_omission() -> None:
    where = f"{READ_UPDATE.method} {READ_UPDATE.path}"
    left_out = "which the state the backend hands over leaves out"

    assert handed_over_update_state_omissions(_update_read_description()) == []
    assert handed_over_update_state_omissions(_update_read_description(also_required=["paused_until"])) == [
        f"{where}: the template's update read requires 'paused_until', {left_out}"
    ]
    assert handed_over_update_state_omissions(
        _update_read_description(also_required_by_member={"run": ["worker_agent_name"], "schedule": ["armed_at"]})
    ) == [
        f"{where}.run: the template's update read requires 'worker_agent_name', {left_out}",
        f"{where}.schedule: the template's update read requires 'armed_at', {left_out}",
    ]


def test_a_description_with_no_update_read_to_hold_the_handed_over_state_to_is_an_omission() -> None:
    where = f"{READ_UPDATE.method} {READ_UPDATE.path}"
    unanswered = _update_read_description()
    unanswered["paths"][READ_UPDATE.path][READ_UPDATE.method.lower()]["responses"] = {}

    assert handed_over_update_state_omissions({"paths": {}}) == [f"{where} is not served"]
    assert handed_over_update_state_omissions(unanswered) == [f"{where}: the route describes no answer"]


@pytest.mark.parametrize("missing_name", ["update.settings.write", "profile.write", "timezone.write"])
def test_an_operation_the_backend_reads_by_name_alone_is_held_to_the_templates_description(
    missing_name: str,
) -> None:
    names = ("update.settings.write", "profile.write", "timezone.write")
    served_names = [name for name in names if name != missing_name]
    description = {
        "paths": {
            f"/api/workspace/route-{idx}": {"put": {_OPERATION_KEY: name}} for idx, name in enumerate(served_names)
        }
    }

    breaks = workspace_routes_alignment_breaks(description)

    by_name_breaks = [found for found in breaks if found.startswith("the backend reads the operation")]
    assert by_name_breaks == [
        f"the backend reads the operation {missing_name!r} in a workspace's status, and no route serves it"
    ]


def _backups_description(setup_states: Sequence[str], destinations: Sequence[str]) -> dict[str, Any]:
    """A description that serves the read of a workspace's backup state alone, with these enum members."""
    return {
        "paths": {
            READ_BACKUPS.path: {
                READ_BACKUPS.method.lower(): {
                    _OPERATION_KEY: workspace_operation_name(READ_BACKUPS.operation),
                    "responses": {
                        "200": {
                            "content": {_JSON_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/BackupState"}}}
                        }
                    },
                }
            }
        },
        "components": {
            "schemas": {
                "BackupState": {
                    "type": "object",
                    "properties": {
                        "destination": {"$ref": "#/components/schemas/BackupDestinationKind"},
                        "setup": {"$ref": "#/components/schemas/BackupSetupStatus"},
                    },
                },
                "BackupSetupStatus": {
                    "type": "object",
                    "properties": {"state": {"$ref": "#/components/schemas/BackupSetupState"}},
                },
                "BackupSetupState": {"type": "string", "enum": list(setup_states)},
                "BackupDestinationKind": {"type": "string", "enum": list(destinations)},
            }
        },
    }


def _enum_breaks(description: Mapping[str, Any]) -> list[str]:
    return [found for found in workspace_routes_alignment_breaks(description) if "the client's enum" in found]


def test_a_value_the_template_may_answer_that_the_backends_enum_lacks_is_a_break() -> None:
    known_states = [str(state) for state in WorkspaceBackupSetupState]
    known_destinations = [str(destination) for destination in WorkspaceBackupDestination]
    where = f"{READ_BACKUPS.method} {READ_BACKUPS.path} (200)"

    assert _enum_breaks(_backups_description(known_states, known_destinations)) == []
    # A template that answers fewer values than the backend knows breaks nothing.
    assert _enum_breaks(_backups_description(known_states[:-1], known_destinations)) == []
    assert _enum_breaks(_backups_description([*known_states, "PAUSED"], known_destinations)) == [
        f"{where}.setup: the route may answer 'state' as 'PAUSED', which the client's enum does not have"
    ]
    assert _enum_breaks(_backups_description(known_states, [*known_destinations, "TAPE"])) == [
        f"{where}: the route may answer 'destination' as 'TAPE', which the client's enum does not have"
    ]


def test_a_value_the_template_may_answer_in_a_list_that_the_backends_enum_lacks_is_a_break() -> None:
    where = f"{READ_UPDATE.method} {READ_UPDATE.path} (200)"
    description = _update_read_description()

    assert _enum_breaks(description) == []

    description["components"]["schemas"][WorkspaceUpdateAction.__name__]["enum"].append("PAUSE")

    assert _enum_breaks(description) == [
        f"{where}: the route may answer 'allowed_actions' as 'PAUSE', which the client's enum does not have"
    ]


def _template_file_or_skip_when_the_default_branch_has_none(repo_relative_path: str) -> str:
    """A file of the template's default branch; the calling test is skipped while that branch has no such file.

    Any other failure to fetch it fails the test.
    """
    text = fetch_default_workspace_template_file(repo_relative_path)
    if text is None and is_default_workspace_template_file_absent(repo_relative_path):
        pytest.skip(f"the default branch of {DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO} has no {repo_relative_path} yet")
    assert text is not None, (
        f"Failed to fetch {DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO}:{repo_relative_path}. "
        "Check template repo reachability."
    )
    return text


@pytest.mark.release
def test_the_clients_workspace_routes_match_the_templates_description_of_them() -> None:
    description_text = fetch_default_workspace_template_file(_TEMPLATE_DESCRIPTION_PATH)
    assert description_text is not None, (
        f"Failed to fetch {DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO}:{_TEMPLATE_DESCRIPTION_PATH}. "
        "Check template repo reachability."
    )

    breaks = workspace_routes_alignment_breaks(json.loads(description_text))

    assert breaks == [], (
        "The backend's client for a workspace's routes (desktop_client/workspace_routes.py) has drifted from "
        f"{_TEMPLATE_DESCRIPTION_PATH} in {DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO}:\n" + "\n".join(breaks)
    )


@pytest.mark.release
def test_the_update_state_the_backend_hands_over_leaves_out_nothing_the_templates_update_read_requires() -> None:
    description = json.loads(_template_file_or_skip_when_the_default_branch_has_none(_TEMPLATE_DESCRIPTION_PATH))

    omissions = handed_over_update_state_omissions(description)

    assert omissions == [], (
        "The update state the backend hands the front end for a workspace on a template from before the routes "
        "(WorkspaceUpdateState in desktop_client/workspace_routes.py) leaves out members that "
        f"{_TEMPLATE_DESCRIPTION_PATH} in {DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO} requires of the update read:\n"
        + "\n".join(omissions)
    )


_FRONT_END_WORKSPACE_PLATFORM_DIR: Final[Path] = (
    Path(__file__).resolve().parents[2] / "frontend" / "src" / "platform" / "workspace"
)
_FRONT_END_TEST_SUFFIX: Final[str] = ".test.ts"
# The operation a caller names in the request it hands ``routes.call``.
_FRONT_END_OPERATION_LITERAL: Final[re.Pattern[str]] = re.compile(r'\boperation:\s*"([^"]+)"')


def front_end_operation_literals() -> dict[str, list[str]]:
    """Every operation name the front end's callers of a workspace's routes spell out, with the files it is in."""
    file_names_by_operation: dict[str, list[str]] = {}
    for source_path in sorted(_FRONT_END_WORKSPACE_PLATFORM_DIR.glob("*.ts")):
        if source_path.name.endswith(_FRONT_END_TEST_SUFFIX):
            continue
        for name in _FRONT_END_OPERATION_LITERAL.findall(source_path.read_text(encoding="utf-8")):
            file_names = file_names_by_operation.setdefault(name, [])
            if source_path.name not in file_names:
                file_names.append(source_path.name)
    return file_names_by_operation


@pytest.mark.release
def test_every_operation_the_front_end_names_is_one_the_templates_description_serves() -> None:
    description = json.loads(_template_file_or_skip_when_the_default_branch_has_none(_TEMPLATE_DESCRIPTION_PATH))
    file_names_by_operation = front_end_operation_literals()
    described_operations = _described_operations(description)

    assert file_names_by_operation, f"found no operation named under {_FRONT_END_WORKSPACE_PLATFORM_DIR}"
    unserved = {
        name: file_names for name, file_names in file_names_by_operation.items() if name not in described_operations
    }
    assert unserved == {}, (
        "The front end names operations that no route of "
        f"{_TEMPLATE_DESCRIPTION_PATH} in {DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO} serves, so it would read every "
        f"workspace as one on a template from before them: {unserved}"
    )


# What a template whose models name no such number is at: one from before the number.
_TEMPLATE_NUMBER_WHEN_UNNAMED: Final[int] = 1


def template_number(models_source: str, constant_name: str) -> int:
    """The whole number the template's API models assign to ``constant_name``; 1 for a source that names none.

    A source that assigns the name in any other form fails: read as naming none, a number raised past what this
    build knows would pass for 1.
    """
    found = re.findall(rf"^{re.escape(constant_name)}: Final\[int\] = (\d+)$", models_source, re.MULTILINE)
    assert len(found) <= 1, f"expected at most one {constant_name} in {_TEMPLATE_API_MODELS_PATH}"
    if found:
        return int(found[0])
    assert re.search(rf"^{re.escape(constant_name)}\b", models_source, re.MULTILINE) is None, (
        f"{_TEMPLATE_API_MODELS_PATH} assigns {constant_name} in a form this test does not read"
    )
    return _TEMPLATE_NUMBER_WHEN_UNNAMED


@pytest.mark.release
def test_the_template_names_no_compatibility_number_or_status_schema_above_what_this_build_knows() -> None:
    models_source = _template_file_or_skip_when_the_default_branch_has_none(_TEMPLATE_API_MODELS_PATH)

    compatibility = template_number(models_source, "WORKSPACE_COMPATIBILITY")
    status_schema = template_number(models_source, "WORKSPACE_STATUS_SCHEMA")

    assert compatibility <= SUPPORTED_WORKSPACE_COMPATIBILITY, (
        f"{DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO} is at compatibility {compatibility} and this build knows "
        f"{SUPPORTED_WORKSPACE_COMPATIBILITY}: every workspace on that template would be refused as too new"
    )
    assert status_schema <= WORKSPACE_STATUS_SCHEMA, (
        f"{DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO} answers its status in schema {status_schema} and this build reads "
        f"{WORKSPACE_STATUS_SCHEMA}: every workspace on that template would be read as too new"
    )


def digest_expression(source: str, function_name: str) -> str | None:
    """What the one-argument function ``function_name`` of ``source`` returns, with its argument named ``text``.

    None when ``source`` has no such function, or it is not a single return of an expression of its one argument.
    """
    functions = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and node.name == function_name
    ]
    if len(functions) != 1 or len(functions[0].args.args) != 1:
        return None
    statements = [
        node for node in functions[0].body if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
    ]
    if len(statements) != 1 or not isinstance(statements[0], ast.Return) or statements[0].value is None:
        return None
    argument_name = functions[0].args.args[0].arg
    expression = statements[0].value
    for node in ast.walk(expression):
        if isinstance(node, ast.Name) and node.id == argument_name:
            node.id = "text"
    return ast.unparse(expression)


def test_the_backends_digest_of_backup_credentials_is_a_sha256_of_their_text() -> None:
    backend = digest_expression(inspect.getsource(backup_env_store), backup_env_store.env_content_sha256.__name__)

    assert backend == "hashlib.sha256(text.encode('utf-8')).hexdigest()"


@pytest.mark.release
def test_the_backend_and_the_template_take_the_same_digest_of_backup_credentials() -> None:
    template_source = _template_file_or_skip_when_the_default_branch_has_none(_TEMPLATE_ENV_FILES_PATH)

    template = digest_expression(template_source, _TEMPLATE_DIGEST_FUNCTION)
    backend = digest_expression(inspect.getsource(backup_env_store), backup_env_store.env_content_sha256.__name__)

    assert template is not None, f"{_TEMPLATE_ENV_FILES_PATH} has no {_TEMPLATE_DIGEST_FUNCTION} this test can read"
    assert template == backend, (
        "The workspace's digest of its backup credentials (credentials_digest) and the backend's digest of its own "
        "copy are taken differently, so the backend would never find its copy current"
    )


@pytest.mark.release
def test_the_template_vendors_the_initial_data_contract_as_the_backend_publishes_it() -> None:
    vendored = _template_file_or_skip_when_the_default_branch_has_none(_TEMPLATE_INITIAL_DATA_CONTRACT_PATH)

    assert vendored == _INITIAL_DATA_CONTRACT_PATH.read_text(encoding="utf-8"), (
        f"{_TEMPLATE_INITIAL_DATA_CONTRACT_PATH} in {DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO} is not the file the "
        f"backend publishes ({_INITIAL_DATA_CONTRACT_PATH.name}, beside desktop_client/workspace_initial_data.py): "
        "the template's reader and the backend's builder are tested against different documents"
    )
