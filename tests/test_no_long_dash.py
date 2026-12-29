"""Garde : aucun tiret long dans un texte affiché (Arnaud, 17/12/2026)."""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DASHES = re.compile("[\u2013\u2014]|&[mn]dash;")


def _hidden(tree: ast.AST) -> set[int]:
    """Docstrings et messages de journal : pas affichés."""
    skip: set[int] = set()
    for node in ast.walk(tree):
        is_log = (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and ast.unparse(node.func.value).lstrip("_").endswith(("log", "logger", "logging")))
        is_doc = isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        # Le format des lignes de tmo.log est un journal interne.
        is_fmt = isinstance(node, ast.Call) and ast.unparse(node.func) == "logging.Formatter"
        if is_log or is_doc or is_fmt:
            skip.update(id(n) for n in ast.walk(node))
    return skip


def test_no_long_dash_in_python_texts() -> None:
    found = []
    for path in [ROOT / "main.py", *sorted((ROOT / "core").glob("*.py"))]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skip = _hidden(tree)
        found += [f"{path.name}:{n.lineno}" for n in ast.walk(tree)
                  if isinstance(n, ast.Constant) and isinstance(n.value, str)
                  and id(n) not in skip and DASHES.search(n.value)]
    assert found == []


def test_no_long_dash_in_extension_and_installer() -> None:
    comments = re.compile(r"/\*.*?\*/|<!--.*?-->|(?<![:\\])//[^\n]*", re.S)
    files = [p for p in (ROOT / "chrome_extension").iterdir() if p.suffix in {".js", ".html", ".json"}]
    found = [p.name for p in [*files, ROOT / "installer.iss"]
             if DASHES.search(comments.sub("", p.read_text(encoding="utf-8")))]
    assert found == []
