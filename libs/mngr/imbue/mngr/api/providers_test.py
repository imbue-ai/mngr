"""Unit tests for provider registry and configuration."""

import threading
from pathlib import Path

import pytest

from imbue.mngr.api.providers import _instance_cache
from imbue.mngr.api.providers import _is_backend_enabled
from imbue.mngr.api.providers import close_provider_instances_for_context
from imbue.mngr.api.providers import get_all_provider_instances
from imbue.mngr.api.providers import get_all_provider_instances_and_skipped
from imbue.mngr.api.providers import get_provider_instance
from imbue.mngr.api.providers import reset_provider_instances
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import ProviderInstanceConfig
from imbue.mngr.config.provider_config_registry import _provider_config_registry
from imbue.mngr.errors import ProviderEmptyError
from imbue.mngr.errors import ProviderNotAuthorizedError
from imbue.mngr.errors import UnknownBackendError
from imbue.mngr.interfaces.provider_backend import ProviderBackendInterface
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.primitives import LOCAL_PROVIDER_NAME
from imbue.mngr.primitives import ProviderBackendName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.base_provider import BaseProviderInstance
from imbue.mngr.providers.local.config import LocalProviderConfig
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.providers.mock_provider_test import MockProviderInstance
from imbue.mngr.providers.registry import _backend_registry
from imbue.mngr.providers.registry import get_backend
from imbue.mngr.providers.registry import list_backends
from imbue.mngr.utils.testing import capture_loguru


def test_local_backend_is_registered() -> None:
    """Test that the local backend is automatically registered."""
    backends = list_backends()
    assert "local" in backends


def test_get_local_backend() -> None:
    """Test getting the local backend."""
    backend_class = get_backend("local")
    assert backend_class.get_name() == LOCAL_PROVIDER_NAME


def test_get_unknown_backend_raises() -> None:
    """Test that requesting an unknown backend raises an error."""
    with pytest.raises(UnknownBackendError) as exc_info:
        get_backend("nonexistent")
    assert "nonexistent" in str(exc_info.value)


def test_get_unknown_backend_includes_plugin_install_hint_for_cataloged_backend() -> None:
    """Unknown backend errors should name the actual package for cataloged plugins."""
    with pytest.raises(UnknownBackendError) as exc_info:
        get_backend("modal")
    formatted = exc_info.value.format_message()
    assert "imbue-mngr-modal" in formatted


def test_get_unknown_backend_uses_generic_hint_for_uncataloged_backend() -> None:
    """Unknown backend errors for uncataloged names should not fabricate a package name.

    Provider-kind hints must also suppress the agent-type-only escape hatch
    ('--type command -- <shell command>'), which is the whole reason
    UnknownBackendError passes kind=PluginKind.PROVIDER.
    """
    with pytest.raises(UnknownBackendError) as exc_info:
        get_backend("xyzzy")
    formatted = exc_info.value.format_message()
    assert "imbue-mngr-xyzzy" not in formatted
    assert "do not recognize 'xyzzy'" in formatted
    assert "third-party plugin" in formatted
    assert "--type command" not in formatted


def test_get_local_provider_instance(temp_mngr_ctx: MngrContext) -> None:
    """Test getting a local provider instance."""
    provider = get_provider_instance(LOCAL_PROVIDER_NAME, temp_mngr_ctx)
    assert isinstance(provider, LocalProviderInstance)
    assert provider.name == LOCAL_PROVIDER_NAME


def test_get_configured_provider_instance(temp_mngr_ctx: MngrContext, mngr_test_prefix: str) -> None:
    """Test getting a configured provider instance."""
    custom_name = ProviderInstanceName("my-local")
    config = MngrConfig(
        default_host_dir=temp_mngr_ctx.config.default_host_dir,
        prefix=mngr_test_prefix,
        providers={
            custom_name: LocalProviderConfig(
                backend=ProviderBackendName("local"),
            ),
        },
    )
    mngr_ctx = MngrContext(config=config, pm=temp_mngr_ctx.pm, profile_dir=temp_mngr_ctx.profile_dir)
    provider = get_provider_instance(custom_name, mngr_ctx)
    assert isinstance(provider, LocalProviderInstance)
    assert provider.name == custom_name


