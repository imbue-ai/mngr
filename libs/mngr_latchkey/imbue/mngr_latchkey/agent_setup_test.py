"""Unit tests for :mod:`imbue.mngr_latchkey.agent_setup`.

These cover the per-agent latchkey setup helpers without spawning a real
``latchkey gateway`` subprocess. ``Latchkey.start_gateway`` and
the JWT-mint / password-derivation methods are stubbed via a fake
subclass so we can drive the various success / failure permutations
deterministically.
"""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Final

import pytest
from pydantic import JsonValue

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import OUTER_HOST_HOSTNAME_IN_CONTAINER
from imbue.mngr_latchkey.agent_setup import AgentLatchkeySetup
from imbue.mngr_latchkey.agent_setup import ENV_LATCHKEY_DISABLE_COUNTING
from imbue.mngr_latchkey.agent_setup import ENV_LATCHKEY_GATEWAY
from imbue.mngr_latchkey.agent_setup import ENV_LATCHKEY_GATEWAY_PASSWORD
from imbue.mngr_latchkey.agent_setup import ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE
from imbue.mngr_latchkey.agent_setup import LatchkeyGatewayLocation
from imbue.mngr_latchkey.agent_setup import SECRET_LATCHKEY_ENV_VAR_NAMES
from imbue.mngr_latchkey.agent_setup import _build_allowed_agent_anyof_entry
from imbue.mngr_latchkey.agent_setup import _extract_agent_id_from_anyof_entry
from imbue.mngr_latchkey.agent_setup import finalize_host_permissions
from imbue.mngr_latchkey.agent_setup import list_registered_agent_ids_for_host
from imbue.mngr_latchkey.agent_setup import maybe_recover_host_permissions_for_agent
from imbue.mngr_latchkey.agent_setup import prepare_agent_latchkey
from imbue.mngr_latchkey.agent_setup import reconcile_baseline_permissions
from imbue.mngr_latchkey.agent_setup import register_agent_for_host
from imbue.mngr_latchkey.agent_setup import set_registered_agents_for_host
from imbue.mngr_latchkey.baseline_permissions import ADDITIONAL_SERVICE_SCHEMAS
from imbue.mngr_latchkey.baseline_permissions import AGENT_BASELINE_PERMISSIONS
from imbue.mngr_latchkey.baseline_permissions import PERM_PERMISSION_REQUESTS_CHANGED
from imbue.mngr_latchkey.baseline_permissions import SCOPE_LATCHKEY_SELF
from imbue.mngr_latchkey.core import AGENT_SIDE_LATCHKEY_PORT
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.core import LatchkeyJwtMintError
from imbue.mngr_latchkey.migrations.runner import CURRENT_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.primitives import PermissionsFormatVersion
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import opaque_permissions_dir
from imbue.mngr_latchkey.store import permissions_format_version_path
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import read_permissions_format_version
from imbue.mngr_latchkey.store import save_permissions
from imbue.mngr_latchkey.store import write_permissions_format_version
from imbue.mngr_latchkey.testing import FakeLatchkey
from imbue.mngr_latchkey.testing import make_full_fake_latchkey


def _full_fake(tmp_path: Path) -> FakeLatchkey:
    return make_full_fake_latchkey(tmp_path)


def test_secret_latchkey_env_var_names_are_exactly_password_and_jwt() -> None:
    """The secret-name set names the two credential-bearing wiring vars and nothing else.

    Callers that render a command carrying the latchkey wiring as ``--host-env
    NAME=VALUE`` flags mask exactly these values before logging; the gateway URLs
    and the disable-counting flag are not secret and must stay out of the set.
    """
    assert SECRET_LATCHKEY_ENV_VAR_NAMES == frozenset(
        {ENV_LATCHKEY_GATEWAY_PASSWORD, ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE}
    )
    assert ENV_LATCHKEY_GATEWAY not in SECRET_LATCHKEY_ENV_VAR_NAMES
    assert ENV_LATCHKEY_DISABLE_COUNTING not in SECRET_LATCHKEY_ENV_VAR_NAMES


# prepare_agent_latchkey


def test_prepare_no_latchkey_tunneled_returns_constant_url(tmp_path: Path) -> None:
    """``latchkey=None`` with ``is_tunneled=True`` still injects the constant URL.

    The constant agent-side URL is meaningful even without a configured
    latchkey wrapper -- tests and non-password-protected gateways can
    still receive traffic at that URL.
    """
    setup = prepare_agent_latchkey(None, is_tunneled=True)
    assert setup.env[ENV_LATCHKEY_GATEWAY] == f"http://127.0.0.1:{AGENT_SIDE_LATCHKEY_PORT}"
    assert set(setup.env) == {ENV_LATCHKEY_GATEWAY, ENV_LATCHKEY_DISABLE_COUNTING}
    assert setup.env[ENV_LATCHKEY_DISABLE_COUNTING] == "1"
    assert ENV_LATCHKEY_GATEWAY_PASSWORD not in setup.env
    assert ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE not in setup.env
    assert setup.opaque_permissions_path is None


def test_prepare_no_latchkey_on_host_returns_empty(tmp_path: Path) -> None:
    """``latchkey=None`` with ``is_tunneled=False`` cannot produce a URL.

    On-host agents need the gateway's live port; without a Latchkey
    wrapper there is nothing to query.
    """
    setup = prepare_agent_latchkey(None, is_tunneled=False)
    assert setup.env == {}
    assert setup.opaque_permissions_path is None


