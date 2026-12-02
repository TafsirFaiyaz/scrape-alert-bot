"""Shared fixtures: a local HTTP server for the HTML catalogue files."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

FIXTURE_DIR = Path(__file__).parent / "fixtures"


class FixtureRequestHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


@dataclass
class FixtureServer:
    base_url: str
    requests: list[str] = field(default_factory=list)
    _server: ThreadingHTTPServer | None = None
    _thread: threading.Thread | None = None

    def url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


@pytest.fixture(scope="session")
def fixture_server() -> FixtureServer:
    handler = partial(FixtureRequestHandler, directory=str(FIXTURE_DIR))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    wrapper = FixtureServer(
        base_url=f"http://127.0.0.1:{server.server_address[1]}",
        _server=server,
        _thread=thread,
    )
    yield wrapper
    wrapper.stop()
