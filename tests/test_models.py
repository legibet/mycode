"""Tests for bundled model metadata lookup."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import mycode.models as models
from mycode.models import resolve_model_metadata


@pytest.fixture
def write_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[dict[str, object]], None]]:
    with monkeypatch.context() as scoped:

        def _write(catalog: dict[str, object]) -> None:
            path = tmp_path / "models_catalog.json"
            path.write_text(json.dumps(catalog), encoding="utf-8")
            scoped.setattr(models, "_MODELS_CATALOG_PATH", path)
            models.load_models_catalog.cache_clear()

        models.load_models_catalog.cache_clear()
        yield _write
    models.load_models_catalog.cache_clear()


def test_bundled_catalog_loads_and_resolves_known_model() -> None:
    models.load_models_catalog.cache_clear()
    catalog = models.load_models_catalog()
    assert catalog

    metadata = resolve_model_metadata(provider="anthropic", model="claude-sonnet-4-6")

    assert metadata.provider == "anthropic"
    assert metadata.model == "claude-sonnet-4-6"
    assert metadata.context_window is not None
    assert metadata.context_window > 0
    assert metadata.max_output_tokens is not None
    assert metadata.max_output_tokens > 0
    assert metadata.reasoning_efforts
    assert metadata.pricing is not None
    assert metadata.pricing["input"] > 0
    assert metadata.pricing["output"] > 0


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("deepseek", "deepseek-chat"),
        ("openai_chat", "deepseek-chat"),
        ("openai_chat", "deepseek/deepseek-chat"),
        ("openrouter", "deepseek/deepseek-chat"),
    ],
)
def test_resolve_model_metadata_matches_official_model_for_any_provider(
    write_catalog: Callable[[dict[str, object]], None],
    provider: str,
    model: str,
) -> None:
    write_catalog(
        {
            "models": {
                "deepseek-chat": {
                    "context_window": 128_000,
                    "max_output_tokens": 8_192,
                    "reasoning_efforts": ["low", "high"],
                    "cost": {"input": 0.14, "output": 0.28},
                }
            },
        }
    )

    metadata = resolve_model_metadata(provider=provider, model=model)

    assert metadata.provider == provider
    assert metadata.model == model
    assert metadata.context_window == 128_000
    assert metadata.max_output_tokens == 8_192
    assert metadata.reasoning_efforts == ("low", "high")
    assert metadata.pricing == {"input": 0.14, "output": 0.28}


def test_catalog_pricing_tiers_keep_the_public_json_shape(
    write_catalog: Callable[[dict[str, object]], None],
) -> None:
    write_catalog(
        {
            "models": {
                "gpt-5": {
                    "cost": {
                        "input": 1.0,
                        "tiers": [{"size": 200_000, "input": 2.0}],
                    }
                }
            },
        }
    )

    metadata = resolve_model_metadata(provider="openai", model="gpt-5")

    assert metadata.pricing == {"input": 1.0, "tiers": [{"size": 200_000, "input": 2.0}]}
