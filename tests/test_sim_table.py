"""Table de préparation virtuelle : simulateur seulement, ticket fidèle au scénario."""

import json

import pytest

import main
from core import sim_table

ORDER = {"id": 284966, "date": "15/12/2026 23:26", "customer": "Lucas Lambert", "country": "FR",
         "carrier": "Livraison à domicile",
         "items": [{"name": "Crampons Nike Vapor 16 Club", "size": "38,5", "qty": 1, "sku": "R1",
                    "ean": "0197597323633", "scannable": True, "photo": ""}], "traps": []}


def test_ticket_porte_commande_article_et_taille():
    text = sim_table.ticket_text(ORDER)
    assert "284966" in text and "DOMICILE" in text and "1 Article" in text
    assert "EAN : 0197597323633" in text and "[38,5]" in text
    assert max(len(line) for line in text.splitlines()) <= sim_table.TICKET_WIDTH


def test_qr_du_ticket_relu_par_opencv():
    import cv2
    import numpy as np

    img = np.array(sim_table.qr_image("Tk-284966"))
    assert cv2.QRCodeDetector().detectAndDecode(img)[0] == "Tk-284966"


def test_scenario_vide_refuse(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"orders": []}))
    with pytest.raises(ValueError):
        sim_table.load_scenario(str(path))
    path.write_text(json.dumps({"orders": [ORDER]}))
    assert sim_table.load_scenario(str(path))[0]["id"] == 284966


@pytest.mark.parametrize("env", [{}, {"TMO_SIM_SCENARIO": "/x.json"}, {"TMO_SIMULATION": "1"}])
def test_aucune_table_hors_simulateur(monkeypatch, env):
    for key in ("TMO_SIMULATION", "TMO_SIM_SCENARIO"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert main.TmoApp._open_sim_table(object()) is None
