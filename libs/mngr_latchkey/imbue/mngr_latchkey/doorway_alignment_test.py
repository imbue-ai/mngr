"""What this plugin and the doorway (``libs/doorway``) each hold a copy of, held together.

The doorway takes the place of the gateway this plugin runs, with the same
behaviour, and is a project of its own that imports nothing from here. So each
of them carries its own copy of the gateway's extension files, of the catalog
files a machine's services are read from, of the versions of the programs a
machine runs, and of the sentences a machine refuses a secret with. They also share names
neither imports from the other: the operations a machine's doorway names, the
line of a read that carries them, the route a machine calls on a computer, and
what the name of a grant for a computer's own feature starts with.

CLEANUP: delete this file when the gateway's own copies go, which is when no
computer and no supported machine runs the gateway any more (phase 14 of
specs/web-desktop-consolidation).
"""

import json
import re
from importlib import resources
from pathlib import Path
from typing import Final

import pytest
from pydantic import ConfigDict
from pydantic import Field
from pydantic import TypeAdapter

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr_latchkey.baseline_permissions import ADDITIONAL_SERVICE_SCHEMAS
from imbue.mngr_latchkey.baseline_permissions import AGENT_BASELINE_PERMISSIONS
from imbue.mngr_latchkey.baseline_permissions import PERMISSION_REQUESTS_CHANGED_ROUTE
from imbue.mngr_latchkey.baseline_permissions import SCOPE_LATCHKEY_SELF
from imbue.mngr_latchkey.baseline_permissions import SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED
from imbue.mngr_latchkey.core import DESKTOP_GATEWAY_EXTENSION_FILENAMES
from imbue.mngr_latchkey.core import HIDDEN_BUILTIN_SERVICES
from imbue.mngr_latchkey.core import REMOTE_GATEWAY_EXTENSION_FILENAME
from imbue.mngr_latchkey.doorway_source import DEFAULT_DOORWAY_SOURCE
from imbue.mngr_latchkey.doorway_source import DOORWAY_CHANNEL_WORDS
from imbue.mngr_latchkey.doorway_source import DOORWAY_REPOSITORY_WORDS
from imbue.mngr_latchkey.file_sharing import FILE_SHARING_PERMISSION_PREFIX
from imbue.mngr_latchkey.mcp_metadata import MAX_AUTHORIZATION_SERVERS_READ
from imbue.mngr_latchkey.migrations.runner import CURRENT_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.remote._machine import DIFFERENT_MACHINE_KEY_MESSAGE
from imbue.mngr_latchkey.remote._machine import DIFFERENT_MACHINE_PASSWORD_MESSAGE
from imbue.mngr_latchkey.remote._machine import DOORWAY_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import NOTE_REPOSITORY_NOT_FOLLOWED_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_MACHINE_NEWER_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_REPOSITORY_NOT_READ_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_VERSION_NOT_LISTED_MARKER
from imbue.mngr_latchkey.remote._machine import _ANSWER_OPERATIONS
from imbue.mngr_latchkey.remote.credentials import POLICY_ROUTE_OPERATION
from imbue.mngr_latchkey.remote.credentials import _CREDENTIAL_CLEARING_OPERATION
from imbue.mngr_latchkey.remote.credentials import _CREDENTIAL_PUSH_OPERATION
from imbue.mngr_latchkey.remote.credentials import _SERVICE_DEREGISTRATION_OPERATION
from imbue.mngr_latchkey.remote.credentials import _SERVICE_REGISTRATION_OPERATION
from imbue.mngr_latchkey.remote.doorway_owner import DEVICES_ANNOUNCE_OPERATION
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_STARTED_PACKAGE_VERSION_FILE
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_UNIT_NAME
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_UPDATER_UNIT_NAME
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_UPDATE_STATE_DIRECTORY
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_UPDATE_UNFINISHED_FILE
from imbue.mngr_latchkey.remote.doorway_package import _DoorwayPackageManifest
from imbue.mngr_latchkey.remote.doorway_package import _ManifestLocalPackage
from imbue.mngr_latchkey.remote.package import CURL_SHIMS_REPO
from imbue.mngr_latchkey.remote.package import CURL_SHIMS_SHA256_BY_TRIPLE
from imbue.mngr_latchkey.remote.package import CURL_SHIMS_TRIPLE_BY_UNAME_PATTERN
from imbue.mngr_latchkey.remote.package import CURL_SHIMS_VERSION
from imbue.mngr_latchkey.remote.package import DOORWAY_PACKAGE_NAME
from imbue.mngr_latchkey.remote.package import LATCHKEY_VERSION
from imbue.mngr_latchkey.remote.package import NODE_MAJOR_VERSION
from imbue.mngr_latchkey.remote.provisioning import doorway_install_command
from imbue.mngr_latchkey.remote_execution import REMOTE_EXECUTION_PERMISSION_PREFIX
from imbue.mngr_latchkey.service_plugins import KNOWN_SERVICE_PLUGINS

