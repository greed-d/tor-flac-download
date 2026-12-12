"""Tests for the Pirate Bay (apibay.org) provider."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from flacdl.config import SearchConfig
from flacdl.errors import SearchError, SearchUnavailableError
from flacdl.search.piratebay import PirateBayProvider, build_magnet, human_size

HASH_A = "540b5cd0a9e317171aa121d95d2af4de3d70e798"
HASH_B = "7a29bdbec7da54618594b0c0b20559e793e096ec"


def row(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": "15487015",
        "name": "Eminem - Without Me [FLAC]",
        "info_hash": HASH_A.upper(),
        "leechers": "2",
        "seeders": "31",
        "size": "11942302",
        "num_files": "1",
        "username": "uploader",
        "added": "1470325049",
        "status": "trusted",
        "category": "104",
        "imdb": "",
    }
    data.update(overrides)
    return data


@dataclass
class FakeResponse:
    status_code: int = 200
    payload: Any = field(default_factory=list)

    def json(self) -> Any:
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class FakeSession:
    def __init__(self, responses: list[FakeResponse | Exception]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any], float | None]] = []

    def get(self, url: str, params: Any = None, timeout: float | None = None) -> FakeResponse:
        self.calls.append((url, dict(params or {}), timeout))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def provider(
    session: FakeSession, clock: FakeClock | None = None, **kwargs: Any
) -> PirateBayProvider:
    clock = clock or FakeClock()
    return PirateBayProvider(
        session=session,  # type: ignore[arg-type]
        sleep=clock.sleep,
        clock=clock.clock,
        request_delay=0.0,
        **kwargs,
    )


def test_search_queries_the_flac_category_then_audio() -> None:
    session = FakeSession([FakeResponse(payload=[row()]), FakeResponse(payload=[])])

    results = provider(session).search("eminem without me", limit=10)

    assert [call[1]["cat"] for call in session.calls] == ["104", "100"]
    assert session.calls[0][1]["q"] == "eminem without me"
    assert [r.torrent_id for r in results] == [HASH_A]


def test_search_converts_fields() -> None:
    session = FakeSession([FakeResponse(payload=[row()]), FakeResponse(payload=[])])

    (result,) = provider(session).search("eminem", limit=5)

    assert result.name == "Eminem - Without Me [FLAC]"
    assert result.torrent_id == HASH_A  # lower-cased info hash
    assert result.seeders == 31
    assert result.leechers == 2
    assert result.size_bytes == 11942302
    assert result.size == "11.9 MB"
    assert result.uploader == "uploader"
    assert result.source == "thepiratebay"
    assert result.key == ("thepiratebay", HASH_A)


def test_results_are_deduped_across_categories_and_sorted_by_seeders() -> None:
    quiet = row(info_hash=HASH_B, name="Eminem - Without Me", seeders="3")
    loud = row(info_hash=HASH_A, seeders="40")
    session = FakeSession(
        [
            FakeResponse(payload=[quiet, loud]),
            FakeResponse(payload=[loud, row(info_hash=HASH_B)]),
        ]
    )

    results = provider(session).search("eminem", limit=10)

    assert [r.torrent_id for r in results] == [HASH_A, HASH_B]


def test_limit_is_applied() -> None:
    rows = [row(info_hash=f"{index:040x}", seeders=str(index)) for index in range(5)]
    session = FakeSession([FakeResponse(payload=rows), FakeResponse(payload=[])])

    results = provider(session).search("eminem", limit=2)

    assert len(results) == 2
    assert results[0].seeders == 4


def test_no_results_placeholder_is_ignored() -> None:
    placeholder = {
        "id": "0",
        "name": "No results returned",
        "info_hash": "0" * 40,
        "leechers": "0",
        "seeders": "0",
        "size": "0",
    }
    session = FakeSession([FakeResponse(payload=[placeholder]), FakeResponse(payload=[])])

    assert provider(session).search("nothing at all") == []


def test_invalid_rows_are_skipped() -> None:
    session = FakeSession(
        [
            FakeResponse(
                payload=[
                    "not a dict",
                    row(info_hash="tooshort"),
                    row(info_hash=""),
                    row(name="", info_hash=HASH_A),
                ]
            ),
            FakeResponse(payload=[]),
        ]
    )

    assert provider(session).search("x") == []


def test_blank_query_makes_no_request() -> None:
    session = FakeSession([])

    assert provider(session).search("   ") == []
    assert session.calls == []


def test_build_magnet_contains_hash_name_and_trackers() -> None:
    magnet = build_magnet(HASH_A, "Eminem - Without Me")

    assert magnet.startswith(f"magnet:?xt=urn:btih:{HASH_A}")
    assert "dn=Eminem+-+Without+Me" in magnet
    assert magnet.count("&tr=") >= 2


def test_resolve_magnet_uses_the_info_hash() -> None:
    from flacdl.models import TorrentResult

    session = FakeSession([])
    result = TorrentResult(name="Album", torrent_id=HASH_A, seeders=1)

    magnet = provider(session).resolve_magnet(result)

    assert HASH_A in magnet
    assert session.calls == []  # magnet building needs no request


def test_resolve_magnet_rejects_a_bad_hash() -> None:
    from flacdl.models import TorrentResult

    with pytest.raises(SearchError, match="info hash"):
        provider(FakeSession([])).resolve_magnet(TorrentResult(name="Album", torrent_id="12345"))


def test_http_errors_are_retried_then_reported_as_unavailable() -> None:
    clock = FakeClock()
    session = FakeSession([FakeResponse(status_code=503), FakeResponse(status_code=503)])

    with pytest.raises(SearchUnavailableError, match="thepiratebay"):
        provider(session, clock, max_retries=1).search("eminem")

    assert len(session.calls) == 2
    assert clock.sleeps == [0.5]


def test_transient_http_error_recovers() -> None:
    session = FakeSession(
        [FakeResponse(status_code=503), FakeResponse(payload=[row()]), FakeResponse(payload=[])]
    )

    results = provider(session, max_retries=2).search("eminem")

    assert [r.torrent_id for r in results] == [HASH_A]


def test_invalid_json_is_retried() -> None:
    session = FakeSession([FakeResponse(payload=ValueError("not json"))])

    with pytest.raises(SearchUnavailableError, match="invalid JSON"):
        provider(session, max_retries=0).search("eminem")


def test_unexpected_payload_shape_is_rejected() -> None:
    session = FakeSession([FakeResponse(payload={"unexpected": True})])

    with pytest.raises(SearchUnavailableError, match="unexpected response"):
        provider(session, max_retries=0).search("eminem")


def test_from_config_uses_search_settings() -> None:
    config = SearchConfig(search_timeout=12.0, request_delay=0.25, max_retries=1)
    subject = PirateBayProvider.from_config(config)

    assert subject._timeout == 12.0
    assert subject._request_delay == 0.25
    assert subject._max_retries == 1


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, None),
        (None, None),
        (999, "999.0 B"),
        (11942302, "11.9 MB"),
        (2_000_000_000, "2.0 GB"),
    ],
)
def test_human_size(size: int | None, expected: str | None) -> None:
    assert human_size(size) == expected
