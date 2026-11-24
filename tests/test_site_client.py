"""Scan des produits par le canal signé du poste : repli sans jamais bloquer, réglage éteint silencieux."""

from __future__ import annotations

import itertools
import json
import threading
import time

import requests

from core import site_client, site_link
from tests.prep_video_fakes import FakeSite, make_link

LINES = {"order_id": 482913, "lines": [{"line_id": 1, "name": "A", "qty": 1, "ean": "3614270457012", "scannable": True}]}


class _ScanSite(FakeSite):
    def __init__(self, items: tuple[int, object] = (200, LINES)) -> None:
        super().__init__()
        self.items = items
        self.traces: list[dict] = []

    def handle(self, route: str, data: bytes):
        if route.endswith("/items"):
            return self.items
        if route.endswith("/checks"):
            self.traces.append(json.loads(data))
            return 200, {"recorded": True}
        return super().handle(route, data)


def test_reads_lines_through_the_signed_route():
    site = _ScanSite()
    lines = site_client.fetch_lines(make_link(site), "482913")
    assert isinstance(lines, list) and lines[0].ean == "3614270457012"
    assert site.routes() == ["/wcbm-tmo/v1/orders/482913/items"]  # FakeSite a vérifié la signature


def test_setting_off_on_the_site_is_silent():
    site = _ScanSite((404, {"code": "rest_no_route", "message": "Aucune route"}))
    site.sign = False  # route absente : WordPress répond sans passer par la garde
    assert site_client.fetch_lines(make_link(site), "482913") == site_client.OFF


def test_any_other_failure_means_unavailable():
    for items in ((404, {"code": "wcbm_tmo_unknown_order", "message": "x"}), (200, {"lines": "x"}), (401, {"code": "bad_signature"})):
        assert site_client.fetch_lines(make_link(_ScanSite(items)), "482913") is None
    down = _ScanSite()
    down.fail["/items"] = requests.ConnectionError("down")
    assert site_client.fetch_lines(make_link(down), "482913") is None


def test_unsigned_success_is_refused():
    site = _ScanSite()
    site.sign = False
    assert site_client.fetch_lines(make_link(site), "482913") is None


def test_no_link_or_odd_order_id_sends_nothing():
    site = _ScanSite()
    assert site_client.fetch_lines(None, "482913") is None
    assert site_client.fetch_lines(make_link(site), "abc-12") is None
    assert site_client.post_trace(make_link(site), "../poll", {}) is False
    assert site.calls == []


def test_trace_is_posted_and_failures_swallowed():
    site = _ScanSite()
    event = {"line_id": 11, "verdict": "manual", "code": "", "qty": 1}
    assert site_client.post_trace(make_link(site), "482913", event) is True
    assert site.traces == [event]
    site.fail["/checks"] = requests.ConnectionError("down")
    assert site_client.post_trace(make_link(site), "482913", event) is False


def test_concurrent_threads_send_timestamps_in_order():
    """Vidéo et scan produit en parallèle : l'ordre d'envoi suit l'horodatage (sinon rejeu côté site)."""
    site = _ScanSite()
    clock = itertools.count(1765700000000)

    def wall_ms() -> int:
        value = next(clock)
        time.sleep(0.002)  # élargit la fenêtre entre horodatage et envoi
        return value

    links = [make_link(site) for _ in range(4)]
    for link in links:
        link.wall_ms = wall_ms
    start = threading.Barrier(len(links))

    def run(link: site_link.SiteLink) -> None:
        start.wait()
        for _ in range(5):
            link.post_json("/poll", {})

    threads = [threading.Thread(target=run, args=(link,)) for link in links]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stamps = [int(c[2]["X-TMO-Timestamp"]) for c in site.calls]
    assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps) == 20