_DOORWAY_DIR: Final[Path] = Path(__file__).resolve().parents[3] / "doorway"
# Each catalog file the doorway carries a copy of, by the package this plugin reads its own from.
_CATALOG_FILE_PACKAGE_BY_FILENAME: Final[dict[str, str]] = {
    "services.json": "imbue.mngr_latchkey.extensions",
    "additional_services.json": "imbue.mngr_latchkey",
    "workspace_permissions.json": "imbue.mngr_latchkey.extensions",
}
_EXTENSION_FILENAMES: Final[tuple[str, ...]] = tuple(
    sorted(
        (
            *(name for name in DESKTOP_GATEWAY_EXTENSION_FILENAMES if name.endswith(".mjs")),
            REMOTE_GATEWAY_EXTENSION_FILENAME,
        )
    )
)


class _NodeBuild(FrozenModel):
    """One build of Node.js the doorway's package can carry."""

    platform: str = Field(description="The platform the build is for, as nodejs.org names it.")
    sha256: str = Field(description="The digest the download is checked against.")


class _NodePins(FrozenModel):
    """The Node.js the doorway's package carries."""

    version: str = Field(description="The exact version.")
    builds: tuple[_NodeBuild, ...] = Field(description="The builds of that version.")


class _CurlShimsBuild(FrozenModel):
    """One build of the curl programs a machine runs."""

    uname_pattern: str = Field(description="The ``uname -m`` values the build is for, as ``case`` alternatives.")
    triple: str = Field(description="The target triple the build is named by.")
    sha256: str = Field(description="The digest the download is checked against.")


class _CurlShimsPins(FrozenModel):
    """The curl programs the doorway's package carries."""

    repository: str = Field(description="The repository the release is in.")
    version: str = Field(description="The release.")
    builds: tuple[_CurlShimsBuild, ...] = Field(description="The builds of the release.")


class _PluginPin(FrozenModel):
    """One latchkey plugin the doorway's package carries."""

    name: str = Field(description="The plugin's directory name.")
    repository: str = Field(description="The repository it is fetched from.")
    commit: str = Field(description="The commit it is installed at.")


class _DoorwayPins(FrozenModel):
    """What the doorway's package pins (``libs/doorway/package/pins.json``)."""

    model_config = ConfigDict(extra="forbid")

    node: _NodePins = Field(description="The Node.js the doorway runs on.")
    curl_shims: _CurlShimsPins = Field(description="The curl programs.")
    plugins: tuple[_PluginPin, ...] = Field(description="The plugins.")


class _DoorwayPluginService(FrozenModel):
    """One service a latchkey plugin adds, as the doorway's catalog reads it."""

    service_name: str = Field(description="The latchkey service name.")
    display_name: str = Field(description="The label of the service.")
    api_domains: tuple[str, ...] = Field(description="The hosts the service's API lives on.")


class _DoorwayServicePlugin(FrozenModel):
    """One latchkey plugin and the services it adds (``libs/doorway/src/data/service_plugins.json``)."""

    name: str = Field(description="The plugin's directory name.")
    services: tuple[_DoorwayPluginService, ...] = Field(description="The services the plugin adds.")


