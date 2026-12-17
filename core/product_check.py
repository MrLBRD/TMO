"""Scan des produits à la préparation : reconnaître un code d'article.

TMO ne juge rien : chaque code d'article bipé pendant un enregistrement part au site
(`core/site_client.py`), qui le compare à la commande et affiche le verdict dans la fenêtre
« Vérification de commande ». Le contrôle informe, il ne bloque jamais la vidéo ni l'impression.
"""

from __future__ import annotations

import re

_CODE_RE = re.compile(r"[0-9]{8,14}")


def normalize_ean(raw: object) -> str | None:
    """EAN-13 canonique, même règle que WCBM (`ProductCheck::normalize_ean`).

    8 à 14 chiffres (espaces tolérés), zéros de tête retirés puis complétés à 13 :
    l'UPC-A de 12 chiffres devient l'EAN-13 du même article. None sinon.
    """
    digits = re.sub(r"\s+", "", str(raw or ""))
    if not _CODE_RE.fullmatch(digits):
        return None
    core = digits.lstrip("0")
    if not core or len(core) > 13:  # GTIN-14 de carton : jamais sur l'article
        return None
    return core.zfill(13)


def is_product_code(raw: object) -> bool:
    """Un scan sans préfixe ticket qui a la forme d'un code d'article."""
    return normalize_ean(raw) is not None
