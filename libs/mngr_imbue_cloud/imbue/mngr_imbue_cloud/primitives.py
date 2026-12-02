import re
from collections.abc import Mapping
from enum import auto
from typing import Final
from typing import Self

from imbue.imbue_common.enums import LowerCaseStrEnum
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.ids import RandomId
from imbue.imbue_common.primitives import NonEmptyStr
from imbue.imbue_common.primitives import PositiveInt
from imbue.imbue_common.pure import pure
from imbue.mngr.providers.host_access_manifest import HostAccessManifest
from imbue.mngr.providers.host_access_manifest import PerHostDirScheme
from imbue.mngr.providers.host_access_manifest import keypair_file_names
from imbue.mngr_imbue_cloud.slices.gen2_scripts.regions import OVH_DATACENTER_CODE_BY_US_REGION

IMBUE_CLOUD_BACKEND_NAME: Final[str] = "imbue_cloud"

# The files in a leased host's own state dir, ``hosts/<host id>/`` directly
# under the provider instance dir: the per-lease client key the pool host
# authorizes, and the host's own known_hosts (the pool host's sshd keys are
# the connector's, never minted here, so there is no host keypair to carry).
IMBUE_CLOUD_CLIENT_KEY_NAME: Final[str] = "ssh_key"
IMBUE_CLOUD_KNOWN_HOSTS_NAME: Final[str] = "known_hosts"

# The per-host layout contract, published for consumers that carry a host's
# access material to another machine.
IMBUE_CLOUD_HOST_ACCESS_MANIFEST: Final[HostAccessManifest] = HostAccessManifest(
    key_dir_name="",
    per_host_dir_scheme=PerHostDirScheme.HOSTS_HOST_ID,
    file_names=keypair_file_names(IMBUE_CLOUD_CLIENT_KEY_NAME),
    agent_key_file_name=IMBUE_CLOUD_CLIENT_KEY_NAME,
    pin_store_names=(IMBUE_CLOUD_KNOWN_HOSTS_NAME,),
    is_pin_store_per_host=True,
    known_hosts_link_store_name=None,
)

# The pre-baked agent every pool host carries, whose id is the pool row's
# ``agent_id`` and the workspace's durable identity (see ``WorkspaceId``).
POOL_HOST_SERVICES_AGENT_NAME: Final[str] = "system-services"
# The agent label minds stamps on that agent and by which every consumer
# (minds' workspace list, the forward's ``has(agent.labels.is_primary)`` filter)
# recognizes a workspace's primary agent.
WORKSPACE_PRIMARY_AGENT_LABEL: Final[str] = "is_primary"

# The minds environment tiers. Every env name maps to exactly one tier, and every
# bare-metal box belongs to exactly one tier. Tiers are isolated by construction --
# each has its own SSH CA, and there is meant to be zero cross-tier reach.
# Sharing a box WITHIN a tier is fine and routine (several ``dev-<user>`` envs
# on one dev box); sharing one ACROSS tiers makes the box trust both tiers'
# CAs, handing each tier's operators and connector root over the other's
# workspaces, which is what ``assert_box_is_exclusive_to_tier`` refuses.
PRODUCTION_TIER: Final[str] = "production"
STAGING_TIER: Final[str] = "staging"
DEV_TIER: Final[str] = "dev"
CI_TIER: Final[str] = "ci"

# Static keys a correctly prepped box authorizes for its slice service user:
# none (management SSH is by certificate from the tier's Vault SSH CA, so any
# key there was added out of band).
GEN2_EXPECTED_AUTHORIZED_KEY_COUNT: Final[int] = 0

# The region-label / datacenter-code pairing is defined in the connector-mounted
# ``slices.gen2_scripts.regions`` and re-exported here; the collections below
# derive from it.
# Used to validate the ``region`` create-path knob client-side (the connector
# itself accepts any string and simply matches the column).
KNOWN_OVH_US_REGIONS: Final[frozenset[str]] = frozenset(OVH_DATACENTER_CODE_BY_US_REGION)

# The reverse pairing: the lease-region label served by each OVH datacenter code
# (as stored in ``bare_metal_servers.region``). Derived from the forward map so
# the two can never disagree.
US_REGION_BY_OVH_DATACENTER_CODE: Final[Mapping[str, str]] = {
    datacenter: region for region, datacenter in OVH_DATACENTER_CODE_BY_US_REGION.items()
}

OVH_US_DATACENTER_CODES: Final[frozenset[str]] = frozenset(OVH_DATACENTER_CODE_BY_US_REGION.values())

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class InvalidImbueCloudAccount(ValueError):
    """Raised when an account email fails validation."""


