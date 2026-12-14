"""Tests for core/site_link.py — signature commune WCBM ↔ TMO, réponses vérifiées, HTTPS, secret protégé."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import requests

from core import site_link
from core.site_link import SiteError
from tests.prep_video_fakes import KEY_ID, SECRET_HEX, SITE, FakeResponse, FakeSite, hmac_hex, make_link

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "prep-video-hmac-vectors.json").read_text("utf-8"))
KEY = bytes.fromhex(VECTORS["secret_hex"])


# ---------------------------------------------------------------------------
# Vecteurs communs (copiés tels quels depuis WCBM, lot DK)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("v", VECTORS["requests"], ids=lambda v: v["name"])
def test_request_vectors(v):
    body = bytes.fromhex(v["body_hex"])
    content_sha, sig = site_link.sign_request(KEY, v["method"], v["route"], int(v["timestamp"]), body)
    assert content_sha == v["content_sha256"]
    assert site_link.request_string(v["method"], v["route"], int(v["timestamp"]), content_sha) == v["string_to_sign"]
    assert sig == v["signature"]


@pytest.mark.parametrize("v", VECTORS["responses"], ids=lambda v: v["name"])
def test_response_vectors(v):
    body = bytes.fromhex(v["body_hex"])
    assert site_link.verify_response(KEY, int(v["request_timestamp"]), body, v["signature"])
    assert not site_link.verify_response(KEY, int(v["request_timestamp"]) + 1, body, v["signature"])
    assert not site_link.verify_response(KEY, int(v["request_timestamp"]), body + b" ", v["signature"])


@pytest.mark.parametrize("v", VECTORS["negative"], ids=lambda v: v["name"])
def test_negative_vectors_never_produced(v):
    req = next(r for r in VECTORS["requests"] if r["name"] == v["request"])
    _, sig = site_link.sign_request(
        site_link.secret_key(VECTORS["secret_hex"]), req["method"], req["route"], int(req["timestamp"]),
        bytes.fromhex(req["body_hex"]),
    )
    assert sig != v["signature"]


def test_link_signs_route_without_wp_json():
    site = FakeSite()  # FakeSite vérifie la signature de chaque requête reçue
    make_link(site).post_json("/poll", {"recording": False})
    route, _, headers, kw = site.calls[0]
    assert route == "/wcbm-tmo/v1/poll"
    assert headers["User-Agent"] == "TMO/9.9.9"
    assert len(headers["X-TMO-Timestamp"]) == 13
    assert kw["allow_redirects"] is False and kw["verify"] is True


# ---------------------------------------------------------------------------
# Réponses du site
# ---------------------------------------------------------------------------

def test_unsigned_200_rejected():
    site = FakeSite()
    site.sign = False
    with pytest.raises(SiteError) as e:
        make_link(site).post_json("/poll", {})
    assert e.value.kind == "signature"


def test_badly_signed_200_rejected():
    site = FakeSite()
    link = make_link(site)
    original = site._reply

    def forged(ts, status, body, headers=None):
        resp = original(ts, status, body, headers)
        resp.headers["X-WCBM-Signature"] = hmac_hex(b"x" * 32, b"WCBM1")
        return resp

    site._reply = forged
    with pytest.raises(SiteError) as e:
        link.post_json("/poll", {})
    assert e.value.kind == "signature"


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirect_refused(status):
    site = FakeSite()
    site.fail["/poll"] = (status, {})
    with pytest.raises(SiteError) as e:
        make_link(site).post_json("/poll", {})
    assert e.value.kind == "redirect"


def test_unsigned_401_gives_server_time_only():
    site = FakeSite()
    site.sign = False
    site.fail["/poll"] = (401, {"code": "clock_skew", "server_time": 1765700000420})
    with pytest.raises(SiteError) as e:
        make_link(site).post_json("/poll", {})
    assert (e.value.status, e.value.code, e.value.server_time) == (401, "clock_skew", 1765700000420)


def test_network_error_wrapped():
    site = FakeSite()
    site.fail["/poll"] = requests.ConnectionError("boom")
    with pytest.raises(SiteError) as e:
        make_link(site).post_json("/poll", {})
    assert e.value.kind == "network"


def test_oversized_response_rejected(monkeypatch):
    monkeypatch.setattr(site_link, "MAX_RESPONSE_BYTES", 10)
    with pytest.raises(SiteError):
        make_link(FakeSite()).post_json("/poll", {})


# ---------------------------------------------------------------------------
# Horodatage et rythme
# ---------------------------------------------------------------------------

def test_timestamps_strictly_increasing_even_if_clock_goes_back():
    site = FakeSite()
    link = make_link(site)
    clock = iter([1765700000000, 1765700000000, 1765699999000])
    link.wall_ms = lambda: next(clock)
    for _ in range(3):
        link.post_json("/poll", {})
    stamps = [int(c[2]["X-TMO-Timestamp"]) for c in site.calls]
    assert stamps == sorted(set(stamps)) and len(stamps) == 3


def test_at_least_one_second_between_requests():
    site = FakeSite()
    link = make_link(site)
    link.min_interval = 1.0
    now = [100.0]
    slept: list[float] = []
    link.clock = lambda: now[0]
    link.sleep = lambda s: slept.append(s)
    link.post_json("/poll", {})
    now[0] += 0.2
    link.post_json("/poll", {})
    assert slept and slept[-1] == pytest.approx(0.8)


# ---------------------------------------------------------------------------
# URL du site
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url,dev,ok",
    [
        ("https://univers-crampons.fr", False, True),
        ("https://univers-crampons.fr/", False, True),
        ("http://univers-crampons.fr", False, False),
        ("http://univers-crampons.fr", True, False),
        ("http://localhost:8101", False, False),
        ("http://localhost:8101", True, True),
        ("http://127.0.0.1:8101", True, True),
        ("https://user:pw@univers-crampons.fr", False, False),
        ("https://univers-crampons.fr/?x=1", False, False),
        ("", False, False),
        ("ftp://univers-crampons.fr", True, False),
    ],
)
def test_check_site_url(url, dev, ok):
    if ok:
        assert not site_link.check_site_url(url, dev=dev).endswith("/")
    else:
        with pytest.raises(SiteError):
            site_link.check_site_url(url, dev=dev)


# ---------------------------------------------------------------------------
# Association et secret
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("TMOPAIR:AB12-CD34-EF56", "AB12-CD34-EF56"),
        ("tmopair:ab12-cd34-ef56", "AB12-CD34-EF56"),
        (" AB12CD34EF56 ", "AB12-CD34-EF56"),
        ("AB12-CD34", None),
        ("TMOPAIR:AB12-CD34-EF56-XX", None),
        ("../../etc", None),
    ],
)
def test_normalize_pair_code(raw, expected):
    assert site_link.normalize_pair_code(raw) == expected


def _pair_session(status: int, body: dict) -> tuple[requests.Session, list]:
    calls: list = []
    session = requests.Session()

    def post(url, data, headers, **kw):
        calls.append((url, json.loads(data), kw))
        return FakeResponse(status, json.dumps(body).encode(), {})

    session.post = post  # type: ignore[method-assign]
    return session, calls


def test_pair_returns_key_and_secret():
    session, calls = _pair_session(200, {"key_id": KEY_ID, "secret": SECRET_HEX, "poll_seconds": 120})
    assert site_link.pair(SITE, "TMOPAIR:ab12-cd34-ef56", "POSTE-1", "9.9.9", session=session) == (
        KEY_ID, SECRET_HEX, 120,
    )
    url, body, kw = calls[0]
    assert url == SITE + "/wp-json/wcbm-tmo/v1/pair"
    assert body == {"code": "AB12-CD34-EF56", "label": "POSTE-1"}
    assert kw["allow_redirects"] is False


def test_pair_rejects_malformed_secret():
    session, _ = _pair_session(200, {"key_id": KEY_ID, "secret": "abc"})
    with pytest.raises(SiteError):
        site_link.pair(SITE, "AB12-CD34-EF56", "P", "9.9.9", session=session)


def test_pair_refuses_http_outside_dev():
    session, calls = _pair_session(200, {})
    with pytest.raises(SiteError):
        site_link.pair("http://shop.example", "AB12-CD34-EF56", "P", "9.9.9", session=session)
    assert calls == []


def test_secret_fallback_roundtrip_and_never_plain_in_config():
    stored = site_link.protect_secret(SECRET_HEX, use_dpapi=False)
    assert SECRET_HEX not in stored
    assert site_link.unprotect_secret(stored, use_dpapi=False) == SECRET_HEX


def test_unprotected_secret_refused_when_dpapi_expected():
    stored = site_link.protect_secret(SECRET_HEX, use_dpapi=False)
    with pytest.raises(ValueError):
        site_link.unprotect_secret(stored, use_dpapi=True)


@pytest.mark.skipif(os.name != "nt", reason="DPAPI : Windows seulement (CI build-windows)")
def test_dpapi_roundtrip():
    stored = site_link.protect_secret(SECRET_HEX)
    assert stored.startswith("dpapi:") and SECRET_HEX not in stored
    assert site_link.unprotect_secret(stored) == SECRET_HEX


def test_pair_https_required_code_kept():
    session, _ = _pair_session(403, {"code": "https_required", "message": "HTTPS"})
    with pytest.raises(SiteError) as e:
        site_link.pair(SITE, "AB12-CD34-EF56", "P", "9.9.9", session=session)
    assert (e.value.status, e.value.code, e.value.signed) == (403, "https_required", False)


def test_uppercase_key_id_refused():
    with pytest.raises(SiteError):
        site_link.SiteLink(SITE, "K3Y1D0X9", SECRET_HEX, "9.9.9")


def test_signed_error_marked_signed():
    site = FakeSite()
    site.fail["/poll"] = (404, {"code": "not_found"})
    with pytest.raises(SiteError) as e:
        make_link(site).post_json("/poll", {})
    assert e.value.signed and e.value.code == "not_found"
