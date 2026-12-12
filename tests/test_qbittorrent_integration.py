"""End-to-end test of the qBittorrent backend against a stub Web API server.

Unlike ``test_qbittorrent.py`` (which injects a fake client), this exercises the
real ``qbittorrentapi`` client over real HTTP: login, cookies, URL paths, JSON
shapes and the add-paused → inspect → select → resume → remove flow.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from flacdl.config import DownloadConfig
from flacdl.models import Track
from flacdl.torrent import QBittorrentBackend, TorrentDownloader, hash_from_magnet

APP_VERSION = "v5.3.0"  # newest version this qbittorrent-api release supports
API_VERSION = "2.16.2"
MAGNET = "magnet:?xt=urn:btih:AERUKZ4JVPG66AJDIVTYTK6N54ASGRLH&dn=Album"
HEX_HASH = "0123456789abcdef0123456789abcdef01234567"

TRACK = Track(
    title="Halo",
    artists=("Beyoncé",),
    album="I Am... Sasha Fierce",
    release_year=2008,
    track_number=3,
)

FILES = [
    {"index": 0, "name": "Album/01 - Intro.flac", "size": 100, "progress": 0.0, "priority": 1},
    {"index": 1, "name": "Album/02 - Trouble.flac", "size": 100, "progress": 0.0, "priority": 1},
    {"index": 2, "name": "Album/03 - Halo.flac", "size": 100, "progress": 0.0, "priority": 1},
    {"index": 3, "name": "Album/cover.jpg", "size": 10, "progress": 0.0, "priority": 1},
]


class StubQbittorrent:
    """Minimal qBittorrent Web API implementation over real HTTP."""

    def __init__(
        self, *, files: list[dict[str, Any]], progress_steps: list[float], save_path: Path
    ):
        self.files = files
        self.progress_steps = list(progress_steps)
        self.save_path = str(save_path)
        self.torrents: dict[str, dict[str, Any]] = {}
        self.login_calls = 0
        self.add_calls: list[dict[str, str]] = []
        self.priority_calls: list[dict[str, str]] = []
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.removed: list[dict[str, str]] = []
        #: (method, path, had_session_cookie) for every request received.
        self.requests: list[tuple[str, str, bool]] = []
        handler = _handler_for(self)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self) -> StubQbittorrent:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def next_progress(self) -> float:
        if len(self.progress_steps) > 1:
            return self.progress_steps.pop(0)
        return self.progress_steps[0]


def _handler_for(stub: StubQbittorrent) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # keep test output clean
            pass

        def _body(self) -> str:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length).decode() if length else ""

        def _form(self) -> dict[str, str]:
            return {key: values[0] for key, values in parse_qs(self._body()).items()}

        def _send(self, body: str = "", *, code: int = 200, json_body: bool = False) -> None:
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json" if json_body else "text/plain")
            self.send_header("Content-Length", str(len(data)))
            if self.path.startswith("/api/v2/auth/login"):
                self.send_header("Set-Cookie", "SID=stub-session; Path=/")
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _authorised(self) -> bool:
            """Session cookie check, applied to the torrents endpoints only.

            ``qbittorrent-api`` probes ``app/version`` unauthenticated (also with
            POST), so that endpoint must stay public.
            """
            return "SID=" in (self.headers.get("Cookie") or "")

        def do_GET(self) -> None:
            path = self.path.split("?")[0]
            stub.requests.append((self.command, path, self._authorised()))
            if path.startswith("/api/v2/torrents/") and not self._authorised():
                self._send("Forbidden", code=403)
            elif path == "/api/v2/app/version":
                self._send(APP_VERSION)
            elif path == "/api/v2/app/webapiVersion":
                self._send(API_VERSION)
            elif path == "/api/v2/torrents/info":
                self._send_torrents()
            elif path == "/api/v2/torrents/files":
                self._send_files()
            else:
                self._send("not found", code=404)

        def _send_torrents(self) -> None:
            # Each poll advances the simulated download.
            progress = stub.next_progress()
            for info in stub.torrents.values():
                info["progress"] = progress
                info["state"] = "uploading" if progress >= 1.0 else "downloading"
            self._send(json.dumps(list(stub.torrents.values())), json_body=True)

        def _send_files(self) -> None:
            self._send(json.dumps(stub.files), json_body=True)

        def do_POST(self) -> None:
            path = self.path.split("?")[0]
            form = self._form()
            stub.requests.append((self.command, path, self._authorised()))
            if path.startswith("/api/v2/torrents/") and not self._authorised():
                self._send("Forbidden", code=403)
            elif path == "/api/v2/auth/login":
                stub.login_calls += 1
                self._send("Ok.")
            elif path == "/api/v2/app/version":
                # qbittorrent-api probes this with POST to test the session.
                self._send(APP_VERSION)
            elif path == "/api/v2/app/webapiVersion":
                self._send(API_VERSION)
            elif path == "/api/v2/torrents/add":
                stub.add_calls.append(form)
                torrent_hash = hash_from_magnet(form.get("urls", "")) or "stubhash"
                stub.torrents[torrent_hash] = {
                    "hash": torrent_hash,
                    "name": "Album",
                    "state": "stoppedDL",
                    "progress": 0.0,
                    "dlspeed": 0,
                    "eta": 0,
                    "downloaded": 0,
                    "size": 310,
                    "total_size": 310,
                    "save_path": stub.save_path,
                }
                self._send("Ok.")
            elif path == "/api/v2/torrents/info":
                # qbittorrent-api POSTs here to avoid URL length limits.
                self._send_torrents()
            elif path == "/api/v2/torrents/files":
                self._send_files()
            elif path == "/api/v2/torrents/filePrio":
                stub.priority_calls.append(form)
                self._send()
            elif path in ("/api/v2/torrents/stop", "/api/v2/torrents/pause"):
                stub.stopped.append(form.get("hashes", ""))
                self._send()
            elif path in ("/api/v2/torrents/start", "/api/v2/torrents/resume"):
                stub.started.append(form.get("hashes", ""))
                self._send()
            elif path == "/api/v2/torrents/delete":
                stub.removed.append(form)
                stub.torrents.pop(form.get("hashes", ""), None)
                self._send()
            else:
                self._send("not found", code=404)

    return Handler


def test_end_to_end_download_through_the_qbittorrent_api(tmp_path: Path) -> None:
    target = tmp_path / "downloads"
    wanted = target / "Album/03 - Halo.flac"
    wanted.parent.mkdir(parents=True)
    wanted.write_bytes(b"flac payload")

    with StubQbittorrent(files=FILES, progress_steps=[0.25, 1.0], save_path=target) as stub:
        backend = QBittorrentBackend(stub.url, "admin", "adminadmin")
        assert backend.health_check() == APP_VERSION
        # app/version is public, so no login has happened yet.
        assert stub.login_calls == 0

        outcome = TorrentDownloader(
            backend,
            downloads=DownloadConfig(
                min_free_space_gb=0.0,
                stall_timeout_seconds=30.0,
                download_timeout_seconds=30.0,
                poll_interval_seconds=0.01,
            ),
            save_path=target,
        ).download(TRACK, MAGNET)

    assert outcome.path == wanted
    assert outcome.torrent_hash == HEX_HASH
    assert outcome.file.name == "Album/03 - Halo.flac"
    assert outcome.seeding is False

    # The torrents calls forced exactly one authentication round trip.
    assert stub.login_calls == 1

    # Added paused so the file list could be inspected before any payload moved.
    (add_call,) = stub.add_calls
    assert add_call["savepath"] == str(target)
    assert "true" in {add_call.get("paused", "").lower(), add_call.get("stopped", "").lower()}

    # Only the requested FLAC was selected; everything else was skipped.
    skipped = [call for call in stub.priority_calls if call["priority"] == "0"]
    selected = [call for call in stub.priority_calls if call["priority"] == "1"]
    assert [call["id"] for call in skipped] == ["0|1|3"]
    assert [call["id"] for call in selected] == ["2"]

    assert stub.started == [HEX_HASH]
    assert stub.removed[0]["hashes"] == HEX_HASH
    assert stub.removed[0]["deleteFiles"].lower() == "false"
