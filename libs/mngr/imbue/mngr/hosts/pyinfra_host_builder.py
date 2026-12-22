"""Build the pyinfra hosts mngr executes commands through."""

import threading
from collections.abc import Mapping
from functools import lru_cache
from typing import Any
from typing import Final

import pyinfra.api.connectors
import pyinfra.connectors.sshuserclient.client as pyinfra_ssh_client
from loguru import logger
from pyinfra.api import Host as PyinfraHost
from pyinfra.api import State as PyinfraState
from pyinfra.api.inventory import Inventory

from imbue.mngr.errors import PyinfraConnectorUnavailableError
from imbue.mngr.utils.pyinfra_install import take_pyinfra_install_snapshot

# pyinfra rediscovers its connectors on every Inventory by reading entry_points.txt out of
# every installed distribution, and mngr builds an Inventory per host. Memoizing the lookup
# stops those scans multiplying with the hosts a command touches, and lets a long-running
# process whose venv is rewritten under it keep the connectors it already resolved.
_memoized_pyinfra_entry_points = lru_cache(maxsize=None)(pyinfra.api.connectors.entry_points)


def _install_memoized_pyinfra_entry_points() -> None:
    # entry_points is the seam because pyinfra.api.inventory binds get_all_connectors by name
    # at import time, while get_all_connectors looks entry_points up on every call.
    pyinfra.api.connectors.entry_points = _memoized_pyinfra_entry_points  # ty: ignore[invalid-assignment]


# pyinfra guards its known_hosts reads and writes with one process-wide gevent semaphore, and
# mngr connects from many threads. Once a thread that has a gevent hub contends for that
# semaphore, gevent loses the wakeups of the threads waiting on it, and their connects never
# return. The critical sections are file reads and writes that never yield to a greenlet, so a
# plain thread lock serves every caller.
_THREAD_SAFE_HOST_KEYS_LOCK: Final[threading.Lock] = threading.Lock()


def _install_thread_safe_host_keys_lock() -> None:
    # HOST_KEYS_LOCK is the seam because pyinfra's functions look it up as a module global on every call.
    pyinfra_ssh_client.HOST_KEYS_LOCK = _THREAD_SAFE_HOST_KEYS_LOCK  # ty: ignore[invalid-assignment]


def build_pyinfra_host(name: str, host_data: Mapping[str, Any] | None = None) -> PyinfraHost:
    """Build an initialized pyinfra host, alone in an inventory of its own.

    A name starting with ``@`` selects the matching pyinfra connector (``@local`` ->
    LocalConnector); any other name executes over SSH. Raises
    PyinfraConnectorUnavailableError when pyinfra cannot find that connector.
    """
    _install_memoized_pyinfra_entry_points()
    _install_thread_safe_host_keys_lock()
    named_host: str | tuple[str, dict[str, Any]] = name if host_data is None else (name, dict(host_data))
    try:
        inventory = Inventory(([named_host], {}))
    except KeyError as e:
        snapshot = take_pyinfra_install_snapshot()
        logger.error("pyinfra has no {} connector; pyinfra install as seen now: {}", e, snapshot)
        raise PyinfraConnectorUnavailableError(f"pyinfra has no {e} connector to reach {name} with") from e
    pyinfra_host = inventory.get_host(name)
    pyinfra_host.init(PyinfraState(inventory=inventory))
    return pyinfra_host
