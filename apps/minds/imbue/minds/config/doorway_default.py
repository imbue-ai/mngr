from typing import Final

from imbue.imbue_common.pure import pure
from imbue.mngr_imbue_cloud.primitives import CI_TIER
from imbue.mngr_imbue_cloud.primitives import DEV_TIER
from imbue.mngr_latchkey.doorway_source import DoorwayRepository


@pure
def is_doorway_on_by_default_for_tier(tier: str) -> bool:
    """Whether ``tier`` runs the doorway wherever nothing says otherwise: every tier does.

    The one answer for everything that decides it by tier: what a deploy
    writes into an env's ``client.toml``, and whether a pool bake installs
    the doorway on the machines it bakes. Each still asks for its tier, so
    the answer has one place to differ by tier again should it have to.
    """
    return True


# The tiers whose machines take the doorway from the repository of development builds, which a key of its own signs.
_TIERS_ON_THE_DEV_DOORWAY_REPOSITORY: Final[frozenset[str]] = frozenset({DEV_TIER, CI_TIER})


@pure
def doorway_repository_for_tier(tier: str) -> DoorwayRepository:
    """The apt repository a machine of ``tier`` takes the doorway from.

    The one answer for everything that decides it by tier: what a deploy
    writes into an env's ``client.toml``, and which repository a pool bake
    has the machines it bakes follow.
    """
    return DoorwayRepository.DEV if tier in _TIERS_ON_THE_DEV_DOORWAY_REPOSITORY else DoorwayRepository.RELEASE
