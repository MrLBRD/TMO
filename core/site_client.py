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

# Verdicts du site qui font biper le poste (mauvaise taille, article hors commande).
BAD_VERDICTS = frozenset({"wrong_size", "not_in_order"})


def start(link: SiteLink | None, order_id: str) -> bool:
    """Ticket scanné : nouvelle préparation, compteurs à zéro sur le site."""
    return _post(link, order_id, {"start": True}) is not None


def post_scan(link: SiteLink | None, order_id: str, code: str) -> str | None:
    """Bip envoyé au site ; rend son verdict (`ok`, `wrong_size`…), None en cas de panne."""
    resp = _post(link, order_id, {"code": code})
    return None if resp is None else str(resp.get("verdict", ""))


def _post(link: SiteLink | None, order_id: str, body: dict[str, object]) -> dict[str, object] | None:
    if link is None or not str(order_id).isdigit():
        return None
    try:
        return link.post_json(f"/orders/{order_id}/checks", body)
    except SiteError as e:
        if e.status == 404 and e.code == "rest_no_route":
            log.info("product_check_off order_id=%s", order_id)
        else:
            log.warning("product_check_failed order_id=%s kind=%s status=%s code=%s", order_id, e.kind, e.status, e.code)
        return None