def test_prepare_full_wiring_tunneled(tmp_path: Path) -> None:
    fake = _full_fake(tmp_path)
    setup = prepare_agent_latchkey(fake, is_tunneled=True)
    assert setup.env[ENV_LATCHKEY_GATEWAY] == f"http://127.0.0.1:{AGENT_SIDE_LATCHKEY_PORT}"
    assert "LATCHKEY_GATEWAY_SECONDARY" not in setup.env
    assert setup.env[ENV_LATCHKEY_GATEWAY_PASSWORD] == "hunter2"
    assert setup.env[ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE] == "header.payload.signature"
    assert setup.env[ENV_LATCHKEY_DISABLE_COUNTING] == "1"
    assert setup.opaque_permissions_path is not None
    assert setup.opaque_permissions_path.parent == opaque_permissions_dir(fake.plugin_data_dir)
    on_disk = json.loads(setup.opaque_permissions_path.read_text())
    # Three rules now ship in the baseline:
    #
    # 0. ``minds-api-proxy-report`` (first): a POST to the per-agent
    #    ``/report`` path is allowed for ANY agent, with no per-agent
    #    registration. It must come before the unauthorized gate because
    #    detent stops at the first matching scope.
    # 1. ``minds-api-proxy-unauthorized``: scope matches any
    #    ``/minds-api-proxy/api/v1/agents/<id>/...`` request whose <id>
    #    is NOT in the allowed list (encoded as ``not + anyOf`` on the
    #    path schema; initially empty -- no agent allowed). Detent
    #    stops at the first matching scope, and the empty permission
    #    list rejects the request immediately.
    # 2. ``latchkey-self`` (after): the gateway-self endpoints every
    #    agent needs, plus a generic ``minds-api-proxy`` permission
    #    for any path under the proxy's ``/agents/<id>/`` subtree.
    #    Authorized agents (those past Rule 1's ``not + anyOf``) hit
    #    this rule and are let through by the generic permission.
    assert on_disk["rules"] == [
        {"minds-api-proxy-report": ["minds-api-proxy-report-allow"]},
        {"minds-api-proxy-per-agent-unauthorized": []},
        {
            "latchkey-self": [
                "latchkey-self-create-permission-request",
                "latchkey-self-delete-permission-request",
                "latchkey-self-read-self-permissions",
                "latchkey-self-read-available-permissions",
                "latchkey-self-read-devices",
                "minds-api-proxy-per-agent",
                "minds-api-schema-read",
                "minds-app-version-read",
                "minds-api-timezone-read",
            ],
        },
    ]
    schemas = on_disk["schemas"]
    # The additional (custom) services' schemas are inlined, so granting one of
    # their scopes later is a plain rule write against a file that defines it.
    assert schemas["claude-ai"] == ADDITIONAL_SERVICE_SCHEMAS["claude-ai"]
    # The report scope + permission both pin to a POST on the per-agent
    # ``/report`` path, so any agent's bug-report escalation is let through
    # without registration while every other agent-scoped path still falls
    # to the unauthorized gate.
    report_scope = schemas["minds-api-proxy-report"]["properties"]
    assert report_scope["domain"] == {"const": "latchkey-self.invalid"}
    assert report_scope["method"] == {"const": "POST"}
    assert report_scope["path"] == {
        "type": "string",
        "pattern": r"^/minds-api-proxy/api/v1/agents/[^/]+/report$",
    }
    report_perm = schemas["minds-api-proxy-report-allow"]["properties"]
    assert report_perm["method"] == {"const": "POST"}
    assert report_perm["path"] == {
        "type": "string",
        "pattern": r"^/minds-api-proxy/api/v1/agents/[^/]+/report$",
    }
    # The minds-api-proxy-unauthorized scope:
    #   * ``domain`` constrained to the gateway-self host,
    #   * ``path`` must match the proxy-prefix pattern AND not match
    #     any agent-id pattern in the (initially empty) ``anyOf`` list.
    unauthorized_scope = schemas["minds-api-proxy-per-agent-unauthorized"]["properties"]
    assert unauthorized_scope["domain"] == {"const": "latchkey-self.invalid"}
    assert unauthorized_scope["path"]["type"] == "string"
    assert unauthorized_scope["path"]["pattern"] == r"^/minds-api-proxy/api/v1/agents/[^/]+(/.*)?$"
    assert unauthorized_scope["path"]["not"] == {"anyOf": []}
    # And the second rule references a generic ``minds-api-proxy``
    # permission whose path matches any ``/agents/<any>/`` request.
    minds_proxy_perm = schemas["minds-api-proxy-per-agent"]["properties"]
    assert minds_proxy_perm["path"]["type"] == "string"
    assert minds_proxy_perm["path"]["pattern"] == r"^/minds-api-proxy/api/v1/agents/[^/]+(/.*)?$"
    # And the gateway-self baseline rule's schemas are unchanged.
    assert schemas["latchkey-self"]["properties"]["domain"] == {"const": "latchkey-self.invalid"}
    assert schemas["latchkey-self-create-permission-request"]["properties"] == {
        "method": {"const": "POST"},
        "path": {"const": "/permission-requests"},
    }
    # Withdrawing a request is by id, so the path is a pattern over the ids the
    # extension accepts rather than a ``const``.
    assert schemas["latchkey-self-delete-permission-request"]["properties"] == {
        "method": {"const": "DELETE"},
        "path": {"type": "string", "pattern": r"^/permission-requests/[A-Za-z0-9._-]+$"},
    }
    assert schemas["latchkey-self-read-self-permissions"]["properties"] == {
        "method": {"const": "GET"},
        "path": {"const": "/permissions/self"},
    }
    # The available-catalog permission uses a path pattern so the agent
    # can read any service's entry; it must not be a ``const`` (which
    # would pin it to one service).
    available_path_schema = schemas["latchkey-self-read-available-permissions"]["properties"]["path"]
    assert available_path_schema == {
        "type": "string",
        "pattern": r"^/permissions/available/[a-z0-9][a-z0-9_-]*$",
    }
    # Every agent may read the (non-agent-scoped) API schema document by default:
    # a GET pinned to the proxy's inbound /api/schema path. It rides the
    # domain-only latchkey-self scope (above), so no per-agent registration is
    # needed -- a brand-new workspace can fetch it immediately.
    assert schemas["minds-api-schema-read"]["properties"] == {
        "method": {"const": "GET"},
        "path": {"const": "/minds-api-proxy/api/schema"},
    }
    # Likewise the app's version, which a workspace's update-self flow reads
    # unattended to cap how far it may upgrade. Pinned to the exact route so the
    # baseline grant cannot reach the rest of ``/api/v1`` -- nor whatever app
    # state a later route hangs off ``/app``.
    assert schemas["minds-app-version-read"]["properties"] == {
        "method": {"const": "GET"},
        "path": {"const": "/minds-api-proxy/api/v1/app/version"},
    }
    # ... and the (non-agent-scoped) host timezone: a GET pinned to the proxy's
    # inbound /api/v1/timezone path, so a workspace scheduler can always resolve
    # the user's local time.
    assert schemas["minds-api-timezone-read"]["properties"] == {
        "method": {"const": "GET"},
        "path": {"const": "/minds-api-proxy/api/v1/timezone"},
    }


def test_prepare_vps_gateway_omits_workspace_permissions_override(tmp_path: Path) -> None:
    fake = _full_fake(tmp_path)
    setup = prepare_agent_latchkey(
        fake,
        is_tunneled=True,
        gateway_location=LatchkeyGatewayLocation.VPS,
    )

    # The VPS gateway listens on the outer host's docker bridge, which the
    # container reaches by docker's conventional name for its host; a desktop
    # workspace keeps the loopback URL its reverse tunnel serves.
    assert setup.env[ENV_LATCHKEY_GATEWAY] == f"http://{OUTER_HOST_HOSTNAME_IN_CONTAINER}:{AGENT_SIDE_LATCHKEY_PORT}"
    assert setup.env[ENV_LATCHKEY_GATEWAY_PASSWORD] == "hunter2"
    assert ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE not in setup.env
    assert setup.opaque_permissions_path is not None
    assert setup.opaque_permissions_path.exists()


