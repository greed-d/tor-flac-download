"""Tests for the 1337x provider wrapper (no network access)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from flacdl.errors import SearchError
from flacdl.search.x1337 import X1337Provider, parse_size


@dataclass
class FakeItem:
    name: str
    torrent_id: str
    seeders: str = "10"
    leechers: str = "1"
    size: str = "100 MB"
    time: str = "1 year ago"
    uploader: str = "uploader"
    url: str = "https://1337x.to/torrent/1/"


@dataclass
class FakePage:
    items: list[FakeItem] = field(default_factory=list)


@dataclass
class FakeInfo:
    magnet_link: str | None = "magnet:?xt=urn:btih:abc"


class FakeClient:
    """Stand-in for ``py1337x.Py1337x``."""

    def __init__(
        self,
        pages: list[Any] | None = None,
        *,
        info: Any = None,
        failures: int = 0,
    ) -> None:
        self.pages = list(pages or [])
        self.info_result = info if info is not None else FakeInfo()
        self.failures = failures
        self.search_calls: list[tuple[str, dict[str, Any]]] = []
        self.info_calls: list[str] = []

    def search(self, query: str, **kwargs: Any) -> Any:
        self.search_calls.append((query, kwargs))
        if self.failures:
            self.failures -= 1
            raise RuntimeError("boom")
        return self.pages.pop(0) if self.pages else FakePage()

    def info(self, *, torrent_id: str) -> Any:
        self.info_calls.append(torrent_id)
        if isinstance(self.info_result, Exception):
            raise self.info_result
        return self.info_result


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def provider(client: FakeClient, clock: FakeClock | None = None, **kwargs: Any) -> X1337Provider:
    clock = clock or FakeClock()
    return X1337Provider(
        client=client, sleep=clock.sleep, clock=clock.clock, request_delay=0.0, **kwargs
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1.4 GB", 1_400_000_000),
        ("700 MB", 700_000_000),
        ("10.5 GiB", 11_274_289_152),
        ("1,2 GB", 1_200_000_000),
        ("512 KB", 512_000),
        ("2 TB", 2_000_000_000_000),
        ("", None),
        ("unknown", None),
    ],
)
def test_parse_size(text: str, expected: int | None) -> None:
    assert parse_size(text) == expected


def test_search_converts_rows() -> None:
    item = FakeItem(
        name="Beyonce - Halo [FLAC]",
        torrent_id="42",
        seeders="1,234",
        leechers="7",
        size="1.4 GB",
        uploader="someone",
    )
    client = FakeClient([FakePage([item])])

    results = provider(client).search("beyonce halo", limit=10)

    assert len(results) == 1
    result = results[0]
    assert result.name == "Beyonce - Halo [FLAC]"
    assert result.torrent_id == "42"
    assert result.seeders == 1234
    assert result.leechers == 7
    assert result.size == "1.4 GB"
    assert result.size_bytes == 1_400_000_000
    assert result.uploader == "someone"
    assert result.source == "1337x"
    assert result.key == ("1337x", "42")


def test_search_passes_category_sorting_and_limit() -> None:
    items = [FakeItem(name=f"Album {index}", torrent_id=str(index)) for index in range(5)]
    client = FakeClient([FakePage(items)])

    results = provider(client).search("album", limit=2)

    assert [result.torrent_id for result in results] == ["0", "1"]
    ((query, kwargs),) = client.search_calls
    assert query == "album"
    assert kwargs["category"] == "music"
    assert kwargs["sort_by"] == "seeders"


def test_search_ignores_blank_queries() -> None:
    client = FakeClient()

    assert provider(client).search("   ") == []
    assert client.search_calls == []


def test_unknown_category_is_rejected() -> None:
    with pytest.raises(ValueError, match="category"):
        provider(FakeClient(), category="not-a-category")


def test_retries_then_succeeds() -> None:
    clock = FakeClock()
    client = FakeClient([FakePage([FakeItem(name="Song", torrent_id="1")])], failures=2)

    results = provider(client, clock, max_retries=3).search("song")

    assert len(results) == 1
    assert len(client.search_calls) == 3
    # Exponential backoff was applied between attempts.
    assert clock.sleeps == [0.5, 1.0]


def test_failure_after_retries_raises_search_error() -> None:
    client = FakeClient(failures=99)

    with pytest.raises(SearchError, match="failed after 2 attempt"):
        provider(client, max_retries=1).search("song")


def test_rate_limit_spaces_requests() -> None:
    clock = FakeClock()
    client = FakeClient([FakePage([]), FakePage([])])
    subject = X1337Provider(client=client, sleep=clock.sleep, clock=clock.clock, request_delay=2.0)

    subject.search("one")
    subject.search("two")

    assert clock.sleeps == [2.0]


def test_resolve_magnet_uses_existing_link() -> None:
    from flacdl.models import TorrentResult

    client = FakeClient()
    result = TorrentResult(name="Song", torrent_id="1", magnet_link="magnet:?xt=urn:btih:already")

    assert provider(client).resolve_magnet(result) == "magnet:?xt=urn:btih:already"
    assert client.info_calls == []


def test_resolve_magnet_fetches_detail_page() -> None:
    client = FakeClient(info=FakeInfo(magnet_link="magnet:?xt=urn:btih:fresh"))
    from flacdl.models import TorrentResult

    magnet = provider(client).resolve_magnet(TorrentResult(name="Song", torrent_id="9"))

    assert magnet == "magnet:?xt=urn:btih:fresh"
    assert client.info_calls == ["9"]


def test_resolve_magnet_rejects_missing_link() -> None:
    client = FakeClient(info=FakeInfo(magnet_link=None))
    from flacdl.models import TorrentResult

    with pytest.raises(SearchError, match="no usable magnet"):
        provider(client).resolve_magnet(TorrentResult(name="Song", torrent_id="9"))


def test_from_config_uses_search_settings() -> None:
    from flacdl.config import SearchConfig

    config = SearchConfig(search_timeout=11.0, request_delay=0.25, max_retries=1, category="tv")
    subject = X1337Provider.from_config(config)

    assert subject._timeout == 11.0
    assert subject._request_delay == 0.25
    assert subject._max_retries == 1
    assert subject._category == "tv"


# -- anti-bot detection ------------------------------------------------------------
@dataclass
class FakeResponse:
    status_code: int = 403
    text: str = "<html><title>Just a moment...</title></html>"


@dataclass
class FakeBuilder:
    def sanitize_query(self, query: str) -> str:
        return query

    def sanitize_category(self, category: str) -> str:
        return category

    def build_search_url(
        self, query: str, page: int, category: str, sort_by: str, order: str
    ) -> str:
        return f"https://1337x.example/search/{query}/{page}"


class FakeSession:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.calls: list[str] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(url)
        return self.response


def blocked_client(response: FakeResponse) -> tuple[FakeClient, FakeSession]:
    client = FakeClient([FakePage([]), FakePage([]), FakePage([])])
    session = FakeSession(response)
    client.requests = session  # type: ignore[attr-defined]
    client.url_builder = FakeBuilder()  # type: ignore[attr-defined]
    return client, session


def test_blocked_site_raises_instead_of_reporting_no_results() -> None:
    client, session = blocked_client(FakeResponse(403, "Just a moment..."))

    with pytest.raises(SearchError, match="blocking automated requests"):
        provider(client).search("beyonce halo")

    assert len(session.calls) == 1


def test_block_is_remembered_for_the_rest_of_the_run() -> None:
    client, session = blocked_client(FakeResponse(403, "Just a moment..."))
    subject = provider(client)

    with pytest.raises(SearchError):
        subject.search("one")

    searches_before = len(client.search_calls)
    with pytest.raises(SearchError, match="anti-bot"):
        subject.search("two")

    # No further requests were made to the blocked site.
    assert len(client.search_calls) == searches_before
    assert len(session.calls) == 1


def test_genuinely_empty_results_are_not_treated_as_blocking() -> None:
    client, _ = blocked_client(FakeResponse(200, "<html>No results.</html>"))

    assert provider(client).search("obscure track") == []


def test_challenge_marker_is_detected_even_with_status_200() -> None:
    client, _ = blocked_client(FakeResponse(200, "<title>Just a moment...</title>"))

    with pytest.raises(SearchError, match="anti-bot challenge"):
        provider(client).search("beyonce halo")
