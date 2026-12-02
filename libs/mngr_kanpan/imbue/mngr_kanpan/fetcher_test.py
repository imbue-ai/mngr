import json
from datetime import datetime
from datetime import timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import TypeAdapter

from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import WaitingReason
from imbue.mngr_kanpan.data_source import BoolField
from imbue.mngr_kanpan.data_source import FIELD_CI
from imbue.mngr_kanpan.data_source import FIELD_MUTED
from imbue.mngr_kanpan.data_source import FIELD_PR
from imbue.mngr_kanpan.data_source import FieldValue
from imbue.mngr_kanpan.data_source import KanpanDataSource
from imbue.mngr_kanpan.data_source import KanpanFieldTypeError
from imbue.mngr_kanpan.data_source import StringField
from imbue.mngr_kanpan.data_sources.github import CiField
from imbue.mngr_kanpan.data_sources.github import CiStatus
from imbue.mngr_kanpan.data_sources.github import CreatePrUrlField
from imbue.mngr_kanpan.data_sources.github import GitHubDataSource
from imbue.mngr_kanpan.data_sources.github import GitHubDataSourceConfig
from imbue.mngr_kanpan.data_sources.github import PrFetchFailedField
from imbue.mngr_kanpan.data_sources.github import PrState
from imbue.mngr_kanpan.data_sources.repo_paths import _parse_github_repo_path
from imbue.mngr_kanpan.data_sources.repo_paths import repo_path_from_labels
from imbue.mngr_kanpan.data_types import BoardSection
from imbue.mngr_kanpan.data_types import KanpanPluginConfig
from imbue.mngr_kanpan.fetcher import _get_local_work_dir
from imbue.mngr_kanpan.fetcher import _run_data_sources_parallel
from imbue.mngr_kanpan.fetcher import _waiting_reason
from imbue.mngr_kanpan.fetcher import collect_data_sources
from imbue.mngr_kanpan.fetcher import compute_section
from imbue.mngr_kanpan.fetcher import load_field_cache
from imbue.mngr_kanpan.fetcher import save_field_cache
from imbue.mngr_kanpan.plugin import _is_source_enabled
from imbue.mngr_kanpan.plugin import kanpan_data_sources
from imbue.mngr_kanpan.testing import make_agent_details
from imbue.mngr_kanpan.testing import make_mngr_ctx
from imbue.mngr_kanpan.testing import make_mngr_ctx_with_config
from imbue.mngr_kanpan.testing import make_mngr_ctx_with_profile_dir
from imbue.mngr_kanpan.testing import make_pr_field

# repo path parsing


def test_parse_ssh_url() -> None:
    assert _parse_github_repo_path("git@github.com:imbue-ai/mngr.git") == "imbue-ai/mngr"


def test_parse_ssh_url_without_git_suffix() -> None:
    assert _parse_github_repo_path("git@github.com:imbue-ai/mngr") == "imbue-ai/mngr"


def test_parse_https_url() -> None:
    assert _parse_github_repo_path("https://github.com/imbue-ai/mngr.git") == "imbue-ai/mngr"


def test_parse_https_url_without_git_suffix() -> None:
    assert _parse_github_repo_path("https://github.com/imbue-ai/mngr") == "imbue-ai/mngr"


def test_parse_non_github_url() -> None:
    assert _parse_github_repo_path("https://gitlab.com/org/repo.git") is None


def test_repo_path_from_labels_with_remote() -> None:
    assert repo_path_from_labels({"remote": "git@github.com:org/repo.git"}) == "org/repo"


def test_repo_path_from_labels_without_remote() -> None:
    assert repo_path_from_labels({}) is None


# compute_section


def test_compute_section_muted() -> None:
    fields: dict[str, FieldValue] = {
        FIELD_MUTED: BoolField(value=True, created=datetime(2026, 1, 1, 0, 0, 1, tzinfo=timezone.utc))
    }
    assert compute_section(fields) == BoardSection.MUTED


def test_compute_section_muted_false() -> None:
    fields: dict[str, FieldValue] = {
        FIELD_MUTED: BoolField(value=False, created=datetime(2026, 1, 1, 0, 0, 2, tzinfo=timezone.utc))
    }
    assert compute_section(fields) == BoardSection.STILL_COOKING


def test_compute_section_no_pr() -> None:
    fields: dict[str, FieldValue] = {}
    assert compute_section(fields) == BoardSection.STILL_COOKING


