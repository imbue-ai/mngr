from pathlib import Path
from typing import Final

import pytest

from imbue.mngr_usage.data_types import TokenSnapshot
from imbue.mngr_usage.pricing import FAST_MODE_MODELS
from imbue.mngr_usage.pricing import MODEL_PRICING
from imbue.mngr_usage.pricing import ModelPricingError
from imbue.mngr_usage.pricing import compute_cost
from imbue.mngr_usage.pricing import load_model_prices


def test_compute_cost_matches_live_pi_reported_total() -> None:
    # The exact token counts + cost from a live pi (claude-opus-4-8) cache-hit
    # turn. pi computed total=0.00488275 client-side; our table must reproduce
    # it to the digit, anchoring the curated prices to an observed ground truth.
    tokens = TokenSnapshot(input=2, output=7, cache_read=9133, cache_creation=21)
    assert compute_cost("anthropic/claude-opus-4-8", tokens) == pytest.approx(0.00488275)


def test_compute_cost_sums_each_bucket_at_its_own_rate() -> None:
    # 1M tokens in each bucket so each price surfaces as a whole-dollar figure.
    one_million = TokenSnapshot(input=1_000_000, output=1_000_000, cache_read=1_000_000, cache_creation=1_000_000)
    # Opus: 5 (input) + 25 (output) + 0.5 (cache_read) + 6.25 (cache_creation).
    assert compute_cost("anthropic/claude-opus-4-8", one_million) == pytest.approx(36.75)


def test_a_cache_write_bills_at_the_input_rate_on_a_model_with_no_cache_write_rate() -> None:
    one_million_written = TokenSnapshot(cache_creation=1_000_000)
    assert MODEL_PRICING["openai/gpt-5"].cache_creation_input_token_cost is None
    assert compute_cost("openai/gpt-5", one_million_written) == pytest.approx(1.25)
    assert compute_cost("xai/grok-4.7", one_million_written) == pytest.approx(2.0)


def test_a_cache_write_bills_at_the_cache_write_rate_on_a_model_that_has_one() -> None:
    assert compute_cost("openai/gpt-6.1-sol", TokenSnapshot(cache_creation=1_000_000)) == pytest.approx(2.5)


# Every model codex's bundled catalog has listed through 0.179.0, less those litellm's map has
# no rate for (codex-auto-review, gpt-5-codex-mini, gpt-oss-120b, gpt-oss-20b).
_CODEX_CATALOG_MODELS: Final[tuple[str, ...]] = (
    "gpt-6.3-astra",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6-astra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-daybreak-blue-latest",
    "gpt-daybreak-red-latest",
    "gpt-5.5",
    "gpt-5.4",
    "gpt-5.4-mini",
    "gpt-5.3-codex",
    "gpt-5.2-codex",
    "gpt-5.2",
    "gpt-5.1-codex-max",
    "gpt-5.1-codex",
    "gpt-5.1-codex-mini",
    "gpt-5.1",
    "gpt-5-codex",
    "gpt-5",
)


@pytest.mark.parametrize("codex_model", _CODEX_CATALOG_MODELS)
def test_every_model_in_codex_catalog_is_priced_under_its_openai_key(codex_model: str) -> None:
    assert compute_cost(f"openai/{codex_model}", TokenSnapshot(input=1_000_000)) is not None


def test_compute_cost_unknown_model_is_none_not_zero() -> None:
    tokens = TokenSnapshot(input=100, output=100, cache_read=0, cache_creation=0)
    assert compute_cost("openai/gpt-does-not-exist", tokens) is None
    # An unqualified (provider-less) key must not resolve against the canonical table.
    assert compute_cost("claude-opus-4-8", tokens) is None


def test_compute_cost_all_none_tokens_is_zero_for_known_model() -> None:
    assert compute_cost("anthropic/claude-opus-4-8", TokenSnapshot()) == pytest.approx(0.0)


def test_all_pricing_keys_are_provider_qualified() -> None:
    # The canonical key is "<provider>/<model>"; a bare model name must not appear.
    for key in MODEL_PRICING:
        assert "/" in key, f"pricing key {key!r} is not provider-qualified"


def test_fast_mode_costs_twice_standard_in_every_bucket() -> None:
    # 1M tokens in each bucket, as above, so each fast-mode rate surfaces as a whole-dollar figure:
    # 10 (input) + 50 (output) + 1 (cache_read) + 12.50 (cache_creation). The cache rates are
    # multiples of the input rate, so they double along with it rather than staying at standard.
    one_million = TokenSnapshot(input=1_000_000, output=1_000_000, cache_read=1_000_000, cache_creation=1_000_000)
    assert compute_cost("anthropic/claude-opus-4-8", one_million, is_fast_mode=True) == pytest.approx(73.5)


