import pytest

from imbue.minds.config.doorway_default import doorway_repository_for_tier
from imbue.minds.config.doorway_default import is_doorway_on_by_default_for_tier
from imbue.mngr_imbue_cloud.primitives import tier_for_env_name
from imbue.mngr_latchkey.doorway_source import DoorwayRepository


@pytest.mark.parametrize(
    ("tier", "is_expected_on"),
    [("dev", True), ("ci", True), ("staging", False), ("production", False)],
)
def test_the_doorway_is_on_by_default_on_the_development_tiers_alone(tier: str, is_expected_on: bool) -> None:
    assert is_doorway_on_by_default_for_tier(tier) is is_expected_on


@pytest.mark.parametrize(
    ("env_name", "is_expected_on"),
    [("dev-alice", True), ("ci-20261128-1f3a", True), ("staging", False), ("production", False)],
)
def test_an_envs_answer_is_its_tiers(env_name: str, is_expected_on: bool) -> None:
    assert is_doorway_on_by_default_for_tier(tier_for_env_name(env_name)) is is_expected_on


def test_a_tier_nobody_named_has_the_doorway_off() -> None:
    assert is_doorway_on_by_default_for_tier("preview") is False


@pytest.mark.parametrize(
    ("tier", "expected_repository"),
    [
        ("dev", DoorwayRepository.DEV),
        ("ci", DoorwayRepository.DEV),
        ("staging", DoorwayRepository.RELEASE),
        ("production", DoorwayRepository.RELEASE),
    ],
)
def test_the_development_tiers_alone_follow_the_repository_of_development_builds(
    tier: str, expected_repository: DoorwayRepository
) -> None:
    assert doorway_repository_for_tier(tier) is expected_repository


@pytest.mark.parametrize(
    ("env_name", "expected_repository"),
    [
        ("dev-alice", DoorwayRepository.DEV),
        ("ci-20261128-1f3a", DoorwayRepository.DEV),
        ("staging", DoorwayRepository.RELEASE),
        ("production", DoorwayRepository.RELEASE),
    ],
)
def test_an_envs_repository_is_its_tiers(env_name: str, expected_repository: DoorwayRepository) -> None:
    assert doorway_repository_for_tier(tier_for_env_name(env_name)) is expected_repository


def test_a_tier_nobody_named_follows_the_release_repository() -> None:
    """A machine trusts the development key only where a tier is known to be one of development."""
    assert doorway_repository_for_tier("preview") is DoorwayRepository.RELEASE