def test_compute_section_draft_pr() -> None:
    fields: dict[str, FieldValue] = {
        FIELD_PR: make_pr_field(is_draft=True, created=datetime(2026, 1, 1, 0, 0, 3, tzinfo=timezone.utc))
    }
    assert compute_section(fields) == BoardSection.PR_DRAFT


def test_compute_section_merged_pr() -> None:
    fields: dict[str, FieldValue] = {
        FIELD_PR: make_pr_field(state=PrState.MERGED, created=datetime(2026, 1, 1, 0, 0, 4, tzinfo=timezone.utc))
    }
    assert compute_section(fields) == BoardSection.PR_MERGED


def test_compute_section_closed_pr() -> None:
    fields: dict[str, FieldValue] = {
        FIELD_PR: make_pr_field(state=PrState.CLOSED, created=datetime(2026, 1, 1, 0, 0, 5, tzinfo=timezone.utc))
    }
    assert compute_section(fields) == BoardSection.PR_CLOSED


def test_compute_section_open_pr_no_ci() -> None:
    fields: dict[str, FieldValue] = {
        FIELD_PR: make_pr_field(created=datetime(2026, 1, 1, 0, 0, 6, tzinfo=timezone.utc))
    }
    assert compute_section(fields) == BoardSection.PR_BEING_REVIEWED


@pytest.mark.parametrize(
    "ci_status",
    [CiStatus.SUCCESS, CiStatus.FAILURE, CiStatus.PENDING, CiStatus.UNKNOWN],
)
def test_compute_section_open_pr_ignores_ci(ci_status: CiStatus) -> None:
    # Regression: compute_section no longer dispatches on FIELD_CI for open PRs.
    # An open, non-draft PR is always PR_BEING_REVIEWED regardless of CI status;
    # PRS_FAILED is reserved for the "could not load PR data" case (see
    # test_compute_section_pr_fetch_failed below).
    fields: dict[str, FieldValue] = {
        FIELD_PR: make_pr_field(created=datetime(2026, 1, 1, 0, 0, 7, tzinfo=timezone.utc)),
        FIELD_CI: CiField(status=ci_status, created=datetime(2026, 1, 1, 0, 0, 8, tzinfo=timezone.utc)),
    }
    assert compute_section(fields) == BoardSection.PR_BEING_REVIEWED


def test_compute_section_pr_fetch_failed() -> None:
    fields: dict[str, FieldValue] = {
        FIELD_PR: PrFetchFailedField(repo="org/repo", created=datetime(2026, 1, 1, 0, 0, 9, tzinfo=timezone.utc))
    }
    assert compute_section(fields) == BoardSection.PRS_FAILED


def test_compute_section_wrong_muted_type() -> None:
    fields: dict[str, FieldValue] = {
        FIELD_MUTED: StringField(value="yes", created=datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc))
    }
    with pytest.raises(KanpanFieldTypeError, match="Expected BoolField"):
        compute_section(fields)


def test_compute_section_wrong_pr_type() -> None:
    fields: dict[str, FieldValue] = {
        FIELD_PR: StringField(value="oops", created=datetime(2026, 1, 1, 0, 0, 11, tzinfo=timezone.utc))
    }
    with pytest.raises(KanpanFieldTypeError, match="Expected PrField"):
        compute_section(fields)


# _run_data_sources_parallel


class _MockDataSource:
    def __init__(
        self, name: str, result: dict[AgentId, dict[str, FieldValue]], errors: list[str] | None = None
    ) -> None:
        self._name = name
        self._result = result
        self._errors: list[str] = errors or []

    @property
    def name(self) -> str:
        return self._name

    @property
    def is_remote(self) -> bool:
        return False

    @property
    def columns(self) -> dict[str, str]:
        return {}

    @property
    def field_types(self) -> dict[str, TypeAdapter[FieldValue]]:
        return {}

    def compute(
        self,
        agents: object,
        cached_fields: object,
        mngr_ctx: object,
    ) -> tuple[dict[AgentId, dict[str, FieldValue]], list[str]]:
        return self._result, self._errors


class _FailingDataSource:
    @property
    def name(self) -> str:
        return "failing"

    @property
    def is_remote(self) -> bool:
        return False

    @property
    def columns(self) -> dict[str, str]:
        return {}

    @property
    def field_types(self) -> dict[str, TypeAdapter[FieldValue]]:
        return {}

    def compute(
        self,
        agents: object,
        cached_fields: object,
        mngr_ctx: object,
    ) -> tuple[dict[AgentId, dict[str, FieldValue]], list[str]]:
        raise RuntimeError("data source crashed")


