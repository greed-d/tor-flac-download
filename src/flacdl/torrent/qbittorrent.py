"""qBittorrent Web API backend.

Uses ``qbittorrent-api`` for the protocol details (auth, API versions, file
priorities) and adds the error translation and the hash bookkeeping the rest of
flacdl relies on.

Adding a torrent paused is deliberate: it lets us inspect the file list and select
only the requested track *before* any payload is fetched. qBittorrent then treats
unselected files as skipped and never writes them.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, ClassVar, Protocol, cast

import qbittorrentapi
from qbittorrentapi import exceptions as qb_errors

from flacdl.config import DownloadConfig
from flacdl.errors import DownloadError
from flacdl.torrent.base import (
    DownloadStatus,
    FilePriority,
    TorrentFile,
    TorrentState,
)

__all__ = ["QBittorrentBackend", "hash_from_magnet", "map_state"]

logger = logging.getLogger("flacdl.torrent.qbittorrent")

_MAGNET_HASH = re.compile(r"xt=urn:btih:([A-Za-z0-9]+)", re.IGNORECASE)
_DEFAULT_ETA_CAP = 8_640_000  # qBittorrent reports "infinite" as ~100 days

#: qBittorrent state strings -> normalised states.
_STATE_MAP: dict[str, TorrentState] = {
    "downloading": TorrentState.DOWNLOADING,
    "forcedDL": TorrentState.DOWNLOADING,
    "metaDL": TorrentState.DOWNLOADING,
    "forcedMetaDL": TorrentState.DOWNLOADING,
    "stalledDL": TorrentState.STALLED,
    "queuedDL": TorrentState.QUEUED,
    "pausedDL": TorrentState.PAUSED,
    "stoppedDL": TorrentState.PAUSED,
    "checkingDL": TorrentState.CHECKING,
    "checkingUP": TorrentState.CHECKING,
    "checkingResumeData": TorrentState.CHECKING,
    "allocating": TorrentState.CHECKING,
    "moving": TorrentState.CHECKING,
    "uploading": TorrentState.COMPLETED,
    "forcedUP": TorrentState.COMPLETED,
    "stalledUP": TorrentState.COMPLETED,
    "queuedUP": TorrentState.COMPLETED,
    "pausedUP": TorrentState.COMPLETED,
    "stoppedUP": TorrentState.COMPLETED,
    "error": TorrentState.ERROR,
    "missingFiles": TorrentState.MISSING_FILES,
    "unknown": TorrentState.UNKNOWN,
}


def map_state(state: str) -> TorrentState:
    """Map a qBittorrent state string onto :class:`TorrentState`."""
    return _STATE_MAP.get(state, TorrentState.UNKNOWN)


def hash_from_magnet(magnet: str) -> str | None:
    """Extract the lower-case hex info hash from a magnet URI.

    Handles both the common 40-character hex form and the 32-character base32 form.
    """
    match = _MAGNET_HASH.search(magnet)
    if match is None:
        return None
    value = match.group(1)
    if len(value) == 40:
        return value.lower()
    if len(value) == 32:
        try:
            return base64.b32decode(value.upper()).hex()
        except ValueError:
            return None
    return None


class _QbClient(Protocol):
    """The subset of ``qbittorrentapi.Client`` this backend uses."""

    def app_version(self) -> str: ...

    def torrents_add(self, **kwargs: Any) -> Any: ...

    def torrents_info(self, **kwargs: Any) -> Sequence[Any]: ...

    def torrents_files(self, **kwargs: Any) -> Sequence[Any]: ...

    def torrents_file_priority(self, **kwargs: Any) -> None: ...

    def torrents_pause(self, **kwargs: Any) -> None: ...

    def torrents_resume(self, **kwargs: Any) -> None: ...

    def torrents_delete(self, **kwargs: Any) -> None: ...


class QBittorrentBackend:
    """BitTorrent backend talking to qBittorrent's Web API."""

    name: ClassVar[str] = "qbittorrent"

    def __init__(
        self,
        url: str,
        username: str = "admin",
        password: str = "",
        *,
        client: _QbClient | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        registration_timeout: float = 10.0,
        poll_interval: float = 0.25,
    ) -> None:
        self._url = url
        self._username = username
        self._password = password
        self._client = client
        self._clock = clock
        self._sleep = sleep
        self._registration_timeout = registration_timeout
        self._poll_interval = poll_interval

    @classmethod
    def from_config(cls, config: DownloadConfig) -> QBittorrentBackend:
        password = config.password.get_secret_value() if config.password is not None else ""
        return cls(config.url, config.username, password)

    # -- plumbing ---------------------------------------------------------------------
    def _qb(self) -> _QbClient:
        if self._client is None:
            self._client = cast(
                _QbClient,
                qbittorrentapi.Client(
                    host=self._url,
                    username=self._username,
                    password=self._password,
                ),
            )
        return self._client

    def _call(self, action: str, func: Callable[[], Any]) -> Any:
        try:
            return func()
        except qb_errors.LoginFailed as exc:
            raise DownloadError(
                f"qBittorrent login failed at {self._url} (check "
                f"[downloads] username/password): {exc}"
            ) from exc
        except qb_errors.APIConnectionError as exc:
            raise DownloadError(
                f"cannot reach qBittorrent at {self._url}: connection refused or "
                "unreachable. Is the Web UI enabled and the URL correct?"
            ) from exc
        except qb_errors.APIError as exc:
            raise DownloadError(f"qBittorrent {action} failed: {exc}") from exc

    # -- backend interface -------------------------------------------------------------
    def health_check(self) -> str:
        version = self._call("version lookup", lambda: self._qb().app_version())
        return str(version)

    def add_magnet(self, magnet: str, *, save_path: Path, paused: bool = True) -> str:
        if not magnet.startswith("magnet:?"):
            raise DownloadError(f"not a magnet URI: {magnet[:60]!r}")
        torrent_hash = hash_from_magnet(magnet)
        before = None if torrent_hash else self._existing_hashes()
        # A magnet has no file list until its metadata is fetched from peers, and a
        # stopped torrent never contacts peers. qBittorrent's stop condition lets the
        # torrent run just long enough to receive metadata, then stop by itself,
        # before any payload piece is downloaded.
        self._add(
            urls=magnet,
            save_path=save_path,
            paused=paused,
            torrent_hash=torrent_hash,
            stop_condition="MetadataReceived" if paused else None,
        )
        resolved = torrent_hash or self._find_new_hash(before or set())
        if resolved is None:
            raise DownloadError("qBittorrent accepted the magnet but reported no torrent hash")
        return resolved

    def add_torrent_file(self, path: Path, *, save_path: Path, paused: bool = True) -> str:
        if not path.is_file():
            raise DownloadError(f"torrent file not found: {path}")
        before = self._existing_hashes()
        self._add(torrent_files=str(path), save_path=save_path, paused=paused, torrent_hash=None)
        torrent_hash = self._find_new_hash(before)
        if torrent_hash is None:
            raise DownloadError(f"qBittorrent did not register the torrent file {path}")
        return torrent_hash

    def files(self, torrent_hash: str) -> Sequence[TorrentFile]:
        entries = self._call(
            "file listing",
            lambda: self._qb().torrents_files(torrent_hash=torrent_hash),
        )
        files: list[TorrentFile] = []
        for entry in entries or []:
            index = getattr(entry, "index", getattr(entry, "id", None))
            files.append(
                TorrentFile(
                    index=int(index if index is not None else len(files)),
                    name=str(getattr(entry, "name", "")),
                    size=int(getattr(entry, "size", 0) or 0),
                    progress=float(getattr(entry, "progress", 0.0) or 0.0),
                    priority=FilePriority.SKIP
                    if int(getattr(entry, "priority", 1) or 0) == 0
                    else FilePriority.NORMAL,
                )
            )
        return files

    def select_files(
        self, torrent_hash: str, indices: Sequence[int], *, download: bool = True
    ) -> None:
        all_indices = [file.index for file in self.files(torrent_hash)]
        wanted = set(indices) if download else set(all_indices)
        unwanted = [index for index in all_indices if index not in wanted]
        client = self._qb()
        if unwanted:
            self._call(
                "file de-selection",
                lambda: client.torrents_file_priority(
                    torrent_hash=torrent_hash, file_ids=unwanted, priority=0
                ),
            )
        if wanted:
            self._call(
                "file selection",
                lambda: client.torrents_file_priority(
                    torrent_hash=torrent_hash, file_ids=sorted(wanted), priority=1
                ),
            )

    def status(self, torrent_hash: str) -> DownloadStatus:
        infos = self._call(
            "status lookup",
            lambda: self._qb().torrents_info(torrent_hashes=torrent_hash),
        )
        if not infos:
            raise DownloadError(f"torrent {torrent_hash} is not present in qBittorrent")
        info = infos[0]
        eta = int(getattr(info, "eta", 0) or 0)
        state = map_state(str(getattr(info, "state", "unknown")))
        if eta >= _DEFAULT_ETA_CAP:
            eta = -1
        return DownloadStatus(
            torrent_hash=torrent_hash,
            name=str(getattr(info, "name", "")),
            state=state,
            progress=float(getattr(info, "progress", 0.0) or 0.0),
            download_rate=int(getattr(info, "dlspeed", 0) or 0),
            eta_seconds=eta if eta >= 0 else None,
            downloaded=int(getattr(info, "downloaded", 0) or 0),
            total=int(getattr(info, "size", 0) or 0),
            save_path=Path(str(getattr(info, "save_path", ""))),
        )

    def pause(self, torrent_hash: str) -> None:
        self._call("pause", lambda: self._qb().torrents_pause(torrent_hashes=torrent_hash))

    def resume(self, torrent_hash: str) -> None:
        self._call("resume", lambda: self._qb().torrents_resume(torrent_hashes=torrent_hash))

    def remove(self, torrent_hash: str, *, delete_files: bool = False) -> None:
        self._call(
            "removal",
            lambda: self._qb().torrents_delete(
                torrent_hashes=torrent_hash, delete_files=delete_files
            ),
        )

    # -- internals --------------------------------------------------------------------
    def _add(
        self,
        *,
        save_path: Path,
        paused: bool,
        torrent_hash: str | None,
        urls: str | None = None,
        torrent_files: str | None = None,
        stop_condition: str | None = None,
    ) -> None:
        client = self._qb()
        self._call(
            "add",
            lambda: client.torrents_add(
                urls=urls,
                torrent_files=torrent_files,
                save_path=str(save_path),
                is_paused=paused,
                stop_condition=stop_condition,
            ),
        )
        if torrent_hash is not None:
            self._await_registration(torrent_hash)

    def _await_registration(self, torrent_hash: str) -> None:
        deadline = self._clock() + self._registration_timeout
        while self._clock() < deadline:
            infos = self._call(
                "registration check",
                lambda: self._qb().torrents_info(torrent_hashes=torrent_hash),
            )
            if infos:
                return
            self._sleep(self._poll_interval)
        logger.warning(
            "qBittorrent did not report torrent %s within %.0fs; continuing",
            torrent_hash,
            self._registration_timeout,
        )

    def _existing_hashes(self) -> set[str]:
        infos = self._call("torrent listing", lambda: self._qb().torrents_info())
        return {str(getattr(info, "hash", "")).lower() for info in infos or []}

    def _find_new_hash(self, before: set[str] | None = None) -> str | None:
        before = before if before is not None else set()
        deadline = self._clock() + self._registration_timeout
        while self._clock() < deadline:
            new = self._existing_hashes() - before
            if len(new) == 1:
                return new.pop()
            if len(new) > 1:
                return sorted(new)[0]
            self._sleep(self._poll_interval)
        return None