class ImbueCloudAccount(NonEmptyStr):
    """Email address identifying an Imbue Cloud account."""

    def __new__(cls, value: str) -> Self:
        stripped = value.strip().lower()
        if not _EMAIL_RE.match(stripped):
            raise InvalidImbueCloudAccount(f"Not a valid email address: '{value}'")
        return super().__new__(cls, stripped)


@pure
def tier_for_env_name(env_name: str) -> str:
    """The tier a minds env name belongs to.

    ``production`` and ``staging`` are each their own tier; a ``ci-`` prefix marks
    the CI orchestrator's ephemeral envs; every other name (by convention
    ``dev-<user>``) is a dev env. This is the canonical definition --
    the minds operator CLI re-exports it rather than keeping a second
    copy, so the box-exclusivity guard and the minds CLI can never disagree about
    which tier an env belongs to.
    """
    if env_name == PRODUCTION_TIER:
        return PRODUCTION_TIER
    if env_name == STAGING_TIER:
        return STAGING_TIER
    if env_name.startswith(f"{CI_TIER}-"):
        return CI_TIER
    return DEV_TIER


@pure
def is_box_exclusive_to_tier(
    *,
    authorized_key_count: int,
    expected_authorized_key_count: int,
    foreign_tier_slice_count: int,
    # Whether the box's sshd trusts exactly the owning tier's SSH CA.
    is_trusted_ca_correct: bool,
) -> bool:
    """Whether a bare-metal box belongs solely to the tier reading it.

    The one definition of the rule, so the bake-time guard
    (``assert_box_is_exclusive_to_tier``) and the read-only audit
    (``minds-admin server list --verify-occupancy``, which tells operators a bake would
    refuse) can never disagree. A box is exclusive when its service user authorizes
    exactly the expected static keys (none), its sshd trusts the owning tier's CA
    and no other, and it carries no slice stamped for an env in another tier.
    """
    return (
        authorized_key_count == expected_authorized_key_count
        and is_trusted_ca_correct
        and foreign_tier_slice_count == 0
    )


class WorkspaceId(RandomId):
    """The durable identity of a workspace: the id of its ``system-services`` agent.

    A workspace is the logical unit a user works out of (permissions, apps, data);
    the machine it currently runs on is a swappable attribute (an mngr host id).
    No separate id space exists -- the value IS the services agent's ``agent-<32hex>``
    id -- but workspace-level code types it as ``WorkspaceId`` so a machine id can
    never be passed where the workspace's identity belongs. The connector
    cannot import this type (its container ships standalone) and validates
    the same shape by convention.
    """

    PREFIX = "agent"


class SuperTokensUserId(NonEmptyStr):
    """The SuperTokens user_id (UUID v4)."""


class LeaseDbId(NonEmptyStr):
    """Database id of a leased host (server-side UUID)."""


class BareMetalServerDbId(NonEmptyStr):
    """Database id of a bare_metal_servers row (server-side UUID)."""


# Wire / DB values for bare_metal_servers.status, in lifecycle order. The box
# advances ORDERED -> DELIVERED -> INSTALLING -> READY (or -> FAILED from any
# non-terminal state); the admin command moves it forward one step per run.
# READY -> DRAINING is the box-maintenance state (repave, kernel reboot,
# hardware repair, retirement): a draining box takes no new work (bake, restore
# candidates, restart-in-place all exclude it) while its leased workspaces are
# force-stopped off it. ``server undrain`` returns it to READY; a repave lands
# there on its own.
SERVER_STATUS_ORDERED: Final[str] = "ordered"
SERVER_STATUS_DELIVERED: Final[str] = "delivered"
SERVER_STATUS_INSTALLING: Final[str] = "installing"
SERVER_STATUS_READY: Final[str] = "ready"
SERVER_STATUS_DRAINING: Final[str] = "draining"
SERVER_STATUS_FAILED: Final[str] = "failed"
_SERVER_STATUSES: Final[frozenset[str]] = frozenset(
    {
        SERVER_STATUS_ORDERED,
        SERVER_STATUS_DELIVERED,
        SERVER_STATUS_INSTALLING,
        SERVER_STATUS_READY,
        SERVER_STATUS_DRAINING,
        SERVER_STATUS_FAILED,
    }
)


class InvalidBareMetalServerStatus(ValueError):
    """Raised when a bare-metal server status is not a recognized value."""


class BareMetalServerStatus(NonEmptyStr):
    """Lifecycle state of a bare-metal server: ordered/delivered/installing/ready/draining/failed."""

    def __new__(cls, value: str) -> Self:
        normalized = value.strip().lower()
        if normalized not in _SERVER_STATUSES:
            raise InvalidBareMetalServerStatus(
                f"server status must be one of {sorted(_SERVER_STATUSES)}, got '{value}'"
            )
        return super().__new__(cls, normalized)