def test_prepare_vps_gateway_rejects_on_host_mode(tmp_path: Path) -> None:
    fake = _full_fake(tmp_path)
    with pytest.raises(LatchkeyError, match="requires a tunneled host"):
        prepare_agent_latchkey(
            fake,
            is_tunneled=False,
            gateway_location=LatchkeyGatewayLocation.VPS,
        )


def test_prepare_full_wiring_on_host_uses_live_port(tmp_path: Path) -> None:
    """On-host (DEV) agents get the gateway's live host:port pair."""
    fake = _full_fake(tmp_path)
    with ConcurrencyGroup(name="test-on-host-prepare") as cg:
        setup = prepare_agent_latchkey(fake, is_tunneled=False, concurrency_group=cg)
    assert setup.env[ENV_LATCHKEY_GATEWAY] == "http://127.0.0.1:55555"
    assert "LATCHKEY_GATEWAY_SECONDARY" not in setup.env
    assert setup.env[ENV_LATCHKEY_GATEWAY_PASSWORD] == "hunter2"
    assert setup.env[ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE] == "header.payload.signature"


def test_prepare_on_host_without_concurrency_group_raises(tmp_path: Path) -> None:
    """is_tunneled=False with a real Latchkey requires a concurrency_group to own the gateway."""
    fake = _full_fake(tmp_path)
    with pytest.raises(LatchkeyError):
        prepare_agent_latchkey(fake, is_tunneled=False)


def test_prepare_on_host_gateway_start_failure_propagates(tmp_path: Path) -> None:
    """Gateway-start failures bubble up to the caller; the helper does not swallow them."""
    fake = FakeLatchkey(latchkey_directory=tmp_path)
    fake.configure(
        gateway_error=LatchkeyError("boom"),
        password="hunter2",
        jwt="header.payload.signature",
    )
    with ConcurrencyGroup(name="test-prepare-failure") as cg:
        with pytest.raises(LatchkeyError):
            prepare_agent_latchkey(fake, is_tunneled=False, concurrency_group=cg)


def test_prepare_password_derivation_failure_propagates(tmp_path: Path) -> None:
    """Password-derivation failures bubble up to the caller."""
    fake = FakeLatchkey(latchkey_directory=tmp_path)
    fake.configure(
        gateway_url="http://127.0.0.1:55555",
        password_error=LatchkeyJwtMintError("nope"),
        jwt="header.payload.signature",
    )
    with pytest.raises(LatchkeyJwtMintError):
        prepare_agent_latchkey(fake, is_tunneled=True)


def test_prepare_jwt_mint_failure_propagates(tmp_path: Path) -> None:
    """JWT-mint failures bubble up to the caller.

    The opaque permissions file may or may not have been materialized
    at the point the exception fires; we don't make any guarantee
    about cleanup -- the caller can either retry the whole prepare
    (which writes a fresh opaque path) or accept the orphan file. The
    files are tiny and live under the user's own latchkey directory,
    so leaking one occasionally is not a concern.
    """
    fake = FakeLatchkey(latchkey_directory=tmp_path)
    fake.configure(
        gateway_url="http://127.0.0.1:55555",
        password="hunter2",
        jwt_error=LatchkeyJwtMintError("nope"),
    )
    with pytest.raises(LatchkeyJwtMintError):
        prepare_agent_latchkey(fake, is_tunneled=True)


# finalize_host_permissions


def test_finalize_links_opaque_to_canonical(tmp_path: Path) -> None:
    fake = _full_fake(tmp_path)
    setup = prepare_agent_latchkey(fake, is_tunneled=True)
    assert setup.opaque_permissions_path is not None
    host_id = HostId()

    finalize_host_permissions(fake, setup.opaque_permissions_path, host_id)

    # The opaque path is now a symlink pointing at the canonical host path.
    canonical = permissions_path_for_host(fake.plugin_data_dir, host_id)
    assert canonical.is_file()
    assert setup.opaque_permissions_path.is_symlink()
    assert setup.opaque_permissions_path.resolve() == canonical.resolve()


def test_finalize_with_none_path_is_a_noop(tmp_path: Path) -> None:
    """``opaque_permissions_path=None`` is what ``prepare_agent_latchkey`` returns on JWT-mint failure."""
    fake = _full_fake(tmp_path)
    finalize_host_permissions(fake, None, HostId())
    assert not (fake.plugin_data_dir / "hosts").exists()


def test_finalize_propagates_link_errors(tmp_path: Path) -> None:
    """Linking failures bubble up to the caller; the helper does not swallow them.

    Callers (e.g. minds) decide whether to fail agent creation or just
    surface a warning; the plugin's job is just to report what happened.
    """
    fake = _full_fake(tmp_path)
    # Pass an opaque path the helper cannot operate on (it doesn't
    # exist), forcing ``link_opaque_permissions_to_host`` to raise.
    missing_path = tmp_path / "definitely-not-there.json"
    with pytest.raises(LatchkeyStoreError):
        finalize_host_permissions(fake, missing_path, HostId())


# maybe_recover_host_permissions_for_agent


def test_recover_links_standalone_opaque_when_host_file_missing(tmp_path: Path) -> None:
    """The common recovery: a standalone opaque baseline handle, no canonical file yet."""
    fake = _full_fake(tmp_path)
    setup = prepare_agent_latchkey(fake, is_tunneled=True)
    assert setup.opaque_permissions_path is not None
    host_id = HostId()
    agent_id = AgentId()
    canonical = permissions_path_for_host(fake.plugin_data_dir, host_id)
    assert not canonical.exists()

    did_recover = maybe_recover_host_permissions_for_agent(fake, host_id, agent_id, setup.opaque_permissions_path)

    assert did_recover is True
    # The canonical file now exists and the opaque handle is a symlink to it,
    # exactly as a successful ``finalize_host_permissions`` would leave things.
    assert canonical.is_file()
    assert setup.opaque_permissions_path.is_symlink()
    assert setup.opaque_permissions_path.resolve() == canonical.resolve()
    # The requesting agent was registered into the host's allowlist.
    assert str(agent_id) in canonical.read_text()


def test_recover_is_noop_for_file_but_still_registers_agent(tmp_path: Path) -> None:
    """A host that was already finalized needs no file repair, but the agent is still registered.

    Discovery-time registration waits for a host file to appear and never
    creates one, so an agent whose host file was materialized by something
    other than that path (here, repair 1 -- or an operator) is only added to
    the allowlist by this registration.
    """
    fake = _full_fake(tmp_path)
    setup = prepare_agent_latchkey(fake, is_tunneled=True)
    assert setup.opaque_permissions_path is not None
    host_id = HostId()
    agent_id = AgentId()
    finalize_host_permissions(fake, setup.opaque_permissions_path, host_id)
    canonical = permissions_path_for_host(fake.plugin_data_dir, host_id)
    assert str(agent_id) not in canonical.read_text()

    did_recover = maybe_recover_host_permissions_for_agent(fake, host_id, agent_id, setup.opaque_permissions_path)

    assert did_recover is False
    assert str(agent_id) in canonical.read_text()