def test_get_all_provider_instances_with_configured_providers(
    temp_mngr_ctx: MngrContext, mngr_test_prefix: str
) -> None:
    """Test get_all_provider_instances includes configured providers."""
    custom_name = ProviderInstanceName("my-custom-local")
    config = MngrConfig(
        default_host_dir=temp_mngr_ctx.config.default_host_dir,
        prefix=mngr_test_prefix,
        providers={
            custom_name: LocalProviderConfig(
                backend=ProviderBackendName("local"),
            ),
        },
    )
    mngr_ctx = MngrContext(config=config, pm=temp_mngr_ctx.pm, profile_dir=temp_mngr_ctx.profile_dir)
    providers = get_all_provider_instances(mngr_ctx)

    provider_names = [p.name for p in providers]
    assert custom_name in provider_names


def test_get_all_provider_instances_includes_default_backends(temp_mngr_ctx: MngrContext) -> None:
    """Test get_all_provider_instances includes default backends."""
    providers = get_all_provider_instances(temp_mngr_ctx)

    provider_names = [str(p.name) for p in providers]
    assert "local" in provider_names


def test_get_all_provider_instances_excludes_disabled_providers(
    temp_mngr_ctx: MngrContext, mngr_test_prefix: str
) -> None:
    """Test get_all_provider_instances excludes providers with is_enabled=False."""
    disabled_name = ProviderInstanceName("disabled-local")
    config = MngrConfig(
        default_host_dir=temp_mngr_ctx.config.default_host_dir,
        prefix=mngr_test_prefix,
        providers={
            disabled_name: LocalProviderConfig(
                backend=ProviderBackendName("local"),
                is_enabled=False,
            ),
        },
    )
    mngr_ctx = MngrContext(config=config, pm=temp_mngr_ctx.pm, profile_dir=temp_mngr_ctx.profile_dir)
    providers = get_all_provider_instances(mngr_ctx)

    provider_names = [p.name for p in providers]
    assert disabled_name not in provider_names


def test_get_all_provider_instances_filters_by_enabled_backends(
    temp_mngr_ctx: MngrContext, mngr_test_prefix: str
) -> None:
    """Test get_all_provider_instances only includes backends in enabled_backends when set."""
    config = MngrConfig(
        default_host_dir=temp_mngr_ctx.config.default_host_dir,
        prefix=mngr_test_prefix,
        enabled_backends=[ProviderBackendName("local")],
    )
    mngr_ctx = MngrContext(config=config, pm=temp_mngr_ctx.pm, profile_dir=temp_mngr_ctx.profile_dir)
    providers = get_all_provider_instances(mngr_ctx)

    provider_names = [str(p.name) for p in providers]
    # local should be included
    assert "local" in provider_names
    # No other backends should be included (filtering works)
    assert len(providers) == 1


def test_get_all_provider_instances_empty_enabled_backends_allows_all(temp_mngr_ctx: MngrContext) -> None:
    """Test get_all_provider_instances allows all backends when enabled_backends is empty."""
    # temp_mngr_ctx has empty enabled_backends by default
    assert temp_mngr_ctx.config.enabled_backends == []
    providers = get_all_provider_instances(temp_mngr_ctx)

    # Should have at least local backend
    provider_names = [str(p.name) for p in providers]
    assert "local" in provider_names


def test_get_all_provider_instances_filters_by_provider_names(temp_mngr_ctx: MngrContext) -> None:
    """Test get_all_provider_instances filters to only specified providers."""
    providers = get_all_provider_instances(temp_mngr_ctx, provider_names=("local",))

    assert len(providers) == 1
    assert str(providers[0].name) == "local"


def test_get_all_provider_instances_provider_names_excludes_others(temp_mngr_ctx: MngrContext) -> None:
    """Test providers not in provider_names are excluded."""
    providers = get_all_provider_instances(temp_mngr_ctx, provider_names=("nonexistent",))

    assert len(providers) == 0


def test_get_all_provider_instances_provider_names_with_configured_provider(
    temp_mngr_ctx: MngrContext, mngr_test_prefix: str
) -> None:
    """Test provider_names filtering works with configured providers."""
    custom_name = ProviderInstanceName("my-filtered-local")
    config = MngrConfig(
        default_host_dir=temp_mngr_ctx.config.default_host_dir,
        prefix=mngr_test_prefix,
        providers={
            custom_name: LocalProviderConfig(
                backend=ProviderBackendName("local"),
            ),
        },
    )
    mngr_ctx = MngrContext(config=config, pm=temp_mngr_ctx.pm, profile_dir=temp_mngr_ctx.profile_dir)

    # Filter to only the custom provider
    providers = get_all_provider_instances(mngr_ctx, provider_names=("my-filtered-local",))

    assert len(providers) == 1
    assert providers[0].name == custom_name

    # Filter to only local (should not include custom)
    providers_local = get_all_provider_instances(mngr_ctx, provider_names=("local",))

    provider_names = [str(p.name) for p in providers_local]
    assert "local" in provider_names
    assert "my-filtered-local" not in provider_names