def _doorway_pins() -> _DoorwayPins:
    return _DoorwayPins.model_validate_json((_DOORWAY_DIR / "package" / "pins.json").read_text())


def _doorway_string_list(relative_path: str, constant_name: str) -> list[str]:
    """The strings of the ``[...] as const`` list the doorway's source at ``relative_path`` declares as ``constant_name``."""
    source = (_DOORWAY_DIR / "src" / relative_path).read_text(encoding="utf-8")
    declaration = re.search(rf"const {constant_name} = \[(.*?)\] as const;", source, flags=re.DOTALL)
    assert declaration is not None, f"libs/doorway/src/{relative_path} no longer declares {constant_name} as a list"
    return re.findall(r"'([^']*)'", declaration.group(1))


def test_the_doorway_carries_every_extension_file_of_the_gateway() -> None:
    doorway_extension_filenames = sorted(path.name for path in (_DOORWAY_DIR / "src" / "extensions").glob("*.mjs"))

    assert doorway_extension_filenames == list(_EXTENSION_FILENAMES)


@pytest.mark.parametrize("filename", _EXTENSION_FILENAMES)
def test_the_doorways_copy_of_an_extension_file_is_the_gateways(filename: str) -> None:
    """A change to an extension is made to both copies, so that both gateways behave alike."""
    doorway_copy = (_DOORWAY_DIR / "src" / "extensions" / filename).read_bytes()
    gateway_copy = resources.files("imbue.mngr_latchkey.extensions").joinpath(filename).read_bytes()

    assert doorway_copy == gateway_copy, (
        f"libs/doorway/src/extensions/{filename} and "
        f"libs/mngr_latchkey/imbue/mngr_latchkey/extensions/{filename} differ: copy the change to the other"
    )


@pytest.mark.parametrize("filename", sorted(_CATALOG_FILE_PACKAGE_BY_FILENAME))
def test_the_doorways_copy_of_a_catalog_file_is_this_plugins(filename: str) -> None:
    """A machine's catalog names the same services, scopes and permissions whichever of the two answers it."""
    doorway_copy = (_DOORWAY_DIR / "src" / "data" / filename).read_bytes()
    plugin_copy = resources.files(_CATALOG_FILE_PACKAGE_BY_FILENAME[filename]).joinpath(filename).read_bytes()

    assert doorway_copy == plugin_copy, (
        f"libs/doorway/src/data/{filename} differs from this plugin's {filename}: copy the change to the other"
    )


def test_the_doorway_knows_the_services_each_pinned_plugin_adds() -> None:
    """A plugin's service is offered, and its grants are given a scope, the same way by both."""
    doorway_plugins = TypeAdapter(tuple[_DoorwayServicePlugin, ...]).validate_json(
        (_DOORWAY_DIR / "src" / "data" / "service_plugins.json").read_text(encoding="utf-8")
    )

    assert [
        (
            plugin.name,
            [(service.service_name, service.display_name, service.api_domains) for service in plugin.services],
        )
        for plugin in doorway_plugins
    ] == [
        (
            plugin.name,
            [(service.service_name, service.display_name, service.api_domains) for service in plugin.services],
        )
        for plugin in KNOWN_SERVICE_PLUGINS
    ]


def test_the_doorway_seeds_a_machine_from_the_baseline_this_plugin_seeds_a_host_with() -> None:
    """A machine's doorway seeds and reconciles its own policy, from the baseline a desktop gives every other host.

    The doorway overlays the additional services' schemas itself, from its copy
    of the file they are read from, so its copy of the baseline is held without them.
    """
    doorway_baseline = json.loads(
        (_DOORWAY_DIR / "src" / "data" / "agent_baseline_permissions.json").read_text(encoding="utf-8")
    )
    source = (_DOORWAY_DIR / "src" / "policy" / "baseline.ts").read_text(encoding="utf-8")

    assert doorway_baseline == {
        "rules": [dict(rule) for rule in AGENT_BASELINE_PERMISSIONS.rules],
        "schemas": {
            name: schema
            for name, schema in AGENT_BASELINE_PERMISSIONS.schemas.items()
            if name not in ADDITIONAL_SERVICE_SCHEMAS
        },
    }
    assert f"export const GATEWAY_SELF_SCOPE = '{SCOPE_LATCHKEY_SELF}';" in source
    assert f"export const AGENT_LIST_SCOPE = '{SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED}';" in source


