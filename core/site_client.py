"""Scan des produits : articles d'une commande et trace des contrôles (routes WCBM).

Même canal signé que la vidéo de préparation (`core/site_link.py`) : clé du poste associé,
routes `wcbm-tmo/v1/orders/{id}/items` et `/orders/{id}/checks`, réponses signées vérifiées.
Toute panne rend None/False : l'écran dit « contrôle indisponible », l'enregistrement n'est
jamais touché. Réglage éteint côté site (route absente) : OFF, rien ne s'affiche.
"""

from __future__ import annotations

import logging

from .product_check import Line, lines_from_payload
from .site_link import SiteError, SiteLink

log = logging.getLogger(__name__)

OFF = "off"  # réglage « Scan des produits (TMO) » éteint dans WCBM


def fetch_lines(link: SiteLink | None, order_id: str) -> list[Line] | None | str:
    if link is None or not str(order_id).isdigit():
        return None
    try:
        return lines_from_payload(link.post_json(f"/orders/{order_id}/items", {}))
    except SiteError as e:
        if e.status == 404 and e.code == "rest_no_route":
            return OFF
        log.warning("product_check_unavailable order_id=%s kind=%s status=%s code=%s", order_id, e.kind, e.status, e.code)
    except ValueError as e:
        log.warning("product_check_unavailable order_id=%s error=%s", order_id, e)
    return None


def post_trace(link: SiteLink | None, order_id: str, event: dict[str, object]) -> bool:
    if link is None or not str(order_id).isdigit():
        return False
    try:
        link.post_json(f"/orders/{order_id}/checks", event)
        return True
    except SiteError as e:
        log.warning("product_check_trace_failed order_id=%s kind=%s status=%s code=%s", order_id, e.kind, e.status, e.code)
        return False