def test_run_data_sources_parallel_empty() -> None:
    results, errors = _run_data_sources_parallel([], (), {}, make_mngr_ctx())
    assert results == {}
    assert errors == []


def test_run_data_sources_parallel_single_source() -> None:
    agent = AgentId.generate()
    pr = make_pr_field(created=datetime(2026, 1, 1, 0, 0, 12, tzinfo=timezone.utc))
    source = _MockDataSource("github", {agent: {"pr": pr}})
    results, errors = _run_data_sources_parallel([source], (), {}, make_mngr_ctx())
    assert "github" in results
    assert agent in results["github"]
    assert errors == []


def test_run_data_sources_parallel_source_with_errors() -> None:
    source = _MockDataSource("github", {}, errors=["some error"])
    results, errors = _run_data_sources_parallel([source], (), {}, make_mngr_ctx())
    assert "some error" in errors


def test_run_data_sources_parallel_source_raises_exception() -> None:
    source = _FailingDataSource()
    results, errors = _run_data_sources_parallel([source], (), {}, make_mngr_ctx())
    assert any("failing" in e and "failed" in e for e in errors)


def test_run_data_sources_parallel_multiple_sources() -> None:
    a1 = AgentId.generate()
    pr = make_pr_field(created=datetime(2026, 1, 1, 0, 0, 13, tzinfo=timezone.utc))
    ci = CiField(status=CiStatus.SUCCESS, created=datetime(2026, 1, 1, 0, 0, 14, tzinfo=timezone.utc))
    s1 = _MockDataSource("github", {a1: {"pr": pr}})
    s2 = _MockDataSource("git_info", {a1: {"ci": ci}})
    results, errors = _run_data_sources_parallel([s1, s2], (), {}, make_mngr_ctx())
    assert "github" in results
    assert "git_info" in results
    assert errors == []


# _get_local_work_dir


def test_get_local_work_dir_local_agent_with_existing_dir(tmp_path: Path) -> None:
    agent = make_agent_details(name="agent-1", provider_name="local", work_dir=tmp_path)
    result = _get_local_work_dir(agent)
    assert result == tmp_path


def test_get_local_work_dir_local_agent_nonexistent_dir() -> None:
    agent = make_agent_details(
        name="agent-1",
        provider_name="local",
        work_dir=Path("/nonexistent/path/that/does/not/exist"),
    )
    result = _get_local_work_dir(agent)
    assert result is None


def test_get_local_work_dir_remote_agent() -> None:
    agent = make_agent_details(name="agent-1", provider_name="modal")
    result = _get_local_work_dir(agent)
    assert result is None


# _waiting_reason


@pytest.mark.parametrize(
    ("plugin", "expected"),
    (
        pytest.param(
            {"kanpan": {"muted": True}, "claude": {"waiting_reason": "PERMISSIONS"}},
            WaitingReason.PERMISSIONS,
            id="published-as-its-value",
        ),
        pytest.param(
            {"grok": {"waiting_reason": WaitingReason.END_OF_TURN}},
            WaitingReason.END_OF_TURN,
            id="published-as-the-enum",
        ),
        pytest.param({"kanpan": {"muted": True}}, None, id="no-harness-namespace"),
        pytest.param({}, None, id="no-plugin-fields"),
    ),
)
def test_waiting_reason_reads_whichever_plugin_namespace_publishes_one(
    plugin: dict[str, Any], expected: WaitingReason | None
) -> None:
    assert _waiting_reason(make_agent_details(plugin=plugin)) == expected


# collect_data_sources


def _make_mock_mngr_ctx(config: KanpanPluginConfig, sources: list[object]) -> MngrContext:
    """Build a minimal mock MngrContext for collect_data_sources tests."""
    hook = SimpleNamespace(kanpan_data_sources=lambda **kw: [sources])
    pm = SimpleNamespace(hook=hook)
    return SimpleNamespace(  # ty: ignore[invalid-return-type]
        get_plugin_config=lambda name, cls: config,
        pm=pm,
    )


def test_collect_data_sources_returns_all_enabled() -> None:
    source = _MockDataSource("github", {})
    ctx = _make_mock_mngr_ctx(KanpanPluginConfig(), [source])
    sources = collect_data_sources(ctx)
    assert any(s.name == "github" for s in sources)


