from typing import Final

from imbue.imbue_common.pure import pure
from imbue.mngr_imbue_cloud.primitives import CI_TIER
from imbue.mngr_imbue_cloud.primitives import DEV_TIER

# CLEANUP: answer yes for every tier, and delete this set, in phase 13 of
# specs/web-desktop-consolidation/spec.md, which turns the doorway on outside the development tiers.
_TIERS_WITH_DOORWAY_ON_BY_DEFAULT: Final[frozenset[str]] = frozenset({DEV_TIER, CI_TIER})


@pure
def is_doorway_on_by_default_for_tier(tier: str) -> bool:
    """Whether ``tier`` runs the doorway wherever nothing says otherwise.

    The one answer for everything that decides it by tier: what a deploy
    writes into an env's ``client.toml``, and whether a pool bake installs
    the doorway on the machines it bakes.
    """
    return tier in _TIERS_WITH_DOORWAY_ON_BY_DEFAULT
