"""Scan des produits : début de préparation et bips envoyés au site (route WCBM).

Même canal signé que la vidéo de préparation (`core/site_link.py`) : clé du poste associé,
route `wcbm-tmo/v1/orders/{id}/checks`, réponses signées vérifiées. Le site juge chaque bip et
l'affiche dans la fenêtre « Vérification de commande » ; TMO n'affiche rien. Toute panne rend
False et finit dans tmo.log, l'enregistrement n'est jamais touché. Réglage éteint côté site
(route absente) : rien n'est noté en avertissement.
"""

from __future__ import annotations

import logging

from .site_link import SiteError, SiteLink

log = logging.getLogger(__name__)


def start(link: SiteLink | None, order_id: str) -> bool:
    """Ticket scanné : nouvelle préparation, compteurs à zéro sur le site."""
    return _post(link, order_id, {"start": True})


def post_scan(link: SiteLink | None, order_id: str, code: str) -> bool:
    return _post(link, order_id, {"code": code})


def _post(link: SiteLink | None, order_id: str, body: dict[str, object]) -> bool:
    if link is None or not str(order_id).isdigit():
        return False
    try:
        link.post_json(f"/orders/{order_id}/checks", body)
        return True
    except SiteError as e:
        if e.status == 404 and e.code == "rest_no_route":
            log.info("product_check_off order_id=%s", order_id)
        else:
            log.warning("product_check_failed order_id=%s kind=%s status=%s code=%s", order_id, e.kind, e.status, e.code)
        return False