def test_collect_data_sources_skips_none_results() -> None:
    hook = SimpleNamespace(kanpan_data_sources=lambda **kw: [None])
    pm = SimpleNamespace(hook=hook)
    ctx: MngrContext = SimpleNamespace(  # ty: ignore[invalid-assignment]
        get_plugin_config=lambda name, cls: KanpanPluginConfig(),
        pm=pm,
    )
    sources = collect_data_sources(ctx)
    assert sources == []


# plugin._is_source_enabled / kanpan_data_sources


def test_plugin_kanpan_data_sources_default() -> None:
    ctx = make_mngr_ctx_with_config(KanpanPluginConfig())
    result = kanpan_data_sources(mngr_ctx=ctx)
    assert result is not None
    names = [s.name for s in result]
    assert "repo_paths" in names
    assert "git_info" in names
    assert "github" in names


def test_is_source_enabled_default() -> None:
    config = KanpanPluginConfig()
    assert _is_source_enabled(config, "github") is True


def test_is_source_enabled_dict_disabled() -> None:
    config = KanpanPluginConfig(data_sources={"github": {"enabled": False}})
    assert _is_source_enabled(config, "github") is False


def test_is_source_enabled_dict_enabled() -> None:
    config = KanpanPluginConfig(data_sources={"github": {"enabled": True}})
    assert _is_source_enabled(config, "github") is True


def test_is_source_enabled_dict_missing_enabled_defaults_true() -> None:
    """A raw dict without an 'enabled' key defaults to True (source-specific fields only)."""
    config = KanpanPluginConfig(data_sources={"github": {"pr": True}})
    assert _is_source_enabled(config, "github") is True


def test_plugin_excludes_disabled_github() -> None:
    config = KanpanPluginConfig(data_sources={"github": {"enabled": False}})
    ctx = make_mngr_ctx_with_config(config)
    result = kanpan_data_sources(mngr_ctx=ctx)
    assert result is not None
    assert not any(s.name == "github" for s in result)


def test_plugin_excludes_disabled_repo_paths() -> None:
    config = KanpanPluginConfig(data_sources={"repo_paths": {"enabled": False}})
    ctx = make_mngr_ctx_with_config(config)
    result = kanpan_data_sources(mngr_ctx=ctx)
    assert result is not None
    assert not any(s.name == "repo_paths" for s in result)


def test_plugin_kanpan_data_sources_with_shell_commands() -> None:
    config = KanpanPluginConfig(
        shell_commands={"my_cmd": {"name": "My Command", "header": "CMD", "command": "echo hi"}}
    )
    ctx = make_mngr_ctx_with_config(config)
    result = kanpan_data_sources(mngr_ctx=ctx)
    assert result is not None
    names = [s.name for s in result]
    assert "shell_my_cmd" in names


def test_plugin_kanpan_data_sources_with_github_config() -> None:
    config = KanpanPluginConfig(data_sources={"github": {"pr": True}})
    ctx = make_mngr_ctx_with_config(config)
    result = kanpan_data_sources(mngr_ctx=ctx)
    assert result is not None
    assert any(s.name == "github" for s in result)


def test_plugin_kanpan_data_sources_from_loader_path() -> None:
    """Regression: loader uses model_construct, so configs may reach the plugin via that path."""
    config = KanpanPluginConfig.model_construct(
        data_sources={"github": {"enabled": False}},
        shell_commands={},
        columns={},
    )
    ctx = make_mngr_ctx_with_config(config)
    result = kanpan_data_sources(mngr_ctx=ctx)
    assert result is not None
    assert not any(s.name == "github" for s in result)


# save_field_cache / load_field_cache


def _make_mock_data_source(field_key: str, field_type: type[FieldValue]) -> KanpanDataSource:
    return SimpleNamespace(  # ty: ignore[invalid-return-type]
        field_types={field_key: TypeAdapter(field_type)},
    )


def test_save_field_cache_writes_json(tmp_path: Path) -> None:
    """save_field_cache creates a JSON file under profile_dir/kanpan/."""
    ctx = make_mngr_ctx_with_profile_dir(tmp_path)
    agent_id = AgentId.generate()
    cached: dict[AgentId, dict[str, FieldValue]] = {
        agent_id: {"pr_count": StringField(value="3", created=datetime(2026, 1, 1, 0, 0, 15, tzinfo=timezone.utc))},
    }
    save_field_cache(ctx, cached)
    cache_file = tmp_path / "kanpan" / "field_cache.json"
    assert cache_file.exists()


