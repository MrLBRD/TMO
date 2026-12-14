"""Faux site WCBM pour les tests du client signé et de la relève (aucun réseau)."""

from __future__ import annotations

import gzip
import hashlib
import hmac
import io
import json
from typing import Any

import requests
from requests.structures import CaseInsensitiveDict

from core import site_link

SECRET_HEX = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
KEY_ID = "k3y1d0x9"
SITE = "https://shop.example"
REQUEST_ID = "abcdefabcdefabcdefabcdef"
VIDEO_ID = "0123456789abcdef01234567"


class _Raw(io.BytesIO):
    def read(self, n: int = -1, decode_content: bool = False) -> bytes:  # type: ignore[override]
        return super().read(n)


class FakeResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.status_code = status
        self.headers = CaseInsensitiveDict(headers)
        self.raw = _Raw(body)

    def close(self) -> None:
        pass


class FakeSite:
    """Mini WCBM : vérifie chaque signature, signe ses réponses, rejoue le cycle demande → vidéo."""

    def __init__(self) -> None:
        self.key = bytes.fromhex(SECRET_HEX)
        self.calls: list[tuple[str, bytes, dict[str, str], dict[str, Any]]] = []
        self.requests: list[dict[str, Any]] = []
        self.logs_requested = False
        self.chunk_bytes = 4
        self.chunks: dict[int, bytes] = {}
        self.inits: list[dict[str, Any]] = []
        self.results: list[dict[str, Any]] = []
        self.completed = 0
        self.logs: dict[str, Any] | None = None
        self.sign = True
        self.fail: dict[str, Any] = {}  # suffixe de route → exception ou (status, corps), une fois
        self.on_chunk: Any = None

    def routes(self) -> list[str]:
        return [c[0] for c in self.calls]

    def post(self, url: str, data: bytes, headers: dict[str, str], **kw: Any) -> FakeResponse:
        assert url.startswith(SITE + "/wp-json/wcbm-tmo/v1/")
        route = url[len(SITE + "/wp-json"):]
        self.calls.append((route, data, headers, kw))
        ts = headers.get("X-TMO-Timestamp", "0")
        if not route.endswith("/pair"):
            content_sha, sig = site_link.sign_request(self.key, "POST", route, int(ts), data)
            assert headers["X-TMO-Content-SHA256"] == content_sha
            assert headers["X-TMO-Signature"] == sig
            assert headers["X-TMO-Key"] == KEY_ID
        for suffix, failure in list(self.fail.items()):
            if route.endswith(suffix):
                del self.fail[suffix]
                if isinstance(failure, Exception):
                    raise failure
                return self._reply(ts, *failure)
        status, body = self.handle(route, data)
        return self._reply(ts, status, body)

    def _reply(self, ts: str, status: int, body: Any, headers: dict[str, str] | None = None) -> FakeResponse:
        raw = json.dumps(body).encode()
        h = dict(headers or {})
        if self.sign:
            h["X-WCBM-Signature"] = site_link.response_signature(self.key, int(ts), raw)
        return FakeResponse(status, raw, h)

    def handle(self, route: str, data: bytes) -> tuple[int, Any]:
        tail = route[len("/wcbm-tmo/v1"):]
        if tail == "/poll":
            return 200, {"server_time": 0, "poll_seconds": 120, "logs_requested": self.logs_requested,
                         "requests": self.requests}
        if tail.endswith("/videos"):
            self.inits.append(json.loads(data))
            return 200, {"video_id": VIDEO_ID, "chunk_bytes": self.chunk_bytes, "already_have": False}
        if "/chunks/" in tail:
            n = int(tail.rsplit("/", 1)[1])
            self.chunks[n] = data
            if self.on_chunk:
                self.on_chunk(n)
            return 200, {"received": n}
        if tail.endswith("/complete"):
            self.completed += 1
            return 200, {"status": "ready"}
        if tail.endswith("/result"):
            self.results.append(json.loads(data))
            if "error" in self.results[-1]:  # la demande revient en attente (§11.4)
                return 200, {"status": "pending"}
            for r in self.requests:
                r["resume"] = []
            self.requests = []
            return 200, {"status": "ready"}
        if tail == "/logs":
            self.logs = json.loads(gzip.decompress(data))
            self.logs_requested = False
            return 200, {"status": "stored", "bytes": len(data)}
        return 404, {"code": "not_found"}

    def assembled(self) -> bytes:
        return b"".join(self.chunks[n] for n in sorted(self.chunks))


def make_link(site: FakeSite, **kw: Any) -> site_link.SiteLink:
    session = requests.Session()
    session.post = site.post  # type: ignore[method-assign]
    link = site_link.SiteLink(SITE, KEY_ID, SECRET_HEX, "9.9.9", session=session, **kw)
    link.min_interval = 0
    return link


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hmac_hex(key: bytes, msg: bytes) -> str:
    return hmac.new(key, msg, hashlib.sha256).hexdigest()
