"""Tests for the qBittorrent backend (no qBittorrent instance required)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import qbittorrentapi

from flacdl.errors import DownloadError
from flacdl.torrent.base import FilePriority, TorrentState
from flacdl.torrent.qbittorrent import (
    QBittorrentBackend,
    hash_from_magnet,
    map_state,
)

MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Album"
BASE32_MAGNET = "magnet:?xt=urn:btih:AERUKZ4JVPG66AJDIVTYTK6N54ASGRLH&dn=Album"
HEX_HASH = "0123456789abcdef0123456789abcdef01234567"


@dataclass
class FakeInfo:
    name: str = "Album"
    state: str = "downloading"
    progress: float = 0.5
    dlspeed: int = 1024
    eta: int = 600
    downloaded: int = 100
    size: int = 200
    save_path: str = "/tmp/downloads"
    hash: str = "0123456789abcdef0123456789abcdef01234567"


@dataclass
class FakeFileEntry:
    index: int
    name: str
    size: int
    progress: float = 0.0
    priority: int = 1


@dataclass
class FakeQbClient:
    """Stand-in for ``qbittorrentapi.Client``."""

    version: str = "5.0.4"
    infos: list[FakeInfo] = field(default_factory=lambda: [FakeInfo()])
    file_entries: list[FakeFileEntry] = field(default_factory=list)
    error: Exception | None = None
    added: list[dict[str, Any]] = field(default_factory=list)
    priorities: list[dict[str, Any]] = field(default_factory=list)
    paused: list[str] = field(default_factory=list)
    resumed: list[str] = field(default_factory=list)
    removed: list[tuple[str, bool]] = field(default_factory=list)

    def _maybe_fail(self) -> None:
        if self.error is not None:
            raise self.error

    def app_version(self) -> str:
        self._maybe_fail()
        return self.version

    def torrents_add(self, **kwargs: Any) -> str:
        self._maybe_fail()
        self.added.append(kwargs)
        return "Ok."

    def torrents_info(self, **kwargs: Any) -> list[FakeInfo]:
        self._maybe_fail()
        hashes = kwargs.get("torrent_hashes")
        if hashes is None:
            return self.infos
        wanted = {hashes} if isinstance(hashes, str) else set(hashes)
        return [info for info in self.infos if info.hash in wanted]

    def torrents_files(self, **kwargs: Any) -> list[FakeFileEntry]:
        self._maybe_fail()
        return self.file_entries

    def torrents_file_priority(self, **kwargs: Any) -> None:
        self._maybe_fail()
        self.priorities.append(kwargs)

    def torrents_pause(self, **kwargs: Any) -> None:
        self.paused.append(str(kwargs["torrent_hashes"]))

    def torrents_resume(self, **kwargs: Any) -> None:
        self.resumed.append(str(kwargs["torrent_hashes"]))

    def torrents_delete(self, **kwargs: Any) -> None:
        self.removed.append((str(kwargs["torrent_hashes"]), bool(kwargs.get("delete_files"))))


def backend(client: FakeQbClient, **kwargs: Any) -> QBittorrentBackend:
    return QBittorrentBackend("http://localhost:8080", client=client, **kwargs)


def test_health_check_returns_version() -> None:
    assert backend(FakeQbClient()).health_check() == "5.0.4"


def test_hash_from_magnet_handles_hex_and_base32() -> None:
    assert hash_from_magnet(MAGNET) == HEX_HASH
    assert hash_from_magnet(BASE32_MAGNET) == HEX_HASH
    assert hash_from_magnet("magnet:?dn=nothing") is None
    assert hash_from_magnet("http://example.com/x.torrent") is None


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("downloading", TorrentState.DOWNLOADING),
        ("stalledDL", TorrentState.STALLED),
        ("queuedDL", TorrentState.QUEUED),
        ("pausedDL", TorrentState.PAUSED),
        ("checkingDL", TorrentState.CHECKING),
        ("uploading", TorrentState.COMPLETED),
        ("stalledUP", TorrentState.COMPLETED),
        ("pausedUP", TorrentState.COMPLETED),
        ("error", TorrentState.ERROR),
        ("missingFiles", TorrentState.MISSING_FILES),
        ("somethingNew", TorrentState.UNKNOWN),
    ],
)
def test_map_state(state: str, expected: TorrentState) -> None:
    assert map_state(state) is expected


def test_add_magnet_adds_paused_with_save_path() -> None:
    client = FakeQbClient()

    torrent_hash = backend(client).add_magnet(MAGNET, save_path=Path("/tmp/music"))

    assert torrent_hash == "0123456789abcdef0123456789abcdef01234567"
    (added,) = client.added
    assert added["urls"] == MAGNET
    assert added["save_path"] == "/tmp/music"
    assert added["is_paused"] is True
    assert added["torrent_files"] is None


def test_add_magnet_requires_a_magnet() -> None:
    with pytest.raises(DownloadError, match="not a magnet URI"):
        backend(FakeQbClient()).add_magnet("https://example.com/x.torrent", save_path=Path("/tmp"))


def test_add_torrent_file_uses_hash_diff(tmp_path: Path) -> None:
    torrent_file = tmp_path / "album.torrent"
    torrent_file.write_bytes(b"d4:infod4:name4:testee")
    client = FakeQbClient(infos=[])

    def after_add(**kwargs: Any) -> str:
        client.infos.append(FakeInfo(hash="feedfacefeedfacefeedfacefeedfacefeedface"))
        return "Ok."

    client.torrents_add = after_add  # type: ignore[method-assign]

    torrent_hash = backend(client, registration_timeout=0.01, poll_interval=0.0).add_torrent_file(
        torrent_file, save_path=Path("/tmp/music")
    )

    assert torrent_hash == "feedfacefeedfacefeedfacefeedfacefeedface"


def test_add_torrent_file_must_exist(tmp_path: Path) -> None:
    with pytest.raises(DownloadError, match="torrent file not found"):
        backend(FakeQbClient()).add_torrent_file(
            tmp_path / "missing.torrent", save_path=Path("/tmp")
        )


def test_files_maps_priorities_and_sizes() -> None:
    client = FakeQbClient(
        file_entries=[
            FakeFileEntry(index=0, name="Album/01 - One.flac", size=1000, priority=1),
            FakeFileEntry(index=1, name="Album/02 - Two.mp3", size=500, priority=0),
        ]
    )

    files = backend(client).files("0123456789abcdef0123456789abcdef01234567")

    assert [file.priority for file in files] == [FilePriority.NORMAL, FilePriority.SKIP]
    assert files[0].is_flac and files[0].is_lossless
    assert not files[1].is_selected and files[1].is_audio
    assert files[0].suffix == ".flac"
    assert files[1].is_audio is True


def test_select_files_skips_everything_not_wanted() -> None:
    client = FakeQbClient(
        file_entries=[
            FakeFileEntry(index=0, name="a.flac", size=1),
            FakeFileEntry(index=1, name="b.flac", size=1),
            FakeFileEntry(index=2, name="c.flac", size=1),
        ]
    )

    backend(client).select_files("hash", [1])

    assert client.priorities == [
        {"torrent_hash": "hash", "file_ids": [0, 2], "priority": 0},
        {"torrent_hash": "hash", "file_ids": [1], "priority": 1},
    ]


def test_select_files_can_download_everything() -> None:
    client = FakeQbClient(
        file_entries=[
            FakeFileEntry(index=0, name="a.flac", size=1),
            FakeFileEntry(index=1, name="b.flac", size=1),
        ]
    )

    backend(client).select_files("hash", [], download=False)

    assert client.priorities == [{"torrent_hash": "hash", "file_ids": [0, 1], "priority": 1}]


def test_status_is_mapped() -> None:
    client = FakeQbClient(infos=[FakeInfo(state="stalledDL", progress=0.25, eta=8640000)])

    status = backend(client).status("0123456789abcdef0123456789abcdef01234567")

    assert status.state is TorrentState.STALLED
    assert status.progress == 0.25
    assert status.eta_seconds is None  # qBittorrent's "infinite" eta
    assert status.save_path == Path("/tmp/downloads")
    assert not status.complete


def test_completed_status_detection() -> None:
    client = FakeQbClient(infos=[FakeInfo(state="uploading", progress=1.0)])

    status = backend(client).status(HEX_HASH)

    assert status.state is TorrentState.COMPLETED
    assert status.complete


def test_status_for_unknown_torrent_raises() -> None:
    with pytest.raises(DownloadError, match="not present"):
        backend(FakeQbClient(infos=[])).status("deadbeef")


def test_pause_resume_and_remove() -> None:
    client = FakeQbClient()
    subject = backend(client)

    subject.pause("abc")
    subject.resume("abc")
    subject.remove("abc")
    subject.remove("abc", delete_files=True)

    assert client.paused == ["abc"]
    assert client.resumed == ["abc"]
    assert client.removed == [("abc", False), ("abc", True)]


def test_login_failure_is_reported_clearly() -> None:
    client = FakeQbClient(error=qbittorrentapi.exceptions.LoginFailed("denied"))

    with pytest.raises(DownloadError, match="login failed"):
        backend(client).health_check()


def test_connection_failure_is_reported_clearly() -> None:
    client = FakeQbClient(error=qbittorrentapi.exceptions.APIConnectionError("refused"))

    with pytest.raises(DownloadError, match="cannot reach qBittorrent"):
        backend(client).health_check()


def test_api_errors_are_wrapped() -> None:
    client = FakeQbClient(error=qbittorrentapi.exceptions.APIError("boom"))

    with pytest.raises(DownloadError, match="qBittorrent file listing failed"):
        backend(client).files("hash")


def test_from_config_uses_credentials() -> None:
    from flacdl.config import DownloadConfig

    config = DownloadConfig(url="http://qb:9090", username="user", password="s3cret")
    subject = QBittorrentBackend.from_config(config)

    assert subject._url == "http://qb:9090"
    assert subject._username == "user"
    assert subject._password == "s3cret"


def test_real_client_accepts_the_calls_we_make() -> None:
    """Guards against keyword drift in the installed ``qbittorrent-api``.

    Every call is validated by the library before it tries to connect, so a wrong
    keyword fails with ``TypeError`` rather than the expected connection error.
    """
    client = qbittorrentapi.Client(
        host="http://127.0.0.1:1", username="u", password="p", REQUESTS_ARGS={"timeout": 0.1}
    )
    calls = (
        lambda: client.app_version(),
        lambda: client.torrents_add(
            urls=MAGNET, torrent_files=None, save_path="/tmp", is_paused=True
        ),
        lambda: client.torrents_info(torrent_hashes="abc"),
        lambda: client.torrents_files(torrent_hash="abc"),
        lambda: client.torrents_file_priority(torrent_hash="abc", file_ids=[0], priority=0),
        lambda: client.torrents_pause(torrent_hashes="abc"),
        lambda: client.torrents_resume(torrent_hashes="abc"),
        lambda: client.torrents_delete(torrent_hashes="abc", delete_files=False),
    )

    for call in calls:
        with pytest.raises(qbittorrentapi.APIConnectionError):
            call()


# -- hash bookkeeping and registration ------------------------------------------------
def test_add_torrent_file_reports_when_nothing_is_registered(tmp_path: Path) -> None:
    torrent_file = tmp_path / "album.torrent"
    torrent_file.write_bytes(b"d4:infod4:name4:testee")
    client = FakeQbClient(infos=[])

    with pytest.raises(DownloadError, match="did not register"):
        backend(client, registration_timeout=0.0, poll_interval=0.0).add_torrent_file(
            torrent_file, save_path=Path("/tmp/music")
        )


def test_add_torrent_file_picks_the_only_new_hash(tmp_path: Path) -> None:
    torrent_file = tmp_path / "album.torrent"
    torrent_file.write_bytes(b"d4:infod4:name4:testee")
    known = FakeInfo(hash="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    fresh = FakeInfo(hash="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    client = FakeQbClient(infos=[known])

    def after_add(**kwargs: Any) -> str:
        client.infos.append(fresh)
        return "Ok."

    client.torrents_add = after_add  # type: ignore[method-assign]

    torrent_hash = backend(client, registration_timeout=1.0, poll_interval=0.0).add_torrent_file(
        torrent_file, save_path=Path("/tmp/music")
    )

    assert torrent_hash == fresh.hash


def test_magnet_without_a_parsable_hash_uses_the_hash_diff() -> None:
    client = FakeQbClient(infos=[])
    unknown_magnet = "magnet:?dn=no-infohash-here"

    def after_add(**kwargs: Any) -> str:
        client.infos.append(FakeInfo(hash="cccccccccccccccccccccccccccccccccccccccc"))
        return "Ok."

    client.torrents_add = after_add  # type: ignore[method-assign]

    torrent_hash = backend(client, registration_timeout=1.0, poll_interval=0.0).add_magnet(
        unknown_magnet, save_path=Path("/tmp/music")
    )

    assert torrent_hash == "cccccccccccccccccccccccccccccccccccccccc"


def test_stopping_condition_is_only_used_for_magnets() -> None:
    client = FakeQbClient()
    subject = backend(client)

    subject.add_magnet(MAGNET, save_path=Path("/tmp/music"))

    assert client.added[0]["stop_condition"] == "MetadataReceived"