def test_get_provider_instance_returns_cached_instance(temp_mngr_ctx: MngrContext) -> None:
    """get_provider_instance should return the same object for repeated calls with the same name."""
    first = get_provider_instance(LOCAL_PROVIDER_NAME, temp_mngr_ctx)
    second = get_provider_instance(LOCAL_PROVIDER_NAME, temp_mngr_ctx)
    assert first is second


def test_reset_provider_instances_clears_tracking(temp_mngr_ctx: MngrContext) -> None:
    """reset_provider_instances should clear cached instances so next call rebuilds them."""
    # Populate the cache by loading providers
    providers_before = get_all_provider_instances(temp_mngr_ctx)
    assert len(providers_before) > 0

    # Reset should clear the cache
    reset_provider_instances()

    # Loading again should succeed (rebuilds from scratch)
    providers_after = get_all_provider_instances(temp_mngr_ctx)
    assert len(providers_after) > 0


def test_reset_provider_instances_invalidates_cache(temp_mngr_ctx: MngrContext) -> None:
    """After reset, get_provider_instance should return a new instance."""
    first = get_provider_instance(LOCAL_PROVIDER_NAME, temp_mngr_ctx)
    reset_provider_instances()
    second = get_provider_instance(LOCAL_PROVIDER_NAME, temp_mngr_ctx)
    assert first is not second


def test_is_backend_enabled_returns_true_when_no_enabled_backends(temp_mngr_ctx: MngrContext) -> None:
    """_is_backend_enabled should return True when enabled_backends is empty (all allowed)."""
    assert temp_mngr_ctx.config.enabled_backends == []
    assert _is_backend_enabled("local", temp_mngr_ctx) is True
    assert _is_backend_enabled("nonexistent", temp_mngr_ctx) is True


def test_is_backend_enabled_returns_true_for_listed_backend(temp_mngr_ctx: MngrContext, mngr_test_prefix: str) -> None:
    """_is_backend_enabled should return True when backend is in enabled_backends."""
    config = MngrConfig(
        default_host_dir=temp_mngr_ctx.config.default_host_dir,
        prefix=mngr_test_prefix,
        enabled_backends=[ProviderBackendName("local")],
    )
    mngr_ctx = MngrContext(config=config, pm=temp_mngr_ctx.pm, profile_dir=temp_mngr_ctx.profile_dir)
    assert _is_backend_enabled("local", mngr_ctx) is True


def test_is_backend_enabled_returns_false_for_unlisted_backend(
    temp_mngr_ctx: MngrContext, mngr_test_prefix: str
) -> None:
    """_is_backend_enabled should return False when backend is not in enabled_backends."""
    config = MngrConfig(
        default_host_dir=temp_mngr_ctx.config.default_host_dir,
        prefix=mngr_test_prefix,
        enabled_backends=[ProviderBackendName("local")],
    )
    mngr_ctx = MngrContext(config=config, pm=temp_mngr_ctx.pm, profile_dir=temp_mngr_ctx.profile_dir)
    assert _is_backend_enabled("docker", mngr_ctx) is False


def test_get_all_provider_instances_excludes_disabled_plugins(
    temp_mngr_ctx: MngrContext, mngr_test_prefix: str
) -> None:
    """get_all_provider_instances should skip backends in disabled_plugins."""
    config = MngrConfig(
        default_host_dir=temp_mngr_ctx.config.default_host_dir,
        prefix=mngr_test_prefix,
        disabled_plugins=frozenset(("local",)),
    )
    mngr_ctx = MngrContext(config=config, pm=temp_mngr_ctx.pm, profile_dir=temp_mngr_ctx.profile_dir)
    providers = get_all_provider_instances(mngr_ctx)

    provider_names = [str(p.name) for p in providers]
    assert "local" not in provider_names


