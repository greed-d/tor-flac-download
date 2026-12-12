"""Build search providers from configuration."""

from __future__ import annotations

from flacdl.config import SearchConfig
from flacdl.search.base import SearchProvider
from flacdl.search.piratebay import PirateBayProvider
from flacdl.search.x1337 import X1337Provider

__all__ = ["build_provider", "build_providers"]


def build_provider(name: str, config: SearchConfig) -> SearchProvider:
    """Instantiate one provider by configured name."""
    key = name.strip().lower()
    if key == X1337Provider.name:
        return X1337Provider.from_config(config)
    if key == PirateBayProvider.name:
        return PirateBayProvider.from_config(config)
    known = ", ".join(sorted({X1337Provider.name, PirateBayProvider.name}))
    raise ValueError(f"unknown search provider {name!r}; known providers: {known}")


def build_providers(config: SearchConfig) -> list[SearchProvider]:
    """Primary provider first, then configured fallbacks (duplicates removed)."""
    names = [config.provider.value, *config.fallback_providers]
    ordered: list[str] = []
    for name in names:
        normalised = name.strip().lower()
        if normalised not in ordered:
            ordered.append(normalised)
    return [build_provider(name, config) for name in ordered]