def test_the_doorway_writes_a_machines_config_and_policy_as_this_plugin_does() -> None:
    """A config the doorway writes hides the services this plugin hides, and a policy it writes on a computer is in the format this plugin reads."""
    config_source = (_DOORWAY_DIR / "src" / "policy" / "latchkeyConfig.ts").read_text(encoding="utf-8")
    policy_source = (_DOORWAY_DIR / "src" / "policy" / "policyFile.ts").read_text(encoding="utf-8")
    hidden_literal = ", ".join(f"'{service}'" for service in HIDDEN_BUILTIN_SERVICES)

    assert f"const HIDDEN_BUILTIN_SERVICES = [{hidden_literal}] as const;" in config_source
    assert f"export const DESKTOP_POLICY_FORMAT_VERSION = {CURRENT_PERMISSIONS_FORMAT_VERSION};" in policy_source


def test_a_machine_runs_the_same_programs_whichever_package_it_runs() -> None:
    """The doorway's package carries the Node.js major and the curl programs the gateway's package has a machine download."""
    pins = _doorway_pins()

    assert pins.node.version.split(".")[0] == NODE_MAJOR_VERSION
    assert pins.curl_shims.repository == CURL_SHIMS_REPO
    assert pins.curl_shims.version == CURL_SHIMS_VERSION
    assert tuple((build.uname_pattern, build.triple) for build in pins.curl_shims.builds) == (
        CURL_SHIMS_TRIPLE_BY_UNAME_PATTERN
    )
    assert {build.triple: build.sha256 for build in pins.curl_shims.builds} == dict(CURL_SHIMS_SHA256_BY_TRIPLE)


def test_the_doorway_is_built_against_the_latchkey_the_gateways_package_installs() -> None:
    """The doorway's package carries the latchkey the doorway is built against, which is the one a machine of either generation runs."""
    doorway_dependencies = json.loads((_DOORWAY_DIR / "package.json").read_text(encoding="utf-8"))["dependencies"]

    assert doorway_dependencies["latchkey"] == LATCHKEY_VERSION


def test_a_machine_has_the_same_plugins_whichever_package_it_runs() -> None:
    """Every machine has the plugins every other has, and the user's computer the same ones."""
    doorway_plugins = [(plugin.name, plugin.repository, plugin.commit) for plugin in _doorway_pins().plugins]

    assert doorway_plugins == [(plugin.name, plugin.repository, plugin.commit) for plugin in KNOWN_SERVICE_PLUGINS]


def test_the_doorways_package_is_the_one_this_plugin_expects() -> None:
    """The gateway's bootstrap purges the doorway's package by name, and a pass runs the doorway's installer on its generation."""
    builder = (_DOORWAY_DIR / "package" / "build.mjs").read_text(encoding="utf-8")

    assert f"const PACKAGE_NAME = '{DOORWAY_PACKAGE_NAME}';" in builder
    assert f"const MACHINE_GENERATION = {DOORWAY_MACHINE_GENERATION};" in builder