def test_recover_rejects_opaque_path_outside_opaque_directory(tmp_path: Path) -> None:
    """A target outside the plugin's opaque directory is refused (defense-in-depth)."""
    fake = _full_fake(tmp_path)
    stray = tmp_path / "elsewhere" / "permissions.json"
    stray.parent.mkdir(parents=True)
    stray.write_text("{}")
    with pytest.raises(LatchkeyStoreError):
        maybe_recover_host_permissions_for_agent(fake, HostId(), AgentId(), stray)


def test_recover_materializes_baseline_when_opaque_handle_missing(tmp_path: Path) -> None:
    """Defensive branch: handle gone but a valid opaque-dir path -> write baseline at canonical."""
    fake = _full_fake(tmp_path)
    host_id = HostId()
    agent_id = AgentId()
    # A path under the opaque directory that was never materialized.
    phantom = opaque_permissions_dir(fake.plugin_data_dir) / "deadbeefdeadbeefdeadbeefdeadbeef.json"
    canonical = permissions_path_for_host(fake.plugin_data_dir, host_id)
    assert not canonical.exists()

    did_recover = maybe_recover_host_permissions_for_agent(fake, host_id, agent_id, phantom)

    assert did_recover is True
    assert canonical.is_file()
    # The baseline carries the gateway-self + minds-api-proxy scaffolding rules.
    config = json.loads(canonical.read_text())
    assert len(config["rules"]) > 0
    assert str(agent_id) in canonical.read_text()
    # The missing opaque handle was (re)created as a symlink to the canonical
    # file, so the agent's JWT (which resolves to the handle) works again.
    assert phantom.is_symlink()
    assert phantom.resolve() == canonical.resolve()


# AgentLatchkeySetup model


def test_agent_latchkey_setup_default_opaque_path_is_none() -> None:
    setup = AgentLatchkeySetup(env={})
    assert setup.opaque_permissions_path is None
    assert isinstance(setup.env, Mapping)


# Allowed-agent anyOf helpers


def test_allowed_agent_anyof_round_trip() -> None:
    """Each agent id can be built into an ``anyOf`` entry and recovered back."""
    for agent_id in (
        "agent-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "agent-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "agent-cccccccccccccccccccccccccccccccc",
    ):
        entry = _build_allowed_agent_anyof_entry(agent_id)
        assert _extract_agent_id_from_anyof_entry(entry) == agent_id


def test_build_allowed_agent_anyof_entry_rejects_unsafe_agent_id() -> None:
    """Agent ids that contain regex metacharacters are rejected at build time.

    We embed the id verbatim into a regex pattern, so any character
    outside ``[A-Za-z0-9_-]`` would either change the regex's meaning
    or break the symmetric extractor. ``LatchkeyStoreError`` raised
    here is preferable to a silently-malformed pattern on disk.
    """
    with pytest.raises(LatchkeyStoreError):
        _build_allowed_agent_anyof_entry("agent-with.dot")


def test_extract_agent_id_from_anyof_entry_raises_on_unrecognized_entry() -> None:
    """An ``anyOf`` entry whose shape doesn't match what we write must raise.

    Otherwise a hand-edited permissions file would get silently rebuilt
    on the next ``register_agent_for_host`` call, discarding the operator's
    edit.
    """
    with pytest.raises(LatchkeyStoreError):
        _extract_agent_id_from_anyof_entry({"pattern": "^/totally/different/shape$"})
    with pytest.raises(LatchkeyStoreError):
        _extract_agent_id_from_anyof_entry({"const": "not-a-pattern-entry"})
    with pytest.raises(LatchkeyStoreError):
        _extract_agent_id_from_anyof_entry("not-even-a-dict")


# register_agent_for_host


def _allowed_anyof_for_host(tmp_path: Path, host_id: HostId) -> list[JsonValue]:
    """Return the parsed ``anyOf`` list from the host's permissions file."""
    path = permissions_path_for_host(tmp_path, host_id)
    config = json.loads(path.read_text())
    return config["schemas"]["minds-api-proxy-per-agent-unauthorized"]["properties"]["path"]["not"]["anyOf"]


def _registered_agent_ids_for_host(tmp_path: Path, host_id: HostId) -> list[str]:
    return [_extract_agent_id_from_anyof_entry(entry) for entry in _allowed_anyof_for_host(tmp_path, host_id)]


def test_register_agent_for_host_creates_baseline_when_file_absent(tmp_path: Path) -> None:
    """First call for a host writes the baseline + adds the agent."""
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    register_agent_for_host(tmp_path, host_id, agent_id)
    any_of = _allowed_anyof_for_host(tmp_path, host_id)
    assert len(any_of) == 1
    assert _extract_agent_id_from_anyof_entry(any_of[0]) == str(agent_id)