class MachineUnits(PositiveInt):
    """A machine's size in units (1 unit = 1GiB of guest RAM; drives vCPUs and bandwidth too).

    Deliberately just a positive int: the launch allowed-size set (multiples of
    ``MACHINE_UNITS_STEP`` up to ``MAX_MACHINE_UNITS``) is validated where a
    size is granted (the connector's resize routes and the operator's
    commands) via ``is_allowed_machine_units``, so lowering the
    architectural floor later is a validation change, not a type change.
    """


class SliceContainerRuntime(UpperCaseStrEnum):
    """The Docker runtime a slice's workspace container is created under at the bake.

    RUNSC (gVisor) is the fleet's runtime; RUNC exists only so an operator can
    bake a plain-runc slice next to a runsc one for a side-by-side comparison.
    """

    RUNC = auto()
    RUNSC = auto()


class ImbueCloudKeyType(UpperCaseStrEnum):
    """The class of secret being requested."""

    LITELLM = auto()


class PoolHostDestroyOutcomeStatus(LowerCaseStrEnum):
    """Per-host outcome of an operator pool destroy, as emitted in the JSON report.

    Lowercase wire values (``destroyed`` / ``skipped_leased`` / ``already_gone`` /
    ``failed``) -- the format operators and scripts read from
    ``minds-admin pool destroy`` and ``teardown-slices``.
    """

    DESTROYED = auto()
    SKIPPED_LEASED = auto()
    ALREADY_GONE = auto()
    FAILED = auto()


class SliceBakeOutcomeStatus(LowerCaseStrEnum):
    """Per-slice outcome of an operator pool bake (``minds-admin pool create``), as emitted in the JSON report."""

    SUCCEEDED = auto()
    FAILED = auto()


class FastMode(UpperCaseStrEnum):
    """Whether ``mngr create`` on imbue_cloud may take the fast (adopt) path.

    REQUIRE: only the fast path -- lease an exact attribute match and adopt
    its pre-baked agent. If no exact match exists, raise
    ``FastPathUnavailableError`` rather than falling back.

    PREVENT: only the slow path -- lease any adequately-sized available host
    (relaxed attributes), destroy its baked container, and rebuild the host
    from scratch like an OVH host. This is the default: it always works as
    long as the pool has any free host.
    """

    REQUIRE = auto()
    PREVENT = auto()


# The fast-path adopt optimization is opt-in: a bare ``mngr create`` against
# imbue_cloud does the robust full rebuild unless the caller explicitly asks
# for the fast path via ``-b fast_mode=require``.
DEFAULT_FAST_MODE: Final[FastMode] = FastMode.PREVENT


# Docker ``--start-arg`` flags that the pre-baked pool-host container is already
# created with -- these are the ``docker run`` flags the ``pool_host`` create
# template applies at bake time (see default-workspace-template's
# ``.mngr/settings.toml``). On the fast (adopt) path the container is reused
# as-is, so a create that requests any of these is asking for state the running
# container already has: harmless and consistent rather than a conflict. This is
# what lets the fast and slow paths accept the same start args -- the slow path
# applies them on rebuild, the fast path finds them already in effect. Any start
# arg outside this set cannot be honored by an adopted container, so the fast
# path still rejects it (use ``fast_mode=prevent`` to rebuild with it instead).
FAST_PATH_ADOPTABLE_START_ARGS: Final[frozenset[str]] = frozenset(
    {
        "--security-opt=no-new-privileges",
        "--workdir=/",
        "--restart=unless-stopped",
    }
)


class R2BucketShortName(NonEmptyStr):
    """A user-supplied short bucket name (the connector derives the full R2 name)."""


class R2AccessKeyId(NonEmptyStr):
    """An S3 Access Key ID for an R2 bucket key (= the Cloudflare token id)."""


def slugify_account(account: str) -> str:
    """Produce a stable, filesystem-safe slug for use in provider instance names.

    Lowercases, replaces non-alphanumeric characters with hyphens, collapses
    runs of hyphens, and strips leading/trailing hyphens. Used by minds when
    writing dynamic provider instance entries.
    """
    lowered = account.strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")
    if not slug:
        raise InvalidImbueCloudAccount(f"Cannot slugify account: '{account}'")
    return slug


# The highest slice-fleet box generation this client release can operate,
# declared on every pool-host lease. The fleet is single-generation now, but
# the connector still uses the field to refuse leases from clients too old to
# send it (they predate the qemu fleet). Matches
# ``gen2_scripts.layout.FIRST_QEMU_BOX_GENERATION`` (which cannot be imported
# from this layer, and gen2_scripts itself is stdlib-only by ratchet).
MAX_SUPPORTED_BOX_GENERATION: Final[int] = 2