def test_a_doorway_that_is_not_running_is_described_from_the_paths_its_package_uses() -> None:
    """A command that finds the doorway down reads its unit, its updater's unit and state, and its started-version record."""
    builder = (_DOORWAY_DIR / "package" / "build.mjs").read_text(encoding="utf-8")
    postinst = (_DOORWAY_DIR / "package" / "tree" / "DEBIAN" / "postinst").read_text(encoding="utf-8")
    install_dir = re.search(r"^const INSTALL_DIR = '([^']+)';$", builder, flags=re.MULTILINE)
    state_dir = re.search(r"^const STATE_DIR = '([^']+)';$", builder, flags=re.MULTILINE)
    assert install_dir is not None and state_dir is not None, (
        "build.mjs no longer names its directories as this test reads them"
    )

    assert (
        _DOORWAY_DIR / "package" / "tree" / "etc" / "systemd" / "system" / f"{DOORWAY_UNIT_NAME}.service"
    ).is_file()
    assert "update_state_dir: `${STATE_DIR}/update`," in builder
    assert DOORWAY_UPDATE_STATE_DIRECTORY == Path(state_dir.group(1)) / "update"
    updater = (_DOORWAY_DIR / "package" / "tree" / "usr" / "lib" / "imbue-doorway" / "libexec" / "update").read_text(
        encoding="utf-8"
    )
    units = _DOORWAY_DIR / "package" / "tree" / "etc" / "systemd" / "system"
    assert (units / f"{DOORWAY_UPDATER_UNIT_NAME}.service").is_file()
    assert f'DW_UNFINISHED_FILE="$DW_UPDATE_STATE_DIR/{DOORWAY_UPDATE_UNFINISHED_FILE.name}"' in updater
    assert DOORWAY_STARTED_PACKAGE_VERSION_FILE.parent == Path(install_dir.group(1))
    assert f'_dw_started_stamp="$DW_INSTALL_DIR/{DOORWAY_STARTED_PACKAGE_VERSION_FILE.name}"' in postinst


def test_the_doorways_build_writes_every_field_this_plugin_reads_of_its_manifest() -> None:
    """A pass loads the manifest before it runs the installer, and a field it requires and does not find fails the pass."""
    builder = (_DOORWAY_DIR / "package" / "build.mjs").read_text(encoding="utf-8")
    manifest_literal = builder[builder.index("const manifest = {") :].split("};", 1)[0]

    written_fields = set(re.findall(r"^\s+(\w+):", manifest_literal, flags=re.MULTILINE))
    local_package_literal = re.search(r"localPackages\[architecture\] = \{([^}]*)\};", builder)

    assert written_fields >= set(_DoorwayPackageManifest.model_fields)
    assert local_package_literal is not None, (
        "build.mjs no longer writes a local package's entry as this test reads it"
    )
    assert set(re.findall(r"\w+", local_package_literal.group(1))) >= set(_ManifestLocalPackage.model_fields)


def test_the_doorways_installer_reads_every_variable_a_pass_sets() -> None:
    """A pass sends the installer after lines that set its variables, and one the installer does not read arrives as nothing."""
    installer = (_DOORWAY_DIR / "package" / "install.sh.template").read_text(encoding="utf-8")

    set_variables = re.findall(
        r"^(\w+)=", doorway_install_command("", DEFAULT_DOORWAY_SOURCE, None, None), flags=re.MULTILINE
    )

    assert set_variables == [
        "_dw_repository",
        "_dw_channel",
        "_dw_local_package",
        "_dw_local_package_version",
        "_dw_version",
    ]
    for variable in set_variables:
        assert re.search(rf"\$\{{?{variable}\b", installer) is not None


def test_the_doorways_installer_takes_every_repository_and_channel_a_pass_names() -> None:
    """The installer refuses a word it does not know, so a repository or a channel only this plugin knew would fail on a machine."""
    installer = (_DOORWAY_DIR / "package" / "install.sh.template").read_text(encoding="utf-8")

    repository_words = re.findall(r"^  (\w+)\)\n    _dw_repository_url=", installer, flags=re.MULTILINE)
    channel_words = re.findall(r'^case "\$_dw_channel" in\n  ([a-z|]+)\) ;;$', installer, flags=re.MULTILINE)

    assert sorted(repository_words) == sorted(DOORWAY_REPOSITORY_WORDS)
    assert [sorted(words.split("|")) for words in channel_words] == [sorted(DOORWAY_CHANNEL_WORDS)]