def test_load_field_cache_returns_empty_when_no_file(tmp_path: Path) -> None:
    """load_field_cache returns empty dict when the cache file does not exist."""
    ctx = make_mngr_ctx_with_profile_dir(tmp_path)
    result = load_field_cache(ctx, [])
    assert result == {}


def test_save_load_field_cache_roundtrip(tmp_path: Path) -> None:
    """Fields saved with save_field_cache are correctly restored by load_field_cache."""
    ctx = make_mngr_ctx_with_profile_dir(tmp_path)
    agent_id = AgentId.generate()
    created = datetime(2026, 1, 1, 0, 0, 16, tzinfo=timezone.utc)
    original: dict[AgentId, dict[str, FieldValue]] = {
        agent_id: {"status": StringField(value="hello", created=created)},
    }
    data_sources = [_make_mock_data_source("status", StringField)]
    save_field_cache(ctx, original)
    loaded = load_field_cache(ctx, data_sources)
    assert agent_id in loaded
    field = loaded[agent_id]["status"]
    assert isinstance(field, StringField)
    assert field.value == "hello"
    assert field.created == created


def test_save_load_field_cache_polymorphic_slot_roundtrip(tmp_path: Path) -> None:
    """A slot can hold any of several FieldValue subclasses (e.g. FIELD_PR can hold
    PrField, CreatePrUrlField, or PrFetchFailedField). All declared classes for a
    slot must round-trip through the cache, regardless of which one was last persisted.
    """
    ctx = make_mngr_ctx_with_profile_dir(tmp_path)
    a1 = AgentId.generate()
    a2 = AgentId.generate()
    a3 = AgentId.generate()
    original: dict[AgentId, dict[str, FieldValue]] = {
        a1: {FIELD_PR: make_pr_field(number=42, created=datetime(2026, 1, 1, 0, 0, 17, tzinfo=timezone.utc))},
        a2: {
            FIELD_PR: CreatePrUrlField(
                url="https://example.com/compare", created=datetime(2026, 1, 1, 0, 0, 18, tzinfo=timezone.utc)
            )
        },
        a3: {
            FIELD_PR: PrFetchFailedField(repo="org/repo", created=datetime(2026, 1, 1, 0, 0, 19, tzinfo=timezone.utc))
        },
    }
    save_field_cache(ctx, original)

    data_sources = [GitHubDataSource(config=GitHubDataSourceConfig(conflicts=False, unresolved=False))]
    loaded = load_field_cache(ctx, data_sources)

    assert isinstance(loaded[a1][FIELD_PR], type(original[a1][FIELD_PR]))
    assert loaded[a1][FIELD_PR] == original[a1][FIELD_PR]
    assert isinstance(loaded[a2][FIELD_PR], CreatePrUrlField)
    assert loaded[a2][FIELD_PR] == original[a2][FIELD_PR]
    assert isinstance(loaded[a3][FIELD_PR], PrFetchFailedField)
    assert loaded[a3][FIELD_PR] == original[a3][FIELD_PR]


def test_load_field_cache_returns_empty_on_corrupt_json(tmp_path: Path) -> None:
    """load_field_cache returns empty dict when the cache file contains invalid JSON."""
    cache_dir = tmp_path / "kanpan"
    cache_dir.mkdir(parents=True)
    (cache_dir / "field_cache.json").write_text("not valid json {{{")
    ctx = make_mngr_ctx_with_profile_dir(tmp_path)
    result = load_field_cache(ctx, [])
    assert result == {}


def test_load_field_cache_returns_empty_on_non_utf8_bytes(tmp_path: Path) -> None:
    """A cache file with non-utf8 bytes (e.g. partial write) must not crash the TUI."""
    cache_dir = tmp_path / "kanpan"
    cache_dir.mkdir(parents=True)
    # 0xFF is not a valid utf-8 start byte
    (cache_dir / "field_cache.json").write_bytes(b"\xff\xfe\x00bad")
    ctx = make_mngr_ctx_with_profile_dir(tmp_path)
    result = load_field_cache(ctx, [])
    assert result == {}


def test_load_field_cache_returns_empty_on_top_level_non_dict_json(tmp_path: Path) -> None:
    """load_field_cache returns empty dict when the cache JSON parses but isn't a dict at the top level."""
    cache_dir = tmp_path / "kanpan"
    cache_dir.mkdir(parents=True)
    (cache_dir / "field_cache.json").write_text("[]")
    ctx = make_mngr_ctx_with_profile_dir(tmp_path)
    result = load_field_cache(ctx, [])
    assert result == {}