def test_get_all_provider_instances_raises_for_failing_provider(
    temp_mngr_ctx: MngrContext, mngr_test_prefix: str
) -> None:
    """get_all_provider_instances propagates the MngrError when a provider's
    build_provider_instance raises. Per-provider error tolerance for streaming
    listing is implemented in the listing pipeline (list.py), not here."""
    broken_name = ProviderInstanceName("broken")
    config = MngrConfig(
        default_host_dir=temp_mngr_ctx.config.default_host_dir,
        prefix=mngr_test_prefix,
        providers={
            broken_name: LocalProviderConfig(
                backend=ProviderBackendName("nonexistent_backend"),
            ),
        },
    )
    mngr_ctx = MngrContext(config=config, pm=temp_mngr_ctx.pm, profile_dir=temp_mngr_ctx.profile_dir)
    with pytest.raises(UnknownBackendError):
        get_all_provider_instances(mngr_ctx)


_UNAVAILABLE_AT_CONSTRUCTION_BACKEND_NAME = ProviderBackendName("test-unavailable-at-construction-backend")
_EMPTY_AT_CONSTRUCTION_BACKEND_NAME = ProviderBackendName("test-empty-at-construction-backend")


class _UnavailableAtConstructionBackend(ProviderBackendInterface):
    """Backend whose construction always raises ``ProviderNotAuthorizedError``."""

    @staticmethod
    def get_name() -> ProviderBackendName:
        return _UNAVAILABLE_AT_CONSTRUCTION_BACKEND_NAME

    @staticmethod
    def get_description() -> str:
        return "Test backend that reports itself unauthorized at construction time"

    @staticmethod
    def get_config_class() -> type[ProviderInstanceConfig]:
        return ProviderInstanceConfig

    @staticmethod
    def get_build_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def get_start_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def build_provider_instance(
        name: ProviderInstanceName,
        config: ProviderInstanceConfig,
        mngr_ctx: MngrContext,
    ) -> ProviderInstanceInterface:
        del config, mngr_ctx
        raise ProviderNotAuthorizedError(provider_name=name, reason="simulated missing credentials from test")


class _EmptyAtConstructionBackend(ProviderBackendInterface):
    """Backend whose construction always raises ``ProviderEmptyError``."""

    @staticmethod
    def get_name() -> ProviderBackendName:
        return _EMPTY_AT_CONSTRUCTION_BACKEND_NAME

    @staticmethod
    def get_description() -> str:
        return "Test backend that reports itself empty at construction time"

    @staticmethod
    def get_config_class() -> type[ProviderInstanceConfig]:
        return ProviderInstanceConfig

    @staticmethod
    def get_build_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def get_start_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def build_provider_instance(
        name: ProviderInstanceName,
        config: ProviderInstanceConfig,
        mngr_ctx: MngrContext,
    ) -> ProviderInstanceInterface:
        del config, mngr_ctx
        raise ProviderEmptyError(provider_name=name, reason="simulated empty backend from test")


def test_get_all_provider_instances_and_skipped_reports_construction_skips(
    temp_mngr_ctx: MngrContext, mngr_test_prefix: str
) -> None:
    """Providers skipped as unauthorized/unavailable or empty at construction are
    reported in the skipped list (with the empty/unavailable distinction), while
    constructible providers are returned as instances."""
    _backend_registry[_UNAVAILABLE_AT_CONSTRUCTION_BACKEND_NAME] = _UnavailableAtConstructionBackend
    _provider_config_registry[_UNAVAILABLE_AT_CONSTRUCTION_BACKEND_NAME] = ProviderInstanceConfig
    _backend_registry[_EMPTY_AT_CONSTRUCTION_BACKEND_NAME] = _EmptyAtConstructionBackend
    _provider_config_registry[_EMPTY_AT_CONSTRUCTION_BACKEND_NAME] = ProviderInstanceConfig
    try:
        unauthorized_name = ProviderInstanceName("unauthorized-provider")
        empty_name = ProviderInstanceName("empty-provider")
        config = MngrConfig(
            default_host_dir=temp_mngr_ctx.config.default_host_dir,
            prefix=mngr_test_prefix,
            providers={
                unauthorized_name: ProviderInstanceConfig(backend=_UNAVAILABLE_AT_CONSTRUCTION_BACKEND_NAME),
                empty_name: ProviderInstanceConfig(backend=_EMPTY_AT_CONSTRUCTION_BACKEND_NAME),
            },
        )
        mngr_ctx = MngrContext(config=config, pm=temp_mngr_ctx.pm, profile_dir=temp_mngr_ctx.profile_dir)

        providers, skipped = get_all_provider_instances_and_skipped(mngr_ctx)

        provider_names = {str(p.name) for p in providers}
        assert "local" in provider_names
        assert str(unauthorized_name) not in provider_names
        assert str(empty_name) not in provider_names

        # The registered test backends also auto-enumerate as implicit default
        # instances (named after the backend), which are skipped too -- assert on
        # the two configured instances rather than the exact skipped set.
        skipped_by_name = {str(s.provider_name): s for s in skipped}
        assert {str(unauthorized_name), str(empty_name)}.issubset(set(skipped_by_name))
        assert skipped_by_name[str(unauthorized_name)].is_empty is False
        assert skipped_by_name[str(unauthorized_name)].error_type_name == "ProviderNotAuthorizedError"
        assert "simulated missing credentials from test" in skipped_by_name[str(unauthorized_name)].error_message
        assert skipped_by_name[str(empty_name)].is_empty is True
        assert skipped_by_name[str(empty_name)].error_type_name == "ProviderEmptyError"
    finally:
        del _backend_registry[_UNAVAILABLE_AT_CONSTRUCTION_BACKEND_NAME]
        del _provider_config_registry[_UNAVAILABLE_AT_CONSTRUCTION_BACKEND_NAME]
        del _backend_registry[_EMPTY_AT_CONSTRUCTION_BACKEND_NAME]
        del _provider_config_registry[_EMPTY_AT_CONSTRUCTION_BACKEND_NAME]


