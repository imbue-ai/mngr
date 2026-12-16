import pytest

from imbue.minds.bootstrap import MINDS_ROOT_NAME_ENV_VAR
from imbue.minds.utils.sentry.frontend import resolve_frontend_sentry_config


def test_resolve_is_disabled_when_user_setting_off() -> None:
    assert (
        resolve_frontend_sentry_config(
            is_error_reporting_enabled=False, anonymous_user_id="0123456789abcdef0123456789abcdef"
        ).is_enabled
        is False
    )


def test_resolve_is_enabled_when_user_setting_on() -> None:
    assert (
        resolve_frontend_sentry_config(
            is_error_reporting_enabled=True, anonymous_user_id="0123456789abcdef0123456789abcdef"
        ).is_enabled
        is True
    )


def test_resolve_carries_anonymous_user_id() -> None:
    config = resolve_frontend_sentry_config(
        is_error_reporting_enabled=True, anonymous_user_id="0123456789abcdef0123456789abcdef"
    )
    assert config.anonymous_user_id == "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    ("root_name", "expected_environment"),
    [
        ("minds", "production"),
        ("minds-staging", "staging"),
        ("minds-dev-someone", "development"),
    ],
)
def test_resolve_environment_follows_activated_root_name(
    monkeypatch: pytest.MonkeyPatch, root_name: str, expected_environment: str
) -> None:
    monkeypatch.setenv(MINDS_ROOT_NAME_ENV_VAR, root_name)
    assert (
        resolve_frontend_sentry_config(
            is_error_reporting_enabled=True, anonymous_user_id="0123456789abcdef0123456789abcdef"
        ).environment
        == expected_environment
    )
