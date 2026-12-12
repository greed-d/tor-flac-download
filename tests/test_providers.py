"""Tests for building providers from configuration."""

from __future__ import annotations

import pytest

from flacdl.config import SearchConfig, SearchProvider
from flacdl.search.piratebay import PirateBayProvider
from flacdl.search.providers import build_provider, build_providers
from flacdl.search.x1337 import X1337Provider


def test_builds_each_known_provider() -> None:
    config = SearchConfig()

    assert isinstance(build_provider("1337x", config), X1337Provider)
    assert isinstance(build_provider("ThePirateBay", config), PirateBayProvider)


def test_unknown_provider_lists_the_known_ones() -> None:
    with pytest.raises(ValueError) as excinfo:
        build_provider("rarbg", SearchConfig())

    message = str(excinfo.value)
    assert "1337x" in message and "thepiratebay" in message


def test_primary_comes_first_then_fallbacks() -> None:
    config = SearchConfig(fallback_providers=("thepiratebay",))

    providers = build_providers(config)

    assert [provider.name for provider in providers] == ["1337x", "thepiratebay"]


def test_duplicate_providers_are_collapsed() -> None:
    config = SearchConfig(
        provider=SearchProvider.THEPIRATEBAY,
        fallback_providers=("thepiratebay", "1337x"),
    )

    providers = build_providers(config)

    assert [provider.name for provider in providers] == ["thepiratebay", "1337x"]
