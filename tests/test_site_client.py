"""Scan des produits par le canal signé du poste : début de préparation et bips, repli sans jamais bloquer."""

from __future__ import annotations

import itertools
import json
import threading
import time

import requests

from core import site_client, site_link
from tests.prep_video_fakes import FakeSite, make_link

class _ScanSite(FakeSite):
    def __init__(self, checks: tuple[int, object] = (200, {"recorded": True, "verdict": "ok"})) -> None:
        super().__init__()
        self.checks = checks
        self.bodies: list[dict] = []

    def handle(self, route: str, data: bytes):
        if route.endswith("/checks"):
            self.bodies.append(json.loads(data))
            return self.checks
        return super().handle(route, data)


def test_start_then_bips_go_through_the_signed_route():
    site = _ScanSite()
    link = make_link(site)
    assert site_client.start(link, "482913") is True
    assert site_client.post_scan(link, "482913", "194956621959") == "ok"
    assert site.routes() == ["/wcbm-tmo/v1/orders/482913/checks"] * 2  # FakeSite a vérifié les signatures
    assert site.bodies == [{"start": True}, {"code": "194956621959"}]


def test_failures_are_swallowed():
    off = _ScanSite((404, {"code": "rest_no_route", "message": "Aucune route"}))
    off.sign = False  # réglage éteint : WordPress répond sans passer par la garde
    assert site_client.post_scan(make_link(off), "482913", "3614270457012") is None
    for checks in ((400, {"code": "wcbm_tmo_bad_code"}), (401, {"code": "bad_signature"})):
        assert site_client.post_scan(make_link(_ScanSite(checks)), "482913", "3614270457012") is None
    down = _ScanSite()
    down.fail["/checks"] = requests.ConnectionError("down")
    assert site_client.start(make_link(down), "482913") is False
    unsigned = _ScanSite()
    unsigned.sign = False
    assert site_client.post_scan(make_link(unsigned), "482913", "3614270457012") is None


def test_no_link_or_odd_order_id_sends_nothing():
    site = _ScanSite()
    assert site_client.start(None, "482913") is False
    assert site_client.post_scan(make_link(site), "../poll", "3614270457012") is None
    assert site.calls == []


def test_wrong_item_verdict_is_returned_for_the_alert_beep():
    site = _ScanSite((200, {"recorded": True, "verdict": "wrong_size"}))
    assert site_client.post_scan(make_link(site), "482913", "3614270457012") in site_client.BAD_VERDICTS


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
