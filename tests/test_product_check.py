"""Contrôle des produits à la préparation : normalisation, lecture des articles, verdicts, touches.

Proposition validée : docs/design/scan-produit/ (maquette, écrans A à H).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core import hotkeys
from core.product_check import (
    OrderCheck,
    is_product_code,
    lines_from_payload,
    normalize_ean,
)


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


# ---------------------------------------------------------------------------
# Lecture de la réponse du site
# ---------------------------------------------------------------------------

def _payload() -> dict:
    return {
        "order_id": 482913,
        "lines": [
            {"line_id": 11, "name": "Crampons Mercurial Vapor", "size": "42", "qty": 1,
             "ean": "3614270457012", "scannable": True,
             "siblings": [{"ean": "3614270457029", "size": "43"}]},
            {"line_id": 12, "name": "Chaussettes match", "size": "M", "qty": 2,
             "ean": "0194956621959", "scannable": True, "siblings": []},
            {"line_id": 13, "name": "Crampons de rechange Adidas", "size": "13 mm", "qty": 24,
             "ean": "2019000000017", "scannable": False, "siblings": []},
        ],
    }


class TestLinesFromPayload:
    def test_reads_lines(self):
        lines = lines_from_payload(_payload())
        assert [l.line_id for l in lines] == [11, 12, 13]
        assert lines[0].siblings == {"3614270457029": "43"}
        assert lines[2].scannable is False

    def test_unscannable_ean_is_never_compared(self):
        # Un code 2019… n'est pas collé sur le produit : il ne doit jamais valider un scan.
        check = OrderCheck("482913", lines_from_payload(_payload()))
        assert check.scan("2019000000017").kind == "not_in_order"

    def test_site_ean_is_renormalized(self):
        payload = _payload()
        payload["lines"][1]["ean"] = "194956621959"  # forme UPC-A
        assert lines_from_payload(payload)[1].ean == "0194956621959"

    @pytest.mark.parametrize("bad", [None, [], {"lines": "x"}, {"lines": [{"qty": 1}]}, {"lines": [{"line_id": 1, "qty": "deux"}]}])
    def test_malformed_payload_raises(self, bad):
        with pytest.raises(ValueError):
            lines_from_payload(bad)

    def test_lines_without_quantity_are_dropped(self):
        payload = _payload()
        payload["lines"][0]["qty"] = 0
        assert [l.line_id for l in lines_from_payload(payload)] == [12, 13]


# ---------------------------------------------------------------------------
# Verdicts (écrans de la maquette)
# ---------------------------------------------------------------------------

@pytest.fixture
def check() -> OrderCheck:
    return OrderCheck("482913", lines_from_payload(_payload()))


class TestVerdicts:
    def test_initial_prompt_asks_for_a_scan(self, check):
        assert check.prompt().kind == "prompt_scan"  # écran A
        assert (check.pieces_done, check.pieces_total) == (0, 27)

    def test_scan_ok(self, check):  # écran B
        v = check.scan("3614270457012")
        assert (v.kind, v.tone, v.line_id) == ("ok", "vert", 11)
        assert check.pieces_done == 1

    def test_upca_scan_matches_ean13_line(self, check):
        assert check.scan("194956621959").kind == "more"  # même article, autre forme

    def test_more_to_scan(self, check):  # écran E
        v = check.scan("0194956621959")
        assert (v.kind, v.title) == ("more", "OK, encore 1")
        assert check.scan("0194956621959").kind == "ok"

    def test_not_in_order(self, check):  # écran C
        v = check.scan("4006381333931")
        assert (v.kind, v.tone) == ("not_in_order", "rouge")
        assert check.pieces_done == 0

    def test_wrong_size(self, check):  # écran D
        v = check.scan("3614270457029")
        assert (v.kind, v.line_id) == ("wrong_size", 11)
        assert v.title == "Bon modèle, taille 43"
        assert "42" in v.detail
        assert check.pieces_done == 0

    def test_already_done(self, check):
        check.scan("3614270457012")
        assert check.scan("3614270457012").kind == "already_done"
        assert check.pieces_done == 1

    def test_unscannable_line_asks_to_look(self, check):  # écrans F et G
        check.scan("3614270457012")
        check.scan("0194956621959")
        check.scan("0194956621959")
        v = check.prompt()
        assert (v.kind, v.tone, v.line_id) == ("prompt_look", "ambre", 13)
        assert v.title == "Compte 24"

    def test_complete(self, check):  # écran H
        check.scan("3614270457012")
        check.scan("0194956621959")
        check.scan("0194956621959")
        v = check.validate_current()
        assert v.kind == "complete"
        assert check.complete
        assert check.prompt().kind == "complete"

    def test_rows_reflect_state(self, check):
        check.scan("0194956621959")
        rows = check.rows()
        assert [r.state for r in rows] == ["todo", "current", "todo"]
        assert rows[1].qty_text == "1/2"
        check.scan("0194956621959")
        assert check.rows()[1].state == "done"


# ---------------------------------------------------------------------------
# Validation à la main (touches du clavier custom)
# ---------------------------------------------------------------------------

class TestManualValidation:
    def test_any_line_can_be_validated_by_hand_even_scannable(self, check):
        v = check.validate_current()
        assert (v.kind, v.line_id) == ("manual", 11)
        assert check.lines[0].done == 1
        assert v.manual

    def test_validate_takes_the_whole_remaining_quantity(self, check):
        check.next_line()
        check.next_line()
        check.validate_current()
        assert check.lines[2].done == 24

    def test_next_cycles_over_lines_still_to_do(self, check):
        assert check.next_line().line_id == 12
        assert check.next_line().line_id == 13
        assert check.next_line().line_id == 11  # retour au début
        check.validate_current()  # 11 fait
        assert check.current_line.line_id == 12  # avance seul après une validation
        assert check.next_line().line_id == 13
        assert check.next_line().line_id == 12  # la ligne faite est sautée

    def test_keys_on_a_complete_order_do_nothing(self, check):
        for _ in range(3):
            check.validate_current()
        assert check.complete
        assert check.validate_current().kind == "complete"
        assert check.next_line().kind == "complete"
        assert check.pieces_done == check.pieces_total

    def test_trace_of_each_result(self, check):
        check.scan("3614270457029")
        check.validate_current()
        events = [v.trace() for v in check.history]
        assert events == [
            {"line_id": 11, "verdict": "wrong_size", "code": "3614270457029", "qty": 0},
            {"line_id": 11, "verdict": "manual", "code": "", "qty": 1},
        ]

    def test_prompts_are_not_traced(self, check):
        check.prompt()
        check.next_line()
        assert check.history == []


class TestHotkeys:
    def test_dispatch(self, check):
        assert hotkeys.dispatch(hotkeys.ACTION_NEXT, check).line_id == 12
        assert hotkeys.dispatch(hotkeys.ACTION_VALIDATE, check).kind == "manual"
        assert hotkeys.dispatch("inconnu", check) is None

    def test_combos_parse(self):
        assert hotkeys.parse_combo("Alt+Shift+V") == (hotkeys.MOD_ALT | hotkeys.MOD_SHIFT, ord("V"))
        with pytest.raises(ValueError):
            hotkeys.parse_combo("Alt+Shift")

    def test_keys_never_collide_with_the_print_and_tab_shortcuts(self):
        # Alt+Shift+P (impression, global) et Alt+Shift+L (onglets) restent à l'extension Chrome :
        # RegisterHotKey est exclusif, une même combinaison casserait l'impression.
        manifest = json.loads((Path(__file__).resolve().parent.parent / "chrome_extension" / "manifest.json").read_text("utf-8"))
        taken = {hotkeys.parse_combo(c["suggested_key"]["default"]) for c in manifest["commands"].values()}
        mine = [hotkeys.parse_combo(c) for c in hotkeys.HOTKEYS.values()]
        assert len(set(mine)) == len(mine)
        assert not taken & set(mine)

    def test_without_windows_nothing_is_registered(self, monkeypatch):
        monkeypatch.setattr(hotkeys.os, "name", "posix")
        listener = hotkeys.GlobalHotkeys()
        assert listener.start() is False


# ---------------------------------------------------------------------------
# Canal avec le site
# ---------------------------------------------------------------------------
