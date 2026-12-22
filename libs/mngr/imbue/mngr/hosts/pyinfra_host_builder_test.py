import threading
import time
from collections.abc import Sequence

import gevent
import pyinfra.connectors.sshuserclient.client as pyinfra_ssh_client
import pytest
from pyinfra.connectors.local import LocalConnector
from pyinfra.connectors.ssh import SSHConnector

from imbue.mngr.hosts.pyinfra_host_builder import build_pyinfra_host
from imbue.mngr.utils.polling import poll_until


def test_local_name_selects_the_local_connector() -> None:
    pyinfra_host = build_pyinfra_host("@local")

    assert pyinfra_host.name == "@local"
    assert isinstance(pyinfra_host.connector, LocalConnector)


def test_plain_name_selects_the_ssh_connector_and_keeps_its_host_data() -> None:
    pyinfra_host = build_pyinfra_host("host.example.com", {"ssh_user": "someone", "ssh_port": 2222})

    assert pyinfra_host.name == "host.example.com"
    assert isinstance(pyinfra_host.connector, SSHConnector)
    assert pyinfra_host.data.ssh_user == "someone"
    assert pyinfra_host.data.ssh_port == 2222


def test_host_data_does_not_leak_between_hosts() -> None:
    first_host = build_pyinfra_host("first.example.com", {"ssh_user": "someone"})
    second_host = build_pyinfra_host("second.example.com")

    assert first_host.data.ssh_user == "someone"
    with pytest.raises(AttributeError, match="has no data `ssh_user`"):
        _ = second_host.data.ssh_user


def _hold_the_host_keys_lock_until_every_waiter_is_at_it(
    is_holding: threading.Event, waiters_at_the_lock: Sequence[threading.Event], is_every_waiter_seen: threading.Event
) -> None:
    # Any thread that has run a pyinfra command has a gevent hub: pyinfra reads command output in greenlets.
    gevent.sleep(0)
    with pyinfra_ssh_client.HOST_KEYS_LOCK:
        is_holding.set()
        if poll_until(lambda: all(waiter.is_set() for waiter in waiters_at_the_lock)):
            is_every_waiter_seen.set()


def _take_the_host_keys_lock(is_at_the_lock: threading.Event) -> None:
    gevent.sleep(0)
    is_at_the_lock.set()
    with pyinfra_ssh_client.HOST_KEYS_LOCK:
        pass


def test_threads_with_gevent_hubs_all_get_through_pyinfras_host_keys_lock() -> None:
    """pyinfra guards its known_hosts reads with one process-wide lock, which concurrent connects all take.

    gevent's own semaphore there loses the wakeups of every thread waiting on it once a thread
    with a gevent hub holds it, so those connects never return.
    """
    build_pyinfra_host("@local")
    is_holding = threading.Event()
    waiters_at_the_lock = [threading.Event() for _ in range(3)]
    is_every_waiter_seen = threading.Event()
    holder = threading.Thread(
        target=_hold_the_host_keys_lock_until_every_waiter_is_at_it,
        args=(is_holding, waiters_at_the_lock, is_every_waiter_seen),
        daemon=True,
    )
    holder.start()
    # Each waiter then blocks behind a holder that has a gevent hub, the only shape that loses wakeups.
    assert is_holding.wait(timeout=5.0)
    waiters = [
        threading.Thread(target=_take_the_host_keys_lock, args=(is_at_the_lock,), daemon=True)
        for is_at_the_lock in waiters_at_the_lock
    ]
    for waiter in waiters:
        waiter.start()
    deadline = time.monotonic() + 5.0
    for thread in (holder, *waiters):
        thread.join(timeout=max(deadline - time.monotonic(), 0.0))

    assert [thread.name for thread in (holder, *waiters) if thread.is_alive()] == []
    assert is_every_waiter_seen.is_set()
