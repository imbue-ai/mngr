from loguru import logger

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.migrations.interface import PermissionsFormatNewerError
from imbue.mngr_latchkey.migrations.interface import PermissionsMigrationContext
from imbue.mngr_latchkey.migrations.interface import PermissionsMigrationError
from imbue.mngr_latchkey.migrations.runner import migrate_permissions
from imbue.mngr_latchkey.remote.credentials import has_machine_of_its_own
from imbue.mngr_latchkey.remote.credentials import is_host_policy_this_computers_own
from imbue.mngr_latchkey.service_plugins import install_known_service_plugins
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import list_host_permissions_paths


def migrate_hosts_without_a_machine(latchkey: Latchkey, migration_context: PermissionsMigrationContext) -> None:
    """Bring the policy of every host whose only copy is here to the format this build reads, in place.

    A host with a machine of its own is migrated when its machine is next
    read, since the machine owns its policy (see
    :func:`~imbue.mngr_latchkey.remote.credentials.migrate_permissions_and_push`).
    A host without one -- a local host, or a remote one no provisioning pass
    from this computer has reached -- has its only copy here, read by the
    gateway that is about to start, so it is migrated before that. So is the
    file this computer keeps of its own for a host whose machine keeps a
    policy of its own: that file is nowhere else either.

    A host whose policy cannot be migrated is logged and left as it is rather
    than failing the caller, which serves every other host too.
    """
    data_dir = latchkey.plugin_data_dir
    for permissions_path in list_host_permissions_paths(data_dir):
        try:
            host_id = HostId(permissions_path.parent.name)
        except InvalidRandomIdError as e:
            logger.warning("Skipping the data at {}, which is not a host's: {}", permissions_path.parent, e)
            continue
        try:
            _migrate_permissions_unless_its_machine_owns_it(latchkey, host_id, migration_context)
        except PermissionsFormatNewerError as e:
            logger.warning(
                "Leaving the permissions of host {} as they are; this build cannot migrate them: {}", host_id, e
            )
        except (PermissionsMigrationError, LatchkeyStoreError) as e:
            logger.opt(exception=e).error(
                "Failed to migrate the permissions of host {}; leaving them as they are", host_id
            )


def _migrate_permissions_unless_its_machine_owns_it(
    latchkey: Latchkey, host_id: HostId, migration_context: PermissionsMigrationContext
) -> None:
    """Migrate the host's policy in place, unless a machine of its own owns it (and migrates it when next read).

    Raises:
        PermissionsMigrationError: when the policy cannot be migrated.
        LatchkeyStoreError: when it cannot be told whether the host has a
            machine of its own.
    """
    data_dir = latchkey.plugin_data_dir
    # CLEANUP: migrate every host's file here, in phase 14 of specs/web-desktop-consolidation/spec.md, once
    # every machine keeps a policy of its own.
    if has_machine_of_its_own(data_dir, host_id) and not is_host_policy_this_computers_own(data_dir, host_id):
        return
    migrate_permissions(latchkey.plugin_data_dir, host_id, migration_context)


def install_service_plugins_before_gateway_start(latchkey: Latchkey, concurrency_group: ConcurrencyGroup) -> None:
    """Install the pinned latchkey plugins, which a gateway loads only as it is built.

    A plugin that cannot be installed is logged and skipped: the gateway
    serves every other service without it, and the next start tries again.
    """
    plugin_names_not_installed = install_known_service_plugins(latchkey.latchkey_directory, concurrency_group)
    if plugin_names_not_installed:
        logger.warning(
            "The shared gateway starts without the latchkey plugins {}; the next start tries again.",
            ", ".join(plugin_names_not_installed),
        )


def prepare_desktop_gateway_directory(
    latchkey: Latchkey,
    migration_context: PermissionsMigrationContext,
    concurrency_group: ConcurrencyGroup,
) -> None:
    """Do everything a gateway over this computer's latchkey directory needs done before it starts.

    For a caller that runs the gateway itself, as an embedder runs the
    doorway: the policies of the hosts that have no machine are migrated, the
    pinned plugins installed, and the files the gateway reads as it starts
    written (:meth:`~imbue.mngr_latchkey.core.Latchkey.prepare_gateway_directory`).
    ``mngr latchkey forward`` does the same before it spawns ``latchkey
    gateway``, and does none of it when it is told the gateway is its
    caller's (``--gateway-port``). Nothing else may be running a gateway over
    the directory, or migrating it, while this runs.
    """
    migrate_hosts_without_a_machine(latchkey, migration_context)
    install_service_plugins_before_gateway_start(latchkey, concurrency_group)
    latchkey.prepare_gateway_directory()