def test_fast_mode_on_a_model_that_cannot_serve_it_is_unpriced() -> None:
    # Sonnet and Haiku reject the speed parameter outright, so this should never arise -- but
    # falling back to the standard rate would silently report half of a real fast-mode bill.
    tokens = TokenSnapshot(input=10_000, output=2_000)
    assert compute_cost("anthropic/claude-sonnet-4-6", tokens, is_fast_mode=True) is None
    assert compute_cost("anthropic/claude-sonnet-4-6", tokens) is not None


@pytest.mark.parametrize(
    "model, expected_cost",
    [
        # 4 (input) + 20 (output) + 0.2 (cache_read) + 5 (cache_creation).
        ("anthropic/claude-opus-5-6", 29.2),
        # 2 (input) + 10 (output) + 0.1 (cache_read) + 2.5 (cache_creation).
        ("anthropic/claude-sonnet-5-6", 14.6),
    ],
)
def test_opus_5_6_and_sonnet_5_6_are_priced_without_fast_mode(model: str, expected_cost: float) -> None:
    one_million = TokenSnapshot(input=1_000_000, output=1_000_000, cache_read=1_000_000, cache_creation=1_000_000)
    assert compute_cost(model, one_million) == pytest.approx(expected_cost)
    assert compute_cost(model, one_million, is_fast_mode=True) is None


def test_every_fast_mode_model_is_also_priced_at_standard_rates() -> None:
    # A model that can serve fast mode also serves standard requests, so a fast-only entry would
    # leave its ordinary traffic unpriced.
    for key in FAST_MODE_MODELS:
        assert key in MODEL_PRICING, f"{key!r} can serve fast mode but has no standard price"


def test_load_model_prices_rejects_a_zero_input_rate(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.toml"
    table_path.write_text(
        '["anthropic/claude-opus-5"]\n'
        "input_cost_per_token = 0.0\n"
        "output_cost_per_token = 2.5e-05\n"
        "cache_read_input_token_cost = 5e-07\n"
        "cache_creation_input_token_cost = 6.25e-06\n"
    )

    with pytest.raises(ModelPricingError, match="Invalid price entry"):
        load_model_prices(table_path)


def test_load_model_prices_reads_an_entry_with_no_cache_write_rate(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.toml"
    table_path.write_text(
        '["openai/gpt-5"]\n'
        "input_cost_per_token = 1.25e-06\n"
        "output_cost_per_token = 1e-05\n"
        "cache_read_input_token_cost = 1.25e-07\n"
    )

    prices = load_model_prices(table_path)["openai/gpt-5"]

    assert prices.cache_creation_input_token_cost is None
    assert prices.cache_write_cost_per_token == 1.25e-06


def test_load_model_prices_rejects_a_zero_cache_write_rate(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.toml"
    table_path.write_text(
        '["openai/gpt-5"]\n'
        "input_cost_per_token = 1.25e-06\n"
        "output_cost_per_token = 1e-05\n"
        "cache_read_input_token_cost = 1.25e-07\n"
        "cache_creation_input_token_cost = 0.0\n"
    )

    with pytest.raises(ModelPricingError, match="Invalid price entry"):
        load_model_prices(table_path)


def test_load_model_prices_rejects_an_unqualified_key(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.toml"
    table_path.write_text(
        "[claude-opus-5]\n"
        "input_cost_per_token = 5e-06\n"
        "output_cost_per_token = 2.5e-05\n"
        "cache_read_input_token_cost = 5e-07\n"
        "cache_creation_input_token_cost = 6.25e-06\n"
    )

    with pytest.raises(ModelPricingError, match="claude-opus-5"):
        load_model_prices(table_path)


def test_load_model_prices_rejects_an_entry_missing_a_bucket(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.toml"
    table_path.write_text('["anthropic/claude-opus-5"]\ninput_cost_per_token = 5e-06\n')

    with pytest.raises(ModelPricingError, match="Invalid price entry"):
        load_model_prices(table_path)


def test_load_model_prices_rejects_malformed_toml(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.toml"
    table_path.write_text('["anthropic/claude-opus-5"\ninput_cost_per_token = \n')

    with pytest.raises(ModelPricingError, match="Invalid TOML"):
        load_model_prices(table_path)


def test_load_model_prices_reports_a_missing_table_rather_than_pricing_nothing(tmp_path: Path) -> None:
    with pytest.raises(ModelPricingError, match="Cannot read"):
        load_model_prices(tmp_path / "absent.toml")