_RACING_CONSTRUCTION_BACKEND_NAME = ProviderBackendName("test-racing-construction-backend")

# Comfortably longer than two threads need to meet, and comfortably shorter than the
# suite's per-test timeout, so a regression that leaves one caller never building
# fails the test instead of hanging it.
_CONSTRUCTION_RACE_TIMEOUT_SECONDS = 5.0


class _CloseCountingProvider(MockProviderInstance):
    """Provider instance that records how many times it was closed."""

    close_count: int = 0

    def close(self) -> None:
        self.close_count = self.close_count + 1


class _CloseCountingBackend(ProviderBackendInterface):
    """Shared metadata for the backends that build :class:`_CloseCountingProvider` instances.

    Subclasses supply the two members that carry anything test-specific: the name
    they are registered under, and how they build their instance.
    """

    @staticmethod
    def get_description() -> str:
        return "Test backend whose instances record being closed"

    @staticmethod
    def get_config_class() -> type[ProviderInstanceConfig]:
        return ProviderInstanceConfig

    @staticmethod
    def get_build_args_help() -> str:
        return "No arguments supported."

    @staticmethod
    def get_start_args_help() -> str:
        return "No arguments supported."


def test_get_provider_instance_racing_on_one_name_shares_the_winner_and_closes_the_loser(
    temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Two callers building the same provider at once must end up holding one instance.

    Construction runs outside the cache lock on purpose: it can take a network round
    trip, and the discovery stream's whole point is that one provider's slow build does
    not hold up another's first poll. The cost of that is a same-name race, which
    ``get_provider_instance`` resolves by caching whoever gets there first and closing
    the duplicate -- dropping it instead would strand whatever connection it opened, and
    caching it would leave two callers holding different instances of one provider, only
    one of which the atexit close will ever reap.

    The race is forced rather than hoped for: construction parks on a barrier, so
    neither caller can reach the caching block until both are past the cache read.
    """
    barrier = threading.Barrier(2, timeout=_CONSTRUCTION_RACE_TIMEOUT_SECONDS)
    built: list[_CloseCountingProvider] = []
    built_lock = threading.Lock()

    class _RacingConstructionBackend(_CloseCountingBackend):
        """Backend whose construction waits for a second caller to be building too."""

        @staticmethod
        def get_name() -> ProviderBackendName:
            return _RACING_CONSTRUCTION_BACKEND_NAME

        @staticmethod
        def build_provider_instance(
            name: ProviderInstanceName,
            config: ProviderInstanceConfig,
            mngr_ctx: MngrContext,
        ) -> ProviderInstanceInterface:
            del config
            instance = _CloseCountingProvider(name=name, host_dir=temp_host_dir, mngr_ctx=mngr_ctx)
            with built_lock:
                built.append(instance)
            barrier.wait()
            return instance

    _backend_registry[_RACING_CONSTRUCTION_BACKEND_NAME] = _RacingConstructionBackend
    _provider_config_registry[_RACING_CONSTRUCTION_BACKEND_NAME] = ProviderInstanceConfig
    try:
        provider_name = ProviderInstanceName(str(_RACING_CONSTRUCTION_BACKEND_NAME))
        returned: list[BaseProviderInstance] = []
        returned_lock = threading.Lock()

        def _get_instance() -> None:
            instance = get_provider_instance(provider_name, temp_mngr_ctx)
            with returned_lock:
                returned.append(instance)

        # Started through the concurrency group so a failure inside either caller
        # surfaces on join rather than being swallowed by the thread.
        threads = [
            temp_mngr_ctx.concurrency_group.start_new_thread(target=_get_instance, name=f"racing-caller-{index}")
            for index in range(2)
        ]
        for thread in threads:
            thread.join(timeout=_CONSTRUCTION_RACE_TIMEOUT_SECONDS * 2)

        assert len(built) == 2, "both callers should have gone past the cache read and built"
        assert len(returned) == 2
        winner = returned[0]
        assert returned[1] is winner, "both callers must be handed the same instance"
        assert _instance_cache[(provider_name, id(temp_mngr_ctx))] is winner

        losers = [instance for instance in built if instance is not winner]
        assert len(losers) == 1
        assert losers[0].close_count == 1, "the duplicate must be closed, not dropped"
        assert isinstance(winner, _CloseCountingProvider)
        assert winner.close_count == 0, "the instance handed to both callers must stay open"
    finally:
        del _backend_registry[_RACING_CONSTRUCTION_BACKEND_NAME]
        del _provider_config_registry[_RACING_CONSTRUCTION_BACKEND_NAME]


_RETIRED_CONTEXT_BACKEND_NAME = ProviderBackendName("test-retired-context-backend")


def test_close_provider_instances_for_context_retires_only_that_contexts_instances(
    temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A process that reloads its settings must be able to retire the provider set it loaded before.

    The cache is keyed by the context's identity, so a retired context's
    instances would otherwise answer from a config that no longer applies and
    hold connections nothing will ever use again -- while a context that is
    still in use must come through untouched.
    """

    class _RetiredContextBackend(_CloseCountingBackend):
        """Backend that builds one instance per context asking for it."""

        @staticmethod
        def get_name() -> ProviderBackendName:
            return _RETIRED_CONTEXT_BACKEND_NAME

        @staticmethod
        def build_provider_instance(
            name: ProviderInstanceName,
            config: ProviderInstanceConfig,
            mngr_ctx: MngrContext,
        ) -> ProviderInstanceInterface:
            del config
            return _CloseCountingProvider(name=name, host_dir=temp_host_dir, mngr_ctx=mngr_ctx)

    _backend_registry[_RETIRED_CONTEXT_BACKEND_NAME] = _RetiredContextBackend
    _provider_config_registry[_RETIRED_CONTEXT_BACKEND_NAME] = ProviderInstanceConfig
    try:
        provider_name = ProviderInstanceName(str(_RETIRED_CONTEXT_BACKEND_NAME))
        still_used_ctx = MngrContext(
            config=temp_mngr_ctx.config, pm=temp_mngr_ctx.pm, profile_dir=temp_mngr_ctx.profile_dir
        )
        retired_instance = get_provider_instance(provider_name, temp_mngr_ctx)
        still_used_instance = get_provider_instance(provider_name, still_used_ctx)
        assert isinstance(retired_instance, _CloseCountingProvider)
        assert isinstance(still_used_instance, _CloseCountingProvider)
        assert retired_instance is not still_used_instance

        close_provider_instances_for_context(temp_mngr_ctx)

        assert retired_instance.close_count == 1, "the retired context's instance must be closed"
        assert (provider_name, id(temp_mngr_ctx)) not in _instance_cache, "and forgotten, not left to be handed out"
        assert still_used_instance.close_count == 0
        assert get_provider_instance(provider_name, still_used_ctx) is still_used_instance
    finally:
        del _backend_registry[_RETIRED_CONTEXT_BACKEND_NAME]
        del _provider_config_registry[_RETIRED_CONTEXT_BACKEND_NAME]


def test_closing_all_provider_instances_logs_each_instance_and_how_many_closed(temp_mngr_ctx: MngrContext) -> None:
    reset_provider_instances()
    get_provider_instance(LOCAL_PROVIDER_NAME, temp_mngr_ctx)

    with capture_loguru(level="DEBUG") as log_output:
        reset_provider_instances()

    logged = log_output.getvalue()
    assert "Closing 1 cached provider instance(s): local (LocalProviderInstance)" in logged
    assert "Closing provider instance local" in logged
    assert "Closed 1 of 1 cached provider instance(s) without error" in logged
