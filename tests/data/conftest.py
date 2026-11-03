from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from engine.data.common import Paths
from engine.data.http import NseClient
from engine.data.manifest import Manifest
from engine.data.store import Store

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "nse"

TEST_HTTP = {
    "user_agent": "test",
    "min_interval_s": 0.0,
    "jitter_s": 0.0,
    "timeout_s": 5,
    "max_retries": 3,
    "backoff_base_s": 1.0,
    "retry_statuses": [403, 429, 500, 502, 503, 504],
    "api_warmup_url": "https://www.nseindia.com/",
}


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    return Paths(tmp_path)


@pytest.fixture
def store(paths: Paths) -> Store:
    return Store(paths)


@pytest.fixture
def manifest(paths: Paths) -> Manifest:
    return Manifest(paths.state / "manifest.sqlite")


class FakeNse:
    """Routes URL suffixes to fixture bodies or status codes; records calls and sleeps."""

    def __init__(self) -> None:
        self.routes: dict[str, list[tuple[int, bytes]]] = {}
        self.calls: list[str] = []
        self.sleeps: list[float] = []

    def route(self, suffix: str, *responses: tuple[int, bytes]) -> None:
        self.routes[suffix] = list(responses)

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        for suffix, responses in self.routes.items():
            if url.endswith(suffix):
                status, body = responses.pop(0) if len(responses) > 1 else responses[0]
                return httpx.Response(status, content=body)
        return httpx.Response(404, content=b"not found")

    def client(self) -> NseClient:
        return NseClient(
            transport=httpx.MockTransport(self.handler), sleep=self.sleeps.append, cfg=TEST_HTTP
        )


@pytest.fixture
def fake_nse() -> FakeNse:
    return FakeNse()


@pytest.fixture
def fixture_reader() -> Callable[[str], bytes]:
    return fixture_bytes
