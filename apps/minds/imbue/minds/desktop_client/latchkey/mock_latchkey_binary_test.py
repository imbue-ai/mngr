"""A stand-in for the latchkey CLI that the routes about a machine's connections can run for real.

The store-backed fake of :mod:`imbue.mngr_latchkey.remote.mock_outer_host_test`
answers what a credential exchange with a machine needs. The owner's operations
ask latchkey more: how a service is signed in to, storing typed credentials,
and a browser sign-in. This stand-in answers those against the same plaintext
store, and hands every other command to that fake, so a store one of them
writes is read by the other.

It describes services as latchkey 3.27 does: a built-in service signs in
through a browser and takes a bearer token, ``aws`` takes two typed values and
has no browser sign-in, and a registered service follows its registration. An
account is reported as latchkey reports a typed bearer token (``rawCurl``).

What a test steers is a JSON file beside the script
(:func:`steer_stand_in_latchkey`): the account a browser sign-in stores,
whether the sign-in fails, and whether it waits until it is ended.
"""

from pathlib import Path
from typing import Final
from typing import cast

from pydantic import Field
from pydantic import SecretStr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.latchkey.testing import PinnedProviderMachineAccess
from imbue.minds.desktop_client.testing import OneMachineProvider
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.core import CREDENTIALS_STORE_FILENAME
from imbue.mngr_latchkey.core import LATCHKEY_EPHEMERAL_BROWSER_ENV_VAR
from imbue.mngr_latchkey.core import LATCHKEY_SYSTEM_BROWSER_FLAG
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import UPSTREAM_DATA_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.remote._mirror import materialize_machine_store
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote.mock_outer_host_test import MACHINE_KEY
from imbue.mngr_latchkey.remote.mock_outer_host_test import fake_latchkey_binary
from imbue.mngr_latchkey.remote.mock_outer_host_test import store_document
from imbue.mngr_latchkey.store import plugin_data_dir

_STEERING_FILENAME: Final[str] = "stand-in-latchkey.json"
_SIGN_IN_STARTED_FILENAME: Final[str] = "stand-in-latchkey-sign-in-started"
_CALLS_FILENAME: Final[str] = "stand-in-latchkey-calls.log"

# An account whose name starts with this is reported as one whose credential does not work.
INVALID_ACCOUNT_PREFIX: Final[str] = "invalid"
# A typed value that holds this is refused, as latchkey refuses a value whose form is wrong.
REFUSED_VALUE_MARKER: Final[str] = "refused"

_STAND_IN_SOURCE: Final[str] = r"""#!/usr/bin/env python3
import json, os, signal, sys

BASE = BASE_PATH
HERE = os.path.dirname(os.path.abspath(__file__))
STORE = 'credentials.json.enc'
directory = os.environ['LATCHKEY_DIRECTORY']
argv = sys.argv[1:]
account = ''
if argv[:1] == ['--account']:
    account, argv = argv[1], argv[2:]

def steering():
    try:
        with open(os.path.join(HERE, STEERING_FILENAME)) as handle:
            return json.load(handle)
    except FileNotFoundError:
        return {}

def load():
    try:
        with open(os.path.join(directory, STORE)) as handle:
            return json.load(handle)
    except FileNotFoundError:
        return {'accounts': {}, 'key': ''}

def save(data):
    with open(os.path.join(directory, STORE), 'w') as handle:
        json.dump(data, handle)
    stamp = os.path.join(directory, 'data-format-version')
    if not os.path.exists(stamp):
        with open(stamp, 'w') as handle:
            handle.write('2')

def registered_services():
    try:
        with open(os.path.join(directory, 'config.json')) as handle:
            return json.load(handle).get('registeredServices', {})
    except (FileNotFoundError, ValueError):
        return {}

def describe(service):
    bearer = 'latchkey auth set ' + service + ' -H "Authorization: Bearer <token>"'
    if service.startswith('custom_'):
        registration = registered_services().get(service)
        if not isinstance(registration, dict):
            sys.exit('Error: Unknown service: ' + service + ". Use 'latchkey services list' to see available services.")
        flow = (registration.get('loginFlow') or {}).get('name')
        options = ['browser', 'set'] if 'loginUrl' in registration else ['set']
        return {'authOptions': options, 'capabilities': {'systemBrowserLogin': flow == 'mcp'}, 'setCredentialsExample': bearer}
    if service == 'aws':
        return {'authOptions': ['set'], 'capabilities': {'systemBrowserLogin': False},
                'setCredentialsExample': 'latchkey auth set-nocurl aws <access-key-id> <secret-access-key>'}
    return {'authOptions': ['browser', 'set'], 'capabilities': {'systemBrowserLogin': False}, 'setCredentialsExample': bearer}

def credentials_of(data, service, is_offline):
    def status(name):
        if is_offline:
            return 'unknown'
        return 'invalid' if name.startswith(INVALID_ACCOUNT_PREFIX) else 'valid'
    return {name: {'credentialType': 'rawCurl', 'credentialStatus': status(name)} for name in data['accounts'].get(service, [])}

def add_account(service, name):
    data = load()
    stored = data['accounts'].setdefault(service, [])
    if name not in stored:
        stored.append(name)
    save(data)

with open(os.path.join(HERE, CALLS_FILENAME), 'a') as log:
    browser = ' ' + SYSTEM_BROWSER_FLAG if SYSTEM_BROWSER_FLAG in argv else ''
    if os.environ.get(EPHEMERAL_BROWSER_ENV_VAR):
        browser += ' ephemeral'
    log.write(' '.join(argv[:3]) + browser + '\n')

if argv[:2] == ['services', 'info']:
    out = describe(argv[2])
    out['credentials'] = credentials_of(load(), argv[2], '--offline' in argv)
    sys.stdout.write(json.dumps(out))
elif argv[:2] == ['auth', 'list']:
    data = load()
    sys.stdout.write(json.dumps({service: credentials_of(data, service, True) for service in data['accounts']}))
elif argv[:1] == ['auth'] and argv[1:2] in (['set'], ['set-nocurl']):
    if any(REFUSED_VALUE_MARKER in value for value in argv[3:]):
        sys.exit("Error: The provided value doesn't look like a credential of " + argv[2] + '.')
    add_account(argv[2], account)
    sys.stdout.write('Credentials stored.\n')
elif argv[:2] == ['auth', 'browser']:
    steer = steering()
    if steer.get('is_sign_in_waiting'):
        with open(os.path.join(HERE, SIGN_IN_STARTED_FILENAME), 'w') as handle:
            handle.write(directory)
        signal.pause()
    if steer.get('sign_in_failure'):
        sys.exit('Error: ' + steer['sign_in_failure'])
    add_account(argv[2], steer.get('sign_in_account', 'signed-in@example.com'))
elif argv[:2] == ['auth', 'prepare'] or argv[:2] == ['auth', 'browser-prepare']:
    pass
else:
    os.execv(BASE, [BASE] + sys.argv[1:])
"""