def test_the_doorways_installer_says_each_thing_a_pass_reads_with_the_line_the_pass_reads() -> None:
    """A pass leaves a newer machine alone, tries again where the repository was not read, and warns of one not followed."""
    builder = (_DOORWAY_DIR / "package" / "build.mjs").read_text(encoding="utf-8")

    assert f"outcome_machine_newer: '{OUTCOME_MACHINE_NEWER_MARKER}'," in builder
    assert f"outcome_repository_not_read: '{OUTCOME_REPOSITORY_NOT_READ_MARKER}'," in builder
    assert f"outcome_version_not_listed: '{OUTCOME_VERSION_NOT_LISTED_MARKER}'," in builder
    assert f"note_repository_not_followed: '{NOTE_REPOSITORY_NOT_FOLLOWED_MARKER}'," in builder


@pytest.mark.parametrize("sentence", [DIFFERENT_MACHINE_KEY_MESSAGE, DIFFERENT_MACHINE_PASSWORD_MESSAGE])
def test_the_doorway_refuses_another_secret_with_the_gateways_sentence(sentence: str) -> None:
    """The app shows the sentence as it is, so a machine words it one way whichever software it runs."""
    vectors = json.loads((_DOORWAY_DIR / "tests" / "vectors" / "documents.json").read_text(encoding="utf-8"))
    explanations = [line for case in vectors["cases"] for line in case["explanation"]]

    assert f"Error: {sentence}" in explanations


@pytest.mark.parametrize(
    "operation_name",
    [
        _CREDENTIAL_PUSH_OPERATION,
        _CREDENTIAL_CLEARING_OPERATION,
        _SERVICE_REGISTRATION_OPERATION,
        _SERVICE_DEREGISTRATION_OPERATION,
        POLICY_ROUTE_OPERATION,
        DEVICES_ANNOUNCE_OPERATION,
    ],
)
def test_the_doorway_names_each_operation_this_plugin_looks_for(operation_name: str) -> None:
    """A push is refused, and a computer's policy is its own, by a name the machine's doorway lists: one it never lists stops nothing."""
    assert operation_name in _doorway_string_list("operations/types.ts", "OPERATION_NAMES")


def test_the_doorway_lists_its_operations_on_the_line_this_plugin_reads_them_from() -> None:
    read_state_source = (_DOORWAY_DIR / "src" / "documents" / "readState.ts").read_text(encoding="utf-8")

    assert f"formatAnswer('{_ANSWER_OPERATIONS}', JSON.stringify(context.operationNames))" in read_state_source


def test_a_machine_signals_a_computer_on_the_route_the_computers_policy_allows() -> None:
    """The doorway calls the route on each connected computer's gateway, which admits only what that computer's policy names."""
    types_source = (_DOORWAY_DIR / "src" / "operations" / "types.ts").read_text(encoding="utf-8")

    assert f"export const REQUESTS_CHANGED_PATH = '{PERMISSION_REQUESTS_CHANGED_ROUTE}';" in types_source


def test_the_doorway_asks_as_many_of_an_mcp_servers_authorization_servers_as_this_plugin_does() -> None:
    """A sign-in that matches a server further down the list would verify on one side and not on the other."""
    metadata_source = (_DOORWAY_DIR / "src" / "policy" / "mcpMetadata.ts").read_text(encoding="utf-8")

    assert f"export const MAX_AUTHORIZATION_SERVERS_READ = {MAX_AUTHORIZATION_SERVERS_READ};" in metadata_source


@pytest.mark.parametrize("prefix", [FILE_SHARING_PERMISSION_PREFIX, REMOTE_EXECUTION_PERMISSION_PREFIX])
def test_the_doorway_takes_a_grant_for_a_computers_own_feature_by_the_prefix_this_plugin_names_it_with(
    prefix: str,
) -> None:
    """A machine's doorway moves these grants out of its policy and a computer takes them over, each by the name's start."""
    assert prefix in _doorway_string_list("policy/ownPermissions.ts", "OWN_PERMISSION_NAME_PREFIXES")
