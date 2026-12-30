"""Fenêtre principale : chaque zone a son propre nom."""

from __future__ import annotations

import ast
from pathlib import Path

import main


def test_no_widget_name_is_used_twice():
    # Le voyant vidéo portait le nom de la zone de l'image : la caméra s'affichait en bas.
    tree = ast.parse(Path(main.__file__).read_text(encoding="utf-8"))
    app = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TmoApp")
    init = next(n for n in app.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
    widgets = [
        ast.unparse(n.targets[0]) for n in ast.walk(init)
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call) and ast.unparse(n.value.func).startswith("ctk.")
    ]
    assert sorted(widgets) == sorted(set(widgets))
