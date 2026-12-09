"""An in-memory httplib2 transport for services built from the bundled discovery docs."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httplib2
from googleapiclient.discovery import build


class FakeHttp:
    """Answers requests from ``script``: an exception is raised, a (status, body) returned.

    The last entry repeats. After a raised error the "connection" stays dead, as
    a stale httplib2 connection does, until ``close()`` drops it.
    """

    def __init__(self, *script: Any) -> None:
        self.script = list(script) or [(200, {})]
        self.requests: list[tuple[str, str]] = []
        self.closed = 0
        self._dead: Exception | None = None

    def request(self, uri: str, method: str = "GET", **_kwargs: Any) -> tuple[Any, bytes]:
        self.requests.append((method, uri))
        if self._dead is not None:
            raise self._dead
        answer = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(answer, Exception):
            self._dead = answer
            raise answer
        status, body = answer
        return httplib2.Response({"status": status}), json.dumps(body).encode()

    def close(self) -> None:
        self.closed += 1
        self._dead = None

    @property
    def methods(self) -> list[str]:
        return [method for method, _ in self.requests]

    def query(self, index: int = -1) -> dict[str, list[str]]:
        return parse_qs(urlsplit(self.requests[index][1]).query)

    def path(self, index: int = -1) -> str:
        return urlsplit(self.requests[index][1]).path


def publisher(http: FakeHttp) -> Any:
    return build("androidpublisher", "v3", http=http, cache_discovery=False)


def reporting(http: FakeHttp) -> Any:
    return build("playdeveloperreporting", "v1beta1", http=http, cache_discovery=False)


class RecordingHttp(FakeHttp):
    """A FakeHttp that also keeps each request's JSON body (None without one) and headers."""

    def __init__(self, *script: Any) -> None:
        super().__init__(*script)
        self.bodies: list[Any] = []
        self.headers: list[dict[str, str]] = []

    def request(self, uri: str, method: str = "GET", **kwargs: Any) -> tuple[Any, bytes]:
        body = kwargs.get("body")
        try:
            self.bodies.append(json.loads(body) if body else None)
        except (TypeError, ValueError):
            self.bodies.append(body)
        self.headers.append(dict(kwargs.get("headers") or {}))
        return super().request(uri, method)


def service(api: str, version: str, http: FakeHttp) -> Any:
    """Any API built from its bundled discovery document over ``http``."""
    return build(api, version, http=http, cache_discovery=False)
