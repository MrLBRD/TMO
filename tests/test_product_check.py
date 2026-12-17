"""Scan des produits à la préparation : reconnaître un code d'article (le site juge le reste)."""

from __future__ import annotations

import pytest

from core.product_check import is_product_code, normalize_ean


# ---------------------------------------------------------------------------
# Normalisation (mêmes vecteurs que le test PHP de WCBM : ProductCheckTest)
# ---------------------------------------------------------------------------

class TestNormalizeEan:
    def test_ean13_unchanged(self):
        assert normalize_ean("3614270457012") == "3614270457012"

    def test_upca_gets_leading_zero(self):
        # 21 % des lignes vendues sont en UPC-A (12 chiffres) : le même article lu en EAN-13.
        assert normalize_ean("194956621959") == "0194956621959"
        assert normalize_ean("0194956621959") == "0194956621959"

    def test_gtin14_with_leading_zero(self):
        assert normalize_ean("00194956621959") == "0194956621959"

    def test_ean8_padded(self):
        assert normalize_ean("96385074") == "0000096385074"

    def test_spaces_ignored(self):
        assert normalize_ean(" 3614 2704 57012 ") == "3614270457012"

    @pytest.mark.parametrize("raw", ["", "1234567", "123456789012345", "36142704570AB", "Tk-123456", "12345678901234"])
    def test_rejected(self, raw):
        # 14 chiffres sans zéro de tête : carton (GTIN-14), jamais l'article.
        assert normalize_ean(raw) is None


class TestIsProductCode:
    def test_ean_is_product_code(self):
        assert is_product_code("3614270457012")

    def test_ticket_codes_are_not(self):
        assert not is_product_code("Tk-482913")
        assert not is_product_code("TK2:482913:DPD-D:SKU*1")

    def test_short_order_id_is_not(self):
        assert not is_product_code("482913")