def test_register_agent_for_host_rebuilds_a_rule_less_file_from_the_baseline(tmp_path: Path) -> None:
    """A file holding no rules is no policy, and cannot list an agent: it starts over from the baseline.

    How a host whose copy here was once emptied by a read of its unprovisioned
    machine gets its policy back on the next registration.
    """
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    save_permissions(permissions_path_for_host(tmp_path, host_id), LatchkeyPermissionsConfig())
    write_permissions_format_version(tmp_path, host_id, PermissionsFormatVersion(0))

    assert register_agent_for_host(tmp_path, host_id, agent_id) is True

    assert _registered_agent_ids_for_host(tmp_path, host_id) == [str(agent_id)]
    rebuilt = json.loads(permissions_path_for_host(tmp_path, host_id).read_text())
    assert len(rebuilt["rules"]) == len(AGENT_BASELINE_PERMISSIONS.rules)
    assert read_permissions_format_version(tmp_path, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION


def test_register_agent_for_host_is_idempotent(tmp_path: Path) -> None:
    """Re-registering an already-registered agent is a no-op, and says so."""
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    assert register_agent_for_host(tmp_path, host_id, agent_id) is True
    assert register_agent_for_host(tmp_path, host_id, agent_id) is False
    any_of = _allowed_anyof_for_host(tmp_path, host_id)
    assert len(any_of) == 1


def test_register_agent_for_host_accumulates_across_agents(tmp_path: Path) -> None:
    """Multiple agents on the same host all end up in the allowed ``anyOf`` list."""
    host_id = HostId.generate()
    agent_a = AgentId.generate()
    agent_b = AgentId.generate()
    agent_c = AgentId.generate()
    register_agent_for_host(tmp_path, host_id, agent_a)
    register_agent_for_host(tmp_path, host_id, agent_b)
    register_agent_for_host(tmp_path, host_id, agent_c)
    assert set(_registered_agent_ids_for_host(tmp_path, host_id)) == {str(agent_a), str(agent_b), str(agent_c)}


def test_set_keeps_the_registered_agents_it_names_in_order_and_adds_the_rest_after_them(tmp_path: Path) -> None:
    host_id = HostId.generate()
    gone_a, kept_a, gone_b, kept_b, new_agent = (AgentId.generate() for _ in range(5))
    for agent_id in (gone_a, kept_a, gone_b, kept_b):
        register_agent_for_host(tmp_path, host_id, agent_id)

    assert set_registered_agents_for_host(tmp_path, host_id, {kept_b, kept_a, new_agent}) is True

    assert _registered_agent_ids_for_host(tmp_path, host_id) == [str(kept_a), str(kept_b), str(new_agent)]


def test_set_leaves_the_file_alone_when_the_list_already_matches(tmp_path: Path) -> None:
    host_id = HostId.generate()
    agent_a = AgentId.generate()
    agent_b = AgentId.generate()
    register_agent_for_host(tmp_path, host_id, agent_a)
    register_agent_for_host(tmp_path, host_id, agent_b)
    path = permissions_path_for_host(tmp_path, host_id)
    text_before = path.read_text()

    assert set_registered_agents_for_host(tmp_path, host_id, {agent_b, agent_a}) is False

    assert path.read_text() == text_before


def test_set_can_empty_the_list_and_a_registration_fills_it_again(tmp_path: Path) -> None:
    host_id = HostId.generate()
    register_agent_for_host(tmp_path, host_id, AgentId.generate())
    returning = AgentId.generate()

    assert set_registered_agents_for_host(tmp_path, host_id, set()) is True
    assert _registered_agent_ids_for_host(tmp_path, host_id) == []
    assert register_agent_for_host(tmp_path, host_id, returning) is True
    assert _registered_agent_ids_for_host(tmp_path, host_id) == [str(returning)]


def test_set_preserves_everything_around_the_list(tmp_path: Path) -> None:
    host_id = HostId.generate()
    register_agent_for_host(tmp_path, host_id, AgentId.generate())
    path = permissions_path_for_host(tmp_path, host_id)
    before = json.loads(path.read_text())

    set_registered_agents_for_host(tmp_path, host_id, set())

    after = json.loads(path.read_text())
    assert after["rules"] == before["rules"]
    unauthorized = after["schemas"].pop("minds-api-proxy-per-agent-unauthorized")
    before_unauthorized = before["schemas"].pop("minds-api-proxy-per-agent-unauthorized")
    assert after["schemas"] == before["schemas"]
    assert unauthorized["properties"]["path"]["pattern"] == before_unauthorized["properties"]["path"]["pattern"]
    assert unauthorized["properties"]["path"]["not"]["anyOf"] == []


def test_set_creates_a_stamped_baseline_file_for_a_host_without_one(tmp_path: Path) -> None:
    """Pinning a host that has no file yet starts it from the baseline, exactly as registering its first agent would."""
    host_id = HostId.generate()
    agent_id = AgentId.generate()

    assert set_registered_agents_for_host(tmp_path, host_id, {agent_id}) is True

    assert _registered_agent_ids_for_host(tmp_path, host_id) == [str(agent_id)]
    written = json.loads(permissions_path_for_host(tmp_path, host_id).read_text())
    assert len(written["rules"]) == len(AGENT_BASELINE_PERMISSIONS.rules)
    assert read_permissions_format_version(tmp_path, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION


def test_set_to_an_empty_set_still_gives_a_host_without_a_file_its_stamped_baseline(tmp_path: Path) -> None:
    """The baseline is written for a fresh host whatever the set, as the first registration writes it; once there, an empty pin costs nothing."""
    host_id = HostId.generate()

    assert set_registered_agents_for_host(tmp_path, host_id, set()) is True

    assert _registered_agent_ids_for_host(tmp_path, host_id) == []
    written = json.loads(permissions_path_for_host(tmp_path, host_id).read_text())
    assert len(written["rules"]) == len(AGENT_BASELINE_PERMISSIONS.rules)
    assert read_permissions_format_version(tmp_path, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION
    assert set_registered_agents_for_host(tmp_path, host_id, set()) is False


def test_set_rebuilds_a_rule_less_file_from_the_baseline(tmp_path: Path) -> None:
    """The deny-all default a machine is seeded with lists nobody and cannot: it is replaced, as a registration replaces it."""
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    save_permissions(permissions_path_for_host(tmp_path, host_id), LatchkeyPermissionsConfig())

    assert set_registered_agents_for_host(tmp_path, host_id, {agent_id}) is True

    assert _registered_agent_ids_for_host(tmp_path, host_id) == [str(agent_id)]
    rebuilt = json.loads(permissions_path_for_host(tmp_path, host_id).read_text())
    assert len(rebuilt["rules"]) == len(AGENT_BASELINE_PERMISSIONS.rules)


def test_set_raises_when_anyof_was_hand_edited(tmp_path: Path) -> None:
    host_id = HostId.generate()
    register_agent_for_host(tmp_path, host_id, AgentId.generate())
    path = permissions_path_for_host(tmp_path, host_id)
    config = json.loads(path.read_text())
    config["schemas"]["minds-api-proxy-per-agent-unauthorized"]["properties"]["path"]["not"]["anyOf"] = [
        {"pattern": "^/somewhere-else/(.*)$"}
    ]
    path.write_text(json.dumps(config))

    with pytest.raises(LatchkeyStoreError, match="hand-edited"):
        set_registered_agents_for_host(tmp_path, host_id, set())


def test_list_reads_back_the_registered_agents(tmp_path: Path) -> None:
    host_id = HostId.generate()
    agent_a = AgentId.generate()
    agent_b = AgentId.generate()
    register_agent_for_host(tmp_path, host_id, agent_a)
    register_agent_for_host(tmp_path, host_id, agent_b)

    assert list_registered_agent_ids_for_host(tmp_path, host_id) == {agent_a, agent_b}


def test_list_is_empty_for_a_host_without_a_file_and_for_a_rule_less_file(tmp_path: Path) -> None:
    missing_host = HostId.generate()
    rule_less_host = HostId.generate()
    save_permissions(permissions_path_for_host(tmp_path, rule_less_host), LatchkeyPermissionsConfig())

    assert list_registered_agent_ids_for_host(tmp_path, missing_host) == frozenset()
    assert list_registered_agent_ids_for_host(tmp_path, rule_less_host) == frozenset()
    assert not permissions_path_for_host(tmp_path, missing_host).exists()


def test_list_raises_on_a_registered_id_that_is_not_an_agent_id(tmp_path: Path) -> None:
    host_id = HostId.generate()
    register_agent_for_host(tmp_path, host_id, AgentId.generate())
    path = permissions_path_for_host(tmp_path, host_id)
    config = json.loads(path.read_text())
    config["schemas"]["minds-api-proxy-per-agent-unauthorized"]["properties"]["path"]["not"]["anyOf"] = [
        {"pattern": "^/minds-api-proxy/api/v1/agents/not-an-agent/(.*)$"}
    ]
    path.write_text(json.dumps(config))

    with pytest.raises(LatchkeyStoreError, match="not an agent id"):
        list_registered_agent_ids_for_host(tmp_path, host_id)


def test_register_agent_for_host_preserves_other_grants(tmp_path: Path) -> None:
    """Registering a new agent does not disturb the baseline rules or other schemas."""
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    register_agent_for_host(tmp_path, host_id, agent_id)
    path = permissions_path_for_host(tmp_path, host_id)
    config = json.loads(path.read_text())
    rule_keys = [next(iter(rule.keys())) for rule in config["rules"]]
    # The always-allowed report rule comes first, then the
    # minds-api-proxy-unauthorized gate (so detent stops at it for an
    # unauthorized agent_id, rejecting with the empty permission list
    # rather than falling through to the latchkey-self baseline rule).
    assert rule_keys == ["minds-api-proxy-report", "minds-api-proxy-per-agent-unauthorized", "latchkey-self"]


def test_register_agent_for_host_keeps_a_granted_custom_scope_resolvable(tmp_path: Path) -> None:
    """Registering an agent must not drop the additional-service schemas.

    A granted custom scope (e.g. ``claude-ai``) names a schema that is not in
    detent's builtin catalog, so it only resolves while the host file itself
    defines it -- and an unresolvable rule key fails the whole permission check
    for that host, not just that rule.
    """
    host_id = HostId.generate()
    path = permissions_path_for_host(tmp_path, host_id)
    save_permissions(
        path,
        LatchkeyPermissionsConfig(
            rules=AGENT_BASELINE_PERMISSIONS.rules + ({"claude-ai": ["everything"]},),
            schemas=AGENT_BASELINE_PERMISSIONS.schemas,
        ),
    )

    register_agent_for_host(tmp_path, host_id, AgentId.generate())

    config = json.loads(path.read_text())
    assert config["schemas"]["claude-ai"] == ADDITIONAL_SERVICE_SCHEMAS["claude-ai"]
    # The custom-scope grant survives too.
    assert {"claude-ai": ["everything"]} in config["rules"]


def test_register_agent_for_host_restores_missing_additional_service_schemas(tmp_path: Path) -> None:
    """A host file written before a custom service existed picks its schemas up on registration.

    The data-format migration only runs when the recorded version changes, so a
    service added afterwards never gets one; registration is the self-heal point.
    """
    host_id = HostId.generate()
    path = permissions_path_for_host(tmp_path, host_id)
    schemas_without_custom_services = {
        name: body
        for name, body in AGENT_BASELINE_PERMISSIONS.schemas.items()
        if name not in ADDITIONAL_SERVICE_SCHEMAS
    }
    save_permissions(
        path,
        LatchkeyPermissionsConfig(
            rules=AGENT_BASELINE_PERMISSIONS.rules,
            schemas=schemas_without_custom_services,
        ),
    )

    register_agent_for_host(tmp_path, host_id, AgentId.generate())

    assert json.loads(path.read_text())["schemas"]["claude-ai"] == ADDITIONAL_SERVICE_SCHEMAS["claude-ai"]


def test_register_agent_for_host_refreshes_a_stale_additional_service_schema(tmp_path: Path) -> None:
    """The bundled definition wins over the copy an older build inlined."""
    host_id = HostId.generate()
    path = permissions_path_for_host(tmp_path, host_id)
    save_permissions(
        path,
        LatchkeyPermissionsConfig(
            rules=AGENT_BASELINE_PERMISSIONS.rules,
            schemas={
                **AGENT_BASELINE_PERMISSIONS.schemas,
                "claude-ai": {"properties": {"domain": {"const": "stale"}}},
            },
        ),
    )

    register_agent_for_host(tmp_path, host_id, AgentId.generate())

    assert json.loads(path.read_text())["schemas"]["claude-ai"] == ADDITIONAL_SERVICE_SCHEMAS["claude-ai"]


def test_register_agent_for_host_preserves_unrelated_schemas(tmp_path: Path) -> None:
    """Refreshing the custom-service schemas does not clobber schemas someone else added."""
    host_id = HostId.generate()
    path = permissions_path_for_host(tmp_path, host_id)
    save_permissions(
        path,
        LatchkeyPermissionsConfig(
            rules=AGENT_BASELINE_PERMISSIONS.rules,
            schemas={**AGENT_BASELINE_PERMISSIONS.schemas, "minds-file-server-read-/tmp/x": {"properties": {}}},
        ),
    )

    register_agent_for_host(tmp_path, host_id, AgentId.generate())

    assert json.loads(path.read_text())["schemas"]["minds-file-server-read-/tmp/x"] == {"properties": {}}


def test_register_agent_for_host_raises_when_anyof_was_hand_edited(tmp_path: Path) -> None:
    """A corrupted / hand-edited permissions file is not silently overwritten."""
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    # Bootstrap with the baseline + one agent, then replace one of the
    # ``anyOf`` entries with a pattern the parser will reject.
    register_agent_for_host(tmp_path, host_id, AgentId.generate())
    path = permissions_path_for_host(tmp_path, host_id)
    config = json.loads(path.read_text())
    config["schemas"]["minds-api-proxy-per-agent-unauthorized"]["properties"]["path"]["not"]["anyOf"] = [
        {"pattern": "^/no-longer-recognized$"}
    ]
    path.write_text(json.dumps(config))
    with pytest.raises(LatchkeyStoreError):
        register_agent_for_host(tmp_path, host_id, agent_id)


# The ``minds-workspaces`` cross-workspace API scope is no longer part of the
# agent baseline: its scope + per-verb schemas are self-contained in the
# ``workspace`` permission request's effect and spliced in on approval (see
# ``permission_requests.mjs`` and its end-to-end tests). Nothing about it lives
# in ``agent_setup`` anymore.


# reconcile_baseline_permissions


def _stale_host_config(*allowed_agent_ids: str) -> LatchkeyPermissionsConfig:
    """A host file as an older build wrote it: gateway-self rule, no app-version grant.

    ``allowed_agent_ids`` seed the per-host allowlist, so a caller can start from
    a host whose agents are already registered.
    """
    any_of: list[JsonValue] = [_build_allowed_agent_anyof_entry(agent_id) for agent_id in allowed_agent_ids]
    return LatchkeyPermissionsConfig(
        rules=(
            {"minds-api-proxy-per-agent-unauthorized": []},
            {"latchkey-self": ["latchkey-self-read-self-permissions", "minds-api-schema-read"]},
        ),
        schemas={
            "minds-api-proxy-per-agent-unauthorized": {
                "properties": {"domain": {"const": "latchkey-self.invalid"}, "path": {"not": {"anyOf": any_of}}}
            },
            "latchkey-self-read-self-permissions": {"properties": {"method": {"const": "GET"}}},
            "minds-api-schema-read": {"properties": {"method": {"const": "GET"}}},
        },
    )


def test_reconcile_adds_missing_baseline_permissions_with_their_schemas() -> None:
    reconciled = reconcile_baseline_permissions(_stale_host_config(), AGENT_BASELINE_PERMISSIONS)

    gateway_self = next(rule for rule in reconciled.rules if "latchkey-self" in rule)["latchkey-self"]
    assert "minds-app-version-read" in gateway_self
    # The schema rides along, pinned to the one route -- a permission name with no
    # schema would be unresolvable at the gateway.
    assert reconciled.schemas["minds-app-version-read"] == {
        "properties": {
            "method": {"const": "GET"},
            "path": {"const": "/minds-api-proxy/api/v1/app/version"},
        },
        "required": ["method", "path"],
    }
    # Grants the older build already had are kept, in order, and other rules are
    # untouched -- notably the per-host allowlist, which is not baseline state.
    assert gateway_self[:2] == ["latchkey-self-read-self-permissions", "minds-api-schema-read"]
    assert reconciled.rules[0] == {"minds-api-proxy-per-agent-unauthorized": []}


def test_reconcile_is_a_noop_on_an_already_current_file() -> None:
    current = reconcile_baseline_permissions(_stale_host_config(), AGENT_BASELINE_PERMISSIONS)
    assert reconcile_baseline_permissions(current, AGENT_BASELINE_PERMISSIONS) == current


def test_reconcile_does_not_invent_a_gateway_self_rule_but_still_heals_the_schemas() -> None:
    """A file with no gateway-self rule gets its custom-service schemas healed and nothing else.

    Inventing the rule would grant far more than reconciliation is about. The
    custom-service schemas are a different matter: they are not a grant, and a
    missing one makes detent fail the whole permission check for the host, so
    they are healed on every path.
    """
    config = LatchkeyPermissionsConfig(rules=({"slack-api": ["slack-read-all"]},), schemas={})
    reconciled = reconcile_baseline_permissions(config, AGENT_BASELINE_PERMISSIONS)
    assert reconciled.rules == config.rules
    assert reconciled.schemas == ADDITIONAL_SERVICE_SCHEMAS


def test_register_backfills_the_baseline_for_an_already_registered_agent(tmp_path: Path) -> None:
    """The path that matters: an existing host whose agents are already registered.

    This is how a newly added baseline permission reaches hosts created by an
    older build.
    """
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    stale = _stale_host_config(str(agent_id))
    path = permissions_path_for_host(tmp_path, host_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(stale.model_dump_json())

    # The allowlist is unchanged, but the file still moved: a caller with a
    # machine to push to must be told so the new baseline reaches its gateway.
    assert register_agent_for_host(tmp_path, host_id, agent_id) is True

    written = json.loads(path.read_text())
    gateway_self = next(rule for rule in written["rules"] if "latchkey-self" in rule)["latchkey-self"]
    assert "minds-app-version-read" in gateway_self
    # The agent was already listed, so the allowlist must not have grown.
    assert len(written["schemas"]["minds-api-proxy-per-agent-unauthorized"]["properties"]["path"]["not"]["anyOf"]) == 1


def test_register_heals_missing_custom_service_schemas_for_an_already_registered_agent(tmp_path: Path) -> None:
    """An old host file lacking the custom-service schemas is healed on the early-return path too.

    Without them a granted custom scope references an unresolvable schema, and
    detent fails the whole permission check for that host rather than just that
    rule.
    """
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    stale = _stale_host_config(str(agent_id))
    assert "claude-ai" not in stale.schemas, "fixture must start without the schemas for this to test anything"
    path = permissions_path_for_host(tmp_path, host_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(stale.model_dump_json())

    register_agent_for_host(tmp_path, host_id, agent_id)

    assert json.loads(path.read_text())["schemas"]["claude-ai"] == ADDITIONAL_SERVICE_SCHEMAS["claude-ai"]


# Stamping the data this build creates


def test_finalize_stamps_a_fresh_host_file_with_the_format_this_build_writes(tmp_path: Path) -> None:
    fake = _full_fake(tmp_path)
    setup = prepare_agent_latchkey(fake, is_tunneled=True)
    assert setup.opaque_permissions_path is not None
    host_id = HostId()

    finalize_host_permissions(fake, setup.opaque_permissions_path, host_id)

    assert permissions_format_version_path(fake.plugin_data_dir, host_id).is_file()
    assert read_permissions_format_version(fake.plugin_data_dir, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION


def test_finalize_keeps_the_stamp_of_a_host_file_it_reuses(tmp_path: Path) -> None:
    """An existing file is left as it is, stamp included: it may be older data awaiting its migration."""
    fake = _full_fake(tmp_path)
    host_id = HostId()
    save_permissions(permissions_path_for_host(fake.plugin_data_dir, host_id), LatchkeyPermissionsConfig())
    write_permissions_format_version(fake.plugin_data_dir, host_id, PermissionsFormatVersion(5))
    setup = prepare_agent_latchkey(fake, is_tunneled=True)
    assert setup.opaque_permissions_path is not None

    finalize_host_permissions(fake, setup.opaque_permissions_path, host_id)

    assert read_permissions_format_version(fake.plugin_data_dir, host_id) == 5


def test_register_agent_for_host_stamps_a_fresh_host_file(tmp_path: Path) -> None:
    host_id = HostId.generate()

    register_agent_for_host(tmp_path, host_id, AgentId.generate())

    assert permissions_format_version_path(tmp_path, host_id).is_file()
    assert read_permissions_format_version(tmp_path, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION


def test_register_agent_for_host_keeps_the_stamp_of_an_existing_file(tmp_path: Path) -> None:
    host_id = HostId.generate()
    register_agent_for_host(tmp_path, host_id, AgentId.generate())
    write_permissions_format_version(tmp_path, host_id, PermissionsFormatVersion(5))

    register_agent_for_host(tmp_path, host_id, AgentId.generate())

    assert read_permissions_format_version(tmp_path, host_id) == 5


def test_recover_stamps_a_host_file_it_materializes_from_scratch(tmp_path: Path) -> None:
    """The opaque handle is gone, so the baseline is written fresh: by this build, in its format."""
    fake = _full_fake(tmp_path)
    host_id = HostId()
    opaque_path = opaque_permissions_dir(fake.plugin_data_dir) / "missing-6231.json"

    did_recover = maybe_recover_host_permissions_for_agent(fake, host_id, AgentId(), opaque_path)

    assert did_recover is True
    assert permissions_format_version_path(fake.plugin_data_dir, host_id).is_file()
    assert read_permissions_format_version(fake.plugin_data_dir, host_id) == CURRENT_PERMISSIONS_FORMAT_VERSION


_GRANT_SCHEMA: Final[JsonValue] = {"properties": {"domain": {"const": "api.example.com"}}, "required": ["domain"]}


def _save_grant_only_host_file(tmp_path: Path, host_id: HostId, rules: tuple[dict[str, list[str]], ...]) -> None:
    """Write the file the gateway's rule write leaves when it grants into a host with no policy: grants, no gate."""
    save_permissions(
        permissions_path_for_host(tmp_path, host_id),
        LatchkeyPermissionsConfig(rules=rules, schemas={"example-scope": _GRANT_SCHEMA}),
    )


def test_register_agent_for_host_restores_a_missing_gate_and_keeps_the_grants(tmp_path: Path) -> None:
    """A file holding grants but no per-agent gate gets the gate back, and keeps every grant, on registration."""
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    _save_grant_only_host_file(tmp_path, host_id, ({"example-scope": ["example-perm"]},))

    assert register_agent_for_host(tmp_path, host_id, agent_id) is True

    assert list_registered_agent_ids_for_host(tmp_path, host_id) == {agent_id}
    healed = json.loads(permissions_path_for_host(tmp_path, host_id).read_text())
    assert healed["rules"] == [{"example-scope": ["example-perm"]}, {"minds-api-proxy-per-agent-unauthorized": []}]
    assert healed["schemas"]["example-scope"] == _GRANT_SCHEMA
    # Healed for good: a second registration has nothing left to repair.
    assert register_agent_for_host(tmp_path, host_id, agent_id) is False


def test_restoring_a_missing_gate_places_it_ahead_of_the_gateway_self_rule(tmp_path: Path) -> None:
    """Detent stops at the first matching scope, so the gate must come before the rule granting the per-agent routes."""
    host_id = HostId.generate()
    _save_grant_only_host_file(
        tmp_path,
        host_id,
        ({"example-scope": ["example-perm"]}, {"latchkey-self": ["latchkey-self-read-self-permissions"]}),
    )

    register_agent_for_host(tmp_path, host_id, AgentId.generate())

    healed = json.loads(permissions_path_for_host(tmp_path, host_id).read_text())
    assert [next(iter(rule)) for rule in healed["rules"]] == [
        "example-scope",
        "minds-api-proxy-per-agent-unauthorized",
        "latchkey-self",
    ]


def test_restoring_a_gate_whose_rule_survived_adds_back_only_its_schema(tmp_path: Path) -> None:
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    rules = ({"example-scope": ["example-perm"]}, {"minds-api-proxy-per-agent-unauthorized": []})
    _save_grant_only_host_file(tmp_path, host_id, rules)

    assert register_agent_for_host(tmp_path, host_id, agent_id) is True

    assert list_registered_agent_ids_for_host(tmp_path, host_id) == {agent_id}
    healed = json.loads(permissions_path_for_host(tmp_path, host_id).read_text())
    assert healed["rules"] == [{"example-scope": ["example-perm"]}, {"minds-api-proxy-per-agent-unauthorized": []}]


def test_set_restores_a_missing_gate(tmp_path: Path) -> None:
    """The discovery-driven path heals a gate-less file too, rather than failing on it every snapshot."""
    host_id = HostId.generate()
    agent_a = AgentId.generate()
    agent_b = AgentId.generate()
    _save_grant_only_host_file(tmp_path, host_id, ({"example-scope": ["example-perm"]},))

    # A caller pinning the list reads it first, so the read must not raise either.
    assert list_registered_agent_ids_for_host(tmp_path, host_id) == frozenset()
    assert set_registered_agents_for_host(tmp_path, host_id, {agent_a, agent_b}) is True

    assert list_registered_agent_ids_for_host(tmp_path, host_id) == {agent_a, agent_b}
    assert set_registered_agents_for_host(tmp_path, host_id, {agent_a, agent_b}) is False


def _self_permissions_of_host(tmp_path: Path, host_id: HostId) -> list[str]:
    config = json.loads(permissions_path_for_host(tmp_path, host_id).read_text())
    return [name for rule in config["rules"] for name in rule.get(SCOPE_LATCHKEY_SELF, [])]


def test_the_policy_a_computer_keeps_of_its_own_lets_the_machine_say_its_requests_changed(tmp_path: Path) -> None:
    """Only a machine that keeps its own requests calls that route, and only on a policy that is the computer's."""
    own_policy_host_id, copied_policy_host_id = HostId.generate(), HostId.generate()
    record_operations_named_by_machine(tmp_path, own_policy_host_id, frozenset({"snapshot", "policy.route"}))
    record_operations_named_by_machine(tmp_path, copied_policy_host_id, frozenset({"snapshot", "policy.grant"}))

    set_registered_agents_for_host(tmp_path, own_policy_host_id, {AgentId()})
    set_registered_agents_for_host(tmp_path, copied_policy_host_id, {AgentId()})

    assert PERM_PERMISSION_REQUESTS_CHANGED in _self_permissions_of_host(tmp_path, own_policy_host_id)
    assert PERM_PERMISSION_REQUESTS_CHANGED not in _self_permissions_of_host(tmp_path, copied_policy_host_id)
    own_policy = json.loads(permissions_path_for_host(tmp_path, own_policy_host_id).read_text())
    assert own_policy["schemas"][PERM_PERMISSION_REQUESTS_CHANGED] == {
        "properties": {"method": {"const": "POST"}, "path": {"const": "/permission-requests/changed"}},
        "required": ["method", "path"],
    }


def test_a_file_that_becomes_the_computers_own_gains_the_route_when_its_agents_are_next_pinned(tmp_path: Path) -> None:
    host_id, agent_id = HostId.generate(), AgentId()
    register_agent_for_host(tmp_path, host_id, agent_id)
    permissions_before = _self_permissions_of_host(tmp_path, host_id)
    record_operations_named_by_machine(tmp_path, host_id, frozenset({"policy.route"}))

    is_file_changed = set_registered_agents_for_host(tmp_path, host_id, {agent_id})

    assert is_file_changed
    assert _self_permissions_of_host(tmp_path, host_id) == [*permissions_before, PERM_PERMISSION_REQUESTS_CHANGED]