def test_load_field_cache_returns_empty_on_invalid_agent_id(tmp_path: Path) -> None:
    """load_field_cache returns empty dict when a top-level key is not a valid AgentId.

    A pre-existing cache file was keyed by AgentName before this migration, and a
    name is not a valid AgentId format, so AgentId(...) raises InvalidRandomIdError.
    load_field_cache must swallow that and return {} -- a dropped stale cache
    triggers a correct full refetch, since the cache is only a performance
    optimization.

    The payload here must be non-empty and validate against the supplied
    adapters -- otherwise deserialize_fields returns {} and the
    ``if agent_fields:`` guard short-circuits before AgentId(...) is
    even called, which would not exercise the swallow path.
    """
    cache_dir = tmp_path / "kanpan"
    cache_dir.mkdir(parents=True)
    pr_payload = make_pr_field(created=datetime(2026, 1, 1, 0, 0, 20, tzinfo=timezone.utc)).model_dump(mode="json")
    # 'my-old-agent' is a valid AgentName (the old cache key format) but not a
    # valid AgentId, so AgentId("my-old-agent") raises. The PR payload makes
    # deserialize_fields return a non-empty dict so that the AgentId(...)
    # constructor is actually reached.
    cache_data = {"my-old-agent": {FIELD_PR: pr_payload}}
    (cache_dir / "field_cache.json").write_text(json.dumps(cache_data))
    ctx = make_mngr_ctx_with_profile_dir(tmp_path)
    data_sources = [GitHubDataSource(config=GitHubDataSourceConfig(conflicts=False, unresolved=False))]
    result = load_field_cache(ctx, data_sources)
    assert result == {}


def test_load_field_cache_skips_unknown_types(tmp_path: Path) -> None:
    """load_field_cache drops cache entries whose field key is not declared by any
    data source's ``field_types`` adapter map. With no data sources passed in there
    are no adapters, so every saved field key is unknown and the result is empty.
    """
    ctx = make_mngr_ctx_with_profile_dir(tmp_path)
    agent_id = AgentId.generate()
    original: dict[AgentId, dict[str, FieldValue]] = {
        agent_id: {"status": StringField(value="hello", created=datetime(2026, 1, 1, 0, 0, 21, tzinfo=timezone.utc))},
    }
    save_field_cache(ctx, original)
    # No data sources -> no field-key adapters, so every saved key is unknown and dropped.
    loaded = load_field_cache(ctx, [])
    assert loaded == {}


def test_load_field_cache_drops_legacy_entries_missing_created(tmp_path: Path) -> None:
    """A legacy cache entry without `created` is silently dropped on load.

    Other valid entries in the same file load normally.
    """
    ctx = make_mngr_ctx_with_profile_dir(tmp_path)
    cache_dir = tmp_path / "kanpan"
    cache_dir.mkdir(parents=True)
    legacy_id = AgentId.generate()
    fresh_id = AgentId.generate()
    # Hand-craft a cache file with one legacy entry (no created) and one fresh
    # entry. Using the post-`kind` wire format directly: per-field deserialize
    # via the StringField TypeAdapter, which rejects payloads missing required
    # fields (validation error, dropped silently).
    cache_payload = {
        str(legacy_id): {
            "status": {"kind": "string", "value": "old"},
        },
        str(fresh_id): {
            "status": {
                "kind": "string",
                "value": "new",
                "created": datetime(2026, 1, 1, 0, 0, 22, tzinfo=timezone.utc).isoformat(),
            },
        },
    }
    (cache_dir / "field_cache.json").write_text(json.dumps(cache_payload))
    data_sources = [_make_mock_data_source("status", StringField)]
    loaded = load_field_cache(ctx, data_sources)
    assert legacy_id not in loaded
    fresh = loaded[fresh_id]["status"]
    assert isinstance(fresh, StringField)
    assert fresh.value == "new"


def test_save_field_cache_swallows_errors(tmp_path: Path) -> None:
    """save_field_cache does not raise even when the write fails."""
    readonly_dir = tmp_path / "readonly"
    readonly_dir.mkdir()
    readonly_dir.chmod(0o444)
    ctx = make_mngr_ctx_with_profile_dir(readonly_dir / "subdir_that_cannot_exist")
    try:
        save_field_cache(ctx, {})
    finally:
        readonly_dir.chmod(0o755)