class StandInLatchkeySteering(FrozenModel):
    """What a test has the stand-in's browser sign-in do."""

    sign_in_account: str = Field(default="signed-in@example.com", description="The account a sign-in stores")
    sign_in_failure: str = Field(default="", description="When set, the reason every sign-in fails with")
    is_sign_in_waiting: bool = Field(default=False, description="Whether a sign-in waits until it is ended")


def write_stand_in_latchkey(directory: Path) -> Path:
    """Write the stand-in into ``directory`` and return its path, for a ``Latchkey``'s ``latchkey_binary``."""
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "stand-in-latchkey"
    script.write_text(
        _STAND_IN_SOURCE.replace("BASE_PATH", repr(str(fake_latchkey_binary(directory))))
        .replace("STEERING_FILENAME", repr(_STEERING_FILENAME))
        .replace("SIGN_IN_STARTED_FILENAME", repr(_SIGN_IN_STARTED_FILENAME))
        .replace("CALLS_FILENAME", repr(_CALLS_FILENAME))
        .replace("INVALID_ACCOUNT_PREFIX", repr(INVALID_ACCOUNT_PREFIX))
        .replace("REFUSED_VALUE_MARKER", repr(REFUSED_VALUE_MARKER))
        .replace("SYSTEM_BROWSER_FLAG", repr(LATCHKEY_SYSTEM_BROWSER_FLAG))
        .replace("EPHEMERAL_BROWSER_ENV_VAR", repr(LATCHKEY_EPHEMERAL_BROWSER_ENV_VAR))
    )
    script.chmod(0o755)
    return script


def steer_stand_in_latchkey(script: Path, steering: StandInLatchkeySteering) -> None:
    """Have the stand-in at ``script`` do ``steering`` from its next command on."""
    (script.parent / _STEERING_FILENAME).write_text(steering.model_dump_json())


def sign_in_started_path(script: Path) -> Path:
    """The file a waiting sign-in of the stand-in at ``script`` writes once it has started; it holds its directory."""
    return script.parent / _SIGN_IN_STARTED_FILENAME


def stand_in_latchkey_calls(script: Path) -> tuple[str, ...]:
    """The first words of every command the stand-in at ``script`` was run with, in order; never a typed value.

    A command asked to use the user's own browser has latchkey's flag for it
    after those words, and one run with an empty browser has ``ephemeral``.
    """
    calls_path = script.parent / _CALLS_FILENAME
    return tuple(calls_path.read_text().splitlines()) if calls_path.is_file() else ()


def build_stand_in_desktop_latchkey(
    tmp_path: Path,
    # A host this desktop keeps a machine store for, or None for a desktop that manages no machine.
    host_id: HostId | None,
) -> Latchkey:
    """A desktop's latchkey over the stand-in CLI, with an empty credential store of its own."""
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    (latchkey_directory / UPSTREAM_DATA_FORMAT_VERSION_FILENAME).write_text("2")
    (latchkey_directory / CREDENTIALS_STORE_FILENAME).write_bytes(store_document({}))
    latchkey = Latchkey(
        latchkey_directory=latchkey_directory, latchkey_binary=str(write_stand_in_latchkey(tmp_path / "bin"))
    )
    if host_id is not None:
        data_dir = plugin_data_dir(latchkey_directory)
        store_machine_encryption_key(data_dir, host_id, SecretStr(MACHINE_KEY))
        materialize_machine_store(latchkey_directory, data_dir, host_id)
    return latchkey


def build_operator_over_one_machine(
    latchkey: Latchkey, host_id: HostId, agent_id: AgentId, machine: OuterHostInterface
) -> tuple[MachineOperator, FixedHostBackendResolver]:
    """An operator that knows one workspace, whose host has ``machine`` as its own; and the resolver that places it."""
    backend_resolver = FixedHostBackendResolver(
        url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
    )
    operator = MachineOperator(
        access=PinnedProviderMachineAccess(
            latchkey=latchkey,
            device_id=device_id_for_test("stand-in-desktop"),
            concurrency_group=ConcurrencyGroup(name="stand-in-desktop"),
            backend_resolver=backend_resolver,
            pinned_provider=cast(ProviderInstanceInterface, OneMachineProvider(outer=machine)),
        )
    )
    return operator, backend_resolver
